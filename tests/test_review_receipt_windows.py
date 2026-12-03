import json
from pathlib import Path
from unittest.mock import patch

from harness import stops
from harness.util import HarnessError, read_json, write_json
from test_harness import ROOT, RepoCase, crash_after_save, review_bound, assert_stop
from test_runtime_changes import ScriptedBackend, finding, set_review


class ReviewReceiptWindowTests(RepoCase):
    def plan(self):
        return read_json(ROOT / "examples" / "plan.json")

    def interrupt_after_final_result(self, engine):
        interrupted = False
        artifact = None

        def write_then_interrupt(path, value):
            nonlocal interrupted, artifact
            write_json(path, value)
            if (not interrupted and Path(path).name == "returned-result.json"
                    and engine.run["dispatches"][-1].get("kind") == "final_review"):
                interrupted, artifact = True, Path(path)
                raise KeyboardInterrupt()

        with patch("harness.dispatch.write_json", side_effect=write_then_interrupt), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", self.plan())
        self.assertIsNotNone(artifact)
        self.assertTrue(artifact.is_file())
        return artifact

    def test_rejection_written_before_receipt_save_is_revalidated_without_reroll(self):
        def reject_first(backend, kwargs, packet, result):
            if kwargs["kind"] == "final_review" and sum(call["kind"] == "final_review" for call in backend.calls) == 1:
                set_review(result, [finding()])

        backend = ScriptedBackend(reject_first)
        engine = self.engine(backend)
        artifact = self.interrupt_after_final_result(engine)
        evidence = artifact.read_bytes()
        calls = list(backend.calls)
        resumed = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            resumed.resume(engine.run["id"])
        assert_stop(self, caught.exception, "operator_decision", "answer_required",
                    data={"request_kind": "commander", "findings_open": True}, source={"task_id": "final"})
        # The written rejection is revalidated, not redrawn; the next call is the decision.
        self.assertEqual([c["kind"] for c in backend.calls[len(calls):]], ["decide"])
        self.assertEqual(resumed.run["final_history"][-1]["status"], "rejected")
        self.assertEqual(len(resumed.run["final_history"]), 1)
        self.assertEqual(artifact.read_bytes(), evidence)
        calls = list(backend.calls)
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"], reverify=True)
        assert_stop(self, caught.exception, "operator_decision", "answer_required",
                    data={"request_kind": "commander", "findings_open": True}, source={"task_id": "final"})
        self.assertEqual(backend.calls, calls)

    def test_cached_result_with_wrong_dispatch_identity_never_reaches_acceptance(self):
        def wrong_identity(backend, kwargs, packet, result):
            if kwargs["kind"] == "final_review":
                result["dispatch_id"] = "wrong-dispatch-id"

        backend = ScriptedBackend(wrong_identity)
        engine = self.engine(backend)
        artifact = self.interrupt_after_final_result(engine)
        evidence = artifact.read_bytes()
        calls = list(backend.calls)
        resumed = self.engine(backend)
        # The cached result is judged invalid without a new call, then redone once.
        with self.assertRaises(HarnessError) as caught:
            resumed.resume(engine.run["id"])
        assert_stop(self, caught.exception, "invalid_output", "redo_exhausted", data={"role": "reviewer"}, source={"task_id": "final"})
        self.assertEqual(resumed.run["status"], "blocked")
        self.assertEqual(resumed.run["final_history"][-1]["status"], "running")
        self.assertEqual(backend.calls[:len(calls)], calls)
        self.assertEqual([call["kind"] for call in backend.calls[len(calls):]], ["final_review"])
        finals = [d for d in resumed.run["dispatches"] if d.get("kind") == "final_review"]
        self.assertEqual([d["status"] for d in finals], ["invalid", "invalid"])
        self.assertEqual(finals[0]["invalid_output"]["artifact"], str(artifact))
        self.assertEqual(artifact.read_bytes(), evidence)

    def stop_after_final_bound(self, engine):
        """The controller dies right after the returned final review is bound by its digest."""
        crash, state = crash_after_save(engine, review_bound("final_review"))
        with crash, self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", self.plan())
        self.assertTrue(state["fired"])
        receipt = read_json(engine.directory / "state.json")["review_receipts"]["reviewer:final_review:final"]
        return Path(receipt["artifact"])

    def test_bound_approval_is_reused_without_more_models(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        artifact = self.stop_after_final_bound(engine)
        evidence = artifact.read_bytes()
        calls = list(backend.calls)
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(result["final_history"]), 1)
        self.assertEqual(backend.calls, calls)
        self.assertEqual(artifact.read_bytes(), evidence)

    def test_transient_memory_check_error_reuses_valid_task_review_and_worker(self):
        self.config.data["runtime"]["max_attempts"] = 1
        backend = ScriptedBackend()
        engine = self.engine(backend)
        failure = OSError("memory storage temporarily unavailable")
        with patch.object(engine.memory, "check_proposals", side_effect=failure):
            with self.assertRaises(OSError) as caught:
                engine.start("Implement greet", self.plan())
            self.assertIs(caught.exception, failure)
        saved = read_json(engine.directory / "state.json")
        self.assertEqual(saved["accepted"], {})
        self.assertEqual(saved["pending_task"]["stage"], "reviewing")
        artifact = Path(saved["review_receipts"]["reviewer:review:greet"]["artifact"])
        evidence = artifact.read_bytes()
        task_calls = [call for call in backend.calls if call["task_id"] == "greet"]
        task_checks = [entry for entry in saved["dispatches"]
                       if entry["role"] == "verification" and entry["task_id"] == "greet"]
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(sum(result["attempts"].values()), 1)
        self.assertEqual(result["attempts"]["greet"], 1)
        self.assertEqual([call for call in backend.calls if call["task_id"] == "greet"], task_calls)
        self.assertEqual([entry for entry in result["dispatches"]
                          if entry["role"] == "verification" and entry["task_id"] == "greet"], task_checks)
        self.assertEqual(len(result["review_history"]["greet"]), 1)
        self.assertEqual(artifact.read_bytes(), evidence)

    def test_hash_bound_missing_result_is_not_treated_as_an_unreturned_call(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        artifact = self.stop_after_final_bound(engine)
        calls = list(backend.calls)
        artifact.unlink()
        resumed = self.engine(backend)
        with self.assertRaises((HarnessError, OSError)):
            resumed.resume(engine.run["id"])
        self.assertEqual(backend.calls, calls)
        self.assertEqual(resumed.run["status"], "blocked")
        self.assertNotEqual(resumed.run["final_history"][-1]["status"], "approved")

    def test_hash_bound_modified_result_is_refused_without_reroll(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        artifact = self.stop_after_final_bound(engine)
        calls = list(backend.calls)
        changed = read_json(artifact)
        changed["dispatch_id"] = "forged-dispatch-id"
        write_json(artifact, changed)
        resumed = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            resumed.resume(engine.run["id"])
        assert_stop(self, caught.exception, "evidence", "runtime_integrity", source={"artifact": str(artifact)})
        self.assertEqual(backend.calls, calls)
        self.assertNotEqual(resumed.run["final_history"][-1]["status"], "approved")

    def test_reviewer_service_retries_are_bounded_and_explicit_budget_increase_recovers(self):
        self.config.data["runtime"].update(max_agent_dispatches=5, max_attempts=1)
        available = False
        dispatch_ids = []

        def service(backend, kwargs, packet, result):
            if kwargs["kind"] == "final_review":
                dispatch_ids.append(result["dispatch_id"])
                if not available:
                    raise HarnessError("reviewer service unavailable")

        backend = ScriptedBackend(service)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "provider_failure", "unknown", data={"role": "reviewer"}, source={"task_id": "final"})
        for _ in range(2):
            with self.assertRaises(HarnessError) as caught:
                self.engine(backend).resume(engine.run["id"])
            assert_stop(self, caught.exception, "provider_failure", "unknown", data={"role": "reviewer"}, source={"task_id": "final"})
        calls = list(backend.calls)
        self.assertEqual(sum(call["kind"] == "final_review" for call in calls), 3)
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"])
        assert_stop(self, caught.exception, "budget", "agent_dispatches", data={"limit_key": "max_agent_dispatches", "used": 5})
        self.assertEqual(backend.calls, calls)
        saved = read_json(engine.directory / "state.json")
        self.assertEqual(saved["agent_dispatches"], 5)
        self.assertEqual(len(saved["final_history"]), 1)
        self.assertEqual(sum(saved["attempts"].values()), 1)
        available = True
        result = self.engine(backend).resume(engine.run["id"],
            **self.raise_resume_limits({"max_agent_dispatches": 6}))
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["agent_dispatches"], 6)
        self.assertEqual(len(result["final_history"]), 1)
        self.assertEqual(sum(result["attempts"].values()), 1)
        self.assertEqual(len(dispatch_ids), 4)
        self.assertEqual(len(dispatch_ids), len(set(dispatch_ids)))

    def test_observed_malformed_result_after_crash_stays_bound_when_removed(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)

        def interrupt(path, value):
            write_json(path, value)
            if Path(path).name == "returned-result.json" and value.get("task_id") == "final":
                Path(path).write_bytes(b"{")
                raise KeyboardInterrupt()

        with patch("harness.dispatch.write_json", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                engine.start("Implement greet", read_json(ROOT / "examples/plan.json"))
        key = "reviewer:final_review:final"
        receipt = engine.run["review_receipts"][key]
        self.assertNotIn("artifact_digest", receipt)
        calls = len(backend.calls)
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"])
        assert_stop(self, caught.exception, "evidence", "runtime_integrity",
                    source={"artifact": receipt["artifact"], "dispatch_id": receipt["dispatch_id"]})
        self.assertIsInstance(caught.exception.__cause__, json.JSONDecodeError)
        saved = read_json(engine.directory / "state.json")
        self.assertIn("artifact_digest", saved["review_receipts"][key])
        Path(receipt["artifact"]).unlink()
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"])
        assert_stop(self, caught.exception, "evidence", "runtime_integrity",
                    source={"artifact": receipt["artifact"], "dispatch_id": receipt["dispatch_id"]})
        self.assertEqual(len(backend.calls), calls)
        self.assertEqual(len(read_json(engine.directory / "state.json")["final_history"]), 1)

    def test_missing_review_receipt_updates_dispatch_and_stop(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        self.stop_after_final_bound(engine)
        source = read_json(engine.directory / "state.json")["review_receipts"]["reviewer:final_review:final"]
        Path(source["artifact"]).unlink()
        resumed = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            resumed.resume(engine.run["id"])
        assert_stop(self, caught.exception, "evidence", "runtime_integrity",
                    source={key: source[key] for key in ("artifact", "artifact_digest", "dispatch_id")})
        entry = next(d for d in resumed.run["dispatches"] if d["id"] == source["dispatch_id"])
        self.assertEqual(entry["error"], str(caught.exception))
        self.assertEqual(resumed.run["stop"]["data"]["detail"], stops.bounded(entry["error"]))
