import contextlib
import errno
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import launch_signals
from harness import interrupts, util
from harness.process_runtime import ProcessSupervisor
from harness.util import HarnessError, ProcessStartError, ProcessTimeout, read_json, run_process

# Facts two independent launches share; pid, pgid and timing are each launch's own.
STABLE_FACTS = ('exit_code', 'exit_confirmed', 'evidence_complete', 'termination_reason', 'errors', 'cleanup_errors')


class ProcessRuntimeTests(unittest.TestCase):
    def invoke(self, script, **kwargs):
        return run_process([sys.executable, "-c", script], self.root, self.log, **kwargs)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.log = self.root / "process"

    def test_prelaunch_checkpoint_cancels_before_child_start(self):
        witness = self.root / "started"
        owner = {"dispatch_id": "check"}
        cancel = KeyboardInterrupt("checkpoint")

        def checkpoint():
            record = read_json(self.log.with_suffix(".outcome.json"))
            self.assertEqual(record["startup_state"], "starting")
            self.assertEqual(record["owner"], owner)
            raise cancel

        with self.assertRaises(KeyboardInterrupt) as caught:
            self.invoke(f"from pathlib import Path; Path({str(witness)!r}).touch()",
                        checkpoint=checkpoint, record_owner=owner)
        self.assertIs(caught.exception, cancel)
        record = read_json(self.log.with_suffix(".outcome.json"))
        self.assertEqual(record["owner"], owner)
        self.assertEqual(record["termination_reason"], "cancelled")
        self.assertEqual(record["startup_state"], "not_started")
        self.assertFalse(record["started"])
        self.assertTrue(record["exit_confirmed"])
        self.assertFalse(witness.exists())

    def test_wait_checkpoint_cancels_owned_child_inside_callers_handler(self):
        checks = []
        launches = []
        cancel = KeyboardInterrupt("checkpoint")

        def checkpoint():
            checks.append(time.monotonic())
            if launches:
                raise cancel

        def started(pid):
            launches.append((pid, time.monotonic()))

        try:
            raise ValueError("caller exception")
        except ValueError:
            with self.assertRaises(KeyboardInterrupt) as caught:
                self.invoke("import time; time.sleep(10)", checkpoint=checkpoint, on_start=started)
        self.assertIs(caught.exception, cancel)
        prelaunch, delivery = checks
        (pid, launched), = launches
        self.assertLessEqual(prelaunch, launched)
        self.assertLess(delivery - launched, .3)
        outcome = caught.exception.outcome
        self.assertEqual(outcome.pgid, pid)
        self.assertEqual(outcome.termination_reason, "cancelled")
        self.assertTrue(outcome.exit_confirmed)
        with self.assertRaises(ProcessLookupError):
            os.killpg(pid, 0)

    def test_successful_wait_and_poll_after_timed_out_slice_skip_checkpoint(self):
        wait = subprocess.Popen.wait
        poll = subprocess.Popen.poll

        for timeout_race in (False, True):
            with self.subTest(timeout_race=timeout_race):
                waits = []
                polls = []
                checks = []

                def wait_slice(process, timeout=None):
                    waits.append(timeout)
                    code = wait(process, timeout=2)
                    if timeout_race:
                        raise subprocess.TimeoutExpired(process.args, timeout)
                    return code

                def observe(process):
                    polls.append(poll(process))
                    return polls[-1]

                with patch.object(subprocess.Popen, "wait", wait_slice), \
                        patch.object(subprocess.Popen, "poll", observe):
                    code = self.invoke("raise SystemExit(7)", checkpoint=lambda: checks.append(len(waits)))
                self.assertEqual(code, 7)
                self.assertEqual(waits, [.1])
                self.assertEqual(checks, [0])
                # Supervisor cleanup polls once on either path. A timed-out slice
                # must poll once more before it could call a checkpoint.
                self.assertEqual(polls, [7, 7] if timeout_race else [7])

    def test_absolute_deadline_wins_over_wait_checkpoint(self):
        steps = []
        waits = []
        now = 100.0
        deadline = now + .25
        remaining = 1 / 32
        finishing = False
        wait = subprocess.Popen.wait
        finish = ProcessSupervisor.finish

        def wait_slice(process, timeout=None):
            nonlocal now
            if finishing:
                return wait(process, timeout=timeout)
            steps.append("wait")
            waits.append(timeout)
            try:
                return wait(process, timeout=timeout)
            except subprocess.TimeoutExpired:
                now += timeout
                raise

        def finish_process(supervisor, primary=None):
            nonlocal finishing
            finishing = True
            return finish(supervisor, primary)

        def checkpoint():
            if steps:
                self.fail("checkpoint ran after the final wait slice")
            steps.append("checkpoint")

        def started(pid):
            nonlocal now
            steps.append("started")
            now = deadline - remaining

        # The supervisor and subprocess keep their real clocks for signal and reap.
        with (patch.object(util, "time", SimpleNamespace(monotonic=lambda: now)),
              patch.object(subprocess.Popen, "wait", wait_slice),
              patch.object(ProcessSupervisor, "finish", finish_process)):
            with self.assertRaises(ProcessTimeout) as caught:
                self.invoke("import time; time.sleep(10)", timeout=10, execution_deadline=deadline,
                            checkpoint=checkpoint, on_start=started)
        self.assertEqual(steps, ["checkpoint", "started", "wait"])
        self.assertEqual(waits, [remaining])
        outcome = caught.exception.outcome
        self.assertEqual(outcome.termination_reason, "timeout")
        self.assertIn("sigterm", outcome.cleanup_actions)
        self.assertIn(outcome.exit_code, (-signal.SIGTERM, -signal.SIGKILL))
        self.assertTrue(outcome.exit_confirmed)

    def test_wait_without_checkpoint_throttles_heartbeat_and_keeps_timeout(self):
        stream = io.StringIO()
        with patch("harness.util.PROCESS_HEARTBEAT_SECONDS", .18), contextlib.redirect_stderr(stream):
            with self.assertRaises(ProcessTimeout) as caught:
                self.invoke("import time; time.sleep(10)", timeout=.35)
        (heartbeat,) = stream.getvalue().splitlines()
        self.assertIn(str(self.log), heartbeat)
        self.assertEqual(caught.exception.outcome.termination_reason, "timeout")
        self.assertTrue(caught.exception.outcome.exit_confirmed)

    def test_real_sigint_after_popen_creation_retains_ownership_and_cleans_child(self):
        original = subprocess.Popen
        children = []
        def interrupted(*args, **kwargs):
            child = original(*args, **kwargs)
            children.append(child)
            os.kill(os.getpid(), signal.SIGINT)
            return child
        try:
            with patch('harness.util.subprocess.Popen', side_effect=interrupted):
                with self.assertRaises(KeyboardInterrupt) as caught:
                    self.invoke('import time; time.sleep(30)')
            facts = caught.exception.outcome
            self.assertTrue(facts.started)
            self.assertEqual(facts.pid, children[0].pid)
            self.assertEqual(facts.termination_reason, 'cancelled')
            self.assertTrue(facts.exit_confirmed)
            self.assertIsNotNone(children[0].poll())
            saved = read_json(self.log.with_suffix('.outcome.json'))
            self.assertTrue(saved['started'])
            self.assertTrue(saved['exit_confirmed'])
            self.assertEqual(saved['termination_reason'], 'cancelled')
        finally:
            for child in children:
                if child.poll() is None:
                    os.killpg(child.pid, signal.SIGKILL)
                child.wait()

    def test_real_sigint_during_handler_restore_is_not_lost(self):
        original = signal.signal
        injected = False
        def handoff(sig, handler):
            nonlocal injected
            result = original(sig, handler)
            if (sig == signal.SIGINT and handler is signal.default_int_handler and not injected
                    and read_json(self.log.with_suffix('.outcome.json'))['exit_confirmed']):
                injected = True
                os.kill(os.getpid(), signal.SIGINT)
            return result
        with patch('harness.process_runtime.signal.signal', side_effect=handoff):
            with self.assertRaises(KeyboardInterrupt) as caught:
                self.invoke('pass')
        facts = caught.exception.outcome
        self.assertTrue(injected)
        self.assertEqual(facts.exit_code, 0)
        self.assertTrue(facts.exit_confirmed)
        self.assertEqual(facts.termination_reason, 'cancelled')
        self.assertEqual(read_json(self.log.with_suffix('.outcome.json'))['termination_reason'], 'cancelled')

    def test_handler_restore_sigint_preserves_timeout(self):
        original = signal.signal
        def handoff(sig, handler):
            result = original(sig, handler)
            if (sig == signal.SIGINT and handler is signal.default_int_handler
                    and read_json(self.log.with_suffix('.outcome.json'))['exit_confirmed']):
                os.kill(os.getpid(), signal.SIGINT)
            return result
        with patch('harness.process_runtime.signal.signal', side_effect=handoff):
            with self.assertRaises(ProcessTimeout) as caught:
                self.invoke('import time; time.sleep(30)', timeout=.05)
        self.assertEqual(caught.exception.outcome.termination_reason, 'timeout')
        self.assertTrue(caught.exception.outcome.exit_confirmed)
        self.assertEqual(read_json(self.log.with_suffix('.outcome.json'))['termination_reason'], 'timeout')

    def test_normal_and_signal_codes_are_retained(self):
        for script, expected in [("pass", 0),
                ("import os,signal; os.kill(os.getpid(),signal.SIGTERM)", -signal.SIGTERM)]:
            outcomes = []
            self.assertEqual(self.invoke(script, on_outcome=outcomes.append), expected)
            self.assertEqual(outcomes[0].exit_code, expected)
            self.assertTrue(outcomes[0].exit_confirmed)
            self.assertEqual(read_json(self.log.with_suffix('.outcome.json'))['exit_code'], expected)

    def test_first_real_cancel_during_success_outcome_write_is_retained(self):
        from harness.util import write_json
        def interrupted(path, value):
            if value.get('exit_confirmed'):
                os.kill(os.getpid(), signal.SIGINT)
            write_json(path, value)
        with patch('harness.util.write_json', side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt) as caught:
                self.invoke('pass')
        facts = caught.exception.outcome
        self.assertEqual(facts.exit_code, 0)
        self.assertTrue(facts.exit_confirmed)
        self.assertEqual(facts.termination_reason, 'cancelled')
        self.assertEqual(read_json(self.log.with_suffix('.outcome.json'))['termination_reason'], 'cancelled')

    def test_known_zero_survives_observation_permission_failure(self):
        with patch('harness.process_runtime.os.killpg', side_effect=PermissionError(errno.EPERM, 'fault')):
            with self.assertRaises(HarnessError) as caught:
                self.invoke('pass')
        outcome = caught.exception.outcome
        self.assertEqual(outcome.exit_code, 0)
        self.assertEqual(outcome.termination_reason, 'normal')
        self.assertFalse(outcome.exit_confirmed)
        self.assertFalse(outcome.evidence_complete)
        self.assertEqual(outcome.cleanup_errors[0]['errno'], errno.EPERM)

    def test_timeout_survives_term_failure_and_kill_is_attempted(self):
        original = os.killpg
        actions = []
        def fault(pgid, sig):
            actions.append(sig)
            if sig == signal.SIGTERM:
                raise PermissionError(errno.EPERM, 'fault')
            return original(pgid, sig)
        with patch('harness.process_runtime.os.killpg', side_effect=fault):
            with self.assertRaises(ProcessTimeout) as caught:
                self.invoke('import time; time.sleep(30)', timeout=.05)
        self.assertEqual(caught.exception.outcome.termination_reason, 'timeout')
        self.assertIn(signal.SIGKILL, actions)
        self.assertEqual(caught.exception.outcome.exit_code, -signal.SIGKILL)
        self.assertTrue(caught.exception.outcome.exit_confirmed)

    def test_started_callback_failure_preserves_start_and_cancellation(self):
        def interrupted(pid):
            raise KeyboardInterrupt('cancelled')
        with self.assertRaises(KeyboardInterrupt) as caught:
            self.invoke('import time; time.sleep(30)', on_start=interrupted)
        self.assertTrue(caught.exception.outcome.started)
        self.assertTrue(caught.exception.outcome.exit_confirmed)
        self.assertEqual(caught.exception.outcome.termination_reason, 'cancelled')

    def test_receipt_failure_is_not_success(self):
        from harness.util import write_json
        calls = []
        failure = OSError('receipt fault')
        def fault(path, value):
            calls.append(value)
            if len(calls) == 3:
                raise failure
            return write_json(path, value)
        with patch('harness.util.write_json', side_effect=fault):
            with self.assertRaises(OSError) as caught:
                self.invoke('pass')
        self.assertIs(caught.exception, failure)
        self.assertEqual(caught.exception.outcome.exit_code, 0)
        self.assertFalse(caught.exception.outcome.evidence_complete)

    def test_leader_exit_with_live_descendant_is_unknown_and_not_signalled(self):
        child_file = self.root / 'child'
        script = ('import subprocess,sys; p=subprocess.Popen([sys.executable,"-c",'
                  '"import time; time.sleep(30)"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); '
                  f'open({str(child_file)!r},"w").write(str(p.pid))')
        pgids = []
        try:
            with self.assertRaises(HarnessError) as caught:
                self.invoke(script, on_start=pgids.append)
            self.assertEqual(caught.exception.outcome.exit_code, 0)
            self.assertFalse(caught.exception.outcome.exit_confirmed)
            self.assertNotIn('sigterm', caught.exception.outcome.cleanup_actions)
            os.kill(int(child_file.read_text()), 0)
        finally:
            for pgid in pgids:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(pgid, signal.SIGKILL)

    def test_descendant_drain_respects_shared_cleanup_deadline(self):
        child_file = self.root / "child"
        script = ('import subprocess,sys; p=subprocess.Popen([sys.executable,"-c",'
                  '"import time; time.sleep(30)"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); '
                  f'open({str(child_file)!r},"w").write(str(p.pid))')
        started = time.monotonic()
        try:
            with self.assertRaises(HarnessError) as caught:
                self.invoke(script, cleanup_deadline=started + .2)
            self.assertLess(time.monotonic() - started, .6)
            outcome = caught.exception.outcome
            self.assertEqual(outcome.cleanup_actions.count("drain_descendants"), 1)
            self.assertLess(len(outcome.cleanup_actions), 5)
            self.assertEqual(outcome.exit_code, 0)
            self.assertFalse(outcome.exit_confirmed)
            self.assertNotIn("sigterm", outcome.cleanup_actions)
            os.kill(int(child_file.read_text()), 0)
        finally:
            if child_file.exists():
                with contextlib.suppress(ProcessLookupError):
                    os.kill(int(child_file.read_text()), signal.SIGKILL)

    # A holder process outside the leader's group owns one zombie of that group:
    # it confirms the zombie without reaping it (waitid WNOWAIT; libc through
    # ctypes where Python lacks os.waitid, as on macOS before 3.13), leaves the
    # group, reports ready, and reaps only after the test releases it. XNU answers
    # killpg(pgid, 0) with EPERM for such a group, as while launchd reaps an orphan.
    HOLDER = """
import ctypes, os, subprocess, sys, time
ready, release, hold = sys.argv[1], sys.argv[2], float(sys.argv[3])
zombie = subprocess.Popen([sys.executable, "-c", "pass"])
if hasattr(os, "waitid"):
    os.waitid(os.P_PID, zombie.pid, os.WEXITED | os.WNOWAIT)
else:
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.waitid(1, zombie.pid, ctypes.create_string_buffer(256), os.WEXITED | os.WNOWAIT) != 0:
        sys.exit("zombie holder: waitid failed, errno %d" % ctypes.get_errno())
os.setpgid(0, 0)
with open(ready + ".tmp", "w") as handle:
    handle.write(str(os.getpid()))
os.replace(ready + ".tmp", ready)
deadline = time.monotonic() + 60
while not os.path.exists(release) and time.monotonic() < deadline:
    time.sleep(.01)
time.sleep(hold)
zombie.wait()
"""
    LEADER = """
import os, subprocess, sys, time
subprocess.Popen([sys.executable, "-c", sys.argv[1], *sys.argv[2:]])
deadline = time.monotonic() + 20
while not os.path.exists(sys.argv[2]):
    if time.monotonic() > deadline:
        sys.exit("zombie holder not ready within 20 s")
    time.sleep(.01)
"""

    def zombie_only_group(self, *, reap_after_observation, hold=.4):
        """The leader argv, and a killpg wrapper that releases the holder once the
        supervisor first observes the group (when reap_after_observation)."""
        ready, release = self.root / 'zombie-ready', self.root / 'zombie-release'
        def stop_holder():
            with contextlib.suppress(OSError, ValueError):
                os.kill(int(ready.read_text()), signal.SIGKILL)
        self.addCleanup(stop_holder)
        original = os.killpg
        def observe(pgid, sig):
            try:
                return original(pgid, sig)
            finally:
                if sig == 0 and reap_after_observation:
                    release.touch()
        argv = [sys.executable, '-c', self.LEADER, self.HOLDER, str(ready), str(release), str(hold)]
        return argv, observe

    def stderr(self):
        path = self.log.with_suffix('.stderr')
        return path.read_text() if path.exists() else ''

    def test_zombie_only_group_drains_until_reaped(self):
        argv, observe = self.zombie_only_group(reap_after_observation=True)
        started = time.monotonic()
        outcomes = []
        with patch('harness.process_runtime.os.killpg', side_effect=observe):
            code = run_process(argv, self.root, self.log, on_outcome=outcomes.append)
        self.assertEqual(code, 0, self.stderr())
        # The group vanished only when its zombie was reaped, never earlier.
        self.assertGreaterEqual(time.monotonic() - started, .4)
        outcome = outcomes[-1]
        self.assertTrue(outcome.exit_confirmed)
        self.assertTrue(outcome.evidence_complete)
        self.assertEqual(outcome.cleanup_errors, [])
        self.assertEqual(outcome.cleanup_actions, ['poll_leader', 'drain_descendants'])

    def test_zombie_only_group_beyond_drain_window_is_not_exit(self):
        argv, _ = self.zombie_only_group(reap_after_observation=False)
        with self.assertRaises(HarnessError) as caught:
            run_process(argv, self.root, self.log, cleanup_deadline=time.monotonic() + 1)
        outcome = caught.exception.outcome
        self.assertEqual(outcome.exit_code, 0, self.stderr())
        self.assertFalse(outcome.exit_confirmed)
        self.assertFalse(outcome.evidence_complete)
        self.assertIn('drain_descendants', outcome.cleanup_actions)
        self.assertNotIn('sigterm', outcome.cleanup_actions)

    def test_intent_failure_prevents_start(self):
        failure = OSError('intent fault')
        with patch('harness.util.write_json', side_effect=failure), \
                patch('harness.util.subprocess.Popen') as popen:
            with self.assertRaises(OSError) as caught:
                self.invoke('pass')
        self.assertIs(caught.exception, failure)
        popen.assert_not_called()

    def test_pid_persistence_failure_still_cleans_started_child(self):
        from harness.util import write_json
        calls = []
        outcomes = []
        failure = OSError('pid fault')
        def fault(path, value):
            calls.append(value)
            if len(calls) == 2:
                raise failure
            return write_json(path, value)
        with patch('harness.util.write_json', side_effect=fault):
            with self.assertRaises(OSError) as caught:
                self.invoke('import time; time.sleep(30)', on_outcome=outcomes.append)
        self.assertIs(caught.exception, failure)
        self.assertTrue(caught.exception.outcome.started)
        self.assertTrue(caught.exception.outcome.exit_confirmed)
        self.assertFalse(caught.exception.outcome.evidence_complete)
        self.assertEqual(len(outcomes), 1)

    def test_observation_denied_still_terminates_owned_leader(self):
        original = os.killpg
        signals = []
        def denied(pgid, sig):
            signals.append(sig)
            if sig == 0:
                raise PermissionError(errno.EPERM, 'observation denied')
            return original(pgid, sig)
        with patch('harness.process_runtime.os.killpg', side_effect=denied):
            with self.assertRaises(ProcessTimeout) as caught:
                self.invoke('import time; time.sleep(30)', timeout=.05)
        facts = caught.exception.outcome
        self.assertIn(signal.SIGTERM, signals)
        self.assertEqual(facts.exit_code, -signal.SIGTERM)
        self.assertFalse(facts.exit_confirmed)
        with self.assertRaises(ProcessLookupError):
            os.kill(facts.pid, 0)

    def test_repeated_real_sigint_during_cleanup_preserves_timeout_receipt(self):
        original = os.killpg
        def interrupted(pgid, sig):
            if sig == signal.SIGTERM:
                os.kill(os.getpid(), signal.SIGINT)
            return original(pgid, sig)
        with patch('harness.process_runtime.os.killpg', side_effect=interrupted):
            with self.assertRaises(ProcessTimeout) as caught:
                self.invoke('import time; time.sleep(30)', timeout=.05)
        facts = caught.exception.outcome
        self.assertEqual(facts.termination_reason, 'timeout')
        self.assertTrue(facts.exit_confirmed)
        self.assertEqual(read_json(self.log.with_suffix('.outcome.json'))['termination_reason'], 'timeout')

    def test_cleanup_hurry_requires_repeated_controller_signals(self):
        killpg = os.killpg
        poll = subprocess.Popen.poll
        ready = self.root / "ready"
        script = ("import signal,time; from pathlib import Path; "
                  "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                  f"Path({str(ready)!r}).touch(); time.sleep(30)")
        for enabled, repeat in ((True, True), (True, False), (False, True)):
            with self.subTest(enabled=enabled, repeat=repeat):
                ready.unlink(missing_ok=True)
                signals = {}
                repeated_at = None
                stderr = io.StringIO()
                timeout = ProcessTimeout(0, self.log)

                def signal_group(pgid, sig):
                    if sig:
                        signals[sig] = time.monotonic()
                    killpg(pgid, sig)
                    if sig == signal.SIGTERM:
                        os.kill(os.getpid(), signal.SIGINT)

                def poll_leader(process):
                    nonlocal repeated_at
                    code = poll(process)
                    if repeat and signal.SIGTERM in signals and repeated_at is None:
                        repeated_at = time.monotonic()
                        os.kill(os.getpid(), signal.SIGHUP)
                    return code

                def expire(pid):
                    # The child has to install its TERM disposition before cleanup.
                    deadline = time.monotonic() + 3
                    while not ready.exists() and time.monotonic() < deadline:
                        time.sleep(.005)
                    self.assertTrue(ready.exists())
                    raise timeout

                with (contextlib.redirect_stderr(stderr),
                      patch.object(interrupts, "ENABLED", enabled), interrupts.installed(),
                      patch("harness.process_runtime.os.killpg", side_effect=signal_group),
                      patch.object(subprocess.Popen, "poll", poll_leader)):
                    with self.assertRaises(ProcessTimeout) as caught:
                        self.invoke(script, on_start=expire)

                self.assertIs(caught.exception, timeout)
                self.assertEqual(list(signals), [signal.SIGTERM, signal.SIGKILL])
                if enabled and repeat:
                    self.assertLess(signals[signal.SIGKILL] - repeated_at, .1)
                    self.assertEqual(stderr.getvalue().count("已收到第 2 次中断"), 1)
                else:
                    self.assertGreaterEqual(signals[signal.SIGKILL] - signals[signal.SIGTERM], .9)
                    self.assertEqual(stderr.getvalue().count("已收到第 2 次中断"), 0)
                facts = caught.exception.outcome
                self.assertEqual(facts.termination_reason, "timeout")
                self.assertEqual(facts.exit_code, -signal.SIGKILL)
                self.assertTrue(facts.exit_confirmed)
                self.assertTrue(facts.evidence_complete)
                self.assertEqual(read_json(self.log.with_suffix(".outcome.json")), facts.to_dict())

    def test_repeated_controller_signal_after_reaping_never_signals_group(self):
        killpg = os.killpg
        poll = subprocess.Popen.poll
        for cancellation in (False, True):
            with self.subTest(cancellation=cancellation):
                sent = []
                repeated = False

                def signal_group(pgid, sig):
                    if sig:
                        sent.append(sig)
                    killpg(pgid, sig)

                def poll_leader(process):
                    nonlocal repeated
                    code = poll(process)
                    if code is not None and not repeated:
                        repeated = True
                        if not cancellation:
                            os.kill(os.getpid(), signal.SIGINT)
                        os.kill(os.getpid(), signal.SIGHUP)
                    return code

                def request_cancel(pid):
                    os.kill(os.getpid(), signal.SIGINT)

                with (contextlib.redirect_stderr(io.StringIO()),
                      patch.object(interrupts, "ENABLED", True), interrupts.installed(),
                      patch("harness.process_runtime.os.killpg", side_effect=signal_group),
                      patch.object(subprocess.Popen, "poll", poll_leader)):
                    if cancellation:
                        with self.assertRaises(KeyboardInterrupt) as caught:
                            self.invoke("import time; time.sleep(30)", on_start=request_cancel,
                                        checkpoint=interrupts.deliver)
                        self.assertEqual(caught.exception.outcome.termination_reason, "cancelled")
                    else:
                        self.assertEqual(self.invoke("pass", checkpoint=interrupts.deliver), 0)

                self.assertTrue(repeated)
                self.assertEqual(sent, [signal.SIGTERM] if cancellation else [])
                saved = read_json(self.log.with_suffix(".outcome.json"))
                self.assertEqual(saved["termination_reason"], "cancelled" if cancellation else "normal")
                self.assertEqual(saved["exit_code"], -signal.SIGTERM if cancellation else 0)
                self.assertTrue(saved["exit_confirmed"])
                self.assertTrue(saved["evidence_complete"])

    def test_injected_interrupt_does_not_replace_timeout(self):
        original = os.killpg
        def interrupted(pgid, sig):
            if sig == signal.SIGTERM:
                raise KeyboardInterrupt('cleanup fault')
            return original(pgid, sig)
        with patch('harness.process_runtime.os.killpg', side_effect=interrupted):
            with self.assertRaises(ProcessTimeout) as caught:
                self.invoke('import time; time.sleep(30)', timeout=.05)
        self.assertEqual(caught.exception.outcome.exit_code, -signal.SIGKILL)
        self.assertTrue(caught.exception.outcome.exit_confirmed)
        self.assertEqual(caught.exception.outcome.cleanup_errors[0]['type'], 'KeyboardInterrupt')

    def test_slow_durable_intent_cannot_start_after_absolute_deadline(self):
        import time
        from harness.util import write_json
        witness = self.root / 'witness'
        def slow(path, value):
            if value['startup_state'] == 'starting':
                time.sleep(.08)
            write_json(path, value)
        with patch('harness.util.write_json', side_effect=slow):
            with self.assertRaises(ProcessTimeout) as caught:
                self.invoke(f'open({str(witness)!r},"w").write("started")',
                            execution_deadline=time.monotonic() + .03)
        self.assertFalse(witness.exists())
        self.assertFalse(caught.exception.outcome.started)
        self.assertEqual(caught.exception.outcome.startup_state, 'not_started')
        self.assertTrue(caught.exception.outcome.exit_confirmed)

    def test_preparation_failure_is_not_started(self):
        self.log.with_suffix('.stdout').mkdir()
        with self.assertRaises(IsADirectoryError) as caught:
            self.invoke('pass')
        self.assertFalse(caught.exception.outcome.started)
        self.assertEqual(caught.exception.outcome.startup_state, 'not_started')

    def test_unknown_fatal_cleanup_error_propagates_after_child_cleanup(self):
        class Fatal(BaseException):
            pass
        original = os.killpg
        def fatal(pgid, sig):
            if sig == signal.SIGTERM:
                raise Fatal('fatal cleanup fault')
            return original(pgid, sig)
        with patch('harness.process_runtime.os.killpg', side_effect=fatal):
            with self.assertRaises(Fatal) as caught:
                self.invoke('import time; time.sleep(30)', timeout=.05)
        self.assertEqual(caught.exception.outcome.termination_reason, 'timeout')
        self.assertTrue(caught.exception.outcome.exit_confirmed)
        self.assertEqual(read_json(self.log.with_suffix('.outcome.json'))['termination_reason'], 'timeout')

    def test_term_resistant_child_cleanup_fits_two_second_margin(self):
        import time
        started = time.monotonic()
        with self.assertRaises(ProcessTimeout) as caught:
            self.invoke('import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(30)',
                        timeout=.2)
        self.assertLess(time.monotonic() - started, 2.2)
        self.assertEqual(caught.exception.outcome.exit_code, -signal.SIGKILL)
        self.assertTrue(caught.exception.outcome.exit_confirmed)

    def settle(self, call):
        try:
            left = ('returned', call())
        except (KeyboardInterrupt, HarnessError) as error:
            left = ('raised', error)
        saved = read_json(self.log.with_suffix('.outcome.json'))
        return left, {key: saved[key] for key in STABLE_FACTS}

    def outside_and_inside(self, call, handled=ValueError):
        """Run call outside any handler, then inside a caller's ``except handled``: how it left and the facts match."""
        outside, outside_facts = self.settle(call)
        caller = handled("the caller's own error")
        try:
            raise caller
        except handled:
            inside, inside_facts = self.settle(call)
        shape = lambda left: (left[0], left[1] if left[0] == 'returned' else type(left[1]))
        self.assertEqual(shape(inside), shape(outside))
        self.assertEqual(inside_facts, outside_facts)
        self.assertFalse(hasattr(caller, 'outcome'))
        return inside, inside_facts

    def test_normal_exit_inside_a_callers_handler_stays_normal(self):
        for handled in (ValueError, KeyboardInterrupt):
            with self.subTest(handled=handled.__name__):
                left, facts = self.outside_and_inside(lambda: self.invoke('pass'), handled)
                self.assertEqual(left, ('returned', 0))
                self.assertEqual(facts['termination_reason'], 'normal')
                self.assertTrue(facts['exit_confirmed'])
                self.assertTrue(facts['evidence_complete'])
                self.assertEqual(facts['errors'], [])

    def test_real_sigint_in_start_deferral_inside_a_callers_handler_cancels(self):
        original = ProcessSupervisor.begin_launch
        def interrupted(supervisor):
            os.kill(os.getpid(), signal.SIGINT)
            return original(supervisor)
        with patch.object(ProcessSupervisor, 'begin_launch', interrupted):
            (how, error), facts = self.outside_and_inside(
                lambda: self.invoke('import time; time.sleep(30)', timeout=5))
        self.assertEqual(how, 'raised')
        self.assertIsInstance(error, KeyboardInterrupt)
        self.assertTrue(error.outcome.started)
        self.assertEqual(facts['termination_reason'], 'cancelled')
        self.assertEqual(facts['exit_code'], -signal.SIGTERM)
        self.assertTrue(facts['exit_confirmed'])
        self.assertTrue(facts['evidence_complete'])

    def test_real_sigint_in_cleanup_deferral_inside_a_callers_handler_cancels(self):
        def call():
            seen = []
            def on_outcome(outcome):
                seen.append(outcome.termination_reason)
                if len(seen) == 1:
                    os.kill(os.getpid(), signal.SIGINT)
            return self.invoke('pass', on_outcome=on_outcome)
        (how, error), facts = self.outside_and_inside(call)
        self.assertEqual(how, 'raised')
        self.assertIsInstance(error, KeyboardInterrupt)
        self.assertEqual(facts['termination_reason'], 'cancelled')
        self.assertEqual(facts['exit_code'], 0)
        self.assertTrue(facts['exit_confirmed'])
        self.assertTrue(facts['evidence_complete'])

    def test_timeout_and_missing_program_inside_a_callers_handler_keep_their_reason(self):
        missing = str(self.root / 'missing-program')
        for call, expected, reason in [
                (lambda: self.invoke('import time; time.sleep(30)', timeout=.05), ProcessTimeout, 'timeout'),
                (lambda: run_process([missing], self.root, self.log), ProcessStartError, 'start_failed')]:
            with self.subTest(reason=reason):
                (how, error), facts = self.outside_and_inside(call)
                self.assertEqual(how, 'raised')
                self.assertIsInstance(error, expected)
                self.assertEqual(facts['termination_reason'], reason)
                self.assertTrue(facts['exit_confirmed'])
