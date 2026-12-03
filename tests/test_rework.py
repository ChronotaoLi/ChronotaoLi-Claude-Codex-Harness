"""Rework records (design 2, 3.2 and 3.4): each work attempt and each blocking finding by identity. In status RUN and
watch RUN, derived from the ledger alone (7.1 cases 3, 5, 6, 7, 12 and 15); in a commander's or worker's packet, from
the history check that packet ran (cases 4, 8 and 9; case 1 is tests/test_candidate_size.py's)."""
import contextlib
import copy
import hashlib
import io
import json
import shutil
import unittest
from pathlib import Path
from unittest.mock import patch

from harness import limits, observe, packets, review_progress, rework
from harness.cli import status_summary
from harness.context import REWORK_CONTEXT_CHARS
from harness.util import HarnessError, read_json, write_json
from harness.watch_cli import watch_run
from test_harness import RepoCase, after_save, crash_after_save
import test_review_batches as batches   # by module: a TestCase imported by name is collected again here
import test_review_conflicts as conflicts
from test_rework_index import chars
from test_runtime_changes import (UNHELD_BASIS, ScriptedBackend, finding, finding_key, revised, set_review, trigger_kind,
                                  update)

calls, plan, state = batches.calls, batches.plan, batches.state


def view(run):
    return status_summary(run)["rework"]


def task(run, task_id="greet"):
    return view(run)["tasks"][task_id]


def labelled(label, **fields):
    return {**finding(), "id": label, **fields}


def reviewers(run, kind="review"):
    return [entry["id"] for entry in run["dispatches"]
            if entry["role"] == "reviewer" and entry["kind"] == kind and entry.get("invoked")]


def reviewed(row):
    return [item["review_dispatch_id"] for item in row["reviews"]]


def tally(row):
    return tuple(row[key] for key in ("new_blocking", "resolved", "reopened", "still_open", "unobserved", "open_after"))


def without(row, *fields):
    return {key: value for key, value in row.items() if key not in fields}


def holds(value, name):
    """Whether a dict anywhere inside ``value`` has the key ``name``."""
    if isinstance(value, dict):
        return name in value or any(holds(child, name) for child in value.values())
    return isinstance(value, list) and any(holds(child, name) for child in value)


def recorded(backend):
    """A before_result hook: each call keeps its dispatch ID and the ledger saved when it was made."""
    def during(backend, kwargs, packet):
        backend.calls[-1].update(dispatch_id=Path(kwargs["job"]).name, ledger=read_json(Path(kwargs["run_path"])))
    backend.before_result = during
    return backend


def index_records(packet, reference):
    """The records of the input index ``reference`` names, checked against its key and count."""
    raw = Path(packet["input_evidence_indexes"][reference["input_index"]]["artifact"]).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == reference["input_index"]
    records = json.loads(raw)["records"]
    assert len(records) == reference["count"]
    return records


def two_tasks():
    tasks = plan()["tasks"]
    tasks.append({**copy.deepcopy(tasks[0]), "id": "polish", "title": "Polish greet", "depends_on": ["greet"]})
    return {"tasks": tasks}


def stopped_run(case):
    """Two tasks, greet rejected once; the whole run's review rejects and the demo commander asks the operator."""
    def change(backend, kwargs, packet, result):
        if kwargs["role"] == "worker":
            batches.touch(kwargs, backend)
        elif kwargs["kind"] == "review" and len(calls(backend, kind="review")) == 1:
            set_review(result, [labelled("a")])
        elif kwargs["kind"] == "final_review":
            set_review(result, [labelled("g")])
    engine = case.engine(ScriptedBackend(change))
    with case.assertRaises(HarnessError):
        engine.start("Implement greet", two_tasks())
    saved = state(engine)
    case.assertEqual((set(saved["accepted"]), [record["status"] for record in saved["final_history"]]),
                     ({"greet", "polish"}, ["rejected"]))
    rework_view = view(saved)
    case.assertEqual([len(rework_view["tasks"][tid]["attempts"]) for tid in ("greet", "polish")], [2, 1])
    case.assertEqual([row["outcome"] for row in rework_view["final"]["attempts"]], ["rejected"])
    return engine, saved


def in_flight(case):
    """Two tasks, every review approving: the ledgers saved while polish's first attempt verifies and while it
    awaits acceptance, greet accepted in both."""
    def change(backend, kwargs, packet, result):
        if kwargs["role"] == "worker":
            batches.touch(kwargs, backend)
    engine, seen = case.engine(ScriptedBackend(change)), {}
    save = engine.context.save

    def saved(*args, **kwargs):
        save(*args, **kwargs)
        pending = engine.run.get("pending_task") or {}
        if pending.get("task_id") == "polish" and pending.get("stage") == "verifying":
            seen.setdefault("verifying", state(engine))
        if (engine.run.get("pending_acceptance") or {}).get("task_id") == "polish":
            seen.setdefault("accepting", state(engine))
    with patch.object(engine.context, "save", side_effect=saved):
        case.assertEqual(engine.start("Implement greet", two_tasks())["status"], "completed")
    for ledger, outcome in ((seen["verifying"], "verifying"), (seen["accepting"], "approved")):
        case.assertEqual({tid: [row["outcome"] for row in record["attempts"]] for tid, record in view(ledger)["tasks"].items()},
                         {"greet": ["approved"], "polish": [outcome]})
    return engine, seen["verifying"], seen["accepting"]


def awaiting_polish(case):
    """Two tasks: greet's fifth candidate approved by its first batch and changed before the second, its sixth
    approved and accepted; the ledger saved while polish's first attempt awaits acceptance."""
    case.config.data["runtime"]["max_attempts"] = 30
    backend = batches.scripted([20, 20, 20, 1])
    engine = case.engine(backend)
    with batches.interrupt_at_event(engine, "review_batch_approved"), case.assertRaises(KeyboardInterrupt):
        engine.start("Implement greet", two_tasks())
    with (engine.worktree / "hello.py").open("a", encoding="utf-8") as stream:
        stream.write("# changed between batches\n")
    resumed, seen = case.engine(backend), []
    save = resumed.context.save

    def saved(*args, **kwargs):
        save(*args, **kwargs)
        if not seen and (resumed.run.get("pending_acceptance") or {}).get("task_id") == "polish":
            seen.append(state(resumed))
    with patch.object(resumed.context, "save", side_effect=saved):
        case.assertEqual(resumed.resume(engine.run["id"])["status"], "completed")
    case.assertEqual({tid: [row["outcome"] for row in record["attempts"]] for tid, record in view(seen[0])["tasks"].items()},
                     {"greet": ["rejected"] * 4 + ["approval_not_accepted", "approved"], "polish": ["approved"]})
    return resumed, seen[0]


def revised_to_shine(case):
    """Two tasks: greet accepted, polish's first candidate rejected; the commander's revision then adds shine and
    selects it. The ledgers saved while shine's first attempt verifies and while it awaits acceptance: two unaccepted
    tasks with a record each, one accepted."""
    def change(backend, kwargs, packet, result):
        tid = backend.calls[-1]["task_id"]
        if kwargs["role"] == "worker":
            batches.touch(kwargs, backend)
        elif kwargs["kind"] == "review" and tid == "polish" and len(calls(backend, kind="review", task_id="polish")) == 1:
            set_review(result, [labelled("a")])
        elif (kwargs["role"] == "commander" and result["action"] == "implement"
              and calls(backend, role="worker", task_id="polish") and not calls(backend, role="worker", task_id="shine")):
            shine = {**copy.deepcopy(plan()["tasks"][0]), "id": "shine", "title": "Shine greet", "depends_on": ["greet"]}
            result.update(action="revise", selected_task="shine", instruction="Shine greet first.",
                          reason="polish needs shine first", new_tasks=[shine])
    engine, seen = case.engine(ScriptedBackend(change)), {}
    save = engine.context.save

    def saved(*args, **kwargs):
        save(*args, **kwargs)
        pending = engine.run.get("pending_task") or {}
        if pending.get("task_id") == "shine" and pending.get("stage") == "verifying":
            seen.setdefault("verifying", state(engine))
        if (engine.run.get("pending_acceptance") or {}).get("task_id") == "shine":
            seen.setdefault("accepting", state(engine))
    with patch.object(engine.context, "save", side_effect=saved):
        case.assertEqual(engine.start("Implement greet", two_tasks())["status"], "completed")
    for ledger, outcome in ((seen["verifying"], "verifying"), (seen["accepting"], "approved")):
        case.assertEqual(set(ledger["accepted"]), {"greet"})
        case.assertEqual({tid: [row["outcome"] for row in record["attempts"]] for tid, record in view(ledger)["tasks"].items()},
                         {"greet": ["approved"], "polish": ["rejected"], "shine": [outcome]})
    return engine, seen["verifying"], seen["accepting"]


class Interrupted:
    """A RunWatcher stand-in: the operator interrupts the watch at its first wait."""
    backend = "fixture"
    def __init__(self, *args): pass
    def close(self): pass
    def wait(self, seconds): raise KeyboardInterrupt


def first_snapshot(case, engine, ledger):
    """The rework of watch RUN's one line over ``ledger`` saved as the run's state."""
    write_json(engine.directory / "state.json", ledger)
    output = io.StringIO()
    with patch("harness.watch_cli.RunWatcher", Interrupted), contextlib.suppress(KeyboardInterrupt):
        watch_run(case.repo / ".harness", ledger["id"], stdout=output)
    lines = output.getvalue().splitlines()
    case.assertEqual(len(lines), 1)
    return json.loads(lines[0])["rework"]


def dispatch_of(run, ident):
    return next(entry for entry in run["dispatches"] if entry["id"] == ident)


def resumed_until(case, backend, saved, predicate, **options):
    """Resume ``saved`` with ``options`` to completion; also the ledger of its first save that satisfies ``predicate``."""
    resumed, seen = case.engine(backend), []
    window, _ = after_save(resumed, predicate, lambda: seen.append(state(resumed)))
    with window:
        run = resumed.resume(saved["id"], **options)
    case.assertEqual((run["status"], len(seen)), ("completed", 1))
    return seen[0], run


def owner_rejected_task(case, reason="The task veto stands."):
    """greet's approval, held by an unqualified veto, rejected by the owner with ``reason``; greet reworked and
    accepted after it. The engine, the ledger stopped at the conflict, the one saved with the rejection (greet
    unaccepted) and the completed run."""
    backend = conflicts.scripted(task=[conflicts.blank_evidence], worker=batches.touch)
    engine, saved = conflicts.ConflictCase.stopped(case, backend)
    rejected, run = resumed_until(case, backend, saved, lambda run: "pending_acceptance" not in run,
                                  reject_request=conflicts.reject_file(case, saved["stop"]["source"]["request_id"], reason))
    return engine, saved, rejected, run


def accepted_then_changed(case):
    """greet's approval, held by an unqualified veto, accepted by the owner; the process dies before the commit, the
    worktree changes and a plain resume finds the approval's candidate gone (accept_pending voids it); greet is
    reworked and accepted after it. The engine, the ledger stopped at the conflict, the one saved with that
    invalidation (greet unaccepted) and the completed run."""
    backend = conflicts.scripted(task=[conflicts.blank_evidence], worker=batches.touch)
    engine, saved = conflicts.ConflictCase.stopped(case, backend)
    middle = conflicts.accept_and_die(case, backend, engine, saved)
    case.assertIn("pending_acceptance", middle)
    with (engine.worktree / "hello.py").open("a", encoding="utf-8") as stream:
        stream.write("# operator edit\n")
    invalidated, run = resumed_until(case, backend, saved, lambda run: "pending_acceptance" not in run)
    return engine, saved, invalidated, run


def owner_rejected_whole_run(case, reason="The whole-run veto stands."):
    """greet accepted; the whole run's approval, held by an unqualified veto, rejected by the owner with ``reason``. The
    engine, the ledger the run then stopped with (the commander decides on that rejection) and the conflict stop's source."""
    backend = conflicts.scripted(final=[conflicts.blank_evidence])
    engine, saved = conflicts.ConflictCase.stopped(case, backend)
    source = saved["stop"]["source"]
    with case.assertRaises(HarnessError):
        case.engine(backend).resume(saved["id"], reject_request=conflicts.reject_file(case, source["request_id"], reason))
    return engine, state(engine), source


class AttemptOutcomeTests(RepoCase):
    """Case 3: an attempt that left no review record, one whose kept original is unreadable, and an approving batch
    whose candidate changed before the last batch."""

    def test_an_attempt_without_a_review_record_has_no_size_and_the_next_compares_with_the_last_measured(self):
        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker" and len(calls(backend, role="worker")) == 2:
                # Verification fails, so this attempt leaves no review record.
                (Path(kwargs["cwd"]) / "hello.py").write_text("def greet(name):\n    return name\n", encoding="utf-8")
            elif kwargs["role"] == "worker":
                batches.touch(kwargs, backend)
            elif kwargs["kind"] == "review" and len(calls(backend, kind="review")) == 1:
                set_review(result, [labelled("a")])
        result = self.engine(ScriptedBackend(change)).start("Implement greet", plan())
        self.assertEqual(result["status"], "completed")
        record = task(result)
        rows, history = record["attempts"], result["review_history"]["greet"]
        self.assertEqual([(row["attempt"], row["outcome"]) for row in rows], [(1, "rejected"), (2, "no_review"), (3, "approved")])
        self.assertEqual([row["worker_dispatch_id"] for row in rows],
                         [entry["id"] for entry in result["dispatches"] if entry["role"] == "worker"])
        self.assertEqual((rows[1]["size"], rows[1]["change"], rows[1]["reviews"], rows[1]["snapshot_digest"]), (None, None, [], None))
        self.assertEqual((rows[0]["size"], rows[2]["size"]), (history[0]["candidate_size"], history[1]["candidate_size"]))
        self.assertIsNone(rows[0]["change"])
        self.assertEqual(rows[2]["change"], {"from_attempt": 1, **{
            key: history[1]["candidate_size"][key] - history[0]["candidate_size"][key]
            for key in ("added_lines", "deleted_lines", "diff_bytes")}})
        # The first attempt was dispatched without a decide; the one after the rejection carries the decide's reason.
        decides = [entry["id"] for entry in result["dispatches"] if entry["role"] == "commander"]
        self.assertIsNone(rows[0]["decision"])
        self.assertIn(rows[1]["decision"]["dispatch_id"], decides)
        self.assertEqual(rows[1]["decision"]["action"], "implement")
        self.assertTrue(rows[1]["decision"]["reason"])
        limit = result["config_snapshot"]["runtime"]["max_attempts"]
        self.assertEqual(record["work_attempts"], {"used": 3, "limit": limit, "remaining": limit - 3})
        self.assertTrue(record["accepted"])
        self.assertEqual(view(result)["source"], "ledger")

    def test_an_original_kept_without_its_review_concludes_its_attempt_invalidated(self):
        """The fixture of test_invalid_output_redo's HistoryRecordTests: an unjudged invalid review, then a changed candidate."""
        def change(backend, kwargs, packet, result):
            if kwargs["kind"] == "review" and len(calls(backend, kind="review")) == 1:
                result.pop("summary")
        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        with patch.object(engine.services.receipts, "finish_review_receipt", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", plan())
        with (engine.worktree / "hello.py").open("a") as stream:
            stream.write("# operator edit\n")
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        kept = result["review_history"]["greet"][0]
        self.assertNotIn("review", kept)
        rows = task(result)["attempts"]
        self.assertEqual([row["outcome"] for row in rows], ["invalidated", "approved"])
        self.assertEqual(rows[0]["reviews"], [{"batch": 1, "round": 1, "review_dispatch_id": kept["review_source"]["dispatch_id"],
                                               "approved": None, "usable": False, "status": "invalidated"}])
        self.assertEqual(rows[0]["size"], kept["candidate_size"])

    def test_an_approving_batch_whose_candidate_changed_is_an_approval_not_accepted(self):
        """The fixture of test_review_batches' candidate change between batches (61 findings, two batches)."""
        self.config.data["runtime"]["max_attempts"] = 30
        backend = batches.scripted([20, 20, 20, 1])
        engine = self.engine(backend)
        with batches.interrupt_at_event(engine, "review_batch_approved"), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", plan())
        between = task(state(engine))["attempts"][-1]
        self.assertEqual((between["attempt"], between["outcome"]), (5, "reviewing"))
        with (engine.worktree / "hello.py").open("a", encoding="utf-8") as stream:
            stream.write("# changed between batches\n")
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        rows = task(result)["attempts"]
        self.assertEqual([row["outcome"] for row in rows], ["rejected"] * 4 + ["approval_not_accepted", "approved"])
        self.assertEqual([[item["approved"] for item in row["reviews"]] for row in rows[4:]], [[True], [True, True]])


class IdentityStreakTests(RepoCase):
    """Case 5: four candidates judged by identity, the budget spent on the fourth."""

    def setUp(self):
        super().setUp()
        self.config.data["runtime"]["max_attempts"] = 4

    def test_consecutive_open_judgments_reopenings_and_unobserved_candidates_by_identity(self):
        long = ["e" * 400, "f" * 400]
        # Per task review dispatch: the status of finding a, b, c and the second a. Dispatch 3 is the third candidate's
        # first output: readable, its new finding's basis names no source, and it calls a resolved; dispatch 4 is its redo.
        statuses = {2: "open resolved open resolved", 3: "resolved resolved resolved resolved",
                    4: "open open not_checked resolved", 5: "open resolved open resolved"}

        def change(backend, kwargs, packet, result):
            number = len(calls(backend, kind="review"))
            if kwargs["role"] == "worker":
                batches.touch(kwargs, backend)
            elif kwargs["kind"] == "review" and number == 1:
                set_review(result, [labelled("a"), labelled("b"), labelled("c"),
                                    labelled("a", message="Another defect reported under the same label"),
                                    labelled("n", severity="advisory")])
            elif kwargs["kind"] == "review":
                for index, (label, status) in enumerate(zip("abca", statuses[number].split())):
                    evidence = long if number == 5 and index == 0 else [f"review {number}: {status}"]
                    result["finding_dispositions"][finding_key(packet, label, index)] = {"status": status, "evidence": evidence}
                if number == 3:
                    set_review(result, [labelled("x", basis=UNHELD_BASIS)])
        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", plan())
        saved = state(engine)
        self.assertEqual(batches.stop_of(saved), ("budget", "task_attempts"))
        dispatches = reviewers(saved)
        self.assertEqual(len(dispatches), 5)
        before, count = copy.deepcopy(saved), len(backend.calls)
        record = task(saved)
        # Reading the record calls no model and changes no ledger value.
        self.assertEqual((saved, len(backend.calls)), (before, count))
        rows = record["attempts"]
        self.assertEqual(record["work_attempts"], {"used": 4, "limit": 4, "remaining": 0})
        self.assertEqual([row["outcome"] for row in rows], ["rejected"] * 4)
        # The invalid first output never entered the history: the third attempt's one review is its redo.
        self.assertEqual([reviewed(row) for row in rows], [[dispatches[0]], [dispatches[1]], [dispatches[3]], [dispatches[4]]])
        self.assertEqual([tally(row) for row in rows], [(4, 0, 0, 0, 0, 4), (0, 2, 0, 2, 0, 2), (0, 1, 1, 1, 1, 3), (0, 2, 0, 2, 0, 2)])
        self.assertEqual(rows[0]["new_by_basis"], {"candidate": 4})
        findings = {(row["review_dispatch_id"], row["finding_index"]): row for row in record["findings"]}
        self.assertEqual(list(findings), [(dispatches[0], index) for index in range(4)])
        a, b, c, same = findings.values()
        # One label, two identities.
        self.assertEqual((a["label"], same["label"]), ("a", "a"))
        self.assertEqual(same["message"], "Another defect reported under the same label")

        def streak(row):
            return (row["status"], row["open_streak"], row["open_streak_since_attempt"], row["unobserved_in_streak"],
                    row["reopened"], row["open_judgments"])
        self.assertEqual([streak(row) for row in (a, b, c, same)],
                         [("open", 3, 2, 0, 0, 3), ("resolved", 0, None, 0, 1, 1), ("open", 2, 2, 1, 0, 2),
                          ("resolved", 0, None, 0, 0, 0)])
        self.assertEqual(a["judgments"], [{"attempt": n, "written": "open", "counted": True} for n in (2, 3, 4)])
        self.assertEqual(c["judgments"], [{"attempt": 2, "written": "open", "counted": True},
                                          {"attempt": 3, "written": "not_checked", "counted": False},
                                          {"attempt": 4, "written": "open", "counted": True}])
        self.assertEqual(rows[-1]["open_after"], sum(row["status"] == "open" for row in record["findings"]))
        source = saved["review_history"]["greet"][0]["review_source"]
        self.assertEqual((a["raised_attempt"], a["artifact"], a["artifact_digest"], a["basis"]),
                         (1, source["artifact"], source["artifact_digest"], finding()["basis"]))
        # The latest counted judgment, its evidence cut to 600 characters in all.
        self.assertEqual(a["latest"], {"attempt": 4, "review_dispatch_id": dispatches[4], "written": "open",
                                       "evidence": ["e" * 400, "f" * 200], "evidence_truncated": True})
        self.assertEqual(b["latest"], {"attempt": 4, "review_dispatch_id": dispatches[4], "written": "resolved",
                                       "evidence": ["review 5: resolved"]})
        self.assertEqual(record["advisory"], [{"review_dispatch_id": dispatches[0], "finding_index": 4, "label": "n",
                                               "location": finding()["location"], "message": finding()["message"],
                                               "basis": finding()["basis"], "raised_attempt": 1}])


class BatchTests(RepoCase):
    """Case 6: the fixture of test_review_batches with 61 findings; the fifth candidate is reviewed in two batches."""

    def setUp(self):
        super().setUp()
        self.config.data["runtime"]["max_attempts"] = 30

    def test_an_attempt_is_one_row_listing_its_batches_and_judges_each_finding_once(self):
        backend, seen = batches.scripted([20, 20, 20, 1]), {}

        def during(backend, kwargs, packet):
            if kwargs["kind"] == "review" and len(calls(backend, kind="review")) == 6:
                seen["second batch"] = read_json(Path(kwargs["run_path"]))
        backend.before_result = during
        engine = self.engine(backend)
        crash, fired = crash_after_save(engine, lambda run: "pending_acceptance" in run)
        with crash, self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", plan())
        self.assertTrue(fired["fired"])
        awaiting = state(engine)
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        history = result["review_history"]["greet"]
        first, second = (record["review_source"]["dispatch_id"] for record in history[4:])
        # The approving first batch keeps its attempt in review: it concludes nothing.
        open_stage = task(seen["second batch"])["attempts"][-1]
        self.assertEqual((open_stage["attempt"], open_stage["outcome"]), (5, "reviewing"))
        self.assertEqual(open_stage["reviews"], [{"batch": 1, "round": 1, "review_dispatch_id": first, "approved": True,
                                                  "usable": True, "status": None}])
        self.assertEqual(open_stage["size"], seen["second batch"]["pending_task"]["candidate_size"])
        # Sixty judged resolved, the one left for the second batch not yet observed.
        self.assertEqual(tally(open_stage), (0, 60, 0, 0, 1, 0))
        # After the last batch's approval, awaiting acceptance and once accepted.
        for run in (awaiting, result):
            with self.subTest(accepted="greet" in run["accepted"]):
                rows = task(run)["attempts"]
                self.assertEqual([row["outcome"] for row in rows], ["rejected"] * 4 + ["approved"])
                self.assertEqual([(item["batch"], item["review_dispatch_id"], item["approved"]) for item in rows[-1]["reviews"]],
                                 [(1, first, True), (2, second, True)])
                self.assertEqual(tally(rows[-1]), (0, 61, 0, 0, 0, 0))
        findings = task(result)["findings"]
        self.assertEqual(len(findings), 61)
        self.assertTrue(all(sum(item["attempt"] == 5 for item in row["judgments"]) == 1 for row in findings))
        self.assertEqual({row["status"] for row in findings}, {"resolved"})


class WholeRunTests(RepoCase):
    """Case 7: the fixture of test_review_batches' FinalBatchTests: three whole-run rejections of 22 findings, each
    followed by a corrective task, then an attempt reviewed in two batches (60 and 6) and approved."""

    def setUp(self):
        super().setUp()
        self.config.data["runtime"].update(max_attempts=10, max_final_rejections=4)

    def test_whole_run_attempts_hold_their_batches_and_corrective_tasks_keep_their_own_records(self):
        backend, seen = batches.FinalBatchTests.final_backend(self), {}

        def during(backend, kwargs, packet):
            finals = sum(trigger_kind(call, call["packet"]) == "final" for call in backend.calls)
            if trigger_kind(kwargs, packet) == "final" and finals == 2:
                seen["two rejections"] = read_json(Path(kwargs["run_path"]))
        backend.before_result = during
        result = self.engine(backend).start("Implement greet", plan())
        self.assertEqual(result["status"], "completed")
        two = view(seen["two rejections"])
        self.assertEqual([(row["attempt"], row["outcome"]) for row in two["final"]["attempts"]], [(1, "rejected"), (2, "rejected")])
        self.assertEqual([tally(row) for row in two["final"]["attempts"]], [(22, 0, 0, 0, 0, 22), (22, 22, 0, 0, 0, 22)])
        self.assertEqual(list(two["tasks"]), ["greet", "correct1"])
        history, final = result["final_history"], view(result)["final"]
        rows = final["attempts"]
        self.assertEqual([(row["attempt"], row["head"], row["outcome"]) for row in rows],
                         [(record["attempt"], record["head"], record["status"]) for record in history])
        self.assertEqual([row["outcome"] for row in rows], ["rejected"] * 3 + ["approved"])
        # The approved batch belongs to the attempt that recorded it, before the attempt's own review.
        batch = history[-1]["approved_batches"][0]
        self.assertEqual([(item["batch"], item["review_dispatch_id"], item["approved"], item["status"]) for item in rows[-1]["reviews"]],
                         [(1, batch["dispatch_id"], True, None), (2, history[-1]["review_source"]["dispatch_id"], True, "approved")])
        self.assertTrue(all(len(row["reviews"]) == 1 for row in rows[:3]))
        self.assertEqual(tally(rows[-1]), (0, 66, 0, 0, 0, 0))
        self.assertEqual(len(final["findings"]), 66)
        self.assertTrue(all([item["attempt"] for item in row["judgments"]].count(4) == 1 for row in final["findings"]))
        self.assertNotIn("size", rows[0])
        self.assertNotIn("work_attempts", final)
        # Each corrective task has a record of its own.
        tasks = view(result)["tasks"]
        self.assertEqual(list(tasks), ["greet", "correct1", "correct2", "correct3"])
        for task_id in ("correct1", "correct2", "correct3"):
            with self.subTest(task=task_id):
                self.assertTrue(tasks[task_id]["accepted"])
                self.assertEqual([row["outcome"] for row in tasks[task_id]["attempts"]], ["approved"])
                self.assertEqual(tasks[task_id]["attempts"][0]["reviews"][0]["review_dispatch_id"],
                                 result["review_history"][task_id][0]["review_source"]["dispatch_id"])


class DamageTests(RepoCase):
    """Case 12: status computes each task's record and the whole run's on its own; one that cannot be computed from
    a damaged ledger is only marked unavailable."""

    def assert_only(self, before, after, *unavailable):
        """``after`` differs from ``before`` only in the rework items ``unavailable`` names, each unavailable."""
        items = lambda summary: {("tasks", tid): value for tid, value in summary["rework"]["tasks"].items()} | {
            ("final",): summary["rework"]["final"]}
        damaged = items(after)
        for key in unavailable:
            self.assertIsInstance(damaged[key], dict)
            self.assertEqual(set(damaged[key]), {"unavailable"})
            self.assertIsInstance(damaged[key]["unavailable"], str)
        self.assertEqual({key: value for key, value in damaged.items() if key not in unavailable},
                         {key: value for key, value in items(before).items() if key not in unavailable})

    def assert_rest(self, before, after, *reading):
        """The rest of status stays unchanged outside the shape-checked rework and budget projections."""
        rest = lambda summary: {key: value for key, value in summary.items() if key not in ("rework", "budgets", *reading)}
        self.assertEqual(rest(after), rest(before))

    def test_a_changed_mapping_copy_makes_only_its_task_unavailable(self):
        engine, saved = stopped_run(self)
        before = status_summary(saved)
        damaged = copy.deepcopy(saved)
        damaged["review_history"]["greet"][1]["required_findings"][0]["label"] = "rebound"
        after = status_summary(damaged)
        self.assert_only(before, after, ("tasks", "greet"))
        self.assert_rest(before, after)
        # The dashboard's read-only observation keeps its summary.
        write_json(engine.directory / "state.json", damaged)
        detail = observe.run_detail(self.repo / ".harness", saved["id"])
        self.assertIsNone(detail["summary_error"])
        self.assertEqual(detail["summary"]["rework"], after["rework"])

    def test_a_whole_run_record_without_approved_batches_makes_only_the_final_record_unavailable(self):
        engine, saved = stopped_run(self)
        before = status_summary(saved)
        damaged = copy.deepcopy(saved)
        damaged["final_history"][0].pop("approved_batches")
        after = status_summary(damaged)
        self.assert_only(before, after, ("final",))
        self.assertEqual(after["budgets"], {**before["budgets"],
                                           "final_rejections": after["rework"]["final"]})
        self.assert_rest(before, after)
        self.assertEqual(first_snapshot(self, engine, saved)["final"],
                         {"attempts": 1, "final_rejections": {"used": 1, "limit": 3, "remaining": 2},
                          "open_blocking": 1, "waived_blocking": 0})
        self.assertEqual(first_snapshot(self, engine, damaged)["final"], after["rework"]["final"])

    def test_a_worker_entry_whose_task_id_is_no_string_belongs_to_no_task(self):
        """An unhashable task ID on an invoked worker entry: its task loses the attempt, the summary stays."""
        engine, saved = stopped_run(self)
        before = status_summary(saved)
        damaged = copy.deepcopy(saved)
        next(entry for entry in damaged["dispatches"] if entry["role"] == "worker" and entry["task_id"] == "greet")["task_id"] = []
        after = status_summary(damaged)
        # greet's first review record now names an attempt no worker of greet made.
        self.assert_only(before, after, ("tasks", "greet"))
        # budget_explanation links each review record to its worker by task, so it reads the damaged entry too.
        self.assert_rest(before, after, "budget_explanation")
        self.assertEqual(list(before["budgets"]["tasks"]), ["greet", "polish"])
        self.assertEqual(after["budgets"]["tasks"]["polish"], before["budgets"]["tasks"]["polish"])
        self.assertEqual(after["budgets"]["worker_invocations"], after["budgets"]["tasks"]["greet"])
        self.assertIn("unavailable", after["budgets"]["worker_invocations"])
        # watch gives an unavailable item though its task is accepted.
        self.assertEqual(first_snapshot(self, engine, damaged),
                         {**rework.watch_view(before), "tasks": {"greet": after["rework"]["tasks"]["greet"]}})

    def test_a_pending_link_of_another_type_makes_only_its_task_unavailable(self):
        """A boolean attempt compares equal to 1, a stage outside the table and a null source unequal to the record's:
        none may decide polish's first attempt (verifying, approved), so polish is unavailable and accepted greet not."""
        engine, verifying, accepting = in_flight(self)
        for ledger, field, value, reading in ((verifying, "pending_task", {"attempt": True}, ("ledger_stage",)),
                                              (verifying, "pending_task", {"stage": "verified"}, ("ledger_stage",)),
                                              (accepting, "pending_acceptance", {"review_source": None}, ())):
            with self.subTest(field=field, value=value):
                before = status_summary(ledger)
                damaged = copy.deepcopy(ledger)
                damaged[field].update(value)
                after = status_summary(damaged)
                self.assert_only(before, after, ("tasks", "polish"))
                # ledger_stage shows the pending stage's attempt only when it is an integer.
                self.assert_rest(before, after, *reading)
                self.assertEqual(first_snapshot(self, engine, damaged), {"tasks": {"polish": after["rework"]["tasks"]["polish"]}})

    def test_a_pending_acceptance_with_a_damaged_task_id_belongs_to_no_task_and_spares_the_accepted_one(self):
        """greet accepted after an approval it did not keep (its fifth attempt), polish awaiting acceptance. No other
        field places the entry, whether its review source names no review, greet's sixth or nothing: polish, the one
        unaccepted task, is unavailable, and greet's conclusions never read the entry."""
        engine, ledger = awaiting_polish(self)
        before = status_summary(ledger)
        sixth = copy.deepcopy(ledger["review_history"]["greet"][-1]["review_source"])
        missing = {**copy.deepcopy(ledger["pending_acceptance"]["review_source"]), "dispatch_id": "missing"}
        for value in ({"task_id": []}, {"task_id": [], "review_source": missing}, {"task_id": [], "review_source": sixth},
                      {"task_id": [], "review_source": None, "attempt": True}):
            with self.subTest(value=value):
                damaged = copy.deepcopy(ledger)
                damaged["pending_acceptance"].update(value)
                after = status_summary(damaged)
                self.assert_only(before, after, ("tasks", "polish"))
                # ledger_stage and remaining_model_calls read the pending entry's task ID themselves.
                self.assert_rest(before, after, "ledger_stage", "remaining_model_calls")
                self.assertEqual(first_snapshot(self, engine, damaged), {"tasks": {"polish": after["rework"]["tasks"]["polish"]}})

    def test_a_pending_task_is_placed_by_its_task_id_alone(self):
        """polish's first attempt verifying, greet accepted. A damaged task ID leaves polish unavailable whatever the
        worker artifact says; the artifact alone damaged changes nothing, as no record reads it."""
        engine, verifying, _ = in_flight(self)
        before = status_summary(verifying)
        artifact = verifying["pending_task"]["worker_artifact"]
        for value in ({"task_id": []}, {"task_id": [], "worker_artifact": artifact + ".wrong"},
                      {"task_id": [], "worker_artifact": None}):
            with self.subTest(value=value):
                damaged = copy.deepcopy(verifying)
                damaged["pending_task"].update(value)
                after = status_summary(damaged)
                self.assert_only(before, after, ("tasks", "polish"))
                # ledger_stage and remaining_model_calls read the pending entry's task ID themselves.
                self.assert_rest(before, after, "ledger_stage", "remaining_model_calls")
                self.assertEqual(first_snapshot(self, engine, damaged), {"tasks": {"polish": after["rework"]["tasks"]["polish"]}})
        damaged = copy.deepcopy(verifying)
        damaged["pending_task"]["worker_artifact"] = None
        after = status_summary(damaged)
        self.assert_only(before, after)
        self.assertEqual(after["rework"]["tasks"]["polish"]["attempts"][0]["outcome"], "verifying")
        self.assert_rest(before, after)
        self.assertEqual(first_snapshot(self, engine, damaged), rework.watch_view(before))

    def test_a_pending_entry_matching_none_of_its_tasks_records_belongs_to_no_task(self):
        """An intact task ID naming polish, but no attempt of polish's is the entry's: a pending acceptance whose
        attempt or source is no review record of polish's, a pending task whose attempt no worker of polish's made."""
        engine, verifying, accepting = in_flight(self)
        greet_source = copy.deepcopy(accepting["review_history"]["greet"][0]["review_source"])
        for ledger, field, value in ((accepting, "pending_acceptance", {"attempt": 2}),
                                     (accepting, "pending_acceptance", {"review_source": greet_source}),
                                     (verifying, "pending_task", {"attempt": 2})):
            with self.subTest(field=field, value=value):
                before = status_summary(ledger)
                damaged = copy.deepcopy(ledger)
                damaged[field].update(value)
                after = status_summary(damaged)
                self.assert_only(before, after, ("tasks", "polish"))
                # ledger_stage shows the pending entry's attempt.
                self.assert_rest(before, after, "ledger_stage")
                self.assertEqual(first_snapshot(self, engine, damaged), {"tasks": {"polish": after["rework"]["tasks"]["polish"]}})

    def test_an_entry_no_task_owns_makes_every_unaccepted_task_unavailable_and_an_owned_one_leaves_the_other_alone(self):
        """Two unaccepted tasks with records (polish rejected, shine in flight) and accepted greet. An entry intact for
        shine leaves polish's record what it is without the entry; one with a damaged task ID could be either's, so
        both are unavailable and greet is unchanged."""
        engine, verifying, accepting = revised_to_shine(self)
        for ledger, field in ((verifying, "pending_task"), (accepting, "pending_acceptance")):
            with self.subTest(field=field):
                before = status_summary(ledger)
                without = copy.deepcopy(ledger)
                without.pop(field)
                self.assertEqual(before["rework"]["tasks"]["polish"], view(without)["tasks"]["polish"])
                damaged = copy.deepcopy(ledger)
                damaged[field]["task_id"] = []
                after = status_summary(damaged)
                self.assert_only(before, after, ("tasks", "polish"), ("tasks", "shine"))
                # ledger_stage and remaining_model_calls read the pending entry's task ID themselves.
                self.assert_rest(before, after, "ledger_stage", "remaining_model_calls")
                self.assertEqual(first_snapshot(self, engine, damaged),
                                 {"tasks": {tid: after["rework"]["tasks"][tid] for tid in ("polish", "shine")}})

    def test_a_pending_entry_kept_with_an_empty_value_belongs_to_no_task(self):
        """The runtime pops a pending entry, never empties it: a key kept with an empty value or one of another type
        is an entry intact for no task, so polish and shine are unavailable and greet is unchanged."""
        engine, verifying, accepting = revised_to_shine(self)
        for ledger, field in ((verifying, "pending_task"), (accepting, "pending_acceptance")):
            before = status_summary(ledger)
            for value in ({}, [], None, ""):
                with self.subTest(field=field, value=value):
                    damaged = copy.deepcopy(ledger)
                    damaged[field] = value
                    after = status_summary(damaged)
                    self.assert_only(before, after, ("tasks", "polish"), ("tasks", "shine"))
                    # ledger_stage and remaining_model_calls read the pending entry themselves.
                    self.assert_rest(before, after, "ledger_stage", "remaining_model_calls")
                    self.assertEqual(first_snapshot(self, engine, damaged),
                                     {"tasks": {tid: after["rework"]["tasks"][tid] for tid in ("polish", "shine")}})

    def test_a_pending_entry_naming_a_task_outside_the_plan_belongs_to_no_task(self):
        """shine left out of the plan, its pending entry and history kept: shine has no record, so the entry is intact
        for no task with one; polish is unavailable and greet is unchanged."""
        engine, verifying, accepting = revised_to_shine(self)
        for ledger, field in ((verifying, "pending_task"), (accepting, "pending_acceptance")):
            with self.subTest(field=field):
                before = status_summary(ledger)
                damaged = copy.deepcopy(ledger)
                damaged["tasks"] = [row for row in damaged["tasks"] if row["id"] != "shine"]
                self.assertEqual(damaged[field]["task_id"], "shine")
                after = status_summary(damaged)
                expected = copy.deepcopy(before)
                del expected["rework"]["tasks"]["shine"]
                self.assert_only(expected, after, ("tasks", "polish"))
                # remaining_model_calls reads the plan itself.
                self.assert_rest(before, after, "remaining_model_calls")
                self.assertEqual(first_snapshot(self, engine, damaged), {"tasks": {"polish": after["rework"]["tasks"]["polish"]}})

    def test_a_damaged_accepted_record_makes_only_its_task_unavailable_and_watch_lists_it(self):
        """greet accepted, polish awaiting acceptance. The key decides that greet is accepted and its record names the
        approval accepted: a record kept empty, of another type, or naming no review record of greet's leaves greet
        unavailable, neither unaccepted nor an approval not accepted; polish is unchanged and watch lists both."""
        engine, _, accepting = in_flight(self)
        before = status_summary(accepting)
        artifact = accepting["accepted"]["greet"]["review_artifact"]
        for value in (None, {}, [], "", {"review_artifact": None}, {"review_artifact": [artifact]},
                      {"review_artifact": artifact + ".wrong"},
                      {"review_artifact": accepting["review_history"]["polish"][0]["artifact"]}):
            with self.subTest(value=value):
                damaged = copy.deepcopy(accepting)
                if isinstance(value, dict) and value:
                    damaged["accepted"]["greet"].update(value)
                else:
                    damaged["accepted"]["greet"] = value
                after = status_summary(damaged)
                self.assert_only(before, after, ("tasks", "greet"))
                self.assert_rest(before, after)
                self.assertEqual(first_snapshot(self, engine, damaged),
                                 {"tasks": {**rework.watch_view(before)["tasks"], "greet": after["rework"]["tasks"]["greet"]}})

    def test_an_accepted_record_naming_no_usable_approval_makes_only_its_task_unavailable(self):
        """Design 3.2's approved condition on accepted[T]: the record it names is an approval the conclusions read as
        one (review_approved and Step.usable). greet rejected once, then approved and accepted: accepted[greet] naming
        the rejection, or its approval made unusable (a validation_error, or invalidated), leaves greet unavailable,
        neither an accepted task with a rejected last attempt nor one with an invalidated one; the rest is unchanged."""
        engine, saved = stopped_run(self)
        before = status_summary(saved)
        rejection = saved["review_history"]["greet"][0]
        self.assertEqual([row["outcome"] for row in before["rework"]["tasks"]["greet"]["attempts"]], ["rejected", "approved"])

        def named_at_the_rejection(run):
            run["accepted"]["greet"].update(review_artifact=rejection["artifact"],
                                            review_source=copy.deepcopy(rejection["review_source"]))

        def unqualified(run):
            run["review_history"]["greet"][1]["validation_error"] = "the original fails the contract"

        def invalidated(run):
            run["review_history"]["greet"][1]["status"] = "invalidated"
        for damage in (named_at_the_rejection, unqualified, invalidated):
            with self.subTest(damage=damage.__name__):
                damaged = copy.deepcopy(saved)
                damage(damaged)
                after = status_summary(damaged)
                self.assert_only(before, after, ("tasks", "greet"))
                self.assert_rest(before, after)

    def test_an_accepted_record_naming_another_usable_approval_is_told_apart_only_by_its_source(self):
        """The accepted limit (design 3.2): greet's fifth attempt's approval is usable as well, so accepted[greet] naming
        it by both its links is not told apart from the record the runtime writes, and the conclusions of the fifth and
        sixth attempts swap. Named by its artifact alone, the source accepted[greet] keeps is the sixth's: unavailable."""
        engine, ledger = awaiting_polish(self)
        before = status_summary(ledger)
        fifth = next(record for record in ledger["review_history"]["greet"] if record["attempt"] == 5)
        both = copy.deepcopy(ledger)
        both["accepted"]["greet"].update(review_artifact=fifth["artifact"], review_source=copy.deepcopy(fifth["review_source"]))
        self.assertEqual([row["outcome"] for row in task(both)["attempts"]], ["rejected"] * 4 + ["approved", "approval_not_accepted"])
        alone = copy.deepcopy(ledger)
        alone["accepted"]["greet"]["review_artifact"] = fifth["artifact"]
        after = status_summary(alone)
        self.assert_only(before, after, ("tasks", "greet"))
        self.assert_rest(before, after)

    def test_a_history_or_size_kept_as_another_type_is_damaged_not_absent(self):
        """A task's review history or a measurement present as something else is no empty history nor an unmeasured
        candidate, and a whole-run history present as something else no absent one: only its item is unavailable."""
        engine, verifying, accepting = in_flight(self)
        for ledger, holder in ((accepting, lambda run: run["review_history"]["polish"][0]),
                               (verifying, lambda run: run["pending_task"])):
            with self.subTest(candidate_size=None, stage="accepting" if ledger is accepting else "verifying"):
                before = status_summary(ledger)
                damaged = copy.deepcopy(ledger)
                holder(damaged)["candidate_size"] = None
                after = status_summary(damaged)
                self.assert_only(before, after, ("tasks", "polish"))
                self.assert_rest(before, after)
                self.assertEqual(first_snapshot(self, engine, damaged), {"tasks": {"polish": after["rework"]["tasks"]["polish"]}})
        # greet rejected once and accepted, the whole run rejected once.
        _, saved = stopped_run(self)
        before = status_summary(saved)
        for field, item, reading in (("review_history", ("tasks", "greet"), ("budget_explanation",)),
                                     ("final_history", ("final",), ())):
            for value in ({}, None, "", 0):
                with self.subTest(field=field, value=value):
                    damaged = copy.deepcopy(saved)
                    if field == "review_history":
                        damaged[field]["greet"] = value
                    else:
                        damaged[field] = value
                    after = status_summary(damaged)
                    self.assert_only(before, after, item)
                    # budget_explanation reads a task's history itself.
                    self.assert_rest(before, after, *reading)

    def test_an_attempt_number_of_another_type_makes_only_its_task_unavailable(self):
        """A boolean compares equal to 1: polish's worker receipt or review record numbering its attempt True."""
        engine, _, accepting = in_flight(self)
        before = status_summary(accepting)
        for field in ("worker_receipt", "review_history"):
            with self.subTest(field=field):
                damaged = copy.deepcopy(accepting)
                holders = {"worker_receipt": next(entry["worker_receipt"] for entry in damaged["dispatches"]
                                                  if entry["role"] == "worker" and entry["task_id"] == "polish"),
                           "review_history": damaged["review_history"]["polish"][0]}
                holders[field]["attempt"] = True
                after = status_summary(damaged)
                self.assert_only(before, after, ("tasks", "polish"))
                self.assert_rest(before, after)
                self.assertEqual(first_snapshot(self, engine, damaged), {"tasks": {"polish": after["rework"]["tasks"]["polish"]}})

    def test_a_candidate_size_missing_a_field_makes_only_its_task_unavailable(self):
        """The only sized record of an unaccepted task: the record is unavailable, and watch keeps its line."""
        engine, _, accepting = in_flight(self)
        before = status_summary(accepting)
        damaged = copy.deepcopy(accepting)
        damaged["review_history"]["polish"][0]["candidate_size"].pop("added_lines")
        after = status_summary(damaged)
        self.assert_only(before, after, ("tasks", "polish"))
        self.assert_rest(before, after)
        self.assertEqual(first_snapshot(self, engine, damaged), {"tasks": {"polish": after["rework"]["tasks"]["polish"]}})

    def test_damaged_shapes_the_status_checks_let_through_mark_only_their_item(self):
        """Damaged shapes status's own checks let through, on this ledger: none of them raises out of status."""
        _, saved = stopped_run(self)
        before = status_summary(saved)
        records = ["x", None, {"attempt": True, "review": "text"}, {"review": {"findings": {"a": 1}}},
                   {"status": ["invalidated"], "review": {"findings": [None, {"severity": "blocking"}]}},
                   {"review": {"findings": [], "finding_dispositions": [None]}},
                   {"review": {"findings": [], "finding_dispositions": {"f1": None}}},
                   {**copy.deepcopy(saved["review_history"]["greet"][0]), "review_source": None}]
        for record in records:
            with self.subTest(record=record):
                damaged = copy.deepcopy(saved)
                damaged["review_history"]["greet"].append(record)
                self.assert_only(before, status_summary(damaged), ("tasks", "greet"))
        for history in ([None, {"status": "rejected", "review_source": "x", "attempt": "2"}],
                        [{"status": "rejected"}, {"status": "rejected"}, "tail"], "tail"):
            with self.subTest(final_history=history):
                self.assert_only(before, status_summary({**copy.deepcopy(saved), "final_history": history}), ("final",))


class OperatorChoiceTests(conflicts.ConflictCase):
    """Design 2's final ruling (interface, design 1): the owner's choice on a review conflict is a conclusion of its
    attempt, sourced to the owner. It is read from the ledger alone: the reference on the approval's dispatch entry,
    and the conflict a rejection leaves, in the same save, on the record it voids."""
    assert_only, assert_rest = DamageTests.assert_only, DamageTests.assert_rest

    def chosen(self, run, source, choice, **fields):
        """The operator_choice of the conflict ``source`` names, after the owner chose ``choice``: the reference its
        approval's dispatch entry holds, whose file records that very choice."""
        reference = dispatch_of(run, source["dispatch_id"])["review_conflict"]
        self.assertEqual(read_json(Path(reference["artifact"]))["choice"], choice)
        return {"choice": choice, "review_dispatch_id": source["dispatch_id"], **reference, **fields}

    def test_a_task_approval_the_owner_rejected_concludes_its_attempt_and_the_next_approval_has_no_choice(self):
        reason = "The task veto stands."
        engine, saved, rejected, run = owner_rejected_task(self, reason)
        source = saved["stop"]["source"]
        self.assertEqual([(row["outcome"], row["operator_choice"]) for row in task(saved)["attempts"]], [("approved", None)])
        # The rejection's own save: the record it voids holds the conflict and the reason, as a whole-run one does.
        chosen = self.chosen(run, source, "reject", conflict_id=source["request_id"], reason=reason)
        self.assertEqual([(row["outcome"], row["operator_choice"]) for row in task(rejected)["attempts"]],
                         [("rejected_by_operator", chosen)])
        record = task(run)
        self.assertEqual([(row["attempt"], row["outcome"]) for row in record["attempts"]],
                         [(1, "rejected_by_operator"), (2, "approved")])
        first, second = record["attempts"]
        self.assertEqual(first["operator_choice"], chosen)
        self.assertEqual(reviewed(first), [source["dispatch_id"]])
        self.assertIsNone(second["operator_choice"])
        self.assertTrue(record["accepted"])
        # No status reader opens the choice file.
        shutil.rmtree(engine.directory / "review-conflicts")
        self.assertEqual(task(run), record)

    def test_an_approval_the_owner_accepted_whose_candidate_changed_before_its_commit_is_invalidated_with_the_acceptance(self):
        """The owner accepted; the process died before the commit and the worktree changed, so a plain resume voided
        the approval (accept_pending). The record is invalidated as a rejected one is, but holds no rejection: the
        attempt concludes invalidated, the owner's choice an acceptance."""
        engine, saved, invalidated, run = accepted_then_changed(self)
        source = saved["stop"]["source"]
        record = next(item for item in run["review_history"]["greet"]
                      if item["review_source"]["dispatch_id"] == source["dispatch_id"])
        self.assertEqual((record["status"], "review_conflict" in record), ("invalidated", False))
        chosen = self.chosen(run, source, "accept")
        for ledger, outcomes in ((invalidated, ["invalidated"]), (run, ["invalidated", "approved"])):
            with self.subTest(accepted="greet" in ledger["accepted"]):
                rows = task(ledger)["attempts"]
                self.assertEqual([row["outcome"] for row in rows], outcomes)
                self.assertEqual([row["operator_choice"] for row in rows], [chosen, None][:len(rows)])

    def test_a_task_approval_the_owner_accepted_is_approved_with_the_choice(self):
        backend = conflicts.scripted(task=[conflicts.blank_evidence])
        engine, saved = self.stopped(backend)
        source = saved["stop"]["source"]
        run = self.engine(backend).resume(saved["id"], accept_review=source["request_id"])
        self.assertEqual(run["status"], "completed")
        record = task(run)
        self.assertTrue(record["accepted"])
        self.assertEqual([(row["outcome"], row["operator_choice"]) for row in record["attempts"]],
                         [("approved", self.chosen(run, source, "accept"))])

    def test_a_whole_run_approval_the_owner_rejected_stays_rejected_with_the_conflict_and_its_reason(self):
        reason = "The whole-run veto stands."
        engine, run, source = owner_rejected_whole_run(self, reason)
        first, *later = view(run)["final"]["attempts"]
        self.assertEqual(first["outcome"], "rejected")
        self.assertEqual(first["operator_choice"],
                         self.chosen(run, source, "reject", conflict_id=source["request_id"], reason=reason))
        self.assertEqual([row["operator_choice"] for row in later], [None] * len(later))
        self.assertEqual([row["operator_choice"] for row in task(run)["attempts"]], [None])
        # The record's own link is read by its type too, every field publish_choice writes and no other, and needs
        # the reference on its entry.
        before = status_summary(run)
        link = run["final_history"][0]["review_conflict"]
        self.assertEqual(set(link), {"conflict_id", "reason", "artifact", "artifact_digest"})
        for value in ({**link, "conflict_id": None}, {**link, "reason": ["text"]},
                      {key: item for key, item in link.items() if key != "artifact"},
                      {**link, "artifact_digest": [link["artifact_digest"]]}, {**link, "choice": "reject"}):
            with self.subTest(link=value):
                damaged = copy.deepcopy(run)
                damaged["final_history"][0]["review_conflict"] = value
                after = status_summary(damaged)
                self.assert_only(before, after, ("final",))
                self.assertEqual(first_snapshot(self, engine, damaged),
                                 {**rework.watch_view(before), "final": after["rework"]["final"]})
        with self.subTest(entry="without its reference"):
            damaged = copy.deepcopy(run)
            del dispatch_of(damaged, source["dispatch_id"])["review_conflict"]
            after = status_summary(damaged)
            self.assert_only(before, after, ("final",))
            self.assert_rest(before, after)

    def test_a_task_rejection_its_entry_does_not_name_or_kept_in_another_shape_makes_only_its_task_unavailable(self):
        """A rejection's two links: the record it voids holds the conflict and its reason, the approval's dispatch
        entry the reference to the choice. A record holding a rejection whose entry has no reference, or a link that
        is not an object of exactly the string fields publish_choice writes (the conflict, the reason and the report's
        reference), leaves only greet unavailable, and watch lists it; the rest is unchanged."""
        engine, saved, _, run = owner_rejected_task(self)
        source = saved["stop"]["source"]
        before = status_summary(run)
        link = copy.deepcopy(next(record["review_conflict"] for record in run["review_history"]["greet"]
                                  if "review_conflict" in record))
        self.assertEqual(set(link), {"conflict_id", "reason", "artifact", "artifact_digest"})
        damages = {"entry without its reference": lambda ledger: dispatch_of(ledger, source["dispatch_id"]).pop("review_conflict")}
        for value in (None, [], link["conflict_id"], {**link, "conflict_id": None}, {**link, "reason": ["text"]},
                      *({key: item for key, item in link.items() if key != field} for field in ("reason", "artifact")),
                      {**link, "artifact_digest": [link["artifact_digest"]]}, {**link, "choice": "reject"}):
            damages[f"link {value!r}"] = lambda ledger, value=value: next(
                record for record in ledger["review_history"]["greet"] if "review_conflict" in record).update(review_conflict=value)
        for name, damage in damages.items():
            with self.subTest(damage=name):
                damaged = copy.deepcopy(run)
                damage(damaged)
                after = status_summary(damaged)
                self.assert_only(before, after, ("tasks", "greet"))
                self.assert_rest(before, after)
                self.assertEqual(first_snapshot(self, engine, damaged),
                                 {**rework.watch_view(before), "tasks": {**rework.watch_view(before)["tasks"],
                                                                         "greet": after["rework"]["tasks"]["greet"]}})

    def test_a_whole_run_approval_the_owner_accepted_is_approved_with_the_choice(self):
        backend = conflicts.scripted(final=[conflicts.blank_evidence])
        engine, saved = self.stopped(backend)
        source = saved["stop"]["source"]
        run = self.engine(backend).resume(saved["id"], accept_review=source["request_id"])
        self.assertEqual(run["status"], "completed")
        self.assertEqual([(row["outcome"], row["operator_choice"]) for row in view(run)["final"]["attempts"]],
                         [("approved", self.chosen(run, source, "accept"))])

    def test_a_damaged_choice_reference_makes_only_its_item_unavailable(self):
        """The task's approval rejected and the whole run's accepted in one run. A reference that is not an object of
        exactly the two string keys the runtime writes (null, a key missing or added, another type) names no choice:
        only the task, or the whole run, whose approval holds it is unavailable, and the rest of status is unchanged."""
        backend = conflicts.scripted(task=[conflicts.blank_evidence], final=[conflicts.blank_evidence], worker=batches.touch)
        engine, saved = self.stopped(backend)
        task_source = saved["stop"]["source"]
        with self.assertRaises(HarnessError):
            self.engine(backend).resume(saved["id"], reject_request=conflicts.reject_file(self, task_source["request_id"]))
        held = state(engine)
        self.assertEqual((conflicts.stop_of(held), held["stop"]["data"]["scope"]), (conflicts.ROW, "final"))
        final_source = held["stop"]["source"]
        run = self.engine(backend).resume(saved["id"], accept_review=final_source["request_id"])
        self.assertEqual(run["status"], "completed")
        before = status_summary(run)
        self.assertEqual(([row["outcome"] for row in before["rework"]["tasks"]["greet"]["attempts"]],
                          [row["outcome"] for row in before["rework"]["final"]["attempts"]]),
                         (["rejected_by_operator", "approved"], ["approved"]))
        for item, source in ((("tasks", "greet"), task_source), (("final",), final_source)):
            reference = dispatch_of(run, source["dispatch_id"])["review_conflict"]
            for value in (None, {"artifact": reference["artifact"]}, {**reference, "artifact_digest": None},
                          {**reference, "choice": "reject"}, [reference], reference["artifact"]):
                with self.subTest(item=item, value=value):
                    damaged = copy.deepcopy(run)
                    dispatch_of(damaged, source["dispatch_id"])["review_conflict"] = value
                    after = status_summary(damaged)
                    self.assert_only(before, after, item)
                    self.assert_rest(before, after)


class TextBoundTests(RepoCase):
    """status RUN cuts a finding's message, location and latest evidence to 600 characters, with a mark; the
    records keep the whole text."""

    def test_status_cuts_and_marks_long_texts_and_the_records_keep_them_whole(self):
        _, saved = stopped_run(self)
        long = copy.deepcopy(saved)
        greet, final = long["review_history"]["greet"], long["final_history"][0]
        greet[0]["review"]["findings"][0].update(location="l" * 700, message="m" * 601)
        [disposition] = greet[1]["review"]["finding_dispositions"].values()
        disposition["evidence"] = ["e" * 700]
        final["review"]["findings"][0].update(location="l" * 601, message="m" * 600)
        shown = view(long)
        [a], [g] = shown["tasks"]["greet"]["findings"], shown["final"]["findings"]
        self.assertEqual((a["location"], a["location_truncated"], a["message"], a["message_truncated"]),
                         ("l" * 600, True, "m" * 600, True))
        self.assertEqual((a["latest"]["evidence"], a["latest"]["evidence_truncated"]), (["e" * 600], True))
        # Exactly 600 characters are shown whole.
        self.assertEqual((g["location"], g["location_truncated"], g["message"]), ("l" * 600, True, "m" * 600))
        self.assertNotIn("message_truncated", g)
        limit = long["config_snapshot"]["runtime"]["max_attempts"]
        records = (rework.task_record(long, "greet", review_progress.fold(greet), limit=limit),
                   rework.final_record(long, review_progress.fold(long["final_history"], whole_run=True)))
        [a], [g] = (record["findings"] for record in records)
        self.assertEqual((a["location"], a["message"], a["latest"]["evidence"], g["location"], g["message"]),
                         ("l" * 700, "m" * 601, ["e" * 700], "l" * 601, "m" * 600))
        self.assertFalse([key for row in (a, a["latest"], g) for key in row if key.endswith("_truncated")])


class WatchTests(RepoCase):
    """Case 15: a review registration that changes the size or the open findings shows in the next snapshot."""

    def test_the_next_snapshot_carries_the_new_latest_size_and_open_blocking(self):
        captured = []

        def change(backend, kwargs, packet, result):
            number = len(calls(backend, kind="review"))
            if kwargs["role"] == "worker":
                # Attempt n appends n lines: every candidate is a line longer than the one before.
                path = Path(kwargs["cwd"]) / "hello.py"
                count = len(calls(backend, role="worker"))
                path.write_text(path.read_text(encoding="utf-8") + "".join(f"# {n}\n" for n in range(count)), encoding="utf-8")
            elif kwargs["kind"] == "review" and number == 1:
                set_review(result, [labelled("a")])
            elif kwargs["kind"] == "review" and number == 2:
                result["finding_dispositions"][finding_key(packet, "a")] = {"status": "open", "evidence": ["still fails"]}
                set_review(result, [labelled("b")])

        def during(backend, kwargs, packet):
            if kwargs["role"] == "worker" and len(calls(backend, role="worker")) > 1:
                captured.append(read_json(Path(kwargs["run_path"])))
        backend = ScriptedBackend(change)
        backend.before_result = during
        engine = self.engine(backend)
        result = engine.start("Implement greet", plan())
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(captured), 2)
        ledgers, path = [captured[1], state(engine)], engine.directory / "state.json"
        write_json(path, captured[0])

        class Watcher:
            backend = "fixture"
            def __init__(self, *args): pass
            def close(self): pass
            def wait(self, seconds):
                write_json(path, ledgers.pop(0))
                return True
        output = io.StringIO()
        with patch("harness.watch_cli.RunWatcher", Watcher):
            self.assertEqual(watch_run(self.repo / ".harness", result["id"], stdout=output), 0)
        rows = [json.loads(line)["rework"] for line in output.getvalue().splitlines()]
        self.assertEqual(len(rows), 3)
        first, second = rows[0]["tasks"]["greet"], rows[1]["tasks"]["greet"]
        self.assertEqual((first["latest_attempt"], first["latest_size"]["attempt"], first["open_blocking"],
                          first["longest_open_streak"]), (2, 1, 1, 0))
        self.assertEqual((second["latest_attempt"], second["latest_size"]["attempt"], second["open_blocking"],
                          second["longest_open_streak"]), (3, 2, 2, 1))
        self.assertEqual(second["latest_size"]["added_lines"], first["latest_size"]["added_lines"] + 1)
        self.assertEqual(second["first_size"], first["latest_size"])
        limit = result["config_snapshot"]["runtime"]["max_attempts"]
        self.assertEqual({key: second[key] for key in ("used", "limit", "remaining")},
                         {"used": 3, "limit": limit, "remaining": limit - 3})
        # Once accepted the task leaves the digest; the snapshot's rework is the status summary's, digested.
        self.assertEqual(rows[2]["tasks"], {})
        self.assertEqual(rows[1], rework.watch_view(status_summary(captured[1])))
        # The whole run's digest appears with its record: none before the whole-run review, one approving attempt after.
        self.assertEqual([row.get("final", "absent") for row in rows],
                         ["absent", "absent", {"attempts": 1, "final_rejections": {"used": 0, "limit": 3, "remaining": 3},
                                               "open_blocking": 0, "waived_blocking": 0}])


class CommanderPacketTests(RepoCase):
    """Case 8: the decide after a rejection carries its current task's rework: the limit the runtime reads now, every
    attempt row in candidates_index once one is not inline, and texts cut only to REWORK_CONTEXT_CHARS; a cut latest
    evidence reads back through the decide's prior_reviews_index."""

    def test_the_decide_reads_the_current_limit_the_left_out_attempts_and_cut_texts(self):
        self.config.data["runtime"]["max_attempts"] = 7
        evidence = ["e" * 3000, "f" * 3000]

        def change(backend, kwargs, packet, result):
            number = len(calls(backend, kind="review"))
            if kwargs["role"] == "worker":
                batches.touch(kwargs, backend)
            elif kwargs["kind"] == "review" and number == 1:
                set_review(result, [labelled("a")])
            elif kwargs["kind"] == "review" and number <= 7:
                result["finding_dispositions"][finding_key(packet, "a")] = {"status": "open", "evidence": evidence}
            elif trigger_kind(kwargs, packet) == "task":
                result["reason"] = f"Decide {len(calls(backend, role='commander'))}: " + "r" * 3980
        backend = recorded(ScriptedBackend(change))
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", plan())
        self.assertEqual(batches.stop_of(state(engine)), ("budget", "task_attempts"))
        # The seventh decide and the worker gates use the task's saved increase.
        run = state(engine)
        run["limit_raises"].append(limits.prepare(run, {"task_attempts.greet": 9}))
        write_json(engine.directory / "state.json", run)
        result = self.engine(backend).resume(run["id"])
        self.assertEqual(result["status"], "completed")
        decides = calls(backend, role="commander")
        views = [call["packet"]["rework"] for call in decides]
        self.assertEqual([view["task_id"] for view in views], ["greet"] * 7)
        self.assertEqual([view["work_attempts"] for view in views],
                         [{"used": n, "limit": 7, "remaining": 7 - n} for n in range(1, 7)] + [{"used": 7, "limit": 9, "remaining": 2}])

        def full(call, limit):
            ledger = call["ledger"]
            return rework.task_record(ledger, "greet", review_progress.fold(ledger["review_history"]["greet"]), limit=limit)
        # Six attempts, the first measured: the six rows are all inline, so the cut reasons publish no index.
        self.assertEqual([len(view["candidates"]) for view in views[:6]], [1, 2, 3, 4, 5, 6])
        self.assertFalse([view for view in views[:6] if {"candidates_index", "findings_index"} & set(view)])
        sixth, whole = views[5], full(decides[5], 7)
        self.assertIs(sixth["details_truncated"], True)
        self.assertLessEqual(chars(sixth), REWORK_CONTEXT_CHARS)
        # Only texts are cut: every identity and number is the record's, and each cut text keeps its source's reference.
        for row, original in zip(sixth["candidates"], whole["attempts"]):
            self.assertEqual(without(row, "decision"), without(original, "decision", "reviews"))
            if original["decision"] is not None:
                self.assertEqual(without(row["decision"], "reason"), without(original["decision"], "reason"))
                self.assertTrue(original["decision"]["reason"].startswith(row["decision"]["reason"]))
        self.assertLess(len(sixth["candidates"][-1]["decision"]["reason"]), len(whole["attempts"][-1]["decision"]["reason"]))
        [a], [original] = sixth["open_findings"], whole["findings"]
        self.assertEqual(without(a, "latest"), without(original, "latest", "judgments"))
        self.assertEqual(without(a["latest"], "evidence"), without(original["latest"], "evidence"))
        cut = "".join(a["latest"]["evidence"])
        self.assertTrue("".join(evidence).startswith(cut) and len(cut) < len("".join(evidence)))
        # The cut evidence reads back whole through the review that judged it, in the packet's prior_reviews_index.
        packet = decides[5]["packet"]
        judged = next(record for record in index_records(packet, packet["prior_reviews_index"])
                      if record["dispatch_id"] == a["latest"]["review_dispatch_id"])
        self.assertEqual(next(row["evidence"] for row in judged["dispositions"]
                              if (row["review_dispatch_id"], row["finding_index"]) == (a["review_dispatch_id"], a["finding_index"])),
                         evidence)
        # Seven attempts: the first measured and the latest five inline, every row in candidates_index.
        seventh, call = views[6], decides[6]
        self.assertEqual([row["attempt"] for row in seventh["candidates"]], [1, 3, 4, 5, 6, 7])
        self.assertEqual(seventh["candidates_index"]["count"], 7)
        self.assertEqual(index_records(call["packet"], seventh["candidates_index"]), full(call, 9)["attempts"])
        reference = call["packet"]["input_evidence_indexes"][seventh["candidates_index"]["input_index"]]
        self.assertIn(reference, dispatch_of(result, call["dispatch_id"])["input_evidence"])

    def decide_after_an_all_open_review(self, findings, evidence):
        """Review 1 reports ``findings``; review 2 keeps every one open with ``evidence``, so the decide after it shows
        each of review 2's dispositions inline; review 3 approves. That decide's call and the completed run."""
        def change(backend, kwargs, packet, result):
            number = len(calls(backend, kind="review"))
            if kwargs["role"] == "worker":
                batches.touch(kwargs, backend)
            elif kwargs["kind"] == "review" and number == 1:
                set_review(result, findings)
            elif kwargs["kind"] == "review" and number == 2:
                for key in list(result["finding_dispositions"]):
                    result["finding_dispositions"][key] = {"status": "open", "evidence": list(evidence)}
        backend = recorded(ScriptedBackend(change))
        result = self.engine(backend).start("Implement greet", plan())
        self.assertEqual(result["status"], "completed")
        second = result["review_history"]["greet"][1]["review_source"]["dispatch_id"]
        call = next(call for call in calls(backend, role="commander")
                    if (call["packet"]["trigger"]["feedback"] or {}).get("review_dispatch_id") == second)
        self.assertEqual(call["packet"]["trigger"]["feedback"]["review"]["disposition_counts"],
                         {"open": len(findings), "resolved": 0, "not_checked": 0})
        return call, result

    def test_a_cut_latest_evidence_reads_back_through_the_index_though_its_disposition_is_inline(self):
        """Review 2's one disposition is inline whole, its evidence (three items within the contract's 4,000 characters
        each) past REWORK_CONTEXT_CHARS: the rework cuts it and the index preserves it."""
        evidence = ["e" * 4000, "f" * 4000, "g" * 2200]
        call, result = self.decide_after_an_all_open_review([labelled("a")], evidence)
        packet = call["packet"]
        [a] = packet["rework"]["open_findings"]
        self.assertIs(packet["rework"]["details_truncated"], True)
        cut = "".join(a["latest"]["evidence"])
        self.assertTrue("".join(evidence).startswith(cut) and len(cut) < len("".join(evidence)))
        # Read as RULES says: the index entry checked by its SHA256, the record of latest.review_dispatch_id, the
        # finding's row; it holds the original's whole evidence.
        judged = next(record for record in index_records(packet, packet["prior_reviews_index"])
                      if record["dispatch_id"] == a["latest"]["review_dispatch_id"])
        [whole] = [row["evidence"] for row in judged["dispositions"]
                   if (row["review_dispatch_id"], row["finding_index"]) == (a["review_dispatch_id"], a["finding_index"])]
        original = read_json(Path(judged["artifact"]))
        self.assertEqual((whole, [value["evidence"] for value in original["finding_dispositions"].values()]),
                         (evidence, [evidence]))
        reference = packet["input_evidence_indexes"][packet["prior_reviews_index"]["input_index"]]
        self.assertIn(reference, dispatch_of(result, call["dispatch_id"])["input_evidence"])

    def test_an_all_open_review_inline_with_uncut_evidence_still_has_an_index(self):
        """Every disposition is inline and the complete dispatched history is still indexed."""
        call, _ = self.decide_after_an_all_open_review([labelled("a")], ["still fails"])
        self.assertNotIn("details_truncated", call["packet"]["rework"])
        packet = call["packet"]
        first, latest = index_records(packet, packet["prior_reviews_index"])
        self.assertNotIn("dispositions", first)
        self.assertEqual([row["evidence"] for row in latest["dispositions"]], [["still fails"]])

    def test_cut_messages_keep_full_dispositions_in_the_review_index(self):
        """Ten findings, all inline, with messages and locations at their contract limits and evidence of 150
        characters: their texts pass REWORK_CONTEXT_CHARS, so the rework cuts the messages and keeps the evidence
        whole."""
        evidence = ["Still fails: ".ljust(150, "e")]
        findings = [labelled(f"m{index}", message=f"Message {index}: ".ljust(500, "m"),
                             location=f"hello.py:{index} ".ljust(300, "l")) for index in range(10)]
        call, _ = self.decide_after_an_all_open_review(findings, evidence)
        shown = call["packet"]["rework"]
        self.assertIs(shown["details_truncated"], True)
        self.assertLessEqual(chars(shown), REWORK_CONTEXT_CHARS)
        self.assertEqual(len(shown["open_findings"]), 10)
        self.assertTrue(all(0 < len(row["message"]) < 500 for row in shown["open_findings"]))
        self.assertEqual([row["latest"]["evidence"] for row in shown["open_findings"]], [evidence] * 10)
        self.assertTrue({"candidates_index", "findings_index"}.isdisjoint(shown))
        packet = call["packet"]
        first, latest = index_records(packet, packet["prior_reviews_index"])
        self.assertNotIn("dispositions", first)
        self.assertEqual([row["evidence"] for row in latest["dispositions"]], [evidence] * 10)


class WorkerAndReviewPacketTests(RepoCase):
    """Case 9: a worker's rework is the size alone, compared on one base_commit only; a review's packet, a task's
    or the whole run's, has no rework, and no packet has a candidate_size."""

    def test_a_worker_gets_the_first_and_latest_candidate_on_its_base_and_no_review_gets_rework(self):
        def change(backend, kwargs, packet, result):
            number = len(calls(backend, kind="review"))
            if kwargs["role"] == "worker":
                batches.touch(kwargs, backend)
            elif kwargs["kind"] == "review" and number == 1:
                set_review(result, [labelled("a")])
            elif kwargs["kind"] == "review" and number == 2:
                result["finding_dispositions"][finding_key(packet, "a")] = {"status": "open", "evidence": ["still fails"]}
        backend = ScriptedBackend(change)
        result = self.engine(backend).start("Implement greet", plan())
        self.assertEqual(result["status"], "completed")
        workers = calls(backend, role="worker")
        first, second = (record["candidate_size"] for record in result["review_history"]["greet"][:2])
        self.assertEqual(first["base_commit"], second["base_commit"])
        self.assertNotIn("rework", workers[0]["packet"])
        self.assertEqual(workers[1]["packet"]["rework"], {"size": None})
        self.assertEqual(workers[2]["packet"]["rework"], {"size": {
            "base_commit": first["base_commit"],
            "first": {"attempt": 1, "added_lines": first["added_lines"], "deleted_lines": first["deleted_lines"]},
            "latest": {"attempt": 2, "added_lines": second["added_lines"], "deleted_lines": second["deleted_lines"]}}})
        reviews = calls(backend, role="reviewer")
        self.assertEqual({call["kind"] for call in reviews}, {"review", "final_review"})
        for call in reviews:
            self.assertTrue({"rework", "finding_progress"}.isdisjoint(call["packet"]), call["kind"])
        self.assertFalse([call["kind"] for call in [*reviews, *workers] if holds(call["packet"], "candidate_size")])

    def test_a_base_moved_by_another_tasks_acceptance_is_never_compared(self):
        """greet's first candidate is rejected and the decide adds prep before it; prep is accepted, so greet's
        next candidates start from another base_commit and the first is never compared with them."""
        def change(backend, kwargs, packet, result):
            greet = len(calls(backend, kind="review", task_id="greet"))
            if kwargs["role"] == "worker":
                batches.touch(kwargs, backend)
            elif kwargs["kind"] == "review" and backend.calls[-1]["task_id"] == "greet" and greet <= 2:
                set_review(result, [labelled(f"g{greet}")])
            elif trigger_kind(kwargs, packet) == "task" and len(calls(backend, role="commander")) == 1:
                original = packet["original_tasks"][0]
                revised(result, packet, "Add a prerequisite", new_tasks=[{**copy.deepcopy(original), "id": "prep"}],
                        selected="prep", updates=[update(original, deps=["prep"])])
        backend = ScriptedBackend(change)
        result = self.engine(backend).start("Implement greet", plan())
        self.assertEqual(result["status"], "completed")
        bases = [record["candidate_size"]["base_commit"] for record in result["review_history"]["greet"]]
        self.assertEqual(len(bases), 3)
        self.assertNotEqual(bases[0], bases[1])
        self.assertEqual(bases[1], bases[2])
        self.assertEqual([call["packet"].get("rework") for call in calls(backend, role="worker", task_id="greet")],
                         [None, {"size": None}, {"size": None}])


class CommanderPacketEvidenceTests(RepoCase):
    """Case 4 for the decide: its rework comes from the Fold its own history check returned, so damaged review
    evidence stops the build as evidence/runtime_integrity, never as a rework marked unavailable, before any rework
    or review-key index is written and before any model is called."""

    def stopped_before_the_third_decide(self):
        """Review 1 reports a and b; reviews 2 and 3 keep b open (a resolved); the run dies right after review 3 is
        registered, before the decide's packet is built."""
        def change(backend, kwargs, packet, result):
            number = len(calls(backend, kind="review"))
            if kwargs["role"] == "worker":
                batches.touch(kwargs, backend)
            elif kwargs["kind"] == "review" and number == 1:
                set_review(result, [labelled("a"), labelled("b")])
            elif kwargs["kind"] == "review" and number in (2, 3):
                result["finding_dispositions"][finding_key(packet, "b")] = {"status": "open", "evidence": ["still fails"]}
        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        crash, fired = crash_after_save(engine, lambda run: len(run["review_history"].get("greet", [])) == 3)
        with crash, self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", plan())
        self.assertTrue(fired["fired"])
        return backend, engine

    def indexes(self, engine):
        return {path.name: path.read_bytes() for path in (engine.directory / "input-indexes").iterdir()}

    def resumed(self, backend, engine):
        """Resume once: the roles whose packet builds began (and "raised" where one stopped) and the error, if any."""
        built, build = [], packets.PacketBuilder.runtime_packet

        def building(service, packet, *, role, kind, task_id):
            built.append(role)
            try:
                return build(service, packet, role=role, kind=kind, task_id=task_id)
            except HarnessError:
                built.append("raised")
                raise
        with patch.object(packets.PacketBuilder, "runtime_packet", building):
            try:
                self.engine(backend).resume(engine.run["id"])
            except HarnessError as error:
                return built, error
        return built, None

    def damaged(self, engine, *, original):
        """Rebind review 2's saved mapping copy and, with ``original``, change its returned original too."""
        saved = state(engine)
        record = saved["review_history"]["greet"][1]
        record["required_findings"][0]["label"] = "rebound"
        write_json(engine.directory / "state.json", saved)
        if original:
            artifact = Path(record["review_source"]["artifact"])
            returned = read_json(artifact)
            returned["summary"] += " (edited)"
            write_json(artifact, returned)

    def test_an_intact_history_gives_the_decide_a_rework_with_a_new_index(self):
        """The control: the same resume builds the decide first, and its rework publishes a findings_index no
        earlier packet wrote (a is resolved, so not inline)."""
        backend, engine = self.stopped_before_the_third_decide()
        before, count = self.indexes(engine), len(backend.calls)
        built, error = self.resumed(backend, engine)
        self.assertIsNone(error)
        self.assertEqual(built[0], "commander")
        packet = backend.calls[count]["packet"]
        self.assertEqual([(row["label"], row["status"]) for row in packet["rework"]["open_findings"]], [("b", "open")])
        reference = packet["rework"]["findings_index"]
        self.assertEqual([row["label"] for row in index_records(packet, reference)], ["a", "b"])
        self.assertNotIn(reference["input_index"] + ".json", before)
        self.assertIn(reference["input_index"] + ".json", self.indexes(engine))

    def test_a_changed_original_or_copy_stops_the_decide_before_any_index_or_call(self):
        for original in (True, False):
            with self.subTest(original=original):
                if not original:
                    self.setUp()
                backend, engine = self.stopped_before_the_third_decide()
                self.damaged(engine, original=original)
                before, count = self.indexes(engine), len(backend.calls)
                built, error = self.resumed(backend, engine)
                self.assertEqual((error.stop["kind"], error.stop["reason"]), ("evidence", "runtime_integrity"))
                self.assertEqual(batches.stop_of(state(engine)), ("evidence", "runtime_integrity"))
                self.assertEqual(built, ["commander", "raised"])
                self.assertEqual(len(backend.calls), count)
                self.assertEqual(self.indexes(engine), before)


if __name__ == "__main__":
    unittest.main()
