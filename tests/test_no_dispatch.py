"""``resume --no-dispatch`` (design 3, 3.3): settle as an ordinary resume does, then pause before the next fresh model call.

Every model call uses the scripted offline backend. Each case checks that the settling resume made no
model call and saved ``paused`` with no stop, wait or receipt beside it, then lets a fresh process load
that ledger from disk and continue.
"""
import contextlib
import hashlib
import io
import json
import sys
from unittest.mock import patch

from harness import stops
from harness.cli import status_summary
from harness.dispatch import Dispatcher
from harness.finalization import FinalAcceptance
from harness.planning import Planner
from harness.task_lifecycle import TaskLifecycle
from harness.util import HarnessError, read_json
from harness.workspace_inputs import prepare_run
from test_harness import ROOT, run_cli, approve_first_plan, approve_first_plan_args
from test_runtime_changes import ScriptedBackend, decided, revised, trigger_kind, update
from test_scope_boundary import DECIDE_KEY, HeldCase, blocked_then, implement_after_rejection, rejection, request_of, saved
import test_final_stage_recovery as final_stage

RECEIPTS = ("worker_receipts", "review_receipts", "commander_receipts")


def plan():
    return read_json(ROOT / "examples" / "plan.json")


def once(original):
    """``original`` whose first call is interrupted before it does anything."""
    state = {"raised": False}

    def wrapper(*args, **kwargs):
        if not state["raised"]:
            state["raised"] = True
            raise KeyboardInterrupt()
        return original(*args, **kwargs)
    return wrapper


class NoDispatchTests(HeldCase):
    failed_check_outcome = final_stage.FinalStageRecoveryTests.failed_check_outcome
    fail_final_check = final_stage.FinalStageRecoveryTests.fail_final_check

    def settle(self, engine, backend, *, approve=False, **options):
        """``resume --no-dispatch``: no model call, and ``paused`` saved alone; returns the saved ledger."""
        calls = len(backend.calls)
        runtime = self.engine(backend)
        ident = engine.run["id"]
        if approve:
            result = approve_first_plan(runtime, ident, no_dispatch=True, **options)
        else:
            result = runtime.resume(ident, no_dispatch=True, **options)
        after = saved(engine)
        self.assertEqual((result["status"], after["status"], len(backend.calls)), ("paused", "paused", calls))
        self.assertEqual([key for key in ("stop", "quota_wait") if key in after], [])
        self.assertEqual([key for key in RECEIPTS if after[key]], [])
        return after

    def continued(self, engine, backend, status="completed", **resume_options):
        """An ordinary resume in a fresh process reloads the paused ledger and continues; its first model call."""
        calls = len(backend.calls)
        self.assertEqual(self.engine(backend).resume(engine.run["id"], **resume_options)["status"], status)
        return backend.calls[calls]

    def test_returned_implement_lands_then_pauses_before_its_worker(self):
        backend = blocked_then(lambda backend, packet, result: decided(
            result, "implement", selected_task="greet", instruction="Retry greet"))
        engine = self.engine(backend)
        with patch.object(Planner, "land_implement", once(Planner.land_implement)), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", plan())
        self.assertIn(DECIDE_KEY, saved(engine)["commander_receipts"])
        after = self.settle(engine, backend)
        self.assertEqual(after["pending_directive"]["directive"]["instruction"], "Retry greet")
        first = self.continued(engine, backend)
        self.assertEqual((first["role"], first["packet"]["instruction"]), ("worker", "Retry greet"))

    def test_landed_revision_publishes_then_pauses_before_its_worker(self):
        command = {"cwd": ".", "argv": [sys.executable, "-c", "print('prerequisite tool')"]}
        self.config.data["permissions"]["worker_commands"].append(command)
        backend = blocked_then(lambda backend, packet, result: revised(
            result, packet, "Require the tool", selected="greet", instruction="Revision directive",
            updates=[update(packet["original_tasks"][0], commands=[command])]))
        engine = self.engine(backend)
        with patch.object(Planner, "apply_pending_revision", once(Planner.apply_pending_revision)), \
                self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", plan())
        self.assertIn("pending_revision", saved(engine))
        after = self.settle(engine, backend)
        self.assertNotIn("pending_revision", after)
        self.assertEqual((len(after["plan_history"]), after["pending_directive"]["revision"]), (2, 1))
        first = self.continued(engine, backend)
        self.assertEqual((first["role"], first["packet"]["instruction"]), ("worker", "Revision directive"))

    def test_held_first_plan_with_scope_lands_then_pauses_before_the_first_worker(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as held:
            engine.start("Implement greet", scope=["src/**"])
        self.assertEqual((stops.of(held.exception)["kind"], stops.of(held.exception)["reason"]),
                         ("scope_extension", "initial_plan"))
        after = self.settle(engine, backend, scope=["hello.py"])
        self.assertEqual(([task["id"] for task in after["tasks"]], after.get("pending_directive")), (["greet"], None))
        self.assertEqual(self.continued(engine, backend)["role"], "worker")

    def test_held_revision_with_scope_publishes_then_pauses_before_its_worker(self):
        engine, backend = self.held()
        after = self.settle(engine, backend, scope=["support.txt"])
        directive = after["pending_directive"]
        self.assertEqual((directive["directive"]["selected_task"], directive["revision"]), ("prepare", 1))
        first = self.continued(engine, backend)
        self.assertEqual((first["role"], first["task_id"]), ("worker", "prepare"))

    def test_held_proposal_alone_is_reported_again(self):
        engine, backend = self.held()
        before, calls = saved(engine), len(backend.calls)
        with self.assertRaises(HarnessError) as reported:
            self.engine(backend).resume(engine.run["id"], no_dispatch=True)
        self.assertEqual((stops.of(reported.exception)["kind"], stops.of(reported.exception)["reason"]),
                         ("scope_extension", "revision"))
        again = saved(engine)
        self.assertEqual((again["status"], again["stop"]["kind"], again["stop"]["source"]["request_id"], len(backend.calls)),
                         ("blocked", "scope_extension", before["stop"]["source"]["request_id"], calls))

    def test_rejected_first_plan_pauses_before_the_planning_decide(self):
        """A rejected first plan can pause before the replacement planning call."""
        def change(backend, kwargs, packet, result):
            if trigger_kind(kwargs, packet) == "plan" and "rejected_proposals" in packet:
                result["new_tasks"][0]["allowed_paths"] = ["src/**"]
        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as held:
            engine.start("Implement greet", scope=["src/**"], pause_after_plan=True)
        self.assertEqual((stops.of(held.exception)["kind"], stops.of(held.exception)["reason"]),
                         ("scope_extension", "initial_plan"))
        after = self.settle(engine, backend, reject_request=rejection(self, request_of(saved(engine)), "Plan inside src"))
        self.assertEqual(after["tasks"], [])
        self.assertEqual(status_summary(after)["status"], "paused")
        first = self.continued(engine, backend, "awaiting_approval")
        self.assertEqual((first["role"], first["packet"]["trigger"]["kind"], first["packet"]["rejected_proposals"][0]["reason"]),
                         ("commander", "plan", "Plan inside src"))

    def test_rejected_revision_pauses_before_the_decide_that_reads_it(self):
        engine, backend = self.held(implement_after_rejection())
        request_id = request_of(saved(engine))
        after = self.settle(engine, backend, reject_request=rejection(self, request_id))
        self.assertNotIn("pending_directive", after)
        first = self.continued(engine, backend)
        self.assertEqual((first["role"], first["packet"]["rejected_proposals"][0]["request_id"]), ("commander", request_id))

    def test_sealed_worker_return_replays_to_its_review_then_pauses(self):
        """Final ruling 1 (b): the replay runs before the execution loop clears the stop; with --step, the first pause wins."""
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with patch.object(TaskLifecycle, "publish_worker_result", once(TaskLifecycle.publish_worker_result)), \
                self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", plan())
        stopped = saved(engine)
        self.assertEqual(([receipt["phase"] for receipt in stopped["worker_receipts"].values()], stopped["stop"]["kind"]),
                         (["sealed"], "interrupted"))
        after = self.settle(engine, backend, step=True)
        self.assertEqual((after["pending_task"]["stage"], after["attempts"]), ("reviewing", {"greet": 1}))
        first = self.continued(engine, backend)
        self.assertEqual((first["role"], first["kind"]), ("reviewer", "review"))

    def test_invalid_original_pauses_before_its_automatic_redo(self):
        def invalid_once(backend, kwargs, packet, result):
            if kwargs["kind"] == "review" and sum(call["kind"] == "review" for call in backend.calls) == 1:
                result["summary"] = "x" * 4001
        original = Dispatcher.dispatch_once

        def stop_before_redo(dispatcher, role, kind, task_id, schema, packet, task=None, **kwargs):
            if role == "reviewer" and kwargs.get("retry_of"):
                raise KeyboardInterrupt
            return original(dispatcher, role, kind, task_id, schema, packet, task, **kwargs)
        backend = ScriptedBackend(invalid_once)
        engine = self.engine(backend)
        with patch.object(Dispatcher, "dispatch_once", stop_before_redo), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", plan())
        dispatches = saved(engine)["dispatches"]
        invalid, = [entry["id"] for entry in dispatches if entry.get("invalid_output")]
        after = self.settle(engine, backend)
        self.assertEqual(after["dispatches"], dispatches)
        self.continued(engine, backend)
        redo = saved(engine)["dispatches"][len(after["dispatches"])]
        self.assertEqual((redo["role"], redo["retry_of"]), ("reviewer", invalid))

    def test_unplanned_run_pauses_before_its_first_planning_decide(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with patch.object(Planner, "decide", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet")
        self.assertEqual(self.settle(engine, backend)["tasks"], [])
        first = self.continued(engine, backend)
        self.assertEqual((first["role"], first["packet"]["trigger"]["kind"]), ("commander", "plan"))

    def test_plan_approval_is_reported_again_unless_approved_then_paused(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        engine.start("Implement greet", plan(), pause_after_plan=True)
        self.assertEqual(self.engine(backend).resume(engine.run["id"], no_dispatch=True)["status"], "awaiting_approval")
        self.assertEqual((saved(engine)["plan_approvals"], backend.calls), ([], []))
        self.assertTrue(self.settle(engine, backend, approve=True)["plan_approvals"])
        self.assertEqual(self.continued(engine, backend)["role"], "worker")

    def test_pause_ends_with_its_resume_on_a_reused_runtime(self):
        backend = ScriptedBackend()
        runtime = self.engine(backend)
        runtime.start("Implement greet", plan(), pause_after_plan=True)
        paused = runtime.run["id"]
        self.assertEqual(approve_first_plan(runtime, paused, no_dispatch=True)["status"], "paused")
        self.assertEqual(backend.calls, [])
        self.assertEqual(runtime.start("Implement greet", plan())["status"], "completed")
        self.assertNotEqual(runtime.run["id"], paused)
        self.assertEqual([(call["role"], call["kind"]) for call in backend.calls],
                         [("worker", "implement"), ("reviewer", "review"), ("reviewer", "final_review")])
        self.assertEqual(saved(runtime)["status"], "completed")

    def test_whole_run_pause_after_verification_refuses_prepare_run(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with patch.object(FinalAcceptance, "final_review", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", plan())
        after = self.settle(engine, backend)
        record = after["final_history"][-1]
        self.assertEqual((record["phase"], record["status"]), ("reviewing", "running"))
        (self.repo / "input.txt").write_text("dependency")
        manifest = dict(schema_version=1, run_id=after["id"], head=after["expected_head"], source_root=".", max_files=1,
                        max_bytes=100, files=[dict(source="input.txt", destination="vendor/input.txt", mode=0o644,
                                                   sha256=hashlib.sha256(b"dependency").hexdigest(),
                                                   type="file", ownership="input_copy")])
        raw = (engine.directory / "state.json").read_bytes()
        with self.assertRaises(HarnessError) as refused:
            prepare_run(self.repo, after["id"], manifest)
        self.assertEqual((stops.of(refused.exception)["kind"], stops.of(refused.exception)["reason"]),
                         ("invalid_input", "run_state"))
        self.assertEqual((engine.directory / "state.json").read_bytes(), raw)
        self.assertEqual(self.continued(engine, backend)["kind"], "final_review")
        # A completed run is returned as it is.
        raw, calls = (engine.directory / "state.json").read_bytes(), len(backend.calls)
        self.assertEqual(self.engine(backend).resume(after["id"], no_dispatch=True)["status"], "completed")
        self.assertEqual(((engine.directory / "state.json").read_bytes(), len(backend.calls)), (raw, calls))

    def test_observer_failure_after_the_saved_pause_keeps_it(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with patch.object(FinalAcceptance, "final_review", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", plan())
        resumed = self.engine(backend)

        def observe(run):
            if run["status"] == "paused":
                raise OSError("observer failed after the pause was saved")
        resumed.context.on_save = observe
        events, calls = engine.directory / "events.jsonl", len(backend.calls)
        before = len(events.read_text().splitlines())
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            result = resumed.resume(engine.run["id"], no_dispatch=True)
        after = saved(engine)
        self.assertEqual((result["status"], after["status"], "stop" in after, len(backend.calls)),
                         ("paused", "paused", False, calls))
        # The failure after the save is reported, not swallowed.
        self.assertIn("observer failed after the pause was saved", errors.getvalue())
        later = [json.loads(line)["event"] for line in events.read_text().splitlines()[before:]]
        self.assertEqual(("run_stopped" in later, later[-1]), (False, "run_paused"))

    def test_reverify_re_verifies_then_pauses_before_the_whole_run_review(self):
        unavailable = HarnessError("Commander service unavailable")

        def unavailable_commander(backend, kwargs, packet, result):
            if kwargs["role"] == "commander":
                raise unavailable
        backend = ScriptedBackend(unavailable_commander)
        engine = self.engine(backend)
        with patch("harness.verification.run_process", side_effect=self.fail_final_check(timed_out=False)), \
                self.assertRaises(HarnessError) as raised:
            engine.start("Implement greet", plan())
        self.assertIs(raised.exception, unavailable)
        after = self.settle(engine, backend, reverify=True)
        self.assertEqual([(record["status"], record["phase"]) for record in after["final_history"]],
                         [("verification_failed", "finished"), ("running", "reviewing")])
        self.assertEqual(self.continued(engine, backend)["kind"], "final_review")

    def test_cli_records_the_option_and_exits_zero(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        engine.start("Implement greet", plan(), pause_after_plan=True)
        code, errors = run_cli(self, backend, ["resume", engine.run["id"], *approve_first_plan_args(self, engine.run["id"]), "--no-dispatch",
                                               "--operation-id", "op-settle"])
        self.assertEqual((code, saved(engine)["status"], backend.calls), (0, "paused", []), errors)
        record = read_json(self.repo / ".harness" / "operations" / "op-settle.json")
        self.assertEqual((record["arguments"]["no_dispatch"], record["result_status"]), (True, "paused"))
        self.assertIn("run_paused", [json.loads(line)["event"] for line in
                                     (engine.directory / "events.jsonl").read_text().splitlines()])
