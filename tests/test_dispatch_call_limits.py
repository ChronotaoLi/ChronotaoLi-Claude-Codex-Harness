import json
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from harness import limits
from harness.adapters import CLIBackend, DemoBackend
from harness.runtime import Runtime
from harness.util import read_json, run_process, write_json
from test_harness import RepoCase, ROOT, commit_recorder, approve_first_plan
from test_provider_usage import FixtureCLIBackend


class CapturingBackend(FixtureCLIBackend):
    def __init__(self, config, state):
        super().__init__(config, state)
        self.generated = {}
        self.invocation_started = {}

    def invoke(self, **kwargs):
        self.invocation_started[kwargs["job"].name] = time.monotonic()
        return super().invoke(**kwargs)

    def command(self, role, model, cwd, job, schema, run_path):
        argv = CLIBackend.command(self, role, model, cwd, job, schema, run_path)
        entry = next(entry for entry in read_json(run_path)["dispatches"] if entry["id"] == job.name)
        self.generated[job.name] = (argv, entry, time.monotonic())
        return super().command(role, model, cwd, job, schema, run_path)


class DispatchCallLimitTests(RepoCase):
    def test_adapter_enforces_the_same_limits_as_each_saved_invocation(self):
        runtime = self.config.data["runtime"]
        runtime.update(agent_timeout_seconds=41, verify_timeout_seconds=17,
                       claude_max_turns_by_role={"commander": 71, "worker": 72})
        backend = CapturingBackend(self.config, self.repo / ".harness")
        engine = Runtime(self.config, self.repo, commander="fable", backend=backend)

        # A real adapter command and supervisor, with local fixture processes for provider output.
        process_deadlines = {}

        def inspect_process(argv, cwd, log, **kwargs):
            process_deadlines[log.parent.name] = kwargs["execution_deadline"]
            return run_process(argv, cwd, log, **kwargs)

        record_commits, commits = commit_recorder()
        with record_commits, patch("harness.adapters.run_process", side_effect=inspect_process):
            # Pause after a local plan, then use the runtime's next entry to make the worker and reviews.
            first = engine.start("Implement greet", read_json(ROOT / "examples" / "plan.json"), pause_after_plan=True)
            self.assertEqual(first["dispatches"], [])
            run = approve_first_plan(engine, first["id"])
        self.assertEqual(run["status"], "completed")
        self.assertEqual({entry["role"] for _, entry, _ in backend.generated.values()}, {"worker", "reviewer"})
        for ident, (argv, entry, command_at) in backend.generated.items():
            role = entry["role"]
            turns = 72 if role == "worker" else None
            frozen = {"agent_timeout_seconds": 41, "claude_max_turns": turns, "verify_timeout_seconds": 17}
            self.assertEqual(entry["call_limits"], frozen)
            history = [(item, state["agent_dispatches"]) for state in commits for item in state["dispatches"]
                       if item["id"] == ident]
            prepared, prior_count = history[0]
            self.assertFalse(prepared["invoked"])
            self.assertNotIn("call_limits", prepared)
            invoked, charged_count = next((item, count) for item, count in history if item["invoked"])
            self.assertEqual(invoked["call_limits"], frozen)
            self.assertEqual(charged_count, prior_count + 1)
            self.assertGreaterEqual(process_deadlines[ident], backend.invocation_started[ident] + 41)
            self.assertLessEqual(process_deadlines[ident], command_at + 41)
            job = engine.directory / "dispatches" / ident
            if role == "worker":
                self.assertEqual(argv[argv.index("--max-turns") + 1], "72")
                self.assertEqual(read_json(job / "mcp.json")["mcpServers"]["harness_commands"]["timeout"], 27000)
                manifest = read_json(job / "commands.json")
                self.assertEqual(manifest["timeout"], 17)
                self.assertEqual(manifest["parent_deadline"], process_deadlines[ident])
            else:
                self.assertEqual(argv[0], "codex")
                self.assertNotIn("--max-turns", argv)

    def test_fable_plan_uses_the_commander_override_and_retains_its_original_values(self):
        runtime = self.config.data["runtime"]
        runtime.update(agent_timeout_seconds=61, verify_timeout_seconds=24, claude_max_turns=70,
                       claude_max_turns_by_role={"commander": 71, "worker": 72})

        class PlanBackend(CapturingBackend):
            def command(self, role, model, cwd, job, schema, run_path):
                argv = super().command(role, model, cwd, job, schema, run_path)
                if role == "commander":
                    with tempfile.TemporaryDirectory() as scratch:
                        value = DemoBackend().invoke(
                            role=role, model=model, cwd=cwd, job=Path(scratch), schema=schema, run_path=None,
                            prompt=(job / "prompt.txt").read_text(), on_start=None, call_limits=self._call_limits)
                    argv[-1] = json.dumps(value)
                return argv

        backend = PlanBackend(self.config, self.repo / ".harness")
        engine = Runtime(self.config, self.repo, commander="fable", backend=backend)
        stopped = engine.start("Implement greet", pause_after_plan=True)
        first = stopped["dispatches"][0]
        argv, _, _ = backend.generated[first["id"]]
        self.assertEqual(argv[0], "claude")
        self.assertEqual(argv[argv.index("--max-turns") + 1], "71")
        self.assertEqual(argv[argv.index("--model") + 1], self.config.role("commander", "fable")["model"])
        frozen = {"agent_timeout_seconds": 61, "claude_max_turns": 71, "verify_timeout_seconds": 24}
        self.assertEqual(first["call_limits"], frozen)
        # Seed an accepted raise with the same pure planner the resume option uses.
        stopped["limit_raises"].append(limits.prepare(stopped, {
            "agent_timeout_seconds": 80, "verify_timeout_seconds": 30, "claude_max_turns_by_role.worker": 85}))
        write_json(engine.directory / "state.json", stopped)
        result = approve_first_plan(Runtime(self.config, self.repo, backend=backend), stopped["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["dispatches"][0]["call_limits"], frozen)
        worker = next(entry for entry in result["dispatches"] if entry["role"] == "worker")
        self.assertEqual(worker["call_limits"], {
            "agent_timeout_seconds": 80, "claude_max_turns": 85, "verify_timeout_seconds": 30})
        argv, _, _ = backend.generated[worker["id"]]
        self.assertEqual(argv[argv.index("--max-turns") + 1], "85")
        self.assertEqual(read_json(engine.directory / "dispatches" / worker["id"] / "commands.json")["timeout"], 30)
