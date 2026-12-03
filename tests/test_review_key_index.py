"""Context projection of review history: past dispositions as identity rows, the open ones inline, all in a checked, digest-bound index."""
from contextlib import nullcontext
import copy
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from harness import rework
import harness.contracts as contracts
from harness.context import REVIEW_CONTEXT_CHARS, latest_review_view, review_digest, review_view
import harness.dispatch as dispatch
import harness.input_projection as input_projection
import harness.packets as packets
from harness.process_runtime import ProcessOutcome
from harness.task_lifecycle import TaskLifecycle
from harness.util import HarnessError, dump, read_json, run_process
from harness.contracts import review_approved
from harness.recovery import run_files
from harness.review_progress import verify_history
from test_harness import RepoCase
from test_review_batches import calls, plan, scripted, state, stop_of, touch
from test_runtime_changes import ScriptedBackend, finding, review_output, revised, set_review, trigger_kind, update


def worker_calls(backend):
    return calls(backend, role="worker")


def keys_in(value, name, path=()):
    """Every path inside ``value`` at which a dict has the key ``name``."""
    found = []
    if isinstance(value, dict):
        for key, child in value.items():
            if key == name:
                found.append((*path, key))
            found.extend(keys_in(child, name, (*path, key)))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            found.extend(keys_in(child, name, (*path, index)))
    return found


def identity_rows(record):
    """A ledger record's dispositions as identity rows: the finding each one judged, read through its mapping copy."""
    dispositions = record["review"]["finding_dispositions"]
    return [{"review_dispatch_id": row["review_dispatch_id"], "finding_index": row["finding_index"], "label": row["label"],
             "status": dispositions[row["key"]]["status"], "evidence": dispositions[row["key"]]["evidence"]}
            for row in record["required_findings"]]


def ledger_records(records, *, whole_run=False):
    """Expected review index rows, with each batch's candidate evidence from its attempt."""
    expected = []
    for attempt in records:
        for record in [*attempt.get("approved_batches", []), attempt]:
            if "review_source" not in record:
                continue
            fields = ("diff_artifact", "verification", "head" if whole_run else "worker_source")
            item = {**record["review_source"], "attempt": attempt["attempt"], "status": record.get("status"),
                    **{field: attempt[field] for field in fields if attempt.get(field) is not None}}
            if "finding_dispositions" in record.get("review", {}):
                item["dispositions"] = identity_rows(record)
            expected.append(item)
    return expected


def review_dispatches(value):
    """Every review_dispatch_id value inside ``value``."""
    if isinstance(value, dict):
        return [*([value["review_dispatch_id"]] if isinstance(value.get("review_dispatch_id"), str) else []),
                *(ident for child in value.values() for ident in review_dispatches(child))]
    return [ident for child in value for ident in review_dispatches(child)] if isinstance(value, list) else []


def without_own(packet):
    """A packet without its own required_findings, the dispatch's current mapping."""
    return {key: value for key, value in packet.items() if key != "required_findings"}


def index_files(engine, folder="input-indexes"):
    folder = engine.directory / folder
    return sorted(path.name for path in folder.iterdir()) if folder.is_dir() else []


def history_registry(run):
    """Each review dispatch and record or original path of a history entry, mapped to its history: (task ID,
    False) or ("final", True). Consulted only at a position's own source fields, never for arbitrary values."""
    owners = {}
    histories = [((tid, False), records) for tid, records in run["review_history"].items()]
    histories.append((("final", True), run.get("final_history", [])))
    for history, records in histories:
        for record in records:
            for item in [*record.get("approved_batches", []), record]:
                source = item.get("review_source") or {}
                values = [item.get("dispatch_id"), item.get("artifact"), source.get("dispatch_id"), source.get("artifact")]
                owners.update(dict.fromkeys((value for value in values if isinstance(value, str)), history))
    return owners


# The position table: where a packet of the five calls holds review content. A saved feedback (and a
# decide's trigger) nests: a feedback holds its own task review, a whole-run record and a revision's
# trigger; a trigger holds a whole-run record, a task feedback and its current task's recovery.
REVIEW_KEYS = {"findings", "finding_dispositions", "dispositions", "review", "review_ref", "review_source",
               "review_dispatch_id", "review_artifact", "review_content_sha256", "summary_source", "required_findings"}


def review_shaped(value):
    """An object shaped like review content: a review or its excerpt, a record holding one, a mapping row, a
    voided approval, or an accepted task's summary beside its record."""
    return isinstance(value, dict) and (not REVIEW_KEYS.isdisjoint(value) or {"summary", "details"} <= set(value))


def saved_position(rest, feedback=True):
    """The table row of a path inside a saved feedback (``feedback``) or a decide trigger, or None."""
    if not rest:
        return "feedback" if feedback else None
    key, more = rest[0], rest[1:]
    if key == "final_review":
        return "final_review"
    if feedback and key in ("review", "acceptance"):
        return "feedback"
    if feedback and key == "trigger":
        return saved_position(more, False)
    if not feedback and key == "feedback":
        return saved_position(more, True)
    if not feedback and key == "recovery" and more[:2] == ("latest", "review"):
        return "trigger_recovery"
    return None


def position(path):
    """The table row a packet path lies in, or None."""
    head, rest = path[0], path[1:]
    if head == "latest_prior_review":
        return head
    if head in ("required_findings", "dependencies", "accepted"):
        return head if rest else None
    if head in ("required_finding_sources", "rework"):
        return head
    if head == "recovery":
        return head if rest[:2] == ("latest", "review") else None
    if head in ("feedback", "trigger"):
        return saved_position(rest, head == "feedback")
    return None


def unregistered(packet):
    """The guard for new positions: every path at which a review-shaped object lies outside the table."""
    found = []

    def visit(value, path):
        if path and review_shaped(value) and position(path) is None:
            found.append(path)
            return
        children = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
        for key, child in children:
            visit(child, (*path, key))
    visit(packet, ())
    return found


def table_positions(packet):
    """Each table position a packet holds, as (row, path, value), the saved feedback and triggers followed down."""
    rows = [("required_findings", ("required_findings", key), value)
            for key, value in enumerate(packet.get("required_findings") or [])]
    if latest := packet.get("latest_prior_review"):
        rows.append(("latest_prior_review", ("latest_prior_review",), latest))
    rows += [(head, (head, key), value) for head in ("dependencies", "accepted")
             for key, value in (packet.get(head) or {}).items()]
    if packet.get("required_finding_sources"):
        rows.append(("required_finding_sources", ("required_finding_sources",), packet["required_finding_sources"]))
    if review_dispatches(packet.get("rework")):
        rows.append(("rework", ("rework",), packet["rework"]))
    if isinstance(((packet.get("recovery") or {}).get("latest") or {}).get("review"), dict):
        rows.append(("recovery", ("recovery", "latest", "review"), packet["recovery"]["latest"]["review"]))
    pending = [("feedback", ("feedback",), packet.get("feedback")), ("trigger", ("trigger",), packet.get("trigger"))]
    while pending:
        kind, path, value = pending.pop()
        if not isinstance(value, dict):
            continue
        if kind == "feedback" and not {"review", "review_ref", "acceptance"}.isdisjoint(value):
            rows.append(("feedback", path, value))
        if isinstance(value.get("final_review"), dict):
            rows.append(("final_review", (*path, "final_review"), value["final_review"]))
        if kind == "feedback":
            pending.append(("trigger", (*path, "trigger"), value.get("trigger")))
        else:
            pending.append(("feedback", (*path, "feedback"), value.get("feedback")))
            latest = (value.get("recovery") or {}).get("latest") or {}
            if isinstance(latest.get("review"), dict):
                rows.append(("trigger_recovery", (*path, "recovery", "latest", "review"), latest["review"]))
    return rows


def source_histories(row, value, owners):
    """The histories one table position's own source fields name, or None when it holds no review content:
    a whole-run record none of whose review fields is present, as after a failed verification."""
    if row in ("latest_prior_review", "recovery", "trigger_recovery"):
        cited = [(value.get("review_source") or {}).get("dispatch_id") or value.get("dispatch_id") or value.get("artifact")]
    elif row == "required_findings":
        cited = [value["review_dispatch_id"]]
    elif row == "required_finding_sources":
        cited = list(value)
    elif row in ("dependencies", "accepted"):
        cited = [value["details"]]
    elif row == "rework":
        cited = review_dispatches(value)
    elif row == "feedback":
        cited = [value.get("artifact") or value["acceptance"]["review_artifact"]]
    elif {"review", "review_ref", "review_source", "required_findings"}.isdisjoint(value):
        return None
    else:   # a reviewed whole-run record: the review registered with it and its mapping rows
        cited = [(value.get("review_source") or {}).get("dispatch_id"),
                 *(item["review_dispatch_id"] for item in value.get("required_findings") or [])]
    return {owners[item] for item in cited if isinstance(item, str) and item in owners}


def index_histories(packet, owners):
    """The histories the rows of a packet's rework and key indexes name, read back from their files."""
    found = set()
    for field in ("candidates_index", "findings_index"):
        if reference := (packet.get("rework") or {}).get(field):
            records = read_json(Path(packet["input_evidence_indexes"][reference["input_index"]]["artifact"]))["records"]
            found.update(owners[ident] for ident in review_dispatches(records))
    if reference := packet.get("prior_reviews_index"):
        for row in read_json(Path(packet["input_evidence_indexes"][reference["input_index"]]["artifact"]))["records"]:
            found.add(owners[row["dispatch_id"]])
    return found


class SourceCapture:
    """Patches runtime_packet, verify_history and compose: each composed packet is paired with the histories
    its last build traversed and handed to ``check(identity, packet, run, verified)``."""

    def __init__(self, check):
        self.check, self.builds = check, []

    def __enter__(self):
        traverse, build, compose = packets.verify_history, packets.PacketBuilder.runtime_packet, dispatch.compose

        def traversed(run, task_id, **kwargs):
            self.builds[-1]["verified"].add(("final", True) if kwargs.get("whole_run") else (task_id, False))
            return traverse(run, task_id, **kwargs)

        def built(service, packet, *, role, kind, task_id):
            self.builds.append({"identity": (role, kind, task_id), "verified": set(), "run": service.context.run})
            return build(service, packet, role=role, kind=kind, task_id=task_id)

        def composed(required, *args, **kwargs):
            last = self.builds[-1]
            identity = tuple(required[field] for field in ("role", "kind", "task_id"))
            assert last["identity"] == identity, (last["identity"], identity)
            self.check(identity, required["packet"], last["run"], last["verified"])
            return compose(required, *args, **kwargs)
        self.patches = [patch.object(packets, "verify_history", traversed),
                        patch.object(packets.PacketBuilder, "runtime_packet", built),
                        patch.object(dispatch, "compose", composed)]
        for item in self.patches:
            item.start()
        return self

    def __exit__(self, *exc):
        for item in reversed(self.patches):
            item.stop()


class IndexCase(RepoCase):
    def setUp(self):
        super().setUp()
        self.config.data["runtime"]["max_attempts"] = 30

    def index_records(self, packet):
        """The records of a packet's prior_reviews_index, read through input_evidence_indexes and checked by digest."""
        reference = packet["prior_reviews_index"]
        entry = packet["input_evidence_indexes"][reference["input_index"]]
        raw = Path(entry["artifact"]).read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), reference["input_index"])
        value = json.loads(raw)
        self.assertEqual((value["version"], len(value["records"])), (1, reference["count"]))
        return value["records"]

    def sixty_one(self, after=None):
        """T3-1: 20, 20, 20 and 1 new findings, then a candidate reviewed in two batches."""
        backend = scripted([20, 20, 20, 1], after)
        engine = self.engine(backend)
        result = engine.start("Implement greet", plan())
        self.assertEqual(result["status"], "completed")
        return backend, engine, result


class PriorReviewsIndexTests(IndexCase):
    def test_only_the_latest_record_shows_its_dispositions_and_the_index_holds_every_entry(self):
        """T6-2: the fifth worker’s latest prior review shows one review's rows, by identity; the index equals the ledger's entries."""
        backend, engine, result = self.sixty_one()
        history = result["review_history"]["greet"]
        packet = worker_calls(backend)[4]["packet"]
        self.assertNotIn("prior_reviews_index", worker_calls(backend)[0]["packet"])
        self.assertNotIn("prior_reviews_index", calls(backend, kind="review")[0]["packet"])
        latest = packet["latest_prior_review"]
        self.assertEqual(latest["review_source"], history[3]["review_source"])
        self.assertEqual(latest["batch_count"], 1)
        self.assertNotIn("required_findings", latest)
        self.assertNotIn("finding_dispositions", latest["review"])
        # Every row was resolved: none is inline, the counts cover all sixty.
        self.assertEqual((latest["review"]["dispositions"], latest["review"]["disposition_counts"]),
                         ([], {"open": 0, "resolved": 60, "not_checked": 0}))
        self.assertEqual(keys_in(packet, "approved_batches"), [])
        records = self.index_records(packet)
        self.assertEqual(records, ledger_records(history[:4]))
        self.assertEqual([len(record.get("dispositions", [])) for record in records], [0, 20, 40, 60])
        # The dispatch recorded the index as its input evidence, so load and dispatch checks verify it.
        entry = [item for item in result["dispatches"] if item["role"] == "worker" and item.get("invoked")][4]
        reference = packet["input_evidence_indexes"][packet["prior_reviews_index"]["input_index"]]
        self.assertIn(reference, entry["input_evidence"])
        # The second batch's review packet excludes the first batch of its own candidate inline.
        # The index still has it.
        second = calls(backend, kind="review")[5]["packet"]
        self.assertEqual(second["latest_prior_review"]["review_source"], history[3]["review_source"])
        self.assertEqual(second["latest_prior_review"]["batch_count"], 1)
        self.assertEqual(self.index_records(second), ledger_records(history[:5]))

    def test_a_changed_source_stops_before_any_disposition_index_is_published(self):
        """T6-3: an indexed original whose bytes changed stops the next worker packet before the index is written."""
        # Intact, three rejections of one finding each give the fourth worker an index of all three.
        backend = scripted([1, 1, 1])
        result = self.engine(backend).start("Implement greet", plan())
        self.assertEqual(result["status"], "completed")
        self.assertEqual([record["dispatch_id"] for record in self.index_records(worker_calls(backend)[3]["packet"])],
                         [record["review_source"]["dispatch_id"] for record in result["review_history"]["greet"][:3]])
        self.setUp()
        holder, seen = {}, {}
        backend = scripted([1, 1, 1])
        rejecting = backend.change

        def change(backend, kwargs, packet, result):
            rejecting(backend, kwargs, packet, result)
            if kwargs["kind"] == "review" and len(calls(backend, kind="review")) == 3:
                # The first review had no dispositions and still has to authenticate before publication.
                first = Path(holder["engine"].run["review_history"]["greet"][0]["review_source"]["artifact"])
                first.write_bytes(first.read_bytes() + b" ")
                seen["files"] = index_files(holder["engine"])
        backend.change = change
        engine = holder["engine"] = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", plan())
        saved = state(engine)
        self.assertEqual(stop_of(saved), ("evidence", "runtime_integrity"))
        self.assertEqual(len(worker_calls(backend)), 3)
        self.assertEqual(len(saved["review_history"]["greet"]), 3)
        self.assertEqual(index_files(engine), seen["files"])

    def test_feedback_and_triggers_carry_no_mapping(self):
        """T6-4: a task rejection's feedback is deduplicated by its dispatch, and no mapping copy or keyed disposition is shown."""
        backend, engine, result = self.sixty_one()
        packet = worker_calls(backend)[4]["packet"]
        self.assertEqual(packet["feedback"]["review_ref"],
                         {"dispatch_id": packet["latest_prior_review"]["review_source"]["dispatch_id"]})
        self.assertEqual(packet["feedback"]["review_dispatch_id"], result["review_history"]["greet"][3]["review_source"]["dispatch_id"])
        self.assertEqual(keys_in(without_own(packet), "required_findings"), [])
        self.assertEqual(keys_in(packet, "finding_dispositions"), [])
        self.assertEqual(keys_in(packet, "dispositions"), [("latest_prior_review", "review", "dispositions")])

    def test_projection_moves_no_gate(self):
        """T6-6: without the published index the batches, keys and acceptance are the same."""
        def run(patched):
            if patched:
                with patch("harness.packets.project_review_index", side_effect=lambda packet, directory, records: packet):
                    backend, engine, result = self.sixty_one()
            else:
                backend, engine, result = self.sixty_one()
            shape = [(call["role"], call["kind"], [(row["key"], row["label"], row["finding_index"])
                                                   for row in call["packet"].get("required_findings", [])])
                     for call in backend.calls]
            verdicts = [review_approved(record["review"]) for record in result["review_history"]["greet"]]
            published = any("prior_reviews_index" in call["packet"] for call in backend.calls)
            return shape, verdicts, sorted(result["accepted"]), result["status"], published
        with_index = run(False)
        self.setUp()
        without_index = run(True)
        self.assertTrue(with_index[-1])
        self.assertFalse(without_index[-1])
        self.assertEqual(with_index[:-1], without_index[:-1])


class OneReferencePerValueTests(IndexCase):
    def test_inline_identity_and_old_originals_remain_retrievable(self):
        backend, engine, result = self.sixty_one()
        packet = worker_calls(backend)[4]["packet"]
        latest = packet["latest_prior_review"]
        self.assertEqual(keys_in(latest, "full_review_artifact"), [])
        self.assertTrue({"dispatch_id", "snapshot_digest"}.isdisjoint(latest))
        self.assertEqual(latest["review_source"], result["review_history"]["greet"][3]["review_source"])
        for row, record in zip(self.index_records(packet), result["review_history"]["greet"][:4], strict=True):
            raw = Path(row["artifact"]).read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), row["artifact_digest"])
            self.assertEqual(json.loads(raw),
                             {**record["review"], "task_id": "greet", "dispatch_id": row["dispatch_id"]})

    def test_latest_batch_and_older_index_records_each_carry_candidate_evidence(self):
        """T6-8: the latest rejected batch and both index rows carry the candidate evidence."""
        def after(backend, kwargs, packet, result, number):
            if number == 6:   # the second batch of the fifth candidate
                result["finding_dispositions"][packet["required_findings"][0]["key"]] = {
                    "status": "open", "evidence": ["hello.py still has the defect"]}
                set_review(result)
        backend, engine, result = self.sixty_one(after)
        history = result["review_history"]["greet"]
        self.assertEqual(history[4]["diff_artifact"], history[5]["diff_artifact"])
        packet = worker_calls(backend)[5]["packet"]
        latest = packet["latest_prior_review"]
        self.assertEqual(latest["batch_count"], 2)
        self.assertEqual(latest["review_source"], history[5]["review_source"])
        first, second = self.index_records(packet)[-2:]
        for field in ("diff_artifact", "verification", "worker_source"):
            self.assertEqual(latest[field], history[5][field])
            self.assertEqual(first[field], history[4][field])
            self.assertEqual(second[field], history[5][field])


class FinalKeyIndexTests(IndexCase):
    def final_backend(self, rejections, count):
        self.config.data["runtime"]["max_final_rejections"] = rejections + 2
        def change(backend, kwargs, packet, result):
            finals = len(calls(backend, kind="final_review"))
            if kwargs["kind"] == "final_review" and finals <= rejections:
                set_review(result, [{**finding(), "id": f"g{finals}-{index}"} for index in range(count)])
            elif trigger_kind(kwargs, packet) == "final":
                task = copy.deepcopy(packet["original_tasks"][0])
                task.update(id=f"correct{finals}", depends_on=["greet"])
                revised(result, packet, "Resolve final findings", new_tasks=[task])
            elif kwargs["role"] == "worker" and kwargs["task"]["id"].startswith("correct"):
                touch(kwargs, backend)
        return ScriptedBackend(change)

    def test_whole_run_attempts_group_their_approved_batches_in_the_decides_rework(self):
        """T6-5, after design 2: the whole run's rework groups each approved batch under its attempt and takes a
        finding's latest judgment from the batch that resolved it; each decide on the final trigger carries that
        rework as task "final", and the whole-run review packet carries none."""
        backend = self.final_backend(3, 22)
        engine = self.engine(backend)
        result = engine.start("Implement greet", plan())
        self.assertEqual(result["status"], "completed")
        last = result["final_history"][-1]
        batch = last["approved_batches"][0]
        record = rework.final_record(result, verify_history(result, "final", files=run_files(engine.context), whole_run=True))
        self.assertEqual([item["review_dispatch_id"] for item in record["attempts"][-1]["reviews"]],
                         [batch["dispatch_id"], last["review_source"]["dispatch_id"]])
        rows = {(row["review_dispatch_id"], row["finding_index"]): row for row in record["findings"]}
        self.assertEqual(len(rows), 66)
        for row in batch["required_findings"]:
            found = rows[(row["review_dispatch_id"], row["finding_index"])]
            self.assertEqual((found["status"], found["latest"]["review_dispatch_id"], found["latest"]["attempt"]),
                             ("resolved", batch["dispatch_id"], last["attempt"]))
        for row in last["required_findings"]:
            self.assertEqual(rows[(row["review_dispatch_id"], row["finding_index"])]["latest"]["review_dispatch_id"],
                             last["review_source"]["dispatch_id"])
        decides = [call for call in calls(backend, role="commander") if trigger_kind(call, call["packet"]) == "final"]
        self.assertEqual([(call["packet"]["rework"]["task_id"], len(call["packet"]["rework"]["candidates"]))
                          for call in decides], [("final", 1), ("final", 2), ("final", 3)])
        self.assertNotIn("rework", calls(backend, kind="final_review")[-1]["packet"])

    def test_whole_run_feedback_and_trigger_carry_identity_rows_and_the_index(self):
        """T6-4: after a whole-run rejection, the correction worker and the decide see the latest record's rows by
        identity, no mapping copy, and every whole-run disposition in their index."""
        backend = self.final_backend(3, 22)
        result = self.engine(backend).start("Implement greet", plan())
        self.assertEqual(result["status"], "completed")
        latest = result["final_history"][2]
        self.assertEqual(len(latest["required_findings"]), 44)
        decide = [call for call in calls(backend, role="commander") if trigger_kind(call, call["packet"]) == "final"][2]
        worker = [call for call in worker_calls(backend) if call["task_id"] == "correct3"]
        self.assertEqual(len(worker), 1)
        packet = worker[0]["packet"]
        for value, path in ((decide["packet"], ("trigger", "final_review")),
                            (packet, ("feedback", "trigger", "final_review"))):
            self.assertEqual(keys_in(without_own(value), "required_findings") + keys_in(value, "finding_dispositions"), [])
            record = value
            for key in path:
                record = record[key]
            self.assertEqual((record["review"]["dispositions"], record["review"]["disposition_counts"]),
                             ([], {"open": 0, "resolved": 44, "not_checked": 0}))
            self.assertEqual(self.index_records(value), ledger_records(result["final_history"][:3], whole_run=True))
        # The bound is on the review as sent: with only its open rows inline it fits whole, although the review
        # its reviewer returned, every row's evidence included, would not. Its record's artifact holds it complete.
        record = decide["packet"]["trigger"]["final_review"]
        self.assertNotIn("details_truncated", record["review"])
        self.assertLessEqual(len(dump(record["review"])), REVIEW_CONTEXT_CHARS)
        self.assertGreater(len(dump(review_view(latest["review"]))), REVIEW_CONTEXT_CHARS)
        self.assertEqual(record["artifact"], latest["artifact"])
        self.assertEqual(review_digest(read_json(Path(record["artifact"]))["review"]), record["review"]["review_content_sha256"])
        self.assertEqual(keys_in(decide["packet"], "full_review_artifact") + keys_in(packet, "full_review_artifact"), [])

    def test_one_visible_prior_review_still_gets_the_current_attempts_batches(self):
        """T6-7: the full ledger decides the index even when only one review is inline."""
        backend = self.final_backend(1, 61)
        # Only to reach one visible prior review beside an approved batch of the current attempt.
        with patch.dict(contracts.REVIEW["properties"]["findings"], {"maxItems": 61}):
            result = self.engine(backend).start("Implement greet", plan())
        self.assertEqual(result["status"], "completed")
        finals = calls(backend, kind="final_review")
        self.assertEqual([len(call["packet"].get("required_findings", [])) for call in finals], [0, 60, 1])
        packet = finals[-1]["packet"]
        # The one visible record is the first attempt, whose review had nothing to dispose of.
        self.assertEqual(packet["latest_prior_review"]["batch_count"], 1)
        self.assertTrue({"required_findings", "finding_dispositions", "dispositions"}.isdisjoint(
            {**packet["latest_prior_review"], **packet["latest_prior_review"]["review"]}))
        previous, active = result["final_history"]
        records = self.index_records(packet)
        self.assertEqual(records, ledger_records([previous, active], whole_run=True)[:-1])


class SharedScopeTests(IndexCase):
    """Rule 13 and its corrections: a packet projects its call's histories (the call, not a task's name, makes
    it run-level) and, before its call, traverses every history whose review content it carries."""

    def correction_backend(self, name, *, task_rejections=False):
        """The first whole-run review rejects one finding and the decide adds the correction task ``name``;
        with ``task_rejections`` each task's first review rejects one finding too."""
        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                touch(kwargs, backend)
            elif kwargs["kind"] == "final_review" and len(calls(backend, kind="final_review")) == 1:
                set_review(result, [{**finding(), "id": "w1"}])
            elif kwargs["kind"] == "review" and task_rejections:
                task_id = backend.calls[-1]["task_id"]
                if len(calls(backend, kind="review", task_id=task_id)) == 1:
                    set_review(result, [{**finding(), "id": f"{task_id}-1"}])
            elif trigger_kind(kwargs, packet) == "final":
                task = copy.deepcopy(packet["original_tasks"][0])
                task.update(id=name, depends_on=["greet"])
                revised(result, packet, "Resolve the whole-run finding", new_tasks=[task])
        return ScriptedBackend(change)

    def prerequisite_backend(self):
        """greet's first review rejects one finding; the task decide adds the prerequisite prep and selects it,
        so prep's worker carries greet's rejection in the trigger saved with the revision."""
        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                touch(kwargs, backend)
            elif (kwargs["kind"] == "review" and backend.calls[-1]["task_id"] == "greet"
                    and len(calls(backend, kind="review", task_id="greet")) == 1):
                set_review(result, [{**finding(), "id": "greet-1"}])
            elif trigger_kind(kwargs, packet) == "task" and len(calls(backend, role="commander")) == 1:
                original = packet["original_tasks"][0]
                task = copy.deepcopy(original)
                task.update(id="prep")
                revised(result, packet, "Add a prerequisite", new_tasks=[task], selected="prep",
                        updates=[update(original, deps=["prep"])])
        return ScriptedBackend(change)

    def stopped_before_worker(self, backend, target, original):
        """Change the original ``original(run)`` names just before the worker of ``target`` is built; that
        build stops with evidence/runtime_integrity: no model call and no index after the change."""
        seen, actual = {}, TaskLifecycle.task_attempt

        def tamper(service, task, directive):
            if task["id"] == target and not seen:
                artifact = Path(original(service.context.run))
                artifact.write_bytes(artifact.read_bytes() + b" ")
                seen.update(calls=len(backend.calls), indexes=index_files(engine))
            return actual(service, task, directive)
        engine = self.engine(backend)
        with patch.object(TaskLifecycle, "task_attempt", tamper), self.assertRaises(HarnessError):
            engine.start("Implement greet", plan())
        self.assertTrue(seen)
        self.assertEqual(stop_of(state(engine)), ("evidence", "runtime_integrity"))
        self.assertEqual(len(backend.calls), seen["calls"])
        self.assertEqual(calls(backend, role="worker", task_id=target), [])
        self.assertEqual(index_files(engine), seen["indexes"])

    def test_a_changed_original_a_packet_carries_stops_it_before_its_call(self):
        """Confirm review 1f2, blocker 1: a worker packet traverses every history it carries review content of.

        The whole-run original behind a correction's feedback (task named commander or not), an accepted
        dependency's approving original, and the rejected task's original behind a prerequisite's feedback:
        each changed after the decide stops that worker's build. The names run and final never become a task.
        """
        cases = (("commander", lambda: self.correction_backend("commander"),
                  lambda run: run["final_history"][0]["review_source"]["artifact"]),
                 ("fixup", lambda: self.correction_backend("fixup"),
                  lambda run: run["final_history"][0]["review_source"]["artifact"]),
                 ("fixup", lambda: self.correction_backend("fixup"),
                  lambda run: run["accepted"]["greet"]["review_source"]["artifact"]),
                 ("prep", self.prerequisite_backend,
                  lambda run: run["review_history"]["greet"][0]["review_source"]["artifact"]))
        for number, (target, backend, original) in enumerate(cases):
            with self.subTest(case=number, task=target):
                if number:
                    self.setUp()
                backend = backend()
                self.stopped_before_worker(backend, target, original)
                if target != "prep":
                    self.assertEqual(len(calls(backend, kind="final_review")), 1)
        for name in ("run", "final"):
            with self.subTest(name=name):
                self.setUp()
                backend = self.correction_backend(name)
                engine = self.engine(backend)
                with self.assertRaises(HarnessError):
                    engine.start("Implement greet", plan())
                saved = state(engine)
                self.assertEqual(stop_of(saved), ("invalid_output", "redo_exhausted"))
                self.assertEqual([task["id"] for task in saved["tasks"]], ["greet"])
                self.assertEqual(calls(backend, role="worker", task_id=name), [])

    def verification_failure(self):
        """The first whole-run review rejects and the decide adds the correction first; the second whole-run
        verification fails, and the decide adds second, whose worker's feedback holds only that failure."""
        attempts = []

        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                touch(kwargs, backend)
            elif kwargs["kind"] == "final_review" and len(calls(backend, kind="final_review")) == 1:
                set_review(result, [{**finding(), "id": "w1"}])
            elif trigger_kind(kwargs, packet) == "final":
                target = "first" if packet["trigger"]["final_review"]["status"] == "rejected" else "second"
                task = {**packet["original_tasks"][0], "id": target, "depends_on": []}
                revised(result, packet, "Perform the correction", new_tasks=[task])

        def verify(argv, cwd, log, **kwargs):
            if "final" in Path(log).parts:
                attempts.append(log)
                if len(attempts) == 2:
                    kwargs["on_start"](123)
                    Path(log).with_suffix(".stdout").write_text("")
                    Path(log).with_suffix(".stderr").write_text("Integration check failed")
                    kwargs["on_outcome"](ProcessOutcome(started=True, startup_state="started", pid=123, pgid=123,
                                                        exit_code=1, exit_confirmed=True, termination_reason="normal"))
                    return 1
            return run_process(argv, cwd, log, **kwargs)
        return ScriptedBackend(change), patch("harness.verification.run_process", side_effect=verify)

    def tampered_before_worker(self, target, original):
        """A task_attempt patch that changes the original ``original(run)`` names just before ``target``'s worker."""
        seen, actual = {}, TaskLifecycle.task_attempt

        def tamper(service, task, directive):
            if task["id"] == target and not seen:
                seen["artifact"] = artifact = Path(original(service.context.run))
                artifact.write_bytes(artifact.read_bytes() + b" ")
            return actual(service, task, directive)
        return patch.object(TaskLifecycle, "task_attempt", tamper), seen

    def test_a_failed_verification_carries_no_review_content(self):
        """Confirm review 1f3, blocker, case 1: the feedback of the correction after a failed whole-run
        verification holds that verification only (its record path is a whole-run entry's), so its worker
        traverses no history. With the rejected review's original changed, the worker is still called, as in
        1f2, and the run stops where the whole-run gate traverses that history, before any further call."""
        backend, failing = self.verification_failure()
        tamper, seen = self.tampered_before_worker("second", lambda run: run["final_history"][0]["review_source"]["artifact"])
        built = []

        def check(identity, packet, run, verified):
            if identity == ("worker", "implement", "second"):
                record = packet["feedback"]["trigger"]["final_review"]
                self.assertEqual((record["status"], record["artifact"]), ("verification_failed", run["final_history"][1]["artifact"]))
                self.assertTrue({"review", "review_source", "required_findings"}.isdisjoint(record))
                built.append(set(verified))
        engine = self.engine(backend)
        with failing, tamper, SourceCapture(check), self.assertRaises(HarnessError):
            engine.start("Implement greet", plan())
        self.assertTrue(seen)
        self.assertEqual(built, [set()])
        self.assertEqual(stop_of(state(engine)), ("evidence", "runtime_integrity"))
        self.assertEqual([(call["role"], call["kind"], call["task_id"]) for call in backend.calls],
                         [("worker", "implement", "greet"), ("reviewer", "review", "greet"),
                          ("reviewer", "final_review", "final"), ("commander", "decide", "run"),
                          ("worker", "implement", "first"), ("reviewer", "review", "first"),
                          ("commander", "decide", "run"),
                          ("worker", "implement", "second"), ("reviewer", "review", "second")])

    def test_a_value_equal_to_an_unrelated_review_identity_widens_nothing(self):
        """Confirm review 1f3, blocker, case 2 and its variants: the independent fixup's allowed path, title,
        description and the decide's instruction name greet's approving review dispatch and original, and its
        worker's goal, a command argv and an environment note are given them too. It traverses only the
        whole-run history its feedback holds, so with greet's original changed the worker is still called, as
        in 1f2, and the run stops where the whole-run review's build traverses greet's history."""
        source, built = {}, []

        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                touch(kwargs, backend)
                if backend.calls[-1]["task_id"] == "fixup":
                    (Path(kwargs["cwd"]) / source["dispatch_id"]).write_text("ordinary file\n")
            elif kwargs["kind"] == "final_review" and len(calls(backend, kind="final_review")) == 1:
                set_review(result, [{**finding(), "id": "w1"}])
            elif trigger_kind(kwargs, packet) == "final":
                source.update(engine.run["accepted"]["greet"]["review_source"])
                ident, artifact = source["dispatch_id"], source["artifact"]
                task = {**packet["original_tasks"][0], "id": "fixup", "depends_on": [], "title": f"Write {ident}",
                        "description": f"Create the data file {ident} as {artifact} describes",
                        "allowed_paths": ["hello.py", ident]}
                revised(result, packet, "Add the requested file", new_tasks=[task],
                        instruction=f"Write {ident}; compare {artifact}")
        actual = packets.PacketBuilder.runtime_packet

        def planted(service, packet, *, role, kind, task_id):
            if (role, task_id) == ("worker", "fixup"):
                cited = [source["dispatch_id"], source["artifact"]]
                task = packet["task"]
                self.assertEqual((task["allowed_paths"][1], cited[0] in task["title"]), (cited[0], True))
                self.assertTrue(cited[1] in task["description"] and all(value in packet["instruction"] for value in cited))
                command = {"cwd": ".", "argv": ["python3", "-c", "pass", *cited]}
                packet = {**packet, "goal": " ".join([service.context.run["goal"], *cited]),
                          "verification_commands": [*(item for item in packet["verification_commands"] if item != command), command],
                          "environment_updates": [{"summary": f"Read {cited[1]}", "blocker_dispatch_id": cited[0]}]}
            return actual(service, packet, role=role, kind=kind, task_id=task_id)

        def check(identity, packet, run, verified):
            if identity == ("worker", "implement", "fixup"):
                built.append(set(verified))
        backend = ScriptedBackend(change)
        tamper, seen = self.tampered_before_worker("fixup", lambda run: run["accepted"]["greet"]["review_source"]["artifact"])
        engine = self.engine(backend)
        with patch.object(packets.PacketBuilder, "runtime_packet", planted), tamper, SourceCapture(check), \
                self.assertRaises(HarnessError):
            engine.start("Implement greet", plan(), scope=("**",))
        self.assertTrue(seen)
        self.assertEqual(built, [{("final", True)}])
        self.assertEqual(stop_of(state(engine)), ("evidence", "runtime_integrity"))
        self.assertEqual([(call["role"], call["kind"], call["task_id"]) for call in backend.calls],
                         [("worker", "implement", "greet"), ("reviewer", "review", "greet"),
                          ("reviewer", "final_review", "final"), ("commander", "decide", "run"),
                          ("worker", "implement", "fixup"), ("reviewer", "review", "fixup")])

    def test_every_table_position_names_a_traversed_history_and_none_lies_outside(self):
        """Over whole packets of a task worker, a task review, a correction's worker, the decide and the whole-run
        review: (a) every table position a packet holds review content at names, by its own source fields, a
        history its build traversed, and the rework and key index rows too, while the rework stays the call's
        own (a review gets none); (b) no review-shaped object lies outside the table. Only what these runs build
        is seen, and only objects with a review key: a bare summary, finding label or index elsewhere is not."""
        checked = []

        def check(identity, packet, run, verified):
            role, kind, task_id = identity
            owners, held = history_registry(run), {}
            self.assertEqual(unregistered(packet), [], identity)
            for row, path, value in table_positions(packet):
                histories = source_histories(row, value, owners)
                if histories is None:
                    self.assertEqual(row, "final_review", (identity, path))
                    continue
                self.assertTrue(histories, (identity, path))
                self.assertLessEqual(histories, verified, (identity, path))
                held[path] = histories
            self.assertLessEqual(index_histories(packet, owners), verified, identity)
            self.assertNotIn("prior_reviews", packet, identity)
            if role == "commander":
                self.assertNotIn("latest_prior_review", packet, identity)
            if role == "reviewer":
                self.assertNotIn("rework", packet, identity)
            elif role == "worker" and "rework" in packet:
                self.assertEqual(set(packet["rework"]), {"size"}, identity)
            elif "rework" in packet:
                trigger = packet["trigger"]
                self.assertEqual(packet["rework"]["task_id"],
                                 trigger["current_task"] if trigger["kind"] == "task" else "final", identity)
            correction = role == "worker" and "revision" in (packet.get("feedback") or {})
            checked.append({"call": "correction" if correction else kind, "task_id": task_id, "held": held,
                            "rows": {row for row, _, _ in table_positions(packet)}, "packet": packet,
                            "verified": set(verified), "rework": "rework" in packet})
        scenarios = (lambda: (self.correction_backend("commander", task_rejections=True), None),
                     lambda: (self.prerequisite_backend(), None), self.verification_failure)
        for number, scenario in enumerate(scenarios):
            if number:
                self.setUp()
            backend, failing = scenario()
            with failing or nullcontext(), SourceCapture(check):
                result = self.engine(backend).start("Implement greet", plan())
            self.assertEqual(result["status"], "completed")
        self.assertEqual({row["call"] for row in checked},
                         {"implement", "review", "correction", "decide", "final_review"})
        self.assertLessEqual({"latest_prior_review", "required_findings", "dependencies", "accepted", "feedback",
                              "final_review"}, set().union(*(row["rows"] for row in checked)))
        # The correction's first worker holds the whole-run rejection and its dependency's approval and
        # traverses both histories, but has no rework: its own task has no review history yet.
        first = next(row for row in checked if row["call"] == "correction" and row["task_id"] == "commander")
        self.assertEqual(first["held"][("feedback", "trigger", "final_review")], {("final", True)})
        self.assertEqual(first["held"][("dependencies", "greet")], {("greet", False)})
        self.assertEqual(first["verified"], {("final", True), ("greet", False)})
        self.assertFalse(first["rework"])
        # The first whole-run rejection had no dispositions, but the correction still receives it.
        # Its dependency's summary did not add that task's history to the index.
        review = first["packet"]["feedback"]["trigger"]["final_review"]
        self.assertEqual(self.index_records(first["packet"]), ledger_records([review], whole_run=True))
        # Its next worker has its own task's rework.
        later = [row for row in checked if row["call"] == "implement" and row["task_id"] == "commander"]
        self.assertTrue(later and all(row["rework"] for row in later))
        # The prerequisite's worker holds greet's rejection through the saved task trigger.
        prep = next(row for row in checked if row["call"] == "correction" and row["task_id"] == "prep")
        self.assertEqual(prep["held"], {("feedback", "trigger", "feedback"): {("greet", False)}})
        self.assertEqual(prep["verified"], {("greet", False)})
        self.assertFalse(prep["rework"])
        [historical] = self.index_records(prep["packet"])
        self.assertEqual(historical["dispatch_id"], prep["packet"]["feedback"]["trigger"]["feedback"]["review_dispatch_id"])
        self.assertNotIn("dispositions", historical)
        # The correction after a failed verification holds no review content and traverses nothing.
        second = next(row for row in checked if row["call"] == "correction" and row["task_id"] == "second")
        self.assertEqual((second["held"], second["verified"]), ({}, set()))
        self.assertNotIn("prior_reviews_index", second["packet"])
        # The guard names a review-shaped object at a new position, including one nested in feedback.
        planted = copy.deepcopy(first["packet"])
        planted["notes"] = [{"findings": [], "summary": "elsewhere"}]
        planted["feedback"]["trigger"]["extra"] = {"review_source": {"dispatch_id": "R"}}
        self.assertEqual(unregistered(planted), [("feedback", "trigger", "extra"), ("notes", 0)])

    def test_a_stale_ledger_is_refused_before_any_key_index_is_written(self):
        """Code review 1f, suggestion: a ledger another writer changed publishes no index for the next worker."""
        backend, seen = scripted([1, 1, 1]), {}
        build = packets.PacketBuilder.runtime_packet

        def stale(service, packet, *, role, kind, task_id):
            if role == "worker" and len(service.context.run["review_history"].get("greet", [])) == 3 and not seen:
                seen["indexes"] = index_files(engine)
                ledger = service.context.directory / "state.json"
                ledger.write_bytes(ledger.read_bytes() + b"\n")
            return build(service, packet, role=role, kind=kind, task_id=task_id)
        engine = self.engine(backend)
        with patch.object(packets.PacketBuilder, "runtime_packet", stale), self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", plan())
        # The stop path refuses to overwrite the other writer's ledger too.
        self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]), ("runtime_failure", "invariant"))
        self.assertEqual(len(worker_calls(backend)), 3)
        self.assertEqual(index_files(engine), seen["indexes"])


class SavedSourceTests(unittest.TestCase):
    """The histories a task-level packet carries, read from saved feedback shapes the runs above do not reach."""

    def test_kind_and_source_fields_name_the_histories_and_nothing_else_does(self):
        original = "/run/dispatches/R1/returned-result.json"
        record = "/run/verification/tasks/greet/1/review.json"
        review = {"summary": "s", "findings": [{"id": "x", "severity": "blocking"}]}
        reviewed = {"attempt": 1, "status": "rejected", "artifact": "/run/verification/final/1/final.json",
                    "review": review, "review_source": {"dispatch_id": "R1", "artifact": original}, "required_findings": []}
        failed = {"attempt": 2, "status": "verification_failed", "artifact": "/run/verification/final/2/final.json",
                  "verification_failures": [{"command": {"cwd": ".", "argv": ["check", "R1"]}, "log": original}]}
        task_feedback = {"task_id": "greet", "review": review, "artifact": record}
        # A correction's worker after an invalid output: the next revision's task trigger holds the earlier
        # revision's feedback, whose final trigger holds the whole-run rejection; its recovery is fix's.
        nested = {"revision": 3, "plan_artifact": "/run/plans/3.json", "trigger": {
            "kind": "task", "ready": ["fix"], "current_task": "fix",
            "recovery": {"relation": "latest_worker_failure", "latest": {"review": {"dispatch_id": "R9", "status": "approved"}}},
            "feedback": {"revision": 2, "plan_artifact": "/run/plans/2.json",
                         "trigger": {"kind": "final", "final_review": reviewed, "accepted_since": []}}}}
        cases = [
            ({"feedback": task_feedback}, {("greet", False)}),
            ({"feedback": {"task_id": "greet", "review_ref": {"dispatch_id": "R1"}, "artifact": record}}, {("greet", False)}),
            ({"feedback": {"task_id": "greet", "acceptance": {"error": "e", "review_artifact": record}}}, {("greet", False)}),
            ({"feedback": {"final_review": reviewed}}, {("final", True)}),
            ({"feedback": {"final_review": failed}}, set()),
            ({"feedback": {"revision": 1, "plan_artifact": "/run/plans/1.json",
                           "trigger": {"kind": "final", "final_review": failed, "accepted_since": ["greet"]}}}, set()),
            ({"feedback": {"revision": 1, "plan_artifact": "/run/plans/1.json",
                           "trigger": {"kind": "task", "ready": ["prep"], "current_task": "greet",
                                       "feedback": task_feedback, "recovery": None}}}, {("greet", False)}),
            ({"feedback": nested}, {("final", True), ("fix", False)}),
            # Kinds that are not review content, holding the same paths and dispatch.
            ({"feedback": {"task_id": "greet", "preflight": {"failures": [original]}, "artifact": record}}, set()),
            ({"feedback": {"task_id": "greet", "verification": failed["verification_failures"],
                           "verification_changes": {"artifact": original}}}, set()),
            ({"feedback": {"task_id": "greet", "recovery": {"error": "R1", "verification": record}}}, set()),
            ({"feedback": {"task_id": "greet", "worker": {"summary": original, "evidence": ["R1"]},
                           "worker_artifact": record}}, set()),
            ({"goal": original, "instruction": "R1", "task": {"title": "R1", "allowed_paths": ["R1", record]},
              "verification_commands": [{"cwd": ".", "argv": ["check", original]}], "environment_updates": [{"summary": record}],
              "latest_prior_review": {"review": review, "review_source": {"dispatch_id": "R2"}}}, set()),
            ({"dependencies": {"greet": {"summary": "s", "details": record}, "other": {"summary": "t", "details": "R1"}}},
             {("greet", False)}),
        ]
        run = {"accepted": {"greet": {"summary_source": "reviewer"}, "other": {"summary_source": "operator"}}}
        for number, (packet, expected) in enumerate(cases):
            with self.subTest(case=number):
                self.assertEqual(packets.carried_histories(run, packet), expected)


class CompactShapeTests(unittest.TestCase):
    """Rule 14 on hand-written histories: what the latest review view keeps, and the index publication itself."""

    def record(self, ident, diff, **extra):
        review = review_output(summary=f"review {ident}", finding_dispositions={"f1": {"status": "resolved", "evidence": ["checked"]}})
        return {"dispatch_id": ident, "snapshot_digest": f"S-{diff}", "artifact": f"/run/{ident}/review.json",
                "diff_artifact": f"/run/{diff}/change.diff", "verification": f"/run/{diff}/results.json",
                "worker_source": {"dispatch_id": f"w-{diff}", "artifact": f"/run/w-{diff}.json", "artifact_digest": "d"},
                "required_findings": [{"key": "f1", "review_dispatch_id": "R0", "finding_index": 0,
                                       "label": "x", "artifact": "/run/R0.json"}],
                "review": review, "review_source": {"dispatch_id": ident, "artifact": f"/run/{ident}.json",
                                                    "artifact_digest": "a", "snapshot_digest": f"S-{diff}"}, **extra}

    def test_a_final_batch_inherits_candidate_evidence_but_keeps_its_own_source(self):
        record = self.record("R2", "c", attempt=2, status="invalidated", head="LEDGER_HEAD", tree="TREE")
        batch = {key: value for key, value in self.record("R1", "c").items()
                 if key in ("dispatch_id", "review", "review_source", "required_findings")}
        record["approved_batches"] = [batch]
        candidate = {"head": "HEAD", "diff_artifact": "/run/checked/change.diff",
                     "verification": "/run/checked/results.json"}
        before = copy.deepcopy((record, candidate))
        latest = latest_review_view(record, batch, 1, candidate=candidate)
        self.assertEqual((record, candidate), before)
        self.assertEqual(latest, {"attempt": 2, "review": batch["review"], "review_source": batch["review_source"],
                                  "artifact": batch["review_source"]["artifact"], "tree": "TREE", **candidate,
                                  "batch_count": 1})

    def test_the_index_is_published_only_with_records_and_merges_existing_indexes(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            packet = {}
            self.assertIs(input_projection.project_review_index(packet, root, []), packet)
            records = [{"dispatch_id": "R1", "attempt": 1, "snapshot_digest": "S", "status": None,
                        "artifact": "/R1/returned-result.json", "artifact_digest": "a" * 64}]
            other = {"input_evidence_indexes": {}}
            first = input_projection.project_review_index(other, root, records)
            reference = first["prior_reviews_index"]
            self.assertEqual(reference["count"], 1)
            artifact = Path(first["input_evidence_indexes"][reference["input_index"]]["artifact"])
            self.assertEqual(json.loads(artifact.read_bytes()), {"version": 1, "records": records})
            # Projecting again is the same packet; another index already in the packet is kept.
            self.assertEqual(input_projection.project_review_index(first, root, records), first)
            kept = {**first["input_evidence_indexes"]}
            later = {**records[0], "dispatch_id": "R2", "attempt": 2,
                     "artifact": "/R2/returned-result.json", "artifact_digest": "b" * 64}
            again = input_projection.project_review_index({"input_evidence_indexes": kept}, root, [*records, later])
            self.assertEqual(set(again["input_evidence_indexes"]),
                             {reference["input_index"], again["prior_reviews_index"]["input_index"]})


if __name__ == "__main__":
    unittest.main()
