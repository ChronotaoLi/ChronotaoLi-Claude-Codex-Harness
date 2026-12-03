"""Waits preserve task work budgets, never erase actual invocation accounting."""
import copy
from pathlib import Path
from unittest.mock import patch

from harness import budgets, git, stops
from harness.budgets import work_attempts
from harness.cli import status_summary
from harness.util import HarnessError, read_json, write_json
from test_harness import ROOT, RepoCase, after_role_input, assert_stop
from test_runtime_changes import ScriptedBackend, finding, set_review


class WorkAttemptBudgetTests(RepoCase):
    def start_blocked(self, kind="environment", *, malformed=False):
        self.config.data["runtime"]["max_attempts"] = 1

        def block_first(backend, kwargs, packet, result):
            if kwargs["role"] == "worker" and sum(c["role"] == "worker" for c in backend.calls) == 1:
                result.update(status="blocked", blocker_kind=kind, blockers=["Wait for prerequisite"])
                if malformed:
                    result["summary"] = "x" * 32001

        backend = ScriptedBackend(block_first)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", read_json(ROOT / "examples" / "plan.json"))
        return engine, backend

    def test_exemption_validation_io_failure_keeps_invocation_charged(self):
        def block(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                result.update(status="blocked", blocker_kind="environment", blockers=["Wait for prerequisite"])

        engine = self.engine(ScriptedBackend(block))
        error = OSError(5, "exemption source I/O failed")
        exemptions_during_validation = []

        def fail_source_read(files, exemption, label):
            worker, = [entry for entry in engine.run["dispatches"] if entry["role"] == "worker"]
            exemptions_during_validation.append(worker.get("attempt_exemption"))
            raise error

        with patch.object(budgets, "bound_result", side_effect=fail_source_read):
            with self.assertRaises(OSError) as blocked:
                engine.start("Implement greet", read_json(ROOT / "examples" / "plan.json"))
        self.assertIs(blocked.exception, error)
        self.assertEqual(exemptions_during_validation, [None])
        self.assertEqual((stops.of(error)["kind"], stops.of(error)["reason"]), ("runtime_failure", "io"))
        worker, = [entry for entry in engine.run["dispatches"] if entry["role"] == "worker"]
        self.assertNotIn("attempt_exemption", worker)
        saved = read_json(engine.directory / "state.json")
        self.assertEqual(work_attempts(saved), {"greet": 1})
        self.assertEqual((saved["stop"]["kind"], saved["stop"]["reason"]), ("runtime_failure", "io"))
        self.assertEqual(next(iter(saved["worker_receipts"].values()))["phase"], "sealed")

    def test_environment_wait_preserves_work_budget_and_every_invocation(self):
        engine, backend = self.start_blocked()
        before = read_json(engine.directory / "state.json")
        self.assertEqual(before["attempts"], {"greet": 1})
        self.assertEqual(work_attempts(before), {"greet": 0})
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["attempts"], {"greet": 2})
        self.assertEqual(sum(result["attempts"].values()), 2)
        self.assertEqual(work_attempts(result), {"greet": 1})
        self.assertEqual(result["agent_dispatches"], len(backend.calls))
        workers = [d for d in result["dispatches"] if d["role"] == "worker"]
        self.assertEqual(len({d["id"] for d in workers}), 2)
        self.assertTrue(any(c["kind"] == "review" for c in backend.calls))
        self.assertTrue(any(c["kind"] == "final_review" for c in backend.calls))
        task = status_summary(result)["budgets"]["tasks"]["greet"]
        self.assertEqual((task["used"], task["exempt"], task["interrupted"]), (1, 1, 0))

    def test_operator_wait_still_requires_an_explicit_decision(self):
        engine, backend = self.start_blocked("operator")
        before = read_json(engine.directory / "state.json")
        self.assertEqual(work_attempts(before), {"greet": 0})
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"])
        assert_stop(self, caught.exception, "operator_decision", "answer_required",
                    data={"request_kind": "worker", "findings_open": False},
                    source={"task_id": "greet", "request_id": engine.run["decision_requests"][-1]["id"]})
        self.assertEqual(len(backend.calls), 1)
        request = before["decision_requests"][0]
        answer = self.repo / "decision.json"
        write_json(answer, {"schema_version": 1, "request_id": request["id"], "task_id": "greet",
                            "decision": "continue", "summary": "Continue with the original task"})
        result = self.engine(backend).resume(engine.run["id"], operator_decision=answer)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(sum(result["attempts"].values()), 2)
        self.assertEqual(work_attempts(result), {"greet": 1})

    def test_wait_does_not_exempt_dispatch_limit(self):
        self.config.data["runtime"]["max_agent_dispatches"] = 1
        engine, backend = self.start_blocked()
        before = read_json(engine.directory / "state.json")
        self.assertEqual((before["agent_dispatches"], work_attempts(before)), (1, {"greet": 0}))
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"])
        assert_stop(self, caught.exception, "budget", "agent_dispatches",
                    data={"limit_key": "max_agent_dispatches", "limit": 1, "used": 1})
        self.assertEqual(len(backend.calls), 1)
        result = self.engine(backend).resume(engine.run["id"],
            **self.raise_resume_limits({"max_agent_dispatches": 200}))
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["agent_dispatches"], len(backend.calls))

    def test_real_rework_still_exhausts_task_budget_after_environment_wait(self):
        engine, backend = self.start_blocked()

        def reject(backend, kwargs, packet, result):
            if kwargs["kind"] == "review":
                set_review(result, [finding()])

        backend.change = reject
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"])
        assert_stop(self, caught.exception, "budget", "task_attempts",
                    data={"limit": 1, "used": 1},
                    source={"task_id": "greet"})
        state = read_json(engine.directory / "state.json")
        self.assertEqual(state["attempts"], {"greet": 2})
        self.assertEqual(work_attempts(state), {"greet": 1})
        self.assertEqual(state["accepted"], {})
        self.assertEqual(len(state["review_history"]["greet"]), 1)

    def test_malformed_blocker_is_not_a_budget_exemption(self):
        engine, backend = self.start_blocked(malformed=True)
        self.assertEqual(work_attempts(engine.run), {"greet": 1})
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"])
        assert_stop(self, caught.exception, "budget", "task_attempts",
                    data={"limit": 1, "used": 1},
                    source={"task_id": "greet"})
        self.assertEqual(len(backend.calls), 1)

    def test_missing_attempt_counters_reject_resume_without_reset_or_calls(self):
        engine, backend = self.start_blocked()
        snapshot = engine.context.snapshot()
        state_path = engine.directory / "state.json"
        state = read_json(state_path)
        self.assertNotIn("attempt_budget_policy", state)
        attempts = state.pop("attempts")
        write_json(state_path, state)
        saved_bytes = state_path.read_bytes()
        calls = copy.deepcopy(backend.calls)
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"])
        stop = stops.of(caught.exception)
        self.assertEqual((stop["kind"], stop["reason"]), ("evidence", "load_integrity"))
        self.assertEqual(backend.calls, calls)
        self.assertEqual(state_path.read_bytes(), saved_bytes)
        self.assertEqual(git.snapshot(engine.worktree, binding=state["worktree_binding"]), snapshot)
        self.assertEqual(attempts, {"greet": 1})

    def test_exemption_evidence_tampering_and_invalid_accounting_stop_before_dispatch(self):
        engine, backend = self.start_blocked()
        original = read_json(engine.directory / "state.json")
        for change in ("digest", "identity", "count", "task_type"):
            state = copy.deepcopy(original)
            exemption = state["dispatches"][0]["attempt_exemption"]
            if change == "digest":
                exemption["artifact_digest"] = "0" * 64
            elif change == "identity":
                exemption["blocker_kind"] = "operator"
            elif change == "count":
                state["attempts"]["greet"] = 0
            else:
                state["dispatches"][0]["task_id"] = []
            write_json(engine.directory / "state.json", state)
            with self.subTest(change=change), self.assertRaises(HarnessError):
                self.engine(backend).resume(engine.run["id"])
            self.assertEqual(len(backend.calls), 1)
        write_json(engine.directory / "state.json", original)
        artifact = Path(original["dispatches"][0]["attempt_exemption"]["artifact"])
        artifact.write_bytes(artifact.read_bytes() + b"\n")
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"])
        assert_stop(self, caught.exception, "evidence", "load_integrity",
                    source={"artifact": str(artifact),
                          "artifact_digest": original["dispatches"][0]["attempt_exemption"]["artifact_digest"]})
        self.assertEqual(len(backend.calls), 1)

    def test_tampering_during_preparation_cannot_spend_budget_using_an_old_exemption(self):
        engine, backend = self.start_blocked()
        before = read_json(engine.directory / "state.json")
        artifact = Path(before["dispatches"][0]["attempt_exemption"]["artifact"])
        resumed = self.engine(backend)
        tamper, state = after_role_input(resumed, "commander",
                                   lambda: artifact.write_bytes(artifact.read_bytes() + b"\n"))
        with tamper:
            with self.assertRaises(HarnessError) as caught:
                resumed.resume(engine.run["id"])
            assert_stop(self, caught.exception, "evidence", "load_integrity",
                        source={"artifact": str(artifact),
                              "artifact_digest": before["dispatches"][0]["attempt_exemption"]["artifact_digest"]})
        self.assertTrue(state["fired"])
        self.assertEqual(len(backend.calls), 1)
        after = read_json(engine.directory / "state.json")
        for key in ("attempts", "agent_dispatches", "dispatches"):
            self.assertEqual(after[key], before[key])
