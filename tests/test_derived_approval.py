"""A review has no verdict field: the runtime derives approval, and an output failing the whole review contract
is redone, never reworked (design 1, 3.1-3.3)."""
import copy
import hashlib
import os
from pathlib import Path
from unittest.mock import patch

from harness import dispatch, git, stops
from harness.receipts import ResultReceipts
from harness.recovery import run_files
from harness.review_progress import frozen_judgment
from harness.util import HarnessError, read_json, write_json
from test_final_attempt_switch import KEY as FINAL_KEY, before_judgment
from test_harness import RepoCase, crash_after_save
import test_review_batches as batches   # by module: a TestCase imported by name is collected again here
from test_runtime_changes import ScriptedBackend, finding, finding_key, revised, set_review, trigger_kind
from test_review_conflicts import accept_conflict


def reviews(backend):
    return batches.calls(backend, kind="review")


def labels(call):
    return [row["label"] for row in call["packet"].get("required_findings", [])]


def entries(run, kind="review"):
    return [entry for entry in run["dispatches"] if entry.get("role") == "reviewer" and entry.get("kind") == kind
            and entry.get("invoked")]


def stop_of(error):
    stop = stops.of(error)
    return stop["kind"], stop["reason"]


def rework_statuses(backend, call):
    """The blocking rows of the rework in the last decide packet before ``call``: each label's status, every row
    read from the packet's findings_index when it has one (an advisory row has no status)."""
    position = next(number for number, item in enumerate(backend.calls) if item is call)
    packet = [item for item in backend.calls[:position] if item["role"] == "commander"][-1]["packet"]
    rework = packet["rework"]
    rows = rework["open_findings"]
    if "findings_index" in rework:
        index = packet["input_evidence_indexes"][rework["findings_index"]["input_index"]]
        rows = read_json(Path(index["artifact"]))["records"]
    return {row["label"]: row["status"] for row in rows if "status" in row}


def rewrite(engine, change):
    """Edit the saved ledger outside the runtime, as a damaged or hand-edited state file."""
    saved = batches.state(engine)
    change(saved)
    write_json(engine.directory / "state.json", saved)
    return saved


class DerivedApprovalTests(RepoCase):
    def setUp(self):
        super().setUp()
        self.config.data["runtime"].update(max_attempts=10)

    def test_an_approval_is_derived_and_a_verdict_field_is_invalid_output(self):
        """Case 6: an approving original has no verdict field; one that adds it is invalid output, redone once."""
        def change(backend, kwargs, packet, result):
            if kwargs["kind"] == "review" and len(reviews(backend)) == 1:
                result["verdict"] = "approve"
        run = self.engine(ScriptedBackend(change)).start("Implement greet", batches.plan())
        self.assertEqual(run["status"], "completed")
        first, second = entries(run)
        self.assertEqual((first["status"], second["status"], second["retry_of"]), ("invalid", "completed", first["id"]))
        for entry in entries(run) + entries(run, "final_review"):
            self.assertNotIn("verdict", read_json(Path(entry["review_request"]["artifact"]))["schema"]["properties"])
            if entry["status"] == "completed":
                self.assertNotIn("verdict", read_json(engine_dispatch(run, entry["id"]) / "returned-result.json"))
        self.assertEqual([record["review_source"]["dispatch_id"] for record in run["review_history"]["greet"]],
                         [second["id"]])

    def test_an_invalid_dispatch_without_a_record_is_judged_by_its_dispatch_id(self):
        """frozen_judgment needs no record's mapping: a status=invalid dispatch that no history registers is judged
        from its ID and original alone, under the request it froze."""
        def change(backend, kwargs, packet, result):
            if kwargs["kind"] == "review" and len(reviews(backend)) == 1:
                set_review(result, [{**finding(evidence=[]), "id": "bare"}])
        engine = self.engine(ScriptedBackend(change))
        with self.assertRaises(HarnessError):   # its veto holds the redo's approval for the operator
            engine.start("Implement greet", batches.plan())
        run = batches.state(engine)
        invalid, redo = entries(run)[:2]
        self.assertEqual((invalid["status"], redo["retry_of"]), ("invalid", invalid["id"]))
        registered = {record["review_source"]["dispatch_id"] for records in run["review_history"].values()
                      for record in records}
        self.assertNotIn(invalid["id"], registered)
        files = run_files(engine.context)
        judgment = frozen_judgment(run, invalid["id"], read_json(Path(invalid["invalid_output"]["artifact"])), files=files)
        self.assertEqual((judgment.state, judgment.readable), ("invalid", True))
        original = read_json(engine_dispatch(run, redo["id"]) / "returned-result.json")
        self.assertEqual(frozen_judgment(run, redo["id"], original, files=files).state, "valid")
        # The same original under the other dispatch's request is judged by that request: its envelope differs.
        self.assertEqual(frozen_judgment(run, invalid["id"], original, files=files).state, "invalid")

    def redone_after_rejection(self, disposition, *, veto=False):
        """The first review rejects with one finding; the second answers its row with ``disposition`` (no new
        finding); a fresh review redoes it and approves. A ``veto`` in the second holds that approval for the
        operator, who accepts it here."""
        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                batches.touch(kwargs, backend)
            elif kwargs["kind"] == "review" and len(reviews(backend)) == 1:
                set_review(result, [{**finding(), "id": "first"}])
            elif kwargs["kind"] == "review" and len(reviews(backend)) == 2:
                result["finding_dispositions"][finding_key(packet, "first")] = dict(disposition)
        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        if veto:
            with self.assertRaises(HarnessError):
                engine.start("Implement greet", batches.plan())
            run = accept_conflict(self, backend, engine, [entries(batches.state(engine))[1]["id"]])
        else:
            run = engine.start("Implement greet", batches.plan())
        self.assertEqual(run["status"], "completed")
        first, invalid, redo = entries(run)
        self.assertEqual((invalid["status"], redo["retry_of"]), ("invalid", invalid["id"]))
        self.assertEqual(invalid["invalid_output"]["artifact"],
                         str(engine_dispatch(run, invalid["id"]) / "returned-result.json"))
        # Neither the commander nor a worker was called between the invalid review and its redo.
        trace = [(call["role"], call["kind"]) for call in backend.calls]
        start = [index for index, item in enumerate(trace) if item == ("reviewer", "review")][1]
        self.assertEqual(trace[start:start + 2], [("reviewer", "review")] * 2)
        self.assertEqual(run["attempts"]["greet"], 2)
        self.assertEqual(labels(reviews(backend)[2]), ["first"])
        self.assertEqual([record["review_source"]["dispatch_id"] for record in run["review_history"]["greet"]],
                         [first["id"], redo["id"]])

    def test_only_not_checked_dispositions_are_invalid_output_and_redone(self):
        """Case 6: not_checked with no blocking finding and no open row is no reason to rework."""
        self.redone_after_rejection({"status": "not_checked", "evidence": ["not inspected"]})

    def test_an_open_disposition_without_evidence_is_invalid_output_and_redone(self):
        """Case 6: open needs evidence that the candidate still fails the row."""
        self.redone_after_rejection({"status": "open", "evidence": []}, veto=True)

    def test_a_qualified_rejection_reworks_new_blocking_findings_and_unresolved_old_ones(self):
        """Case 6: the worker's rows are the new blocking finding plus the old finding answered open."""
        def change(backend, kwargs, packet, result):
            count = len(reviews(backend))
            if kwargs["role"] == "worker":
                batches.touch(kwargs, backend)
            elif kwargs["kind"] == "review" and count == 1:
                set_review(result, [{**finding(), "id": "fixed"}, {**finding(), "id": "kept"}])
            elif kwargs["kind"] == "review" and count == 2:
                result["finding_dispositions"][finding_key(packet, "kept")] = {
                    "status": "open", "evidence": ["the edge case still fails"]}
                set_review(result, [{**finding(), "id": "new"}])
        backend = ScriptedBackend(change)
        run = self.engine(backend).start("Implement greet", batches.plan())
        self.assertEqual(run["status"], "completed")
        first, second, _ = entries(run)
        rows = batches.calls(backend, role="worker")[2]["packet"]["required_findings"]
        self.assertEqual([(row["label"], row["review_dispatch_id"], row["finding_index"]) for row in rows],
                         [("kept", first["id"], 1), ("new", second["id"], 0)])


def engine_dispatch(run, ident):
    return Path(next(entry for entry in run["dispatches"] if entry["id"] == ident)["review_request"]["artifact"]).parent


class AcceptanceGateTests(RepoCase):
    """Case 7: the acceptance gate judges the pending original again under its frozen request."""

    def unqualified_approval(self, engine):
        """The approving original, its digest and every ledger copy rewritten consistently: no blocking finding, an
        advisory message over its bound. Bytes and bindings agree; only the contract fails."""
        def change(saved):
            pending = saved["pending_acceptance"]
            path = Path(pending["review_source"]["artifact"])
            original = read_json(path)
            original["findings"] = [finding("advisory", message="x" * 4001)]
            write_json(path, original)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            review = {key: value for key, value in original.items() if key not in ("task_id", "dispatch_id")}
            ident = pending["review_source"]["dispatch_id"]
            holders = [pending] + [record for record in saved["review_history"]["greet"]
                                   if record["review_source"]["dispatch_id"] == ident]
            for holder in holders:
                holder["review"] = review
                holder["review_source"]["artifact_digest"] = digest
        return rewrite(engine, change)

    def stopped_at(self, predicate):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        crash, state = crash_after_save(engine, predicate)
        with crash, self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", batches.plan())
        self.assertTrue(state["fired"])
        return backend, engine, git.head(engine.worktree)

    def assert_refused(self, backend, engine, head):
        calls = len(backend.calls)
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"])
        self.assertEqual(stop_of(caught.exception), ("evidence", "runtime_integrity"))
        saved = batches.state(engine)
        self.assertEqual(saved["accepted"], {})
        self.assertIn("pending_acceptance", saved)
        self.assertEqual((git.head(engine.worktree), saved["expected_head"]), (head, head))
        self.assertEqual(len(backend.calls), calls)

    def test_an_unqualified_pending_original_is_not_committed(self):
        backend, engine, head = self.stopped_at(lambda run: "pending_acceptance" in run)
        self.unqualified_approval(engine)
        self.assert_refused(backend, engine, head)

    def test_a_written_intent_does_not_commit_an_unqualified_pending_original(self):
        backend, engine, head = self.stopped_at(lambda run: "intent" in run.get("pending_acceptance", {}))
        self.unqualified_approval(engine)
        self.assert_refused(backend, engine, head)


class CandidateChangeTests(RepoCase):
    """Cases 8 and 10 and the source-only record: a task review whose candidate changed during the call."""

    def setUp(self):
        super().setUp()
        self.config.data["runtime"].update(max_attempts=10)

    def invalidated(self, third, *, mark=None, edit=None):
        """Review 1 reports ``a``; review 2 resolves it and reports ``b``; review 3, while the candidate changes,
        answers ``a`` open and ``b`` resolved and returns ``third`` (it edits the result). The run stops on the
        change; the resume keeps review 3 as invalidated and stops right after that save; ``mark`` then edits
        the kept record (``edit``, the whole history); the next resume reaches the fourth worker. Returns its
        rows' labels and the record; ``self.index`` is the rework of the decide just before that worker."""
        def change(backend, kwargs, packet, result):
            count = len(reviews(backend))
            if kwargs["role"] == "worker":
                batches.touch(kwargs, backend)
            elif kwargs["kind"] == "review" and count == 1:
                set_review(result, [{**finding(), "id": "a"}])
            elif kwargs["kind"] == "review" and count == 2:
                set_review(result, [{**finding(), "id": "b"}])
            elif kwargs["kind"] == "review" and count == 3:
                self.assertEqual(labels(reviews(backend)[2]), ["a", "b"])
                result["finding_dispositions"][finding_key(packet, "a")] = {
                    "status": "open", "evidence": ["the edge case fails again"]}
                third(result)
                batches.touch(kwargs, backend)
        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", batches.plan())
        self.assertEqual(stop_of(caught.exception), ("workspace_mismatch", "candidate_changed"))
        resumed = self.engine(backend)
        crash, state = crash_after_save(resumed, lambda run: "pending_task" not in run and any(
            record.get("status") == "invalidated" for record in run["review_history"].get("greet", [])))
        with crash, self.assertRaises(KeyboardInterrupt):
            resumed.resume(engine.run["id"])
        self.assertTrue(state["fired"])
        if mark is not None:
            edit = lambda history: mark(history[-1])
        if edit is not None:
            rewrite(engine, lambda saved: edit(saved["review_history"]["greet"]))
        self.engine(backend).resume(engine.run["id"])
        record = batches.state(engine)["review_history"]["greet"][2]
        self.assertEqual(record["status"], "invalidated")
        worker = batches.calls(backend, role="worker")[3]
        self.index = rework_statuses(backend, worker)
        # The decide's rework, from its own traversal of the same ledger, is open exactly for the rows the worker must repair.
        self.assertEqual(sorted(label for label, status in self.index.items() if status == "open"),
                         sorted(labels(worker)))
        return labels(worker), record

    @staticmethod
    def qualified(result):
        set_review(result, [{**finding(), "id": "c"}])

    @staticmethod
    def unqualified(result):
        set_review(result, [{**finding(evidence=[]), "id": "c"}])

    @staticmethod
    def unreadable(result):
        set_review(result, [{**finding(), "id": "c"}])
        result.pop("summary")

    def test_a_qualified_original_reports_and_reopens_but_never_closes(self):
        """Case 8: c becomes a row, a reopens, and b, resolved only by the invalidated review, stays open."""
        rows, record = self.invalidated(self.qualified)
        self.assertEqual(rows, ["a", "b", "c"])
        self.assertNotIn("validation_error", record)

    def test_an_unqualified_original_reports_and_reopens_nothing(self):
        """Case 8: neither c nor a reopened row; b stays open."""
        rows, record = self.invalidated(self.unqualified)
        self.assertEqual(rows, ["b"])
        self.assertIn("review", record)

    def test_admission_reads_no_ledger_mark(self):
        """Case 10: a copied validation_error does not drop a qualified record's rows; a removed one does not
        admit an unqualified record's."""
        rows, _ = self.invalidated(self.qualified, mark=lambda record: record.update(validation_error="copied"))
        self.assertEqual(rows, ["a", "b", "c"])

    def test_a_removed_mark_admits_nothing(self):
        rows, _ = self.invalidated(self.unqualified, mark=lambda record: record.pop("validation_error"))
        self.assertEqual(rows, ["b"])

    def test_a_source_only_record_loads_and_judges_alike_without_its_description(self):
        """Ruling (blocker 2): an unreadable original is kept with only its source; without validation_error the
        ledger still loads from disk and the record contributes nothing."""
        rows, record = self.invalidated(self.unreadable, mark=lambda record: record.pop("validation_error"))
        self.assertEqual(rows, ["b"])
        self.assertNotIn("review", record)
        self.assertNotIn("validation_error", record)

    def test_the_rework_agrees_with_the_worker_rows_after_an_unqualified_original(self):
        """Review blocker 1: the decide's rework neither lists the unqualified original's c nor lets its open
        reopen a, which review 2 resolved."""
        rows, _ = self.invalidated(self.unqualified)
        self.assertEqual(rows, ["b"])
        self.assertEqual(self.index, {"a": "resolved", "b": "open"})

    def test_the_rework_reads_no_ledger_mark(self):
        """Review blocker 1: a validation_error copied onto review 2's qualified record (which resolved a) and one
        removed from the unqualified original leave the rework as it is."""
        def edit(history):
            history[1]["validation_error"] = "copied"
            history[-1].pop("validation_error")
        rows, _ = self.invalidated(self.unqualified, edit=edit)
        self.assertEqual(rows, ["b"])
        self.assertEqual(self.index, {"a": "resolved", "b": "open"})

    def test_a_qualified_original_without_its_copy_is_damaged_evidence(self):
        """Ruling (blocker 2): dropping a qualified record's review copy cannot erase its findings."""
        with self.assertRaises(HarnessError) as caught:
            self.invalidated(self.qualified, mark=lambda record: record.pop("review"))
        self.assertEqual(stop_of(caught.exception), ("evidence", "runtime_integrity"))


class WholeRunLeaveTests(RepoCase):
    """Cases 9 and 10 for the whole-run history: an attempt left while its review was returned."""

    def left(self, review, *, mark=None):
        """The first whole-run review (on A) returns ``review``'s edit and the run stops before it is judged; on B
        the attempt is left and the run stops right after; ``mark`` then edits the left record. Returns the
        backend, the engine, the left record and A's file mode."""
        def change(backend, kwargs, packet, result):
            if kwargs["kind"] == "final_review" and len(batches.calls(backend, kind="final_review")) == 1:
                review(result)
        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        with before_judgment(backend, 1), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", batches.plan())
        hello = engine.worktree / "hello.py"
        mode = os.stat(hello).st_mode & 0o777
        os.chmod(hello, 0o664 if mode != 0o664 else 0o646)                       # B
        resumed = self.engine(backend)
        with batches.interrupt_at_event(resumed, "final_attempt_left"), self.assertRaises(KeyboardInterrupt):
            resumed.resume(engine.run["id"])
        if mark is not None:
            rewrite(engine, lambda saved: mark(saved["final_history"][0]))
        return backend, engine, batches.state(engine)["final_history"][0], mode

    def back_on_a(self, backend, engine, mode):
        os.chmod(engine.worktree / "hello.py", mode)
        calls = len(backend.calls)
        try:
            self.engine(backend).resume(engine.run["id"])
        except HarnessError:
            pass
        return [(call["role"], call["kind"]) for call in backend.calls[calls:]]

    @staticmethod
    def rejects(result):
        set_review(result, [{**finding(), "id": "found-on-a"}])

    @staticmethod
    def rejects_without_evidence(result):
        set_review(result, [{**finding(evidence=[]), "id": "found-on-a"}])

    @staticmethod
    def unreadable(result):
        set_review(result, [{**finding(), "id": "found-on-a"}])
        result.pop("summary")

    def test_a_qualified_rejection_is_left_rejected_and_its_snapshot_needs_a_decide(self):
        backend, engine, record, mode = self.left(self.rejects)
        self.assertEqual(record["status"], "left_rejected")
        self.assertEqual(self.back_on_a(backend, engine, mode)[0], ("commander", "decide"))

    def reviewed_again(self, review, *, veto=False):
        backend, engine, record, mode = self.left(review)
        self.assertEqual(record["status"], "invalidated")
        self.assertEqual(self.back_on_a(backend, engine, mode)[0], ("reviewer", "final_review"))
        if veto:
            # The left original's veto holds A's new approval for the operator (review_conflicts).
            accept_conflict(self, backend, engine, [record["review_source"]["dispatch_id"]])
        self.assertEqual(batches.state(engine)["status"], "completed")
        return record

    def test_a_left_unqualified_rejection_is_invalidated_and_its_snapshot_is_reviewed_again(self):
        self.assertIn("review", self.reviewed_again(self.rejects_without_evidence, veto=True))

    def test_a_left_unreadable_original_is_invalidated_and_kept_with_only_its_source(self):
        self.assertNotIn("review", self.reviewed_again(self.unreadable, veto=True))

    def test_a_left_approval_is_invalidated_and_its_snapshot_is_reviewed_again(self):
        self.reviewed_again(lambda result: None)

    def batch_on_b(self, review, mark):
        """Resumed on B: the new attempt's first whole-run review batch, read after the run completes."""
        backend, engine, _, _ = self.left(review, mark=mark)
        calls = len(backend.calls)
        run = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(run["status"], "completed")
        call = [call for call in backend.calls[calls:] if call["kind"] == "final_review"][0]
        return labels(call)

    def test_a_copied_mark_keeps_a_left_rejections_finding_in_the_completion_batch(self):
        """Case 10, whole run: the loaded record's qualified original decides, not its validation_error."""
        self.assertEqual(self.batch_on_b(self.rejects, lambda record: record.update(validation_error="copied")),
                         ["found-on-a"])

    def test_a_removed_mark_admits_no_finding_of_a_left_unqualified_original(self):
        self.assertEqual(self.batch_on_b(self.rejects_without_evidence, lambda record: record.pop("validation_error")),
                         [])

    def test_a_left_unqualified_originals_finding_is_not_in_the_batch(self):
        """Review blocker 1, whole run: the left unqualified original's finding is not in the batch."""
        self.assertEqual(self.batch_on_b(self.rejects_without_evidence, None), [])

    def test_a_left_source_only_record_loads_without_its_description(self):
        """Ruling (blocker 2), whole run: a source-only invalidated record without validation_error loads."""
        self.assertEqual(self.batch_on_b(self.unreadable, lambda record: record.pop("validation_error")), [])

    def test_a_blocking_entry_presented_as_an_approval_is_damaged_evidence(self):
        """Case 10: a left rejection relabelled approved."""
        backend, engine, _, _ = self.left(self.rejects, mark=lambda record: record.update(status="approved"))
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"])
        self.assertEqual(stop_of(caught.exception), ("evidence", "runtime_integrity"))


class WholeRunReworkTests(RepoCase):
    """Review blocker 1, whole run: the rework reuses the traversal's conclusions on a usable whole-run record."""

    def test_a_description_copied_onto_a_usable_whole_run_record_leaves_the_rework(self):
        """Whole-run review 1 reports g1; review 2 resolves it and reports g2; a validation_error copied onto
        review 2's record leaves g1 resolved and g2 open in the rework of the decide before review 3."""
        def change(backend, kwargs, packet, result):
            finals = len(batches.calls(backend, kind="final_review"))
            if kwargs["kind"] == "final_review" and finals <= 2:
                set_review(result, [{**finding(), "id": f"g{finals}"}])
            elif trigger_kind(kwargs, packet) == "final":
                task = copy.deepcopy(packet["original_tasks"][0])
                task.update(id=f"correct{finals}", depends_on=["greet"])
                revised(result, packet, "Resolve final findings", new_tasks=[task])
            elif kwargs["role"] == "worker" and kwargs["task"]["id"].startswith("correct"):
                batches.touch(kwargs, backend)
        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        crash, state = crash_after_save(engine, lambda run: [record.get("status") for record in run["final_history"]]
                                        == ["rejected", "rejected"])
        with crash, self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", batches.plan())
        self.assertTrue(state["fired"])
        rewrite(engine, lambda saved: saved["final_history"][1].update(validation_error="copied"))
        run = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(run["status"], "completed")
        third = batches.calls(backend, kind="final_review")[2]
        self.assertEqual(labels(third), ["g1", "g2"])
        self.assertEqual(rework_statuses(backend, third), {"g1": "resolved", "g2": "open"})


def task_review_before_judgment(backend, at):
    """Stop once before the task review receipt is judged, when ``at`` task reviews have been called."""
    original, raised = ResultReceipts.finish_review_receipt, []

    def interrupt(service, key):
        if key == "reviewer:review:greet" and len(batches.calls(backend, kind="review")) == at and not raised:
            raised.append(True)
            raise KeyboardInterrupt()
        return original(service, key)
    return patch.object(ResultReceipts, "finish_review_receipt", autospec=True, side_effect=interrupt)


def returning(raw, task_id):
    """The first review returned for ``task_id`` is written as ``raw``: the receipt binds these bytes' digest."""
    original, done = dispatch.write_json, []

    def write(path, value):
        if (Path(path).name == "returned-result.json" and not done and isinstance(value, dict)
                and value.get("task_id") == task_id and "findings" in value):
            done.append(True)
            Path(path).write_bytes(raw)
            return None
        return original(path, value)
    return patch.object(dispatch, "write_json", side_effect=write)


class UndecodableKeptOriginalTests(RepoCase):
    """Review blocker 2: one decoding rule for a kept original's writer and every later traversal. Bytes that
    match their saved digest but do not decode are an unqualified original; bytes that differ are damaged."""

    UNDECODABLE = b"{"

    def kept(self, kind, *, altered):
        """The first review of ``kind`` returns ``{`` and the run stops before its judgment, the receipt bound to
        those bytes; the candidate changes; the resume keeps the original and stops right after that save.
        ``altered`` then changes the kept bytes. Returns the backend, the engine and the record."""
        backend = ScriptedBackend()
        engine = self.engine(backend)
        stop = before_judgment(backend, 1) if kind == "final_review" else task_review_before_judgment(backend, 1)
        with returning(self.UNDECODABLE, "final" if kind == "final_review" else "greet"), stop, \
                self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", batches.plan())
        key = FINAL_KEY if kind == "final_review" else "reviewer:review:greet"
        receipt = batches.state(engine)["review_receipts"][key]
        self.assertEqual(receipt["artifact_digest"], hashlib.sha256(self.UNDECODABLE).hexdigest())
        original = Path(receipt["artifact"])
        hello = engine.worktree / "hello.py"
        if kind == "final_review":
            os.chmod(hello, 0o664 if os.stat(hello).st_mode & 0o777 != 0o664 else 0o646)
        else:
            hello.write_text(hello.read_text(encoding="utf-8") + "# changed during the review\n", encoding="utf-8")
        resumed = self.engine(backend)
        if kind == "final_review":
            interrupt = batches.interrupt_at_event(resumed, "final_attempt_left")
        else:
            interrupt, _ = crash_after_save(resumed, lambda run: "pending_task" not in run and any(
                record.get("status") == "invalidated" for record in run["review_history"].get("greet", [])))
        with interrupt, self.assertRaises(KeyboardInterrupt):
            resumed.resume(engine.run["id"])
        saved = batches.state(engine)
        record = (saved["final_history"] if kind == "final_review" else saved["review_history"]["greet"])[0]
        self.assertEqual(record["status"], "invalidated")
        self.assertNotIn("review", record)
        self.assertEqual(record["review_source"]["artifact_digest"], hashlib.sha256(self.UNDECODABLE).hexdigest())
        self.assertNotIn(key, saved["review_receipts"])
        if altered:
            original.write_bytes(b"}")
        return backend, engine, record

    def resumed_calls(self, backend, engine):
        calls = len(backend.calls)
        run = self.engine(backend).resume(engine.run["id"])
        return run, [(call["role"], call["kind"]) for call in backend.calls[calls:]]

    def test_a_left_undecodable_original_is_kept_and_the_run_reviews_again(self):
        """The left attempt's undecodable original reports, reopens and closes nothing; the resume, loading the
        ledger from disk, reviews the new snapshot and completes, as the tree before T4 did."""
        backend, engine, _ = self.kept("final_review", altered=False)
        run, calls = self.resumed_calls(backend, engine)
        self.assertEqual(run["status"], "completed")
        self.assertEqual(calls, [("reviewer", "final_review")])
        self.assertEqual(labels(batches.calls(backend, kind="final_review")[1]), [])
        self.assertEqual([record["status"] for record in run["final_history"]], ["invalidated", "approved"])

    def test_a_kept_original_whose_bytes_changed_is_damaged_evidence(self):
        backend, engine, _ = self.kept("final_review", altered=True)
        calls = len(backend.calls)
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"])
        self.assertEqual(stop_of(caught.exception), ("evidence", "runtime_integrity"))
        self.assertEqual(len(backend.calls), calls)

    def test_an_undecodable_original_kept_on_a_task_candidate_change_is_kept_and_the_task_reworks(self):
        backend, engine, _ = self.kept("review", altered=False)
        run, calls = self.resumed_calls(backend, engine)
        self.assertEqual(run["status"], "completed")
        # As the tree before T4: the changed candidate goes to the commander, then the task is reworked.
        self.assertEqual(calls, [("commander", "decide"), ("worker", "implement"), ("reviewer", "review"),
                                 ("reviewer", "final_review")])
        self.assertEqual(labels(batches.calls(backend, role="worker")[1]), [])
        self.assertEqual([record.get("status") for record in run["review_history"]["greet"]], ["invalidated", None])

    def test_a_task_kept_original_whose_bytes_changed_is_damaged_evidence(self):
        backend, engine, _ = self.kept("review", altered=True)
        calls = len(backend.calls)
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"])
        self.assertEqual(stop_of(caught.exception), ("evidence", "runtime_integrity"))
        self.assertEqual(len(backend.calls), calls)
