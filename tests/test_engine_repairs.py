import signal
import copy
import json
import re
import sys
from pathlib import Path
from unittest.mock import patch

from harness import git, stops
from harness.recovery import snapshot_digest
from harness.memory import Memory
from harness.util import HarnessError, read_json, write_json
from test_harness import assert_stop, RepoCase, ROOT, crash_after_save, no_command_exit
from test_runtime_changes import ScriptedBackend, finding, revised, set_review, trigger_kind, update


class RecordingBackend(ScriptedBackend):
    """Record actual dispatch contracts while simulating only model responses."""

    def __init__(self, change=None):
        super().__init__(change)
        self.requests = []

    def invoke(self, **kwargs):
        self.requests.append({
            "role": kwargs["role"], "kind": kwargs["kind"], "model": copy.deepcopy(kwargs["model"]),
            "dispatch_id": kwargs["schema"]["properties"]["dispatch_id"]["enum"][0],
            "job": kwargs["job"], "prompt": kwargs["prompt"],
        })
        result = super().invoke(**kwargs)
        write_json(kwargs["job"] / "response.json", result)
        return result


class EngineRepairsTests(RepoCase):
    def plan(self):
        return read_json(ROOT / "examples" / "plan.json")

    def stop_at_acceptance(self, backend):
        """The controller dies right after the approval is saved as pending_acceptance."""
        engine = self.engine(backend)
        crash, state = crash_after_save(engine, lambda run: "pending_acceptance" in run)
        with crash, self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", self.plan())
        self.assertTrue(state["fired"])
        saved = read_json(engine.directory / "state.json")
        self.assertIn("pending_acceptance", saved)
        self.assertEqual(saved["accepted"], {})
        return engine

    def test_invalid_worker_output_gets_a_fresh_dispatch_with_the_same_model_and_budget(self):
        def malformed(backend, kwargs, packet, result):
            if kwargs["role"] == "worker" and sum(c["role"] == "worker" for c in backend.calls) == 1:
                result["summary"] = "x" * 32001
        backend = RecordingBackend(malformed)
        engine = self.engine(backend)
        result = engine.start("Implement greet", self.plan())
        self.assertEqual(result["status"], "completed")
        workers = [request for request in backend.requests if request["role"] == "worker"]
        self.assertEqual(len(workers), 2)
        self.assertNotEqual(workers[0]["dispatch_id"], workers[1]["dispatch_id"])
        self.assertNotEqual(workers[0]["job"], workers[1]["job"])
        self.assertEqual([request["model"] for request in workers], [self.config.role("worker")] * 2)
        self.assertEqual(result["attempts"], {"greet": 2})
        self.assertEqual(sum(result["attempts"].values()), 2)
        first = next(d for d in result["dispatches"] if d["role"] == "worker")
        self.assertEqual((first["id"], first["status"]), (workers[0]["dispatch_id"], "invalid"))
        # The invalid original stays as evidence; the next attempt is not a correction of it.
        self.assertEqual(len(read_json(Path(first["invalid_output"]["artifact"]))["summary"]), 32001)
        self.assertNotIn("previous_invalid", [c for c in backend.calls if c["role"] == "worker"][1]["packet"])
        self.assertEqual(result["accepted"]["greet"]["verification"],
                         str(engine.services.verification.verification_directory("greet", 2) / "results.json"))

    def test_invalid_worker_output_cannot_exceed_task_or_dispatch_budget(self):
        def malformed(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                result["summary"] = "x" * 32001
        for limit in ("max_attempts", "max_agent_dispatches"):
            with self.subTest(limit=limit):
                self.config.data["runtime"]["max_attempts"] = 3
                self.config.data["runtime"]["max_agent_dispatches"] = 200
                self.config.data["runtime"][limit] = 1
                backend = RecordingBackend(malformed)
                engine = self.engine(backend)
                with self.assertRaises(HarnessError):
                    engine.start("Implement greet", self.plan())
                self.assertEqual(sum(engine.run["attempts"].values()), 1)
                self.assertEqual(sum(call["role"] == "worker" for call in backend.calls), 1)
                worker = next(d for d in engine.run["dispatches"] if d["role"] == "worker")
                self.assertEqual(worker["status"], "invalid")

    def test_identity_scope_semantic_and_review_errors_are_never_accepted(self):
        for mode in ("identity", "scope", "worker_state", "memory_approval"):
            def invalid(backend, kwargs, packet, result):
                if kwargs["role"] == "worker" and mode != "memory_approval":
                    result["summary"] = "x" * 32001
                    if mode == "identity":
                        result["dispatch_id"] = "previous-dispatch"
                    elif mode == "scope":
                        (kwargs["cwd"] / "outside.txt").write_text("not authorized\n")
                    else:
                        result["blocker_kind"] = "environment"
                elif kwargs["kind"] == "review" and mode == "memory_approval":
                    result.update(summary="x" * 4001, approved_memory_keys=["unproposed"])
            with self.subTest(mode=mode):
                backend = RecordingBackend(invalid)
                engine = self.engine(backend)
                with self.assertRaises(HarnessError) as caught:
                    engine.start("Implement greet", self.plan())
                self.assertEqual(engine.run["accepted"], {})
                workers = [d for d in engine.run["dispatches"] if d["role"] == "worker" and d.get("invoked")]
                reviews = [d for d in engine.run["dispatches"] if d.get("kind") == "review" and d.get("invoked")]
                if mode in ("identity", "worker_state"):
                    assert_stop(self, caught.exception, "budget", "task_attempts",
                                source={"task_id": "greet"}, data={"used": len(workers)})
                    # Each invalid output spends one attempt; none is reviewed.
                    self.assertEqual(len(workers), self.config.data["runtime"]["max_attempts"])
                    self.assertTrue(all(d["status"] == "invalid" for d in workers))
                    self.assertEqual(reviews, [])
                elif mode == "scope":
                    assert_stop(self, caught.exception, "scope_violation", "candidate_outside_scope",
                                source={"task_id": "greet"}, data={"path": "outside.txt"})
                    # A scope violation is not an invalid output: it stops without redo.
                    self.assertEqual([(d["status"], d["worker_receipt_consumed"]) for d in workers],
                                     [("failed", "scope_rejected")])
                else:
                    assert_stop(self, caught.exception, "invalid_output", "redo_exhausted",
                                source={"dispatch_id": reviews[-1]["id"], "task_id": "greet"},
                                data={"role": "reviewer"})
                    self.assertEqual([d["status"] for d in reviews], ["invalid", "invalid"])
                    self.assertEqual(reviews[1]["retry_of"], reviews[0]["id"])
                self.assertEqual(git.head(engine.worktree), engine.run["base_commit"])

    def test_invalid_review_rejection_is_redone_before_any_rework(self):
        def reject_twice(backend, kwargs, packet, result):
            if kwargs["kind"] == "review":
                count = sum(call["kind"] == "review" for call in backend.calls)
                if count <= 2:
                    set_review(result, [{**finding(), "id": f"review-{count}"}])
                    if count == 1:
                        result["summary"] = "x" * 4001
        backend = RecordingBackend(reject_twice)
        engine = self.engine(backend)
        result = engine.start("Implement greet", self.plan())
        self.assertEqual(result["status"], "completed")
        # The invalid rejection is redone on its candidate; only the redo's valid rejection reaches a worker.
        self.assertEqual([call["role"] for call in backend.calls if call["kind"] in ("implement", "review")],
                         ["worker", "reviewer", "reviewer", "worker", "reviewer"])
        self.assertEqual(result["attempts"], {"greet": 2})
        invalid, redo, _ = [d for d in result["dispatches"] if d.get("kind") == "review"]
        self.assertEqual((invalid["status"], redo["retry_of"]), ("invalid", invalid["id"]))
        workers = [call for call in backend.calls if call["role"] == "worker"]
        self.assertEqual([row["label"] for row in workers[1]["packet"]["required_findings"]], ["review-2"])
        self.assertEqual([record["review_source"]["dispatch_id"] for record in result["review_history"]["greet"]][:1],
                         [redo["id"]])

    def test_invalid_blocked_worker_keeps_its_route_without_another_worker(self):
        for blocker_kind in ("environment", "task"):
            def blocked(backend, kwargs, packet, result):
                if kwargs["role"] == "worker":
                    result.update(status="blocked", blocker_kind=blocker_kind,
                                  blockers=["Required capability is missing"], summary="x" * 32001)
            with self.subTest(blocker_kind=blocker_kind):
                backend = RecordingBackend(blocked)
                engine = self.engine(backend)
                with self.assertRaises(HarnessError) as caught:
                    engine.start("Implement greet", self.plan())
                worker = next(d for d in engine.run["dispatches"] if d["role"] == "worker")
                if blocker_kind == "environment":
                    assert_stop(self, caught.exception, "environment", "worker_blocked",
                                source={"dispatch_id": worker["id"], "task_id": "greet"},
                                data={"invalid_output": True})
                else:
                    request = engine.run["decision_requests"][-1]
                    assert_stop(self, caught.exception, "operator_decision", "answer_required",
                                source={"request_id": request["id"], "task_id": "greet"},
                                data={"request_kind": "commander"})
                self.assertEqual((worker["status"], worker["worker_outcome"]), ("invalid_blocked", blocker_kind + "_blocked"))
                self.assertNotIn("attempt_exemption", worker)
                self.assertEqual(sum(engine.run["attempts"].values()), 1)
                self.assertEqual(sum(call["kind"] == "decide" for call in backend.calls),
                                 0 if blocker_kind == "environment" else 1)
                self.assertEqual(sum(call["role"] == "worker" for call in backend.calls), 1)

    def test_three_loud_failures_reach_repair_within_context_budget_and_keep_logs(self):
        command_count = 3
        stream_chars = 24_000
        excerpt_chars = 500
        filler = {"stdout": "~", "stderr": "^"}
        script = ("import sys; from hello import greet; "
                  "ok = greet('Ada') == 'Hello, Ada!'; "
                  f"print({filler['stdout']!r} * {stream_chars} if not ok else 'pass'); "
                  f"print({filler['stderr']!r} * {stream_chars} if not ok else '', file=sys.stderr); "
                  "sys.exit(0 if ok else 1)")
        self.config.data["verification"]["commands"] = [
            {"cwd": ".", "argv": [sys.executable, "-c", script]} for _ in range(command_count)
        ]

        def fail_first(backend, kwargs, packet, result):
            if kwargs["role"] == "worker" and sum(c["role"] == "worker" for c in backend.calls) == 1:
                (kwargs["cwd"] / "hello.py").write_text('def greet(name):\n    return "wrong"\n')

        backend = RecordingBackend(fail_first)
        engine = self.engine(backend)
        result = engine.start("Implement greet", self.plan())
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["attempts"], {"greet": 2})
        workers = [call for call in backend.calls if call["role"] == "worker"]
        self.assertEqual(len(workers), 2)
        self.assertEqual(workers[1]["packet"]["task"], self.plan()["tasks"][0])
        checks = workers[1]["packet"]["feedback"]["verification"]
        self.assertEqual(len(checks), command_count)
        self.assertEqual([check["exit_code"] for check in checks], [1] * command_count)
        raw_output_chars = 0
        for check in checks:
            self.assertLessEqual(len(check["stdout"]) + len(check["stderr"]), excerpt_chars)
            self.assertTrue(check["output_truncated"])
            for stream, char in filler.items():
                path = Path(check["log"]).with_suffix(f".{stream}")
                output = path.read_bytes()
                self.assertTrue(output == (char * stream_chars + "\n").encode("ascii"), str(path))
                raw_output_chars += len(output) - 1
        # The ASCII filler alone would overflow the real dispatch gate as required context.
        budget = engine.context.limits().value("context_chars")
        self.assertGreater(raw_output_chars, budget)
        self.assertEqual(
            [(request["role"], request["kind"]) for request in backend.requests],
            [("worker", "implement"), ("commander", "decide"), ("worker", "implement"),
             ("reviewer", "review"), ("reviewer", "final_review")],
        )
        for request in backend.requests:
            with self.subTest(role=request["role"], kind=request["kind"], dispatch=request["dispatch_id"]):
                # Isolated punctuation includes the command's literals. Runs identify the output.
                filler_chars = sum(len(run) for run in re.findall(r"~{8,}|\^{8,}", request["prompt"]))
                self.assertLessEqual(filler_chars, command_count * excerpt_chars)
        first_attempt = engine.services.verification.verification_directory("greet", 1) / "results.json"
        self.assertEqual(len(read_json(first_attempt)), command_count)

    def test_only_independently_reviewed_summary_enters_accepted_memory(self):
        worker_claim = "UNVERIFIED: a remote production deployment succeeded"
        reviewed = "The greeting function satisfies the local acceptance test."
        def summaries(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                result["summary"] = worker_claim
            elif kwargs["kind"] == "review":
                result["summary"] = reviewed
        backend = RecordingBackend(summaries)
        engine = self.engine(backend)
        result = engine.start("Implement greet", self.plan())
        self.assertEqual(result["accepted"]["greet"]["summary"], reviewed)
        self.assertEqual(result["accepted"]["greet"]["summary_source"], "reviewer")
        memories = engine.memory.export()
        self.assertEqual(len(memories), 1)
        self.assertEqual(memories[0]["overview"], reviewed)
        self.assertNotIn(worker_claim, json.dumps(memories))
        for request in backend.requests:
            if request["role"] == "reviewer":
                self.assertNotIn(worker_claim, request["prompt"])

    def test_acceptance_window_resumes_same_candidate_without_repeating_agents(self):
        backend = RecordingBackend()
        engine = self.stop_at_acceptance(backend)
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(sum(call["role"] == "worker" for call in backend.calls), 1)
        self.assertEqual(sum(call["kind"] == "review" for call in backend.calls), 1)
        self.assertEqual(sum(result["attempts"].values()), 1)
        self.assertEqual(sum(d["role"] == "verification" and d["task_id"] == "greet" for d in result["dispatches"]), 1)
        self.assertNotIn("pending_acceptance", result)

    def test_changed_pending_candidate_requires_new_validation_and_review(self):
        backend = RecordingBackend()
        engine = self.stop_at_acceptance(backend)
        with (engine.worktree / "hello.py").open("a") as file:
            file.write("# change while acceptance was pending\n")
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        workers = [call for call in backend.calls if call["role"] == "worker"]
        self.assertEqual(len(workers), 2)
        self.assertIn("acceptance", workers[1]["packet"]["feedback"])
        self.assertEqual(sum(call["kind"] == "review" for call in backend.calls), 2)
        self.assertEqual(sum(d["role"] == "verification" and d["task_id"] == "greet" for d in result["dispatches"]), 2)
        self.assertEqual(len(result["review_history"]["greet"]), 2)

    def test_runtime_failure_is_blocked_and_operator_interrupt_is_interrupted(self):
        for error, expected in ((ValueError("bad runtime value"), "blocked"), (KeyboardInterrupt(), "interrupted")):
            def fail(backend, kwargs, packet, result):
                if kwargs["role"] == "worker":
                    raise error
            with self.subTest(error=type(error).__name__):
                engine = self.engine(RecordingBackend(fail))
                with self.assertRaises(type(error)):
                    engine.start("Implement greet", self.plan())
                state = read_json(engine.directory / "state.json")
                self.assertEqual(state["status"], expected)
                if expected == "interrupted":
                    self.assertEqual((state["stop"]["kind"], state["stop"]["reason"]), ("interrupted", "signal"))
                else:
                    self.assertEqual((state["stop"]["kind"], state["stop"]["reason"], state["stop"]["data"]["error_type"]),
                                     ("unclassified", "unexpected_exception", "ValueError"))
                    # Row unclassified-exception: no recovery action is guessed.
                    no_command_exit(self, stops.project_ledger(state), ("unclassified", "unexpected_exception"))

    def test_real_verification_timeout_records_feedback_then_repairs(self):
        self.config.data["runtime"]["verify_timeout_seconds"] = 1
        self.config.data["verification"]["commands"] = [{"cwd": ".", "argv": [sys.executable, "-c",
            "from hello import greet; print('starting check', flush=True); assert greet('Ada') == 'Hello, Ada!'"]}]
        def slow_first(backend, kwargs, packet, result):
            if kwargs["role"] == "worker" and sum(c["role"] == "worker" for c in backend.calls) == 1:
                (kwargs["cwd"] / "hello.py").write_text(
                    "import time\ndef greet(name):\n    time.sleep(5)\n    return f'Hello, {name}!'\n")
        backend = RecordingBackend(slow_first)
        engine = self.engine(backend)
        result = engine.start("Implement greet", self.plan())
        self.assertEqual(result["status"], "completed")
        timeout = next(dispatch for dispatch in result["dispatches"] if dispatch["status"] == "timed_out")
        self.assertTrue(timeout["exit_confirmed"])
        checks = read_json(engine.services.verification.verification_directory("greet", 1) / "results.json")
        self.assertEqual(checks[0]["exit_code"], -signal.SIGTERM)
        self.assertEqual(checks[0]["termination_reason"], "timeout")
        self.assertEqual(checks[0]["status"], "timed_out")
        self.assertTrue(checks[0]["timed_out"])
        workers = [call for call in backend.calls if call["role"] == "worker"]
        self.assertTrue(workers[1]["packet"]["feedback"]["verification"][0]["timed_out"])
        self.assertIn("starting check", checks[0]["stdout"])
        self.assertFalse(any(dispatch["status"] == "running" for dispatch in result["dispatches"]))

    def test_verifier_generated_untracked_file_blocks_with_file_diagnostics(self):
        self.config.data["verification"]["commands"] = [{"cwd": ".", "argv": [sys.executable, "-c",
            "from pathlib import Path; Path('.coverage').write_bytes(b'generated coverage')"]}]
        backend = RecordingBackend()
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", self.plan())
        self.assertEqual(engine.run["status"], "blocked")
        self.assertEqual(engine.run["accepted"], {})
        self.assertFalse(any(call["role"] == "reviewer" for call in backend.calls))
        changes = engine.run["feedback"]["verification_changes"]
        self.assertEqual(changes["added"], [".coverage"])
        self.assertEqual(changes["modified"], [])
        self.assertEqual(read_json(Path(changes["artifact"]))["added"], [".coverage"])
        self.assertTrue((engine.worktree / ".coverage").exists())
        self.assertEqual(engine.run["feedback"]["verification"][0]["exit_code"], 0)

    def test_worktree_creation_failure_persists_blocked_checkpoint(self):
        engine = self.engine(RecordingBackend())
        original = git.git
        def fail_creation(repo, *args, **kwargs):
            if args[:2] == ("worktree", "add"):
                raise OSError("worktree directory unavailable")
            return original(repo, *args, **kwargs)
        with patch("harness.git.git", side_effect=fail_creation), self.assertRaises(OSError):
            engine.start("Implement greet", self.plan())
        state = read_json(engine.directory / "state.json")
        self.assertEqual(state["status"], "blocked")
        self.assertEqual((state["stop"]["kind"], state["stop"]["reason"], state["stop"]["data"]["error_type"]),
                         ("runtime_failure", "io", "OSError"))
        # Row runtime-io: no command exit to run; the diagnosis does not suggest restoring bytes.
        no_command_exit(self, stops.project_ledger(state), ("runtime_failure", "io"))
        self.assertNotIn("恢复原字节", stops.project_ledger(state)["title"])
        self.assertEqual(state["dispatches"], [])
        self.assertEqual(read_json(engine.directory / "handoff.json")["status"], "blocked")

    def test_landed_revision_survives_archive_failure_without_new_commander(self):
        def replan(backend, kwargs, packet, result):
            if kwargs["role"] == "worker" and sum(c["role"] == "worker" for c in backend.calls) == 1:
                result.update(status="blocked", blocker_kind="task", blockers=["Need a clearer prerequisite"], summary="Blocked")
            elif trigger_kind(kwargs, packet) == "task" and (packet["trigger"]["feedback"] or {}).get("worker"):
                prerequisite = copy.deepcopy(self.plan()["tasks"][0])
                prerequisite.update(id="prerequisite", title="Resolve prerequisite")
                revised(result, packet, "Resolve prerequisite work", new_tasks=[prerequisite], selected="prerequisite", updates=[
                    update(self.plan()["tasks"][0], deps=["prerequisite"])])
        backend = RecordingBackend(replan)
        engine = self.engine(backend)
        failure = HarnessError("archive unavailable")

        def fail_archive(repo, expected_head, archive, owned_root, **kwargs):
            archive.mkdir(parents=True)
            (archive / "partial-evidence").write_text("preserve this failed attempt")
            raise failure
        with patch("harness.git.archive_and_reset", side_effect=fail_archive), self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        self.assertIs(caught.exception, failure)
        saved = read_json(engine.directory / "state.json")
        self.assertEqual(saved["pending_revision"]["revision"], 1)
        self.assertEqual(len(saved["plan_history"]), 1)
        self.assertEqual(sum(saved["attempts"].values()), 1)
        self.assertTrue((engine.worktree / "hello.py").exists())
        decides = sum(call["kind"] == "decide" for call in backend.calls)
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(result["plan_history"]), 2)
        # The landed revision is published without a new decide; only greet's later selection is one.
        self.assertEqual(sum(call["kind"] == "decide" for call in backend.calls), decides + 1)
        self.assertEqual(sum(result["attempts"].values()), 3)
        self.assertNotIn("pending_revision", result)
        self.assertEqual((engine.directory / "recovery/revision-1/partial-evidence").read_text(), "preserve this failed attempt")
        self.assertEqual(len(list((engine.directory / "recovery").glob("revision-1-*/restored.json"))), 1)

    def test_unknown_skill_stops_before_worker_dispatch(self):
        plan = self.plan()
        plan["tasks"][0]["skills"] = ["missing-skill"]
        backend = RecordingBackend()
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", plan)
        self.assertEqual(backend.calls, [])
        self.assertIsNone(engine.run)
        self.assertFalse((engine.state / "runs").exists())
        self.assertFalse((engine.state / "worktrees").exists())

    def test_final_history_stores_digest_and_external_snapshot(self):
        engine = self.engine(RecordingBackend())
        result = engine.start("Implement greet", self.plan())
        for record in result["final_history"]:
            self.assertNotIn("snapshot", record)
            self.assertNotIn("files", record)
            snapshot = read_json(Path(record["snapshot_artifact"]))
            self.assertIn("hello.py", snapshot["files"])
            self.assertEqual(record["snapshot_digest"], snapshot_digest(snapshot))
        handoff = read_json(engine.directory / "handoff.json")
        self.assertEqual(handoff["final_history"], result["final_history"])

    def test_candidate_change_during_acceptance_prechecks_invalidates_the_approval(self):
        backend = RecordingBackend()
        engine = self.engine(backend)
        validate = Memory.validate_record
        changed = []

        def change_after_precheck(*args, **kwargs):
            # An outside edit while acceptance runs its record precheck.
            result = validate(*args, **kwargs)
            if not changed and "pending_acceptance" in engine.run:
                changed.append(True)
                with (engine.worktree / "hello.py").open("a") as stream:
                    stream.write("# changed during acceptance prechecks\n")
            return result
        with patch.object(Memory, "validate_record", side_effect=change_after_precheck):
            result = engine.start("Implement greet", self.plan())
        self.assertTrue(changed)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["review_history"]["greet"][0].get("status"), "invalidated")
        self.assertEqual(sum(call["role"] == "worker" for call in backend.calls), 2)
        self.assertEqual(sum(call["kind"] == "review" for call in backend.calls), 2)
        committed = git.git(engine.worktree, "show", result["accepted"]["greet"]["commit"] + ":hello.py")
        self.assertNotIn("changed during acceptance prechecks", committed)


if __name__ == "__main__":
    import unittest
    unittest.main()
