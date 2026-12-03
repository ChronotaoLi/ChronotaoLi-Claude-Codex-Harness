"""The release gate (design 1, 3.2; cases 21-26): an unqualified review's recognisable veto, unresolved on its
candidate, holds that candidate's qualified approval from committing the task or completing the run; the run stops
at review_conflict/unresolved_veto until the operator accepts the approval or rejects it with a reason."""
import contextlib
import hashlib
import json
import os
import sys
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from harness import review_conflicts, review_progress, stops
from harness.adapters import UndecodableOutput
from harness.finalization import FINAL_RECEIPT, FinalAcceptance
from harness.planning import DECIDE_KEY
from harness.receipts import ResultReceipts
from harness.recovery import run_files, snapshot_digest
from harness.contracts import review_approved
from harness.review_progress import frozen_judgment
from harness.util import HarnessError, json_bytes, read_json, write_json
from test_final_attempt_switch import after_first_approval, at_leave_write, before_judgment, interrupted_cut
from test_harness import RepoCase, after_save, cli_notice, crash_after_save, decide_bound, run_cli
import test_review_batches as batches   # by module: a TestCase imported by name is collected again here
from test_runtime_changes import ScriptedBackend, decided, finding, finding_key, revised, set_review, trigger_kind

ROW = ("review_conflict", "unresolved_veto")
TASK_KEY = "reviewer:review:greet"
UNDECODABLE = object()


# ---- unqualified outputs, each built from a defect the review contract judges ----
def two_blocking(first=(), second=()):
    """Two blocking findings with statements, from the shared defaults; ``first`` and ``second`` replace fields of each."""
    def change(result, packet):
        set_review(result, [finding(id="first-defect", **dict(first)),
                            finding(id="second-defect", message="The greeting drops the name", **dict(second))])
    return change


# Only the second finding lacks its evidence.
blank_evidence = two_blocking(second={"evidence": []})
# An excerpt of greet's description (examples/plan.json), and the same words with their punctuation mis-copied.
TASK_QUOTE, MISCOPIED = "返回 Hello, {name}!", "返回 Hello, {name}."


def quoted(second):
    """Both findings quote the reviewed task, the first exactly, the second as ``second``."""
    return two_blocking(*({"basis": {"kind": "task", "ref": "greet", "quote": quote}} for quote in (TASK_QUOTE, second)))


def missing_summary(result, packet):
    """A qualified blocking finding in an output without its summary: the core structure fails."""
    set_review(result, [{**finding(), "id": "no-summary"}])
    del result["summary"]


def extra_field(result, packet):
    """An invalid output without any veto: a field the contract does not have."""
    result["verdict"] = "approve"


def qualified_rejection(label):
    def change(result, packet):
        set_review(result, [{**finding(), "id": label}])
    return change


def open_incomplete(label):
    """``open`` on the frozen key of ``label`` while another frozen key has no disposition (structure fails)."""
    def change(result, packet):
        keys = [row["key"] for row in packet["required_findings"]]
        result["finding_dispositions"] = {finding_key(packet, label): {"status": "open", "evidence": ["still wrong"]}}
        assert len(keys) > 1, keys
    return change


def scripted(task=(), final=(), worker=None, decide=None):
    """Task review n (1-based) applies task[n-1], whole-run review n final[n-1]; others approve. ``UNDECODABLE``
    makes that call's provider output undecodable. ``worker(kwargs, backend)`` runs after each worker call."""
    def change(backend, kwargs, packet, result):
        if kwargs["role"] == "worker" and worker is not None:
            worker(kwargs, backend)
        elif kwargs["role"] == "commander" and decide is not None:
            decide(backend, kwargs, packet, result)
        elif kwargs["kind"] in ("review", "final_review"):
            steps = task if kwargs["kind"] == "review" else final
            number = len(batches.calls(backend, kind=kwargs["kind"]))
            step = steps[number - 1] if number <= len(steps) else None
            if step is not None:
                step(result, packet)

    class Backend(ScriptedBackend):
        def invoke(self, **kwargs):
            steps = task if kwargs["kind"] == "review" else final if kwargs["kind"] == "final_review" else ()
            number = len(batches.calls(self, kind=kwargs["kind"])) + 1
            if kwargs["role"] == "reviewer" and number <= len(steps) and steps[number - 1] is UNDECODABLE:
                self.calls.append({"role": "reviewer", "kind": kwargs["kind"], "packet": {}})
                path = kwargs["job"] / "response.json"
                path.write_text('{"summary": "approve", "summary": "request changes"}')
                raise UndecodableOutput(path, path.read_bytes(), "duplicate key")
            return super().invoke(**kwargs)
    return Backend(change)


def reviewers(run, kind="review"):
    return [entry for entry in run["dispatches"] if entry.get("role") == "reviewer" and entry.get("kind") == kind
            and entry.get("invoked")]


def stop_of(saved):
    return (saved["stop"]["kind"], saved["stop"]["reason"]) if saved.get("stop") else None


def report_of(saved):
    return read_json(Path(saved["stop"]["source"]["artifact"]))


def mode(engine, value):
    """Change the candidate without changing its content: the snapshot records the file mode."""
    os.chmod(engine.worktree / "hello.py", value)


def reject_file(case, request_id, reason="The reviewer's second point stands; repair the name handling."):
    path = Path(case.temp.name) / f"reject-{hashlib.sha256(reason.encode()).hexdigest()[:8]}.json"
    path.write_text(json.dumps({"request_id": request_id, "reason": reason}), encoding="utf-8")
    return path


def choices(engine):
    folder = engine.directory / "review-conflicts" / "choices"
    return sorted(path.name for path in folder.iterdir()) if folder.exists() else []


def accept_and_die(case, backend, engine, saved):
    """Accept the conflict ``saved`` stops at; the process dies right after the scheduling's first save, before the
    release gate replays the acceptance. Returns that ledger: running, no stop, the one choice file written."""
    approval = saved["stop"]["source"]["dispatch_id"]
    resumed = case.engine(backend)
    window, state = crash_after_save(resumed, lambda run: run["status"] == "running" and "review_conflict" in next(
        d for d in run["dispatches"] if d["id"] == approval))
    with window, case.assertRaises(KeyboardInterrupt):
        resumed.resume(saved["id"], accept_review=saved["stop"]["source"]["request_id"])
    middle = batches.state(engine)
    case.assertEqual((state["fired"], stop_of(middle), len(choices(engine))), (True, None, 1))
    return middle


def answer_file(case, request):
    path = Path(case.temp.name) / f"answer-{request['id'][-8:]}.json"
    write_json(path, {"schema_version": 1, "request_id": request["id"], "task_id": request["task_id"],
                      "decision": "continue", "summary": "Ship candidate A."})
    return path


def accept_conflict(case, backend, engine, vetoes):
    """The run stopped at a review conflict whose vetoes are the dispatches ``vetoes``: accept it, return the resumed run.

    For tests of an unqualified veto's redo written before the release gate: the redo's approval is held for the operator.
    """
    saved = batches.state(engine)
    case.assertEqual((stop_of(saved), saved["stop"]["data"]["vetoes"]), (ROW, list(vetoes)))
    return case.engine(backend).resume(saved["id"], accept_review=saved["stop"]["source"]["request_id"])


class ConflictCase(RepoCase):
    def setUp(self):
        super().setUp()
        self.config.data["runtime"].update(max_attempts=10)

    def stopped(self, backend, *, run=None):
        """Start (or resume ``run``) until the run stops at a review conflict; the saved ledger."""
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as raised:
            engine.start("Implement greet", batches.plan()) if run is None else engine.resume(run)
        self.assertEqual((stops.of(raised.exception)["kind"], stops.of(raised.exception)["reason"]), ROW)
        saved = batches.state(engine)
        self.assertEqual(stop_of(saved), ROW)
        return engine, saved

    def resumed_stop(self, backend, engine, **options):
        with self.assertRaises(HarnessError) as raised:
            self.engine(backend).resume(engine.run["id"], **options)
        return stops.of(raised.exception), batches.state(engine)


class TaskConflictTests(ConflictCase):
    def test_an_unresolved_veto_holds_the_approval_and_resume_reports_the_same_conflict(self):
        """Case 21: the first review is unqualified with two blocking findings (the second without evidence), its
        redo approves: the run stops with the approval waiting; the report gives both findings as written, the
        judgment's error and a null answer for each; a plain resume reports the same stop and identity and calls no
        model."""
        self.assert_reported(scripted(task=[blank_evidence]))

    def test_a_veto_whose_second_quotation_alone_is_miscopied_holds_the_approval(self):
        """Case 21 as the design writes it: of the first review's two blocking findings only the second's quotation
        is not in the task, its redo approves: the same stop, report and resume, the error that quotation's alone.
        Quoted right, the same review is a qualified rejection: the run reworks and completes without a conflict."""
        engine, saved, veto, original = self.assert_reported(scripted(task=[quoted(MISCOPIED)]))
        corrected = deepcopy(original)
        corrected["findings"][1]["basis"]["quote"] = TASK_QUOTE
        files = run_files(engine.context)
        self.assertEqual([frozen_judgment(saved, veto["id"], value, files=files).state for value in (original, corrected)],
                         ["invalid", "valid"])
        self.setUp()
        run = self.engine(scripted(task=[quoted(TASK_QUOTE)])).start("Implement greet", batches.plan())
        self.assertEqual(run["status"], "completed")
        rejection, approval = reviewers(run)
        self.assertEqual((rejection["status"], "retry_of" in approval), ("completed", False))
        self.assertEqual([record["review_source"]["dispatch_id"] for record in run["review_history"]["greet"]],
                         [rejection["id"], approval["id"]])
        self.assertFalse((Path(run["worktree"]).parents[1] / "runs" / run["id"] / "review-conflicts").exists())

    def assert_reported(self, backend):
        """Case 21's facts for the first review's unqualified veto of two blocking findings and its redo's approval;
        the engine, the stopped ledger, the veto's dispatch and its original."""
        engine, saved = self.stopped(backend)
        veto, approval = reviewers(saved)
        self.assertEqual((veto["status"], approval["retry_of"]), ("invalid", veto["id"]))
        self.assertEqual(saved["pending_acceptance"]["review_source"]["dispatch_id"], approval["id"])
        self.assertNotIn("greet", saved["accepted"])
        stop = saved["stop"]
        self.assertTrue(stop["source"]["request_id"].startswith("conflict_"))
        self.assertEqual({key: stop["source"][key] for key in ("task_id", "dispatch_id")},
                         {"task_id": "greet", "dispatch_id": approval["id"]})
        self.assertEqual({key: stop["data"][key] for key in ("scope", "outcome", "vetoes")},
                         {"scope": "task", "outcome": "commit_task", "vetoes": [veto["id"]]})
        # The accept exit carries the identity itself.
        self.assertIn(f"resume {saved['id']} --accept-review {stop['source']['request_id']}",
                      stops.project_ledger(saved)["exits"])
        report = report_of(saved)
        original = read_json(Path(veto["invalid_output"]["artifact"]))
        judgment = frozen_judgment(saved, veto["id"], original, files=run_files(engine.context))
        self.assertEqual(report["conflict_id"], stop["source"]["request_id"])
        self.assertEqual((report["outcome"], report["approval"]["dispatch_id"]), ("commit_task", approval["id"]))
        self.assertEqual(len(report["vetoes"]), 1)
        listed = report["vetoes"][0]
        self.assertEqual((listed["dispatch_id"], listed["error"], listed["open"]), (veto["id"], str(judgment.error), []))
        self.assertEqual([item["finding"] for item in listed["blocking"]], original["findings"])
        self.assertEqual([item["approval_disposition"] for item in listed["blocking"]], [None, None])
        self.assertEqual(hashlib.sha256(Path(stop["source"]["artifact"]).read_bytes()).hexdigest(),
                         stop["source"]["artifact_digest"])
        calls, report_bytes = len(backend.calls), Path(stop["source"]["artifact"]).read_bytes()
        again, after = self.resumed_stop(backend, engine)
        self.assertEqual(((again["kind"], again["reason"]), again["source"]), (ROW, stop["source"]))
        self.assertEqual(after["pending_acceptance"], saved["pending_acceptance"])
        self.assertEqual(len(backend.calls), calls)
        self.assertEqual(Path(stop["source"]["artifact"]).read_bytes(), report_bytes)
        return engine, saved, veto, original

    def test_a_veto_survives_an_undecodable_redo_and_the_new_request_after_redo_exhausted(self):
        """Case 21: the redo of an unqualified veto is undecodable (redo_exhausted); the new request of a plain
        resume approves: the run stops at the same kind of conflict, the undecodable output resolving nothing."""
        backend = scripted(task=[blank_evidence, UNDECODABLE])
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as raised:
            engine.start("Implement greet", batches.plan())
        self.assertEqual(stops.of(raised.exception)["reason"], "redo_exhausted")
        veto, undecodable = reviewers(batches.state(engine))
        self.assertEqual((undecodable["status"], undecodable["retry_of"]), ("invalid", veto["id"]))
        engine, saved = self.stopped(backend, run=engine.run["id"])
        approval = reviewers(saved)[-1]
        self.assertNotIn("retry_of", approval)  # a new request, not a redo
        self.assertEqual((saved["stop"]["data"]["vetoes"], saved["stop"]["source"]["dispatch_id"]), ([veto["id"]], approval["id"]))

    def test_a_veto_is_recognised_apart_from_the_rest_of_its_contract(self):
        """Suggestion 2: recognising a veto needs no other field to pass (a blocking finding without the summary),
        and is separate from judging (open on a frozen key beside a missing disposition); an invalid output without
        any veto holds nothing."""
        with self.subTest(case="blocking without summary"):
            engine, saved = self.stopped(scripted(task=[missing_summary]))
            veto = reviewers(saved)[0]
            listed = report_of(saved)["vetoes"]
            self.assertEqual([item["dispatch_id"] for item in listed], [veto["id"]])
            self.assertEqual([item["finding"]["id"] for item in listed[0]["blocking"]], ["no-summary"])
        with self.subTest(case="open beside a missing disposition"):
            self.setUp()
            two = lambda result, packet: set_review(result, [{**finding(), "id": "a"}, {**finding(), "id": "b"}])
            engine, saved = self.stopped(scripted(task=[two, open_incomplete("a")], worker=batches.touch))
            first, veto, approval = reviewers(saved)
            listed = report_of(saved)["vetoes"]
            self.assertEqual(([item["dispatch_id"] for item in listed], listed[0]["blocking"]), ([veto["id"]], []))
            row = listed[0]["open"][0]
            self.assertEqual((row["review_dispatch_id"], row["finding_index"], row["label"], row["finding"]["id"]),
                             (first["id"], 0, "a", "a"))
            self.assertEqual(row["disposition"]["status"], "open")
            # The approval answered that very finding: its disposition is shown, keyed by identity.
            self.assertEqual(row["approval_disposition"]["status"], "resolved")
        with self.subTest(case="no veto"):
            self.setUp()
            run = self.engine(scripted(task=[extra_field])).start("Implement greet", batches.plan())
            self.assertEqual(run["status"], "completed")
            self.assertEqual(reviewers(run)[0]["status"], "invalid")
            self.assertFalse((self.engine().context.state / "runs" / run["id"] / "review-conflicts").exists())

    def test_the_report_answers_each_item_from_the_conflicts_own_approval(self):
        """Design 3.2, across batches: an item's answer is the disposition of the approval the conflict binds, from
        its frozen request alone. The first batch's unqualified veto opens a finding its redo then resolves; the last
        batch's approval, whose request does not hold that finding, answers it with null."""
        three = lambda result, packet: set_review(result, [{**finding(), "id": label} for label in "abc"])
        with patch.object(review_progress, "BATCH_LIMIT", 2):
            engine, saved = self.stopped(scripted(task=[three, open_incomplete("a")], worker=batches.touch))
        first, veto, redo, approval = reviewers(saved)
        self.assertEqual((redo["retry_of"], saved["stop"]["source"]["dispatch_id"], saved["stop"]["data"]["vetoes"]),
                         (veto["id"], approval["id"], [veto["id"]]))
        batch = next(r for r in saved["review_history"]["greet"] if r["review_source"]["dispatch_id"] == redo["id"])
        self.assertEqual(([row["label"] for row in batch["required_findings"]], review_approved(batch["review"])),
                         (["a", "b"], True))
        report = report_of(saved)
        self.assertEqual([row["label"] for row in report["approval"]["dispositions"]], ["c"])
        listed = report["vetoes"][0]
        self.assertEqual((listed["blocking"], [(row["label"], row["approval_disposition"]) for row in listed["open"]]),
                         ([], [("a", None)]))

    def test_an_accepted_conflict_commits_and_its_intent_recovers(self):
        """Case 22: accepting writes only the choice; the acceptance gates run and commit. An interruption after the
        acceptance intent is written recovers by a plain resume, which commits once."""
        backend = scripted(task=[blank_evidence])
        engine, saved = self.stopped(backend)
        ident, approval = saved["stop"]["source"]["request_id"], saved["stop"]["source"]["dispatch_id"]
        resumed = self.engine(backend)
        window, state = crash_after_save(resumed, lambda run: "intent" in run.get("pending_acceptance", {}))
        with window, self.assertRaises(KeyboardInterrupt):
            resumed.resume(saved["id"], accept_review=ident)
        self.assertTrue(state["fired"])
        middle = batches.state(engine)
        reference = next(d for d in middle["dispatches"] if d["id"] == approval)["review_conflict"]
        choice = read_json(Path(reference["artifact"]))
        self.assertEqual({key: choice[key] for key in ("run_id", "conflict_id", "choice", "reason")},
                         {"run_id": saved["id"], "conflict_id": ident, "choice": "accept", "reason": None})
        self.assertEqual(choice["report"], {key: saved["stop"]["source"][key] for key in ("artifact", "artifact_digest")})
        calls = len(backend.calls)
        run = self.engine(backend).resume(saved["id"])
        self.assertEqual(run["status"], "completed")
        self.assertEqual(run["accepted"]["greet"]["review_source"]["dispatch_id"], approval)
        self.assertEqual(len(batches.calls(backend, kind="review")), 2)
        self.assertEqual([call["kind"] for call in backend.calls[calls:]], ["final_review"])

    def test_a_rejected_approval_returns_to_the_commander_with_the_reason(self):
        """Case 22: rejecting voids the approval in one save: the pending acceptance ends, its record is invalidated
        and keeps the link the commander receives, and the next decide carries the operator's reason, after which an
        implement needs its own reason. The next worker and review read the voided record from latest_prior_review without
        it: the reason is the commander's."""
        backend = scripted(task=[blank_evidence], worker=batches.touch)
        engine, saved = self.stopped(backend)
        ident, approval = saved["stop"]["source"]["request_id"], saved["stop"]["source"]["dispatch_id"]
        reason = "The second finding stands: the greeting must keep the name."
        run = self.engine(backend).resume(saved["id"], reject_request=reject_file(self, ident, reason))
        self.assertEqual(run["status"], "completed")
        record = next(r for r in run["review_history"]["greet"] if r["review_source"]["dispatch_id"] == approval)
        self.assertEqual(record["status"], "invalidated")
        self.assertNotEqual(run["accepted"]["greet"]["review_source"]["dispatch_id"], approval)
        decide = [call for call in backend.calls if call["role"] == "commander"][-1]
        link = decide["packet"]["trigger"]["feedback"]["review_conflict"]
        self.assertEqual((link["conflict_id"], link["reason"]), (ident, reason))
        self.assertEqual({key: link[key] for key in ("artifact", "artifact_digest")},
                         {key: saved["stop"]["source"][key] for key in ("artifact", "artifact_digest")})
        self.assertEqual(record["review_conflict"], link)
        (worker,), (review,) = batches.calls(backend, role="worker")[1:], batches.calls(backend, kind="review")[2:]
        for call in (worker, review):
            with self.subTest(role=call["role"]):
                kept = call["packet"]["latest_prior_review"]
                self.assertEqual((kept["review_source"]["dispatch_id"], kept["status"]), (approval, "invalidated"))
                self.assertNotIn("review_conflict", kept)
        # The link the rework record follows: the record's source dispatch holds the saved choice.
        choice = review_conflicts.recorded_choice(self.loaded(run).context, record["review_source"]["dispatch_id"])
        self.assertEqual((choice["choice"], choice["reason"], choice["conflict_id"]), ("reject", reason, ident))
        # The commander's own rule: an implement after this rejection without a reason is invalid.
        checker = self.loaded(run).services.planning
        implement = {"action": "implement", "selected_task": "greet", "instruction": "Repair the name handling.",
                     "reason": "", "new_tasks": [], "updates": []}
        with self.assertRaises(HarnessError):
            checker.check_decision(implement, decide["packet"])
        checker.check_decision({**implement, "reason": "The rejected approval missed the name."}, decide["packet"])

    def loaded(self, run):
        engine = self.engine()
        engine.load_run(run["id"])
        return engine

    def test_a_rejection_interrupted_before_or_after_its_save(self):
        """Case 22: the choice file written and the ledger not saved: resume reports the same conflict, and the
        rejection again adopts the same bytes. Saved and then interrupted: the reference, the record's status and
        link, the pending acceptance's end and the feedback are one save; resume loads that ledger, derives the
        commander's decide and the rejected approval is never released."""
        backend = scripted(task=[blank_evidence], worker=batches.touch)
        engine, saved = self.stopped(backend)
        ident, approval = saved["stop"]["source"]["request_id"], saved["stop"]["source"]["dispatch_id"]
        path = reject_file(self, ident)
        max_calls = saved["config_snapshot"]["runtime"]["max_agent_dispatches"]
        options = self.raise_resume_limits({"max_agent_dispatches": max_calls + 1})
        original = review_conflicts._publish_file

        def dying(context, parts, target, value, label):
            original(context, parts, target, value, label)
            if parts[1] == "choices":
                raise KeyboardInterrupt
        with patch.object(review_conflicts, "_publish_file", side_effect=dying), self.assertRaises(KeyboardInterrupt):
            self.engine(backend).resume(saved["id"], reject_request=path, **options)
        written = choices(engine)
        self.assertEqual(len(written), 1)
        middle = batches.state(engine)
        self.assertEqual(middle["pending_acceptance"], saved["pending_acceptance"])
        self.assertNotIn("review_conflict", next(d for d in middle["dispatches"] if d["id"] == approval))
        self.assertEqual(middle["review_history"], saved["review_history"])
        self.assertEqual(middle["limit_raises"], [])
        again, _ = self.resumed_stop(backend, engine)
        self.assertEqual(((again["kind"], again["reason"]), again["source"]["request_id"]), (ROW, ident))
        resumed = self.engine(backend)
        window, state = crash_after_save(resumed, lambda run: "review_conflict" in next(
            d for d in run["dispatches"] if d["id"] == approval))
        calls = len(backend.calls)
        with window, self.assertRaises(KeyboardInterrupt):
            resumed.resume(saved["id"], reject_request=path, **options)
        self.assertEqual((state["fired"], choices(engine), len(backend.calls)), (True, written, calls))
        after = batches.state(engine)
        self.assertNotIn("pending_acceptance", after)
        self.assertEqual(after["config_snapshot"], saved["config_snapshot"])
        self.assertEqual(after["limit_raises"], [{"sequence": 1, "dispatch_count": len(saved["dispatches"]),
                            "changes": [{"key": "max_agent_dispatches", "old": max_calls, "new": max_calls + 1}]}])
        self.assertEqual(after["feedback"]["review_conflict"]["conflict_id"], ident)
        record = next(r for r in after["review_history"]["greet"] if r["review_source"]["dispatch_id"] == approval)
        self.assertEqual((record["status"], record["review_conflict"]), ("invalidated", after["feedback"]["review_conflict"]))
        self.loaded(after)
        run = self.engine(backend).resume(saved["id"])
        self.assertEqual(run["status"], "completed")
        self.assertEqual(run["limit_raises"], after["limit_raises"])
        self.assertEqual(backend.calls[calls]["role"], "commander")
        self.assertNotEqual(run["accepted"]["greet"]["review_source"]["dispatch_id"], approval)

    def test_an_unqualified_veto_then_a_qualified_one_reworks_without_a_stop(self):
        """Case 23: the qualified rejection that follows resolves the unqualified veto; the worker reworks only the
        qualified finding and rebuilds the very candidate both reviewed, so the approval there commits without a
        conflict only because that rejection resolved the veto."""
        backend = scripted(task=[blank_evidence, qualified_rejection("real")])
        run = self.engine(backend).start("Implement greet", batches.plan())
        self.assertEqual(run["status"], "completed")
        veto, rejection, approval = reviewers(run)
        self.assertEqual((veto["status"], rejection["retry_of"]), ("invalid", veto["id"]))
        self.assertEqual({entry["snapshot_digest"] for entry in (veto, rejection, approval)}, {approval["snapshot_digest"]})
        self.assertEqual(run["accepted"]["greet"]["review_source"]["dispatch_id"], approval["id"])
        worker = batches.calls(backend, role="worker")[1]
        self.assertEqual([row["label"] for row in worker["packet"]["required_findings"]], ["real"])
        self.assertFalse((Path(run["worktree"]).parents[1] / "runs" / run["id"] / "review-conflicts").exists())


def restore(value):
    """A worker that leaves hello.py in mode ``value``: the candidate it rebuilds is the one with that mode."""
    def worker(kwargs, backend):
        os.chmod(Path(kwargs["cwd"]) / "hello.py", value)
    return worker


class CandidateChangeTests(ConflictCase):
    A, B = 0o644, 0o664

    def test_new_vetoes_after_the_stop_make_its_identity_stale_and_a_changed_veto_is_damaged_evidence(self):
        """Cases 24 and 26: an approval waits on A when the candidate changes; rebuilt, A gets an unqualified veto and
        then an approval: the run stops again with a new identity, both vetoes listed. The old identity's
        --accept-review is a stale request that writes nothing; a changed veto original is damaged evidence."""
        backend = scripted(task=[blank_evidence, None, blank_evidence], worker=restore(self.A))
        engine, first = self.stopped(backend)
        old, old_approval = first["stop"]["source"]["request_id"], first["stop"]["source"]["dispatch_id"]
        mode(engine, self.B)
        engine, saved = self.stopped(backend, run=first["id"])
        r1, r2, r3, r4 = reviewers(saved)
        self.assertEqual(len({r1["snapshot_digest"], r3["snapshot_digest"], saved["pending_acceptance"]["snapshot_digest"]}), 1)
        self.assertNotEqual(saved["stop"]["source"]["request_id"], old)
        self.assertEqual((saved["stop"]["data"]["vetoes"], saved["stop"]["source"]["dispatch_id"]), ([r1["id"], r3["id"]], r4["id"]))
        self.assertEqual(next(r for r in saved["review_history"]["greet"]
                              if r["review_source"]["dispatch_id"] == old_approval)["status"], "invalidated")
        ledger, calls = (engine.directory / "state.json").read_bytes(), len(backend.calls)
        code, errors = run_cli(self, backend, ["resume", saved["id"], "--accept-review", old])
        self.assertEqual(code, 2)
        self.assertEqual(cli_notice(errors)["reason"], "stale_request")
        self.assertEqual(((engine.directory / "state.json").read_bytes(), choices(engine), len(backend.calls)),
                         (ledger, [], calls))
        original = Path(r1["invalid_output"]["artifact"])
        original.write_bytes(original.read_bytes().replace(b"edge", b"EDGE"))
        damaged, _ = self.resumed_stop(backend, engine)
        self.assertEqual((damaged["kind"], damaged["reason"]), ("evidence", "runtime_integrity"))
        self.assertEqual(len(backend.calls), calls)

    def test_an_invalid_dispatch_on_a_left_candidate_holds_it_when_rebuilt(self):
        """Case 24, first source: an unqualified veto recorded invalid on A (its redo exhausted), the candidate
        changed to B, then A rebuilt: A's approval stops at a conflict naming that dispatch."""
        backend = scripted(task=[blank_evidence, extra_field], worker=restore(self.A))
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", batches.plan())
        veto = reviewers(batches.state(engine))[0]
        mode(engine, self.B)
        engine, saved = self.stopped(backend, run=engine.run["id"])
        approval = reviewers(saved)[-1]
        self.assertEqual(approval["snapshot_digest"], veto["snapshot_digest"])
        self.assertEqual(saved["stop"]["data"]["vetoes"], [veto["id"]])
        self.assertFalse(any(r["review_source"]["dispatch_id"] == veto["id"] for r in saved["review_history"]["greet"]))

    def test_a_kept_original_without_its_diagnostic_holds_the_rebuilt_candidate(self):
        """Case 24, second source, and the final ruling's block 2: an unqualified veto returned on A and settled
        with the candidate change as an invalidated record kept with only its source; its diagnostic removed on disk,
        the ledger loads, and the approval of the rebuilt A stops at a conflict naming it."""
        backend = scripted(task=[missing_summary], worker=restore(self.A))
        engine = self.engine(backend)
        original, raised = ResultReceipts.finish_review_receipt, []

        def interrupt(service, key):
            if key == TASK_KEY and not raised:
                raised.append(True)
                raise KeyboardInterrupt()
            return original(service, key)
        with patch.object(ResultReceipts, "finish_review_receipt", autospec=True, side_effect=interrupt), \
                self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", batches.plan())
        mode(engine, self.B)
        self.engine(backend).resume(engine.run["id"], no_dispatch=True)
        saved = batches.state(engine)
        kept = saved["review_history"]["greet"][0]
        self.assertEqual((kept["status"], "review" in kept, "validation_error" in kept), ("invalidated", False, True))
        del kept["validation_error"]
        write_json(engine.directory / "state.json", saved)
        engine, stopped = self.stopped(backend, run=saved["id"])
        self.assertEqual(stopped["stop"]["data"]["vetoes"], [kept["review_source"]["dispatch_id"]])
        self.assertEqual(reviewers(stopped)[-1]["snapshot_digest"], kept["snapshot_digest"])

    def test_a_choice_for_another_candidate_is_refused_without_a_write(self):
        """Final ruling, block 1: HEAD unchanged and a file changed, the old rejection file (and acceptance) is
        refused against the live candidate and the ledger is unchanged; restored, the same acceptance commits."""
        backend = scripted(task=[blank_evidence])
        engine, saved = self.stopped(backend)
        ident = saved["stop"]["source"]["request_id"]
        hello = engine.worktree / "hello.py"
        content = hello.read_bytes()
        hello.write_bytes(content + b"# changed by the operator\n")
        ledger = (engine.directory / "state.json").read_bytes()
        for argv in (["--reject-request", str(reject_file(self, ident))], ["--accept-review", ident]):
            with self.subTest(option=argv[0]):
                code, errors = run_cli(self, backend, ["resume", saved["id"], *argv])
                notice = cli_notice(errors)
                self.assertEqual((code, notice["reason"], notice["source"]["request_id"]), (2, "stale_request", ident))
                self.assertEqual(((engine.directory / "state.json").read_bytes(), choices(engine)), (ledger, []))
        hello.write_bytes(content)
        self.assertEqual(run_cli(self, backend, ["resume", saved["id"], "--accept-review", ident])[0], 0)
        self.assertEqual(batches.state(engine)["status"], "completed")

    def test_a_choice_is_checked_again_before_anything_is_saved(self):
        """Final ruling, block 1, at publication: the candidate changes after the choice's preflight (HEAD unchanged,
        a file changed). Both choices are stale requests that change no byte of the ledger, this resume's
        configuration relaxation included, and the approval keeps waiting; the same accepting choice already saved
        meets the same window and is refused the same way. Restored, that acceptance commits."""
        backend = scripted(task=[blank_evidence])
        engine, saved = self.stopped(backend)
        ident, approval = saved["stop"]["source"]["request_id"], saved["stop"]["source"]["dispatch_id"]
        hello, ledger_file = engine.worktree / "hello.py", engine.directory / "state.json"
        content = hello.read_bytes()
        preflight = review_conflicts.prepare_choice

        def then_changed(*args, **kwargs):
            prepared = preflight(*args, **kwargs)
            hello.write_bytes(content + b"# changed after the preflight\n")
            return prepared

        def refused(relaxed, **options):
            ledger = ledger_file.read_bytes()
            limits = self.raise_resume_limits({"task_attempts.greet": relaxed})
            with patch.object(review_conflicts, "prepare_choice", side_effect=then_changed):
                stop, after = self.resumed_stop(backend, engine, **options, **limits)
            hello.write_bytes(content)
            self.assertEqual(((stop["kind"], stop["reason"]), stop["source"]["request_id"]), (("invalid_input", "stale_request"), ident))
            self.assertEqual((ledger_file.read_bytes(), after["pending_acceptance"]), (ledger, saved["pending_acceptance"]))
            return after

        calls = len(backend.calls)
        relaxed = saved["config_snapshot"]["runtime"]["max_attempts"] + 1
        for options in ({"reject_request": reject_file(self, ident)}, {"accept_review": ident}):
            with self.subTest(option=next(iter(options))):
                refused(relaxed, **options)
                self.assertEqual(choices(engine), [])
        # Unchanged, the first save that holds the relaxation holds the choice too: they are one save.
        limits = self.raise_resume_limits({"task_attempts.greet": relaxed})
        resumed = self.engine(backend)
        window, state = crash_after_save(resumed, lambda run: bool(run["limit_raises"]))
        with window, self.assertRaises(KeyboardInterrupt):
            resumed.resume(saved["id"], accept_review=ident, **limits)
        self.assertTrue(state["fired"])
        self.assertIn("review_conflict", next(d for d in batches.state(engine)["dispatches"] if d["id"] == approval))
        relaxed += 1
        refused(relaxed, accept_review=ident)
        self.assertEqual(len(backend.calls), calls)
        limits = self.raise_resume_limits({"task_attempts.greet": relaxed})
        run = self.engine(backend).resume(saved["id"], accept_review=ident, **limits)
        self.assertEqual((run["status"], run["accepted"]["greet"]["review_source"]["dispatch_id"]), ("completed", approval))
        self.assertEqual(run["config_snapshot"], saved["config_snapshot"])
        self.assertEqual([row["changes"][0]["new"] for row in run["limit_raises"]], [relaxed - 1, relaxed])

    def test_a_saved_acceptance_is_adopted_after_scheduling_cleared_its_stop(self):
        """Only a first choice needs the saved stop to be its conflict: the acceptance is saved with the stop kept,
        the scheduling that follows clears it, and the process dies before the gate releases the approval. The
        same --accept-review is adopted unchanged (no other choice file, no model call) and the task commits."""
        backend = scripted(task=[blank_evidence])
        engine, saved = self.stopped(backend)
        ident, approval = saved["stop"]["source"]["request_id"], saved["stop"]["source"]["dispatch_id"]
        middle = accept_and_die(self, backend, engine, saved)
        self.assertEqual(middle["pending_acceptance"], saved["pending_acceptance"])
        written, calls = choices(engine), len(backend.calls)
        run = self.engine(backend).resume(saved["id"], accept_review=ident)
        self.assertEqual((run["status"], run["accepted"]["greet"]["review_source"]["dispatch_id"]), ("completed", approval))
        self.assertEqual((choices(engine), [call["kind"] for call in backend.calls[calls:]]), (written, ["final_review"]))

    def test_a_task_constraint_is_refused_and_no_dispatch_reports_the_same_conflict(self):
        """Design 3: at the conflict the task has a pending acceptance, so constrain refuses it; resume --no-dispatch
        settles to the same stop and identity without calling a model."""
        backend = scripted(task=[blank_evidence])
        engine, saved = self.stopped(backend)
        with self.assertRaises(HarnessError) as refused:
            self.engine(backend).constrain(saved["id"], {"task_id": "greet", "summary": "Keep the change minimal."})
        stop = stops.of(refused.exception)
        self.assertEqual((stop["reason"], stop["data"]["stage"]), ("run_state", "pending_acceptance"))
        calls = len(backend.calls)
        again, after = self.resumed_stop(backend, engine, no_dispatch=True)
        self.assertEqual(((again["kind"], again["reason"]), again["source"]), (ROW, saved["stop"]["source"]))
        self.assertEqual((len(backend.calls), after["task_constraints"]), (calls, []))

    def test_the_choice_options_are_checked_before_any_write(self):
        """An exit confirmation is settling of its own, a plain resume's: beside either choice it is an incompatible
        option, even when the named dispatch has exited and the conflict is the live one."""
        backend = scripted(task=[blank_evidence])
        engine, saved = self.stopped(backend)
        ident, approval = saved["stop"]["source"]["request_id"], saved["stop"]["source"]["dispatch_id"]
        self.assertIs(next(d for d in saved["dispatches"] if d["id"] == approval)["exit_confirmed"], True)
        ledger = (engine.directory / "state.json").read_bytes()
        for argv, reason in ((["--accept-review", "conflict_xyz"], "cli_arguments"),
                             (["--accept-review", ident, "--reject-request", str(reject_file(self, ident))],
                              "incompatible_options"),
                             (["--accept-review", ident, "--scope", "hello.py"], "incompatible_options"),
                             (["--accept-review", ident, "--confirm-exited", approval], "incompatible_options"),
                             (["--reject-request", str(reject_file(self, ident)), "--confirm-exited", approval],
                              "incompatible_options")):
            with self.subTest(argv=argv[2:]):
                code, errors = run_cli(self, backend, ["resume", saved["id"], *argv])
                self.assertEqual((code, cli_notice(errors)["reason"]), (2, reason))
                self.assertEqual(((engine.directory / "state.json").read_bytes(), choices(engine)), (ledger, []))

    def test_an_unconfirmed_exit_beside_a_choice_is_a_stale_request(self):
        """An exit the ledger has not confirmed is settled by a plain resume first: either choice alone is a stale
        request that writes nothing, and resume --no-dispatch reports the exit to confirm."""
        backend = scripted(task=[blank_evidence])
        engine, saved = self.stopped(backend)
        ident, approval = saved["stop"]["source"]["request_id"], saved["stop"]["source"]["dispatch_id"]
        lingering = deepcopy(saved)
        next(d for d in lingering["dispatches"] if d["id"] == approval).update(pgid=999999, exit_confirmed=False)
        write_json(engine.directory / "state.json", lingering)
        ledger, calls = (engine.directory / "state.json").read_bytes(), len(backend.calls)
        with patch("harness.run_context.group_alive", return_value=True):
            for options in ({"accept_review": ident}, {"reject_request": reject_file(self, ident)}):
                with self.subTest(option=next(iter(options))):
                    stop, _ = self.resumed_stop(backend, engine, **options)
                    self.assertEqual(((stop["kind"], stop["reason"]), stop["source"]["request_id"]),
                                     (("invalid_input", "stale_request"), ident))
                    self.assertEqual(((engine.directory / "state.json").read_bytes(), choices(engine), len(backend.calls)),
                                     (ledger, [], calls))
            stop, _ = self.resumed_stop(backend, engine, no_dispatch=True)
        self.assertEqual(((stop["kind"], stop["reason"]), stop["source"]["dispatch_id"]),
                         (("process_unconfirmed", "dispatch_exit"), approval))


class FinalConflictTests(ConflictCase):
    def test_a_whole_run_conflict_is_reported_again_and_accepted(self):
        """Case 25: the whole-run review's redo approves after an unqualified veto: the run stops before completing;
        a plain resume reports the same conflict, and accepting completes the run on that approval."""
        backend = scripted(final=[blank_evidence])
        engine, saved = self.stopped(backend)
        veto, approval = reviewers(saved, "final_review")
        stop = saved["stop"]
        self.assertEqual({key: stop["data"][key] for key in ("scope", "outcome", "vetoes")},
                         {"scope": "final", "outcome": "complete_run", "vetoes": [veto["id"]]})
        self.assertEqual((stop["source"]["dispatch_id"], stop["source"]["task_id"]), (approval["id"], "final"))
        self.assertEqual([record["status"] for record in saved["final_history"]], ["approved"])
        calls = len(backend.calls)
        again, _ = self.resumed_stop(backend, engine)
        self.assertEqual((again["source"], len(backend.calls)), (stop["source"], calls))
        run = self.engine(backend).resume(saved["id"], accept_review=stop["source"]["request_id"])
        self.assertEqual((run["status"], run["result"]["attempts"], len(backend.calls)), ("completed", [1], calls))

    def test_a_wait_left_without_a_stop_leaves_the_saved_acceptance_to_a_plain_resume(self):
        """The scheduling's first save ends the stop and any wait together, and a wait is recorded only after a later
        model call failed: a ledger with a saved acceptance, no stop and a wait a killed process left is past the
        release gate's moment. --accept-review is a stale request that writes nothing; a plain resume clears the
        wait, replays the saved acceptance at the release gate and completes the run on that approval."""
        backend = scripted(final=[blank_evidence])
        engine, saved = self.stopped(backend)
        ident = saved["stop"]["source"]["request_id"]
        waiting = accept_and_die(self, backend, engine, saved)
        waiting["quota_wait"] = {"dispatch_id": saved["stop"]["source"]["dispatch_id"], "role": "reviewer",
                                 "window": "five_hour", "resets_at": 1, "until": 2, "recorded_at": 1,
                                 "limit_seconds": 60, "sample": None}
        write_json(engine.directory / "state.json", waiting)
        ledger, written, calls = (engine.directory / "state.json").read_bytes(), choices(engine), len(backend.calls)
        stop, _ = self.resumed_stop(backend, engine, accept_review=ident)
        self.assertEqual(((stop["kind"], stop["reason"]), stop["source"]["request_id"]), (("invalid_input", "stale_request"), ident))
        self.assertEqual(((engine.directory / "state.json").read_bytes(), choices(engine), len(backend.calls)),
                         (ledger, written, calls))
        run = self.engine(backend).resume(saved["id"])
        self.assertEqual((run["status"], run["result"]["attempts"], "quota_wait" in run), ("completed", [1], False))
        self.assertEqual((choices(engine), len(backend.calls)), (written, calls))

    def test_a_rejected_whole_run_approval_becomes_its_snapshots_rejection(self):
        """Case 25: rejecting turns the approved record into a rejection carrying the link (final.json unchanged);
        the next step is the commander's decide on the whole-run trigger."""
        backend = scripted(final=[blank_evidence])
        engine, saved = self.stopped(backend)
        ident = saved["stop"]["source"]["request_id"]
        record_file = Path(saved["final_history"][0]["artifact"])
        written = record_file.read_bytes()
        reason = "The whole-run veto stands."
        with self.assertRaises(HarnessError):
            self.engine(backend).resume(saved["id"], reject_request=reject_file(self, ident, reason))
        after = batches.state(engine)
        record = after["final_history"][0]
        self.assertEqual((record["status"], record["review_conflict"]["conflict_id"], record["review_conflict"]["reason"]),
                         ("rejected", ident, reason))
        self.assertEqual(after["feedback"]["final_review"]["review_conflict"], record["review_conflict"])
        self.assertEqual(record_file.read_bytes(), written)
        decide = [call for call in backend.calls if call["role"] == "commander"][-1]
        self.assertEqual(decide["packet"]["trigger"]["kind"], "final")
        self.assertEqual(decide["packet"]["trigger"]["final_review"]["review_conflict"]["reason"], reason)
        self.assertEqual(review_conflicts.recorded_choice(self.loaded(after), record["review_source"]["dispatch_id"])["choice"],
                         "reject")
        # A later whole-run review reads the rejected record from latest_prior_review without the owner's reason.
        resumed = self.engine()
        resumed.load_run(after["id"])
        shown = resumed.services.packets.final_review_packet(checks=[], diff_artifact="", changed_paths=[], ignored_paths=[])
        shown = resumed.services.packets.runtime_packet(shown, role="reviewer", kind="final_review", task_id="final")
        self.assertEqual(shown["latest_prior_review"]["status"], "rejected")
        self.assertNotIn("review_conflict", shown["latest_prior_review"])

    def loaded(self, run):
        engine = self.engine()
        engine.load_run(run["id"])
        return engine.context

    def test_a_whole_run_approval_of_another_candidate_cannot_be_rejected(self):
        """Final ruling, block 1, whole run: on candidate B the conflict of A's approval is not the live one; the
        rejection is refused without a write, and back on A the same file rejects it."""
        backend = scripted(final=[blank_evidence])
        engine, saved = self.stopped(backend)
        ident, path = saved["stop"]["source"]["request_id"], reject_file(self, saved["stop"]["source"]["request_id"])
        hello = engine.worktree / "hello.py"
        a_mode = hello.stat().st_mode & 0o777
        os.chmod(hello, 0o646)
        ledger = (engine.directory / "state.json").read_bytes()
        code, errors = run_cli(self, backend, ["resume", saved["id"], "--reject-request", str(path)])
        self.assertEqual((code, cli_notice(errors)["reason"]), (2, "stale_request"))
        self.assertEqual(((engine.directory / "state.json").read_bytes(), choices(engine)), (ledger, []))
        os.chmod(hello, a_mode)
        with self.assertRaises(HarnessError):
            self.engine(backend).resume(saved["id"], reject_request=path)
        self.assertEqual([record["status"] for record in batches.state(engine)["final_history"]], ["rejected"])

    def test_an_approval_the_completion_gate_no_longer_releases_cannot_be_chosen(self):
        """Final ruling, block 1, and the gate's own derivation: A stopped at a conflict, a qualified review on B then
        reported a new blocking finding, and back on A the old approval answers none of it. The completion gate
        does not release that approval, so the old rejection file and the old acceptance are stale requests that
        write nothing."""
        from test_final_attempt_switch import sigint
        def on_b(result, packet):
            set_review(result, [{**finding(), "id": "found-on-b"}])
        backend = scripted(final=[blank_evidence, None, on_b])
        engine, saved = self.stopped(backend)
        ident = saved["stop"]["source"]["request_id"]
        hello = engine.worktree / "hello.py"
        a_mode = hello.stat().st_mode & 0o777
        os.chmod(hello, 0o646)
        resumed = self.engine(backend)
        window, state = after_save(resumed, lambda run: [r["status"] for r in run["final_history"]] == ["approved", "rejected"],
                                   sigint)
        with window, self.assertRaises(KeyboardInterrupt):
            resumed.resume(saved["id"])
        os.chmod(hello, a_mode)
        record = batches.state(engine)["final_history"][0]
        gate = self.engine(backend)
        gate.load_run(saved["id"])
        self.assertIs(gate.services.finalization.completion_gate(record["snapshot_digest"], record["head"], record["tree"]), False)
        ledger, calls = (engine.directory / "state.json").read_bytes(), len(backend.calls)
        for argv in (["--reject-request", str(reject_file(self, ident))], ["--accept-review", ident]):
            with self.subTest(option=argv[0]):
                code, errors = run_cli(self, backend, ["resume", saved["id"], *argv])
                notice = cli_notice(errors)
                self.assertEqual((code, notice["reason"], notice["source"]["request_id"]), (2, "stale_request", ident))
                self.assertEqual(((engine.directory / "state.json").read_bytes(), choices(engine), len(backend.calls)),
                                 (ledger, [], calls))

    def test_a_written_leave_holds_the_snapshot_it_left(self):
        """Case 25: an unqualified veto returned on A, the candidate changed and the leave's final.json written before
        the ledger took it; recovered on A, the leave is published and A's new approval stops at a conflict."""
        backend = scripted(final=[blank_evidence])
        engine = self.engine(backend)
        with before_judgment(backend, 1), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", batches.plan())
        hello = engine.worktree / "hello.py"
        a_mode = hello.stat().st_mode & 0o777
        os.chmod(hello, 0o646)
        window, hit = at_leave_write(interrupted_cut)
        with window, self.assertRaises(KeyboardInterrupt):
            self.engine(backend).resume(engine.run["id"])
        self.assertTrue(hit)
        os.chmod(hello, a_mode)
        engine, saved = self.stopped(backend, run=engine.run["id"])
        left, approved = saved["final_history"][0], saved["final_history"][-1]
        self.assertEqual((left["status"], approved["status"], left["snapshot_digest"]),
                         ("invalidated", "approved", approved["snapshot_digest"]))
        self.assertEqual(saved["stop"]["data"]["vetoes"], [left["review_source"]["dispatch_id"]])

    def test_an_earlier_approval_is_never_reused_past_a_later_veto(self):
        """Case 25: A approved, another snapshot reported a finding, A again: its new attempt first gets an
        unqualified veto (redo exhausted). The old approval is held (the gate's own derivation), the plain resume
        makes a new request, and its approval stops at a conflict instead of completing."""
        from test_final_attempt_switch import sigint
        def on_b(result, packet):
            set_review(result, [{**finding(), "id": "found-on-b"}])
        backend = scripted(final=[None, on_b, blank_evidence, extra_field])
        engine = self.engine(backend)
        with after_first_approval(), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", batches.plan())
        hello = engine.worktree / "hello.py"
        a_mode = hello.stat().st_mode & 0o777
        os.chmod(hello, 0o646)
        resumed = self.engine(backend)
        window, _ = after_save(resumed, lambda run: [r["status"] for r in run["final_history"]] == ["approved", "rejected"],
                               sigint)
        with window, self.assertRaises(KeyboardInterrupt):
            resumed.resume(engine.run["id"])
        os.chmod(hello, a_mode)
        with self.assertRaises(HarnessError) as raised:
            self.engine(backend).resume(engine.run["id"])
        self.assertEqual(stops.of(raised.exception)["reason"], "redo_exhausted")
        saved = batches.state(engine)
        first = saved["final_history"][0]
        gate = self.loaded(saved)
        self.assertIs(review_conflicts.derive(gate, "final_review", "final", first["snapshot_digest"], first["review_source"]),
                      review_conflicts.HELD)
        engine, stopped = self.stopped(backend, run=saved["id"])
        veto = reviewers(stopped, "final_review")[2]
        self.assertEqual(stopped["stop"]["data"]["vetoes"], [veto["id"]])
        self.assertEqual(stopped["final_history"][-1]["status"], "approved")
        self.assertNotIn("result", stopped)

    def test_the_completion_gate_waits_for_a_returned_whole_run_review(self):
        """Case 25: with a whole-run review receipt the gate returns no result, whatever the approvals; without it the
        same gate completes (the gate's own function, on the same loaded ledger)."""
        backend = scripted()
        engine = self.engine(backend)
        with after_first_approval(), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", batches.plan())
        saved = batches.state(engine)
        record = saved["final_history"][0]
        gate = self.engine(backend)
        gate.load_run(saved["id"])
        completion = lambda: gate.services.finalization.completion_gate(record["snapshot_digest"], record["head"], record["tree"])
        self.assertEqual(completion()["attempts"], [1])
        gate.context.run["review_receipts"][FINAL_RECEIPT] = {"dispatch_id": record["review_source"]["dispatch_id"]}
        self.assertIs(completion(), False)


B_MODE = 0o646


def ask_on_final(backend, kwargs, packet, result):
    if trigger_kind(kwargs, packet) == "final":
        decided(result, "ask", reason="The whole-run check fails on this candidate; which one should ship?")


def revise_on_final(backend, kwargs, packet, result):
    if trigger_kind(kwargs, packet) == "final":
        task = deepcopy(packet["original_tasks"][0])
        task.update(id="correct", depends_on=["greet"])
        revised(result, packet, "Fix the whole-run check", new_tasks=[task])


def veto_then_revise(backend, kwargs, packet, result):
    """scripted(final=[blank_evidence], decide=revise_on_final) for a backend built on another class."""
    if kwargs["kind"] == "final_review" and len(batches.calls(backend, kind="final_review")) == 1:
        blank_evidence(result, packet)
    revise_on_final(backend, kwargs, packet, result)


class LeftConflictTests(ConflictCase):
    """A first choice holds only while the ledger's saved stop is its conflict, and its resume saves nothing before
    the check. A stopped at a whole-run conflict; on B (A with another file mode) the whole-run verification fails and
    the commander is called; back on A the gate's own derivation still finds A's conflict, but the run left that stop:
    the old acceptance and the old rejection file are stale requests that write nothing."""

    def setUp(self):
        super().setUp()
        check = f"import os, sys; sys.exit(os.stat('hello.py').st_mode & 0o777 == {B_MODE:#o})"
        self.config.data["verification"]["commands"].append({"cwd": ".", "argv": [sys.executable, "-c", check]})

    def left_for_b(self, backend, window=None, *, accepted=False, **options):
        """A's conflict stop (``accepted``: its acceptance saved, the process dead before the release gate), then a
        resume (``options``) on B that ``window(engine)``, the run's own stop or a pause ends; the candidate is A
        again. Returns the engine and the conflict stop's ledger."""
        engine, saved = self.stopped(backend)
        if accepted:
            accept_and_die(self, backend, engine, saved)
        hello = engine.worktree / "hello.py"
        a_mode = hello.stat().st_mode & 0o777
        os.chmod(hello, B_MODE)
        resumed = self.engine(backend)
        cut = window(resumed)[0] if window else contextlib.nullcontext()
        with cut, contextlib.suppress(HarnessError, KeyboardInterrupt):
            resumed.resume(saved["id"], **options)
        self.assertEqual([record["status"] for record in batches.state(engine)["final_history"]],
                         ["approved", "verification_failed"])
        os.chmod(hello, a_mode)
        return engine, saved

    def assert_stale(self, backend, engine, saved, *, then_b=False):
        """Both old choices are stale requests: no ledger byte (this resume's limit increase included), choice
        file or model call changes. ``then_b``: the candidate turns to B right after the choice's preflight, as in the
        review's probe."""
        ident = saved["stop"]["source"]["request_id"]
        gate = self.engine(backend)
        gate.load_run(saved["id"])
        self.assertEqual(review_conflicts.live(gate.context).ident, ident)   # the derivation alone admits it
        hello, ledger_file = engine.worktree / "hello.py", engine.directory / "state.json"
        a_mode = hello.stat().st_mode & 0o777
        preflight = review_conflicts.prepare_choice

        def then_changed(*args, **kwargs):
            prepared = preflight(*args, **kwargs)
            os.chmod(hello, B_MODE)
            return prepared
        relaxed = saved["config_snapshot"]["runtime"]["max_agent_dispatches"] + 1
        ledger, written, calls = ledger_file.read_bytes(), choices(engine), len(backend.calls)
        for options in ({"accept_review": ident}, {"reject_request": reject_file(self, ident)}):
            with self.subTest(option=next(iter(options)), then_b=then_b):
                window = patch.object(review_conflicts, "prepare_choice", side_effect=then_changed) if then_b else contextlib.nullcontext()
                with window:
                    limits = self.raise_resume_limits({"max_agent_dispatches": relaxed})
                    stop, _ = self.resumed_stop(backend, engine, **options, **limits)
                os.chmod(hello, a_mode)
                self.assertEqual(((stop["kind"], stop["reason"]), stop["source"].get("request_id")),
                                 (("invalid_input", "stale_request"), ident))
                self.assertEqual((ledger_file.read_bytes(), choices(engine), len(backend.calls)), (ledger, written, calls))

    def test_a_returned_revision_not_yet_landed(self):
        backend = scripted(final=[blank_evidence], decide=revise_on_final)
        engine, saved = self.left_for_b(backend, lambda resumed: crash_after_save(resumed, decide_bound))
        self.assertIn("artifact_digest", batches.state(engine)["commander_receipts"][DECIDE_KEY])
        self.assert_stale(backend, engine, saved)

    def test_a_question_waiting_for_its_answer(self):
        backend = scripted(final=[blank_evidence], decide=ask_on_final)
        engine, saved = self.left_for_b(backend)
        after = batches.state(engine)
        self.assertEqual((stop_of(after), after["commander_receipts"]), (("operator_decision", "answer_required"), {}))
        self.assert_stale(backend, engine, saved)

    def test_a_terminal_capture_written_before_its_digest(self):
        """The terminal capture of the commander's revision on B is written and its digest not yet registered: refused
        on A, and when the candidate turns to B between the preflight and the check again, the digest is not saved."""
        from test_terminal_capture_recovery import LingeringCLI
        self.config.data["roles"]["commander"]["cli"] = "claude"
        backend = LingeringCLI(self.config, self.repo, "decide", change=veto_then_revise)
        self.addCleanup(backend.release)
        engine, saved = self.left_for_b(backend)
        backend.release()
        ledger = batches.state(engine)
        receipt = ledger["commander_receipts"][DECIDE_KEY]
        self.assertTrue((engine.directory / "dispatches" / receipt["dispatch_id"] / "terminal-capture.json").is_file())
        del receipt["terminal_capture_digest"]
        write_json(engine.directory / "state.json", ledger)
        for then_b in (True, False):   # the review's timing first, on the state the probe saw
            self.assert_stale(backend, engine, saved, then_b=then_b)
        self.assertNotIn("terminal_capture_digest", batches.state(engine)["commander_receipts"][DECIDE_KEY])

    # ---- an acceptance saved before the run left A: only the moment the scheduling's first save leaves adopts it ----
    def test_a_saved_acceptance_is_stale_once_the_run_stopped_elsewhere(self):
        """The review's probe: A's acceptance saved, the process dead before the release gate; on B the whole-run
        verification fails and the commander's question is registered. Back on A the gate's own derivation finds A's
        conflict again, but the run stopped elsewhere: the same --accept-review with a configuration relaxation and the
        old rejection file (not a conflicting retry) are stale requests that write nothing. Answered, a plain resume on
        A replays the saved acceptance at the release gate and completes the run, calling no model."""
        backend = scripted(final=[blank_evidence], decide=ask_on_final)
        engine, saved = self.left_for_b(backend, accepted=True)
        after = batches.state(engine)
        self.assertEqual((stop_of(after), after["commander_receipts"]), (("operator_decision", "answer_required"), {}))
        self.assert_stale(backend, engine, saved)
        written, calls = choices(engine), len(backend.calls)
        run = self.engine(backend).resume(saved["id"], operator_decision=[str(answer_file(self, after["decision_requests"][-1]))])
        self.assertEqual((run["status"], run["result"]["attempts"]), ("completed", [1]))
        self.assertEqual((choices(engine), len(backend.calls)), (written, calls))

    def test_another_stop_with_nothing_to_settle_refuses_the_saved_acceptance(self):
        """Interrupted on B after its verification failed: the saved stop is another one, with no receipt, exit or
        question left; both old choices are stale requests that write nothing."""
        from test_final_attempt_switch import sigint
        backend = scripted(final=[blank_evidence], decide=ask_on_final)
        failed = lambda run: [record["status"] for record in run["final_history"]][-1:] == ["verification_failed"]
        engine, saved = self.left_for_b(backend, lambda resumed: after_save(resumed, failed, sigint), accepted=True)
        after = batches.state(engine)
        self.assertEqual((stop_of(after), after["commander_receipts"], after.get("decision_requests", [])),
                         (("interrupted", "signal"), {}, []))
        self.assert_stale(backend, engine, saved)

    def test_a_question_registered_without_its_stop_refuses_the_saved_acceptance(self):
        """The process on B dies between registering the commander's question and saving its stop: no stop, yet the
        question is open. Both old choices are stale requests that write nothing; a plain resume stops at the question."""
        backend = scripted(final=[blank_evidence], decide=ask_on_final)
        engine, saved = self.left_for_b(
            backend, lambda resumed: crash_after_save(resumed, lambda run: bool(run.get("decision_requests"))), accepted=True)
        after = batches.state(engine)
        self.assertEqual((stop_of(after), after["status"], after["commander_receipts"], len(after["decision_requests"])),
                         (None, "running", {}, 1))
        self.assert_stale(backend, engine, saved)
        stop, _ = self.resumed_stop(backend, engine)
        self.assertEqual((stop["kind"], stop["reason"]), ("operator_decision", "answer_required"))

    def test_a_pause_on_b_leaves_the_saved_acceptance_to_a_plain_resume(self):
        """resume --no-dispatch on B pauses before the commander's call: no stop, but a pause comes only after the
        release gate's moment. Back on A both old choices are stale requests that write nothing; a plain resume
        replays the saved acceptance at the release gate and completes the run on A's approval."""
        backend = scripted(final=[blank_evidence], decide=ask_on_final)
        engine, saved = self.left_for_b(backend, accepted=True, no_dispatch=True)
        self.assertEqual((stop_of(batches.state(engine)), batches.state(engine)["status"]), (None, "paused"))
        self.assert_stale(backend, engine, saved)
        written, calls = choices(engine), len(backend.calls)
        run = self.engine(backend).resume(saved["id"])
        self.assertEqual((run["status"], run["result"]["attempts"], choices(engine), len(backend.calls)),
                         ("completed", [1], written, calls))
