"""A returned review is immutable evidence: a rejection over its bounds is invalid output, kept byte for byte and
redone once on the same candidate, never trimmed into a rejection or handed to a worker."""
import copy
import hashlib
from pathlib import Path

from harness.util import HarnessError, read_json
from test_engine_repairs import RecordingBackend
from test_harness import RepoCase, ROOT, crash_after_save, review_bound
from test_runtime_changes import finding, set_review
from test_review_conflicts import accept_conflict


class ImmutableRejectionTests(RepoCase):
    def plan(self):
        return read_json(ROOT / "examples" / "plan.json")

    def assert_kept(self, entry, original):
        """The invalid dispatch's original is the returned object, unedited, under the digest its entry saved."""
        artifact = Path(entry["invalid_output"]["artifact"])
        self.assertEqual(hashlib.sha256(artifact.read_bytes()).hexdigest(), entry["invalid_output"]["artifact_digest"])
        self.assertEqual(read_json(artifact), original)
        self.assertEqual(original["dispatch_id"], entry["id"])

    def assert_redone(self, run, backend, kind="review"):
        """The first review of ``kind`` is invalid and its redo the next, on the same candidate, given it as its
        hint; returns both entries. The invalid one never enters the history."""
        invalid, redo = [entry for entry in run["dispatches"] if entry.get("kind") == kind and entry.get("invoked")][:2]
        self.assertEqual((invalid["status"], redo["retry_of"]), ("invalid", invalid["id"]))
        self.assertEqual(redo["snapshot_digest"], invalid["snapshot_digest"])
        packets = [call["packet"] for call in backend.calls if call["kind"] == kind]
        self.assertNotIn("previous_invalid", packets[0])
        self.assertEqual(packets[1]["previous_invalid"]["dispatch_id"], invalid["id"])
        history = run["final_history"] if kind == "final_review" else run["review_history"].get("greet", [])
        self.assertNotIn(invalid["id"], [(record.get("review_source") or {}).get("dispatch_id") for record in history])
        return invalid, redo

    def returned_once(self, damage):
        """The first task review returns ``damage``'s output; the rest are the demo approvals."""
        originals = []

        def reject_once(backend, kwargs, packet, result):
            if kwargs["kind"] == "review" and not originals:
                damage(result)
                originals.append(copy.deepcopy(result))
        return RecordingBackend(reject_once), originals

    def assert_redone_without_rework(self, damage):
        """The rejection's blocking finding is a recognisable veto: the redo's approval waits for the operator,
        who accepts it here."""
        backend, originals = self.returned_once(damage)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", self.plan())
        result = accept_conflict(self, backend, engine, [originals[0]["dispatch_id"]])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["attempts"], {"greet": 1})
        self.assertEqual(sum(call["role"] == "worker" for call in backend.calls), 1)
        invalid, _ = self.assert_redone(result, backend)
        self.assert_kept(invalid, originals[0])
        review_ids = [request["dispatch_id"] for request in backend.requests if request["kind"] == "review"]
        self.assertEqual(len(set(review_ids)), 2)

    def test_oversized_task_finding_is_redone_and_preserves_original_even_with_bad_summary(self):
        self.assert_redone_without_rework(
            lambda result: set_review(result, [{**finding(), "message": "m" * 4001}], summary="s" * 4001))

    def test_oversized_blocking_evidence_is_redone(self):
        self.assert_redone_without_rework(lambda result: set_review(result, [{**finding(), "evidence": ["e" * 4001]}]))

    def test_overfull_final_findings_are_redone_and_never_reach_a_decision(self):
        originals = []

        def reject(backend, kwargs, packet, result):
            if kwargs["kind"] == "final_review":
                set_review(result, [{**finding(), "id": f"defect-{number}"} for number in range(31)])
                originals.append(copy.deepcopy(result))

        backend = RecordingBackend(reject)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]),
                         ("invalid_output", "redo_exhausted"))
        record, = engine.run["final_history"]
        self.assertEqual((record["status"], record["phase"]), ("running", "reviewing"))
        invalid, redo = self.assert_redone(engine.run, backend, "final_review")
        self.assertEqual(redo["status"], "invalid")
        self.assert_kept(invalid, originals[0])
        self.assert_kept(redo, originals[1])
        first = [call["kind"] for call in backend.calls].index("final_review")
        self.assertEqual([call for call in backend.calls[first:] if call["role"] == "commander"], [])

    def test_bound_overflow_rejection_replays_then_redoes(self):
        backend, originals = self.returned_once(lambda result: set_review(result, [{**finding(), "location": "l" * 4001}]))
        engine = self.engine(backend)
        # The controller dies right after the returned rejection is bound by its digest.
        crash, state = crash_after_save(engine, review_bound("review"))
        with crash, self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", self.plan())
        self.assertTrue(state["fired"])
        saved = read_json(engine.directory / "state.json")
        receipt = saved["review_receipts"]["reviewer:review:greet"]
        original_bytes = Path(receipt["artifact"]).read_bytes()
        self.assertEqual(saved["accepted"], {})
        self.assertEqual(saved["review_history"], {})
        self.assertEqual(sum(call["kind"] == "review" for call in backend.calls), 1)
        with self.assertRaises(HarnessError):   # the replayed rejection's veto holds its redo's approval
            self.engine(backend).resume(engine.run["id"])
        result = accept_conflict(self, backend, engine, [receipt["dispatch_id"]])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(Path(receipt["artifact"]).read_bytes(), original_bytes)
        # The bound original is judged again, not redrawn: the second review call is its redo.
        self.assertEqual(sum(call["kind"] == "review" for call in backend.calls), 2)
        invalid, _ = self.assert_redone(result, backend)
        self.assertEqual(invalid["invalid_output"]["artifact"], receipt["artifact"])
        self.assert_kept(invalid, originals[0])
        self.assertEqual(result["attempts"], {"greet": 1})
