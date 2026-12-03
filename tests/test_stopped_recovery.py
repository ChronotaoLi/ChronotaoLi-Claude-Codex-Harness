import copy
import sys
from pathlib import Path
from unittest.mock import patch

from harness import git, stops
from harness.cleanup import cleanup_run
from harness.process_runtime import ProcessOutcome
from harness.util import HarnessError, read_json, run_process, write_json
from test_harness import ROOT, RepoCase, assert_stop, crash_after_save, decide_bound, walk_exit, approve_first_plan
from test_runtime_changes import READ_ONLY, ScriptedBackend, finding, revised, set_review, trigger_kind, update


class StoppedRecoveryTests(RepoCase):
    def plan(self):
        return read_json(ROOT / "examples" / "plan.json")

    def answer_stop(self, engine):
        request = read_json(engine.directory / "state.json")["decision_requests"][-1]
        path = self.repo / "operator-choice.json"
        write_json(path, {"schema_version": 1, "request_id": request["id"], "task_id": request["task_id"],
                          "decision": "continue", "summary": "Explicitly continue with this answer"})
        return path

    def stopped_backend(self):
        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker" and sum(c["role"] == "worker" for c in backend.calls) == 1:
                result.update(status="blocked", blockers=["Task needs a revised approach"], blocker_kind="task")
            if trigger_kind(kwargs, packet) == "task" and "operator_answer" in packet:
                revised(result, packet, "Use the clarified implementation approach",
                        updates=[update(packet["original_tasks"][0], commands=[READ_ONLY])])
        return ScriptedBackend(change)

    def test_question_survives_plain_resume_and_answer_leads_to_one_decide(self):
        backend = self.stopped_backend()
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        request = engine.run["decision_requests"][-1]
        assert_stop(self, caught.exception, "operator_decision", "answer_required",
                    data={"request_kind": "commander"}, source={"task_id": "greet", "request_id": request["id"]})
        calls = copy.deepcopy(backend.calls)
        budget = (sum(engine.run["attempts"].values()), engine.run["agent_dispatches"], len(engine.run["plan_history"]))
        for _ in range(2):
            resumed = self.engine(backend)
            with self.assertRaises(HarnessError) as caught:
                resumed.resume(engine.run["id"])
            assert_stop(self, caught.exception, "operator_decision", "answer_required",
                        source={"task_id": "greet", "request_id": request["id"]})
            exits = stops.project(stops.of(caught.exception), engine.run["id"])["exits"]
            self.assertIn(f'resume {engine.run["id"]} --operator-decision FILE', exits)
            self.assertEqual(backend.calls, calls)
            self.assertEqual((sum(resumed.run["attempts"].values()), resumed.run["agent_dispatches"],
                              len(resumed.run["plan_history"])), budget)
        result = self.engine(backend).resume(engine.run["id"], operator_decision=self.answer_stop(engine))
        self.assertEqual(backend.calls[len(calls)]["kind"], "decide")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["attempts"], {"greet": 2})
        self.assertEqual(len(result["plan_history"]), 2)
        self.assertEqual(sum(c["kind"] == "decide" for c in backend.calls), 2)

    def test_reverify_refusal_precedes_exit_confirmation_and_preserves_returned_question(self):
        for target in ("final", "greet"):
            with self.subTest(target=target):
                self.setUp()

                def block_task(backend, kwargs, packet, result):
                    if target == "greet" and kwargs["role"] == "worker":
                        result.update(status="blocked", blockers=["Task needs a revised approach"], blocker_kind="task")

                def fail_final(argv, cwd, log, **kwargs):
                    if "final" in Path(log).parts:
                        kwargs["on_start"](123)
                        Path(log).with_suffix(".stdout").write_text("")
                        Path(log).with_suffix(".stderr").write_text("Observed final verification failure")
                        kwargs["on_outcome"](ProcessOutcome(started=True, startup_state="started", pid=123, pgid=123,
                                                            exit_code=1, exit_confirmed=True))
                        return 1
                    return run_process(argv, cwd, log, **kwargs)

                backend = ScriptedBackend(block_task)
                stopped = self.engine(backend)
                # The controller dies right after the returned decide is bound.
                crash, state = crash_after_save(stopped, decide_bound)
                with patch("harness.verification.run_process", side_effect=fail_final), crash, \
                        self.assertRaises(KeyboardInterrupt):
                    stopped.start("Implement greet", self.plan())
                self.assertTrue(state["fired"])
                engine = self.engine(backend)
                engine.load_run(stopped.run["id"])
                self.assertIn("commander:decide:run", engine.run["commander_receipts"])
                # Even an explicit exit confirmation must wait until the option
                # combination has been validated, before auditing or saving it.
                dispatch = engine.run["dispatches"][0]
                dispatch["exit_confirmed"] = False
                engine.context.save()
                state_path = engine.directory / "state.json"
                events_path = engine.directory / "events.jsonl"
                state_before = state_path.read_bytes()
                events_before = events_path.read_bytes()
                calls_before = copy.deepcopy(backend.calls)

                with self.assertRaises(HarnessError) as caught:
                    self.engine(backend).resume(engine.run["id"], reverify=True, confirm_exited=[dispatch["id"]])
                assert_stop(self, caught.exception, "invalid_input", "run_state",
                            data={"status": engine.run["status"]})
                self.assertEqual(state_path.read_bytes(), state_before)
                self.assertEqual(events_path.read_bytes(), events_before)
                self.assertEqual(backend.calls, calls_before)

                resumed = self.engine(backend)
                with patch("harness.verification.run_process", side_effect=fail_final), \
                        self.assertRaises(HarnessError) as caught:
                    resumed.resume(engine.run["id"], confirm_exited=[dispatch["id"]])
                request = resumed.run["decision_requests"][-1]
                assert_stop(self, caught.exception, "operator_decision", "answer_required",
                            data={"request_kind": "commander"},
                            source={"task_id": target, "request_id": request["id"]})
                self.assertEqual(backend.calls, calls_before)
                self.assertIn("operator_exit_confirmation", resumed.run["dispatches"][0])
                with patch("harness.verification.run_process", side_effect=fail_final), \
                        self.assertRaises(HarnessError) as caught:
                    resumed.resume(engine.run["id"], operator_decision=self.answer_stop(engine))
                next_request = resumed.run["decision_requests"][-1]
                assert_stop(self, caught.exception, "operator_decision", "answer_required",
                            data={"request_kind": "commander"},
                            source={"task_id": target, "request_id": next_request["id"]})
                self.assertEqual(len(backend.calls), len(calls_before) + 1)
                self.assertEqual(backend.calls[-1]["kind"], "decide")
                self.assertIn("operator_answer", backend.calls[-1]["packet"])
                self.assertEqual(len(resumed.run["final_history"]), len(engine.run["final_history"]))

    def corrective_backend(self):
        def change(backend, kwargs, packet, result):
            if kwargs["kind"] == "final_review" and sum(c["kind"] == "final_review" for c in backend.calls) == 1:
                set_review(result, [finding()])
            elif trigger_kind(kwargs, packet) == "final":
                number = sum(c["kind"] == "decide" for c in backend.calls)
                task = copy.deepcopy(packet["original_tasks"][0])
                task.update(id=f"correct{number}", depends_on=["greet"], description="Address final finding")
                revised(result, packet, "Resolve final finding", new_tasks=[task])
            elif kwargs["role"] == "worker" and kwargs["task"]["id"] == "correct2":
                with (kwargs["cwd"] / "hello.py").open("a") as output:
                    output.write("# Independently reviewed correction\n")
        return ScriptedBackend(change)

    def test_noop_correction_needs_another_decide_without_redrawing_review(self):
        backend = self.corrective_backend()
        engine = self.engine(backend)
        result = engine.start("Implement greet", self.plan())
        self.assertEqual(result["status"], "completed")
        replans = [c for c in backend.calls if c["kind"] == "decide"]
        self.assertEqual(len(replans), 2)
        self.assertEqual(replans[1]["packet"]["trigger"]["accepted_since"], ["correct1"])
        self.assertEqual(result["accepted"]["greet"]["commit"], result["accepted"]["correct1"]["commit"])
        self.assertNotEqual(result["accepted"]["greet"]["commit"], result["accepted"]["correct2"]["commit"])
        self.assertEqual([r["status"] for r in result["final_history"]], ["rejected", "approved"])
        self.assertEqual(sum(c["kind"] == "final_review" for c in backend.calls), 2)

    def test_structurally_invalid_rejection_is_redone_not_preserved(self):
        def change(backend, kwargs, packet, result):
            if kwargs["kind"] == "final_review":
                set_review(result, [finding()], extra="invalid field")
        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        # Without a valid structure the rejection cannot veto: it is redone once.
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        finals = [d for d in engine.run["dispatches"] if d.get("kind") == "final_review"]
        self.assertEqual([d["status"] for d in finals], ["invalid", "invalid"])
        assert_stop(self, caught.exception, "invalid_output", "redo_exhausted",
                    data={"role": "reviewer"}, source={"dispatch_id": finals[-1]["id"], "task_id": "final"})
        self.assertEqual(engine.run["final_history"][-1]["status"], "running")
        self.assertEqual(engine.run["decision_requests"], [])
        calls = copy.deepcopy(backend.calls)
        resumed = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            resumed.resume(engine.run["id"])
        assert_stop(self, caught.exception, "invalid_output", "redo_exhausted",
                    data={"role": "reviewer"},
                    source={"dispatch_id": resumed.run["dispatches"][-1]["id"], "task_id": "final"})
        self.assertEqual([c["kind"] for c in backend.calls[len(calls):]], ["final_review", "final_review"])

    def test_final_question_answer_revises_before_a_new_snapshot_can_be_reviewed(self):
        def change(backend, kwargs, packet, result):
            if kwargs["kind"] == "final_review" and sum(c["kind"] == "final_review" for c in backend.calls) == 1:
                set_review(result, [finding()])
            elif trigger_kind(kwargs, packet) == "final" and "operator_answer" in packet:
                task = copy.deepcopy(packet["original_tasks"][0])
                task.update(id="correct", depends_on=["greet"])
                revised(result, packet, "Resolve final finding", new_tasks=[task])
            elif kwargs["role"] == "worker" and kwargs["task"]["id"] == "correct":
                with (kwargs["cwd"] / "hello.py").open("a") as output:
                    output.write("# Reviewed correction\n")
        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        request = engine.run["decision_requests"][-1]
        assert_stop(self, caught.exception, "operator_decision", "answer_required",
                    data={"request_kind": "commander"}, source={"task_id": "final", "request_id": request["id"]})
        calls = len(backend.calls)
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"])
        assert_stop(self, caught.exception, "operator_decision", "answer_required",
                    source={"task_id": "final", "request_id": request["id"]})
        self.assertEqual(len(backend.calls), calls)
        result = self.engine(backend).resume(engine.run["id"], operator_decision=self.answer_stop(engine))
        self.assertEqual(backend.calls[calls]["kind"], "decide")
        self.assertEqual([r["status"] for r in result["final_history"]], ["rejected", "approved"])
        self.assertEqual(result["status"], "completed")

    def test_generated_final_artifact_can_resume_after_explicit_local_exclusion(self):
        marker = self.repo / ".harness" / "check-count"
        script = ("from pathlib import Path; "
                  f"p=Path({str(marker)!r}); n=int(p.read_text())+1 if p.exists() else 1; "
                  "p.write_text(str(n)); "
                  "Path('report.tmp').write_text('generated') if n > 1 else None")
        self.config.data["verification"]["commands"] = [{"cwd": ".", "argv": [sys.executable, "-c", script]}]
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "verification", "checks_modified_files",
                    data={"scope": "task", "phase": "checks"},
                    source={"task_id": "final", "artifact": engine.run["feedback"]["verification_changes"]["artifact"]})
        self.assertEqual(engine.run["feedback"]["verification_changes"]["added"], ["report.tmp"])
        with (self.repo / ".git" / "info" / "exclude").open("a") as output:
            output.write("\n/report.tmp\n")
        # Row checks-modified: the listed plain resume after the exact local exclusion.
        result = walk_exit(self, engine.directory, ("verification", "checks_modified_files"), backend=backend,
                           expect_status="completed")
        self.assertEqual(sum(result["attempts"].values()), 1)
        self.assertEqual(len(result["final_history"]), 1)
        self.assertEqual(len(result["final_history"][0]["verification_rounds"]), 2)

    def test_abandon_preserves_dirty_worktree_and_prevents_resume(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        engine.start("Implement greet", self.plan(), pause_after_plan=True)
        (engine.worktree / "unsaved.txt").write_text("keep me")
        result = self.engine(backend).abandon(engine.run["id"])
        self.assertEqual(result["status"], "abandoned")
        self.assertEqual((engine.worktree / "unsaved.txt").read_text(), "keep me")
        with self.assertRaises(HarnessError):
            self.engine(backend).resume(engine.run["id"])
        self.assertEqual(backend.calls, [])
        removal = cleanup_run(self.repo, engine.run["id"], remove=True)["worktree"]
        self.assertEqual(removal["status"], "blocked")
        self.assertIn("unsaved.txt", removal["error"])
        self.assertEqual((engine.worktree / "unsaved.txt").read_text(), "keep me")

    def test_abandon_then_cleanup_removes_only_clean_owned_worktree_and_keeps_branch_evidence(self):
        engine = self.engine()
        engine.start("Implement greet", self.plan(), pause_after_plan=True)
        result = self.engine().abandon(engine.run["id"])
        self.assertTrue(engine.worktree.is_dir())
        ledger = (engine.directory / "state.json").read_bytes()
        self.assertEqual(cleanup_run(self.repo, engine.run["id"], remove=True)["worktree"]["status"], "removed")
        self.assertFalse(engine.worktree.exists())
        self.assertEqual(git.git(self.repo, "rev-parse", result["branch"]).strip(), result["expected_head"])
        self.assertEqual((engine.directory / "state.json").read_bytes(), ledger)
        self.assertFalse({"worktree_removed", "pending_worktree_removal"} & set(read_json(engine.directory / "state.json")))
        self.assertEqual(self.engine().abandon(engine.run["id"])["status"], "abandoned")
        self.assertEqual(cleanup_run(self.repo, engine.run["id"], remove=True)["worktree"]["status"], "removed")

    def test_abandon_refuses_live_process_or_ignored_unsaved_file(self):
        engine = self.engine()
        engine.start("Implement greet", self.plan(), pause_after_plan=True)
        engine.run["dispatches"].append({"id": "dispatch_live", "role": "commander", "kind": "decide",
                                         "task_id": "run", "invoked": True, "status": "running",
                                         "pgid": 123456, "exit_confirmed": False,
                                         "call_limits": {"agent_timeout_seconds": 60, "claude_max_turns": None,
                                                         "verify_timeout_seconds": 30}})
        engine.context.save()
        with patch("harness.run_context.group_alive", return_value=True), self.assertRaises(HarnessError) as caught:
            self.engine().abandon(engine.run["id"])
        stop = stops.of(caught.exception)
        self.assertEqual((stop["kind"], stop["reason"], stop["source"]["dispatch_id"]),
                         ("process_unconfirmed", "dispatch_exit", "dispatch_live"))
        engine.run["dispatches"].clear()
        engine.context.save()
        cache = engine.worktree / "__pycache__"
        cache.mkdir()
        (cache / "unsaved").write_text("keep")
        self.assertEqual(self.engine().abandon(engine.run["id"])["status"], "abandoned")
        self.assertEqual(cleanup_run(self.repo, engine.run["id"], remove=True)["worktree"]["status"], "blocked")
        self.assertTrue((cache / "unsaved").exists())

    def test_resume_reloads_abandonment_after_acquiring_lock(self):
        engine = self.engine()
        engine.start("Implement greet", self.plan(), pause_after_plan=True)
        backend = ScriptedBackend()
        resumed = self.engine(backend)
        load = resumed.services.lifecycle.load_run
        abandoned = False

        def abandon_between_load_and_lock(ident):
            nonlocal abandoned
            load(ident)
            if not abandoned:
                abandoned = True
                self.engine().abandon(ident)

        with patch.object(resumed.services.lifecycle, "load_run", side_effect=abandon_between_load_and_lock):
            with self.assertRaises(HarnessError) as caught:
                approve_first_plan(resumed, engine.run["id"])
        assert_stop(self, caught.exception, "invalid_input", "run_state", data={"status": "abandoned"})
        self.assertEqual(backend.calls, [])
        self.assertEqual(read_json(engine.directory / "state.json")["status"], "abandoned")
