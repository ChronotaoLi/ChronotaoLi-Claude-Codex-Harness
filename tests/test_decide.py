"""The single commander call: decide lands as a directive, a revision or a question.

Every script branches on packet content (trigger kind, ready IDs, feedback,
previous_invalid), never on call counts, so redo and resume paths stay honest.
"""
import collections
import copy
import json
import os
import sys
from pathlib import Path
from unittest import mock

from harness import stops
from harness.planning import Planner
from harness.util import HarnessError, read_json, write_json
from test_harness import assert_stop, RepoCase, crash_after_save, walk_exit, approve_first_plan
from test_runtime_changes import READ_ONLY, ScriptedBackend, set_review, update

KEY = "commander:decide:run"
EMPTY = {"selected_task": "", "instruction": "", "reason": "", "new_tasks": [], "updates": []}
DECIDE_FIELDS = ("action", *EMPTY)
FINDING = {"id": "gap", "severity": "blocking", "location": "a.txt:1",
           "message": "The edge case is missing", "evidence": ["a.txt lacks the edge case"],
           "basis": {"kind": "candidate", "ref": "a.txt", "quote": ""}, "suggestion": ""}


def task(tid, deps=(), paths=None, description=None, skills=()):
    return {"id": tid, "title": f"Task {tid}", "description": description or f"Produce {tid}.txt",
            "depends_on": list(deps), "allowed_paths": list(paths or [f"{tid}.txt"]),
            "acceptance": [f"{tid}.txt exists"], "skills": list(skills)}


def implement(tid, instruction=None, reason=""):
    return {"action": "implement", "selected_task": tid, "instruction": instruction or f"do {tid}", "reason": reason}


def ask(reason="Which interface should the task keep?"):
    return {"action": "ask", "reason": reason}


def revise(reason="refine", selected="", instruction="", new_tasks=(), updates=()):
    return {"action": "revise", "reason": reason, "selected_task": selected, "instruction": instruction,
            "new_tasks": list(new_tasks), "updates": list(updates)}


def refine(tid, deps=()):
    """The field run's revision: one read-only prerequisite command appended to an existing task."""
    return update(task(tid), commands=[READ_ONLY], deps=deps)


def blocked_by_task(feedback):
    worker = (feedback or {}).get("worker") or {}
    return worker.get("blocker_kind") == "task"


def rejected(feedback):
    """A task review's rejection, by the feedback's structure: it carries the rejected review."""
    return "review" in (feedback or {})


class Script(ScriptedBackend):
    """Offline backend for decide flows.

    decide(script, trigger, packet) returns the commander result fields or None
    for the demo default; work(script, tid, n, kwargs, result) and
    review(script, tid, n, kwargs, result) adjust the n-th worker or review.
    """

    def __init__(self, decide=None, work=None, review=None):
        super().__init__(self._apply)
        self.decide, self.work, self.review = decide, work, review
        self.counts = collections.Counter()

    def _apply(self, backend, kwargs, packet, result):
        role = kwargs["role"]
        if role == "worker":
            tid = kwargs["task"]["id"]
            self.counts["w:" + tid] += 1
            cwd = kwargs["cwd"]
            (cwd / "hello.py").unlink(missing_ok=True)
            (cwd / f"{tid}.txt").write_text(f"{tid} attempt {self.counts['w:' + tid]}\n")
            result["evidence"] = [f"{tid}.txt"]
            result["summary"] = f"Produced {tid}.txt"
            for claim in result.get("repair_claims", {}).values():
                claim["evidence_paths"] = [f"{tid}.txt"]
            if self.work:
                self.work(self, tid, self.counts["w:" + tid], kwargs, result)
        elif role == "reviewer":
            tid = kwargs["schema"]["properties"]["task_id"]["enum"][0]
            self.counts["r:" + tid] += 1
            if self.review:
                self.review(self, tid, self.counts["r:" + tid], kwargs, result)
        elif self.decide:
            value = self.decide(self, packet["trigger"], packet)
            if value is not None:
                for field in DECIDE_FIELDS:
                    result.pop(field, None)
                result.update({**EMPTY, **value})

    def of(self, role=None, kind=None, task_id=None):
        return [c for c in self.calls if (role is None or c["role"] == role) and (kind is None or c["kind"] == kind)
                and (task_id is None or c["task_id"] == task_id)]


def block_first(*tids):
    """The first worker attempt of each named task reports a task blocker."""
    def work(script, tid, n, kwargs, result):
        if tid in tids and n == 1:
            result.update(status="blocked", blocker_kind="task", blockers=["The interface is ambiguous"],
                          summary="blocked on the interface")
    return work


def reject_first(*tids):
    def review(script, tid, n, kwargs, result):
        if tid in tids and n == 1:
            # A claim of the reviewed candidate: the file the task's worker wrote; the whole run's diff holds task a's.
            path = "a.txt" if tid == "final" else f"{tid}.txt"
            set_review(result, [{**copy.deepcopy(FINDING), "basis": {"kind": "candidate", "ref": path, "quote": ""}}])
    return review


class DecideCase(RepoCase):
    def setUp(self):
        super().setUp()
        self.config.data["verification"]["commands"] = [{"cwd": ".", "argv": [sys.executable, "-c", "pass"]}]

    def state(self, engine):
        return read_json(engine.directory / "state.json")

    def answer(self, run, decision="continue", summary="Keep the documented interface.", request=None):
        rows = [r for r in run["decision_requests"]
                if not any(o["request_id"] == r["id"] for o in run["operator_decisions"])]
        request = request or rows[-1]
        path = self.outside / f"answer-{request['id'][-12:]}-{len(run['operator_decisions'])}.json"
        path.write_text(json.dumps({"schema_version": 1, "request_id": request["id"], "task_id": request["task_id"],
                                    "decision": decision, "summary": summary}))
        return str(path)

    def commander_entries(self, run):
        return [d for d in run["dispatches"] if d["role"] == "commander"]


class ImplementTests(DecideCase):
    def test_implement_lands_its_sourced_directive_with_the_receipt_and_the_worker_inherits_the_source(self):
        def decide(script, trigger, packet):
            if trigger["kind"] == "task" and trigger["ready"] == ["a", "b"]:
                return implement("b", "Build b against the documented interface", reason="b unblocks review")
        script = Script(decide)
        landed = []
        original = Planner.land_implement

        def spy(planner, decision):
            receipt = copy.deepcopy(planner.context.run["commander_receipts"][KEY])
            result = original(planner, decision)
            landed.append((receipt, read_json(planner.context.directory / "state.json")))
            return result
        engine = self.engine(script)
        with mock.patch.object(Planner, "land_implement", spy):
            result = engine.start("two", {"tasks": [task("a"), task("b")]})
        self.assertEqual(result["status"], "completed")
        receipt, saved = landed[0]
        source = {"dispatch_id": receipt["dispatch_id"], "action": "implement", "reason": "b unblocks review"}
        self.assertEqual(saved["pending_directive"], {
            "directive": {"selected_task": "b", "action": "implement",
                          "instruction": "Build b against the documented interface"},
            "snapshot_digest": receipt["snapshot_digest"], "source": source})
        self.assertEqual(saved["current_task"], "b")
        self.assertNotIn(KEY, saved["commander_receipts"])
        self.assertEqual(read_json(Path(receipt["artifact"]))["reason"], "b unblocks review")
        entries = [d for d in result["dispatches"] if d["role"] == "worker"]
        self.assertEqual([d["task_id"] for d in entries], ["b", "a"])
        self.assertEqual(entries[0]["directive_source"], source)
        # a's worker was dispatched without a decide.
        self.assertNotIn("directive_source", entries[1])
        decide_calls = script.of("commander", "decide")
        self.assertEqual(len(decide_calls), 1)
        self.assertNotIn("instruction", decide_calls[0]["packet"])
        self.assertNotIn("ready", decide_calls[0]["packet"])
        self.assertEqual(decide_calls[0]["packet"]["trigger"]["ready"], ["a", "b"])
        workers = script.of("worker")
        self.assertEqual([c["task_id"] for c in workers], ["b", "a"])
        self.assertEqual(workers[0]["packet"]["instruction"], "Build b against the documented interface")
        self.assertIsNone(workers[1]["packet"]["instruction"])

    def test_selection_outside_the_ready_list_is_invalid_and_redone(self):
        def decide(script, trigger, packet):
            if trigger["kind"] != "task":
                return None
            if "previous_invalid" in packet:
                return implement(trigger["ready"][0])
            # b depends on unaccepted a at first; later a is already accepted.
            return implement("b" if "a" in trigger["ready"] else "a")
        script = Script(decide)
        result = self.engine(script).start("chain", {"tasks": [task("a"), task("b", ["a"]), task("c")]})
        self.assertEqual(result["status"], "completed")
        entries = self.commander_entries(result)
        statuses = [d["status"] for d in entries]
        self.assertEqual(statuses, ["invalid", "completed", "invalid", "completed"])
        self.assertEqual(entries[1]["retry_of"], entries[0]["id"])
        self.assertEqual(entries[3]["retry_of"], entries[2]["id"])
        self.assertTrue(all("retry_of" not in d for d in (entries[0], entries[2])))
        self.assertEqual(sum(result["attempts"].values()), 3)

    def test_gated_task_cannot_be_selected_by_implement_or_revise(self):
        def work(script, tid, n, kwargs, result):
            if tid == "a":
                result["decision_requests"] = [{"id": "risk", "task_id": "c", "question": "Ship c as well?"}]

        def decide(script, trigger, packet):
            if trigger["kind"] != "task":
                return None
            if trigger["ready"] == ["a", "b", "d", "e"]:
                return implement("a")
            if "previous_invalid" in packet:
                return implement(trigger["ready"][0])
            if "c" not in trigger["ready"] and script.counts["gated"] == 0:
                script.counts["gated"] += 1
                return implement("c")
            if "c" not in trigger["ready"] and script.counts["gated"] == 1:
                script.counts["gated"] += 1
                # Otherwise valid: d is unaccepted; only the gated selection is wrong.
                return revise(selected="c", instruction="do c", updates=[refine("d")])
            return implement(trigger["ready"][0])
        script = Script(decide, work)
        engine = self.engine(script)
        plan = {"tasks": [task("a"), task("b"), task("c", ["a"]), task("d"), task("e")]}
        with self.assertRaises(HarnessError) as caught:
            engine.start("gated", plan)
        run = self.state(engine)
        assert_stop(self, caught.exception, "operator_decision", "answer_required",
                    data={"request_kind": "handoff"},
                    source={"request_id": run["decision_requests"][-1]["id"], "task_id": "c"})
        entries = self.commander_entries(run)
        self.assertEqual([d["status"] for d in entries], ["completed", "invalid", "completed", "invalid", "completed"])
        self.assertEqual(entries[2]["retry_of"], entries[1]["id"])
        self.assertEqual(entries[4]["retry_of"], entries[3]["id"])
        self.assertEqual(len(run["plan_history"]), 1)
        self.assertNotIn("c", run["attempts"])


def judged_decide(run):
    """Predicate: the returned decide original is judged while its receipt is still held."""
    receipt = run["commander_receipts"].get(KEY) or {}
    return any(d["id"] == receipt.get("dispatch_id") and d.get("status") == "completed" for d in run["dispatches"])


class RejectionReasonTests(DecideCase):
    """After a rejected review an implement must give its reason; the directive and its worker keep where it came from."""

    def test_empty_reason_is_invalid_only_after_a_rejection_and_is_redone_once(self):
        # a's first candidate fails verification, its second is rejected, its third is approved.
        check = "import pathlib, sys; p = pathlib.Path('a.txt'); sys.exit(p.exists() and p.read_text() == 'a attempt 1\\n')"
        self.config.data["verification"]["commands"] = [{"cwd": ".", "argv": [sys.executable, "-c", check]}]
        reasons = {"rejected": ""}

        def decide(script, trigger, packet):
            if trigger["kind"] != "task":
                return None
            if "review" in (trigger["feedback"] or {}):
                return implement("a", "Cover the edge case", reason=reasons["rejected"])
            return implement(trigger["ready"][0])
        script = Script(decide, review=reject_first("a"))
        engine = self.engine(script)
        with self.assertRaises(HarnessError):
            engine.start("reason", {"tasks": [task("a"), task("b")]})
        run = self.state(engine)
        self.assertEqual((run["stop"]["kind"], run["stop"]["reason"]), ("invalid_output", "redo_exhausted"))
        entries = self.commander_entries(run)
        self.assertEqual([d["status"] for d in entries], ["completed", "completed", "invalid", "invalid"])
        self.assertEqual(entries[3]["retry_of"], entries[2]["id"])
        decides = script.of("commander", "decide")
        self.assertEqual(decides[0]["packet"]["trigger"]["feedback"], None)
        self.assertIn("verification", decides[1]["packet"]["trigger"]["feedback"])
        self.assertIn("review", decides[2]["packet"]["trigger"]["feedback"])
        self.assertNotIn("previous_invalid", decides[2]["packet"])
        self.assertEqual(decides[3]["packet"]["previous_invalid"]["dispatch_id"], entries[2]["id"])
        # The first decide and the one after the failed verification landed with empty reasons; nothing ran after the rejection.
        workers = [d for d in run["dispatches"] if d["role"] == "worker"]
        self.assertEqual([d["directive_source"] for d in workers],
                         [{"dispatch_id": entries[0]["id"], "action": "implement", "reason": ""},
                          {"dispatch_id": entries[1]["id"], "action": "implement", "reason": ""}])
        self.assertEqual(run["attempts"], {"a": 2})
        self.assertNotIn("pending_directive", run)

        reasons["rejected"] = "a still misses the edge case its acceptance names; rewrite that branch"
        result = self.engine(script).resume(run["id"])
        self.assertEqual(result["status"], "completed")
        entries = self.commander_entries(result)
        self.assertEqual([d["status"] for d in entries], ["completed", "completed", "invalid", "invalid", "completed"])
        self.assertNotIn("retry_of", entries[4])
        workers = [d for d in result["dispatches"] if d["role"] == "worker" and d["task_id"] == "a"]
        self.assertEqual(workers[2]["directive_source"],
                         {"dispatch_id": entries[4]["id"], "action": "implement", "reason": reasons["rejected"]})
        self.assertEqual(result["attempts"]["a"], 3)

    def test_a_judged_implement_lands_on_replay_by_its_frozen_request(self):
        def decide(script, trigger, packet):
            if trigger["kind"] == "task" and trigger["ready"] == ["a", "b"]:
                return implement("a")  # a first decide: its empty reason is valid
            return None
        script = Script(decide)
        engine = self.engine(script)
        crash, state = crash_after_save(engine, judged_decide)
        with crash, self.assertRaises(KeyboardInterrupt):
            engine.start("replay", {"tasks": [task("a"), task("b")]})
        self.assertTrue(state["fired"])
        saved = self.state(engine)
        self.assertIn(KEY, saved["commander_receipts"])
        self.assertNotIn("pending_directive", saved)
        check = Planner.check_decision

        def under_rejection(planner, payload, packet):
            # While the replay judges the original, the live feedback says a review was rejected.
            run = planner.context.run
            live = run.get("feedback")
            run["feedback"] = {"task_id": "a", "review": {"summary": "The edge case is missing", "findings": [copy.deepcopy(FINDING)]}}
            try:
                return check(planner, payload, packet)
            finally:
                run["feedback"] = live
        with mock.patch.object(Planner, "check_decision", under_rejection):
            result = self.engine(script).resume(saved["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(script.of("commander", "decide")), 1)
        [entry] = self.commander_entries(result)
        self.assertEqual((entry["status"], "error" in entry), ("completed", False))
        workers = [d for d in result["dispatches"] if d["role"] == "worker"]
        self.assertEqual([d["task_id"] for d in workers], ["a", "b"])
        self.assertEqual(workers[0]["directive_source"], {"dispatch_id": entry["id"], "action": "implement", "reason": ""})

    def test_a_revision_directive_carries_its_plan_source_to_the_worker(self):
        def decide(script, trigger, packet):
            if trigger["kind"] == "task" and blocked_by_task(trigger["feedback"]):
                return revise(reason="a needs the documented interface", selected="a", instruction="continue a",
                              updates=[refine("a")])
            return None
        script = Script(decide, block_first("a"))
        result = self.engine(script).start("revise", {"tasks": [task("a")]})
        self.assertEqual(result["status"], "completed")
        [entry] = self.commander_entries(result)
        self.assertEqual(read_json(Path(result["plan_history"][1]["artifact"]))["source"]["dispatch_id"], entry["id"])
        workers = [d for d in result["dispatches"] if d["role"] == "worker"]
        self.assertNotIn("directive_source", workers[0])
        self.assertEqual(workers[1]["directive_source"],
                         {"dispatch_id": entry["id"], "action": "revise", "reason": "a needs the documented interface"})

    def test_a_landed_directive_whose_source_disagrees_is_refused_before_its_worker(self):
        def decide(script, trigger, packet):
            if trigger["kind"] == "task" and blocked_by_task(trigger["feedback"]):
                return revise(reason="a needs the documented interface", selected="a", instruction="continue a",
                              updates=[refine("a")])
            if trigger["kind"] == "task" and trigger["ready"] == ["a", "b"]:
                return implement("a", reason="a first")
            return None
        cases = {
            # The plan file's reason is the one this revision's directive carries.
            "revision reason": (lambda run: "revision" in (run.get("pending_directive") or {}),
                                [task("a")], lambda source: source.update(reason="another, well-formed reason")),
            # A decide's own directive came from an implement.
            "implement action": (lambda run: bool(run.get("pending_directive")),
                                 [task("a"), task("b")], lambda source: source.update(action="revise")),
        }
        for name, (landed, tasks, change) in cases.items():
            with self.subTest(case=name):
                self.setUp()
                script = Script(decide, block_first("a") if name == "revision reason" else None)
                engine = self.engine(script)
                crash, state = crash_after_save(engine, landed)
                with crash, self.assertRaises(KeyboardInterrupt):
                    engine.start("source", {"tasks": tasks})
                self.assertTrue(state["fired"])
                saved = self.state(engine)
                change(saved["pending_directive"]["source"])
                write_json(engine.directory / "state.json", saved)
                calls = len(script.calls)
                event_log = engine.directory / "events.jsonl"
                before = [line for line in event_log.read_text().splitlines()
                          if json.loads(line)["event"].startswith("dispatch_")]
                with self.assertRaises(HarnessError):
                    self.engine(script).resume(saved["id"])
                run = self.state(engine)
                self.assertEqual((run["stop"]["kind"], run["stop"]["reason"]), ("workspace_mismatch", "directive_mismatch"))
                self.assertEqual(len(script.calls), calls)
                self.assertEqual(run["attempts"], saved["attempts"])
                self.assertEqual(run["dispatches"], saved["dispatches"])
                self.assertEqual([line for line in event_log.read_text().splitlines()
                                  if json.loads(line)["event"].startswith("dispatch_")], before)
                self.assertEqual(run["pending_directive"], saved["pending_directive"])


class ReviseTests(DecideCase):
    def test_revise_without_instruction_unready_selection_or_no_change_is_invalid(self):
        variants = {
            "no instruction": revise(selected="a", updates=[refine("a")]),
            "unready selection": revise(selected="b", instruction="do b", updates=[refine("a")]),
            "no change": revise(selected="a", instruction="do a", updates=[]),
        }
        for name, bad in variants.items():
            with self.subTest(name=name):
                self.setUp()

                def decide(script, trigger, packet, bad=bad):
                    if trigger["kind"] == "task" and blocked_by_task(trigger["feedback"]):
                        return revise(selected="a", instruction="continue a", updates=[refine("a")]) \
                            if "previous_invalid" in packet else bad
                    return None
                script = Script(decide, block_first("a"))
                engine = self.engine(script)
                result = engine.start("one", {"tasks": [task("a"), task("b", ["a"])]})
                self.assertEqual(result["status"], "completed")
                entries = self.commander_entries(result)
                self.assertEqual([d["status"] for d in entries], ["invalid", "completed"])
                self.assertEqual(len(result["plan_history"]), 2)
                # The invalid revision left no plan file of its own.
                self.assertEqual(sorted(p.name for p in (engine.directory / "plans").iterdir()),
                                 ["revision-0.json", "revision-1.json"])
                self.assertEqual(read_json(Path(result["plan_history"][1]["artifact"]))["source"]["dispatch_id"],
                                 entries[1]["id"])


class AskTests(DecideCase):
    def ask_on_blocker(self, script, trigger, packet):
        if trigger["kind"] != "task" or not blocked_by_task(trigger["feedback"]):
            return None
        if "operator_answer" not in packet:
            return ask()
        return revise(selected="a", instruction="continue a", updates=[refine("a")])

    def test_answered_question_reaches_the_next_decide_including_its_redo(self):
        summary = ("Keep the documented interface. " + "x" * 4000)[:4000]
        self.assertEqual(len(summary), 4000)

        def decide(script, trigger, packet):
            if trigger["kind"] != "task" or not blocked_by_task(trigger["feedback"]):
                return None
            if "operator_answer" not in packet:
                return ask()
            if "previous_invalid" not in packet:
                return revise(selected="a", updates=[refine("a")])  # no instruction: invalid, redone
            return revise(selected="a", instruction="continue a", updates=[refine("a")])
        script = Script(decide, block_first("a"))
        engine = self.engine(script)
        with self.assertRaises(HarnessError) as caught:
            engine.start("ask", {"tasks": [task("a"), task("b", ["a"])]})
        run = self.state(engine)
        assert_stop(self, caught.exception, "operator_decision", "answer_required",
                    data={"request_kind": "commander"},
                    source={"request_id": run["decision_requests"][-1]["id"], "task_id": "a"})
        request = run["decision_requests"][-1]
        self.assertEqual((request["kind"], request["source_task_id"], request["task_id"]), ("commander", "run", "a"))
        # The listed exit (row operator-answer): resume RUN --operator-decision FILE.
        walk_exit(self, engine.directory, ("operator_decision", "answer_required"), backend=script,
                  fill={"FILE": self.answer(run, summary=summary)}, expect_status="completed")
        decides = script.of("commander", "decide")
        self.assertEqual(len(decides), 3)
        for call in decides[1:]:
            self.assertEqual(call["packet"]["operator_answer"]["summary"], summary)
            self.assertEqual(call["packet"]["operator_answer"]["request_id"], request["id"])
        self.assertIn("previous_invalid", decides[2]["packet"])

    def test_unanswered_question_blocks_every_dispatch_even_after_budget_increases(self):
        script = Script(self.ask_on_blocker, block_first("a"))
        engine = self.engine(script)
        with self.assertRaises(HarnessError) as caught:
            engine.start("ask", {"tasks": [task("a"), task("b")]})
        run = self.state(engine)
        assert_stop(self, caught.exception, "operator_decision", "answer_required",
                    data={"request_kind": "commander"},
                    source={"request_id": run["decision_requests"][-1]["id"], "task_id": "a"})
        count = len(script.calls)
        for raise_budgets in (False, True):
            limits = {
                "max_agent_dispatches": run["config_snapshot"]["runtime"]["max_agent_dispatches"] + 10,
                "task_attempts.a": run["config_snapshot"]["runtime"]["max_attempts"] + 2,
            } if raise_budgets else {}
            with self.subTest(raise_budgets=raise_budgets):
                with self.assertRaises(HarnessError) as caught:
                    self.engine(script).resume(run["id"], **self.raise_resume_limits(limits))
                assert_stop(self, caught.exception, "operator_decision", "answer_required",
                            data={"request_kind": "commander"},
                            source={"request_id": run["decision_requests"][-1]["id"], "task_id": "a"})
            self.assertEqual(len(script.calls), count)
            self.assertEqual(self.state(engine)["agent_dispatches"], run["agent_dispatches"])

    def test_stop_answer_blocks_until_it_is_revised_to_continue(self):
        script = Script(self.ask_on_blocker, block_first("a"))
        engine = self.engine(script)
        with self.assertRaises(HarnessError) as caught:
            engine.start("ask", {"tasks": [task("a"), task("b", ["a"])]})
        run = self.state(engine)
        assert_stop(self, caught.exception, "operator_decision", "answer_required",
                    data={"request_kind": "commander"},
                    source={"request_id": run["decision_requests"][-1]["id"], "task_id": "a"})
        request = run["decision_requests"][-1]
        # The answer exit with a stop answer saves it and stops (exit 3) without a model call.
        count = len(script.calls)
        stopped = walk_exit(self, engine.directory, ("operator_decision", "answer_required"), backend=script,
                            fill={"FILE": self.answer(run, "stop", "Not now.")}, expect_code=3, expect_status="blocked")
        self.assertEqual((stopped["stop"]["reason"], len(script.calls)), ("operator_stopped", count))
        with self.assertRaises(HarnessError) as caught:
            self.engine(script).resume(run["id"])
        assert_stop(self, caught.exception, "operator_decision", "operator_stopped",
                    data={"request_kind": "commander"},
                    source={"request_id": request["id"], "task_id": "a"})
        self.assertEqual(len(script.calls), count)
        run = self.state(engine)
        # The listed exit (row operator-stopped): a new continue answer for the same request.
        walk_exit(self, engine.directory, ("operator_decision", "operator_stopped"), backend=script,
                  fill={"FILE": self.answer(run, request=request)}, expect_status="completed")
        self.assertEqual(len(script.of("commander", "decide")), 2)

    def test_malformed_question_still_registers_and_stops_without_redo(self):
        variants = {
            "operations": {**ask(), "new_tasks": [task("z")]},
            "long": ask("Q" * 5000),
            "number": {**ask(), "reason": 7},
            "missing field": {**ask(), "updates": None},
        }
        for name, value in variants.items():
            with self.subTest(name=name):
                self.setUp()

                def decide(script, trigger, packet, value=value):
                    if trigger["kind"] == "task" and blocked_by_task(trigger["feedback"]):
                        return value
                    return None
                script = Script(decide, block_first("a"))
                engine = self.engine(script)
                if name == "missing field":
                    original = script.decide
                    script.decide = lambda s, t, p: (lambda v: v and {k: x for k, x in v.items() if x is not None})(original(s, t, p))
                    apply = script._apply

                    def drop(backend, kwargs, packet, result):
                        apply(backend, kwargs, packet, result)
                        if kwargs["role"] == "commander" and result.get("action") == "ask":
                            result.pop("updates", None)
                    script.change = drop
                with self.assertRaises(HarnessError) as caught:
                    engine.start("ask", {"tasks": [task("a"), task("b", ["a"])]})
                run = self.state(engine)
                assert_stop(self, caught.exception, "operator_decision", "answer_required",
                            data={"request_kind": "commander"},
                            source={"request_id": run["decision_requests"][-1]["id"], "task_id": "a"})
                entry = self.commander_entries(run)[-1]
                self.assertEqual(entry["status"], "invalid_asked")
                self.assertTrue(entry["error"])
                self.assertEqual(len(script.of("commander", "decide")), 1)
                request = run["decision_requests"][-1]
                self.assertEqual(request["kind"], "commander")
                self.assertEqual(request["source"]["dispatch_id"], entry["id"])
                if name in ("long", "number"):
                    self.assertIn("Read the bound original result", request["question"])
                self.engine(script).load_run(run["id"])

    def test_planning_question_keeps_the_plan_empty_until_the_answered_decide(self):
        def decide(script, trigger, packet):
            if trigger["kind"] == "plan":
                if "operator_answer" not in packet:
                    return ask("Which module should own the parser?")
                return revise(reason="plan", new_tasks=[task("a")])
            return None
        script = Script(decide)
        engine = self.engine(script)
        with self.assertRaises(HarnessError) as caught:
            engine.start("plan it", pause_after_plan=True)
        run = self.state(engine)
        assert_stop(self, caught.exception, "operator_decision", "answer_required",
                    data={"request_kind": "commander"},
                    source={"request_id": run["decision_requests"][-1]["id"], "task_id": "final"})
        self.assertEqual((run["tasks"], run["original_tasks"], run["plan_history"]), ([], [], []))
        # Approving a plan does not answer the question that precedes it: no plan is published yet,
        # so the approval is refused before any write and without a model call.
        raw, calls = (engine.directory / "state.json").read_bytes(), len(script.of("commander", "decide"))
        with self.assertRaises(HarnessError) as caught:
            self.engine(script).resume(run["id"], approve_plan="proposal_" + "0" * 64)
        self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]), ("invalid_input", "plan_not_awaiting"))
        self.assertEqual(((engine.directory / "state.json").read_bytes(), len(script.of("commander", "decide"))), (raw, calls))
        paused = self.engine(script).resume(run["id"], operator_decision=[self.answer(run)])
        self.assertEqual(paused["status"], "awaiting_approval")
        self.assertNotIn("pending_directive", paused)
        self.assertIsNone(paused.get("current_task"))
        result = approve_first_plan(self.engine(script), run["id"])
        self.assertEqual(result["status"], "completed")
        decides = script.of("commander", "decide")
        self.assertEqual(decides[1]["packet"]["trigger"]["kind"], "plan")
        self.assertIn("operator_answer", decides[1]["packet"])
        plan = read_json(engine.directory / "plans" / "revision-0.json")
        self.assertEqual(plan["source"]["dispatch_id"], self.commander_entries(result)[1]["id"])
        self.assertEqual(result["original_tasks"], [task("a")])


class FinalStageTests(DecideCase):
    def test_final_rejection_is_decided_with_a_corrective_task_that_archives(self):
        def decide(script, trigger, packet):
            if trigger["kind"] == "final":
                return revise(reason="Fix the final finding", selected="fix", instruction="Fix the edge case",
                              new_tasks=[task("fix", ["a"], paths=["a.txt"])])
            return None

        def work(script, tid, n, kwargs, result):
            if tid == "fix":
                (kwargs["cwd"] / "fix.txt").unlink()
                (kwargs["cwd"] / "a.txt").write_text("a fixed\n")
                result["evidence"] = ["a.txt"]
                for claim in result.get("repair_claims", {}).values():
                    claim["evidence_paths"] = ["a.txt"]
        script = Script(decide, work, reject_first("final"))
        engine = self.engine(script)
        result = engine.start("final", {"tasks": [task("a")]})
        self.assertEqual(result["status"], "completed")
        decides = script.of("commander", "decide")
        self.assertEqual([c["packet"]["trigger"]["kind"] for c in decides], ["final"])
        self.assertEqual(read_json(engine.directory / "plans" / "revision-1.json")["candidate"], "archive")
        self.assertEqual(len(script.of("reviewer", "final_review")), 2)
        self.assertEqual([r["status"] for r in result["final_history"]], ["rejected", "approved"])


class PlanCapacityTests(DecideCase):
    HUGE = "x" * 120000

    def assert_redone_for_capacity(self, engine, script):
        entries = self.commander_entries(self.state(engine))
        self.assertEqual(entries[0]["status"], "invalid")
        self.assertIn("计划的整体审阅必要上下文", entries[0]["error"])
        self.assertIn("最大的字段", entries[0]["error"])
        redo = next(c for c in script.of("commander") if "previous_invalid" in c["packet"])
        self.assertIn("计划的整体审阅必要上下文", redo["packet"]["previous_invalid"]["error"])
        self.assertEqual(entries[1]["retry_of"], entries[0]["id"])

    def test_oversized_model_plan_is_invalid_and_redone(self):
        def decide(script, trigger, packet):
            if trigger["kind"] == "plan":
                big = task("a", description=self.HUGE)
                return revise(reason="plan", new_tasks=[task("a")] if "previous_invalid" in packet else [big])
            return None
        script = Script(decide)
        engine = self.engine(script)
        result = engine.start("plan")
        self.assertEqual(result["status"], "completed")
        self.assert_redone_for_capacity(engine, script)
        self.assertEqual(result["original_tasks"], [task("a")])

    def test_oversized_revision_is_invalid_and_redone(self):
        def decide(script, trigger, packet):
            if trigger["kind"] == "task" and blocked_by_task(trigger["feedback"]):
                if "previous_invalid" in packet:
                    return revise(selected="a", instruction="continue a", updates=[refine("a")])
                return revise(selected="a", instruction="continue a", updates=[refine("a")],
                              new_tasks=[task("big", paths=["a.txt"], description=self.HUGE)])
            return None
        script = Script(decide, block_first("a"))
        engine = self.engine(script)
        result = engine.start("revise", {"tasks": [task("a")]})
        self.assertEqual(result["status"], "completed")
        self.assert_redone_for_capacity(engine, script)
        self.assertEqual(len(result["plan_history"]), 2)

    def test_oversized_supplied_plan_stops_without_a_model_call(self):
        script = Script()
        engine = self.engine(script)
        with self.assertRaises(HarnessError) as caught:
            engine.start("supplied", {"tasks": [task("a", description=self.HUGE)]})
        assert_stop(self, caught.exception, "budget", "context_capacity",
                    data={"limit_key": "context_chars", "scope": "final_review"})
        self.assertEqual(script.calls, [])

    def assert_unreadable_original_leaves_the_estimate_first(self, value):
        """A judged, unlanded original that cannot be read: telling whether it is a kept revise fails, so the
        scheduler's estimate of the registered plan runs first, as without that check, and its stop is the run's."""
        if os.geteuid() == 0:
            self.skipTest("root reads a file of mode 000")
        script = Script(lambda script, trigger, packet: value)
        engine = self.engine(script)
        crash, state = crash_after_save(engine, judged_decide)
        with crash, self.assertRaises(KeyboardInterrupt):
            engine.start("replay", {"tasks": [task("a"), task("b")]})
        self.assertTrue(state["fired"])
        saved = self.state(engine)
        self.assertEqual(saved["attempts"], {})
        receipt = saved["commander_receipts"][KEY]
        original = Path(receipt["artifact"])
        content = original.read_bytes()
        self.assertEqual(json.loads(content)["action"], value["action"])
        # Granted worker commands make the registered plan's whole-run review input overflow the budget.
        self.config.data["permissions"]["worker_commands"] = [
            {"cwd": ".", "argv": ["probe", str(index), "x" * 1000]} for index in range(100)]
        mode = original.stat().st_mode
        original.chmod(0)
        self.addCleanup(original.chmod, mode)
        calls = len(script.calls)
        resumed = self.engine(script)
        estimate = resumed.services.packets.preflight_final_context
        with mock.patch.object(resumed.services.packets, "preflight_final_context", wraps=estimate) as estimated:
            with self.assertRaises(HarnessError) as caught:
                resumed.resume(saved["id"])
        original.chmod(mode)
        run = self.state(engine)
        self.assertEqual((run["stop"]["kind"], run["stop"]["reason"]), ("budget", "context_capacity"))
        self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]), ("budget", "context_capacity"))
        self.assertEqual((estimated.call_count, len(script.calls)), (1, calls))
        self.assertEqual((run["commander_receipts"], run["attempts"]), (saved["commander_receipts"], {}))
        self.assertEqual(original.read_bytes(), content)

    def test_an_unreadable_judged_implement_leaves_the_estimate_first(self):
        self.assert_unreadable_original_leaves_the_estimate_first(implement("a"))

    def test_an_unreadable_judged_revise_leaves_the_estimate_first(self):
        self.assert_unreadable_original_leaves_the_estimate_first(
            revise(selected="a", instruction="do a", new_tasks=[task("c")]))


class ReservedNameTests(DecideCase):
    def test_reserved_names_in_model_plans_and_revisions_are_invalid_and_redone(self):
        for stage, name in (("plan", "run"), ("revise", "final")):
            with self.subTest(stage=stage):
                self.setUp()

                def decide(script, trigger, packet, stage=stage, name=name):
                    retry = "previous_invalid" in packet
                    if trigger["kind"] == "plan" and stage == "plan":
                        return revise(reason="plan", new_tasks=[task("a" if retry else name, paths=["a.txt"])])
                    if trigger["kind"] == "task" and stage == "revise" and blocked_by_task(trigger["feedback"]):
                        extra = [] if retry else [task(name, paths=["a.txt"])]
                        return revise(selected="a", instruction="continue a", updates=[refine("a")], new_tasks=extra)
                    return None
                script = Script(decide, block_first("a") if stage == "revise" else None)
                engine = self.engine(script)
                result = engine.start("reserved", None if stage == "plan" else {"tasks": [task("a")]})
                self.assertEqual(result["status"], "completed")
                entries = self.commander_entries(result)
                self.assertEqual([d["status"] for d in entries[:2]], ["invalid", "completed"])
                self.assertIn("保留名", entries[0]["error"])
                self.assertNotIn(name, {t["id"] for t in result["tasks"]})


class FoldedIdTests(DecideCase):
    """IDs equal under harness.util.fold_name (one evidence directory on a case-insensitive filesystem)
    take the path of an exact duplicate ID, judged by name on every platform."""

    def test_model_plan_with_ids_equal_after_folding_is_invalid_and_redone(self):
        outcomes = {}
        for twin in ("a", "A"):
            with self.subTest(twin=twin):
                self.setUp()

                unpublished = []

                def decide(script, trigger, packet, twin=twin, unpublished=unpublished):
                    if trigger["kind"] == "plan":
                        if "previous_invalid" in packet:  # the redo starts right after the invalid plan was judged
                            run = self.state(engine)
                            unpublished.append((run["plan_history"], run["tasks"], "pending_revision" in run,
                                                (engine.directory / "plans" / "revision-0.json").exists()))
                        second = "b" if "previous_invalid" in packet else twin
                        return revise(reason="plan", new_tasks=[task("a"), task(second, deps=["a"], paths=["b.txt"])])
                    return None
                engine = self.engine(Script(decide))
                result = engine.start("folded", None)
                self.assertEqual(result["status"], "completed")
                self.assertEqual(unpublished, [([], [], False, False)])
                entries = self.commander_entries(result)
                self.assertIn(repr(["a", twin]), entries[0]["error"])
                self.assertEqual(([t["id"] for t in result["tasks"]], len(result["plan_history"])), (["a", "b"], 1))
                outcomes[twin] = ([d["status"] for d in entries], "invalid_output" in entries[0], result["status"])
        self.assertEqual(outcomes["A"], (["invalid", "completed"], True, "completed"))
        self.assertEqual(outcomes["A"], outcomes["a"])

    def test_revision_adding_an_id_equal_after_folding_publishes_no_revision(self):
        # A new task folds to the accepted a or to the unaccepted current b, or two new tasks fold to each other;
        # the same IDs with exact spellings are the controls.
        outcomes = {}
        for names, clash in ((("A",), ["a", "A"]), (("B",), ["b", "B"]), (("c", "C"), ["c", "C"]),
                             (("a",), ["a", "a"]), (("b",), ["b", "b"]), (("c", "c"), ["c", "c"])):
            with self.subTest(names=names):
                self.setUp()

                def decide(script, trigger, packet, names=names):
                    if trigger["kind"] == "task" and blocked_by_task(trigger["feedback"]):
                        return revise(selected="b", instruction="continue b",
                                      new_tasks=[task(name, paths=["b.txt"]) for name in names])
                    return None
                engine = self.engine(Script(decide, block_first("b")))
                with self.assertRaises(HarnessError) as caught:
                    engine.start("folded", {"tasks": [task("a"), task("b", deps=["a"])]})
                assert_stop(self, caught.exception, "invalid_output", "redo_exhausted",
                            data={"role": "commander"},
                            source={"task_id": "run", "dispatch_id": self.commander_entries(self.state(engine))[-1]["id"]})
                run = self.state(engine)
                entries = self.commander_entries(run)
                self.assertTrue(all(repr(clash) in d["error"] for d in entries))
                self.assertEqual((list(run["accepted"]), [t["id"] for t in run["tasks"]], len(run["plan_history"])),
                                 (["a"], ["a", "b"], 1))
                self.assertNotIn("pending_revision", run)
                self.assertFalse((engine.directory / "plans" / "revision-1.json").exists())
                outcomes[names] = ((run["stop"]["kind"], run["stop"]["reason"]), [d["status"] for d in entries])
        self.assertEqual(outcomes[("A",)], (("invalid_output", "redo_exhausted"), ["invalid", "invalid"]))
        for names, value in outcomes.items():
            self.assertEqual(value, outcomes[("A",)], names)


class BudgetConfigTests(DecideCase):
    def test_removed_budget_keys_are_unknown_keys(self):
        from harness.config import Config
        text = (Path(__file__).resolve().parents[1] / "harness.toml").read_text()
        self.assertIn("max_attempts = 5", text)
        self.assertEqual(Config.load(Path(__file__).resolve().parents[1] / "harness.toml").data["runtime"]["max_attempts"], 5)
        for key in ("max_replans", "max_final_attempts", "max_tasks"):
            with self.subTest(key=key):
                path = self.outside / f"{key}.toml"
                path.write_text(text.replace("[runtime]\n", f"[runtime]\n{key} = 3\n", 1))
                with self.assertRaises(HarnessError) as raised:
                    Config.load(path)
                self.assertIn(f"runtime.{key}", str(raised.exception))
                self.assertIn(str(path.resolve()), str(raised.exception))

    def test_attempt_limit_names_the_key_its_value_and_the_used_attempts_before_any_decide(self):
        self.config.data["runtime"]["max_attempts"] = 1
        script = Script(work=block_first("a"))
        engine = self.engine(script)
        data = {"limit_key": "task_attempts.a", "limit": 1, "limit_value": 2, "used": 1}
        source = {"task_id": "a"}
        with self.assertRaises(HarnessError) as caught:
            engine.start("limit", {"tasks": [task("a")]})
        self.assertEqual(script.of("commander"), [])
        assert_stop(self, caught.exception, "budget", "task_attempts", data=data, source=source)
        self.assertEqual(self.state(engine)["stop"], stops.of(caught.exception))
        # The selected worker's attempt is checked again where it starts.
        resumed = self.engine(Script())
        resumed.load_run(engine.run["id"])
        with self.assertRaises(HarnessError) as raised:
            resumed.services.tasks.task_attempt(resumed.run["tasks"][0], {"selected_task": "a", "action": "implement",
                                                                          "instruction": None})
        assert_stop(self, raised.exception, "budget", "task_attempts", data=data, source=source)


class LedgerLinkTests(DecideCase):
    def paused(self):
        script = Script()
        engine = self.engine(script)
        engine.start("links", {"tasks": [task("a"), task("b")]}, step=True)
        return engine, script

    def assert_load_rejects(self, engine, state):
        path = engine.directory / "state.json"
        write_json(path, state)
        before = path.read_bytes()
        with self.assertRaises(HarnessError) as caught:
            self.engine(Script()).resume(state["id"])
        stop = stops.of(caught.exception)
        self.assertEqual((stop["kind"], stop["reason"]), ("evidence", "load_integrity"))
        self.assertEqual(path.read_bytes(), before)

    def test_plan_references_and_directive_links_are_checked_at_load(self):
        engine, script = self.paused()
        saved = self.state(engine)
        reference = {"revision": 1, "artifact": str(engine.directory / "plans" / "revision-1.json"),
                     "artifact_digest": "0" * 64}
        cases = {
            "wrong revision": {"pending_revision": {**reference, "revision": 2}},
            "extra key": {"pending_revision": {**reference, "tasks": []}},
            "beside directive": {"pending_revision": reference, "current_task": "b", "pending_directive": {
                "directive": {"selected_task": "b", "action": "implement", "instruction": "do b"},
                "snapshot_digest": "0" * 64}},
            "history path": {"plan_history": [{**saved["plan_history"][0], "artifact": "/tmp/elsewhere.json"}]},
            "history digest": {"plan_history": [{**saved["plan_history"][0], "artifact_digest": "XYZ"}]},
            "history tasks": {"plan_history": [{**saved["plan_history"][0], "tasks": saved["tasks"]}]},
            "directive revision": {"current_task": "b", "pending_directive": {
                "directive": {"selected_task": "b", "action": "implement", "instruction": "do b"},
                "snapshot_digest": "0" * 64, "revision": 3}},
            "directive task": {"current_task": "a", "pending_directive": {
                "directive": {"selected_task": "b", "action": "implement", "instruction": "do b"},
                "snapshot_digest": "0" * 64}},
        }
        for name, change in cases.items():
            with self.subTest(case=name):
                self.assert_load_rejects(engine, {**copy.deepcopy(saved), **change})

    def test_directive_sources_must_name_an_earlier_decide_at_load(self):
        from harness.recovery import snapshot_digest
        engine, script = self.paused()
        saved = self.state(engine)
        current = snapshot_digest(engine.context.snapshot())
        decide = self.commander_entries(saved)[0]
        worker = next(d for d in saved["dispatches"] if d["role"] == "worker")
        reviewer = next(d for d in saved["dispatches"] if d["role"] == "reviewer")
        self.assertEqual(worker["directive_source"], {"dispatch_id": decide["id"], "action": "implement", "reason": ""})
        good = {"dispatch_id": decide["id"], "action": "implement", "reason": "b next"}

        def pending(source):
            state = copy.deepcopy(saved)
            state["current_task"] = "b"
            state["pending_directive"] = {"directive": {"selected_task": "b", "action": "implement", "instruction": "do b"},
                                          "snapshot_digest": current, "source": source}
            return state

        def on_entry(ident, source):
            state = copy.deepcopy(saved)
            next(d for d in state["dispatches"] if d["id"] == ident)["directive_source"] = source
            return state
        cases = {
            "pending extra key": pending({**good, "revision": 1}),
            "pending action": pending({**good, "action": "ask"}),
            "pending reason type": pending({**good, "reason": None}),
            "pending reason length": pending({**good, "reason": "x" * 4001}),
            "pending names a worker": pending({**good, "dispatch_id": worker["id"]}),
            "worker names a review": on_entry(worker["id"], {**good, "dispatch_id": reviewer["id"]}),
            "worker names no dispatch": on_entry(worker["id"], {**good, "dispatch_id": "missing"}),
            "on a review": on_entry(reviewer["id"], good),
        }
        for name, state in cases.items():
            with self.subTest(case=name):
                self.assert_load_rejects(engine, state)
        # One ledger with a later decide: only the order of the worker's source changes between the two.
        def naming(ident):
            state = on_entry(worker["id"], {**good, "dispatch_id": ident})
            state["dispatches"].append({**copy.deepcopy(decide), "id": "later-decide"})
            return state
        write_json(engine.directory / "state.json", naming(decide["id"]))
        self.engine(Script()).load_run(saved["id"])
        with self.subTest(case="worker names a later decide"):
            self.assert_load_rejects(engine, naming("later-decide"))
        # The same shape with a decide's dispatch loads and reaches its worker.
        write_json(engine.directory / "state.json", pending(good))
        result = self.engine(script).resume(saved["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(next(d for d in result["dispatches"] if d["role"] == "worker" and d["task_id"] == "b")["directive_source"], good)

    def test_redo_link_cannot_name_a_held_proposal(self):
        def decide(script, trigger, packet):
            if trigger["kind"] == "task" and blocked_by_task(trigger["feedback"]):
                return revise(selected="z", instruction="do z", new_tasks=[task("z")],
                              updates=[refine("a", deps=["z"])])
            return None
        script = Script(decide, block_first("a"))
        engine = self.engine(script)
        with self.assertRaises(HarnessError) as caught:
            engine.start("scope", {"tasks": [task("a")]})
        assert_stop(self, caught.exception, "scope_extension", "revision",
                    data={"gaps": {"z": ["z.txt"]}})
        saved = self.state(engine)
        held = self.commander_entries(saved)[-1]
        self.assertEqual((held["status"], saved["stop"]["data"]["gaps"]), ("completed", {"z": ["z.txt"]}))
        # A held proposal was judged valid: no redo may name it.
        redo = {**copy.deepcopy(held), "id": "fabricated-redo", "retry_of": held["id"], "status": "completed"}
        state = copy.deepcopy(saved)
        state["dispatches"].append(redo)
        self.assert_load_rejects(engine, state)


class InterfaceTests(DecideCase):
    def test_retry_stopped_option_no_longer_exists(self):
        import contextlib
        import io
        from harness.cli import main
        engine = self.engine(Script(work=block_first("a"), decide=lambda s, t, p: ask() if t["kind"] == "task" and t["feedback"] else None))
        with self.assertRaises(HarnessError):
            engine.start("cli", {"tasks": [task("a")]})
        before = (engine.directory / "state.json").read_bytes()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
            main(["--repo", str(self.repo), "resume", engine.run["id"], "--retry-stopped", "final"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("--retry-stopped", stderr.getvalue())
        self.assertEqual((engine.directory / "state.json").read_bytes(), before)


class FieldReplayTests(DecideCase):
    """The field run's seven commander replans, replayed as decide calls (spec 17.4).

    a: review rejects -> ask -> answer -> command-only revise (R1, R2)
    b: worker task blocker -> command-only revise (R3)
    c: worker task blocker -> ask -> answer -> command-only revise (R4, R5)
    d: review rejects -> ask -> answer -> command-only revise (R6, R7)
    """

    def test_seven_replans_need_eight_decides_and_three_questions(self):
        chain = [task("a"), task("b", ["a"]), task("c", ["b"]), task("d", ["c"])]
        asking, revised_ids = {"a", "c", "d"}, set()

        def decide(script, trigger, packet):
            if trigger["kind"] == "plan":
                return revise(reason="plan", new_tasks=chain)
            if trigger["kind"] != "task":
                return None
            tid = trigger.get("current_task") or trigger["ready"][0]
            feedback = trigger.get("feedback")
            needs = tid not in revised_ids and (rejected(feedback) or blocked_by_task(feedback))
            if needs and tid in asking and "operator_answer" not in packet:
                return ask(f"question about {tid}")
            if needs:
                revised_ids.add(tid)
                return revise(reason=f"refine {tid}", selected=tid, instruction=f"continue {tid}", updates=[refine(tid)])
            return implement(tid)
        script = Script(decide, block_first("b", "c"), reject_first("a", "d"))
        engine = self.engine(script)
        stopped_tasks = []
        try:
            engine.start("replay")
        except HarnessError as error:
            request = self.state(engine)["decision_requests"][-1]
            assert_stop(self, error, "operator_decision", "answer_required",
                        data={"request_kind": "commander"},
                        source={"request_id": request["id"], "task_id": "a"})
            stopped_tasks.append(request["task_id"])
        for _ in range(6):
            run = self.state(engine)
            if run["status"] == "completed":
                break
            try:
                self.engine(script).resume(run["id"], operator_decision=[self.answer(run)])
            except HarnessError as error:
                request = self.state(engine)["decision_requests"][-1]
                assert_stop(self, error, "operator_decision", "answer_required",
                            data={"request_kind": "commander"},
                            source={"request_id": request["id"], "task_id": request["task_id"]})
                stopped_tasks.append(request["task_id"])
        run = self.state(engine)
        self.assertEqual(run["status"], "completed")
        self.assertEqual(stopped_tasks, ["a", "c", "d"])
        self.assertEqual(len(script.of("commander", "decide")), 8)
        self.assertEqual(len(script.calls), 23)
        self.assertEqual(len(run["plan_history"]), 5)
        self.assertEqual({r["kind"] for r in run["decision_requests"]}, {"commander"})
