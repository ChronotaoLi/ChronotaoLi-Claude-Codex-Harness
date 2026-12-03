import contextlib
import copy
import io
import json
import shutil
import signal
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from harness.versions import RUN_SCHEMA_VERSION
from harness.adapters import DemoBackend
from harness.cli import main
from harness.config import Config, normalized
from harness.runtime import Runtime
from harness.shared import asset_digest
from harness.util import HarnessError, group_alive, read_json, run_process, write_json
from test_harness import (ROOT, RepoCase, cli_notice, run_cli, scratch, write_operator_config,
                          write_project_config)
from test_harness import approve_first_plan
from test_harness import approve_first_plan_args


class ResumeConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.config = Config.load(ROOT / "harness.toml")

    def test_dispatch_budget_has_a_validated_starting_default(self):
        data = copy.deepcopy(self.config.data)
        del data["runtime"]["max_agent_dispatches"]
        self.assertEqual(normalized(data)["runtime"]["max_agent_dispatches"], 200)
        for value in (0, -1, True, "200"):
            invalid = copy.deepcopy(self.config.data)
            invalid["runtime"]["max_agent_dispatches"] = value
            with self.subTest(value=value), self.assertRaises(HarnessError):
                Config.validate(invalid)

    def test_command_grants_preserve_exact_argv_and_auditable_additions(self):
        first = {"cwd": ".", "argv": ["python3", "-c", "print('literal $(value)')"]}
        second = {"cwd": ".", "argv": ["rm", "--", "generated file.txt"]}
        self.config.data["permissions"]["worker_commands"] = [first]
        saved = copy.deepcopy(self.config.data)
        adopted = self.config.adopted()
        self.config.data["permissions"]["worker_commands"] = [second, first]
        current = copy.deepcopy(self.config.data)
        self.assertEqual(self.config.resume_changes(saved, adopted), {
            "worker_commands": {"old": [first], "new": [second, first], "added": [second]}})
        self.assertEqual(self.config.data, current)
        self.assertEqual(saved["permissions"]["worker_commands"], [first])
        adopted = self.config.adopted()
        self.config.data["permissions"]["worker_commands"] = [first, second]
        self.assertEqual(self.config.resume_changes(saved, adopted), {})

    def test_command_removals_and_argument_changes_remain_rejected(self):
        original = {"cwd": ".", "argv": ["rm", "--", "generated.txt"]}
        self.config.data["permissions"]["worker_commands"] = [original]
        saved = copy.deepcopy(self.config.data)
        adopted = self.config.adopted()
        for commands in ([], [{"cwd": ".", "argv": ["rm", "--", "different.txt"]}], [{"cwd": ".", "argv": ["rm", "generated.txt"]}]):
            self.config.data["permissions"]["worker_commands"] = commands
            with self.subTest(commands=commands), self.assertRaises(HarnessError):
                self.config.resume_changes(saved, adopted)

    def test_resume_allows_appending_literal_star_and_newline_commands(self):
        saved = copy.deepcopy(self.config.data)
        adopted = self.config.adopted()
        commands = [{"cwd": ".", "argv": ["echo", "*"]}, {"cwd": ".", "argv": ["echo", "line\nbreak"]}]
        self.config.data["permissions"]["worker_commands"] = commands
        changes = self.config.resume_changes(saved, adopted)
        self.assertEqual(changes["worker_commands"]["added"], commands)


class AssetPortabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def installation(self, name):
        root = self.root / name
        shutil.copytree(ROOT / "shared", root / "shared")
        return Config(root / "harness.toml", copy.deepcopy(Config.load(ROOT / "harness.toml").data))

    def test_identical_resources_relocate_without_invalidating_digest(self):
        original, relocated = self.installation("original"), self.installation("relocated")
        self.assertEqual(original.resume_changes(relocated.data, relocated.adopted()), {})
        self.assertEqual(asset_digest(original), asset_digest(relocated))
        for key in ("rules", "mcp"):
            path = relocated.asset(key)
            renamed = path.with_name("relocated-" + path.name)
            path.rename(renamed)
            relocated.data["shared"][key] = str(renamed)
        self.assertEqual(asset_digest(original), asset_digest(relocated))

    def test_content_and_skill_identity_changes_still_invalidate_digest(self):
        original = self.installation("original")
        baseline = asset_digest(original)
        for key in ("rules", "mcp"):
            changed = self.installation(key)
            path = changed.asset(key)
            path.write_bytes(path.read_bytes() + b"\n")
            with self.subTest(key=key):
                self.assertNotEqual(baseline, asset_digest(changed))
        changed = self.installation("skill-content")
        path = changed.asset("skills") / "harness-worker" / "SKILL.md"
        path.write_bytes(path.read_bytes() + b"\n")
        self.assertNotEqual(baseline, asset_digest(changed))
        changed = self.installation("skill-name")
        path = changed.asset("skills") / "harness-worker"
        path.rename(path.with_name("renamed-worker"))
        self.assertNotEqual(baseline, asset_digest(changed))
        changed = self.installation("skill-removed")
        shutil.rmtree(changed.asset("skills") / "harness-worker")
        self.assertNotEqual(baseline, asset_digest(changed))


class ResumeConfigurationIntegrationTests(RepoCase):
    def paused_run(self):
        engine = self.engine()
        engine.start("Implement greet", read_json(ROOT / "examples" / "plan.json"), pause_after_plan=True)
        return engine

    def test_additional_command_is_saved_and_audited_on_resume(self):
        engine = self.paused_run()
        command = {"cwd": ".", "argv": ["rm", "--", "generated file.txt"]}
        self.config.data["permissions"]["worker_commands"] = [command]
        result = approve_first_plan(self.engine(), engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["adopted_config"]["worker_commands"], [command])
        events = [json.loads(line) for line in (engine.directory / "events.jsonl").read_text().splitlines()]
        changes = [item["changes"] for item in events if item["event"] == "resume_config_changed"]
        self.assertEqual(changes, [{"worker_commands": {"old": [], "new": [command], "added": [command]}}])

    def test_removing_a_previously_adopted_grant_is_refused_before_a_raise(self):
        engine = self.paused_run()
        command = {"cwd": ".", "argv": [sys.executable, "--version"]}
        self.config.data["permissions"]["worker_commands"] = [command]
        adopted = self.engine().resume(engine.run["id"])
        self.assertEqual(adopted["adopted_config"]["worker_commands"], [command])
        self.assertEqual(adopted["config_snapshot"]["permissions"]["worker_commands"], [])
        self.config.data["permissions"]["worker_commands"].clear()
        path = engine.directory / "state.json"
        before = path.read_bytes()
        with self.assertRaises(HarnessError) as caught:
            approve_first_plan(self.engine(), engine.run["id"], limit=["context_chars=130000"])
        self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]),
                         ("config_mismatch", "immutable_config"))
        self.assertEqual(path.read_bytes(), before)

    def test_relocated_identical_shared_resources_can_resume_the_same_run(self):
        engine = self.paused_run()
        relocated = self.repo / ".harness" / "relocated-installation"
        shutil.copytree(ROOT / "shared", relocated / "shared")
        config = Config(relocated / "harness.toml", copy.deepcopy(self.config.data))
        result = approve_first_plan(Runtime(config, self.repo, backend=DemoBackend()), engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["asset_digest"], asset_digest(config))



class ResumeConfigurationFilesTests(RepoCase):
    """Resume loads both files as run does; only the effective configuration is compared with the snapshot (spec 2.5)."""

    def setUp(self):
        super().setUp()
        self.folder = scratch(self)
        self.operator = write_operator_config(self.folder / "first" / "harness.toml")
        self.project = write_project_config(self.repo, self.config.data["verification"]["commands"])
        code, errors = self.cli("run", "Implement greet", "--plan", str(ROOT / "examples" / "plan.json"),
                                "--pause-after-plan")
        self.assertEqual(code, 0, errors)
        (self.directory,) = (self.repo / ".harness" / "runs").iterdir()
        self.ledger = self.directory / "state.json"

    def cli(self, *argv, config=None):
        return run_cli(self, DemoBackend(), ["--config", str(config or self.operator), *argv], load=True)

    def resume(self, *options, config=None):
        return self.cli("resume", self.directory.name, *options, config=config)

    def changes(self):
        events = [json.loads(line) for line in (self.directory / "events.jsonl").read_text().splitlines()]
        return [item["changes"] for item in events if item["event"] == "resume_config_changed"]

    def test_only_worker_grants_and_wait_policy_are_adopted(self):
        created = read_json(self.ledger)
        # The ledger keeps its fields: the operator file's path and the effective configuration.
        self.assertEqual(created["config_path"], str(self.operator.resolve()))
        self.assertEqual(created["config_snapshot"]["verification"]["commands"], self.config.data["verification"]["commands"])
        command = {"cwd": ".", "argv": [sys.executable, "--version"]}
        self.operator.write_bytes(self.operator.read_bytes().replace(b"max_attempts = 5", b"max_attempts = 6"))
        write_project_config(self.repo, self.config.data["verification"]["commands"], [command])
        with self.project.open("a", encoding="utf-8") as output:
            output.write("\n[runtime]\nmax_agent_dispatches = 300\nquota_wait_max_seconds = 0\n")
        code, errors = self.resume(*approve_first_plan_args(self, self.directory.name))
        self.assertEqual(code, 0, errors)
        saved = read_json(self.ledger)
        self.assertEqual(saved["status"], "completed")
        self.assertEqual(saved["config_snapshot"], created["config_snapshot"])
        self.assertEqual(saved["adopted_config"], {"worker_commands": [command], "quota_wait_max_seconds": 0})
        self.assertEqual(saved["limit_raises"], [])
        self.assertEqual(self.changes(), [{"quota_wait_max_seconds": {"old": 21600, "new": 0},
                                           "worker_commands": {"old": [], "new": [command], "added": [command]}}])

    def test_other_differences_are_refused_and_leave_the_ledger_unchanged(self):
        operator, project = self.operator.read_bytes(), self.project.read_bytes()
        changes = {
            "verification commands": lambda: write_project_config(self.repo, [{"cwd": ".", "argv": [sys.executable, "-c", "pass"]}]),
            "fresh checkout": lambda: self.project.write_bytes(
                project.replace(b"[verification]\n", b"[verification]\nfresh_checkout = true\n")),
            "reviewer model": lambda: self.operator.write_bytes(
                operator.replace(b'model = "gpt-6.2-sol"', b'model = "gpt-6.2-sol-other"')),
            "memory expiry": lambda: self.operator.write_bytes(
                operator.replace(b"task_ttl_days = 180", b"task_ttl_days = 90")),
        }
        for name, change in changes.items():
            with self.subTest(change=name):
                change()
                self.assertNotEqual((self.operator.read_bytes(), self.project.read_bytes()), (operator, project))
                saved = self.ledger.read_bytes()
                code, errors = self.resume(*approve_first_plan_args(self, self.directory.name))
                self.assertEqual(code, 2, errors)
                stop = cli_notice(errors)
                self.assertEqual((stop["kind"], stop["reason"]), ("config_mismatch", "immutable_config"))
                self.assertEqual(self.ledger.read_bytes(), saved)
                self.operator.write_bytes(operator)
                self.project.write_bytes(project)
        code, errors = self.resume(*approve_first_plan_args(self, self.directory.name))
        self.assertEqual(code, 0, errors)
        self.assertEqual(read_json(self.ledger)["status"], "completed")
        self.assertEqual(self.changes(), [])

    def test_moved_operator_file_and_comment_edits_resume_as_before(self):
        # No gate on the file path or digest: the same effective configuration resumes.
        moved = self.folder / "second" / "harness.toml"
        moved.parent.mkdir()
        moved.write_bytes(self.operator.read_bytes())
        edits = (("operator file moved", lambda: None),
                 ("comment in the operator file", lambda: moved.write_bytes(b"# annotated\n" + moved.read_bytes())),
                 ("comment in the project file", lambda: self.project.write_bytes(
                     self.project.read_bytes() + b"# annotated\n")))
        for name, edit in edits:
            with self.subTest(edit=name):
                edit()
                code, errors = self.resume(config=moved)
                self.assertEqual(code, 0, errors)
                # Reported again as before, not refused: the plan still waits for approval.
                self.assertEqual(cli_notice(errors)["kind"], "plan_approval")
        code, errors = self.resume(*approve_first_plan_args(self, self.directory.name), config=moved)
        self.assertEqual(code, 0, errors)
        self.assertEqual(read_json(self.ledger)["status"], "completed")
        self.assertEqual(self.changes(), [])

class CLIBoundaryTests(RepoCase):
    def invoke(self, args, **patches):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch("harness.cli.Config.load", return_value=self.config))
            stack.enter_context(patch("harness.operations.probe_cli", return_value={"path": None, "version": None}))
            for name, value in patches.items():
                stack.enter_context(patch("harness.cli." + name, value))
            stack.enter_context(contextlib.redirect_stdout(output))
            stack.enter_context(contextlib.redirect_stderr(errors))
            code = main(["--repo", str(self.repo), *args])
        return code, output.getvalue(), errors.getvalue()

    def test_specific_status_rejects_nonobject_ledger_without_traceback(self):
        path = self.repo / ".harness" / "runs" / "run_broken" / "state.json"
        for value in ([], None, "invalid", 7):
            write_json(path, value)
            code, output, errors = self.invoke(["status", "run_broken"])
            with self.subTest(value=value):
                self.assertEqual(code, 2)
                self.assertEqual(output, "")
                # A non-object is not a current-version ledger: the shared refusal, no field read.
                stop = cli_notice(errors)
                self.assertEqual((stop["kind"], stop["reason"], stop["data"]),
                                 ("unsupported_ledger", "ledger_version", {"supported": RUN_SCHEMA_VERSION}))
                self.assertNotIn("Traceback", errors)
                self.assertEqual(read_json(path), value)

    def test_resume_rejects_invalid_ledger_shape_without_rewriting_evidence(self):
        path = self.repo / ".harness" / "runs" / "run_broken" / "state.json"
        for value in ([], None, "invalid", 7, {"schema_version": 4}, {"schema_version": 3}):
            write_json(path, value)
            code, output, errors = self.invoke(["resume", "run_broken"])
            with self.subTest(value=value):
                self.assertEqual(code, 2)
                self.assertEqual(output, "")
                stop = cli_notice(errors)
                expected = {"supported": RUN_SCHEMA_VERSION}
                if isinstance(value, dict):
                    expected["schema_version"] = value["schema_version"]
                self.assertEqual((stop["kind"], stop["reason"], stop["data"]),
                                 ("unsupported_ledger", "ledger_version", expected))
                self.assertNotIn("Traceback", errors)
                self.assertEqual(read_json(path), value)

    def test_corrupt_sqlite_is_reported_and_programming_errors_are_not_hidden(self):
        path = self.repo / ".harness" / "memory.sqlite3"
        path.parent.mkdir()
        path.write_bytes(b"damaged sqlite database")
        code, _, errors = self.invoke(["memory", "export"])
        self.assertEqual(code, 1)
        stop = cli_notice(errors)
        self.assertEqual((stop["kind"], stop["reason"], stop["data"]["error_type"]),
                         ("runtime_failure", "database", "DatabaseError"))
        self.assertNotIn("Traceback", errors)
        self.assertEqual(path.read_bytes(), b"damaged sqlite database")
        for error in (sqlite3.ProgrammingError, sqlite3.InterfaceError, TypeError, AttributeError):
            with self.subTest(error=error), self.assertRaises(error):
                self.invoke(["memory", "export"], Memory=Mock(side_effect=error("implementation defect")))

    def test_explicit_reverification_is_forwarded(self):
        engine = Mock()
        engine.resume.return_value = {"id": "run_test", "status": "completed", "branch": "branch", "worktree": "tree"}
        code, output, errors = self.invoke(["resume", "run_test", "--reverify"], Runtime=Mock(return_value=engine))
        self.assertEqual(code, 0, errors)
        self.assertEqual(json.loads(output)["status"], "completed")
        engine.resume.assert_called_once_with("run_test", approve_plan=None, step=False, reverify=True)

    @unittest.skipUnless(hasattr(signal, "SIGHUP"), "SIGHUP is a POSIX signal")
    def test_hangup_preserves_interrupted_run_and_restores_signal_handlers(self):
        class HangupBackend(DemoBackend):
            def invoke(self, **kwargs):
                if kwargs["role"] == "worker":
                    run_process([sys.executable, "-c",
                                 "import os, signal, time; os.kill(os.getppid(), signal.SIGHUP); time.sleep(30)"],
                                kwargs["cwd"], kwargs["job"] / "signal-child", on_start=kwargs["on_start"])
                return super().invoke(**kwargs)

        engine = Runtime(self.config, self.repo, backend=HangupBackend())
        previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGHUP)}
        code, _, errors = self.invoke(["run", "Implement greet", "--plan", str(ROOT / "examples" / "plan.json")],
                                      Runtime=Mock(return_value=engine))
        self.assertEqual(code, 130, errors)
        saved = read_json(engine.directory / "state.json")
        self.assertEqual(saved["status"], "interrupted")
        self.assertEqual(saved["accepted"], {})
        self.assertTrue(engine.worktree.is_dir())
        dispatch = saved["dispatches"][-1]
        self.assertTrue(dispatch["pgid"])
        self.assertTrue(dispatch["exit_confirmed"])
        self.assertFalse(group_alive(dispatch["pgid"]))
        self.assertEqual({sig: signal.getsignal(sig) for sig in previous}, previous)


if __name__ == "__main__":
    unittest.main()
