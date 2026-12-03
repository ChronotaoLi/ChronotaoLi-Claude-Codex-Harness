import contextlib
import os
import signal
import subprocess
import sys
from unittest.mock import patch

from harness.adapters import CLIBackend
from harness.cleanup import cleanup_run
from harness.util import HarnessError, group_alive, read_json, write_json
from test_harness import assert_stop, RepoCase, ROOT, approve_first_plan
from test_runtime_changes import ScriptedBackend


class ProcessExitRecoveryTests(RepoCase):
    def test_unknown_startup_blocks_both_resume_and_cleanup_without_dispatch(self):
        engine = self.engine()
        run = engine.start("Implement greet", read_json(ROOT / "examples/plan.json"), pause_after_plan=True)
        entry = {"id": "unknown", "role": "commander", "kind": "decide", "task_id": "run", "invoked": True,
                 "status": "running", "pgid": None,
                 "call_limits": {"agent_timeout_seconds": 60, "claude_max_turns": None, "verify_timeout_seconds": 30}}
        run["dispatches"].append(entry)
        backend = ScriptedBackend()
        for process_state in (None, "starting", "running", "exited"):
            with self.subTest(process_state=process_state):
                if process_state is None:
                    entry.pop("process_state", None)
                else:
                    entry["process_state"] = process_state
                write_json(engine.directory / "state.json", run)
                before = (engine.directory / "state.json").read_bytes()
                with self.assertRaises(HarnessError) as caught:
                    approve_first_plan(self.engine(backend), run["id"])
                assert_stop(self, caught.exception, "process_unconfirmed", "dispatch_exit",
                            source={"dispatch_id": entry["id"]})
                with self.assertRaises(HarnessError) as caught:
                    cleanup_run(self.repo, run["id"], remove=True)
                assert_stop(self, caught.exception, "process_unconfirmed", "dispatch_exit",
                            source={"dispatch_id": entry["id"]})
                self.assertEqual((engine.directory / "state.json").read_bytes(), before)
                self.assertEqual(backend.calls, [])
        settled = self.engine(backend).resume(run["id"], confirm_exited=[entry["id"]], no_dispatch=True)
        self.assertEqual(settled["status"], "awaiting_approval")
        result = approve_first_plan(self.engine(backend), run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(sum(result["attempts"].values()), 1)
        self.assertTrue(result["dispatches"][0]["exit_confirmed"])

    def test_controller_death_after_real_popen_before_pgid_save_stays_unknown(self):
        # A separate controller exits without running finally blocks immediately
        # after a real local subprocess starts. No provider account is involved.
        script = '''
import json, os, subprocess, sys
from pathlib import Path
from harness.adapters import CLIBackend, DemoBackend
from harness.config import Config
from harness.runtime import Runtime
from harness.util import read_json
root, repo, mode, witness = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], Path(sys.argv[4])
config = Config.load(root / "harness.toml")
command = [sys.executable, "-c", "import time; time.sleep(60)", "startup-gap"]
config.data["verification"]["commands"] = ([{"cwd": ".", "argv": command}] if mode == "verification" else
    [{"cwd": ".", "argv": [sys.executable, "-m", "unittest", "-v"]}])
backend = CLIBackend(config, repo / ".harness") if mode == "worker" else DemoBackend()
if mode == "worker":
    backend.command = lambda *args: command
engine = Runtime(config, repo, backend=backend)
original_popen = subprocess.Popen
def die_after_start(argv, *args, **kwargs):
    process = original_popen(argv, *args, **kwargs)
    if argv == command:
        witness.write_text(json.dumps({"pid": process.pid, "run_id": engine.run["id"]}))
        os._exit(83)
    return process
subprocess.Popen = die_after_start
engine.start("Implement greet", read_json(root / "examples/plan.json"))
'''
        for mode in ("worker", "verification"):
            with self.subTest(mode=mode):
                witness = self.repo / ".harness" / f"startup-{mode}.json"
                process = subprocess.run([sys.executable, "-c", script, str(ROOT), str(self.repo), mode,
                                          str(witness)], cwd=ROOT, capture_output=True, text=True, timeout=30)
                self.assertEqual(process.returncode, 83, process.stderr)
                launched = read_json(witness)
                pgid = launched["pid"]
                try:
                    self.assertTrue(group_alive(pgid))
                    directory = self.repo / ".harness" / "runs" / launched["run_id"]
                    run = read_json(directory / "state.json")
                    entry = run["dispatches"][-1]
                    self.assertEqual(entry["role"], mode)
                    self.assertEqual(entry["process_state"], "starting")
                    self.assertIsNone(entry["pgid"])
                    self.assertFalse(entry.get("exit_confirmed", False))
                    resumed = self.engine()
                    # Gate directly as verification mode intentionally uses a
                    # different fixture command from this test's configuration.
                    resumed.load_run(run["id"])
                    with self.assertRaises(HarnessError) as caught:
                        resumed.context.ensure_exited()
                    assert_stop(self, caught.exception, "process_unconfirmed", "dispatch_exit",
                                source={"dispatch_id": entry["id"]})
                    with self.assertRaises(HarnessError) as caught:
                        cleanup_run(self.repo, run["id"], remove=True)
                    assert_stop(self, caught.exception, "process_unconfirmed", "dispatch_exit",
                                source={"dispatch_id": entry["id"]})
                finally:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(pgid, signal.SIGKILL)

    def test_interrupted_popen_return_does_not_claim_unknown_child_exited(self):
        command = [sys.executable, "-c", "import time; time.sleep(60)", "interrupt-startup"]
        original_popen = subprocess.Popen
        for mode in ("worker", "verification"):
            with self.subTest(mode=mode):
                started = []

                def interrupted_start(argv, *args, **kwargs):
                    process = original_popen(argv, *args, **kwargs)
                    if argv == command:
                        started.append(process)
                        raise KeyboardInterrupt("interrupted before Popen returned")
                    return process

                if mode == "worker":
                    backend = CLIBackend(self.config, self.repo / ".harness")
                    backend.command = lambda *args: command
                    engine = self.engine(backend)
                else:
                    self.config.data["verification"]["commands"] = [{"cwd": ".", "argv": command}]
                    engine = self.engine()
                try:
                    with patch("harness.util.subprocess.Popen", side_effect=interrupted_start), \
                            self.assertRaises(KeyboardInterrupt):
                        engine.start("Implement greet", read_json(ROOT / "examples/plan.json"))
                    self.assertEqual(len(started), 1)
                    self.assertTrue(group_alive(started[0].pid))
                    run = read_json(engine.directory / "state.json")
                    entry = run["dispatches"][-1]
                    self.assertEqual(entry["process_state"], "starting")
                    self.assertIsNone(entry["pgid"])
                    self.assertFalse(entry["exit_confirmed"])
                    self.assertEqual(entry["process_outcome"]["startup_state"], "starting")
                    self.assertFalse(entry["process_outcome"]["started"])
                    self.assertFalse(entry["process_outcome"]["exit_confirmed"])
                    self.assertFalse(entry["process_outcome"]["evidence_complete"])
                    with self.assertRaises(HarnessError) as caught:
                        self.engine().resume(run["id"])
                    assert_stop(self, caught.exception, "process_unconfirmed", "dispatch_exit",
                                source={"dispatch_id": entry["id"]})
                    with self.assertRaises(HarnessError) as caught:
                        cleanup_run(self.repo, run["id"])
                    assert_stop(self, caught.exception, "process_unconfirmed", "dispatch_exit",
                                source={"dispatch_id": entry["id"]})
                finally:
                    for process in started:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(process.pid, signal.SIGKILL)
                        process.wait()
                        if process.stdin:
                            process.stdin.close()
