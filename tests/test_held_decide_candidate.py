"""A held commander decision stays bound to the candidate it received."""
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from harness import stops
from harness.planning import DECIDE_KEY
from harness.scheduler import Scheduler, Step
from harness.util import HarnessError

import test_harness as fixtures
import test_scope_boundary as scope
from test_runtime_changes import ScriptedBackend, finding, revised, set_review, trigger_kind


class HeldDecideCandidateTests(fixtures.RepoCase):
    def stop_from(self, action, kind, reason):
        with self.assertRaises(HarnessError) as caught:
            action()
        stop = stops.of(caught.exception)
        self.assertEqual((stop["kind"], stop["reason"]), (kind, reason))
        return caught.exception, stop

    def final_backend(self):
        rejected = False

        def change(backend, kwargs, packet, result):
            nonlocal rejected
            if kwargs["kind"] == "final_review" and not rejected:
                rejected = True
                set_review(result, [finding()])
            if kwargs["role"] == "worker" and backend.calls[-1]["task_id"] == "fix":
                (Path(kwargs["cwd"]) / "support.txt").write_text("support\n")
            if trigger_kind(kwargs, packet) == "final":
                original = packet["original_tasks"][0]
                task = deepcopy(original)
                task.update(id="fix", allowed_paths=["hello.py", "support.txt"], depends_on=[original["id"]])
                revised(result, packet, "Fix the whole-run gap", new_tasks=[task], selected="fix")

        return ScriptedBackend(change)

    def hold_final(self):
        backend = self.final_backend()
        engine = self.engine(backend)
        self.stop_from(lambda: engine.start("Implement greet", scope.plan(), scope=["hello.py"]),
                       "scope_extension", "revision")
        return engine, backend

    def change_candidate(self, engine):
        path = engine.worktree / "hello.py"
        original = path.read_bytes()
        path.write_bytes(original + b"\n# changed candidate\n")
        return path, original

    def assert_candidate_stop(self, engine, backend, receipt):
        calls = len(backend.calls)
        error, stop = self.stop_from(lambda: self.engine(backend).resume(engine.run["id"]),
                                     "workspace_mismatch", "candidate_changed")
        self.assertEqual(stop["source"], {"dispatch_id": receipt["dispatch_id"]})
        self.assertIn(receipt["snapshot_digest"], str(error))
        saved = scope.saved(engine)
        self.assertEqual(saved["stop"], stop)
        self.assertEqual(saved["commander_receipts"][DECIDE_KEY], receipt)
        self.assertEqual(len(backend.calls), calls)

    def test_held_final_proposal_waits_for_the_original_candidate(self):
        engine, backend = self.hold_final()
        held = scope.saved(engine)
        receipt = held["commander_receipts"][DECIDE_KEY]
        artifact = Path(receipt["artifact"])
        original_proposal = artifact.read_bytes()
        request_id = held["stop"]["source"]["request_id"]
        path, original = self.change_candidate(engine)

        self.assert_candidate_stop(engine, backend, receipt)
        self.assertEqual(artifact.read_bytes(), original_proposal)

        path.write_bytes(original)
        calls = len(backend.calls)
        _, restored = self.stop_from(lambda: self.engine(backend).resume(engine.run["id"]),
                                     "scope_extension", "revision")
        self.assertEqual(restored["source"]["request_id"], request_id)
        self.assertEqual(len(backend.calls), calls)
        done = self.engine(backend).resume(engine.run["id"], scope=["support.txt"])
        self.assertEqual(done["status"], "completed")
        self.assertIn("fix", done["accepted"])
        self.assertNotIn(DECIDE_KEY, done["commander_receipts"])
        self.assertNotIn("commander", [call["role"] for call in backend.calls[calls:]])

    def test_interrupted_final_decision_dispatches_again_after_restoring_candidate(self):
        backend = self.final_backend()

        def before(_backend, kwargs, packet):
            if trigger_kind(kwargs, packet) == "final":
                fixtures.interrupt_started_agent(kwargs)

        backend.before_result = before
        engine = self.engine(backend)
        with self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", scope.plan(), scope=["hello.py", "support.txt"])
        receipt = scope.saved(engine)["commander_receipts"][DECIDE_KEY]
        path, original = self.change_candidate(engine)
        self.assert_candidate_stop(engine, backend, receipt)

        path.write_bytes(original)
        backend.before_result = None
        calls = len(backend.calls)
        done = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(done["status"], "completed")
        self.assertEqual(backend.calls[calls]["role"], "commander")
        replacement = next(entry for entry in done["dispatches"]
                           if entry["role"] == "commander" and entry["status"] == "completed")
        self.assertNotEqual(replacement["id"], receipt["dispatch_id"])

    def test_advancing_beside_an_unchanged_receipt_still_reports_an_invariant(self):
        engine, backend = self.hold_final()
        held = scope.saved(engine)["commander_receipts"]
        calls = len(backend.calls)
        with patch.object(Scheduler, "_next_step", return_value=Step("continue_task", None)):
            self.stop_from(lambda: self.engine(backend).resume(engine.run["id"]),
                           "runtime_failure", "invariant")
        self.assertEqual(scope.saved(engine)["commander_receipts"], held)
        self.assertEqual(len(backend.calls), calls)

    def test_without_a_decision_receipt_the_existing_final_gates_apply(self):
        self.config.data["runtime"]["max_final_rejections"] = 1
        backend = self.final_backend()
        engine = self.engine(backend)
        self.stop_from(lambda: engine.start("Implement greet", scope.plan()), "budget", "final_rejections")
        self.assertNotIn(DECIDE_KEY, scope.saved(engine)["commander_receipts"])
        calls = len(backend.calls)
        self.change_candidate(engine)
        self.stop_from(lambda: self.engine(backend).resume(engine.run["id"]),
                       "workspace_mismatch", "dirty_final_workspace")
        self.assertEqual(len(backend.calls), calls)

    def test_task_replay_uses_the_same_candidate_guard(self):
        backend = scope.blocked_then(scope.new_task)
        engine = self.engine(backend)
        self.stop_from(lambda: engine.start("Implement greet", scope.plan(), scope=["hello.py"]),
                       "scope_extension", "revision")
        held = scope.saved(engine)
        receipt = held["commander_receipts"][DECIDE_KEY]
        path, original = self.change_candidate(engine)
        self.assert_candidate_stop(engine, backend, receipt)

        path.write_bytes(original)
        _, restored = self.stop_from(lambda: self.engine(backend).resume(engine.run["id"]),
                                     "scope_extension", "revision")
        self.assertEqual(restored["source"]["request_id"], held["stop"]["source"]["request_id"])
