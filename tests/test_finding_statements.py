"""Required rows carry their findings' statements (design 1, 3.4): a packet's row has the original finding's
location, message and basis, a worker's also its suggestion, while every ledger copy keeps identity only."""
import copy
import hashlib
from pathlib import Path
import unittest
from unittest.mock import patch

import harness.dispatch as dispatch
import harness.review_progress as progress   # by attribute: the runtime's own projection, whatever it is
from harness.receipts import ResultReceipts
from harness.recovery import run_files
from harness.util import EvidenceError, HarnessError, read_json, write_json
from test_harness import ROOT, RepoCase
import test_review_batches as batches   # by module: a TestCase imported by name is collected again here
from test_runtime_changes import ScriptedBackend, finding, revised, set_review, trigger_kind

IDENTITY = {"key", "review_dispatch_id", "finding_index", "label", "artifact"}
STATEMENT = ("location", "message", "basis")
WORKER_STATEMENT = (*STATEMENT, "suggestion")
# The default context_chars, set explicitly: 60 rows written to every limit stay over it, every earlier dispatch
# under it. Measured on the merged tree with a 116- and a 215-character temporary directory: that worker 156.3K and
# 157.6K, the largest earlier dispatch 94.3K and 94.9K.
FULL_STATEMENTS_CONTEXT_CHARS = 120000


def stated(label, index, size=None):
    """A blocking finding whose statement is its own: every row tells which original it came from. ``size`` fills
    location, message, the basis quote and suggestion to their contract limits."""
    def text(prefix, limit):
        return (prefix + " " + "x" * limit)[:limit] if size else prefix
    return {**finding(), "id": label, "location": text(f"hello.py:{index + 1} {label}", 300),
            "message": text(f"Under input {label} the greeting omits the name", 500),
            "basis": {"kind": "candidate", "ref": "hello.py", "quote": text(f"greet claims {label}", 300)},
            "suggestion": text(f"Return the name for {label}", 600)}


def originals(run):
    """Every finding of every registered review, by identity, read from the returned originals."""
    found = {}
    records = [*(record for history in run["review_history"].values() for record in history), *run["final_history"]]
    for record in records:
        for item in (*record.get("approved_batches", []), record):
            source = item.get("review_source")
            if source:
                for index, value in enumerate(read_json(Path(source["artifact"]))["findings"]):
                    found[(source["dispatch_id"], index)] = value
    return found


def copies(run):
    """Every saved copy of a mapping a dispatch received: history records, approved batches and the pending task."""
    rows = [row for history in run["review_history"].values() for record in history
            for row in record.get("required_findings", [])]
    rows += [row for record in run["final_history"] for item in (*record.get("approved_batches", []), record)
             for row in item.get("required_findings", [])]
    return rows + run.get("pending_task", {}).get("required_findings", [])


def published_packets(run, role):
    """The packets ``role``'s dispatches received: a worker's packet.json, a review's frozen request.json."""
    for entry in run["dispatches"]:
        if entry["role"] == role and entry.get("invoked"):
            if role == "worker":
                yield read_json(Path(entry["worker_receipt"]["packet_artifact"]))
            else:
                yield read_json(Path(entry["review_request"]["artifact"]))["input"]["packet"]


class RowStatementTests(RepoCase):
    def assert_rows(self, packet, found, fields):
        """Each row is its identity plus exactly ``fields``, equal to its original's."""
        rows = packet.get("required_findings", [])
        for row in rows:
            original = found[(row["review_dispatch_id"], row["finding_index"])]
            self.assertEqual({field: row[field] for field in fields}, {field: original[field] for field in fields})
            self.assertEqual(set(row) - {"artifact"}, IDENTITY - {"artifact"} | set(fields))
        return len(rows)

    def assert_identity_copies(self, engine, run):
        saved = read_json(engine.directory / "state.json")
        for ledger in (run, saved):
            rows = copies(ledger)
            self.assertTrue(rows)
            self.assertTrue(all(set(row) == IDENTITY for row in rows), rows)

    def test_task_rows_carry_statements_in_every_batch_and_copies_keep_identity(self):
        """Case 16: 20, 20, 20 and 1 new findings, then a fifth candidate reviewed in two batches."""
        self.config.data["runtime"]["max_attempts"] = 30

        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                batches.touch(kwargs, backend)
            elif kwargs["kind"] == "review":
                number = len(batches.calls(backend, kind="review"))
                if number <= 4:
                    set_review(result, [stated(f"r{number}-{index}", index) for index in range((20, 20, 20, 1)[number - 1])])
        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        result = engine.start("Implement greet", batches.plan())
        self.assertEqual(result["status"], "completed")
        found = originals(result)
        workers = [self.assert_rows(packet, found, WORKER_STATEMENT) for packet in published_packets(result, "worker")]
        self.assertEqual(workers, [0, 20, 20, 20, 1])
        reviews = [self.assert_rows(packet, found, STATEMENT) for packet in published_packets(result, "reviewer")
                   if "original_tasks" not in packet]
        self.assertEqual(reviews, [0, 20, 40, 60, 60, 1])
        # The model saw the same rows its dispatch published.
        for call in batches.calls(backend, kind="review"):
            self.assert_rows(call["packet"], found, STATEMENT)
        self.assert_identity_copies(engine, result)
        files = run_files(engine.context)
        for record in result["review_history"]["greet"]:
            ident = record["review_source"]["dispatch_id"]
            progress.require_frozen_rows(progress.frozen_request(result, ident, files=files), record["required_findings"],
                                         dispatch_id=ident)

    def test_whole_run_rows_carry_statements_without_suggestion(self):
        def change(backend, kwargs, packet, result):
            number = sum(call["kind"] == "final_review" for call in backend.calls)
            if kwargs["kind"] == "final_review" and number == 1:
                set_review(result, [stated("final-a", 0), stated("final-b", 1)])
            elif trigger_kind(kwargs, packet) == "final" and number == 1:
                task = copy.deepcopy(packet["original_tasks"][0])
                task.update(id="correct", depends_on=["greet"])
                revised(result, packet, "Resolve final blocking findings", new_tasks=[task])
            elif kwargs["role"] == "worker" and kwargs["task"]["id"] == "correct":
                with (kwargs["cwd"] / "hello.py").open("a") as stream:
                    stream.write("# Independently reviewed final correction\n")
        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        result = engine.start("Implement greet", read_json(ROOT / "examples/plan.json"))
        self.assertEqual(result["status"], "completed")
        found = originals(result)
        finals = [packet for packet in published_packets(result, "reviewer") if "original_tasks" in packet]
        self.assertEqual([self.assert_rows(packet, found, STATEMENT) for packet in finals], [0, 2])
        self.assertEqual([self.assert_rows(call["packet"], found, STATEMENT)
                          for call in batches.calls(backend, kind="final_review")], [0, 2])
        self.assertEqual([row["label"] for row in result["final_history"][-1]["required_findings"]], ["final-a", "final-b"])
        self.assert_identity_copies(engine, result)

    def rejected_once(self, during_rework=None, count=1):
        """The first review rejects with ``count`` stated findings; ``during_rework`` runs inside the next worker."""
        def change(backend, kwargs, packet, result):
            if kwargs["kind"] == "review" and len(batches.calls(backend, kind="review")) == 1:
                set_review(result, [stated(f"once-{index}", index) for index in range(count)])
            elif kwargs["role"] == "worker" and len(batches.calls(backend, role="worker")) == 2 and during_rework:
                during_rework(kwargs)
        return ScriptedBackend(change)

    def assert_stopped_before_review(self, engine, backend, reason):
        saved = batches.state(engine)
        self.assertEqual(batches.stop_of(saved), ("evidence", reason))
        self.assertEqual(len(batches.calls(backend, role="reviewer")), 1)
        return saved

    def test_a_changed_message_in_the_published_packet_stops_before_review(self):
        """Case 17: packet.json no longer holds what its dispatch published. Its SHA256, which the worker's seal
        binds, refuses it as it settles (runtime_integrity), before the statements are compared; the load check
        that settles every stop fails on it too, so the final stop is load_integrity with that one superseded
        (invariant 38)."""
        def restate(kwargs):
            path = kwargs["job"] / "packet.json"
            packet = read_json(path)
            packet["required_findings"][0]["message"] += " (restated)"
            write_json(path, packet)
        backend = self.rejected_once(restate)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", batches.plan())
        saved = self.assert_stopped_before_review(engine, backend, "load_integrity")
        self.assertEqual(saved["stop"]["data"]["superseded"], {"kind": "evidence", "reason": "runtime_integrity"})

    def test_a_projection_writing_another_statement_stops_before_review(self):
        """Case 17: packet.json matches its digest, but a row's statement is not its original's."""
        real = progress.with_statements
        changes = {"location": lambda value: value + " (moved)", "message": lambda value: value + " (restated)",
                   "basis": lambda value: {**value, "quote": value["quote"] + " (requoted)"},
                   "suggestion": lambda value: value + " (advised)"}
        for field, change in changes.items():
            with self.subTest(field=field):
                self.setUp()

                def misstated(records, rows, *, suggestion):
                    result = real(records, rows, suggestion=suggestion)
                    if suggestion:
                        result[-1][field] = change(result[-1][field])
                    return result
                backend = self.rejected_once(count=2)
                engine = self.engine(backend)
                with patch("harness.packets.with_statements", side_effect=misstated), self.assertRaises(EvidenceError):
                    engine.start("Implement greet", batches.plan())
                saved = self.assert_stopped_before_review(engine, backend, "runtime_integrity")
                self.assertEqual(saved["pending_task"]["stage"], "verifying")
                worker = [entry for entry in saved["dispatches"] if entry["role"] == "worker"][-1]
                path = Path(worker["worker_receipt"]["packet_artifact"])
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),
                                 worker["worker_receipt"]["packet_artifact_digest"])
                rows = read_json(path)["required_findings"]
                found = originals(saved)
                self.assertNotEqual(rows[-1][field], found[(rows[-1]["review_dispatch_id"], rows[-1]["finding_index"])][field])
                with self.assertRaises(EvidenceError) as caught:
                    progress.delivered_worker_findings(engine.context, "greet", worker["id"])
                self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]),
                                 ("evidence", "runtime_integrity"))

    def test_a_replayed_review_compares_only_the_identity_of_its_frozen_rows(self):
        """The frozen request delivered rows with statements and the record keeps identity: the replay passes, and a
        frozen row naming another finding still stops."""
        backend = self.rejected_once(count=2)
        engine = self.engine(backend)
        original, raised = ResultReceipts.finish_review_receipt, []

        def second_returned(service, key):
            if len(batches.calls(backend, kind="review")) == 2 and not raised:
                raised.append(True)
                raise KeyboardInterrupt()
            return original(service, key)
        with patch.object(ResultReceipts, "finish_review_receipt", autospec=True, side_effect=second_returned), \
                self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", batches.plan())
        saved = batches.state(engine)
        ident = saved["review_receipts"]["reviewer:review:greet"]["dispatch_id"]
        request = progress.frozen_request(saved, ident, files=run_files(engine.context))
        found, copy_rows = originals(saved), saved["pending_task"]["required_findings"]
        self.assertEqual(self.assert_rows(request["input"]["packet"], found, STATEMENT), 2)
        self.assertTrue(all(set(row) == IDENTITY for row in copy_rows))
        progress.require_frozen_rows(request, copy_rows, dispatch_id=ident)
        restated = copy.deepcopy(request)
        restated["input"]["packet"]["required_findings"][0]["message"] += " (restated)"
        progress.require_frozen_rows(restated, copy_rows, dispatch_id=ident)
        for field, value in (("label", "rebound"), ("finding_index", 1)):
            with self.subTest(field=field):
                tampered = copy.deepcopy(request)
                tampered["input"]["packet"]["required_findings"][0][field] = value
                with self.assertRaises(EvidenceError) as caught:
                    progress.require_frozen_rows(tampered, copy_rows, dispatch_id=ident)
                self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]),
                                 ("evidence", "runtime_integrity"))
        calls = len(backend.calls)
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(backend.calls), calls + 1)   # the whole-run review only
        self.assertEqual(result["review_history"]["greet"][-1]["required_findings"], copy_rows)

    def test_full_statements_over_the_budget_stop_for_capacity_untruncated(self):
        """60 rows written to every limit exceed the default context_chars: the worker stops before it is counted."""
        self.config.data["runtime"]["context_chars"] = FULL_STATEMENTS_CONTEXT_CHARS

        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                batches.touch(kwargs, backend)
            elif kwargs["kind"] == "review":
                number = len(batches.calls(backend, kind="review"))
                for row in result.get("finding_dispositions", {}).values():
                    row.update(status="open", evidence=["hello.py still has the defect"])
                set_review(result, [stated(f"r{number}-{index}", index, size=True) for index in range(30)])
        composed, real = [], dispatch.compose

        def recording(required, *args, **kwargs):
            composed.append(required)
            return real(required, *args, **kwargs)
        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        with patch("harness.dispatch.compose", side_effect=recording), self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", batches.plan())
        self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]), ("budget", "context_capacity"))
        saved = batches.state(engine)
        self.assertEqual(batches.stop_of(saved), ("budget", "context_capacity"))
        self.assertEqual(saved["attempts"], {"greet": 2})
        self.assertEqual(len([entry for entry in saved["dispatches"] if entry["role"] == "worker"]), 2)
        self.assertEqual(progress.BATCH_LIMIT, 60)
        overflowed = composed[-1]
        self.assertEqual((overflowed["role"], len(overflowed["packet"]["required_findings"])), ("worker", 60))
        found = originals(saved)
        self.assertEqual(self.assert_rows(overflowed["packet"], found, WORKER_STATEMENT), 60)
        self.assertTrue(all(len(row["message"]) == 500 and len(row["suggestion"]) == 600
                            for row in overflowed["packet"]["required_findings"]))


if __name__ == "__main__":
    unittest.main()
