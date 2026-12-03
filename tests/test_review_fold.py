"""The pure fold the acceptance gates and the rework record share, and its authenticating shell (design 2, 3.1 and
7.1 case 4)."""
from dataclasses import replace
import unittest
from pathlib import Path
from unittest.mock import patch

from harness import packets, review_progress
from harness.recovery import run_files
from harness.review_progress import fold, validate_review_source, verify_history
from harness.util import EvidenceError, HarnessError, read_json, write_json
from test_harness import RepoCase, crash_after_save
import test_derived_approval as derived   # by module: a TestCase imported by name is collected again here
import test_review_batches as batches
from test_dispatch_local_keys import index_records
from test_runtime_changes import ScriptedBackend, finding, finding_key, set_review


def source(dispatch, snapshot):
    return {"dispatch_id": dispatch, "artifact": f"{dispatch}.json", "artifact_digest": f"{dispatch}-digest",
            "snapshot_digest": snapshot}


def rows(*findings):
    """The keyed rows of a saved mapping, from (review dispatch, finding index, label) in source order."""
    return [{"key": f"f{number}", "review_dispatch_id": dispatch, "finding_index": index, "label": label,
             "artifact": f"{dispatch}.json"} for number, (dispatch, index, label) in enumerate(findings, 1)]


def blocking(label):
    return {"id": label, "severity": "blocking", "message": label}


def record(dispatch, snapshot, findings=(), mapping=None, **fields):
    """A task history record; ``mapping`` is (rows, {key: status}) when the review disposed a saved mapping."""
    review = {"findings": list(findings)}
    entry = {"snapshot_digest": snapshot, "review_source": source(dispatch, snapshot), "review": review, **fields}
    if mapping is not None:
        entry["required_findings"], statuses = mapping
        review["finding_dispositions"] = {key: {"status": status, "evidence": [f"{dispatch} {key}"]}
                                          for key, status in statuses.items()}
    return entry


A, B, C, D, G = ("r1", 0, "A"), ("r1", 1, "B"), ("r1", 2, "C"), ("r1", 3, "D"), ("r3", 0, "G")


class FoldTests(unittest.TestCase):
    """fold over ledger entries alone: no repository, no run, no file."""

    def history(self):
        # r1 reports A-D (and an advisory); r2, usable, disposes all four; r3, admissible but invalidated, reports G;
        # r4, inadmissible, reports E.
        return [
            record("r1", "c1", [blocking("A"), blocking("B"), blocking("C"), blocking("D"),
                                {**blocking("X"), "severity": "advisory"}]),
            record("r2", "c2", mapping=(rows(A, B, C, D), dict(f1="resolved", f2="open", f3="not_checked", f4="resolved"))),
            record("r3", "c3", [blocking("G")], status="invalidated",
                   mapping=(rows(A, B, C, D), dict(f1="open", f2="resolved", f3="not_checked", f4="not_checked"))),
            record("r4", "c4", [blocking("E")],
                   mapping=(rows(A, B, C, D, G), dict(f1="resolved", f2="not_checked", f3="not_checked", f4="open",
                                                      f5="not_checked"))),
        ]

    @staticmethod
    def admits(*dispatches):
        return lambda entry, approval: entry["review_source"]["dispatch_id"] in dispatches

    def test_same_candidate_restarts_coverage_when_scope_waivers_change(self):
        findings = [("raised", index, f"issue-{index}") for index in range(70)]
        before = rows(*findings[:60])
        rejected = rows(*findings[60:])

        def checked(ident, batch, status):
            return record(ident, "same", mapping=(batch, {item["key"]: status for item in batch}))

        history = [record("raised", "initial", [blocking(label) for _, _, label in findings]),
                   checked("approved-before", before, "resolved"),
                   checked("rejected-before", rejected, "open")]
        waiver_id = "waiver-1"
        waived = {("raised", 60): waiver_id}
        current = (waiver_id,), waived

        def deduction(entry):
            ident = entry["review_source"]["dispatch_id"]
            return current if ident.endswith("-after") else ((), {})

        # With ten open issues, the next batch prioritizes the nine survivors,
        # then fills from the first 51 issues resolved in the previous round.
        after = rows(*findings[:51], *findings[61:])
        remaining = rows(*findings[51:60])
        history.extend([checked("first-after", after, "resolved"), checked("last-after", remaining, "resolved")])
        result = fold(history, deduction=deduction, current=current)
        old_key = "same", ()
        new_key = "same", (waiver_id,)
        self.assertEqual([step.round_key for step in result.steps],
                         [("initial", ()), old_key, old_key, new_key, new_key])
        self.assertEqual(result.steps[-1].waived, {("raised", 60)})
        self.assertEqual(result.waived, waived)
        self.assertEqual(result.status["raised", 60], "open")
        self.assertEqual(len(result.closed[old_key]), 60)
        self.assertEqual(len(result.closed[new_key]), 69)

    def test_counted_follows_the_entry_conclusions_and_resolved_closes_only_its_snapshot(self):
        result = fold(self.history(), check=self.admits("r1", "r2", "r3"))
        counted = [[(judgment.identity[1], judgment.written, judgment.counted) for judgment in step.judgments]
                   for step in result.steps]
        self.assertEqual(counted, [
            [],
            # A usable entry's resolved and any admissible entry's open count; not_checked never does.
            [(0, "resolved", True), (1, "open", True), (2, "not_checked", False), (3, "resolved", True)],
            # An unusable (invalidated) entry's open still counts; its resolved does not.
            [(0, "open", True), (1, "resolved", False), (2, "not_checked", False), (3, "not_checked", False)],
            # An inadmissible entry counts nothing, open included.
            [(0, "resolved", False), (1, "not_checked", False), (2, "not_checked", False), (3, "open", False),
             (0, "not_checked", False)]])
        self.assertEqual([(step.admissible, step.usable) for step in result.steps],
                         [(True, True), (True, True), (True, False), (False, False)])
        self.assertEqual(result.status, {("r1", 0): "open", ("r1", 1): "open", ("r1", 2): "open",
                                         ("r1", 3): "resolved", ("r3", 0): "open"})
        self.assertEqual(result.closed, {("c2", ()): {("r1", 0), ("r1", 3)}, ("c3", ()): set(), ("c4", ()): set()})
        self.assertEqual(result.steps[1].judgments[0].evidence, ["r2 f1"])
        self.assertEqual([row["dispatch_id"] for row in result.keyed], ["r2", "r3", "r4"])
        # Each record's rows name the finding each disposition judged, never the key it was written under.
        self.assertEqual(result.keyed[0]["dispositions"], [
            {"review_dispatch_id": "r1", "finding_index": index, "label": label, "status": status, "evidence": [f"r2 {key}"]}
            for key, (_, index, label), status in zip(("f1", "f2", "f3", "f4"), (A, B, C, D),
                                                      ("resolved", "open", "not_checked", "resolved"))])
        self.assertEqual([[row["label"] for row in record["dispositions"]] for record in result.keyed[1:]],
                         [["A", "B", "C", "D"], ["A", "B", "C", "D", "G"]])

    def test_raised_comes_only_from_an_admissible_entry(self):
        result = fold(self.history(), check=self.admits("r1", "r2", "r3"))
        self.assertEqual([step.raised for step in result.steps],
                         [[("r1", 0), ("r1", 1), ("r1", 2), ("r1", 3)], [], [("r3", 0)], []])
        self.assertEqual(list(result.issues), [("r1", 0), ("r1", 1), ("r1", 2), ("r1", 3), ("r3", 0)])

    def test_without_check_a_validation_error_marks_an_entry_inadmissible(self):
        history = self.history()
        history[3]["validation_error"] = "invalid evidence"
        self.assertEqual(fold(history), fold(history, check=self.admits("r1", "r2", "r3")))
        self.assertEqual([step.admissible for step in fold(history).steps], [True, True, True, False])

    def test_a_whole_run_approved_batch_carries_its_records_snapshot_and_attempt(self):
        batch = {"dispatch_id": "w2", "review_source": source("w2", "c2"),
                 "required_findings": rows(("w1", 0, "A")),
                 "review": {"findings": [], "finding_dispositions": {"f1": {"status": "resolved", "evidence": ["ok"]}}}}
        history = [
            {"attempt": 1, "status": "rejected", "snapshot_digest": "c1", "approved_batches": [],
             "review_source": source("w1", "c1"), "review": {"findings": [blocking("A")]}},
            {"attempt": 2, "status": "running", "snapshot_digest": "c2", "approved_batches": [batch]},
        ]
        seen = []
        result = fold(history, whole_run=True, check=lambda entry, approval: seen.append(
            (entry["review_source"]["dispatch_id"], approval)) or True)
        self.assertEqual(seen, [("w1", False), ("w2", True)])
        step = result.steps[1]
        self.assertEqual((step.entry["snapshot_digest"], step.entry["attempt"]), ("c2", 2))
        self.assertEqual((result.status, result.closed), ({("w1", 0): "resolved"}, {("c2", ()): {("w1", 0)}}))


class LedgerFoldTests(RepoCase):
    """On a history whose ledger fields agree with its originals, the ledger-only fold equals the shell's, a kept
    unqualified original (its review copy with a validation_error) included."""

    def setUp(self):
        super().setUp()
        self.config.data["runtime"].update(max_attempts=10)

    invalidated = derived.CandidateChangeTests.invalidated
    left = derived.WholeRunLeaveTests.left

    def engine(self, backend=None):
        made = super().engine(backend)
        self.last = (backend, made)
        return made

    def unqualified_step(self, task_id, whole_run):
        """The run the last engine drove, loaded again: both folds are equal; the shell's step of its one kept
        unqualified original."""
        backend, engine = self.last
        runtime = self.engine(backend)
        runtime.load_run(engine.context.run["id"])
        run, files = runtime.context.run, run_files(runtime.context)
        history = run["final_history"] if whole_run else run["review_history"][task_id]
        kept, = [item for item in history if item.get("status") == "invalidated" and "validation_error" in item]
        self.assertIn("review", kept)
        shell = verify_history(run, task_id, files=files, whole_run=whole_run)
        # Only the shell reads originals: it alone carries their digests, one per authenticated entry.
        self.assertEqual(shell.history, tuple(history))
        self.assertEqual(fold(history, whole_run=whole_run), replace(shell, digests={}, review_records=[], history=()))
        self.assertEqual(set(shell.digests), {step.entry["review_source"]["dispatch_id"] for step in shell.steps})
        step, = [step for step in shell.steps if step.entry is kept]
        self.assertEqual((step.admissible, step.usable, step.raised), (False, False, []))
        return step

    def test_a_task_history_with_a_kept_unqualified_original(self):
        self.invalidated(derived.CandidateChangeTests.unqualified)
        step = self.unqualified_step("greet", False)
        # Its open for a and its resolved for b are rows, neither counted.
        self.assertEqual({(judgment.written, judgment.counted) for judgment in step.judgments},
                         {("open", False), ("resolved", False)})

    def test_a_source_only_invalidated_dispatch_is_indexed_on_the_next_worker(self):
        _, kept = self.invalidated(derived.CandidateChangeTests.unreadable)
        backend, _ = self.last
        packet = batches.calls(backend, role="worker")[3]["packet"]
        earlier, _, invalidated = index_records(packet)
        self.assertNotIn("dispositions", earlier)
        self.assertNotIn("review", kept)
        latest = packet["latest_prior_review"]
        self.assertEqual(latest["review_source"], kept["review_source"])
        self.assertEqual(latest["status"], "invalidated")
        self.assertNotIn("review", latest)
        self.assertNotIn("worker_source", latest)
        self.assertEqual(invalidated, {**kept["review_source"], "attempt": kept["attempt"], "status": "invalidated",
                                       "diff_artifact": kept["diff_artifact"], "verification": kept["verification"]})
        for field in ("diff_artifact", "verification"):
            self.assertEqual(latest[field], invalidated[field])
        self.assertNotIn("summary", read_json(Path(invalidated["artifact"])))

    def test_a_whole_run_history_with_a_left_unqualified_original(self):
        backend, engine, _, _ = self.left(derived.WholeRunLeaveTests.rejects_without_evidence)
        self.assertEqual(self.engine(backend).resume(engine.run["id"])["status"], "completed")
        self.unqualified_step("final", True)

    def test_a_left_rejection_keeps_its_status_and_candidate_evidence_in_the_next_review_index(self):
        backend, engine, left, _ = self.left(derived.WholeRunLeaveTests.rejects)
        self.assertEqual(self.engine(backend).resume(engine.run["id"])["status"], "completed")
        packet = batches.calls(backend, kind="final_review")[1]["packet"]
        self.assertEqual(index_records(packet), [{**left["review_source"], "status": "left_rejected",
                                                  **{key: left[key] for key in ("attempt", "head", "diff_artifact",
                                                                                "verification")}}])
        for field in ("head", "diff_artifact", "verification"):
            self.assertEqual(packet["latest_prior_review"][field], index_records(packet)[0][field])

    def test_candidate_reference_copies_must_match_the_frozen_dispatch(self):
        engine = self.engine()
        run = engine.start("Implement greet", batches.plan())
        files = run_files(engine.context)
        for task_id, whole_run, record, changes in (
            ("greet", False, run["review_history"]["greet"][0],
             {"diff_artifact": "", "verification": None, "worker_source": {}, "attempt": True}),
            ("final", True, run["final_history"][0], {"head": ""}),
        ):
            row, = verify_history(run, task_id, files=files, whole_run=whole_run).review_records
            self.assertEqual(row["verification"], record["verification"])
            for field, wrong_value in changes.items():
                with self.subTest(task_id=task_id, field=field), patch.dict(record, {field: wrong_value}):
                    with self.assertRaises(EvidenceError) as caught:
                        verify_history(run, task_id, files=files, whole_run=whole_run)
                    self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]),
                                     ("evidence", "runtime_integrity"))


class PacketEvidenceTests(RepoCase):
    """Case 4: before a worker packet is built, damaged history evidence stops the build as evidence/runtime_integrity,
    with no review-key or rework index written and no model called."""

    def stopped_before_the_fourth_worker(self):
        """Review 1 reports a; reviews 2 and 3 answer it open; the run dies once the decide's directive is saved.

        The decide before it already published the review-key index the fourth worker's packet holds (its feedback
        shows review 3, whose history it indexes); the commander's case, where the stopped build would publish a new
        one, is test_rework's CommanderPacketEvidenceTests."""
        def change(backend, kwargs, packet, result):
            reviews = len(batches.calls(backend, kind="review"))
            if kwargs["role"] == "worker":
                batches.touch(kwargs, backend)
            elif kwargs["kind"] == "review" and reviews == 1:
                set_review(result, [{**finding(), "id": "a"}])
            elif kwargs["kind"] == "review" and reviews in (2, 3):
                result["finding_dispositions"][finding_key(packet, "a")] = {"status": "open", "evidence": ["still fails"]}
        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        crash, state = crash_after_save(engine, lambda run: "pending_directive" in run
                                        and len(run["review_history"].get("greet", [])) == 3)
        with crash, self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", batches.plan())
        self.assertTrue(state["fired"])
        return backend, engine

    def indexes(self, engine):
        return {path: path.read_bytes() for path in (engine.directory / "input-indexes").rglob("*") if path.is_file()}

    def resume_stopped(self, backend, engine):
        """Resume once: the stop, the roles whose packet builds began (and "raised" where one stopped), and the
        review dispatches whose originals the history check judged."""
        built, judged = [], []
        build, judgment = packets.PacketBuilder.runtime_packet, review_progress._historical_judgment

        def building(service, packet, *, role, kind, task_id):
            built.append(role)
            try:
                return build(service, packet, role=role, kind=kind, task_id=task_id)
            except HarnessError:
                built.append("raised")
                raise

        def judging(run, entry, *, files):
            judged.append(entry["review_source"]["dispatch_id"])
            return judgment(run, entry, files=files)
        calls, indexes = len(backend.calls), self.indexes(engine)
        with patch.object(packets.PacketBuilder, "runtime_packet", building), \
                patch.object(review_progress, "_historical_judgment", judging), \
                patch.object(packets, "latest_review_view", side_effect=AssertionError("compacted an unchecked history")), \
                self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"])
        self.assertEqual(derived.stop_of(caught.exception), ("evidence", "runtime_integrity"))
        self.assertEqual(batches.stop_of(batches.state(engine)), ("evidence", "runtime_integrity"))
        self.assertEqual(built, ["worker", "raised"])
        self.assertEqual(len(backend.calls), calls)
        self.assertEqual(self.indexes(engine), indexes)
        return judged

    def damage(self, engine, *, original):
        """Rebind review 2's saved mapping copy and, with ``original``, change its returned original too."""
        saved = derived.rewrite(engine, lambda saved: saved["review_history"]["greet"][1]["required_findings"][0]
                                .update(label="rebound"))
        record = saved["review_history"]["greet"][1]
        if original:
            artifact = Path(record["review_source"]["artifact"])
            returned = read_json(artifact)
            returned["summary"] += " (edited)"
            write_json(artifact, returned)
        return record

    def test_an_untampered_history_reaches_the_fourth_worker(self):
        """The control: on the same history left intact, the resume builds the fourth worker's packet and calls it,
        holding the review-key index the decide published before the stop."""
        backend, engine = self.stopped_before_the_fourth_worker()
        indexes, calls = self.indexes(engine), len(backend.calls)
        self.assertEqual(self.engine(backend).resume(engine.run["id"])["status"], "completed")
        packet = backend.calls[calls]["packet"]
        self.assertEqual(backend.calls[calls]["role"], "worker")
        published = Path(packet["input_evidence_indexes"][packet["prior_reviews_index"]["input_index"]]["artifact"])
        self.assertIn(published, indexes)

    def test_a_changed_original_and_copy_stop_at_source_authentication(self):
        backend, engine = self.stopped_before_the_fourth_worker()
        record = self.damage(engine, original=True)
        judged = self.resume_stopped(backend, engine)
        # The runtime's own source check refuses the record, and the copy was never compared: the stop came first.
        with self.assertRaises(HarnessError):
            validate_review_source(batches.state(engine), "greet", record, files=run_files(engine.context))
        self.assertNotIn(record["review_source"]["dispatch_id"], judged)

    def test_a_changed_copy_alone_stops_after_source_authentication(self):
        backend, engine = self.stopped_before_the_fourth_worker()
        record = self.damage(engine, original=False)
        judged = self.resume_stopped(backend, engine)
        validate_review_source(batches.state(engine), "greet", record, files=run_files(engine.context))
        self.assertEqual(judged[-1], record["review_source"]["dispatch_id"])


if __name__ == "__main__":
    unittest.main()
