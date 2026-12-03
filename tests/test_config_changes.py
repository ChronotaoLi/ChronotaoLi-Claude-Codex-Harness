import copy
import json
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness.adapters import CLIBackend
from harness.config import Config
from harness.contracts import REVIEW, WORK, envelope, review_schema, validate
from harness.shared import toml_value
from harness.util import HarnessError, read_json, write_json
from test_harness import assert_stop
from test_runtime_changes import review_output


ROOT = Path(__file__).resolve().parents[1]
PROJECT_SECTIONS = ("verification", "permissions")


class ConfigChangesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data = Config.load(ROOT / "harness.toml").data
        self.data["shared"] = {key: str(ROOT / path) for key, path in self.data["shared"].items()}

    def write(self, data):
        """The operator file and the project file of one effective configuration."""
        operator, project = self.root / "harness.toml", self.root / "target" / ".harness" / "project.toml"
        project.parent.mkdir(parents=True, exist_ok=True)
        for path, keep in ((operator, lambda key: key not in PROJECT_SECTIONS),
                           (project, lambda key: key in PROJECT_SECTIONS)):
            path.write_text("\n".join(f"{key} = {toml_value(value)}" for key, value in data.items() if keep(key)),
                            encoding="utf-8")
        return operator, project

    def load(self, data=None):
        return Config.load(*self.write(self.data if data is None else data))

    def test_new_configuration_gets_defaults_but_incomplete_saved_snapshot_is_rejected(self):
        del self.data["permissions"]
        del self.data["memory"]
        del self.data["runtime"]["max_attempts"]
        del self.data["runtime"]["max_agent_dispatches"]
        config = self.load()
        self.assertEqual(config.data["runtime"]["max_attempts"], 5)
        self.assertEqual(config.data["runtime"]["max_agent_dispatches"], 200)
        self.assertEqual(config.data["permissions"]["worker_commands"], [])
        self.assertEqual(config.data["memory"], {"task_ttl_days": 180, "knowledge_ttl_days": 180})
        before = copy.deepcopy(self.data)
        with self.assertRaisesRegex(HarnessError, '配置快照字段缺失'):
            config.resume_changes(self.data, config.adopted())
        self.assertEqual(self.data, before)
        self.assertEqual(config.resume_changes(config.data, config.adopted()), {})

    # Keys earlier versions accepted, and a value each used to take; plus one never known.
    UNKNOWN = {
        "max_total_attempts": 60, "claude_output_mode": "legacy_json", "max_replans": 2,
        "max_final_attempts": 3, "max_tasks": 20, "no_such_key": 1,
    }

    def test_unknown_keys_including_removed_ones_are_rejected_without_hints(self):
        messages = set()
        for key, value in self.UNKNOWN.items():
            with self.subTest(key=key):
                data = copy.deepcopy(self.data)
                data["runtime"][key] = value
                with self.assertRaises(HarnessError) as raised:
                    self.load(data)
                self.assertIn(f"runtime.{key}", str(raised.exception))
                self.assertIn(str((self.root / "harness.toml").resolve()), str(raised.exception))
                messages.add(str(raised.exception).replace(key, "KEY"))
            with self.subTest(key=key, snapshot=True):
                # A saved snapshot carrying the key is equally unknown, never silently dropped.
                config = self.load()
                self.assertNotIn(key, config.data["runtime"])
                snapshot = copy.deepcopy(config.data)
                snapshot["runtime"][key] = value
                with self.assertRaisesRegex(HarnessError, f"未知配置键：runtime.{key}"):
                    config.resume_changes(snapshot, config.adopted())
        # The generic error alone: no per-key migration hint, never silently ignored.
        self.assertEqual(len(messages), 1, messages)

    def test_cli_startup_reports_an_unknown_key_before_any_run(self):
        import contextlib
        import io
        import subprocess
        from harness.cli import main
        repo = self.root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        for key, value in self.UNKNOWN.items():
            with self.subTest(key=key):
                data = copy.deepcopy(self.data)
                data["runtime"][key] = value
                path, _ = self.write(data)
                errors = io.StringIO()
                with contextlib.redirect_stderr(errors), contextlib.redirect_stdout(io.StringIO()):
                    code = main(["--config", str(path), "--repo", str(repo), "resume", "run_missing"])
                self.assertEqual(code, 2)
                first, notice = errors.getvalue().splitlines()
                self.assertTrue(first.startswith("harness: "), first)
                self.assertIn(f"runtime.{key}", first)
                self.assertIn(str(path.resolve()), first)
                stop = json.loads(notice.removeprefix("[harness-json] "))["stop"]
                self.assertEqual((stop["kind"], stop["reason"], stop["exit_code"], stop["data"], stop["source"]),
                                 ("invalid_input", "config_file", 2, {"file": "operator"},
                                  {"artifact": str(path.resolve())}))
                self.assertFalse((repo / ".harness").exists())

    def test_rejects_unsupported_codex_worker_before_dispatch(self):
        self.assertEqual(self.load().data["roles"]["worker"]["cli"], "claude")
        self.data["roles"]["worker"]["cli"] = "codex"
        with self.assertRaises(HarnessError) as caught:
            self.load()
        assert_stop(self, caught.exception, "invalid_input", "config_file")

    def test_runtime_budgets_reject_boolean_zero_and_negative_values(self):
        for key in self.data["runtime"]:
            if key in ("claude_max_turns_by_role", "quota_wait_max_seconds"):
                continue
            for value in (True, False, -1, 0):
                data = copy.deepcopy(self.data)
                data["runtime"][key] = value
                with self.subTest(key=key, value=value), self.assertRaises(HarnessError):
                    self.load(data)
        # The quota wait limit is a policy, not a budget: 0 disables it; it is otherwise a non-negative integer.
        for value in (True, False, -1, 1.5, "60"):
            data = copy.deepcopy(self.data)
            data["runtime"]["quota_wait_max_seconds"] = value
            with self.subTest(key="quota_wait_max_seconds", value=value), self.assertRaises(HarnessError):
                self.load(data)
        for value in (0, 1, 21600):
            data = copy.deepcopy(self.data)
            data["runtime"]["quota_wait_max_seconds"] = value
            self.assertEqual(self.load(data).data["runtime"]["quota_wait_max_seconds"], value)

    def test_memory_ttl_allows_disabled_expiry_but_rejects_invalid_values(self):
        self.data["memory"] = {"task_ttl_days": 0, "knowledge_ttl_days": 0}
        self.assertEqual(self.load().data["memory"]["task_ttl_days"], 0)
        for value in (-1, True, "180"):
            self.data["memory"]["knowledge_ttl_days"] = value
            with self.subTest(value=value), self.assertRaises(HarnessError):
                self.load()

    def test_worker_permissions_require_exact_command_arrays(self):
        for argv in ([], [""], ["npm", 7], ["echo", "bad\0arg"]):
            self.data["permissions"]["worker_commands"] = [{"cwd": ".", "argv": argv}]
            with self.subTest(argv=argv), self.assertRaises(HarnessError):
                self.load()
        for commands in ("npm test", ["npm test"], [["npm", "test"]]):
            self.data["permissions"]["worker_commands"] = commands
            with self.subTest(commands=commands), self.assertRaises(HarnessError):
                self.load()
        self.data["permissions"]["worker_commands"] = [{"cwd": ".", "argv": ["npm", "run", "build"]}]
        self.assertEqual(self.load().data["permissions"]["worker_commands"], [{"cwd": ".", "argv": ["npm", "run", "build"]}])

    def test_worker_commands_preserve_literal_star_and_line_breaks(self):
        commands = [{"cwd": ".", "argv": ["echo", "*", "a\nb", "a\rb"]}]
        self.data["permissions"]["worker_commands"] = commands
        self.assertEqual(self.load().data["permissions"]["worker_commands"], commands)

    def test_resume_ignores_valid_file_changes_to_creation_limits(self):
        config = self.load()
        snapshot = copy.deepcopy(config.data)
        adopted = config.adopted()
        original = copy.deepcopy((snapshot, adopted))
        for key, value in snapshot["runtime"].items():
            if key in ("quota_wait_max_seconds", "claude_max_turns_by_role"):
                continue
            for new in (value - 1, value + 1):
                with self.subTest(key=key, new=new):
                    config.data["runtime"][key] = new
                    self.assertEqual(config.resume_changes(snapshot, adopted), {})
        self.assertEqual((snapshot, adopted), original)

    def test_resume_rejects_model_acceptance_and_other_fixed_config_changes(self):
        mutations = [
            ("roles", "reviewer", "model", "configured-other-model"),
            ("roles", "reviewer", "effort", "low"),
            ("verification", "commands", [{"cwd": ".", "argv": ["true"]}]),
            ("shared", "rules", "different-rules.md"),
            ("memory", "task_ttl_days", 365),
        ]
        for *keys, value in mutations:
            config = self.load()
            snapshot = copy.deepcopy(config.data)
            target = config.data
            for key in keys[:-1]:
                target = target[key]
            target[keys[-1]] = value
            with self.subTest(keys=keys), self.assertRaisesRegex(HarnessError, "配置已改变"):
                config.resume_changes(snapshot, config.adopted())

    def resumed(self, section, key, saved, current):
        """resume_changes of a snapshot holding ``saved`` at section.key against ``current``; the snapshot is left unchanged."""
        self.data[section][key] = copy.deepcopy(saved)
        config = self.load()
        snapshot = copy.deepcopy(config.data)
        adopted = config.adopted()
        config.data[section][key] = copy.deepcopy(current)
        try:
            return config.resume_changes(snapshot, adopted)
        finally:
            self.assertEqual(snapshot[section][key], saved)

    def test_resume_compares_worker_grants_as_a_multiset_of_exact_directory_and_argv_pairs(self):
        a, b, c = ({"cwd": cwd, "argv": ["flutter", "test"]} for cwd in ("a/app", "b/app", "c/app"))
        # One name precomposed and decomposed: two directory strings, so two grants.
        cafe, cafe_nfd = ({"cwd": cwd, "argv": ["flutter", "test"]} for cwd in ("caf\u00e9", "cafe\u0301"))
        lint = {"cwd": ".", "argv": ["make", "lint"]}
        grants = lambda saved, current: self.resumed("permissions", "worker_commands", saved, current)
        # The same argv in another directory, anywhere in the list, is a relaxation; added in the current order.
        self.assertEqual(grants([a, lint], [b, a, lint]), {"worker_commands": {"old": [a, lint], "new": [b, a, lint], "added": [b]}})
        self.assertEqual(grants([cafe, lint], [cafe, cafe_nfd, lint]),
                         {"worker_commands": {"old": [cafe, lint], "new": [cafe, cafe_nfd, lint], "added": [cafe_nfd]}})
        self.assertEqual(grants([a, lint], [c, a, b, lint])["worker_commands"]["added"], [c, b])
        self.assertEqual(grants([a, lint, a], [a, a, lint, a])["worker_commands"]["added"], [a])
        # Reordering is no change, a pair saved twice included.
        self.assertEqual(grants([a, lint], [lint, a]), {})
        self.assertEqual(grants([a, lint, a], [lint, a, a]), {})
        refused = {"directory changed": ([a, lint], [{**a, "cwd": "A/app"}, lint]),
                   "directory case changed back": ([{**a, "cwd": "A/app"}, lint], [a, lint]),
                   "decomposed": ([cafe, lint], [cafe_nfd, lint]),
                   "precomposed": ([cafe_nfd, lint], [cafe, lint]),
                   "moved to the root": ([a, lint], [{**a, "cwd": "."}, lint]),
                   "argv changed": ([a, lint], [{**a, "argv": ["flutter", "test", "-v"]}, lint]),
                   "removed": ([a, lint], [lint, b]),
                   "a pair saved twice kept once": ([a, lint, a], [a, lint, b])}
        for name, (saved, current) in refused.items():
            with self.subTest(name), self.assertRaisesRegex(HarnessError, "配置已改变"):
                grants(saved, current)

    def test_resume_requires_verification_and_setup_commands_unchanged_in_order_and_directory(self):
        test, app = {"cwd": ".", "argv": ["make", "test"]}, {"cwd": "app", "argv": ["flutter", "test"]}
        self.data["verification"]["fresh_checkout"] = True
        for key in ("commands", "setup_commands"):
            self.assertEqual(self.resumed("verification", key, [test, app], [test, app]), {})
            # Reordered, moved to another directory (case, level), another argv in the same directory, removed, added.
            for current in ([app, test], [test, {**app, "cwd": "App"}], [test, {**app, "cwd": "."}],
                            [test, {**app, "argv": ["flutter", "test", "-v"]}], [{**test, "argv": ["make", "check"]}, app],
                            [test], [test, app, app]):
                with self.subTest(key=key, current=current), self.assertRaisesRegex(HarnessError, "配置已改变"):
                    self.resumed("verification", key, [test, app], current)

    def command(self, config, role, model=None):
        job = self.root / "dispatch"
        job.mkdir(exist_ok=True)
        argv = CLIBackend(config, self.root / ".harness").command(
            role, model or config.role("commander", "fable"), self.root, job, {}, None)
        settings = json.loads(argv[argv.index("--settings") + 1])
        return argv, settings["permissions"]["allow"]

    def test_claude_readonly_roles_get_constrained_inspection_without_worker_commands(self):
        self.data["permissions"]["worker_commands"] = [{"cwd": ".", "argv": ["npm", "run", "build"]}]
        config = self.load()
        for role in ("commander", "reviewer"):
            argv, allow = self.command(config, role)
            with self.subTest(role=role):
                self.assertIn("Bash", argv[argv.index("--tools") + 1].split(","))
                self.assertNotIn("Edit", allow)
                self.assertNotIn("Write", allow)
                self.assertNotIn("Bash(npm run build)", allow)
                self.assertIn("Bash(git --no-pager diff --no-ext-diff --no-textconv -- *)", allow)
                self.assertIn("Bash(git --no-pager show --no-ext-diff --no-textconv HEAD -- *)", allow)
                self.assertIn("Bash(rg -- *)", allow)
                self.assertIn("Bash(wc -- *)", allow)
                self.assertFalse(any(rule.startswith("Bash(find") for rule in allow))
                self.assertNotIn("Bash", allow)
                self.assertNotIn("Bash(git *)", allow)
                self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")

    def test_worker_configured_commands_add_no_bash_rules(self):
        readonly = ["Bash(" + shlex.join(cmd) + " *)" for cmd in Config.readonly_commands()]
        # A plain root command, a literal *, quoted punctuation, an argv inside a read-only prefix
        # and a subdirectory command.
        verification = [{"cwd": ".", "argv": ["python3", "-m", "unittest", "-v"]},
                        {"cwd": ".", "argv": ["python3", "-c", "print(2 * 3)"]}]
        worker = [{"cwd": ".", "argv": ["python3", "-c", "print('comma, paren() and $(literal)')"]},
                  {"cwd": ".", "argv": ["ls", "--", "."]}, {"cwd": "app", "argv": ["flutter", "test"]},
                  {"cwd": "app", "argv": ["ls", "--", "lib"]}]
        for name, commands in (("none", ([], [])), ("configured", (verification, worker))):
            self.data["verification"]["commands"], self.data["permissions"]["worker_commands"] = commands
            config = self.load()
            job = self.root / ("dispatch-" + name)
            job.mkdir()
            argv = CLIBackend(config, self.root / ".harness").command("worker", config.role("worker"), self.root, job, {}, None)
            allow = json.loads(argv[argv.index("--settings") + 1])["permissions"]["allow"]
            with self.subTest(commands=name):
                self.assertEqual([rule for rule in allow if rule.startswith("Bash(")], readonly)
                self.assertIn("Bash", argv[argv.index("--tools") + 1].split(","))
                # The same commands stay broker grants.
                self.assertIn("mcp__harness_commands", allow)
                self.assertEqual([c["command"] for c in read_json(job / "commands.json")["commands"]], commands[0] + commands[1])
                self.assertIn("Edit(/" + self.root.resolve().as_posix() + "/**)", allow)
                self.assertNotIn("Edit", allow)
                self.assertNotIn("Write", allow)
                self.assertEqual(argv[argv.index("--disallowedTools") + 1], "Agent,Task")

    def test_verification_literal_star_never_becomes_wildcard_permission(self):
        self.data["verification"]["commands"] = [{"cwd": ".", "argv": ["python3", "-c", "print(2 * 3)"]}]
        config = self.load()
        _, allow = self.command(config, "worker", config.role("worker"))
        self.assertFalse(any(rule.startswith("Bash(python3") for rule in allow))
        self.assertEqual(config.data["verification"]["commands"], [{"cwd": ".", "argv": ["python3", "-c", "print(2 * 3)"]}])

    def test_adapter_keeps_exact_model_and_fresh_process_options(self):
        config = self.load()
        for cli in ("claude", "codex"):
            model = {"cli": cli, "model": "exact-configured-model-v7", "effort": "high"}
            job = self.root / cli
            job.mkdir()
            argv = CLIBackend(config, self.root / ".harness").command("reviewer", model, self.root, job, {}, None)
            with self.subTest(cli=cli):
                self.assertEqual(argv[argv.index("--model") + 1], model["model"])
                self.assertIn("--no-session-persistence" if cli == "claude" else "--ephemeral", argv)
                self.assertFalse(set(argv) & {"--resume", "--continue", "--fallback-model", "--dangerously-skip-permissions"})
                if cli == "claude":
                    # One output mode: the JSON terminal, never stream-json with its --verbose.
                    self.assertEqual(argv[argv.index("--output-format") + 1], "json")
                    self.assertFalse({"stream-json", "--verbose"} & set(argv))
        worker = CLIBackend(config, self.root / ".harness").command(
            "worker", config.role("worker"), self.root, self.root / "claude", {}, None)
        self.assertEqual(worker[worker.index("--output-format") + 1], "json")
        self.assertFalse({"stream-json", "--verbose"} & set(worker))

    def test_adapter_rejects_codex_worker_even_if_config_was_mutated(self):
        config = self.load()
        config.data["roles"]["worker"]["cli"] = "codex"
        job = self.root / "missing-job"
        with self.assertRaisesRegex(HarnessError, "不能配置为 worker"):
            CLIBackend(config, self.root / ".harness").command("worker", config.role("worker"), self.root, job, {}, None)
        self.assertFalse(job.exists())

    def test_readonly_adapters_disable_automatic_project_instruction_loading(self):
        config = self.load()
        for cli in ("codex", "claude"):
            for role in ("commander", "reviewer"):
                job = self.root / f"{cli}-{role}"
                job.mkdir()
                model = {"cli": cli, "model": "exact-configured-model-v7", "effort": "high"}
                argv = CLIBackend(config, self.root / ".harness").command(
                    role, model, self.root, job, {}, None)
                with self.subTest(cli=cli, role=role):
                    if cli == "codex":
                        overrides = [argv[index + 1] for index, arg in enumerate(argv) if arg == "-c"]
                        self.assertIn("project_doc_max_bytes=0", overrides)
                        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
                    else:
                        self.assertEqual(argv[argv.index("--setting-sources") + 1], "")

    def test_provider_projection_preserves_identity_and_structure_with_local_bounds(self):
        config = self.load()
        schema = envelope(review_schema([{"key": "f1"}]), "task-exact", "dispatch-exact")
        original = copy.deepcopy(schema)
        core = {"type", "properties", "required", "additionalProperties", "items", "enum"}
        bounds = {
            "codex": {"maxLength", "pattern", "minItems", "maxItems", "minimum", "maximum"},
            "claude": {"maxLength", "maxItems", "uniqueItems", "minimum", "maximum"},
        }

        def check_projection(local, wire, cli):
            self.assertEqual(set(wire), (core | bounds[cli]) & set(local))
            for key in {"type", "additionalProperties", "enum"} | bounds[cli]:
                if key in local:
                    self.assertEqual(wire[key], local[key])
            if "properties" in local:
                expected_required = (list(local["properties"]) if cli == "codex"
                                     else local.get("required", []))
                self.assertEqual(wire.get("required", []), expected_required)
                self.assertEqual(set(wire["properties"]), set(local["properties"]))
                for key in local["properties"]:
                    check_projection(local["properties"][key], wire["properties"][key], cli)
            if "items" in local:
                check_projection(local["items"], wire["items"], cli)

        for cli in ("claude", "codex"):
            job = self.root / cli
            job.mkdir()
            argv = CLIBackend(config, self.root / ".harness").command(
                "reviewer", {"cli": cli, "model": "exact-model", "effort": "high"},
                self.root, job, schema, None)
            if cli == "claude":
                wire = json.loads(argv[argv.index("--json-schema") + 1])
            else:
                wire = read_json(Path(argv[argv.index("--output-schema") + 1]))
            with self.subTest(cli=cli):
                check_projection(schema, wire, cli)
                self.assertEqual(read_json(job / "provider-schema.json"), wire)
                self.assertEqual(schema, original)
        duplicate_keys = {"task_id": "task-exact", "dispatch_id": "dispatch-exact",
                          **review_output(summary="Checked sources", approved_memory_keys=["same", "same"])}
        with self.assertRaisesRegex(HarnessError, "duplicate entries"):
            validate(duplicate_keys, envelope(REVIEW, "task-exact", "dispatch-exact"))
        proposal = {"key": "storage", "abstract": "Storage", "content": "SQLite", "source_paths": ["store.py"]}
        oversized = {"status": "completed", "summary": "Implemented", "evidence": [], "blockers": [],
                     "blocker_kind": "none", "proposed_memories": [proposal] * 9}
        with self.assertRaisesRegex(HarnessError, "array length"):
            validate(oversized, WORK)

    def test_invocation_retains_full_local_schema_beside_provider_projection(self):
        config = self.load()
        state_root = self.root / ".harness"
        job = state_root / "runs" / "test-run" / "dispatches" / "dispatch-exact"
        job.mkdir(parents=True)
        schema = envelope(REVIEW, "task-exact", "dispatch-exact")
        response = {"task_id": "task-exact", "dispatch_id": "dispatch-exact",
                    **review_output(summary="Offline adapter test", approved_memory_keys=[])}

        def simulated_process(*args, **kwargs):
            write_json(job / "response.json", response)
            return 0

        with patch("harness.adapters.run_process", side_effect=simulated_process):
            value = CLIBackend(config, state_root).invoke(
                role="reviewer", model=config.role("reviewer"), cwd=self.root, job=job,
                schema=schema, prompt="Offline test", run_path=None,
                call_limits={"agent_timeout_seconds": 60, "verify_timeout_seconds": 30, "claude_max_turns": None},
                on_start=lambda _: None)
        self.assertEqual(value, response)
        self.assertEqual(read_json(job / "schema.json"), schema)
        self.assertTrue(read_json(job / "schema.json")["properties"]["approved_memory_keys"]["uniqueItems"])
        self.assertNotIn("uniqueItems", read_json(job / "provider-schema.json")["properties"]["approved_memory_keys"])


if __name__ == "__main__":
    unittest.main()
