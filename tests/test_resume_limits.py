import json
from unittest.mock import patch

from harness import limits, stops
from harness.util import HarnessError, read_json, write_json
from test_harness import (
    ROOT, RepoCase, cli_notice, crash_after_save, crash_point, run_cli, scratch,
    approve_first_plan, approve_first_plan_args, published_and_paused,
)
from test_runtime_changes import ScriptedBackend, decided


class ResumeLimitTests(RepoCase):
    def pause(self, backend=None):
        engine = self.engine(backend)
        published_and_paused(engine, "Implement greet", read_json(ROOT / "examples/plan.json"))
        return engine

    def events(self, engine, name):
        return [row for line in (engine.directory / "events.jsonl").read_text().splitlines()
                if (row := json.loads(line))["event"] == name]

    def test_cli_raises_one_task_then_pauses_for_a_constraint_and_replays_without_a_row(self):
        def block_first(backend, kwargs, packet, result):
            if len(backend.calls) == 1:
                result.update(status="blocked", blocker_kind="task", blockers=["Try a different implementation"])
            elif kwargs["role"] == "commander":
                decided(result, "implement", selected_task="greet", instruction="Keep the original signature",
                        reason="The constraint identifies how to resolve the worker blocker")

        self.config.data["runtime"]["max_attempts"] = 1
        backend = ScriptedBackend(block_first)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", read_json(ROOT / "examples/plan.json"))
        stop = stops.of(caught.exception)
        self.assertEqual((stop["kind"], stop["reason"]), ("budget", "task_attempts"))
        self.config.data["runtime"]["max_attempts"] = 5
        code, errors = run_cli(self, backend, ["resume", engine.run["id"]])
        self.assertEqual((code, cli_notice(errors)["reason"], len(backend.calls)), (3, "task_attempts", 1))
        before = read_json(engine.directory / "state.json")
        arguments = ["task_attempts.greet=2", "verify_timeout_seconds=301", "task_attempts.greet=2"]
        code, errors = run_cli(self, backend, ["resume", before["id"], "--no-dispatch", "--operation-id", "limit-first",
                                               "--limit=" + arguments[0], "--limit", arguments[1], "--limit", arguments[2]])
        self.assertEqual(code, 0, errors)
        after = read_json(engine.directory / "state.json")
        self.assertEqual((after["status"], after["agent_dispatches"]), ("paused", before["agent_dispatches"]))
        self.assertEqual(after["config_snapshot"], before["config_snapshot"])
        row, = after["limit_raises"]
        self.assertEqual(row, {"sequence": 1, "dispatch_count": len(before["dispatches"]), "changes": [
            {"key": "task_attempts.greet", "old": 1, "new": 2},
            {"key": "verify_timeout_seconds", "old": 300, "new": 301},
        ]})
        self.assertEqual([line for line in errors.splitlines() if line.startswith("[harness] 运行期上限已提高")],
                         ["[harness] 运行期上限已提高：task_attempts.greet 1 → 2、verify_timeout_seconds 300 → 301"])
        event, = self.events(engine, "limits_raised")
        self.assertEqual((event["sequence"], event["changes"]), (row["sequence"], row["changes"]))
        operation = read_json(self.repo / ".harness" / "operations" / "limit-first.json")
        self.assertEqual(operation["arguments"]["limit"], arguments)

        replay, errors = run_cli(self, backend, ["resume", before["id"], "--no-dispatch",
                                                *self.raise_resume_limits({"task_attempts.greet": 2,
                                                                            "verify_timeout_seconds": 301}, cli=True)])
        self.assertEqual(replay, 0, errors)
        self.assertEqual(self.events(engine, "limits_raised"), [event])
        self.assertEqual(read_json(engine.directory / "state.json")["limit_raises"], [row])

        constraint = scratch(self) / "constraint.json"
        write_json(constraint, {"task_id": "greet", "summary": "Keep the original function signature"})
        code, errors = run_cli(self, backend, ["constrain", before["id"], str(constraint)])
        self.assertEqual(code, 0, errors)
        result = self.engine(backend).resume(before["id"])
        self.assertEqual((result["status"], result["attempts"]), ("completed", {"greet": 2}))
        command = next(call for call in backend.calls if call["role"] == "commander")
        self.assertEqual(command["packet"]["task_constraints"]["greet"]["summary"], "Keep the original function signature")

    def test_batch_refusals_leave_the_ledger_and_configuration_adoption_untouched(self):
        backend = ScriptedBackend()
        engine = self.pause(backend)
        ledger = engine.directory / "state.json"
        before = ledger.read_bytes()
        self.config.data["runtime"]["quota_wait_max_seconds"] = 0
        for invalid, stage in (("context_chars=0", None), ("not_a_limit=2", None),
                               ("claude_max_turns_by_role.fable=200", None), ("task_attempts.bad.id=2", None),
                               ("context_chars=+5", None), ("context_chars=05", None),
                               ("context_chars=1000000000", None), ("agent_timeout_seconds=3701", None),
                               ("task_attempts.Greet=6", "unknown_task"),
                               ("context_chars=119999", "limit_below_current")):
            with self.subTest(argument=invalid):
                code, errors = run_cli(self, backend, ["resume", engine.run["id"], *approve_first_plan_args(self, engine.run["id"]), "--no-dispatch",
                                                       "--limit", "agent_timeout_seconds=3700", "--limit", invalid])
                notice = cli_notice(errors)
                self.assertEqual((code, notice["kind"], notice["reason"]),
                                 (2, "invalid_input", "cli_arguments" if stage is None else "run_state"))
                self.assertEqual(notice["data"], {"option": "--limit"} if stage is None else {"stage": stage})
                self.assertEqual(ledger.read_bytes(), before)
        self.assertEqual(self.events(engine, "limits_raised"), [])
        self.assertEqual(self.events(engine, "resume_config_changed"), [])
        self.assertEqual(backend.calls, [])

    def test_pending_first_plan_has_no_task_limit_and_terminal_runs_refuse_all_limits(self):
        backend = ScriptedBackend()

        def before_plan(*args, **kwargs):
            raise KeyboardInterrupt()

        engine = self.engine(backend)
        with patch.object(engine.services.scheduler, "execute", side_effect=before_plan), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet")
        path = engine.directory / "state.json"
        before = path.read_bytes()
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"], limit=["context_chars=130000", "task_attempts.greet=6"])
        self.assertEqual(stops.of(caught.exception)["data"]["stage"], "plan_unpublished")
        self.assertEqual(path.read_bytes(), before)
        self.engine(backend).abandon(engine.run["id"])
        for target, status in ((engine, "abandoned"), (self.engine(backend), "completed")):
            if status == "completed":
                target.start("Implement greet", read_json(ROOT / "examples/plan.json"))
            path = target.directory / "state.json"
            before = path.read_bytes()
            code, errors = run_cli(self, backend, ["resume", target.run["id"], "--limit", "context_chars=130000"])
            stop = cli_notice(errors)
            self.assertEqual((code, stop["kind"], stop["reason"], stop["data"]),
                             (2, "invalid_input", "run_state", {"status": status}))
            self.assertEqual(path.read_bytes(), before)

    def test_an_accepted_task_refuses_a_raise_and_leaves_other_limits_unchanged(self):
        self.config.data["runtime"]["max_agent_dispatches"] = 2
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", read_json(ROOT / "examples/plan.json"))
        self.assertEqual(stops.of(caught.exception)["reason"], "agent_dispatches")
        path = engine.directory / "state.json"
        self.assertIn("greet", read_json(path)["accepted"])
        before = path.read_bytes()
        code, errors = run_cli(self, backend, ["resume", engine.run["id"], "--limit", "max_agent_dispatches=5",
                                               "--limit", "task_attempts.greet=6"])
        stop = cli_notice(errors)
        self.assertEqual((code, stop["kind"], stop["reason"], stop["data"], stop["source"]),
                         (2, "invalid_input", "run_state", {"stage": "task_accepted"}, {"task_id": "greet"}))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.events(engine, "limits_raised"), [])

    def test_corrupt_adoption_is_run_wide_and_refused_before_resume_writes(self):
        engine = self.pause()
        ledger = engine.directory / "state.json"
        original = read_json(ledger)
        for bad in (None, {}, {"worker_commands": [], "quota_wait_max_seconds": True},
                    {"worker_commands": [{"cwd": "..", "argv": ["echo"]}], "quota_wait_max_seconds": 0}):
            with self.subTest(value=bad):
                write_json(ledger, {**original, "adopted_config": bad})
                before = ledger.read_bytes()
                with self.assertRaises(HarnessError) as caught:
                    self.engine().resume(engine.run["id"], limit=["context_chars=130000"])
                stop = stops.of(caught.exception)
                self.assertEqual((stop["kind"], stop["reason"]), ("evidence", "load_integrity"))
                self.assertEqual(ledger.read_bytes(), before)

    def test_interruption_before_and_after_commit_preserves_the_whole_batch(self):
        backend = ScriptedBackend()
        engine = self.pause(backend)
        ledger = engine.directory / "state.json"
        original = read_json(ledger)
        self.config.data["runtime"]["quota_wait_max_seconds"] = 0
        arguments = ["claude_max_turns=70", "claude_max_turns_by_role.commander=50"]
        args = dict(limit=arguments, no_dispatch=True, scope=["hello.py"])

        resumed = self.engine(backend)
        crash, die = crash_point(resumed)
        with crash, patch.object(resumed.services.decisions, "commit_resume_inputs", side_effect=lambda *a, **k: die()),                 self.assertRaises(KeyboardInterrupt):
            resumed.resume(engine.run["id"], **args)
        self.assertEqual(read_json(ledger), original)

        resumed = self.engine(backend)
        window, state = crash_after_save(resumed, lambda run: bool(run["limit_raises"]))
        with window, self.assertRaises(KeyboardInterrupt):
            resumed.resume(engine.run["id"], **args)
        self.assertTrue(state["fired"])
        middle = read_json(ledger)
        self.assertEqual((middle["adopted_config"]["quota_wait_max_seconds"], middle["scope"]), (0, ["hello.py"]))
        self.assertEqual(middle["config_snapshot"], original["config_snapshot"])
        self.assertEqual((limits.effective(middle).turns("commander"), limits.effective(middle).turns("reviewer")), (50, 70))
        self.assertEqual(backend.calls, [])

        # Replay also exercises order independence for the role pin and default.
        replay = self.engine(backend).resume(engine.run["id"], **{**args, "limit": arguments[::-1]})
        self.assertEqual(replay["limit_raises"], middle["limit_raises"])
        self.assertEqual(replay["status"], "paused")
        self.assertEqual(self.events(engine, "limits_raised"), [])
        self.assertEqual(backend.calls, [])
