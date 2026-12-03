"""A completed run saves one bounded observation of ignored files."""
import io
import json
import sys
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from git_isolation import fixture_git
from harness import git, observe
from harness.cli import main
from harness.util import HarnessError, read_json, write_json
from test_harness import ROOT, RepoCase, write_project_config
from test_runtime_changes import ScriptedBackend


class CompletionIgnoredFilesTests(RepoCase):
    def setUp(self):
        super().setUp()
        with (self.repo / ".gitignore").open("a") as rules:
            rules.write("artifacts/\nbuild/\n")
        fixture_git(self.repo, "add", ".gitignore")
        fixture_git(self.repo, "commit", "-m", "Ignore fixture output")
        commands = [{"cwd": ".", "argv": [sys.executable, "-B", "-m", "unittest", "-v"]}]
        write_project_config(self.repo, commands)
        self.config.data["verification"]["commands"] = commands
        self.plan = ROOT / "examples" / "plan.json"

    def cli(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["--repo", str(self.repo), *args]), 0)
        return json.loads(output.getvalue())

    def backend_with_artifacts(self, make_artifacts):
        def after_worker(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                worktree = kwargs["cwd"]
                (worktree / "artifacts").mkdir()
                (worktree / "build").mkdir()
                make_artifacts(worktree)
        return ScriptedBackend(after_worker)

    def test_cli_and_handoff_save_files_and_cleanup_keeps_the_observation(self):
        def make(worktree):
            (worktree / "artifacts/small").write_bytes(b"x")
            (worktree / "artifacts/large").write_bytes(b"x" * 4096)
            (worktree / "build/other").write_bytes(b"y")
            (worktree / "build/transient").write_bytes(b"gone after Git lists it")
            (worktree / "artifacts/link").symlink_to("large")
            (worktree / "artifacts/empty").mkdir()
            nested = worktree / "artifacts/nested"
            nested.mkdir()
            fixture_git(nested, "init")
            (nested / "internal").write_text("never listed")

        def list_then_remove(worktree, *, binding):
            names = git_ignored_files(worktree, binding=binding)
            (worktree / "build/transient").unlink()
            return names

        git_ignored_files = git.ignored_files
        with patch("harness.run_context.CLIBackend", return_value=self.backend_with_artifacts(make)), \
                patch.object(git, "ignored_files", side_effect=list_then_remove) as listed:
            started = self.cli("run", "Implement greet", "--plan", str(self.plan))
        listed.assert_called_once()
        ident = started["id"]
        state = self.repo / ".harness"
        directory = state / "runs" / ident
        saved = read_json(directory / "state.json")
        observation = saved["result"]["ignored_files"]
        self.assertEqual(observation["status"], "observed")
        self.assertEqual(observation["worktree"], saved["worktree"])
        self.assertEqual(datetime.fromisoformat(observation["observed_at"]).utcoffset(), timedelta(0))
        self.assertEqual(observation["entries"], [
            {"path": "artifacts/large", "bytes": 4096},
            {"path": "artifacts/small", "bytes": 1},
            {"path": "build/other", "bytes": 1},
            {"path": "artifacts/link", "bytes": None},
            {"path": "artifacts/nested/", "bytes": None},
            {"path": "build/transient", "bytes": None},
        ])
        self.assertEqual((observation["entry_count"], observation["omitted_count"]), (6, 0))
        self.assertEqual(started["result"]["ignored_files"], observation)
        self.assertEqual(read_json(directory / "handoff.json")["result"]["ignored_files"], observation)
        self.assertEqual(self.cli("status", ident)["result"]["ignored_files"], observation)

        worktree = Path(saved["worktree"])
        (worktree / "build/late").write_bytes(b"after completion")
        with patch.object(git, "ignored_files", side_effect=AssertionError("must not observe again")):
            preview = self.cli("cleanup-run", ident, "--remove-ignored")
            self.assertEqual(preview["worktree"]["ignored_paths"]["entries"], ["artifacts/", "build/"])
            self.cli("cleanup-run", ident, "--remove", "--remove-ignored")
            self.assertFalse(worktree.exists())
            self.assertEqual(self.cli("status", ident)["result"]["ignored_files"], observation)
            self.assertEqual(observe.run_detail(state, ident)["summary"]["result"]["ignored_files"], observation)

    def test_entry_and_encoded_size_limits_keep_largest_prefix(self):
        for stem, expected_count in (("small", 100), ("界" * 75, 32)):
            with self.subTest(name=stem[:5]):
                def make(worktree):
                    for index in range(150):
                        (worktree / "artifacts" / f"{stem}-{index:03d}").write_bytes(b"x")
                    (worktree / "build/large").write_bytes(b"x" * 4096)

                run = self.engine(self.backend_with_artifacts(make)).start("Implement greet", read_json(self.plan))
                observation = run["result"]["ignored_files"]
                entries = observation["entries"]
                self.assertEqual(observation["entry_count"], 151)
                self.assertEqual(entries[0], {"path": "build/large", "bytes": 4096})
                self.assertEqual(entries[1], {"path": f"artifacts/{stem}-000", "bytes": 1})
                self.assertEqual(len(entries), expected_count)
                self.assertEqual(observation["omitted_count"], 151 - len(entries))
                if expected_count < 100:
                    next_entry = {"path": f"artifacts/{stem}-{len(entries) - 1:03d}", "bytes": 1}
                    encode = lambda rows: json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()
                    self.assertLessEqual(len(encode(entries)), 8192)
                    self.assertGreater(len(encode([*entries, next_entry])), 8192)

    def test_listing_error_is_saved_and_completed_resume_does_not_list(self):
        engine = self.engine()
        with patch.object(git, "ignored_files", side_effect=HarnessError("fixture unavailable " * 100)) as listed:
            run = engine.start("Implement greet", read_json(self.plan))
        listed.assert_called_once()
        self.assertEqual(run["status"], "completed")
        observation = run["result"]["ignored_files"]
        self.assertEqual(observation.keys(), {"status", "worktree", "observed_at", "error"})
        self.assertEqual(observation["status"], "unavailable")
        self.assertEqual(observation["worktree"], run["worktree"])
        self.assertEqual(len(observation["error"]), 500)
        with patch.object(git, "ignored_files", side_effect=AssertionError("must not observe again")):
            self.assertEqual(self.engine().resume(run["id"])["result"]["ignored_files"], observation)

    def test_interrupted_listing_is_retried_without_redrawing_approval(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with patch.object(git, "ignored_files", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", read_json(self.plan))
        ledger = engine.directory / "state.json"
        saved = read_json(ledger)
        self.assertEqual(saved["status"], "interrupted")
        self.assertNotIn("result", saved)
        self.assertEqual(saved["final_history"][-1]["status"], "approved")
        model_calls = list(backend.calls)
        with patch.object(git, "ignored_files", wraps=git.ignored_files) as listed:
            completed = self.engine(backend).resume(saved["id"])
        listed.assert_called_once()
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["result"]["ignored_files"]["status"], "observed")
        self.assertEqual(completed["final_history"], saved["final_history"])
        self.assertEqual(backend.calls, model_calls)

    def test_invalid_observation_is_rejected_on_resume_and_hidden_in_status(self):
        def make(worktree):
            (worktree / "artifacts/small").write_bytes(b"x")
            (worktree / "artifacts/large").write_bytes(b"xxxx")

        engine = self.engine(self.backend_with_artifacts(make))
        run = engine.start("Implement greet", read_json(self.plan))
        ledger = engine.directory / "state.json"
        observation = run["result"]["ignored_files"]
        first, second = observation["entries"]
        unavailable = {k: observation[k] for k in ("worktree", "observed_at")}
        unavailable["status"] = "unavailable"
        for label, change in (
            ("extra observation key", {"extra": 1}),
            ("entry type", {"entries": [{**first, "bytes": True}, second]}),
            ("extra entry key", {"entries": [{**first, "extra": 1}, second]}),
            ("duplicate paths", {"entries": [first, first]}),
            ("oversized entry", {"entries": [{**first, "path": "界" * 4000}, second]}),
            ("count type", {"omitted_count": False}),
            ("count mismatch", {"entry_count": 3}),
            ("worktree", {"worktree": "/other"}),
            ("missing timezone", {"observed_at": "2026-12-01T00:00:00"}),
            ("order", {"entries": [second, first]}),
            ("empty unavailable error", None),
        ):
            with self.subTest(label=label):
                edited = deepcopy(run)
                edited["result"]["ignored_files"] = ({**observation, **change} if change is not None
                                                       else {**unavailable, "error": ""})
                write_json(ledger, edited)
                original = ledger.read_bytes()
                with self.assertRaises(HarnessError) as raised:
                    self.engine().resume(run["id"])
                stop = raised.exception.stop
                self.assertEqual((stop["kind"], stop["reason"]), ("evidence", "load_integrity"))
                self.assertNotIn("result", self.cli("status", run["id"]))
                self.assertEqual(ledger.read_bytes(), original)
