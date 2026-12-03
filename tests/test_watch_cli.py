import contextlib
import io
import json
import select
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_harness import cli_notice, stopped
from harness import stops
from harness import cli, observe
from harness.util import HarnessError, write_json
from harness.versions import RUN_SCHEMA_VERSION
from harness.watch_cli import watch_run


class WatchCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / ".harness"
        self.path = self.state / "runs/run_test/state.json"
        self.run = {"schema_version": RUN_SCHEMA_VERSION, "id": "run_test", "status": "running", "current_task": "t", "accepted": {},
                    "attempts": {"t": 1}, "dispatches": []}
        write_json(self.path, self.run)

    def test_timeouts_do_not_read_state_and_only_changed_projections_are_emitted(self):
        path, run = self.path, self.run
        class Watcher:
            backend = "fixture"
            def __init__(self, *args): self.calls = 0
            def close(self): pass
            def wait(self, seconds):
                self.calls += 1
                if self.calls == 1:
                    path.write_text("not JSON")
                    return False
                if self.calls == 2:
                    write_json(path, run)
                    return True
                write_json(path, {**run, "status": "blocked",
                                  "stop": stops.make("unclassified", "untyped_harness_error",
                                                     data={"error_type": "HarnessError", "detail": "budget reached"})})
                return True
        output = io.StringIO()
        with patch("harness.watch_cli.RunWatcher", Watcher):
            self.assertEqual(watch_run(self.state, "run_test", stdout=output), 0)
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([row["status"] for row in rows], ["running", "blocked"])
        self.assertEqual(rows[-1]["stop"], {"kind": "unclassified", "reason": "untyped_harness_error",
                                            "title": stops.REGISTRY[("unclassified", "untyped_harness_error")]["title"],
                                            "exit_code": 1})
        self.assertNotIn("error", rows[-1])

    def test_registering_only_a_task_constraint_is_one_more_line(self):
        row = {"id": "task-constraints_" + "a" * 64, "sequence": 1, "task_id": "t", "summary": "Keep it minimal."}
        constrained = {**self.run, "task_constraints": [row]}
        ledgers = [constrained, {**constrained, "status": "blocked", "stop": stops.make(
            "unclassified", "untyped_harness_error", data={"error_type": "HarnessError", "detail": "x"})}]
        path = self.path
        class Watcher:
            backend = "fixture"
            def __init__(self, *args): pass
            def close(self): pass
            def wait(self, seconds):
                write_json(path, ledgers.pop(0))
                return True
        output = io.StringIO()
        with patch("harness.watch_cli.RunWatcher", Watcher):
            self.assertEqual(watch_run(self.state, "run_test", stdout=output), 0)
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([row["status"] for row in rows], ["running", "running", "blocked"])
        self.assertEqual({key: value for key, value in rows[0].items() if key != "task_constraints"},
                         {key: value for key, value in rows[1].items() if key != "task_constraints"})
        # The same projection status shows.
        self.assertEqual((rows[0]["task_constraints"], rows[1]["task_constraints"]),
                         (None, cli.status_summary(constrained)["task_constraints"]))

    def test_a_constraint_with_a_lone_surrogate_reaches_a_utf8_byte_stream(self):
        row = {"id": "task-constraints_" + "a" * 64, "sequence": 1, "task_id": "t", "summary": "Keep it short \ud800"}
        constrained = {**self.run, "status": "completed", "task_constraints": [row]}
        write_json(self.path, constrained)
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="utf-8", newline="\n")
        self.assertEqual(watch_run(self.state, "run_test", stdout=stream), 0)
        stream.flush()
        lines = raw.getvalue().decode("utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["task_constraints"], cli.status_summary(constrained)["task_constraints"])
        self.assertEqual(json.loads(lines[0])["task_constraints"]["t"]["summary"], "Keep it short \ud800")

    def test_explicit_state_command_needs_no_git_repository_or_config(self):
        write_json(self.path, {**self.run, "status": "completed"})
        output = io.StringIO()
        with patch("harness.cli.Config.load", side_effect=AssertionError("config loaded")), \
                patch("harness.cli.git.repository", side_effect=AssertionError("git probed")), \
                contextlib.redirect_stdout(output):
            code = cli.main(["--config", "/missing", "watch", "run_test", "--state", str(self.state)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["status"], "completed")

    def test_follow_continues_past_blocked_and_closes_on_interrupt(self):
        write_json(self.path, stopped(dict(self.run)))
        closed = []
        class Watcher:
            backend = "fixture"
            def __init__(self, *args): pass
            def close(self):
                if not closed:
                    closed.append(True)
            def wait(self, seconds): raise KeyboardInterrupt()
        with patch("harness.watch_cli.RunWatcher", Watcher), self.assertRaises(KeyboardInterrupt):
            watch_run(self.state, "run_test", follow=True, stdout=io.StringIO())
        self.assertEqual(closed, [True])

    def test_missing_or_invalid_run_identifies_the_run_argument(self):
        for run_id in ("run_missing", "../run_test"):
            with self.subTest(run_id=run_id):
                with self.assertRaises(HarnessError) as caught:
                    watch_run(self.state, run_id, stdout=io.StringIO())
                stop = stops.of(caught.exception)
                self.assertEqual((stop["kind"], stop["reason"], stop["data"]["option"]),
                                 ("invalid_input", "cli_arguments", "run_id"))

    def test_only_missing_initial_run_directory_identifies_the_argument(self):
        self.path.unlink()
        for state, run_id, missing in (
            (self.state, "run_test", "state.json"),
            (self.state / "absent", "run_test", "absent"),
        ):
            with self.subTest(missing=missing):
                output = io.StringIO()
                with self.assertRaises(HarnessError) as caught:
                    watch_run(state, run_id, stdout=output)
                stop = stops.of(caught.exception)
                self.assertEqual((stop["kind"], stop["reason"], stop["data"]["error_type"]),
                                 ("runtime_failure", "io", "FileNotFoundError"))
                cause = caught.exception.__cause__
                self.assertIs(type(cause), observe.NotFound)
                self.assertEqual(Path(cause.step.name).name, missing)
                self.assertEqual(output.getvalue(), "")

    def test_watch_classifies_shared_ledger_refusals(self):
        for fields, kind, reason, option in (
            (None, "evidence", "load_integrity", None),
            ({"id": "run_other"}, "invalid_input", "cli_arguments", "run_id"),
            ({"accepted": []}, "evidence", "load_integrity", None),
        ):
            with self.subTest(fields=fields):
                if fields is None:
                    self.path.write_bytes(b"{")
                else:
                    write_json(self.path, {**self.run, **fields})
                output = io.StringIO()
                with self.assertRaises(HarnessError) as caught:
                    watch_run(self.state, "run_test", stdout=output)
                stop = stops.of(caught.exception)
                self.assertEqual((stop["kind"], stop["reason"], stop["data"].get("option")),
                                 (kind, reason, option))
                self.assertEqual(output.getvalue(), "")

    @unittest.skipUnless(sys.platform.startswith("linux") or
                         (sys.platform == "darwin" and hasattr(select, "kqueue")),
                         "native backend unavailable")
    def test_watch_registration_classifies_only_the_ledger_as_a_ledger_io_failure(self):
        write_json(self.path, {**self.run, "status": "completed"})
        for name, error_type in (("events.jsonl", "PathRefused"), ("state.json", "IsADirectoryError")):
            with self.subTest(name=name):
                directory = self.path.with_name(name)
                if directory == self.path:
                    directory.unlink()
                directory.mkdir()
                output, errors = io.StringIO(), io.StringIO()
                try:
                    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                        code = cli.main(["watch", "run_test", "--state", str(self.state)])
                finally:
                    directory.rmdir()
                stop = cli_notice(errors.getvalue())
                self.assertEqual((code, output.getvalue(), stop["kind"], stop["reason"], stop["data"]["error_type"]),
                                 (1, "", "runtime_failure", "io", error_type), errors.getvalue())
