"""Dispatch events observe the ledger: prepared, invoked and finished, never a budget source."""
import copy
from contextlib import ExitStack
import io
import json
import unittest
from unittest.mock import patch

from harness import limits, observe, run_context, worker_receipts
from harness.cli import status_summary
from harness.diagnostics import remaining_model_calls
from harness.scheduler import Step
from harness.util import HarnessError, read_json, write_json
from harness.watch_cli import watch_run
from test_harness import RepoCase, ROOT, assert_stop
from test_observe import StateCase, dispatch, ledger
from test_runtime_changes import ScriptedBackend, decided

DISPATCH_EVENTS = ("dispatch_prepared", "dispatch_started", "dispatch_finished")


def events(engine):
    return [json.loads(line) for line in (engine.directory / "events.jsonl").read_text().splitlines()]


def two_tasks():
    plan = read_json(ROOT / "examples" / "plan.json")
    second = copy.deepcopy(plan["tasks"][0])
    second.update(id="polish", title="Polish greet", depends_on=["greet"])
    plan["tasks"].append(second)
    return plan


class DispatchEventLifecycleTests(RepoCase):
    def plan(self):
        return read_json(ROOT / "examples" / "plan.json")

    def test_completed_run_has_one_started_event_per_counted_model_call(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        result = engine.start("Implement greet", self.plan())
        self.assertEqual(result["status"], "completed")
        records = events(engine)
        started = [e for e in records if e["event"] == "dispatch_started"]
        model = [d for d in result["dispatches"] if d["role"] != "verification"]
        self.assertEqual(len(started), result["agent_dispatches"])
        self.assertEqual(len(started), len(backend.calls))
        self.assertEqual({e["dispatch_id"] for e in started}, {d["id"] for d in model if d["invoked"] is True})
        self.assertTrue(all(e["invoked"] is True for e in started))
        prepared = [e["dispatch_id"] for e in records if e["event"] == "dispatch_prepared"]
        self.assertEqual(prepared, [d["id"] for d in model])
        finished = {e["dispatch_id"]: e for e in records if e["event"] == "dispatch_finished"}
        self.assertEqual(set(finished), {d["id"] for d in model})
        self.assertTrue(all(finished[d["id"]]["invoked"] is d["invoked"] for d in model))
        for ident in prepared:
            order = [e["event"] for e in records if e.get("dispatch_id") == ident and e["event"] in DISPATCH_EVENTS]
            self.assertEqual(order, list(DISPATCH_EVENTS))
        # Local verification processes are not model calls and never had dispatch events.
        verification = {d["id"] for d in result["dispatches"] if d["role"] == "verification"}
        self.assertTrue(verification)
        self.assertFalse(verification & {e.get("dispatch_id") for e in records})

    @staticmethod
    def block_first_worker(backend, kwargs, packet, result):
        if kwargs["role"] == "worker" and len(backend.calls) == 1:
            result.update(status="blocked", blocker_kind="task", blockers=["Need another attempt"])
        elif kwargs["role"] == "commander" and packet["trigger"].get("current_task"):
            decided(result, "implement", selected_task="greet", instruction="Complete greet")

    def test_exhausted_dispatch_budget_leaves_only_context_report(self):
        self.assert_budget_refused("max_agent_dispatches", "agent_dispatches")

    def test_exhausted_worker_attempt_budget_leaves_only_context_report(self):
        self.assert_budget_refused("max_attempts", "task_attempts")

    def assert_budget_refused(self, config_key, reason):
        self.config.data["runtime"][config_key] = 1
        backend = ScriptedBackend(self.block_first_worker)
        engine = self.engine(backend)
        dispatch = engine.services.dispatch
        budgets = engine.services.budgets
        original_dispatch = dispatch.dispatch_once
        original_attempt = budgets.require_task_attempt
        refused = []

        def dispatch_once(*args, **kwargs):
            before = read_json(engine.directory / "state.json")
            jobs = set((engine.directory / "dispatches").glob("*"))
            records = [event for event in events(engine) if event["event"] in DISPATCH_EVENTS]
            try:
                with patch.object(budgets, "require_task_attempt", wraps=original_attempt):
                    return original_dispatch(*args, **kwargs)
            except HarnessError:
                refused.append((before, jobs, records))
                raise

        with ExitStack() as patches:
            patches.enter_context(patch.object(dispatch, "dispatch_once", side_effect=dispatch_once))
            if reason == "task_attempts":
                # Give the dispatcher a second worker request after the first spent
                # the budget. The real last gate still runs within dispatch_once.
                patches.enter_context(patch.object(budgets, "require_task_attempt"))
                scheduler = engine.services.scheduler
                next_step = scheduler._next_step

                def worker_step(**kwargs):
                    step = next_step(**kwargs)
                    if engine.run["attempts"] and step.kind == "decide":
                        task, = engine.run["tasks"]
                        return Step("worker", (task, {"instruction": None}))
                    return step

                patches.enter_context(patch.object(scheduler, "_next_step", side_effect=worker_step))
            with self.assertRaises(HarnessError) as caught:
                engine.start("Implement greet", self.plan())

        self.assertEqual(caught.exception.stop["reason"], reason)
        ((before, jobs, records),) = refused
        self.assertEqual((caught.exception.stop["data"]["used"], caught.exception.stop["data"]["limit"]), (1, 1))
        saved = read_json(engine.directory / "state.json")
        for key in ("dispatches", "agent_dispatches", "attempts", "worker_receipts"):
            self.assertEqual(saved[key], before[key])
        self.assertEqual(saved["attempts"], {"greet": 1})
        self.assertEqual([call["role"] for call in backend.calls], ["worker"])
        self.assertEqual([e for e in events(engine) if e["event"] in DISPATCH_EVENTS], records)
        job, = set((engine.directory / "dispatches").iterdir()) - jobs
        self.assertEqual({path.name for path in job.iterdir()}, {"context-report.json"})

        self.assertEqual(saved["config_snapshot"]["runtime"][config_key], 1)
        key, raised = ("task_attempts.greet", 2) if reason == "task_attempts" else (config_key, 5)
        saved["limit_raises"].append(limits.prepare(saved, {key: raised}))
        write_json(engine.directory / "state.json", saved)
        result = self.engine(backend).resume(saved["id"])
        self.assertEqual(result["status"], "completed")
        first, second = [entry for entry in result["dispatches"] if entry["role"] == "worker"]
        self.assertTrue(first["invoked"] and second["invoked"])
        self.assertNotEqual(second["id"], job.name)

    def test_review_candidate_gate_leaves_no_prepared_entry(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        packets = engine.services.packets
        assemble = packets.role_input
        review_jobs = []

        def wrong_candidate(**kwargs):
            contract, required = assemble(**kwargs)
            if kwargs["kind"] == "review":
                review_jobs.append(kwargs["dispatch_id"])
                required["packet"]["diff_artifact"] = str(engine.directory / "wrong.diff")
            return contract, required

        with patch.object(packets, "role_input", wrong_candidate), self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]),
                         ("evidence", "runtime_integrity"))
        ident, = review_jobs
        saved, records = self.review_preparation_state(engine, backend, ident)
        self.assertNotIn(ident, {entry["id"] for entry in saved["dispatches"]})
        self.assertEqual(records, [])
        self.assert_fresh_review_on_resume(engine, backend, ident)

    def test_review_request_write_failure_finishes_prepared_entry(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        write_json = worker_receipts.write_json
        review_jobs = []

        def fail_request(path, value):
            if path.name == "request.json":
                review_jobs.append(path.parent.name)
                raise OSError("injected review request write failure")
            return write_json(path, value)

        with patch.object(worker_receipts, "write_json", fail_request), self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]),
                         ("runtime_failure", "io"))
        ident, = review_jobs
        saved, records = self.review_preparation_state(engine, backend, ident)
        entry, = [row for row in saved["dispatches"] if row["id"] == ident]
        self.assertEqual((entry["status"], entry["invoked"], entry["exit_confirmed"]), ("failed", False, True))
        self.assertNotIn("review_request", entry)
        self.assertNotIn("call_limits", entry)
        self.assertEqual([e["event"] for e in records], ["dispatch_prepared", "dispatch_finished"])
        self.assertIs(records[-1]["invoked"], False)
        self.assert_fresh_review_on_resume(engine, backend, ident)

    def review_preparation_state(self, engine, backend, ident):
        saved = read_json(engine.directory / "state.json")
        self.assertEqual(saved["agent_dispatches"], 1)
        self.assertEqual(saved["attempts"], {"greet": 1})
        self.assertEqual(saved["review_receipts"], {})
        self.assertEqual([call["role"] for call in backend.calls], ["worker"])
        job = engine.directory / "dispatches" / ident
        self.assertEqual({path.name for path in job.iterdir()}, {"context-report.json"})
        records = [e for e in events(engine) if e.get("dispatch_id") == ident and e["event"] in DISPATCH_EVENTS]
        return saved, records

    def assert_fresh_review_on_resume(self, engine, backend, old_id):
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        review, = [entry for entry in result["dispatches"]
                   if entry["role"] == "reviewer" and entry["kind"] == "review" and entry["invoked"]]
        self.assertNotEqual(review["id"], old_id)
        self.assertEqual(result["attempts"], {"greet": 1})

    def test_failed_event_appends_change_neither_invocation_nor_outcome(self):
        real = run_context.append_event
        for failing in (DISPATCH_EVENTS, ("dispatch_started",)):
            with self.subTest(failing=failing):
                self.setUp()

                def append(path, run_id, event, **fields):
                    if event in failing:
                        raise OSError("synthetic event log failure")
                    return real(path, run_id, event, **fields)
                backend = ScriptedBackend()
                engine = self.engine(backend)
                with patch("harness.run_context.append_event", side_effect=append):
                    result = engine.start("Implement greet", self.plan())
                self.assertEqual(result["status"], "completed")
                saved = read_json(engine.directory / "state.json")
                model = [d for d in saved["dispatches"] if d["role"] != "verification"]
                self.assertEqual(len(backend.calls), len(model))
                self.assertEqual(saved["agent_dispatches"], len(model))
                self.assertTrue(all(d["invoked"] is True for d in model))
                names = [e["event"] for e in events(engine)]
                self.assertFalse(set(failing) & set(names))
                self.assertIn("run_completed", names)

    def test_replayed_worker_receipt_emits_no_second_start(self):
        from harness.worker_receipts import WorkerReceipts
        real = WorkerReceipts.finish
        interrupted = []

        def crash_once(receipts, key, task):
            if not interrupted:
                interrupted.append(key)
                raise KeyboardInterrupt()
            return real(receipts, key, task)
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with patch.object(WorkerReceipts, "finish", crash_once), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", self.plan())
        self.assertIn("worker:implement:greet", read_json(engine.directory / "state.json")["worker_receipts"])
        with patch.object(WorkerReceipts, "finish", crash_once):
            result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual([call["role"] for call in backend.calls].count("worker"), 1)
        started = [e for e in events(engine) if e["event"] == "dispatch_started"]
        self.assertEqual(len(started), result["agent_dispatches"])
        worker, = [d["id"] for d in result["dispatches"] if d["role"] == "worker"]
        self.assertEqual(sum(e["dispatch_id"] == worker for e in started), 1)

    def test_dispatch_limit_stop_reports_lower_bound_for_two_unaccepted_tasks(self):
        self.config.data["runtime"]["max_agent_dispatches"] = 1
        backend = ScriptedBackend(self.block_first_worker)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as raised:
            engine.start("Implement greet twice", two_tasks())
        assert_stop(self, raised.exception, "budget", "agent_dispatches",
                    data={"minimum_remaining_calls": 5, "limit_basis": "lower_bound"})
        saved = read_json(engine.directory / "state.json")
        summary = status_summary(saved)
        self.assertEqual(summary["remaining_model_calls"]["lower_bound"], 5)
        self.assertEqual(summary["remaining_model_calls"]["tasks"], {"greet": 2, "polish": 2})
        self.assertEqual(summary["stop"]["data"]["minimum_remaining_calls"], 5)
        self.assertEqual(saved["config_snapshot"]["runtime"]["max_agent_dispatches"], 1)
        self.assertEqual(saved["stop"]["data"]["minimum_remaining_calls"], 5)
        saved["limit_raises"].append(limits.prepare(saved, {"max_agent_dispatches": 10}))
        write_json(engine.directory / "state.json", saved)
        self.assertEqual(self.engine(backend).resume(saved["id"])["status"], "completed")

    def test_dispatch_limit_stop_with_candidate_awaiting_review_reports_two(self):
        # Worker returns, local verification passes, then the task review exceeds the limit.
        self.config.data["runtime"]["max_agent_dispatches"] = 1
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as raised:
            engine.start("Implement greet", self.plan())
        assert_stop(self, raised.exception, "budget", "agent_dispatches",
                    data={"minimum_remaining_calls": 2, "limit_basis": "lower_bound"})
        saved = read_json(engine.directory / "state.json")
        self.assertEqual(saved["pending_task"]["stage"], "reviewing")
        self.assertEqual([call["role"] for call in backend.calls], ["worker"])
        bound = status_summary(saved)["remaining_model_calls"]
        self.assertEqual((bound["lower_bound"], bound["tasks"], bound["final_review"]), (2, {"greet": 1}, 1))
        # Raising only the dispatch limit finishes in exactly the reported calls.
        resumed = self.engine(backend).resume(saved["id"], **self.raise_resume_limits({"max_agent_dispatches": 3}))
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(len(backend.calls) - 1, 2)


class LowerBoundStageTests(unittest.TestCase):
    def run_state(self, **fields):
        base = {"status": "blocked", "tasks": [{"id": "a"}, {"id": "b"}, {"id": "c"}], "accepted": {},
                "review_receipts": {}, "worker_receipts": {}, "final_history": [], "expected_head": "h1"}
        base.update(fields)
        return base

    def test_each_recorded_stage_counts_only_calls_it_still_needs(self):
        cases = [
            ({}, {"a": 2, "b": 2, "c": 2}, 1),
            ({"accepted": {"a": {}}, "pending_acceptance": {"task_id": "b"}}, {"b": 0, "c": 2}, 1),
            ({"pending_task": {"task_id": "a", "stage": "verifying"}}, {"a": 1, "b": 2, "c": 2}, 1),
            ({"worker_receipts": {"worker:implement:a": {}}}, {"a": 1, "b": 2, "c": 2}, 1),
            ({"pending_task": {"task_id": "a", "stage": "reviewing"},
              "review_receipts": {"reviewer:review:a": {}}}, {"a": 0, "b": 2, "c": 2}, 1),
            ({"accepted": {"a": {}, "b": {}, "c": {}}}, {}, 1),
            ({"accepted": {"a": {}, "b": {}, "c": {}},
              "final_history": [{"status": "approved", "head": "old"}]}, {}, 1),
            ({"accepted": {"a": {}, "b": {}, "c": {}},
              "final_history": [{"status": "rejected", "head": "h1"}, {"status": "approved", "head": "h1"}]}, {}, 0),
            ({"accepted": {"a": {}, "b": {}, "c": {}},
              "review_receipts": {"reviewer:final_review:final": {}}}, {}, 0),
            ({"accepted": {"a": {}, "b": {}},
              "final_history": [{"status": "approved", "head": "h1"}]}, {"c": 2}, 1),
        ]
        for fields, tasks, final in cases:
            with self.subTest(fields=fields):
                bound = remaining_model_calls(self.run_state(**fields))
                self.assertEqual(bound["tasks"], tasks)
                self.assertEqual(bound["final_review"], final)
                self.assertEqual(bound["lower_bound"], sum(tasks.values()) + final)
                self.assertIn(f"至少还需 {bound['lower_bound']} 次", bound["message"])

    def test_terminal_and_damaged_ledgers_never_raise(self):
        self.assertIsNone(remaining_model_calls({"status": "completed"}))
        self.assertIsNone(remaining_model_calls({"status": "abandoned"}))
        damaged = remaining_model_calls({"status": "blocked", "tasks": "x", "accepted": [], "pending_task": 3,
                                         "review_receipts": None, "final_history": {}})
        self.assertEqual(damaged["lower_bound"], 1)


class EventObservationTests(StateCase):
    def test_repeated_or_contradicting_events_project_from_ledger_only(self):
        prepared = dispatch(role="reviewer", kind="review", invoked=False, process_state="prepared",
                            status="failed")
        invoked = dispatch(provider_usage={"provider": "claude", "reported_cost_usd": 0.5})
        run_id = self.save(ledger("run_events", status="blocked",
                                  dispatches=[invoked, prepared], agent_dispatches=1))
        usage = {"provider": "claude", "reported_cost_usd": 9.0}
        lines = [{"time": 1.0, "event": "dispatch_started", "run_id": run_id, "dispatch_id": invoked["id"]},
                 {"time": 2.0, "event": "dispatch_finished", "run_id": run_id, "dispatch_id": invoked["id"],
                  "status": "completed", "provider_usage": usage},
                 {"time": 3.0, "event": "dispatch_finished", "run_id": run_id, "dispatch_id": invoked["id"],
                  "status": "completed", "provider_usage": usage},
                 {"time": 4.0, "event": "dispatch_started", "run_id": run_id, "dispatch_id": prepared["id"]},
                 {"time": 5.0, "event": "dispatch_finished", "run_id": run_id, "dispatch_id": prepared["id"],
                  "status": "failed"}]
        (self.state / "runs" / run_id / "events.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))
        detail = observe.run_detail(self.state, run_id)
        self.assertIsNone(detail["summary_error"])
        rows = {row["id"]: row for row in detail["dispatches"]}
        self.assertEqual(rows[invoked["id"]]["finished_at"], 2.0)
        self.assertEqual(rows[prepared["id"]]["invocation_class"], "known_not_invoked")
        # Invocation counts come only from the two ledger rows; the row keeps its own usage as written.
        self.assertEqual(detail["invocations"]["counted_dispatches"], 2)
        self.assertEqual(detail["invocations"]["by_provider"]["claude"]["invoked"], 1)
        self.assertEqual(detail["invocations"]["known_not_invoked"], 1)
        self.assertEqual(rows[invoked["id"]]["provider_usage"]["reported_cost_usd"], 0.5)
        self.assertIn("dispatch_prepared", detail["notes"]["events"])
        output = io.StringIO()
        with patch("harness.watch_cli.RunWatcher") as watcher:
            watcher.return_value.backend = "fixture"
            self.assertEqual(watch_run(self.state, run_id, stdout=output), 0)
        snapshot, = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(snapshot["status"], "blocked")
        self.assertEqual(snapshot["active_dispatch_count"], 0)


if __name__ == "__main__":
    unittest.main()
