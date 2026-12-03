from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from harness import git
from harness.recovery import snapshot_digest
from harness.util import HarnessError, ProcessTimeout, read_json, run_process
from test_engine_repairs import RecordingBackend
from test_harness import RepoCase, ROOT, assert_stop, interrupt_started_agent
from test_runtime_changes import finding, revised, set_review, trigger_kind, update


class TaskStageRecoveryTests(RepoCase):
    def plan(self):
        return read_json(ROOT / "examples" / "plan.json")

    def task_checks(self, run):
        return [entry for entry in run["dispatches"]
                if entry["role"] == "verification" and entry["task_id"] == "greet"]

    def assert_review_failure_recovery(self, failure):
        def fail_once(backend, kwargs, packet, result):
            if kwargs["kind"] == "review" and sum(call["kind"] == "review" for call in backend.calls) == 1:
                raise failure(kwargs)

        self.config.data["runtime"]["max_attempts"] = 1
        backend = RecordingBackend(fail_once)
        engine = self.engine(backend)
        with self.assertRaises((HarnessError, KeyboardInterrupt)):
            engine.start("Implement greet", self.plan())
        pending = deepcopy(engine.run["pending_task"])
        self.assertEqual(pending["stage"], "reviewing")
        evidence = {key: Path(pending[key]).read_bytes()
                    for key in ("verification", "diff_artifact", "snapshot_artifact")}
        checks = self.task_checks(engine.run)
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["attempts"], {"greet": 1})
        self.assertEqual(sum(result["attempts"].values()), 1)
        self.assertEqual(self.task_checks(result), checks)
        self.assertEqual(sum(call["role"] == "worker" for call in backend.calls), 1)
        self.assertFalse(any(call["role"] == "commander" for call in backend.calls))
        self.assertEqual(result["accepted"]["greet"]["verification"], pending["verification"])
        for key, original in evidence.items():
            self.assertEqual(Path(pending[key]).read_bytes(), original)
        reviews = [request for request in backend.requests if request["kind"] == "review"]
        self.assertEqual(len(reviews), 2)
        self.assertEqual(len({request["dispatch_id"] for request in reviews}), 2)
        self.assertTrue(all(request["model"] == self.config.role("reviewer", "astra") for request in reviews))

    def test_reviewer_cli_failure_resumes_review_at_worker_budget_limit(self):
        self.assert_review_failure_recovery(lambda kwargs: HarnessError("Reviewer service unavailable"))

    def test_reviewer_keyboard_interrupt_resumes_review_at_worker_budget_limit(self):
        self.assert_review_failure_recovery(interrupt_started_agent)

    def test_reviewer_timeout_resumes_review_at_worker_budget_limit(self):
        self.assert_review_failure_recovery(lambda kwargs: ProcessTimeout(1, kwargs["job"] / "cli"))

    def test_verification_interrupt_retries_checks_in_new_directory_without_worker(self):
        self.config.data["runtime"]["max_attempts"] = 1
        backend = RecordingBackend()
        engine = self.engine(backend)

        def interrupt_after_command(argv, cwd, log, **kwargs):
            run_process(argv, cwd, log, **kwargs)
            raise KeyboardInterrupt()

        with patch("harness.verification.run_process", side_effect=interrupt_after_command), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", self.plan())
        pending = deepcopy(engine.run["pending_task"])
        self.assertEqual(pending["stage"], "verifying")
        old_folder = Path(pending["verification"]).parent
        old_logs = {path.name: path.read_bytes() for path in old_folder.iterdir() if path.is_file()}
        self.assertTrue(old_logs)
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["attempts"], {"greet": 1})
        self.assertEqual(sum(result["attempts"].values()), 1)
        self.assertEqual(sum(call["role"] == "worker" for call in backend.calls), 1)
        self.assertFalse(any(call["role"] == "commander" for call in backend.calls))
        self.assertEqual(len(self.task_checks(result)), 2)
        self.assertNotEqual(Path(result["accepted"]["greet"]["verification"]).parent, old_folder)
        for name, contents in old_logs.items():
            self.assertEqual((old_folder / name).read_bytes(), contents)

    def test_later_task_and_its_recovery_leave_the_earlier_tasks_registered_evidence_intact(self):
        plan = self.plan()
        second = deepcopy(plan["tasks"][0])
        second.update(id="polish", depends_on=["greet"])
        plan["tasks"].append(second)
        keys = ("verification", "snapshot_artifact", "diff_artifact", "artifact")
        before = {}

        def change(backend, kwargs, packet, result):
            tid = kwargs["schema"]["properties"]["task_id"]["enum"][0]
            if kwargs["role"] == "worker":
                if tid == "polish":
                    record = read_json(kwargs["run_path"])["review_history"]["greet"][-1]
                    before.update({key: Path(record[key]).read_bytes() for key in keys})
                with (kwargs["cwd"] / "hello.py").open("a") as stream:
                    stream.write(f"# {tid}\n")
            elif kwargs["kind"] == "review" and tid == "polish" and len([c for c in backend.calls if c["kind"] == "review"]) == 2:
                interrupt_started_agent(kwargs)

        backend = RecordingBackend(change)
        engine = self.engine(backend)
        with self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet, then polish it", plan)
        self.assertEqual((list(engine.run["accepted"]), engine.run["pending_task"]["stage"]), (["greet"], "reviewing"))
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual([c["task_id"] for c in backend.calls if c["kind"] == "review"], ["greet", "polish", "polish"])
        record = result["review_history"]["greet"][-1]
        self.assertEqual(set(before), set(keys))
        self.assertEqual({key: Path(record[key]).read_bytes() for key in keys}, before)
        self.assertEqual(snapshot_digest(read_json(Path(record["snapshot_artifact"]))), record["snapshot_digest"])
        self.assertEqual(read_json(Path(record["artifact"]))["dispatch_id"], record["dispatch_id"])
        self.assertEqual(result["accepted"]["greet"]["verification"], record["verification"])

    def test_changed_candidate_invalidates_pending_review_and_requires_new_worker(self):
        def unavailable_once(backend, kwargs, packet, result):
            if kwargs["kind"] == "review" and sum(call["kind"] == "review" for call in backend.calls) == 1:
                raise HarnessError("Reviewer service unavailable")

        backend = RecordingBackend(unavailable_once)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", self.plan())
        old_pending = deepcopy(engine.run["pending_task"])
        old_evidence = Path(old_pending["verification"]).read_bytes()
        with (engine.worktree / "hello.py").open("a") as output:
            output.write("# modification after verification\n")
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["attempts"], {"greet": 2})
        self.assertEqual(sum(result["attempts"].values()), 2)
        self.assertEqual(sum(call["role"] == "worker" for call in backend.calls), 2)
        self.assertEqual(len(self.task_checks(result)), 2)
        self.assertNotEqual(result["accepted"]["greet"]["verification"], old_pending["verification"])
        self.assertEqual(Path(old_pending["verification"]).read_bytes(), old_evidence)
        self.assertNotIn("pending_task", result)
        self.assertNotIn("modification after verification", (engine.worktree / "hello.py").read_text())

    def test_scope_leftovers_stop_resume_before_model_or_budget_until_manual_cleanup(self):
        def out_of_scope_once(backend, kwargs, packet, result):
            if kwargs["role"] == "worker" and sum(call["role"] == "worker" for call in backend.calls) == 1:
                (kwargs["cwd"] / "outside.txt").write_text("Preserve this evidence until the operator inspects it")

        backend = RecordingBackend(out_of_scope_once)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", self.plan())
        calls = list(backend.calls)
        dispatches = deepcopy(engine.run["dispatches"])
        for _ in range(2):
            resumed = self.engine(backend)
            with self.assertRaises(HarnessError) as caught:
                resumed.resume(engine.run["id"])
            assert_stop(self, caught.exception, "scope_violation", "candidate_outside_scope",
                        data={"path": "outside.txt"}, source={"task_id": "greet"})
            self.assertEqual(resumed.run["attempts"], {"greet": 1})
            self.assertEqual(sum(resumed.run["attempts"].values()), 1)
            self.assertEqual(resumed.run["agent_dispatches"], 1)
            self.assertEqual(resumed.run["dispatches"], dispatches)
            self.assertEqual(backend.calls, calls)
        self.assertTrue((engine.worktree / "outside.txt").exists())
        (engine.worktree / "outside.txt").unlink()
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["attempts"], {"greet": 2})
        self.assertEqual(sum(call["role"] == "worker" for call in backend.calls), 2)
        self.assertTrue(git.clean(engine.worktree))

    def test_planning_cli_failure_does_not_pollute_worker_feedback_or_force_dispatch_commander(self):
        def unavailable_once(backend, kwargs, packet, result):
            if trigger_kind(kwargs, packet) == "plan" and len(backend.calls) == 1:
                raise HarnessError("Planning service unavailable")

        backend = RecordingBackend(unavailable_once)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet")
        assert_stop(self, caught.exception, "provider_failure", "unknown",
                    data={"role": "commander"}, source={"dispatch_id": backend.requests[-1]["dispatch_id"],
                                                      "task_id": "run"})
        self.assertEqual(sum(engine.run["attempts"].values()), 0)
        self.assertEqual(engine.run["tasks"], [])
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(sum(result["attempts"].values()), 1)
        decides = [call["packet"]["trigger"]["kind"] for call in backend.calls if call["kind"] == "decide"]
        self.assertEqual(decides, ["plan", "plan"])
        worker = next(call for call in backend.calls if call["role"] == "worker")
        self.assertIsNone(worker["packet"]["feedback"])
        self.assertEqual(result["agent_dispatches"], len(backend.requests))

    def test_decide_cli_failures_consume_only_the_dispatch_budget(self):
        def fail_replan(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                result.update(status="blocked", blocker_kind="task", blockers=["Need prerequisite"], summary="Needs preparation")
            elif trigger_kind(kwargs, packet) == "task":
                raise HarnessError("Replanning service unavailable")

        self.config.data["runtime"]["max_agent_dispatches"] = 3
        backend = RecordingBackend(fail_replan)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "provider_failure", "unknown",
                    data={"role": "commander"}, source={"dispatch_id": backend.requests[-1]["dispatch_id"],
                                                      "task_id": "run"})
        self.assertEqual(len(engine.run["plan_history"]), 1)
        resumed = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            resumed.resume(engine.run["id"])
        assert_stop(self, caught.exception, "provider_failure", "unknown",
                    data={"role": "commander"}, source={"dispatch_id": backend.requests[-1]["dispatch_id"],
                                                      "task_id": "run"})
        expected_dispatches = 3
        self.assertEqual(resumed.run["agent_dispatches"], expected_dispatches)
        self.assertEqual(resumed.run["tasks"], self.plan()["tasks"])
        self.assertEqual(len(resumed.run["plan_history"]), 1)
        calls = list(backend.calls)
        again = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            again.resume(engine.run["id"])
        assert_stop(self, caught.exception, "budget", "agent_dispatches",
                    data={"limit_key": "max_agent_dispatches", "used": 3, "limit": 3})
        self.assertEqual(again.run["agent_dispatches"], expected_dispatches)
        self.assertEqual(len(again.run["plan_history"]), 1)
        self.assertEqual(again.run["attempts"], {"greet": 1})
        self.assertEqual(backend.calls, calls)
        self.assertEqual(len({request["dispatch_id"] for request in backend.requests}), expected_dispatches)

    def test_replan_unknown_skill_is_redone_within_the_dispatch_budget(self):
        def unknown_skill(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                result.update(status="blocked", blocker_kind="task", blockers=["Need prerequisite"], summary="Needs preparation")
            elif trigger_kind(kwargs, packet) == "task":
                task = deepcopy(packet["original_tasks"][0])
                task.update(id="prepare", skills=["missing-business-skill"])
                revised(result, packet, "Add prerequisite", new_tasks=[task], selected="prepare", updates=[update(packet["original_tasks"][0], deps=["prepare"])])

        self.config.data["runtime"]["max_agent_dispatches"] = 3
        backend = RecordingBackend(unknown_skill)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        replans = [d for d in engine.run["dispatches"] if d.get("kind") == "decide"]
        assert_stop(self, caught.exception, "invalid_output", "redo_exhausted", data={"role": "commander"},
                    source={"dispatch_id": replans[-1]["id"], **replans[-1]["invalid_output"]})
        # Unknown skills have no structured reason at the plan validator.
        self.assertIn("不存在的 skill", str(caught.exception.__cause__.__cause__))
        self.assertEqual([d["status"] for d in replans], ["invalid", "invalid"])
        self.assertEqual(replans[1]["retry_of"], replans[0]["id"])
        self.assertEqual(engine.run["agent_dispatches"], 3)
        self.assertEqual(engine.run["tasks"], self.plan()["tasks"])
        self.assertEqual(len(engine.run["plan_history"]), 1)
        calls = list(backend.calls)
        again = self.engine(backend)
        # The new request a resume would make needs a dispatch the budget no longer has.
        with self.assertRaises(HarnessError) as caught:
            again.resume(engine.run["id"])
        assert_stop(self, caught.exception, "budget", "agent_dispatches",
                    data={"limit_key": "max_agent_dispatches", "used": 3, "limit": 3})
        self.assertEqual(again.run["agent_dispatches"], 3)
        self.assertEqual(len(again.run["plan_history"]), 1)
        self.assertEqual(again.run["attempts"], {"greet": 1})
        self.assertEqual(backend.calls, calls)
        self.assertEqual(len({request["dispatch_id"] for request in backend.requests}), 3)

    def test_increasing_dispatch_budget_resumes_corrective_decision_without_rerolling_rejection(self):
        def corrective(backend, kwargs, packet, result):
            if kwargs["kind"] == "final_review" and sum(call["kind"] == "final_review" for call in backend.calls) == 1:
                set_review(result, [finding()])
            elif trigger_kind(kwargs, packet) == "final":
                task = deepcopy(packet["original_tasks"][0])
                task.update(id="correct", title="Fix final review finding", depends_on=["greet"])
                revised(result, packet, "Address the saved rejection", new_tasks=[task])
            elif kwargs["role"] == "worker" and kwargs["task"]["id"] == "correct":
                with (kwargs["cwd"] / "hello.py").open("a") as output:
                    output.write("# independently reviewed correction\n")

        # worker, task review and final review use the whole budget; the decision cannot start.
        self.config.data["runtime"]["max_agent_dispatches"] = 3
        backend = RecordingBackend(corrective)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "budget", "agent_dispatches",
                    data={"limit_key": "max_agent_dispatches", "used": 3, "limit": 3})
        self.assertEqual(engine.run["final_history"][-1]["status"], "rejected")
        calls = list(backend.calls)
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"])
        assert_stop(self, caught.exception, "budget", "agent_dispatches",
                    data={"limit_key": "max_agent_dispatches", "used": 3, "limit": 3})
        self.assertEqual(backend.calls, calls)
        result = self.engine(backend).resume(engine.run["id"],
            **self.raise_resume_limits({"max_agent_dispatches": 200}))
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(result["plan_history"]), 2)
        self.assertEqual(set(result["accepted"]), {"greet", "correct"})
        self.assertEqual([record["status"] for record in result["final_history"]], ["rejected", "approved"])
        self.assertNotEqual(result["final_history"][0]["head"], result["final_history"][1]["head"])
        resumed_calls = backend.calls[len(calls):]
        self.assertEqual((resumed_calls[0]["kind"], resumed_calls[0]["packet"]["trigger"]["kind"]), ("decide", "final"))
        self.assertEqual(sum(call["kind"] == "final_review" for call in resumed_calls), 1)
