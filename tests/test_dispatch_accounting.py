import copy
from pathlib import Path
from unittest.mock import patch

from harness import stops
from harness.shared import read_skill
from harness.util import HarnessError, read_json, write_json
from test_engine_repairs import RecordingBackend
from test_harness import RepoCase, ROOT, after_role_input, assert_stop
from test_runtime_changes import finding


class DispatchAccountingTests(RepoCase):
    def plan(self):
        return read_json(ROOT / "examples" / "plan.json")

    def test_worker_context_overflow_preserves_budget_and_pristine_dispatch_on_resume(self):
        def lengthy_worker_skill(path, name):
            return "Worker instructions " * 2000 if name == "harness-worker" else read_skill(path, name)

        self.config.data["runtime"].update(max_attempts=1, context_chars=32000)
        backend = RecordingBackend()
        engine = self.engine(backend)
        with patch("harness.packets.read_skill", side_effect=lengthy_worker_skill):
            with self.assertRaises(HarnessError):
                engine.start("Implement greet", self.plan())
            for _ in range(2):
                with self.assertRaises(HarnessError):
                    self.engine(backend).resume(engine.run["id"])
                saved = read_json(engine.directory / "state.json")
                self.assertEqual(saved["attempts"], {})
                self.assertEqual(sum(saved["attempts"].values()), 0)
                self.assertEqual(saved["agent_dispatches"], 0)
                self.assertEqual(backend.requests, [])
            result = self.engine(backend).resume(engine.run["id"],
                **self.raise_resume_limits({"context_chars": 100000}))
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["attempts"], {"greet": 1})
        self.assertFalse(any(call["role"] == "commander" for call in backend.calls))

    def test_snapshot_failure_leaves_no_prepared_dispatch(self):
        backend = RecordingBackend()
        engine = self.engine(backend)
        original_snapshot = engine.context.snapshot
        prepared = []
        after_input, _ = after_role_input(engine, "worker", lambda: prepared.append(True))

        def unreadable_candidate():
            if prepared:
                raise HarnessError("injected snapshot failure",
                                   stop=stops.make("runtime_failure", "invariant"))
            return original_snapshot()

        with after_input, patch.object(engine.context, "snapshot", unreadable_candidate), \
                self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        self.assertEqual(caught.exception.stop["reason"], "invariant")
        saved = read_json(engine.directory / "state.json")
        self.assertEqual(saved["dispatches"], [])
        self.assertEqual(saved["attempts"], {})
        self.assertEqual(sum(saved["attempts"].values()), 0)
        self.assertEqual(saved["agent_dispatches"], 0)
        self.assertEqual(backend.requests, [])

    def test_exhausted_dispatch_budget_does_not_spend_worker_attempt(self):
        plan = self.plan()
        second = copy.deepcopy(plan["tasks"][0])
        second.update(id="second", title="Second independent review")
        plan["tasks"].append(second)
        self.config.data["runtime"]["max_agent_dispatches"] = 1
        backend = RecordingBackend()
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", plan)
        assert_stop(self, caught.exception, "budget", "agent_dispatches",
                    data={"limit_key": "max_agent_dispatches", "limit": 1, "used": 1})
        saved = read_json(engine.directory / "state.json")
        self.assertEqual(saved["agent_dispatches"], 1)
        self.assertEqual(saved["attempts"], {})
        self.assertEqual(sum(saved["attempts"].values()), 0)
        self.assertEqual([call["role"] for call in backend.calls], ["commander"])
        commander, = saved["dispatches"]
        self.assertIs(commander["invoked"], True)

    def test_backend_failure_keeps_worker_and_dispatch_counts_persisted_together(self):
        def unavailable(backend, kwargs, packet):
            if kwargs["role"] == "worker":
                saved = read_json(kwargs["run_path"])
                self.assertEqual(saved["attempts"], {"greet": 1})
                self.assertEqual(sum(saved["attempts"].values()), 1)
                self.assertEqual(saved["agent_dispatches"], 1)
                raise HarnessError("worker provider unavailable")

        self.config.data["runtime"]["max_attempts"] = 1
        backend = RecordingBackend()
        backend.before_result = unavailable
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "provider_failure", "unknown",
                    data={"role": "worker", "provider": "claude", "attempt_charged": True},
                    source={"dispatch_id": engine.run["dispatches"][-1]["id"], "task_id": "greet"})
        saved = read_json(engine.directory / "state.json")
        self.assertEqual(saved["attempts"], {"greet": 1})
        self.assertEqual(sum(saved["attempts"].values()), 1)
        self.assertEqual(saved["agent_dispatches"], 1)
        self.assertFalse((backend.requests[0]["job"] / "response.json").exists())
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(saved["id"])
        assert_stop(self, caught.exception, "budget", "task_attempts",
                    data={"limit": 1, "used": 1},
                    source={"task_id": "greet"})
        self.assertEqual(len(backend.requests), 1)
