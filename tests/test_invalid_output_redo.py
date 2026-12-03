"""One rule for invalid model output: vetoes bind, the rest is redone once (spec-B3)."""
import copy
import hashlib
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from harness import dispatch, git, stops
from harness.adapters import CLIBackend, DemoBackend, UndecodableOutput
from harness.dispatch import Dispatcher
from harness.memory import Memory
from harness.util import HarnessError, read_json, write_json
from test_dispatch_events import DISPATCH_EVENTS, events
from test_engine_repairs import RecordingBackend
from test_harness import RepoCase, ROOT, assert_stop, continues_without_stop, walk_exit
from test_runtime_changes import READ_ONLY, ScriptedBackend, decided, finding, finding_key, set_review, trigger_kind, update
from test_runtime_changes import revised as revised_
from test_review_conflicts import accept_conflict
from test_worker_return_recovery import stub_provider_clis

REVIEW_KEY = "reviewer:review:greet"


def plan():
    return read_json(ROOT / "examples" / "plan.json")


def calls(backend, role=None, kind=None):
    return [call for call in backend.calls
            if (role is None or call["role"] == role) and (kind is None or call["kind"] == kind)]


def decides(backend, trigger=None):
    return [call for call in backend.calls if call["role"] == "commander"
            and (trigger is None or call["packet"]["trigger"]["kind"] == trigger)]


def worker_task_blocker(packet):
    feedback = packet["trigger"].get("feedback") or {}
    return (feedback.get("worker") or {}).get("blocker_kind") == "task" or "output_error" in feedback


def entries(run, role, kind=None):
    return [entry for entry in run["dispatches"] if entry.get("role") == role
            and (kind is None or entry.get("kind") == kind) and entry.get("invoked")]


def exit_number(state, command):
    """The saved stop's exit that is exactly ``command``: exits are chosen by command, never by position."""
    exits = stops.project_ledger(read_json(state))["exits"]
    if command not in exits:
        raise AssertionError(f"{command!r} is not a listed exit: {exits}")
    return exits.index(command)


def budget_facts(run):
    """The saved task_attempts stop's key, limit and used work attempts."""
    data = run["stop"]["data"]
    return data["limit_key"], data["limit"], data["used"]


def capped(limit):
    """Fail loudly instead of looping if a redo is never bounded."""
    def guard(backend, kwargs, packet):
        if len(backend.calls) > limit:
            raise AssertionError("unbounded model calls")
    return guard


def bounded_judgments(limit):
    """Fail loudly if one returned review is judged again and again without a new call."""
    from harness.receipts import ResultReceipts
    original, seen = ResultReceipts.review_judgment, []

    def judge(*args, **kwargs):
        seen.append(1)
        if len(seen) > limit:
            raise AssertionError("unbounded review judgments")
        return original(*args, **kwargs)
    return patch.object(ResultReceipts, "review_judgment", autospec=True, side_effect=judge)


class ReviewRedoTests(RepoCase):
    def test_invalid_approval_is_redone_once_by_a_fresh_dispatch(self):
        seen = []

        def change(backend, kwargs, packet, result):
            if kwargs["kind"] != "review":
                return
            reviews = calls(backend, "reviewer", "review")
            if len(reviews) == 1:
                result["summary"] = "x" * 4001
            else:
                first = entries(engine.run, "reviewer", "review")[0]
                seen.append((first["status"], dict(engine.run["review_receipts"][REVIEW_KEY]), packet["previous_invalid"]))

        backend = RecordingBackend(change)
        engine = self.engine(backend)
        with bounded_judgments(10):
            run = engine.start("Implement greet", plan())
        self.assertEqual(run["status"], "completed")
        first, second = entries(run, "reviewer", "review")
        self.assertEqual((first["status"], second["status"]), ("invalid", "completed"))
        self.assertEqual(second["retry_of"], first["id"])
        self.assertNotIn("retry_of", first)
        requests = [request for request in backend.requests if request["kind"] == "review"]
        self.assertNotEqual(requests[0]["dispatch_id"], requests[1]["dispatch_id"])
        self.assertNotEqual(requests[0]["job"], requests[1]["job"])
        self.assertTrue(all(request["model"] == self.config.role("reviewer", run["commander"]) for request in requests))
        # One worker, two task reviews, one final review: the redo is billed.
        self.assertEqual(run["agent_dispatches"], 4)
        status, receipt, previous = seen[0]
        self.assertEqual(status, "invalid")
        self.assertEqual(receipt["dispatch_id"], second["id"])  # the first receipt was consumed
        original = Path(first["invalid_output"]["artifact"])
        self.assertEqual(previous["dispatch_id"], first["id"])
        self.assertEqual(previous["artifact_digest"], hashlib.sha256(original.read_bytes()).hexdigest())
        self.assertEqual(first["invalid_output"]["artifact_digest"], previous["artifact_digest"])
        self.assertLessEqual(len(previous["error"]), 2000)
        self.assertTrue(original.is_file())

    def test_two_invalid_outputs_stop_and_resume_is_a_new_request(self):
        state = {"bad": 2}

        def change(backend, kwargs, packet, result):
            if kwargs["kind"] == "review" and state["bad"]:
                state["bad"] -= 1
                result["summary"] = "x" * 4001

        backend = ScriptedBackend(change)
        backend.before_result = capped(12)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", plan())
        first, second = entries(engine.run, "reviewer", "review")
        assert_stop(self, caught.exception, "invalid_output", "redo_exhausted",
                    data={"role": "reviewer"}, source={"dispatch_id": second["id"], **second["invalid_output"]})
        self.assertNotIn("pending_acceptance", engine.run)
        self.assertEqual(engine.run["pending_task"]["stage"], "reviewing")
        self.assertNotIn(REVIEW_KEY, engine.run["review_receipts"])
        # The resumed call is a new request: no retry_of, the last invalid output as hint.
        state["bad"] = 1
        resumed = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            state["bad"] = 2
            resumed.resume(engine.run["id"])
        reviews = entries(resumed.run, "reviewer", "review")
        assert_stop(self, caught.exception, "invalid_output", "redo_exhausted",
                    data={"role": "reviewer"}, source={"dispatch_id": reviews[-1]["id"]})
        self.assertEqual(len(reviews), 4)
        self.assertNotIn("retry_of", reviews[2])
        self.assertEqual(reviews[3]["retry_of"], reviews[2]["id"])
        third_packet = calls(backend, "reviewer", "review")[2]["packet"]
        self.assertEqual(third_packet["previous_invalid"]["dispatch_id"], reviews[1]["id"])
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        reviews = entries(result, "reviewer", "review")
        self.assertEqual(len(reviews), 5)
        self.assertNotIn("retry_of", reviews[4])

    def test_invalid_rejection_is_redone_not_reworked(self):
        """A readable rejection over its bounds is invalid output: its blocking finding reaches no worker, the
        redo runs on the same candidate and no work attempt is spent. Its veto holds the redo's approval for the
        operator (review_conflicts); accepted, the run completes."""
        def change(backend, kwargs, packet, result):
            if kwargs["kind"] == "review" and len(calls(backend, "reviewer", "review")) == 1:
                set_review(result, [finding()], summary="x" * 4001)

        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", plan())
        run = accept_conflict(self, backend, engine, [entries(engine.run, "reviewer", "review")[0]["id"]])
        self.assertEqual(run["status"], "completed")
        first, second = entries(run, "reviewer", "review")
        self.assertEqual((first["status"], second["retry_of"]), ("invalid", first["id"]))
        self.assertEqual(second["snapshot_digest"], first["snapshot_digest"])
        self.assertEqual(run["attempts"], {"greet": 1})
        self.assertEqual(len(calls(backend, "worker")), 1)
        self.assertEqual([record["review_source"]["dispatch_id"] for record in run["review_history"]["greet"]],
                         [second["id"]])

    def test_structurally_invalid_reviews_are_redone_not_reworked(self):
        cases = {
            "missing summary": lambda result, packet: (set_review(result, [finding()]),
                                                       result.pop("summary")),
            "omitted dispositions": lambda result, packet: result.pop("finding_dispositions"),
            "extra key": lambda result, packet: result["finding_dispositions"].update(
                f9={"status": "resolved", "evidence": ["x"]}),
        }
        for name, damage in cases.items():
            with self.subTest(case=name):
                def change(backend, kwargs, packet, result, damage=damage, name=name):
                    if kwargs["kind"] != "review":
                        return
                    number = len(calls(backend, "reviewer", "review"))
                    if name == "missing summary":
                        if number == 1:
                            damage(result, packet)
                    elif number == 1:
                        set_review(result, [finding()])
                    elif number == 2:
                        damage(result, packet)

                backend = ScriptedBackend(change)
                backend.before_result = capped(20)
                engine = self.engine(backend)
                if name == "missing summary":
                    # Its blocking finding is a recognisable veto: the redo's approval waits for the operator.
                    with self.assertRaises(HarnessError):
                        engine.start("Implement greet", plan())
                    run = accept_conflict(self, backend, engine, [entries(engine.run, "reviewer", "review")[0]["id"]])
                else:
                    run = engine.start("Implement greet", plan())
                self.assertEqual(run["status"], "completed")
                reviews = entries(run, "reviewer", "review")
                invalid = [entry for entry in reviews if entry["status"] == "invalid"]
                self.assertEqual(len(invalid), 1)
                redo = reviews[reviews.index(invalid[0]) + 1]
                self.assertEqual(redo["retry_of"], invalid[0]["id"])
                self.assertTrue(Path(invalid[0]["invalid_output"]["artifact"]).is_file())
                history_ids = {record["dispatch_id"] for record in run["review_history"]["greet"]}
                self.assertNotIn(invalid[0]["id"], history_ids)

    def test_unresolved_required_finding_in_invalid_output_is_redone_on_its_batch(self):
        """An invalid output's open row neither reopens nor closes its finding: the redo is given the same batch
        on the same candidate, and only its valid answer counts."""
        def change(backend, kwargs, packet, result):
            if kwargs["kind"] != "review":
                return
            number = len(calls(backend, "reviewer", "review"))
            if number == 1:
                set_review(result, [finding()])
            elif number == 2:
                key = finding_key(packet, "edge-case")
                result["finding_dispositions"][key] = {"status": "open", "evidence": []}
                result["summary"] = "x" * 4001

        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", plan())
        # Its open row is a veto on its candidate: the redo's approval waits for the operator.
        run = accept_conflict(self, backend, engine, [entries(engine.run, "reviewer", "review")[1]["id"]])
        self.assertEqual(run["status"], "completed")
        first, second, third = entries(run, "reviewer", "review")
        self.assertEqual((second["status"], third["retry_of"]), ("invalid", second["id"]))
        self.assertEqual(third["snapshot_digest"], second["snapshot_digest"])
        packets = [call["packet"] for call in calls(backend, "reviewer", "review")]
        self.assertEqual(packets[2]["required_findings"], packets[1]["required_findings"])
        self.assertEqual([record["review_source"]["dispatch_id"] for record in run["review_history"]["greet"]],
                         [first["id"], third["id"]])
        self.assertEqual(run["attempts"], {"greet": 2})


class FinalReviewRedoTests(RepoCase):
    def test_invalid_final_rejection_is_redone_and_never_decided(self):
        """Whole-run rejections over their bounds are invalid output: redone once on the snapshot, then
        invalid_output/redo_exhausted; no rejection is recorded and no commander decides on them."""
        state = {"bad": 2}

        def change(backend, kwargs, packet, result):
            if kwargs["kind"] == "final_review" and state["bad"]:
                state["bad"] -= 1
                set_review(result, [finding()], summary="x" * 4001)

        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", plan())
        self.assertEqual((stops.of(caught.exception)["kind"], stops.of(caught.exception)["reason"]),
                         ("invalid_output", "redo_exhausted"))
        record, = engine.run["final_history"]
        self.assertEqual((record["status"], record["phase"]), ("running", "reviewing"))
        self.assertNotIn("review", record)
        self.assertIsNone(engine.run.get("feedback"))
        first, second = entries(engine.run, "reviewer", "final_review")
        self.assertEqual((first["status"], second["status"], second["retry_of"]), ("invalid", "invalid", first["id"]))
        self.assertEqual(decides(backend, "final"), [])
        # The resume is a new request on the same snapshot; its valid approval completes the attempt once the
        # operator accepts it past the two unresolved vetoes.
        with self.assertRaises(HarnessError):
            self.engine(backend).resume(engine.run["id"])
        run = accept_conflict(self, backend, engine, [first["id"], second["id"]])
        self.assertEqual(run["status"], "completed")
        self.assertEqual([item["status"] for item in run["final_history"]], ["approved"])
        self.assertEqual(run["final_history"][0]["snapshot_digest"], record["snapshot_digest"])
        self.assertEqual(decides(backend, "final"), [])

    def test_invalid_final_approval_is_redone_on_the_same_snapshot(self):
        for bad in (1, 2):
            with self.subTest(invalid_outputs=bad):
                state = {"bad": bad}

                def change(backend, kwargs, packet, result):
                    if kwargs["kind"] == "final_review" and state["bad"]:
                        state["bad"] -= 1
                        result["summary"] = "x" * 4001

                backend = ScriptedBackend(change)
                engine = self.engine(backend)
                if bad == 1:
                    run = engine.start("Implement greet", plan())
                else:
                    with self.assertRaises(HarnessError) as caught:
                        engine.start("Implement greet", plan())
                    assert_stop(self, caught.exception, "invalid_output", "redo_exhausted",
                                data={"role": "reviewer"}, source={"task_id": "final"})
                    record = engine.run["final_history"][-1]
                    self.assertEqual((record["status"], record["phase"]), ("running", "reviewing"))
                    run = self.engine(backend).resume(engine.run["id"])
                self.assertEqual(run["status"], "completed")
                self.assertEqual([record["status"] for record in run["final_history"]], ["approved"])
                self.assertEqual(len(calls(backend, "reviewer", "final_review")), bad + 1)


class CommanderRedoTests(RepoCase):
    def test_invalid_plan_is_redone(self):
        def change(backend, kwargs, packet, result):
            if trigger_kind(kwargs, packet) == "plan" and len(decides(backend, "plan")) == 1:
                result["new_tasks"].append(copy.deepcopy(result["new_tasks"][0]))

        backend = ScriptedBackend(change)
        run = self.engine(backend).start("Implement greet")
        self.assertEqual(run["status"], "completed")
        plans = entries(run, "commander", "decide")
        self.assertEqual([entry["status"] for entry in plans], ["invalid", "completed"])
        self.assertEqual(plans[1]["retry_of"], plans[0]["id"])
        self.assertEqual(len(run["original_tasks"]), 1)

    def test_invalid_selection_is_redone_before_the_worker(self):
        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker" and len(calls(backend, "worker")) == 1:
                result.update(status="blocked", blocker_kind="environment", blockers=["Docker stopped"])
            if kwargs["role"] == "commander" and len(decides(backend)) == 1:
                result["instruction"] = "x" * 4001

        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", plan())
        update = self.repo / "environment-update.json"
        worker = entries(engine.run, "worker")[0]
        assert_stop(self, caught.exception, "environment", "worker_blocked",
                    data={"invalid_output": False}, source={"task_id": "greet", "dispatch_id": worker["id"]})
        write_json(update, {"schema_version": 1, "task_id": "greet", "blocker_dispatch_id": worker["id"],
                            "summary": "Docker restarted"})
        run = self.engine(backend).resume(engine.run["id"], environment_update=update)
        self.assertEqual(run["status"], "completed")
        selections = entries(run, "commander", "decide")
        self.assertEqual([entry["status"] for entry in selections], ["invalid", "completed"])
        self.assertEqual(selections[1]["retry_of"], selections[0]["id"])
        self.assertEqual(len(entries(run, "worker")), 2)


class CommanderDecisionTests(RepoCase):
    def block_once(self, backend, kwargs, result):
        if kwargs["role"] == "worker" and len(calls(backend, "worker")) == 1:
            result.update(status="blocked", blocker_kind="task", blockers=["Clarify prerequisite"])

    def test_ask_is_a_veto_even_when_invalid(self):
        for case in ("operations_with_ask", "long_question"):
            with self.subTest(case=case):
                def change(backend, kwargs, packet, result, case=case):
                    self.block_once(backend, kwargs, result)
                    if trigger_kind(kwargs, packet) == "task":
                        if case == "operations_with_ask":
                            task = copy.deepcopy(packet["original_tasks"][0])
                            task.update(id="extra")
                            decided(result, "ask", reason="Operator must decide", new_tasks=[task])
                        else:
                            decided(result, "ask", reason="r" * 4001)

                backend = ScriptedBackend(change)
                engine = self.engine(backend)
                with self.assertRaises(HarnessError) as caught:
                    engine.start("Implement greet", plan())
                asked = entries(engine.run, "commander", "decide")
                self.assertEqual(len(asked), 1)
                self.assertEqual(asked[0]["status"], "invalid_asked")
                self.assertTrue(asked[0]["error"])
                requests = [r for r in engine.run["decision_requests"] if r["kind"] == "commander"]
                self.assertEqual(len(requests), 1)
                assert_stop(self, caught.exception, "operator_decision", "answer_required",
                            data={"request_kind": "commander"}, source={"task_id": "greet", "request_id": requests[0]["id"]})
                self.assertEqual(requests[0]["source"]["dispatch_id"], asked[0]["id"])
                before = len(backend.calls)
                with self.assertRaises(HarnessError) as caught:
                    self.engine(backend).resume(engine.run["id"])
                assert_stop(self, caught.exception, "operator_decision", "answer_required",
                            data={"request_kind": "commander"}, source={"task_id": "greet", "request_id": requests[0]["id"]})
                self.assertEqual(len(backend.calls), before)

    def test_update_rewriting_a_description_is_invalid_and_redone(self):
        # The task definition is fixed by its plan: an update that carries a description is invalid output.
        def change(backend, kwargs, packet, result):
            self.block_once(backend, kwargs, result)
            if trigger_kind(kwargs, packet) == "task" and worker_task_blocker(packet):
                row = update(packet["original_tasks"][0], commands=[READ_ONLY])
                if len(decides(backend)) == 1:
                    row["description"] = "Implement greet after clarification"
                revised_(result, packet, "Clarified", updates=[row])

        backend = ScriptedBackend(change)
        run = self.engine(backend).start("Implement greet", plan())
        self.assertEqual(run["status"], "completed")
        replans = entries(run, "commander", "decide")
        self.assertEqual([entry["status"] for entry in replans], ["invalid", "completed"])
        self.assertEqual(replans[1]["retry_of"], replans[0]["id"])
        # The redo followed the invalid decide directly; no worker ran on the rejected plan.
        roles = [call["role"] for call in backend.calls]
        first = roles.index("commander")
        self.assertEqual(roles[first:first + 2], ["commander", "commander"])
        self.assertEqual(len(run["plan_history"]), 2)
        self.assertEqual(run["tasks"][0]["description"], plan()["tasks"][0]["description"])
        self.assertEqual(run["tasks"][0]["required_commands"], [READ_ONLY])

    def test_out_of_scope_revision_is_held_without_redo(self):
        def change(backend, kwargs, packet, result):
            self.block_once(backend, kwargs, result)
            if trigger_kind(kwargs, packet) == "task" and worker_task_blocker(packet):
                task = copy.deepcopy(packet["original_tasks"][0])
                task.update(id="prepare", allowed_paths=["hello.py", "support.txt"])
                revised_(result, packet, "Add prerequisite", new_tasks=[task], selected="prepare",
                        updates=[update(packet["original_tasks"][0], deps=["prepare"])])

        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", plan())
        saved = read_json(engine.directory / "state.json")
        first = entries(saved, "commander", "decide")
        # Only scope is missing: held, not invalid output, never redone; the receipt stays.
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["status"], "completed")
        self.assertNotIn("invalid_output", first[0])
        assert_stop(self, caught.exception, "scope_extension", "revision",
                    data={"gaps": {"prepare": ["support.txt"]}}, source={"dispatch_id": first[0]["id"]})
        self.assertIn(f'resume {saved["id"]} --scope=support.txt',
                      stops.project(stops.of(caught.exception), saved["id"])["exits"])
        self.assertEqual(saved["commander_receipts"]["commander:decide:run"]["dispatch_id"], first[0]["id"])
        self.assertEqual(saved["stop"]["data"]["gaps"], {"prepare": ["support.txt"]})
        # An ordinary resume replays the same original: the same stop, no model call, no redo.
        calls = len(backend.calls)
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"])
        assert_stop(self, caught.exception, "scope_extension", "revision",
                    data={"gaps": {"prepare": ["support.txt"]}}, source={"dispatch_id": first[0]["id"]})
        self.assertEqual(len(backend.calls), calls)
        self.assertEqual(entries(read_json(engine.directory / "state.json"), "commander", "decide"), first)
        # The listed scope exit widens the boundary and the same original lands.
        run = walk_exit(self, engine.directory, ("scope_extension", "revision"), backend=backend,
                        expect_status="completed")
        landed = entries(run, "commander", "decide")
        self.assertEqual(landed[0]["id"], first[0]["id"])
        self.assertFalse(any("retry_of" in entry for entry in landed))
        self.assertEqual(read_json(Path(run["plan_history"][1]["artifact"]))["source"]["dispatch_id"], first[0]["id"])
        self.assertEqual(decides(backend)[-1]["packet"]["scope"], ["support.txt"])

    def test_out_of_scope_revision_with_another_defect_is_redone(self):
        def change(backend, kwargs, packet, result):
            self.block_once(backend, kwargs, result)
            if trigger_kind(kwargs, packet) == "task" and worker_task_blocker(packet):
                if "previous_invalid" in packet:
                    revised_(result, packet, "Clarified", updates=[update(packet["original_tasks"][0], commands=[READ_ONLY])])
                    return
                task = copy.deepcopy(packet["original_tasks"][0])
                task.update(id="prepare", allowed_paths=["support.txt"], skills=["no-such-skill"])
                revised_(result, packet, "Add prerequisite", new_tasks=[task], selected="prepare")

        backend = ScriptedBackend(change)
        run = self.engine(backend).start("Implement greet", plan())
        self.assertEqual(run["status"], "completed")
        decisions = entries(run, "commander", "decide")
        self.assertEqual([entry["status"] for entry in decisions], ["invalid", "completed"])
        self.assertEqual(run["commander_receipts"], {})  # never held: another defect makes it invalid output
        self.assertEqual(decisions[1]["retry_of"], decisions[0]["id"])


class WorkerInvalidOutputTests(RepoCase):
    def test_invalid_worker_output_spends_one_attempt_and_continues(self):
        for case in ("summary", "extra repair key", "handoff target"):
            with self.subTest(case=case):
                def change(backend, kwargs, packet, result, case=case):
                    if kwargs["role"] != "worker" or len(calls(backend, "worker")) != 1:
                        return
                    if case == "summary":
                        result["summary"] = "x" * 32001
                    elif case == "extra repair key":
                        result["repair_claims"] = {"f9": {"summary": "x", "evidence_paths": []}}
                    else:
                        result["decision_requests"] = [{"id": "risk", "task_id": "greet", "question": "Proceed?"}]

                backend = RecordingBackend(change)
                engine = self.engine(backend)
                run = engine.start("Implement greet", plan())
                self.assertEqual(run["status"], "completed")
                # Row invalid-worker-output: not a stop; the run never saved one.
                continues_without_stop(self, engine.directory)
                self.assertEqual(run["attempts"], {"greet": 2})
                first, second = entries(run, "worker")
                self.assertEqual((first["status"], first["worker_receipt_consumed"]), ("invalid", "result_rejected"))
                self.assertIn("invalid_output", first)
                order = [(call["role"], call["kind"]) for call in backend.calls]
                self.assertEqual(order[:3], [("worker", "implement"), ("commander", "decide"), ("worker", "implement")])
                workers = [request for request in backend.requests if request["role"] == "worker"]
                self.assertNotEqual(workers[0]["dispatch_id"], workers[1]["dispatch_id"])
                self.assertEqual(workers[1]["model"], self.config.role("worker", run["commander"]))

    def test_always_invalid_worker_stops_at_the_attempt_limit(self):
        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                result["summary"] = "x" * 32001

        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", plan())
        limit = self.config.data["runtime"]["max_attempts"]
        assert_stop(self, caught.exception, "budget", "task_attempts",
                    data={"limit_key": "task_attempts.greet", "used": limit, "limit": limit,
                          "limit_value": limit + 1, "limit_basis": "next"},
                    source={"task_id": "greet"})
        self.assertEqual(engine.run["attempts"], {"greet": limit})
        self.assertEqual(len(calls(backend, "worker")), limit)
        state, run_id = engine.directory / "state.json", engine.run["id"]
        self.assertEqual(budget_facts(read_json(state)), ("task_attempts.greet", limit, limit))
        # Row task-attempts, exit status: it reads the run without a model call or a ledger write.
        before, called = state.read_bytes(), len(backend.calls)
        walk_exit(self, engine.directory, ("budget", "task_attempts"), backend=backend,
                  choose=exit_number(state, f"status {run_id}"), expect_status="blocked")
        self.assertEqual((state.read_bytes(), len(backend.calls)), (before, called))
        # Exit resume: a raised max_attempts buys one new worker attempt
        # (still invalid here, so the same stop at the new limit).
        after = walk_exit(self, engine.directory, ("budget", "task_attempts"), backend=backend, expect_code=3,
                          choose=exit_number(state, f"resume {run_id} --limit task_attempts.greet={limit + 1}"),
                          expect_status="blocked")
        self.assertEqual((after["attempts"], budget_facts(after)), ({"greet": limit + 1}, ("task_attempts.greet", limit + 1, limit + 1)))
        self.assertEqual(len(calls(backend, "worker")), limit + 1)
        # Exit abandon.
        walk_exit(self, engine.directory, ("budget", "task_attempts"), backend=backend,
                  choose=exit_number(state, f"abandon {run_id}"), expect_status="abandoned")

    def test_invalid_environment_and_operator_blockers_keep_their_route_without_exemption(self):
        for kind in ("environment", "operator"):
            with self.subTest(kind=kind):
                def change(backend, kwargs, packet, result, kind=kind):
                    if kwargs["role"] == "worker" and len(calls(backend, "worker")) == 1:
                        result.update(status="blocked", blocker_kind=kind, blockers=["Need a choice"],
                                      summary="x" * 32001)

                backend = ScriptedBackend(change)
                engine = self.engine(backend)
                with self.assertRaises(HarnessError) as caught:
                    engine.start("Implement greet", plan())
                worker = entries(engine.run, "worker")[0]
                self.assertEqual(worker["status"], "invalid_blocked")
                self.assertEqual(worker["worker_receipt_consumed"], "invalid_blocker")
                self.assertNotIn("attempt_exemption", worker)
                feedback = engine.run["feedback"]
                self.assertEqual(feedback["worker"]["blocker_kind"], kind)
                self.assertIn("output_error", feedback)
                if kind == "environment":
                    assert_stop(self, caught.exception, "environment", "worker_blocked",
                                data={"invalid_output": True}, source={"task_id": "greet", "dispatch_id": worker["id"]})
                    update = self.repo / "environment-update.json"
                    write_json(update, {"schema_version": 1, "task_id": "greet",
                                        "blocker_dispatch_id": worker["id"], "summary": "Restored"})
                    engine.services.environment.prepare_environment_update(update)
                    self.assertIs(engine.run["stop"]["data"]["invalid_output"], True)
                    # Row invalid-blocker-environment: the plain resume exit reaches a fresh worker
                    # for the same task; the invalid blocker kept no exemption.
                    after = walk_exit(self, engine.directory, ("environment", "worker_blocked"), backend=backend,
                                      expect_status="completed")
                else:
                    self.assertEqual([r["kind"] for r in engine.run["decision_requests"]], ["worker"])
                    request = engine.run["decision_requests"][0]
                    assert_stop(self, caught.exception, "operator_decision", "answer_required",
                                data={"request_kind": "worker"}, source={"task_id": "greet", "request_id": request["id"]})
                    answer = self.repo / "answer.json"
                    write_json(answer, {"schema_version": 1, "request_id": request["id"], "task_id": "greet",
                                        "decision": "continue", "summary": "Proceed"})
                    # Row invalid-blocker-operator: the answer exit reaches a fresh worker for the same task.
                    after = walk_exit(self, engine.directory, ("operator_decision", "answer_required"), backend=backend,
                                      fill={"FILE": answer}, expect_status="completed")
                workers = entries(after, "worker")
                self.assertEqual(([w["task_id"] for w in workers], after["attempts"]), (["greet", "greet"], {"greet": 2}))
                self.assertFalse(any("attempt_exemption" in w for w in workers))

    def test_task_blockers_and_unreadable_blockers_go_to_the_commander(self):
        cases = {
            "task with long blocker": lambda result: result.update(status="blocked", blocker_kind="task",
                                                                   blockers=["b" * 4001]),
            "missing summary": lambda result: (result.update(status="blocked", blocker_kind="operator",
                                                             blockers=["Need a choice"]), result.pop("summary")),
            "kind none": lambda result: result.update(status="blocked", blocker_kind="none", blockers=["x"]),
            "invalid continuation": lambda result: result.update(status="blocked", blocker_kind="continuation",
                                                                 blockers=["more time"]),
        }
        for name, damage in cases.items():
            with self.subTest(case=name):
                def change(backend, kwargs, packet, result, damage=damage):
                    if kwargs["role"] == "worker" and len(calls(backend, "worker")) == 1:
                        damage(result)
                    if trigger_kind(kwargs, packet) == "task" and "output_error" in (packet["trigger"]["feedback"] or {}):
                        decided(result, "ask", reason="The worker could not report its blocker; how to proceed?")

                backend = ScriptedBackend(change)
                engine = self.engine(backend)
                with self.assertRaises(HarnessError) as caught:
                    engine.start("Implement greet", plan())
                assert_stop(self, caught.exception, "operator_decision", "answer_required",
                            data={"request_kind": "commander"}, source={"task_id": "greet"})
                self.assertEqual(len(decides(backend)), 1)
                trigger = decides(backend)[0]["packet"]["trigger"]["feedback"]
                self.assertIn("output_error", trigger)
                worker = entries(engine.run, "worker")[0]
                self.assertEqual((worker["status"], worker["worker_outcome"]), ("invalid_blocked", "task_blocked"))
                if name != "task with long blocker":
                    self.assertNotIn("worker", trigger)
                    self.assertEqual(trigger["worker_artifact"], str(engine.directory / "dispatches" / worker["id"]
                                                                     / "returned-result.json"))
                    self.assertFalse([r for r in engine.run["decision_requests"] if r["kind"] == "worker"])
                    from harness.cli import status_summary
                    self.assertNotIn("last_environment_blocker", status_summary(engine.run))


    def test_interrupted_invalid_task_blocker_publication_resumes(self):
        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker" and READ_ONLY not in kwargs["task"].get("required_commands", []):
                result.update(status="blocked", blocker_kind="task", blockers=["b" * 4001])
            if trigger_kind(kwargs, packet) == "task" and worker_task_blocker(packet):
                revised_(result, packet, "Clarified", updates=[update(packet["original_tasks"][0], commands=[READ_ONLY])])

        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        record = engine.services.workflow.worker_recovery
        state = {"fired": False}

        def interrupt_once(*args, **kwargs):
            # An interruption inside the Git inspection of the invalid blocker's publication.
            if not state["fired"]:
                state["fired"] = True
                raise KeyboardInterrupt
            return record(*args, **kwargs)
        with patch.object(engine.services.workflow, "worker_recovery", side_effect=interrupt_once):
            with self.assertRaises(KeyboardInterrupt):
                engine.start("Implement greet", plan())
        saved = read_json(engine.directory / "state.json")
        self.assertIn("worker:implement:greet", saved["worker_receipts"])
        self.assertIsNone(saved["feedback"])
        run = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(run["status"], "completed")
        first = entries(run, "worker")[0]
        self.assertEqual((first["status"], first["worker_outcome"]), ("invalid_blocked", "task_blocked"))
        self.assertEqual(len(decides(backend)), 1)
        self.assertEqual(len(calls(backend, "worker")), 2)


class UndecodableOutputTests(RepoCase):
    def cli_backend(self, outputs):
        """A real CLIBackend whose CLI is a local process printing the given terminal bytes."""
        config, repo = self.config, self.repo

        class Local(DemoBackend):
            def invoke(self, **kwargs):
                key = kwargs["role"]
                if key not in outputs or not outputs[key]:
                    return super().invoke(**kwargs)
                raw = outputs[key].pop(0)
                cli = CLIBackend(config, repo / ".harness")
                cli.command = lambda *args: [sys.executable, "-c",
                                             f"import sys; sys.stdout.write({raw!r}); sys.stdout.flush()"]
                return cli.invoke(**kwargs)
        return Local()

    TERMINALS = {
        "duplicate key": '{"type":"result","subtype":"success","structured_output":{"status":"blocked","status":"completed"}}',
        "nan": '{"type":"result","subtype":"success","structured_output":{"value":NaN}}',
        "array result": '{"type":"result","subtype":"success","structured_output":[]}',
        "prose result": '{"type":"result","subtype":"success","result":"Done, all good."}',
    }

    def test_worker_undecodable_output_is_an_invalid_delivery_through_the_real_adapter(self):
        from harness.worker_returns import decode_terminal, inspect_return
        stub_provider_clis(self)
        for name, terminal in self.TERMINALS.items():
            with self.subTest(case=name):
                self.setUp()
                stub_provider_clis(self)
                run = self.engine(self.cli_backend({"worker": [terminal]})).start("Implement greet", plan())
                self.assertEqual(run["status"], "completed")
                first = entries(run, "worker")[0]
                evidence = first["worker_return_evidence"]
                self.assertEqual(evidence["state"], "invalid")
                self.assertEqual((first["status"], first["worker_receipt_consumed"]), ("invalid", "result_rejected"))
                job = Path(run["worktree"]).parent.parent / "runs" / run["id"] / "dispatches" / first["id"]
                self.assertFalse((job / "response.json").exists())
                self.assertEqual(decode_terminal((job / "process.stdout").read_bytes())[0], "undecodable")
                self.assertEqual(inspect_return(job)["state"], "invalid")
                self.assertEqual(run["attempts"], {"greet": 2})

    def test_invalid_evidence_must_carry_its_rejection_at_load(self):
        stub_provider_clis(self)
        run = self.engine(self.cli_backend({"worker": [self.TERMINALS["prose result"]]})).start(
            "Implement greet", plan())
        path = Path(run["worktree"]).parent.parent / "runs" / run["id"] / "state.json"
        saved = read_json(path)
        cases = (
            ("provider failure", {"worker_receipt_consumed": "provider_failure"},
             "worker provider failure lacks retry evidence"),
            ("not invalid", {"status": "failed"}, "worker invalid-output evidence lacks its rejection"),
        )
        for name, change, reason in cases:
            with self.subTest(case=name):
                state = copy.deepcopy(saved)
                state["dispatches"][0].update(change)
                write_json(path, state)
                original = path.read_bytes()
                with self.assertRaises(HarnessError) as caught:
                    self.engine(DemoBackend()).resume(run["id"])
                assert_stop(self, caught.exception, "evidence", "load_integrity")
                # These two invalid ledger links share a stop and have distinct untyped causes.
                self.assertIn(reason, str(caught.exception.__cause__))
                self.assertEqual(path.read_bytes(), original)

    def test_review_undecodable_output_is_redone_through_the_real_adapter(self):
        for name, terminal in self.TERMINALS.items():
            with self.subTest(case=name):
                self.setUp()
                stub_provider_clis(self)
                self.config.data["roles"]["reviewer"]["cli"] = "claude"
                run = self.engine(self.cli_backend({"reviewer": [terminal]})).start("Implement greet", plan())
                self.assertEqual(run["status"], "completed")
                first, second = entries(run, "reviewer", "review")
                self.assertEqual(first["status"], "invalid")
                self.assertTrue(first["invalid_output"]["artifact"].endswith("process.stdout"))
                self.assertEqual(second["retry_of"], first["id"])

    def test_undecodable_output_from_a_test_backend(self):
        class Raising(ScriptedBackend):
            def invoke(self, **kwargs):
                if kwargs["kind"] == "review" and not calls(self, "reviewer", "review"):
                    self.calls.append({"role": "reviewer", "kind": "review", "packet": {}})
                    path = kwargs["job"] / "response.json"
                    path.write_text('{"summary": "approve", "summary": "request changes"}')
                    raise UndecodableOutput(path, path.read_bytes(), "duplicate key")
                return super().invoke(**kwargs)

        run = self.engine(Raising()).start("Implement greet", plan())
        self.assertEqual(run["status"], "completed")
        first, second = entries(run, "reviewer", "review")
        self.assertEqual(first["status"], "invalid")
        self.assertTrue(first["invalid_output"]["artifact"].endswith("response.json"))
        self.assertEqual(second["retry_of"], first["id"])


class EvidenceDamageTests(RepoCase):
    def test_changed_original_stops_without_redo(self):
        def change(backend, kwargs, packet, result):
            if kwargs["kind"] == "review" and len(calls(backend, "reviewer", "review")) == 1:
                result["summary"] = "x" * 4001

        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        original = engine.services.receipts.finish_review_receipt

        def interrupted(*args, **kwargs):
            raise KeyboardInterrupt
        with patch.object(engine.services.receipts, "finish_review_receipt", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                engine.start("Implement greet", plan())
        receipt = engine.run["review_receipts"][REVIEW_KEY]
        self.assertIn("artifact_digest", receipt)
        artifact = Path(receipt["artifact"])
        artifact.write_text(json.dumps({**read_json(artifact), "summary": "tampered"}))
        before = len(backend.calls)
        resumed = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            resumed.resume(engine.run["id"])
        assert_stop(self, caught.exception, "evidence", "runtime_integrity",
                    source={"artifact": str(artifact), "dispatch_id": receipt["dispatch_id"],
                            "artifact_digest": receipt["artifact_digest"]})
        self.assertEqual(len(backend.calls), before)
        self.assertIn(REVIEW_KEY, resumed.run["review_receipts"])
        self.assertNotEqual(entries(resumed.run, "reviewer", "review")[0]["status"], "invalid")

    def test_changed_previous_invalid_original_stops_before_the_call(self):
        def change(backend, kwargs, packet, result):
            if kwargs["kind"] == "review" and len(calls(backend, "reviewer", "review")) == 1:
                result["summary"] = "x" * 4001

        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        original = Dispatcher.dispatch_once

        def stop_redo(self_, role, kind, task_id, schema, packet, task=None, **kwargs):
            if role == "reviewer" and kwargs.get("retry_of"):
                raise KeyboardInterrupt
            return original(self_, role, kind, task_id, schema, packet, task, **kwargs)
        with patch.object(Dispatcher, "dispatch_once", stop_redo):
            with self.assertRaises(KeyboardInterrupt):
                engine.start("Implement greet", plan())
        first = entries(engine.run, "reviewer", "review")[0]
        artifact = Path(first["invalid_output"]["artifact"])
        original_bytes = artifact.read_bytes()
        artifact.write_text("{}")
        before = len(backend.calls)
        saved = read_json(engine.directory / "state.json")
        before_events = [e for e in events(engine) if e["event"] in DISPATCH_EVENTS]
        resumed = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            resumed.resume(engine.run["id"])
        assert_stop(self, caught.exception, "evidence", "runtime_integrity",
                    source={"dispatch_id": first["id"], **first["invalid_output"]})
        self.assertEqual(len(backend.calls), before)
        after = read_json(engine.directory / "state.json")
        self.assertEqual(after["dispatches"], saved["dispatches"])
        self.assertEqual(after["agent_dispatches"], saved["agent_dispatches"])
        self.assertEqual([e for e in events(engine) if e["event"] in DISPATCH_EVENTS], before_events)

        artifact.write_bytes(original_bytes)
        completed = self.engine(backend).resume(saved["id"])
        self.assertEqual(completed["status"], "completed")
        replayed, = entries(completed, "reviewer", "review")[1:]
        self.assertIs(replayed["invoked"], True)
        self.assertEqual(replayed["retry_of"], first["id"])


class OptionalProductTests(RepoCase):
    def checkpoint(self, kwargs, ident):
        source = kwargs["cwd"] / "hello.py"
        digest = hashlib.sha256(source.read_bytes()).hexdigest() if source.exists() else "0" * 64
        return {"id": ident, "summary": "Saved check", "inputs": [{"path": "hello.py", "sha256": digest}],
                "evidence": [{"path": "hello.py", "sha256": digest}], "freshness": "content", "max_age_seconds": 0}

    def test_invalid_optional_products_are_discarded_alone(self):
        for case in ("17 checkpoints", "unknown approval", "long proposal"):
            with self.subTest(case=case):
                def change(backend, kwargs, packet, result, case=case):
                    if kwargs["role"] == "worker" and case == "17 checkpoints":
                        result["checkpoints"] = [self.checkpoint(kwargs, f"c{i}") for i in range(17)]
                    if kwargs["role"] == "worker" and case == "long proposal":
                        result["proposed_memories"] = [{"key": "k", "abstract": "a" * 501, "content": "c",
                                                        "source_paths": ["hello.py"]}]
                    if kwargs["kind"] == "review" and case == "unknown approval":
                        result["approved_memory_keys"] = ["missing"]

                backend = ScriptedBackend(change)
                engine = self.engine(backend)
                run = engine.start("Implement greet", plan())
                self.assertEqual(run["status"], "completed")
                self.assertEqual(run["attempts"], {"greet": 1})
                events = [json.loads(line)["event"] for line in (engine.directory / "events.jsonl").read_text().splitlines()]
                self.assertIn("checkpoints_discarded" if case == "17 checkpoints" else "memory_proposals_discarded", events)

    def test_valid_blocker_with_invalid_checkpoints_keeps_its_exemption(self):
        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker" and len(calls(backend, "worker")) == 1:
                result.update(status="blocked", blocker_kind="environment", blockers=["Docker stopped"],
                              checkpoints=[{"id": "broken"}])

        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", plan())
        worker = entries(engine.run, "worker")[0]
        assert_stop(self, caught.exception, "environment", "worker_blocked",
                    data={"invalid_output": False}, source={"task_id": "greet", "dispatch_id": worker["id"]})
        self.assertIn("attempt_exemption", worker)
        update = self.repo / "environment-update.json"
        write_json(update, {"schema_version": 1, "task_id": "greet", "blocker_dispatch_id": worker["id"],
                            "summary": "Docker restarted"})
        run = self.engine(backend).resume(engine.run["id"], environment_update=update)
        self.assertEqual(run["status"], "completed")


class AcceptancePreflightTests(RepoCase):
    def test_task_memory_record_failure_stops_before_commit(self):
        engine = self.engine(ScriptedBackend())
        failure = HarnessError("too large")
        with patch("harness.git.build_commit", wraps=git.build_commit) as accept, \
                patch.object(Memory, "validate_record", side_effect=failure):
            with self.assertRaises(HarnessError) as caught:
                engine.start("Implement greet", plan())
            assert_stop(self, caught.exception, "runtime_failure", "invariant")
            self.assertIs(caught.exception.__cause__, failure)
        accept.assert_not_called()
        self.assertEqual(git.head(engine.worktree), engine.run["base_commit"])
        self.assertIn("pending_acceptance", engine.run)


class LedgerLinkTests(RepoCase):
    def invalid_then_redo(self):
        def change(backend, kwargs, packet, result):
            if kwargs["kind"] == "review" and len(calls(backend, "reviewer", "review")) == 1:
                result["summary"] = "x" * 4001
        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        engine.start("Implement greet", plan())
        return engine, backend

    def test_retry_and_invalid_output_links_are_checked_at_load(self):
        engine, backend = self.invalid_then_redo()
        path = engine.directory / "state.json"
        saved = read_json(path)
        first, second = entries(saved, "reviewer", "review")
        worker = entries(saved, "worker")[0]
        mutations = {
            "missing": lambda run, a, b: b.update(retry_of="missing"),
            "not invalid": lambda run, a, b: a.update(status="completed"),
            "redo of a redo": lambda run, a, b: a.update(retry_of="other"),
            "not the last call": lambda run, a, b: b.update(retry_of=worker["id"]),
            "foreign artifact": lambda run, a, b: a["invalid_output"].update(
                artifact=str(engine.directory / "dispatches" / worker["id"] / "returned-result.json")),
            "bad digest": lambda run, a, b: a["invalid_output"].update(artifact_digest="x"),
        }
        for name, mutate in mutations.items():
            with self.subTest(case=name):
                state = copy.deepcopy(saved)
                a = next(d for d in state["dispatches"] if d["id"] == first["id"])
                b = next(d for d in state["dispatches"] if d["id"] == second["id"])
                mutate(state, a, b)
                write_json(path, state)
                original = path.read_bytes()
                with self.assertRaises(HarnessError) as caught:
                    self.engine(backend).resume(saved["id"])
                assert_stop(self, caught.exception, "evidence", "load_integrity")
                self.assertEqual(path.read_bytes(), original)

    def test_cli_rejects_the_removed_repair_option(self):
        engine, _ = self.invalid_then_redo()
        path = engine.directory / "state.json"
        before = path.read_bytes()
        process = subprocess.run([sys.executable, "-m", "harness", "--config", str(ROOT / "harness.toml"),
                                  "--repo", str(self.repo), "resume", engine.run["id"], "--repair-invalid", "x"],
                                 capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(process.returncode, 2)
        self.assertIn("--repair-invalid", process.stderr)
        self.assertEqual(path.read_bytes(), before)


class RedoBoundaryTests(RepoCase):
    def invalid_first_review(self, backend):
        def change(b, kwargs, packet, result):
            if kwargs["kind"] == "review" and len(calls(b, "reviewer", "review")) <= backend:
                result["summary"] = "x" * 4001
        return change

    def test_dispatch_budget_exhausted_at_the_first_invalid_output(self):
        for kind in ("review", "decide"):
            with self.subTest(kind=kind):
                self.setUp()

                def change(backend, kwargs, packet, result, kind=kind):
                    if kind == "decide" and kwargs["role"] == "worker" and len(calls(backend, "worker")) == 1:
                        result["summary"] = "x" * 32001
                    if kwargs["kind"] == kind and len(calls(backend, kwargs["role"], kind)) == 1:
                        if kind == "review":
                            result["summary"] = "x" * 4001
                        else:
                            result["instruction"] = "x" * 4001

                backend = ScriptedBackend(change)
                # review: worker, review. dispatch: worker, selection.
                self.config.data["runtime"]["max_agent_dispatches"] = 2
                engine = self.engine(backend)
                with self.assertRaises(HarnessError) as caught:
                    engine.start("Implement greet", plan())
                assert_stop(self, caught.exception, "budget", "agent_dispatches",
                            data={"limit_key": "max_agent_dispatches", "used": 2, "limit": 2})
                role = "reviewer" if kind == "review" else "commander"
                invalid = entries(engine.run, role, kind)
                self.assertEqual([entry["status"] for entry in invalid], ["invalid"])
                attempts = dict(engine.run["attempts"])
                spent = engine.run["agent_dispatches"]
                self.assertEqual(spent, 2)
                self.assertNotIn(f"{role}:{kind}:" + ("greet" if kind == "review" else "run"),
                                 engine.run["review_receipts" if kind == "review" else "commander_receipts"])
                run = self.engine(backend).resume(engine.run["id"],
                    **self.raise_resume_limits({"max_agent_dispatches": 200}))
                self.assertEqual(run["status"], "completed")
                redo = entries(run, role, kind)[1]
                self.assertEqual(redo["retry_of"], invalid[0]["id"])
                invoked = [d for d in run["dispatches"] if d.get("role") in ("commander", "worker", "reviewer")
                           and d.get("invoked")]
                self.assertEqual(run["agent_dispatches"], len(invoked))
                if kind == "review":
                    self.assertEqual(run["attempts"], attempts)

    def test_resumed_call_after_an_intervening_model_call_is_a_new_request(self):
        def change(backend, kwargs, packet, result):
            if kwargs["kind"] == "review" and len(calls(backend, "reviewer", "review")) == 1:
                result["summary"] = "x" * 4001

        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        original = Dispatcher.dispatch_once

        def stop_redo(self_, role, kind, task_id, schema, packet, task=None, **kwargs):
            if role == "reviewer" and kwargs.get("retry_of"):
                raise KeyboardInterrupt
            return original(self_, role, kind, task_id, schema, packet, task, **kwargs)
        with patch.object(Dispatcher, "dispatch_once", stop_redo):
            with self.assertRaises(KeyboardInterrupt):
                engine.start("Implement greet", plan())
        # The operator changes the candidate: a new worker runs before the next review.
        with (engine.worktree / "hello.py").open("a") as stream:
            stream.write("# operator edit\n")
        run = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(run["status"], "completed")
        reviews = entries(run, "reviewer", "review")
        self.assertEqual(len(reviews), 2)
        self.assertNotIn("retry_of", reviews[1])
        self.assertNotIn("previous_invalid", calls(backend, "reviewer", "review")[1]["packet"])

    def test_unconfirmed_exit_blocks_judgment(self):
        class Lingering(ScriptedBackend):
            """The first review leaves a process group that is still observed alive."""
            def invoke(self, **kwargs):
                if kwargs["kind"] == "review" and not calls(self, "reviewer", "review"):
                    kwargs["on_start"](999999)
                return super().invoke(**kwargs)

        def change(backend, kwargs, packet, result):
            if kwargs["kind"] == "review" and len(calls(backend, "reviewer", "review")) == 1:
                result["summary"] = "x" * 4001

        backend = Lingering(change)
        engine = self.engine(backend)
        with patch("harness.dispatch.group_alive", return_value=True), \
                patch("harness.run_context.group_alive", return_value=True):
            # Neither the returning process nor a later resume may judge before exit is confirmed.
            with self.assertRaises(HarnessError) as caught:
                engine.start("Implement greet", plan())
            assert_stop(self, caught.exception, "process_unconfirmed", "dispatch_exit",
                        source={"dispatch_id": entries(engine.run, "reviewer", "review")[0]["id"]})
            path = engine.directory / "state.json"
            for attempt in range(2):
                if attempt:
                    with self.assertRaises(HarnessError) as caught:
                        self.engine(backend).resume(engine.run["id"])
                    assert_stop(self, caught.exception, "process_unconfirmed", "dispatch_exit",
                                source={"dispatch_id": entries(engine.run, "reviewer", "review")[0]["id"]})
                saved = read_json(path)
                self.assertIn(REVIEW_KEY, saved["review_receipts"])
                review = entries(saved, "reviewer", "review")[0]
                self.assertNotIn(review["status"], ("invalid", "completed"))
                self.assertNotIn("invalid_output", review)
                self.assertEqual(len(calls(backend, "reviewer", "review")), 1)
        # Once the group has exited, the same original is judged and redone as in J1.
        # Row dispatch-exit: the listed exit, resume RUN --confirm-exited ID.
        run = walk_exit(self, engine.directory, ("process_unconfirmed", "dispatch_exit"), backend=backend,
                        expect_status="completed")
        first, second = entries(run, "reviewer", "review")
        self.assertEqual((first["status"], second["retry_of"]), ("invalid", first["id"]))

    def test_hint_is_dropped_when_the_redo_would_overflow_context(self):
        def change(backend, kwargs, packet, result):
            if kwargs["kind"] == "review" and len(calls(backend, "reviewer", "review")) == 1:
                result["summary"] = "x" * 4001

        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        sizes = []
        from harness import dispatch as dispatch_module
        compose = dispatch_module.compose

        def bounded(required, memories, limit, **kwargs):
            if required["role"] == "reviewer" and required["kind"] == "review":
                prompt, report = compose(required, memories, 10**9, **kwargs)
                sizes.append(("previous_invalid" in required["packet"], report["required_chars"]))
                first_size = next(size for hinted, size in sizes if not hinted)
                if report["required_chars"] > first_size + 50:
                    from harness.context import ContextCapacityError
                    raise ContextCapacityError({**report, "budget_chars": first_size + 50})
            return compose(required, memories, limit, **kwargs)
        with patch.object(dispatch_module, "compose", side_effect=bounded):
            run = engine.start("Implement greet", plan())
        self.assertEqual(run["status"], "completed")
        first, second = entries(run, "reviewer", "review")
        self.assertEqual(second["retry_of"], first["id"])
        self.assertTrue(second["previous_invalid_omitted"])
        self.assertNotIn("previous_invalid", calls(backend, "reviewer", "review")[1]["packet"])


class HistoryRecordTests(RepoCase):
    def test_invalidated_record_without_review_is_skipped_by_later_dispatches(self):
        def change(backend, kwargs, packet, result):
            if kwargs["kind"] == "review" and len(calls(backend, "reviewer", "review")) == 1:
                result.pop("summary")

        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        with patch.object(engine.services.receipts, "finish_review_receipt", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                engine.start("Implement greet", plan())
        # The candidate changes before the structurally invalid review is judged (I10).
        with (engine.worktree / "hello.py").open("a") as stream:
            stream.write("# operator edit\n")
        run = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(run["status"], "completed")
        record = run["review_history"]["greet"][0]
        self.assertEqual(record["status"], "invalidated")
        self.assertNotIn("review", record)
        self.assertIn("missing or unexpected fields", record["validation_error"])
        self.assertEqual(len(calls(backend, "worker")), 2)
        later = calls(backend, "reviewer", "review")[1]["packet"]
        self.assertNotIn("previous_invalid", later)
        self.assertFalse(later.get("required_findings"))


class ReviewFindingRegressionTests(RepoCase):
    """The four blocking findings of the independent B3 code review, one test each."""

    def test_unsealed_invalid_judgment_is_published_in_one_save(self):
        from harness.worker_receipts import WorkerReceipts
        config, repo = self.config, self.repo
        stub_provider_clis(self)

        class Truncated(DemoBackend):
            workers = 0

            def invoke(self, **kwargs):
                if kwargs["role"] != "worker":
                    return super().invoke(**kwargs)
                self.workers += 1
                if self.workers > 1:
                    return super().invoke(**kwargs)
                cli = CLIBackend(config, repo / ".harness")
                cli.command = lambda *args: [sys.executable, "-c",
                                             'print(\'{"type":"result","subtype":"succ\', end="", flush=True)']
                return cli.invoke(**{**kwargs, "model": {**kwargs["model"], "cli": "claude"}})

        backend = Truncated()
        engine = self.engine(backend)
        original_reject, original_changed = WorkerReceipts.reject, git.changed
        state = {"rejecting": False, "fired": False}

        def reject(service, *args, **kwargs):
            state["rejecting"] = True
            try:
                return original_reject(service, *args, **kwargs)
            finally:
                state["rejecting"] = False

        def changed(*args, **kwargs):
            # Interrupt the Git inspection of the recovery record that the verdict publishes.
            if state["rejecting"] and not state["fired"]:
                state["fired"] = True
                raise KeyboardInterrupt
            return original_changed(*args, **kwargs)
        with patch.object(WorkerReceipts, "reject", reject), patch.object(git, "changed", side_effect=changed):
            with self.assertRaises(KeyboardInterrupt):
                engine.start("Implement greet", plan())
        self.assertTrue(state["fired"])
        saved = read_json(engine.directory / "state.json")
        worker = entries(saved, "worker")[0]
        # Nothing of the verdict is durable before its last interruptible step.
        self.assertIn("worker:implement:greet", saved["worker_receipts"])
        self.assertNotIn("worker_return_evidence", worker)
        self.assertNotIn(worker["status"], ("invalid",))
        self.assertNotIn("worker_receipt_consumed", worker)
        run = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(run["status"], "completed")
        first = entries(run, "worker")[0]
        self.assertEqual((first["status"], first["worker_receipt_consumed"], first["worker_return_evidence"]["state"]),
                         ("invalid", "result_rejected", "invalid"))
        self.assertEqual(run["attempts"], {"greet": 2})

    def test_discarded_optional_products_never_enter_later_context(self):
        huge = "x" * 110000
        cases = {
            "review approval": lambda backend, kwargs, packet, result: (
                kwargs["kind"] == "review" and len(calls(backend, "reviewer", "review")) == 1
                and set_review(result, [finding()], approved_memory_keys=[huge])),
            "worker proposal": lambda backend, kwargs, packet, result: (
                kwargs["role"] == "worker" and READ_ONLY not in kwargs["task"].get("required_commands", [])
                and result.update(status="blocked", blocker_kind="task", blockers=["Clarify prerequisite"],
                                  proposed_memories=[{"key": huge}])),
        }
        for name, damage in cases.items():
            with self.subTest(case=name):
                self.setUp()

                def change(backend, kwargs, packet, result, damage=damage):
                    damage(backend, kwargs, packet, result)
                    if trigger_kind(kwargs, packet) == "task" and worker_task_blocker(packet):
                        revised_(result, packet, "Clarified", updates=[update(packet["original_tasks"][0], commands=[READ_ONLY])])

                backend = ScriptedBackend(change)
                engine = self.engine(backend)
                run = engine.start("Implement greet", plan())
                self.assertEqual(run["status"], "completed")
                self.assertFalse(any(huge in json.dumps(call["packet"]) for call in backend.calls))
                # The original file keeps the raw value.
                first = entries(run, "reviewer" if name == "review approval" else "worker")[0]
                returned = read_json(engine.directory / "dispatches" / first["id"] / "returned-result.json")
                self.assertIn(huge, json.dumps(returned))

    def test_previous_invalid_original_damaged_during_preparation_stops_before_the_call(self):
        for damage in ("delete", "alter"):
            with self.subTest(damage=damage):
                self.setUp()

                def change(backend, kwargs, packet, result):
                    if kwargs["kind"] == "review" and len(calls(backend, "reviewer", "review")) == 1:
                        result["summary"] = "x" * 4001

                backend = ScriptedBackend(change)
                engine = self.engine(backend)

                checked = []
                validate_mcp = dispatch.validate_mcp

                def damage_original(config, *, roles):
                    validate_mcp(config, roles=roles)
                    invalid = [d for d in engine.run["dispatches"] if d.get("status") == "invalid"]
                    if roles == ("reviewer",) and invalid:
                        checked.extend(invalid)
                        path = Path(invalid[-1]["invalid_output"]["artifact"])
                        path.unlink() if damage == "delete" else path.write_text("{}")

                with patch.object(dispatch, "validate_mcp", damage_original), self.assertRaises(HarnessError) as caught:
                    engine.start("Implement greet", plan())
                self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]),
                                 ("evidence", "runtime_integrity"))
                self.assertEqual(len(checked), 1)
                self.assertEqual(len(calls(backend, "reviewer", "review")), 1)
                self.assertEqual(entries(engine.run, "reviewer", "review"), checked)
                self.assertEqual(engine.run["agent_dispatches"], 2)

    def test_overflowing_number_is_an_ordinary_invalid_delivery(self):
        from harness.util import dump, strict_json_loads
        for raw in ('{"x":1e999}', '[[-1e400]]', '{"a":{"b":[1.5,2e308]}}'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                strict_json_loads(raw)
        with self.assertRaisesRegex(HarnessError, "非有限数"):
            dump({"x": float("inf")})
        stub_provider_clis(self)
        config, repo = self.config, self.repo

        class Overflow(DemoBackend):
            reviews = 0

            def invoke(self, **kwargs):
                if kwargs["kind"] != "review":
                    return super().invoke(**kwargs)
                self.reviews += 1
                result = super().invoke(**kwargs)
                if self.reviews > 1:
                    return result
                # An optional product carries an overflowing literal through the real adapter.
                terminal = json.dumps({"type": "result", "subtype": "success", "is_error": False,
                                       "structured_output": {**result, "approved_memory_keys": ["OVERFLOW"]}})
                terminal = terminal.replace('"OVERFLOW"', "1e999")
                cli = CLIBackend(config, repo / ".harness")
                cli.command = lambda *args: [sys.executable, "-c", f"import sys; sys.stdout.write({terminal!r})"]
                return cli.invoke(**{**kwargs, "model": {**kwargs["model"], "cli": "claude"}})

        backend = Overflow()
        run = self.engine(backend).start("Implement greet", plan())
        self.assertEqual(run["status"], "completed")
        first, second = entries(run, "reviewer", "review")
        self.assertEqual(first["status"], "invalid")
        self.assertTrue(first["invalid_output"]["artifact"].endswith("process.stdout"))
        self.assertIn("1e999", Path(first["invalid_output"]["artifact"]).read_text())
        self.assertEqual(second["retry_of"], first["id"])


class InterruptionTests(RepoCase):
    def change(self, invalid_reviews):
        def change(backend, kwargs, packet, result):
            if kwargs["kind"] == "review" and len(calls(backend, "reviewer", "review")) <= invalid_reviews:
                result["summary"] = "x" * 4001
        return change

    def test_interrupted_before_judgment_rejudges_the_same_original(self):
        backend = ScriptedBackend(self.change(1))
        engine = self.engine(backend)
        with patch.object(engine.services.receipts, "finish_review_receipt", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                engine.start("Implement greet", plan())
        run = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(run["status"], "completed")
        first, second = entries(run, "reviewer", "review")
        self.assertEqual((first["status"], second["retry_of"]), ("invalid", first["id"]))

    def test_interrupted_after_judgment_resumes_as_the_redo(self):
        backend = ScriptedBackend(self.change(2))
        engine = self.engine(backend)
        original = Dispatcher.dispatch_once

        def stop_redo(self_, role, kind, task_id, schema, packet, task=None, **kwargs):
            if role == "reviewer" and kwargs.get("retry_of"):
                raise KeyboardInterrupt
            return original(self_, role, kind, task_id, schema, packet, task, **kwargs)
        with patch.object(Dispatcher, "dispatch_once", stop_redo):
            with self.assertRaises(KeyboardInterrupt):
                engine.start("Implement greet", plan())
        self.assertEqual(len(calls(backend, "reviewer", "review")), 1)
        resumed = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            resumed.resume(engine.run["id"])
        first, second = entries(resumed.run, "reviewer", "review")
        assert_stop(self, caught.exception, "invalid_output", "redo_exhausted",
                    data={"role": "reviewer"}, source={"dispatch_id": second["id"], **second["invalid_output"]})
        self.assertEqual(second["retry_of"], first["id"])
        self.assertEqual(len(calls(backend, "reviewer", "review")), 2)

    def test_returned_redo_is_judged_without_a_new_call(self):
        backend = ScriptedBackend(self.change(1))
        engine = self.engine(backend)
        original = engine.services.receipts.finish_review_receipt
        state = {"calls": 0}

        def interrupt_second(key):
            state["calls"] += 1
            if state["calls"] == 2:
                raise KeyboardInterrupt
            return original(key)
        with patch.object(engine.services.receipts, "finish_review_receipt", side_effect=interrupt_second):
            with self.assertRaises(KeyboardInterrupt):
                engine.start("Implement greet", plan())
        self.assertEqual(len(calls(backend, "reviewer", "review")), 2)
        run = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(run["status"], "completed")
        self.assertEqual(len(calls(backend, "reviewer", "review")), 2)


if __name__ == "__main__":
    unittest.main()
