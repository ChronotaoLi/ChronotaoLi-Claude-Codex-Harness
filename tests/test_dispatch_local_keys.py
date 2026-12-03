"""Keys never leave the dispatch that receives them (design 1, 3.5 and 7.1 cases 18 and 19).

A past review's dispositions reach a packet only as identity rows read from the checked mapping of its dispatch:
inline, the open rows of the review shown with counts over all of them; every row, evidence included, in the
digest-bound prior_reviews_index. A worker's repair claims and preflight gaps name findings by identity.
"""
import copy
import hashlib
import json
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from harness import input_projection, ledger_shapes, review_progress, stops
from harness.context import REVIEW_CONTEXT_CHARS, compact_held_reviews, review_digest, review_view
from harness.task_lifecycle import TaskLifecycle
from harness.util import EvidenceError, HarnessError, ProcessTimeout, dump, read_json, write_json
from test_harness import RepoCase
from test_review_batches import calls, plan, scripted, state, stop_of, touch
from test_runtime_changes import (ScriptedBackend, decided, finding, finding_key, review_output, revised, set_review,
                                  trigger_kind, update)

KEY = re.compile(r"f\d+")
# The fields a dispatch's own keys may appear in: its required rows and, for a review, the worker's claims re-keyed onto them.
OWN = ("required_findings", "repair_claims")
OPEN_EVIDENCE = "B-open: hello.py still lacks the guard on the second branch"
NOT_CHECKED_EVIDENCE = "N-not-checked: the rejected-value branch was not exercised"


def foreign_keys(value, own=OWN):
    """Every path, outside a packet's own keyed fields, of an object keyed by f<n> or of a key field valued f<n>."""
    found = []

    def visit(item, path):
        if isinstance(item, dict):
            for key, child in item.items():
                if KEY.fullmatch(str(key)) or (key == "key" and isinstance(child, str) and KEY.fullmatch(child)):
                    found.append((*path, key))
                visit(child, (*path, key))
        elif isinstance(item, list):
            for index, child in enumerate(item):
                visit(child, (*path, index))
    for field, child in value.items():
        if field not in own:
            visit(child, (field,))
    return found


def index_records(packet):
    """A packet's prior_reviews_index records, read through input_evidence_indexes and checked by SHA256."""
    reference = packet["prior_reviews_index"]
    raw = Path(packet["input_evidence_indexes"][reference["input_index"]]["artifact"]).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == reference["input_index"]
    value = json.loads(raw)
    assert len(value["records"]) == reference["count"]
    return value["records"]


def row(record, index, label, status, evidence):
    return {"review_dispatch_id": record["review_source"]["dispatch_id"], "finding_index": index, "label": label,
            "status": status, "evidence": evidence}


def counts(open_=0, resolved=0, not_checked=0):
    return {"open": open_, "resolved": resolved, "not_checked": not_checked}


def labels(packet):
    return [(item["key"], item["label"]) for item in packet.get("required_findings", [])]


class LocalKeyCase(RepoCase):
    def setUp(self):
        super().setUp()
        self.config.data["runtime"]["max_attempts"] = 10

    def assert_no_foreign_keys(self, backend):
        """Case 18's generic check over every packet of the run and every index it read."""
        for number, call in enumerate(backend.calls):
            packet = call["packet"]
            self.assertEqual(foreign_keys(packet), [], (number, call["role"], call["kind"]))
            if "prior_reviews_index" in packet:
                self.assertEqual(foreign_keys({"records": index_records(packet)}), [], number)


class TaskKeySpaceTests(LocalKeyCase):
    """Review 1 reports A, B and N. Worker 2 blocks with repair claims; worker 3 repairs. Review 2, keyed A, B, N,
    resolves A, keeps B open, does not check N and reports C. Worker 4 is keyed B, N, C; review 3, keyed A, B, N, C,
    resolves every row and reports D; review 4 approves."""

    def backend(self):
        def change(backend, kwargs, packet, result):
            role, kind = kwargs["role"], kwargs["kind"]
            workers, reviews = len(calls(backend, role="worker")), len(calls(backend, kind="review"))
            if role == "worker":
                touch(kwargs, backend)
                if workers == 2:
                    self.assertEqual(set(result["repair_claims"]), {"f1", "f2", "f3"})
                    result.update(status="blocked", blocker_kind="task", blockers=["Which guard does the edge case need?"])
                    write_json(kwargs["job"] / "response.json", result)
            elif kind == "review" and reviews == 1:
                set_review(result, [{**finding(), "id": label} for label in "ABN"])
            elif kind == "review" and reviews == 2:
                dispositions = result["finding_dispositions"]
                dispositions[finding_key(packet, "B")] = {"status": "open", "evidence": [OPEN_EVIDENCE]}
                dispositions[finding_key(packet, "N")] = {"status": "not_checked", "evidence": [NOT_CHECKED_EVIDENCE]}
                set_review(result, [{**finding(), "id": "C"}])
            elif kind == "review" and reviews == 3:
                set_review(result, [{**finding(), "id": "D"}])
            elif trigger_kind(kwargs, packet) == "task" and (packet["trigger"]["feedback"] or {}).get("worker"):
                decided(result, "implement", selected_task="greet", instruction="Add the guard the edge case needs")
        return ScriptedBackend(change)

    def test_every_packet_holds_only_its_own_keys_and_past_dispositions_as_identity_rows(self):
        backend = self.backend()
        engine = self.engine(backend)
        result = engine.start("Implement greet", plan())
        self.assertEqual(result["status"], "completed")
        history = result["review_history"]["greet"]
        first, second, third = history[:3]
        workers, reviews = calls(backend, role="worker"), calls(backend, kind="review")
        commanders = calls(backend, role="commander")
        self.assertEqual((len(workers), len(reviews)), (5, 4))
        self.assert_no_foreign_keys(backend)
        # The key spaces differ: f1 is A in the second review and B for the fourth worker.
        self.assertEqual(labels(reviews[1]["packet"]), [("f1", "A"), ("f2", "B"), ("f3", "N")])
        self.assertEqual(labels(workers[3]["packet"]), [("f1", "B"), ("f2", "N"), ("f3", "C")])
        self.assertEqual(labels(reviews[2]["packet"]), [("f1", "A"), ("f2", "B"), ("f3", "N"), ("f4", "C")])

        # The blocked worker's claims reach neither the decide nor the next worker; its original keeps them.
        blocked = [d for d in result["dispatches"] if d["role"] == "worker" and d.get("invoked")][1]
        self.assertIn("repair_claims", read_json(engine.directory / "dispatches" / blocked["id"] / "returned-result.json"))
        decide = next(call for call in commanders if (call["packet"]["trigger"]["feedback"] or {}).get("worker"))
        self.assertEqual(decide["packet"]["trigger"]["feedback"]["worker"]["status"], "blocked")
        self.assertNotIn("repair_claims", decide["packet"]["trigger"]["feedback"]["worker"])
        self.assertEqual(workers[2]["packet"]["feedback"]["worker"]["status"], "blocked")
        self.assertNotIn("repair_claims", workers[2]["packet"]["feedback"]["worker"])

        # The decide after the second review sees its open row by identity, with counts over all three.
        shown = [row(first, 1, "B", "open", [OPEN_EVIDENCE])]
        rejected = next(call for call in commanders if (call["packet"]["trigger"]["feedback"] or {}).get("review_dispatch_id")
                        == second["review_source"]["dispatch_id"])["packet"]
        feedback = rejected["trigger"]["feedback"]
        self.assertEqual((feedback["review"]["dispositions"], feedback["review"]["disposition_counts"]),
                         (shown, counts(1, 1, 1)))
        self.assertEqual(feedback["review"]["review_content_sha256"],
                         review_digest(read_json(Path(second["review_source"]["artifact"]))))
        # Every disposition of the task's history is in the decide's index: not_checked with its evidence too.
        everything = [row(first, 0, "A", "resolved", second["review"]["finding_dispositions"]["f1"]["evidence"]),
                      *shown, row(first, 2, "N", "not_checked", [NOT_CHECKED_EVIDENCE])]
        self.assertEqual([(record["dispatch_id"], record["dispositions"]) for record in index_records(rejected) if "dispositions" in record],
                         [(second["review_source"]["dispatch_id"], everything)])

        # The next worker and the next review both see the open row and its evidence; the index has the rest.
        for packet in (workers[3]["packet"], reviews[2]["packet"]):
            latest = packet["latest_prior_review"]
            self.assertEqual(latest["review_source"]["dispatch_id"], second["review_source"]["dispatch_id"])
            self.assertEqual((latest["review"]["dispositions"], latest["review"]["disposition_counts"]),
                             (shown, counts(1, 1, 1)))
            self.assertEqual(index_records(packet)[1]["dispositions"], everything)
        self.assertTrue(workers[3]["packet"]["feedback"]["review_ref"])

        # A review that resolved every row shows none inline; its counts and the index hold them all.
        latest = workers[4]["packet"]["latest_prior_review"]
        self.assertEqual((latest["review"]["dispositions"], latest["review"]["disposition_counts"]), ([], counts(resolved=4)))
        records = index_records(workers[4]["packet"])
        self.assertEqual([record["dispatch_id"] for record in records],
                         [first["review_source"]["dispatch_id"], second["review_source"]["dispatch_id"],
                          third["review_source"]["dispatch_id"]])
        self.assertEqual([(item["label"], item["status"]) for item in records[2]["dispositions"]],
                         [("A", "resolved"), ("B", "resolved"), ("N", "resolved"), ("C", "resolved")])

    def test_a_misplaced_copy_in_saved_feedback_changes_no_projected_identity(self):
        """Case 19: a saved feedback holding a misaligned mapping copy and rows of its own still shows the checked mapping's rows."""
        actual = TaskLifecycle._finish_review
        planted = {}

        def finish(service, pending, record, *args):
            outcome = actual(service, pending, record, *args)
            if outcome == "rejected" and "finding_dispositions" in record["review"] and not planted:
                run = service.context.run
                copy_rows = copy.deepcopy(record["required_findings"])
                for item, other in zip(copy_rows, reversed(record["required_findings"])):
                    item.update(finding_index=other["finding_index"], label=other["label"])
                forged = [{"review_dispatch_id": "forged", "finding_index": 9, "label": "Z", "status": "open", "evidence": ["x"]}]
                run["feedback"] = {**run["feedback"], "required_findings": copy_rows,
                                   "review": {**run["feedback"]["review"], "dispositions": forged,
                                              "disposition_counts": counts(9)}}
                service.context.save()
                planted["dispatch"] = record["review_source"]["dispatch_id"]
            return outcome
        backend = self.backend()
        with patch.object(TaskLifecycle, "_finish_review", autospec=True, side_effect=finish):
            result = self.engine(backend).start("Implement greet", plan())
        self.assertEqual(result["status"], "completed")
        first = result["review_history"]["greet"][0]
        decide = next(call for call in calls(backend, role="commander")
                      if (call["packet"]["trigger"]["feedback"] or {}).get("review_dispatch_id") == planted["dispatch"])
        feedback = decide["packet"]["trigger"]["feedback"]
        self.assertNotIn("required_findings", feedback)
        self.assertEqual((feedback["review"]["dispositions"], feedback["review"]["disposition_counts"]),
                         ([row(first, 1, "B", "open", [OPEN_EVIDENCE])], counts(1, 1, 1)))
        # Its digest is of the authenticated original, as without the mixed-in fields, never of the saved copy.
        second = result["review_history"]["greet"][1]
        self.assertEqual(second["review_source"]["dispatch_id"], planted["dispatch"])
        self.assertEqual(feedback["review"]["review_content_sha256"],
                         review_digest(read_json(Path(second["review_source"]["artifact"]))))
        self.assert_no_foreign_keys(backend)

    def test_a_saved_worker_feedback_the_caller_cannot_read_is_damaged_evidence(self):
        """The decide's caller bounds the blocked second worker's saved feedback before any authentication; its copy's
        blockers are null."""
        actual, seen = TaskLifecycle.publish_worker_result, {}

        def publish(service, *args, **kwargs):
            outcome = actual(service, *args, **kwargs)
            feedback = service.context.run.get("feedback") or {}
            if (feedback.get("worker") or {}).get("status") == "blocked" and not seen:
                service.context.run["feedback"] = {**feedback, "worker": {**feedback["worker"], "blockers": None}}
                service.context.save()
                seen["calls"] = len(backend.calls)
            return outcome
        backend = self.backend()
        engine = self.engine(backend)
        with patch.object(TaskLifecycle, "publish_worker_result", publish), self.assertRaises(HarnessError):
            engine.start("Implement greet", plan())
        self.assertEqual(stop_of(state(engine)), ("evidence", "runtime_integrity"))
        self.assertEqual(len(backend.calls), seen["calls"])

    def test_dispositions_under_a_dispatch_the_traversal_did_not_check_stop_before_any_call(self):
        """Dispositions saved under another dispatch's identity, a worker's or a review's without a mapping, are never decoded."""
        for target in ("worker", "first review"):
            with self.subTest(target=target):
                self.setUp()
                actual, seen = TaskLifecycle._finish_review, {}

                def finish(service, pending, record, *args):
                    outcome = actual(service, pending, record, *args)
                    if outcome == "rejected" and "finding_dispositions" in record["review"] and not seen:
                        run = service.context.run
                        other = (Path(pending["worker_artifact"]).parent.name if target == "worker"
                                 else run["review_history"]["greet"][0]["review_source"]["dispatch_id"])
                        run["feedback"] = {**run["feedback"], "review_dispatch_id": other}
                        service.context.save()
                        seen["calls"] = len(backend.calls)
                    return outcome
                backend = self.backend()
                engine = self.engine(backend)
                with patch.object(TaskLifecycle, "_finish_review", autospec=True, side_effect=finish), \
                        self.assertRaises(HarnessError):
                    engine.start("Implement greet", plan())
                self.assertEqual(stop_of(state(engine)), ("evidence", "runtime_integrity"))
                self.assertEqual(len(backend.calls), seen["calls"])


class FeedbackAuthenticationTests(LocalKeyCase):
    """The second review rejects with dispositions; the run pauses after its decide lands, before the next worker."""

    def published_review_evidence(self, directory, saved):
        paths = set((directory / "input-indexes").glob("*.json"))
        for record in saved["review_history"]["greet"]:
            paths.update(Path(record[field]) for field in ("diff_artifact", "snapshot_artifact"))
            paths.add(Path(record["review_source"]["artifact"]))
        return {path: path.read_bytes() for path in paths}

    def paused_before_worker(self):
        backend, actual = scripted([1, 1]), TaskLifecycle.task_attempt
        engine = self.engine(backend)

        def pause(service, task, directive):
            if len(service.context.run["review_history"].get("greet", [])) == 2:
                raise KeyboardInterrupt()
            return actual(service, task, directive)
        with patch.object(TaskLifecycle, "task_attempt", pause), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", plan())
        return engine, backend

    def test_a_feedback_review_is_checked_before_a_reference_can_replace_it(self):
        for tampered in (False, True):
            with self.subTest(tampered=tampered):
                if tampered:
                    self.setUp()
                engine, backend = self.paused_before_worker()
                path = engine.directory / "state.json"
                saved = read_json(path)
                first, second = saved["review_history"]["greet"]
                self.assertIn("pending_directive", saved)
                self.assertNotIn("finding_dispositions", first["review"])
                self.assertIn("finding_dispositions", saved["feedback"]["review"])
                self.assertEqual(saved["feedback"]["review_dispatch_id"], second["review_source"]["dispatch_id"])
                if tampered:
                    # Its dispositions now name the first review, which the worker's index holds too.
                    saved["feedback"]["review_dispatch_id"] = first["review_source"]["dispatch_id"]
                    write_json(path, saved)
                before = len(backend.calls)
                resumed = self.engine(backend)
                if tampered:
                    with self.assertRaises(HarnessError):
                        resumed.resume(engine.run["id"])
                    self.assertEqual(stop_of(state(engine)), ("evidence", "runtime_integrity"))
                    self.assertEqual(len(backend.calls), before)
                    continue
                self.assertEqual(resumed.resume(engine.run["id"])["status"], "completed")
                worker = backend.calls[before]
                self.assertEqual(worker["role"], "worker")
                self.assertTrue(worker["packet"]["feedback"]["review_ref"])
                self.assertNotIn("review", worker["packet"]["feedback"])
                self.assertEqual(worker["packet"]["latest_prior_review"]["review_source"]["dispatch_id"],
                                 second["review_source"]["dispatch_id"])

    # A finding without its id, long enough that only an excerpt would fit.
    DAMAGED = [{"evidence": ["x" * 4000] * 3}]

    def test_a_feedback_body_duplicating_the_latest_review_is_never_read(self):
        """The second review's saved feedback has damaged findings and counts; the worker already has that dispatch."""
        engine, backend = self.paused_before_worker()
        path = engine.directory / "state.json"
        saved = read_json(path)
        saved["feedback"]["review"]["findings"] = copy.deepcopy(self.DAMAGED)
        saved["feedback"]["review"]["disposition_counts"] = None
        write_json(path, saved)
        before = len(backend.calls)
        self.assertEqual(self.engine(backend).resume(engine.run["id"])["status"], "completed")
        worker = backend.calls[before]
        self.assertEqual(worker["role"], "worker")
        self.assertTrue(worker["packet"]["feedback"]["review_ref"])
        self.assertNotIn("review", worker["packet"]["feedback"])

    def test_a_feedback_review_duplicating_the_latest_review_is_replaced_whatever_its_shape(self):
        """The saved feedback still names the second review, its body an array holding that dispatch's keys, null or a text."""
        for body in ([{"finding_dispositions": {"f1": {"status": "open", "evidence": ["x"]}}}], None, "the review"):
            with self.subTest(body=type(body).__name__):
                self.setUp()
                engine, backend = self.paused_before_worker()
                path = engine.directory / "state.json"
                saved = read_json(path)
                saved["feedback"]["review"] = body
                write_json(path, saved)
                before = len(backend.calls)
                self.assertEqual(self.engine(backend).resume(engine.run["id"])["status"], "completed")
                worker = backend.calls[before]
                self.assertEqual(worker["role"], "worker")
                self.assertTrue(worker["packet"]["feedback"]["review_ref"])
                self.assertNotIn("review", worker["packet"]["feedback"])
                self.assert_no_foreign_keys(backend)

    def test_a_malformed_review_history_copy_refuses_resume_at_load(self):
        """Loading rejects an unreadable copy before worker history authentication can run."""
        damages = (("null findings", "findings", lambda review: review.update(findings=None)),
                   ("text findings", "findings", lambda review: review.update(findings="edge-case")),
                   ("a finding without its id", "findings[0]", lambda review: review["findings"][0].pop("id")))
        for name, field, damage in damages:
            with self.subTest(damage=name):
                self.setUp()
                engine, backend = self.paused_before_worker()
                path = engine.directory / "state.json"
                saved = read_json(path)
                self.assertEqual(stop_of(saved), ("interrupted", "signal"))
                damage(saved["review_history"]["greet"][0]["review"])
                damaged_fields = ledger_shapes.by_scope(saved)
                self.assertEqual(set(damaged_fields), {"greet"})
                self.assertEqual(damaged_fields["greet"].field, f"review_history.greet[0].review.{field}")
                write_json(path, saved)
                ledger = path.read_bytes()
                events = engine.directory / "events.jsonl"
                published_events = events.read_bytes()
                evidence = self.published_review_evidence(engine.directory, saved)
                before = list(backend.calls)
                with self.assertRaises(EvidenceError) as rejected:
                    self.engine(backend).resume(saved["id"])
                self.assertEqual((rejected.exception.stop["kind"], rejected.exception.stop["reason"]),
                                 ("evidence", "load_integrity"))
                self.assertEqual(path.read_bytes(), ledger)
                self.assertEqual(events.read_bytes(), published_events)
                self.assertEqual(backend.calls, before)
                self.assertEqual(self.published_review_evidence(engine.directory, state(engine)), evidence)

    def test_a_well_formed_changed_review_copy_stops_worker_history_authentication(self):
        engine, backend = self.paused_before_worker()
        path = engine.directory / "state.json"
        saved = read_json(path)
        first = saved["review_history"]["greet"][0]
        source = first["review_source"]
        artifact = Path(source["artifact"])
        original = artifact.read_bytes()
        self.assertEqual(hashlib.sha256(original).hexdigest(), source["artifact_digest"])
        first["review"]["summary"] = "Changed ledger summary"
        self.assertNotEqual(first["review"]["summary"], json.loads(original)["summary"])
        self.assertEqual(ledger_shapes.by_scope(saved), {})
        write_json(path, saved)
        evidence = self.published_review_evidence(engine.directory, saved)
        before = list(backend.calls)
        with patch.object(review_progress, "validate_review_source",
                          wraps=review_progress.validate_review_source) as authenticate:
            with self.assertRaises(EvidenceError) as rejected:
                self.engine(backend).resume(engine.run["id"])
        authenticate.assert_called_once()
        self.assertEqual(authenticate.call_args.args[1:], ("greet", first))
        self.assertEqual((rejected.exception.stop["kind"], rejected.exception.stop["reason"]),
                         ("evidence", "runtime_integrity"))
        after = state(engine)
        self.assertEqual(stop_of(after), ("evidence", "runtime_integrity"))
        self.assertEqual(stops.project(after["stop"], omit_detail=True),
                         stops.project(rejected.exception.stop, omit_detail=True))
        self.assertEqual(after["review_history"], saved["review_history"])
        self.assertEqual(after["dispatches"], saved["dispatches"])
        self.assertEqual(backend.calls, before)
        self.assertEqual(self.published_review_evidence(engine.directory, after), evidence)

    def stopped_before_the_decide(self, damage, rejection=2):
        """The saved feedback of the task's ``rejection``-th rejection becomes ``damage`` of it: the decide after it keeps
        that review and stops before its call."""
        actual, seen = TaskLifecycle._finish_review, {}

        def finish(service, pending, record, *args):
            outcome = actual(service, pending, record, *args)
            if outcome == "rejected" and len(service.context.run["review_history"]["greet"]) == rejection:
                # A new object: the history's copy of the same review stays as its original.
                service.context.run["feedback"] = damage(service.context.run["feedback"])
                service.context.save()
                seen["calls"] = len(backend.calls)
            return outcome
        backend = scripted([1, 1])
        engine = self.engine(backend)
        with patch.object(TaskLifecycle, "_finish_review", autospec=True, side_effect=finish), \
                self.assertRaises(HarnessError):
            engine.start("Implement greet", plan())
        self.assertEqual(stop_of(state(engine)), ("evidence", "runtime_integrity"))
        self.assertEqual(len(backend.calls), seen["calls"])

    def test_a_kept_feedback_body_that_cannot_be_excerpted_is_damaged_evidence(self):
        """The decide after the second rejection keeps its feedback review: a damaged copy stops before that call."""
        self.stopped_before_the_decide(
            lambda feedback: {**feedback, "review": {**feedback["review"], "findings": copy.deepcopy(self.DAMAGED)}})

    def test_a_kept_feedback_review_without_a_reviews_shape_is_damaged_evidence(self):
        damages = {"null": lambda feedback: {**feedback, "review": None},
                   "an array": lambda feedback: {**feedback, "review": [
                       {"finding_dispositions": feedback["review"]["finding_dispositions"]}]},
                   "no findings": lambda feedback: {**feedback, "review": {
                       key: value for key, value in feedback["review"].items() if key != "findings"}}}
        for name, damage in damages.items():
            with self.subTest(damage=name):
                self.setUp()
                self.stopped_before_the_decide(damage)

    def test_kept_disposition_counts_of_another_shape_are_damaged_evidence(self):
        """The first rejection holds no dispositions; its saved feedback copy, findings intact, gains counts that are no object."""
        for counts_value in (None, [], "1 open", 0):
            with self.subTest(counts=type(counts_value).__name__):
                self.setUp()
                self.stopped_before_the_decide(
                    lambda feedback: {**feedback, "review": {**feedback["review"], "disposition_counts": counts_value}},
                    rejection=1)

    def test_a_held_review_that_names_no_dispatch_is_damaged_evidence(self):
        """The first rejection holds no dispositions; its saved feedback names its dispatch by nothing or by a number."""
        damages = {"missing": lambda feedback: {key: value for key, value in feedback.items() if key != "review_dispatch_id"},
                   "a number": lambda feedback: {**feedback, "review_dispatch_id": 7}}
        for name, damage in damages.items():
            with self.subTest(identity=name):
                self.setUp()
                self.stopped_before_the_decide(damage, rejection=1)

    def test_the_recovery_view_judges_a_ledger_copy_as_evidence(self):
        """The first worker timed out, so the decide after the first rejection carries the task's recovery view, which
        judges the latest review record's ledger copy before any authentication; that copy's findings are null."""
        backend = scripted([1, 1])

        def timeout(backend, kwargs, packet):
            if kwargs["role"] == "worker" and len(calls(backend, role="worker")) == 1:
                raise ProcessTimeout(1, kwargs["job"] / "cli")
        backend.before_result = timeout
        engine = self.engine(backend)
        with self.assertRaises(ProcessTimeout):
            engine.start("Implement greet", plan())
        self.assertIn("greet", engine.run["worker_recovery"])
        actual, seen = TaskLifecycle._finish_review, {}

        def finish(service, pending, record, *args):
            outcome = actual(service, pending, record, *args)
            if outcome == "rejected" and not seen:
                # The saved feedback keeps its own copy, intact.
                record["review"] = {**record["review"], "findings": None}
                service.context.save()
                saved = state(engine)
                seen.update(calls=list(backend.calls), ledger=saved,
                            evidence=self.published_review_evidence(engine.directory, saved))
            return outcome
        with patch.object(TaskLifecycle, "_finish_review", autospec=True, side_effect=finish), \
                self.assertRaises(EvidenceError) as rejected:
            self.engine(backend).resume(engine.run["id"])
        after = state(engine)
        self.assertEqual(stop_of(after), ("evidence", "load_integrity"))
        self.assertEqual(stops.project(after["stop"], omit_detail=True),
                         stops.project(rejected.exception.stop, omit_detail=True))
        self.assertEqual(after["stop"]["data"]["superseded"], {"kind": "evidence", "reason": "runtime_integrity"})
        self.assertEqual(after["review_history"], seen["ledger"]["review_history"])
        self.assertEqual(after["feedback"], seen["ledger"]["feedback"])
        self.assertEqual(after["dispatches"], seen["ledger"]["dispatches"])
        self.assertEqual(backend.calls, seen["calls"])
        self.assertEqual(self.published_review_evidence(engine.directory, after), seen["evidence"])


def sent(result):
    """A rejection whose rows are all resolved as a packet sends it whole: projected, with its digest field."""
    view = review_view({key: value for key, value in result.items()
                        if key not in ("task_id", "dispatch_id", "finding_dispositions")})
    return {**view, "dispositions": [], "disposition_counts": counts(resolved=len(result["finding_dispositions"])),
            "review_content_sha256": "0" * 64}


class SentShapeBoundTests(LocalKeyCase):
    """Review 1 rejects; review 2 rejects with its one row resolved, sized as sent; review 3 approves. The decide holds
    review 2 under the whole review budget; the next worker and review 3 hold it as the single latest prior review."""

    def held(self, size):
        """Review 2 as the decide, the third worker and review 3 receive it, when its sent shape is ``size`` characters."""
        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                touch(kwargs, backend)
            elif kwargs["kind"] == "review" and len(calls(backend, kind="review")) <= 2:
                number = len(calls(backend, kind="review"))
                set_review(result, [{**finding(), "id": f"r{number}"}])
                if number == 2:
                    result["findings"][0]["evidence"] = ["e" * (size // 2 - 1250), "t" * (size // 2 - 1250)]
                    result["summary"] = "s"
                    result["summary"] = "s" * (1 + size - len(dump(sent(result))))
        backend = ScriptedBackend(change)
        result = self.engine(backend).start("Implement greet", plan())
        self.assertEqual(result["status"], "completed")
        second = result["review_history"]["greet"][1]["review_source"]
        decide = next(call for call in calls(backend, role="commander")
                      if (call["packet"]["trigger"]["feedback"] or {}).get("review_dispatch_id") == second["dispatch_id"])
        held = {"decide": decide["packet"]["trigger"]["feedback"]["review"]}
        for name, packet in (("worker", calls(backend, role="worker")[2]["packet"]),
                             ("review", calls(backend, kind="review")[2]["packet"])):
            self.assertEqual(packet["latest_prior_review"]["review_source"]["dispatch_id"],
                             second["dispatch_id"])
            held[name] = packet["latest_prior_review"]["review"]
        # Whole or excerpted, the review carries the digest of its original.
        digest = review_digest(read_json(Path(second["artifact"])))
        self.assertEqual({name: value["review_content_sha256"] for name, value in held.items()},
                         dict.fromkeys(held, digest))
        return held

    def test_a_review_stays_whole_up_to_its_share_as_sent_and_is_excerpted_beyond(self):
        """The bound is on the projected review with its review_content_sha256, not on the review the reviewer returned."""
        for size in (REVIEW_CONTEXT_CHARS, REVIEW_CONTEXT_CHARS + 1):
            with self.subTest(size=size):
                self.setUp()
                for name, view in self.held(size).items():
                    with self.subTest(role=name):
                        if size == REVIEW_CONTEXT_CHARS:
                            self.assertNotIn("details_truncated", view)
                            self.assertEqual(len(dump(view)), size)
                        else:
                            self.assertTrue(view["details_truncated"])



class AuthenticatedDigestTests(LocalKeyCase):
    """The second review's ledger copy holds its fields in reverse order, equal to its original as an object; the
    third review must use those authenticated originals even if an old handoff has an unreadable history view."""

    def test_every_packet_binds_the_digest_authentication_took_of_the_original(self):
        finish, proceed, changed = TaskLifecycle._finish_review, TaskLifecycle.continue_task, set()

        def reorder(service, pending, record, *args):
            outcome = finish(service, pending, record, *args)
            if len(service.context.run["review_history"]["greet"]) == 2 and "reordered" not in changed:
                changed.add("reordered")
                record["review"] = dict(reversed(list(record["review"].items())))
                self.assertEqual(record["review"], service.context.run["feedback"]["review"])
                service.context.save()
            return outcome

        def forge(service, *args, **kwargs):
            pending = service.context.run.get("pending_task") or {}
            if pending.get("attempt") == 3 and "forged" not in changed:
                self.assertNotIn("prior_reviews", pending)
                changed.add("forged")
                pending["prior_reviews"] = "unreadable saved history"
                service.context.save()
            return proceed(service, *args, **kwargs)
        backend = scripted([1, 1])
        with patch.object(TaskLifecycle, "_finish_review", reorder), patch.object(TaskLifecycle, "continue_task", forge):
            result = self.engine(backend).start("Implement greet", plan())
        self.assertEqual(result["status"], "completed")
        self.assertEqual(changed, {"reordered", "forged"})
        first, second = result["review_history"]["greet"][:2]
        digests = [review_digest(read_json(Path(record["review_source"]["artifact"]))) for record in (first, second)]
        self.assertNotEqual(review_digest(second["review"]), digests[1])
        decide = next(call for call in calls(backend, role="commander")
                      if (call["packet"]["trigger"]["feedback"] or {}).get("review_dispatch_id")
                      == second["review_source"]["dispatch_id"])
        self.assertEqual(decide["packet"]["trigger"]["feedback"]["review"]["review_content_sha256"], digests[1])
        for packet in (calls(backend, role="worker")[2]["packet"], calls(backend, kind="review")[2]["packet"]):
            self.assertEqual(packet["latest_prior_review"]["review"]["review_content_sha256"], digests[1])
            self.assertEqual([row["dispatch_id"] for row in index_records(packet)],
                             [item["review_source"]["dispatch_id"] for item in (first, second)])


class InterleavedHistoriesTests(LocalKeyCase):
    """greet and other take turns: each rejection's decide revises the plan to select the other task. Reviews greet 1,
    other 1, greet 2, other 2 and greet 3 reject with one new finding each, disposing of the rows they were given;
    other 3, then greet 4, approve. Other's third worker carries greet's third rejection beside its own history."""

    def test_index_records_follow_the_order_reviews_were_dispatched(self):
        def change(backend, kwargs, packet, result):
            task_id = backend.calls[-1]["task_id"]
            if kwargs["role"] == "worker":
                touch(kwargs, backend)
            elif kwargs["kind"] == "review":
                number = len(calls(backend, kind="review", task_id=task_id))
                if number <= (3 if task_id == "greet" else 2):
                    set_review(result, [{**finding(), "id": f"{task_id}-{number}"}])
            elif trigger_kind(kwargs, packet) == "task" and (packet["trigger"]["feedback"] or {}).get("review_dispatch_id"):
                other = "other" if packet["trigger"]["feedback"]["task_id"] == "greet" else "greet"
                # A revision must change the plan: each one adds a path the published notes/** already covers.
                note = f"notes/{len(calls(backend, role='commander'))}.md"
                revised(result, packet, "Turn to the other task", updates=[update({"id": other}, paths=[note])],
                        selected=other, instruction="Address the open findings")
        tasks = plan()
        tasks["tasks"][0]["allowed_paths"].append("notes/**")
        tasks["tasks"].append({**copy.deepcopy(tasks["tasks"][0]), "id": "other"})
        backend = ScriptedBackend(change)
        result = self.engine(backend).start("Implement greet", tasks)
        self.assertEqual(result["status"], "completed")
        ident = {(tid, number): record["review_source"]["dispatch_id"]
                 for tid, records in result["review_history"].items() for number, record in enumerate(records, 1)}
        dispatched = [entry["id"] for entry in result["dispatches"] if entry["role"] == "reviewer" and entry["kind"] == "review"]
        self.assertEqual(dispatched, [ident[key] for key in (("greet", 1), ("other", 1), ("greet", 2), ("other", 2),
                                                             ("greet", 3), ("other", 3), ("greet", 4))])
        workers = calls(backend, role="worker", task_id="other")
        self.assertEqual(workers[2]["packet"]["feedback"]["trigger"]["feedback"]["review_dispatch_id"], ident[("greet", 3)])
        # One run-wide order, whichever task a review belongs to; one history's batches keep theirs.
        self.assertEqual([record["dispatch_id"] for record in index_records(workers[2]["packet"])],
                         [ident[key] for key in (("greet", 1), ("other", 1), ("greet", 2), ("other", 2), ("greet", 3))])
        self.assertEqual([record["dispatch_id"] for record in index_records(calls(backend, role="worker", task_id="greet")[3]["packet"])],
                         [ident[key] for key in (("greet", 1), ("greet", 2), ("greet", 3))])
        self.assert_no_foreign_keys(backend)


class PreflightIdentityTests(LocalKeyCase):
    def test_a_failed_preflight_names_findings_by_identity_for_the_decide_and_the_next_worker(self):
        """Case 19: the second worker cites a path outside its candidate for its claim on A."""
        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                touch(kwargs, backend)
                if len(calls(backend, role="worker")) == 2:
                    result["repair_claims"][finding_key(packet, "A")]["evidence_paths"] = ["missing.py"]
                    write_json(kwargs["job"] / "response.json", result)
            elif kwargs["kind"] == "review" and len(calls(backend, kind="review")) == 1:
                set_review(result, [{**finding(), "id": label} for label in "BA"])
        backend = ScriptedBackend(change)
        result = self.engine(backend).start("Implement greet", plan())
        self.assertEqual(result["status"], "completed")
        source = result["review_history"]["greet"][0]["review_source"]["dispatch_id"]
        expected = [{"code": "repair_evidence_outside_candidate", "review_dispatch_id": source, "finding_index": 1,
                     "path": "missing.py"}]
        decide = next(call for call in calls(backend, role="commander") if (call["packet"]["trigger"]["feedback"] or {}).get("preflight"))
        self.assertEqual(decide["packet"]["trigger"]["feedback"]["preflight"]["failures"], expected)
        worker = calls(backend, role="worker")[2]["packet"]
        self.assertEqual(worker["feedback"]["preflight"]["failures"], expected)
        self.assertEqual(read_json(Path(worker["feedback"]["artifact"]))["failures"], expected)
        self.assert_no_foreign_keys(backend)


class WholeRunKeySpaceTests(LocalKeyCase):
    """The first whole-run review reports V and W; the second, keyed V, W, resolves V, keeps W open and reports X;
    the third, keyed V, W, X, approves. Each rejection adds a correction task."""

    def backend(self):
        def change(backend, kwargs, packet, result):
            finals = len(calls(backend, kind="final_review"))
            if kwargs["role"] == "worker":
                touch(kwargs, backend)
            elif kwargs["kind"] == "final_review" and finals == 1:
                set_review(result, [{**finding(), "id": label} for label in "VW"])
            elif kwargs["kind"] == "final_review" and finals == 2:
                result["finding_dispositions"][finding_key(packet, "W")] = {"status": "open", "evidence": [OPEN_EVIDENCE]}
                set_review(result, [{**finding(), "id": "X"}])
            elif trigger_kind(kwargs, packet) == "final":
                task = {**copy.deepcopy(packet["original_tasks"][0]), "id": f"correct{finals}", "depends_on": ["greet"]}
                revised(result, packet, "Resolve the whole-run findings", new_tasks=[task])
        return ScriptedBackend(change)

    def test_whole_run_packets_hold_only_their_own_keys(self):
        backend = self.backend()
        result = self.engine(backend).start("Implement greet", plan())
        self.assertEqual(result["status"], "completed")
        first, second = result["final_history"][:2]
        finals = calls(backend, kind="final_review")
        self.assertEqual([labels(call["packet"]) for call in finals],
                         [[], [("f1", "V"), ("f2", "W")], [("f1", "V"), ("f2", "W"), ("f3", "X")]])
        self.assert_no_foreign_keys(backend)
        shown = ([row(first, 1, "W", "open", [OPEN_EVIDENCE])], counts(1, 1))
        decide = [call for call in calls(backend, role="commander") if trigger_kind(call, call["packet"]) == "final"][1]["packet"]
        correction = calls(backend, role="worker", task_id="correct2")[0]["packet"]
        digest = review_digest(read_json(Path(second["review_source"]["artifact"])))
        for record in (decide["trigger"]["final_review"], correction["feedback"]["trigger"]["final_review"],
                       finals[2]["packet"]["latest_prior_review"]):
            self.assertEqual(record["review_source"]["dispatch_id"], second["review_source"]["dispatch_id"])
            self.assertNotIn("required_findings", record)
            self.assertEqual((record["review"]["dispositions"], record["review"]["disposition_counts"]), shown)
            self.assertEqual(record["review"]["review_content_sha256"], digest)
        for packet in (decide, correction, finals[2]["packet"]):
            self.assertEqual([[item["label"] for item in record["dispositions"]] for record in index_records(packet) if "dispositions" in record],
                             [["V", "W"]])


class ProjectionUnitTests(unittest.TestCase):
    def test_rows_come_from_the_mapping_and_an_unchecked_dispatch_is_damaged_evidence(self):
        review = review_output([finding()], summary="s", finding_dispositions={
            "f1": {"status": "open", "evidence": ["still fails"]}, "f2": {"status": "resolved", "evidence": ["fixed"]}})
        digests = {"R2": review_digest(review)}
        # The packet copy claims another digest; the one bound for its dispatch is of the authenticated original.
        packet = {"latest_prior_review": {"review": {**review, "review_content_sha256": "0" * 64},
                                     "review_source": {"dispatch_id": "R2"}, "artifact": "/run/review.json",
                                     "required_findings": [{"key": "f1"}, {"key": "f2"}]}}
        rows = [{"review_dispatch_id": "R1", "finding_index": 0, "label": "A", "status": "resolved", "evidence": ["fixed"]},
                {"review_dispatch_id": "R1", "finding_index": 1, "label": "B", "status": "open", "evidence": ["still fails"]}]
        keyed = {"R2": {"dispatch_id": "R2", "snapshot_digest": "S", "artifact": "/raw", "artifact_digest": "a",
                        "dispositions": rows}}
        projected = input_projection.project_dispositions(packet, keyed)
        item = projected["latest_prior_review"]
        self.assertEqual(set(item), {"review", "review_source", "artifact"})
        self.assertEqual((item["review"]["dispositions"], item["review"]["disposition_counts"]),
                         ([rows[1]], {"open": 1, "resolved": 1, "not_checked": 0}))
        # Projecting again changes nothing; compaction binds the original's digest, whole or excerpted.
        self.assertEqual(input_projection.project_dispositions(projected, keyed), projected)
        self.assertEqual(compact_held_reviews(projected, digests)["latest_prior_review"]["review"]["review_content_sha256"],
                         review_digest(review))
        for keyed_by in ({}, {"R1": {**keyed["R2"], "dispatch_id": "R1"}}):
            with self.subTest(keyed=sorted(keyed_by)), self.assertRaises(EvidenceError) as caught:
                input_projection.project_dispositions(packet, keyed_by)
            self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]), ("evidence", "runtime_integrity"))
        # A feedback review latest_prior_review holds is omitted only once checked: claiming a dispatch the traversal
        # did not check, its dispositions stop although latest_prior_review holds that dispatch.
        feedback = {"task_id": "t", "review": review, "artifact": "/run/review.json", "review_dispatch_id": "R2"}
        shown = input_projection.project_dispositions({**packet, "feedback": feedback}, keyed)["feedback"]
        self.assertEqual(shown, {"task_id": "t", "review_ref": {"dispatch_id": "R2"}, "artifact": "/run/review.json",
                                 "review_dispatch_id": "R2"})
        unchecked = {"latest_prior_review": {"review": review_output(), "review_source": {"dispatch_id": "R0"}},
                     "feedback": {**feedback, "review_dispatch_id": "R0"}}
        with self.assertRaises(EvidenceError) as caught:
            input_projection.project_dispositions(unchecked, keyed)
        self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]), ("evidence", "runtime_integrity"))


if __name__ == "__main__":
    unittest.main()
