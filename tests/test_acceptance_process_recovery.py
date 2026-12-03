"""Public CLI recovery after SIGKILL at persistence and native Git boundaries."""
import errno
import fcntl
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from acceptance_process_fixture import ACCEPTANCE_BOUNDARIES
from harness import git
from harness.util import read_json
from harness.versions import RUN_SCHEMA_VERSION, unsupported_ledger
from test_git_invocation import plain_git
from test_harness import ROOT, RepoCase, cli_notice, write_project_config


PHASES = (
    "run saved", "worktree bound", "candidate saved", "verification saved",
    "review approved", "intent saved", "task accepted",
)
READY_STALL_SECONDS = 18


def acceptance_phase(ledger):
    try:
        run = read_json(ledger)
    except (OSError, ValueError):
        return None
    if unsupported_ledger(run) or run.get("id") != ledger.parent.name:
        return None
    accepted = run.get("accepted")
    if isinstance(accepted, dict) and "greet" in accepted:
        return "task accepted"
    if run.get("status") not in ("planning", "running"):
        return None
    pending = run.get("pending_acceptance")
    if pending is not None:
        if isinstance(pending, dict) and pending.get("task_id") == "greet":
            if "intent" not in pending:
                return "review approved"
            if isinstance(pending["intent"], dict):
                return "intent saved"
        return None
    pending = run.get("pending_task")
    if pending is not None:
        if isinstance(pending, dict) and pending.get("task_id") == "greet":
            stage = pending.get("stage")
            if stage == "verifying":
                return "candidate saved"
            if stage == "reviewing":
                return "verification saved"
        return None
    binding = run.get("worktree_binding")
    if isinstance(binding, dict):
        return "worktree bound" if binding else "run saved"
    return None


def fixture_ledger(output, repo):
    for line in output.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("[harness-json] "):
            try:
                event = json.loads(line.removeprefix("[harness-json] "))
            except ValueError:
                continue  # The child may still be writing the last line.
            if not isinstance(event, dict) or event.get("event") != "run_created":
                continue
            ident = event.get("run_id")
            if isinstance(ident, str) and ident.startswith("run_") and ident[4:].isalnum():
                return repo / ".harness" / "runs" / ident / "state.json"
    return None


def wait_for_acceptance_marker(process, control, repo, boundary, started, *, stall=READY_STALL_SECONDS,
                               monotonic=time.monotonic, sleep=time.sleep):
    """Observe completed ledger phases, then wait for the exact fixture pause."""
    # after_intent pauses just after the intent commit. The next three pauses
    # share that same ledger phase until acceptance itself is committed.
    last_allowed = PHASES.index("review approved" if boundary == "before_intent" else "intent saved")
    expires = started + (last_allowed + 2) * stall
    inactive = started + stall
    observations = [("launch", started)]
    output, marker = control / "output", control / "ready"
    ledger = None
    phase_index = -1

    def fail(reason):
        elapsed = monotonic() - started
        raise AssertionError(f"{boundary}: {reason} after {elapsed:.3f}s, last observed phase "
                             f"{observations[-1][0]}\n{output.read_text(errors='replace')}")

    while True:
        status = process.poll()
        if status is not None:
            fail(f"fixture exited before SIGKILL (exit {status})")
        ledger = ledger or fixture_ledger(output, repo)
        phase = acceptance_phase(ledger) if ledger is not None else None
        now = monotonic()
        if now >= expires:
            fail("total deadline expired")
        if phase is not None:
            observed = PHASES.index(phase)
            if observed > last_allowed:
                fail(f"ledger passed the pause ({phase})")
            if observed > phase_index:
                if now >= inactive:
                    fail(f"no new phase before the inactivity deadline (now observed {phase})")
                phase_index = observed
                observations.append((phase, now))
                inactive = now + stall
        if now >= inactive:
            fail("no new phase or ready marker before the inactivity deadline")
        if marker.exists():
            try:
                ready = read_json(marker)
            except (OSError, ValueError):
                fail("unreadable ready marker")
            if ready != [process.pid, boundary] or ledger is None:
                fail(f"wrong ready marker: {ready!r}")
            observations.append(("ready", now))
            return ledger, observations
        sleep(0.01)


class AcceptanceProcessRecoveryTests(RepoCase):
    def setUp(self):
        super().setUp()
        write_project_config(self.repo, commands=[
            {"cwd": ".", "argv": [sys.executable, "-B", "-m", "unittest", "-v"]},
        ])

    def command(self, control, boundary, *args):
        return [sys.executable, "-B", str(ROOT / "tests" / "acceptance_process_fixture.py"),
                str(control), boundary, "--repo", str(self.repo), *args]

    def start_args(self):
        return ("run", "Implement greet", "--plan", str(ROOT / "examples" / "plan.json"))

    def run_cli(self, control, *args, code=0):
        result = subprocess.run(self.command(control, "none", *args), cwd=ROOT,
                                text=True, capture_output=True, timeout=30,
                                env=dict(os.environ, PYTHONPATH=str(ROOT)))
        self.assertEqual(result.returncode, code, (args, result.stdout, result.stderr))
        return result

    def control(self, label):
        path = self.outside / label
        path.mkdir()
        return path

    def call_sequence(self, control):
        return [json.loads(line) for line in (control / "calls").read_text().splitlines()]

    def wait_for(self, ready, description):
        deadline = time.monotonic() + 18
        while not ready():
            if time.monotonic() >= deadline:
                self.fail(f"Timed out waiting for {description}")
            time.sleep(0.01)

    def interrupt(self, boundary):
        control = self.control(boundary)
        started = time.monotonic()
        with (control / "output").open("w+") as log:
            process = subprocess.Popen(self.command(control, boundary, *self.start_args()),
                                       cwd=ROOT, stdout=log, stderr=log, start_new_session=True,
                                       env=dict(os.environ, PYTHONPATH=str(ROOT)))
        self.addCleanup(self.terminate_fixture, process, control)
        marker = control / "ready"
        if boundary in ACCEPTANCE_BOUNDARIES:
            ledger, observations = wait_for_acceptance_marker(process, control, self.repo, boundary, started)
        else:
            self.wait_for(lambda: marker.exists() or process.poll() is not None, boundary)
            self.assertIsNone(process.poll(), (control / "output").read_text())
            ledger = fixture_ledger(control / "output", self.repo)
            self.assertIsNotNone(ledger)
        if boundary in ("hold_ref", "hold_index"):
            child, _, _ = read_json(marker)
            self.assertEqual(os.getsid(child), child)
            self.assertNotEqual(child, process.pid)
        self.assertIsNone(process.poll(), (control / "output").read_text())
        process.kill()
        self.assertEqual(process.wait(timeout=5), -signal.SIGKILL)
        if boundary in ACCEPTANCE_BOUNDARIES:
            report = ", ".join(f"{name} +{timestamp - started:.3f}s" for name, timestamp in observations[1:])
            total = observations[-1][1] - started
            if total > READY_STALL_SECONDS:
                slow, duration = max(
                    ((f"{previous} to {current}", end - begin)
                     for (previous, begin), (current, end) in zip(observations, observations[1:])),
                    key=lambda segment: segment[1],
                )
                report += (f" (old {READY_STALL_SECONDS}s deadline would expire, "
                           f"longest observed interval {slow} {duration:.3f}s)")
            reaped = time.monotonic() - started
            print(f"[acceptance-boundary] {boundary}: observed {report}, launch to SIGKILL reaped {reaped:.3f}s",
                  file=sys.stderr, flush=True)
        return control, ledger

    def terminate_fixture(self, process, control):
        # Reap the only process we signal before releasing any independent writer.
        try:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
        finally:
            (control / "release").touch()
        lifetime = control / "git-lifetime.lock"
        if lifetime.exists():
            self.wait_for(lambda: self.lock_available(lifetime), f"fixture Git descriptors to close ({control})")
        pid_path = control / "git-pid"
        if pid_path.exists():
            child = int(pid_path.read_text())

            def exited():
                try:
                    os.getpgid(child)
                except ProcessLookupError:
                    return True
                return False

            self.wait_for(exited, f"fixture Git process {child} to exit ({control})")

    def check_progress(self, ledger, *, has_intent, moved, synced):
        saved = read_json(ledger)
        pending = saved["pending_acceptance"]
        self.assertEqual("intent" in pending, has_intent)
        self.assertEqual(saved["accepted"], {})
        self.assertNotIn("pending_post_accept", saved)
        intent = pending.get("intent")
        binding = saved["worktree_binding"]
        if has_intent:
            self.assertEqual(saved["expected_head"], intent["parent"])
        head = git.head(Path(saved["worktree"]), binding=binding)
        self.assertEqual(head, intent["commit"] if moved else saved["expected_head"])
        if has_intent:
            digest = git.index_digest(Path(saved["worktree"]), binding=binding)
            self.assertNotEqual(intent["index_before"], intent["index_synced"])
            self.assertEqual(digest, intent["index_synced" if synced else "index_before"])
        return saved

    def check_completion(self, control, ledger, saved, baseline):
        result = json.loads(self.run_cli(control, "resume", saved["id"]).stdout)
        after = ledger.read_bytes()
        completed = json.loads(after)
        self.assertEqual(completed["status"], "completed")
        self.assertNotIn("pending_acceptance", completed)
        self.assertNotIn("pending_post_accept", completed)
        parent = saved["expected_head"]
        accepted = completed["accepted"]["greet"]
        commit = accepted["commit"]
        self.assertEqual(completed["expected_head"], commit)
        cwd = Path(completed["worktree"])
        self.assertEqual(plain_git(cwd, "rev-list", "--parents", f"{parent}..HEAD").stdout.split(),
                         [commit.encode(), parent.encode()])
        self.assertEqual(plain_git(cwd, "rev-parse", "HEAD^{tree}").stdout.strip(), accepted["tree"].encode())
        intent = saved["pending_acceptance"].get("intent")
        if intent:
            self.assertEqual((commit, accepted["tree"]), (intent["commit"], intent["tree"]))
        self.assertEqual(self.call_sequence(control), baseline)
        replay = self.run_cli(control, "resume", saved["id"])
        replay_result = json.loads(replay.stdout)
        self.assertNotEqual(replay_result.pop("operation_id"), result.pop("operation_id"))
        self.assertEqual(replay_result, result)
        self.assertEqual(ledger.read_bytes(), after)
        self.assertEqual(self.call_sequence(control), baseline)

    def test_five_sigkill_boundaries_recover_in_new_public_process(self):
        normal = self.control("normal")
        self.run_cli(normal, *self.start_args())
        baseline = self.call_sequence(normal)
        self.assertEqual(baseline, [["worker", "implement"], ["reviewer", "review"], ["reviewer", "final_review"]])
        cases = (
            ("before_intent", False, False, False),
            ("after_intent", True, False, False),
            ("after_ref", True, True, False),
            ("after_index", True, True, True),
            ("before_acceptance", True, True, True),
        )
        for boundary, has_intent, moved, synced in cases:
            with self.subTest(boundary=boundary):
                control, ledger = self.interrupt(boundary)
                saved = self.check_progress(ledger, has_intent=has_intent, moved=moved, synced=synced)
                self.assertEqual(self.call_sequence(control), baseline[:-1])
                self.check_completion(control, ledger, saved, baseline)

    def lock_available(self, path):
        with path.open("rb") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                if error.errno not in (errno.EAGAIN, errno.EACCES):
                    raise
                return False
            return True

    def test_old_git_launcher_excludes_each_public_entry_until_exit(self):
        for boundary, moved in (("hold_ref", False), ("hold_index", True)):
            with self.subTest(boundary=boundary):
                control, ledger = self.interrupt(boundary)
                lock = ledger.with_name("run.lock")
                _, device, inode = read_json(control / "ready")
                self.assertEqual((device, inode), (lock.stat().st_dev, lock.stat().st_ino))
                self.assertFalse(self.lock_available(lock))
                saved = self.check_progress(ledger, has_intent=True, moved=moved, synced=False)
                before = ledger.read_bytes()
                calls = self.call_sequence(control)
                for command, extra, code in (("resume", (), 3), ("abandon", (), 3),
                                             ("cleanup-run", (), 1), ("cleanup-run", ("--remove",), 1)):
                    with self.subTest(command=command, extra=extra):
                        result = self.run_cli(control, command, saved["id"], *extra, code=code)
                        stop = cli_notice(result.stderr)
                        self.assertIsNotNone(stop, result.stderr)
                        self.assertEqual((stop["kind"], stop["reason"]), ("busy", "run_lock"))
                        self.assertEqual(ledger.read_bytes(), before)
                        self.assertEqual(self.call_sequence(control), calls)
                        self.assertEqual(self.check_progress(ledger, has_intent=True, moved=moved, synced=False),
                                         saved)
                (control / "release").touch()
                self.wait_for(lambda: self.lock_available(lock), "old child to exit")
                self.assertEqual(ledger.read_bytes(), before)
                self.check_progress(ledger, has_intent=True, moved=True, synced=moved)
                self.check_completion(control, ledger, saved, [*calls, ["reviewer", "final_review"]])

    def test_missing_supervisor_and_dispatch_finally_facts_require_exit_gate(self):
        for state in ("starting", "running"):
            with self.subTest(state=state):
                control, ledger = self.interrupt(f"dispatch_{state}")
                before = ledger.read_bytes()
                saved = json.loads(before)
                worker, = saved["dispatches"]
                self.assertEqual(saved["attempts"], {"greet": 1})
                self.assertEqual(saved["agent_dispatches"], 1)
                self.assertTrue(worker["invoked"])
                self.assertEqual(worker["status"], "running")
                self.assertEqual(worker["process_state"], state)
                self.assertNotIn("process_outcome", worker)
                self.assertNotIn("exit_code", worker)
                extra = ()
                if state == "starting":
                    self.assertIsNone(worker["pgid"])
                    blocked = self.run_cli(control, "resume", saved["id"], code=3)
                    stop = cli_notice(blocked.stderr)
                    self.assertEqual((stop["kind"], stop["reason"]), ("process_unconfirmed", "dispatch_exit"))
                    self.assertEqual(ledger.read_bytes(), before)
                    self.assertEqual(self.call_sequence(control), [["worker", "implement"]])
                    extra = ("--confirm-exited", worker["id"])
                else:
                    # The supervisor observed a real child leave, but had not stored its outcome.
                    outcome = read_json(control / "outcome")
                    self.assertEqual((outcome["pgid"], outcome["exit_code"]), (worker["pgid"], 0))
                    self.assertTrue(outcome["exit_confirmed"])
                self.run_cli(control, "resume", saved["id"], *extra)
                completed = read_json(ledger)
                self.assertEqual(completed["status"], "completed")
                self.assertEqual(completed["attempts"], {"greet": 2})
                self.assertEqual(completed["agent_dispatches"], 5)
                self.assertEqual(self.call_sequence(control), [
                    ["worker", "implement"], ["commander", "decide"], ["worker", "implement"],
                    ["reviewer", "review"], ["reviewer", "final_review"],
                ])
                first, fresh = [row for row in completed["dispatches"] if row["role"] == "worker"]
                self.assertEqual(first["id"], worker["id"])
                self.assertNotEqual(first["id"], fresh["id"])
                self.assertNotIn("process_outcome", first)
                self.assertNotIn("exit_code", first)

    def test_returned_worker_result_is_preserved_but_resume_cannot_seal_it(self):
        control, ledger = self.interrupt("before_seal")
        saved = read_json(ledger)
        worker, = saved["dispatches"]
        self.assertEqual(worker["process_state"], "exited")
        self.assertEqual(worker["process_outcome"]["exit_code"], 0)
        job = ledger.parent / "dispatches" / worker["id"]
        response = (job / "response.json").read_bytes()
        self.assertEqual(json.loads(response)["dispatch_id"], worker["id"])
        self.assertFalse((job / "worker-seal.json").exists())
        result = self.run_cli(control, "resume", saved["id"], code=1)
        stop = cli_notice(result.stderr)
        self.assertEqual((stop["kind"], stop["reason"]), ("evidence", "unsealed_return"))
        stopped = read_json(ledger)
        first, = stopped["dispatches"]
        self.assertEqual(first["process_outcome"], worker["process_outcome"])
        self.assertEqual(first["worker_return_evidence"]["state"], "returned")
        self.assertEqual(stopped["worker_receipts"], saved["worker_receipts"])
        self.assertEqual(stopped["attempts"], {"greet": 1})
        self.assertEqual(stopped["agent_dispatches"], 1)
        self.assertEqual(stopped["accepted"], {})
        self.assertEqual(self.call_sequence(control), [["worker", "implement"]])
        self.assertEqual((job / "response.json").read_bytes(), response)
        self.assertFalse((job / "worker-seal.json").exists())

    def test_registered_checkout_without_saved_binding_is_not_adopted(self):
        control, ledger = self.interrupt("before_binding")
        before = ledger.read_bytes()
        saved = json.loads(before)
        self.assertEqual(saved["worktree_binding"], {})
        self.assertTrue(saved["original_tasks"])
        self.assertEqual(saved["agent_dispatches"], 0)
        worktree = Path(saved["worktree"])
        self.assertTrue((worktree / "test_hello.py").is_file())
        registrations = plain_git(self.repo, "worktree", "list", "--porcelain").stdout
        self.assertIn(f"branch refs/heads/{saved['branch']}\n".encode(), registrations)
        result = self.run_cli(control, "resume", saved["id"], code=1)
        stop = cli_notice(result.stderr)
        self.assertEqual((stop["kind"], stop["reason"]), ("workspace_mismatch", "binding_missing"))
        self.assertEqual(ledger.read_bytes(), before)
        self.assertEqual(plain_git(self.repo, "worktree", "list", "--porcelain").stdout, registrations)
        self.assertFalse((control / "calls").exists())

    def test_unreplaced_ledger_temp_is_not_used_on_resume(self):
        control, ledger = self.interrupt("ledger_tmp")
        saved = read_json(ledger)
        temporary = ledger.with_name((control / "temporary").read_text())
        raw = temporary.read_bytes()
        staged = json.loads(raw)
        old, = saved["dispatches"]
        candidate, = staged["dispatches"]
        self.assertEqual(staged["store_revision"], saved["store_revision"] + 1)
        self.assertEqual((saved["agent_dispatches"], saved["attempts"]), (0, {}))
        self.assertEqual((staged["agent_dispatches"], staged["attempts"]), (1, {"greet": 1}))
        self.assertEqual((old["id"], old["process_state"], old["invoked"]), (candidate["id"], "prepared", False))
        self.assertEqual((candidate["process_state"], candidate["invoked"]), ("starting", True))
        self.assertFalse((control / "calls").exists())
        self.run_cli(control, "resume", saved["id"])
        completed = read_json(ledger)
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["attempts"], {"greet": 1})
        self.assertEqual(completed["agent_dispatches"], 3)
        invoked_workers = [row for row in completed["dispatches"] if row["role"] == "worker" and row["invoked"]]
        fresh, = invoked_workers
        self.assertNotEqual(fresh["id"], old["id"])
        self.assertEqual(temporary.read_bytes(), raw)


class AcceptanceMarkerTests(unittest.TestCase):
    def observe(self, *steps):
        with tempfile.TemporaryDirectory() as temporary:
            control = Path(temporary)
            ledger = control / ".harness" / "runs" / "run_control" / "state.json"
            ledger.parent.mkdir(parents=True)
            (control / "output").write_text(
                '[harness-json] {"event":"run_created","run_id":"run_control"}\ncontrol output\n')
            run = {"id": "run_control", "schema_version": RUN_SCHEMA_VERSION,
                   "status": "running", "worktree_binding": {}}

            def save():
                pending = ledger.with_suffix(".tmp")
                pending.write_text(json.dumps(run))
                pending.replace(ledger)

            clock = 0
            process = Mock(pid=42)
            process.poll.return_value = None
            actions = iter(steps)

            def advance(_interval):
                nonlocal clock
                clock += 1
                action = next(actions, None)
                if action == "worktree bound":
                    run["worktree_binding"] = {"branch": "refs/heads/harness/run_control"}
                elif action == "unknown":
                    run["pending_task"] = {"task_id": "greet", "stage": "unknown"}
                elif action == "past pause":
                    run["pending_acceptance"] = {"task_id": "greet", "intent": {}}
                elif action == "exit":
                    process.poll.return_value = 7
                elif action in ("ready", "wrong marker"):
                    boundary = "before_intent" if action == "ready" else "after_intent"
                    (control / "ready").write_text(json.dumps([process.pid, boundary]))

                if action == "invalid":
                    ledger.write_text("{")
                elif action == "missing":
                    ledger.unlink()
                else:
                    run["store_revision"] = clock
                    save()

            save()
            return wait_for_acceptance_marker(process, control, control, "before_intent", clock, stall=3,
                                              monotonic=lambda: clock, sleep=advance)

    def test_progress_allows_late_ready_from_live_process(self):
        _, observations = self.observe("repeated", "worktree bound", "repeated", "ready")
        self.assertEqual(observations, [("launch", 0), ("run saved", 0), ("worktree bound", 2), ("ready", 4)])

    def test_stall_and_unusable_states_do_not_extend_wait(self):
        for action in (None, "repeated", "unknown", "invalid", "missing"):
            with self.subTest(action=action):
                with self.assertRaisesRegex(AssertionError, r"inactivity deadline after 3\.000s, "
                                             r"last observed phase run saved\n[^\n]*\ncontrol output"):
                    self.observe("repeated", "repeated", action)

    def test_exit_or_passed_pause_or_wrong_marker_fails_immediately(self):
        for action, message in (("exit", "fixture exited before SIGKILL"),
                                ("past pause", "ledger passed the pause"),
                                ("wrong marker", "wrong ready marker")):
            with self.subTest(action=action):
                with self.assertRaisesRegex(AssertionError, f"{message}.*after 1.000s"):
                    self.observe(action)
