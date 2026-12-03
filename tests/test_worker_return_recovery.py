"""Exited-worker recovery uses durable transport facts; every model is offline."""
import hashlib
import json
from copy import deepcopy
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from harness import limits, stops, worker_returns
from harness.adapters import CLIBackend, DemoBackend
from harness.process_runtime import ProcessOutcome
from harness.recovery import worker_recovery_context
from harness.util import HarnessError, ProcessTimeout, json_bytes, read_json, write_json
from harness.worker_returns import SOURCES, inspect_return, validate_return_evidence
from test_harness import assert_stop, RepoCase, ROOT, walk_exit
import test_worker_receipts as receipt_tests
import test_terminal_capture_recovery as terminal_tests


def stub_provider_clis(case):
    """Recording claude/codex stubs first on PATH: quota probes may run, no model call may reach either CLI."""
    import quota_stubs
    calls = quota_stubs.install(case)
    case.addCleanup(lambda: case.assertEqual(calls.unexpected(), []))
    return calls


OK = {'type': 'result', 'subtype': 'success', 'is_error': False, 'structured_output': {'status': 'completed'}}
ERROR = {'type': 'result', 'subtype': 'error_during_execution', 'is_error': True}
INVALID = 'worker output is not a decodable object result: '


class WorkerReturnClassificationTests(unittest.TestCase):
    """Schema 17: one row per step of the no-result classification (spec-B1 3.4)."""

    ROWS = [
        ('1a returned result', {'returned-result.json': {}}, 'returned', 'worker result exists without a candidate seal'),
        ('1b response', {'response.json': {}, 'process.stdout': OK}, 'returned', 'worker result exists without a candidate seal'),
        ('2 provider result conflict', {'process.stdout': OK, 'provider-result.json': ERROR},
         'unknown', 'provider result conflicts with original output'),
        # A provider result beside empty output is a conflict, never an absent return.
        ('2b provider result without output', {'process.stdout': '', 'provider-result.json': OK},
         'unknown', 'provider result conflicts with original output'),
        ('2c equivalent provider result with different bytes',
         {'process.stdout': OK, 'provider-result.json': json.dumps(OK)},
         'unknown', 'provider result conflicts with original output'),
        ('3a stdout absent', {}, 'retryable', 'direct JSON output is absent or empty after exit'),
        ('3b stdout blank', {'process.stdout': ' \n'}, 'retryable', 'direct JSON output is absent or empty after exit'),
        ('4a explicit error', {'process.stdout': ERROR}, 'retryable', 'provider returned a complete explicit error'),
        ('4b error subtype', {'process.stdout': {'type': 'result', 'subtype': 'error_max_turns'}},
         'retryable', 'provider returned a complete explicit error'),
        # Only is_error true or an error_ subtype is an explicit error; nothing looser is retried.
        # Without an object result such a terminal is an invalid delivery (spec-B3 2.6).
        ('4c truthy is_error', {'process.stdout': {'type': 'result', 'is_error': 1}},
         'invalid', INVALID + 'result text JSONDecodeError'),
        ('4c2 truthy is_error beside an object', {'process.stdout': {**OK, 'is_error': 1}},
         'returned', 'non-error or ambiguous direct JSON output'),
        ('4d errorish subtype', {'process.stdout': {'type': 'result', 'subtype': 'errorish'}},
         'invalid', INVALID + 'result text JSONDecodeError'),
        ('4d2 errorish subtype beside an object', {'process.stdout': {**OK, 'subtype': 'errorish'}},
         'returned', 'non-error or ambiguous direct JSON output'),
        ('4e is_error without a result type', {'process.stdout': {'is_error': True}},
         'invalid', INVALID + 'not a result terminal'),
        ('5a success', {'process.stdout': OK}, 'returned', 'non-error or ambiguous direct JSON output'),
        ('5b success and equal provider result', {'process.stdout': OK, 'provider-result.json': OK},
         'returned', 'non-error or ambiguous direct JSON output'),
        ('5c non-result object', {'process.stdout': {'type': 'assistant'}}, 'invalid', INVALID + 'not a result terminal'),
        ('5d array', {'process.stdout': '[]'}, 'invalid', INVALID + 'not a result terminal'),
        ('5e prose result text', {'process.stdout': {'type': 'result', 'subtype': 'success', 'result': 'Done.'}},
         'invalid', INVALID + 'result text JSONDecodeError'),
        ('5f duplicate key', {'process.stdout': '{"type":"result","subtype":"success",'
                                                '"structured_output":{"status":"blocked","status":"completed"}}'},
         'invalid', INVALID + 'ValueError'),
        ('5g array result', {'process.stdout': {'type': 'result', 'subtype': 'success', 'structured_output': []}},
         'invalid', INVALID + 'result is not an object'),
        ('5h non-finite number', {'process.stdout': '{"type":"result","subtype":"success","structured_output":{"n":NaN}}'},
         'invalid', INVALID + 'ValueError'),
        ('6a truncated', {'process.stdout': '{"type":"result","subtype":"succ'},
         'invalid', INVALID + 'JSONDecodeError'),
        ('6b invalid UTF-8', {'process.stdout': b'\xff\xfe{'}, 'invalid', INVALID + 'UnicodeDecodeError'),
        ('7 files schema 17 never writes', {'capture-manifest.json': {'version': 1, 'mode': 'stream_metadata_v1'},
                                            'stream-terminal.json': OK, 'result.json': OK, 'terminal-capture.json': {}},
         'retryable', 'direct JSON output is absent or empty after exit'),
    ]

    def test_each_step_classifies_and_binds_exactly_its_files(self):
        for name, files, state, reason in self.ROWS:
            with self.subTest(row=name), tempfile.TemporaryDirectory() as temporary:
                job = Path(temporary).resolve()
                for filename, value in files.items():
                    path = job / filename
                    if isinstance(value, bytes):
                        path.write_bytes(value)
                    elif isinstance(value, str):
                        path.write_text(value, encoding='utf-8')
                    elif filename == 'provider-result.json':
                        write_json(path, value)
                    else:
                        path.write_bytes(json.dumps(value).encode())
                record = inspect_return(job)
                self.assertEqual((record['state'], record['reason']), (state, reason))
                self.assertEqual(set(record), {'version', 'state', 'reason', 'sources', 'provider'})
                self.assertEqual(record['version'], 3)
                # No process record in these rows: a retryable one is never provider-classified.
                self.assertEqual(record['provider'],
                                 {'code': 'unknown', 'http_status': None} if state == 'retryable' else None)
                self.assertEqual(record['sources'], {
                    source: hashlib.sha256((job / source).read_bytes()).hexdigest() if (job / source).exists() else None
                    for source in SOURCES})
                validate_return_evidence(job, record)
                with self.assertRaises(HarnessError) as caught:
                    validate_return_evidence(job, {**record, 'capture': {'provider': 'claude', 'mode': 'legacy_json'}})
                assert_stop(self, caught.exception, "evidence", "runtime_integrity")


    def test_json_bytes_match_published_bytes(self):
        value = {'z': 'é\udcff', 'a': [True, 1.5]}
        expected = b'{\n  "z": "\xc3\xa9\\udcff",\n  "a": [\n    true,\n    1.5\n  ]\n}\n'
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / 'published.json'
            write_json(target, value)
            self.assertEqual(target.read_bytes(), expected)
            self.assertEqual(json_bytes(value), expected)

    def test_originals_still_have_a_content_limit_and_derived_files_only_bind_digests(self):
        limit = 256
        compact = json.dumps(ERROR).encode()
        for source, contents in (('process.stdout', compact), ('process.outcome.json', b'{}')):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as temporary:
                job = Path(temporary).resolve()
                (job / 'process.stdout').write_bytes(compact)
                (job / 'process.outcome.json').write_bytes(b'{}')
                derived = job / 'provider-result.json'
                write_json(derived, ERROR)
                leaf = job / source
                with patch.object(worker_returns, 'LIMIT', limit):
                    at_limit = contents.ljust(limit, b' ')
                    leaf.write_bytes(at_limit)
                    record = inspect_return(job)
                    self.assertEqual((record['version'], record['state']), (3, 'retryable'))
                    self.assertEqual(record['sources']['provider-result.json'],
                                     hashlib.sha256(derived.read_bytes()).hexdigest())
                    validate_return_evidence(job, record)

                    leaf.write_bytes(at_limit + b' ')
                    record = inspect_return(job)
                    self.assertEqual((record['state'], record['reason']),
                                     ('unknown', 'unreadable worker return evidence: ValueError'))
                    self.assertEqual(record['sources'][source], hashlib.sha256(at_limit + b' ').hexdigest())
                    validate_return_evidence(job, record)


class WorkerReturnRecoveryTests(RepoCase):
    def plan(self):
        return read_json(ROOT / 'examples/plan.json')

    def test_unknown_start_requires_confirmation_then_fresh_counted_attempt(self):
        class Interrupted(DemoBackend):
            calls = 0
            def invoke(self, **kwargs):
                if kwargs['role'] == 'worker':
                    self.calls += 1
                    if self.calls == 1:
                        raise KeyboardInterrupt()
                return super().invoke(**kwargs)
        backend = Interrupted()
        engine = self.engine(backend)
        with self.assertRaises(KeyboardInterrupt):
            engine.start('Implement greet', self.plan())
        first = engine.run['dispatches'][-1]
        with self.assertRaises(HarnessError) as caught:
            engine.resume(engine.run['id'])
        assert_stop(self, caught.exception, "process_unconfirmed", "dispatch_exit",
                    source={"dispatch_id": first["id"]})
        self.assertEqual(backend.calls, 1)
        run = engine.resume(engine.run['id'], confirm_exited=[first['id']])
        self.assertEqual(run['status'], 'completed')
        self.assertEqual(run['attempts'], {'greet': 2})
        workers = [d for d in run['dispatches'] if d['role'] == 'worker']
        self.assertEqual(len({d['id'] for d in workers}), 2)
        self.assertEqual(workers[0]['worker_return_evidence']['state'], 'retryable')
        self.assertEqual(workers[0]['worker_receipt_consumed'], 'provider_failure')

    def test_semantic_rejections_retire_receipts_and_exhaust_budget(self):
        class Invalid(DemoBackend):
            def invoke(self, **kwargs):
                result = super().invoke(**kwargs)
                if kwargs['role'] == 'worker':
                    result['blockers'] = ['Contradicts completed status']
                    write_json(kwargs['job'] / 'response.json', result)
                return result
        engine = self.engine(Invalid())
        # Each semantic rejection spends one attempt; scheduling continues to the limit.
        with self.assertRaises(HarnessError) as caught:
            engine.start('Implement greet', self.plan())
        assert_stop(self, caught.exception, "budget", "task_attempts", source={"task_id": "greet"})
        limit = self.config.data['runtime']['max_attempts']
        self.assertEqual(engine.run['attempts']['greet'], limit)
        self.assertFalse(engine.run['worker_receipts'])
        self.assertFalse(engine.run['accepted'])
        with self.assertRaises(HarnessError) as caught:
            engine.resume(engine.run['id'])
        assert_stop(self, caught.exception, "budget", "task_attempts", source={"task_id": "greet"})
        workers = [d for d in engine.run['dispatches'] if d['role'] == 'worker']
        self.assertEqual(len(workers), limit)
        self.assertTrue(all(d['worker_receipt_consumed'] == 'result_rejected' and d['status'] == 'invalid'
                            and '不一致' in d['error'] for d in workers))
        self.assertEqual(engine.run['worker_recovery']['greet']['dispatch_id'], workers[-1]['id'])

    def test_retry_classification_preserves_original_timeout_provenance(self):
        class TimeoutOnce(DemoBackend):
            first = True
            def invoke(self, **kwargs):
                if kwargs['role'] == 'worker' and self.first:
                    self.first = False
                    # A supervised timeout reports its process facts before raising.
                    kwargs['on_outcome'](ProcessOutcome(started=True, startup_state='started', exit_code=-9,
                                                        termination_reason='timeout', exit_confirmed=True))
                    raise ProcessTimeout(1, kwargs['job'] / 'process')
                return super().invoke(**kwargs)

        def process_facts(entry):
            return (entry['termination_reason'], entry['exit_confirmed'], entry['process_outcome']['termination_reason'],
                    entry['process_outcome']['exit_confirmed'], entry['process_outcome']['exit_code'])
        engine = self.engine(TimeoutOnce())
        with self.assertRaises(ProcessTimeout):
            engine.start('Implement greet', self.plan())
        original = deepcopy(engine.run['worker_recovery']['greet'])
        timed_out = next(d for d in engine.run['dispatches'] if d['id'] == original['dispatch_id'])
        self.assertEqual(process_facts(timed_out), ('timeout', True, 'timeout', True, -9))
        failure = HarnessError('stop before new work')
        with patch.object(engine.services.tasks, 'task_attempt', side_effect=failure):
            with self.assertRaises(HarnessError) as caught:
                engine.resume(engine.run['id'])
        self.assertIs(caught.exception, failure)
        self.assertEqual(engine.run['worker_recovery']['greet'], original)
        # The timeout stays on the failed entry after the retry retired it as a provider failure,
        # and the recovery projection reads it from there.
        failed = next(d for d in engine.run['dispatches'] if d['id'] == original['dispatch_id'])
        self.assertTrue(failed['error'].startswith('进程超过 1s'), failed['error'])
        self.assertEqual(failed['worker_receipt_consumed'], 'provider_failure')
        # Retiring the receipt as a provider failure keeps the observed timeout facts.
        self.assertEqual(process_facts(failed), ('timeout', True, 'timeout', True, -9))
        projected = worker_recovery_context(engine.run, engine.directory, 'greet')
        self.assertEqual(projected['source']['dispatch_id'], failed['id'])
        self.assertEqual(projected['source']['error'], failed['error'])
        self.assertNotIn('error_type', projected)
        result = engine.resume(engine.run['id'])
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['attempts']['greet'], 2)
        retired = next(d for d in result['dispatches'] if d['id'] == original['dispatch_id'])
        self.assertEqual(process_facts(retired), ('timeout', True, 'timeout', True, -9))

    def test_lingering_failure_is_retryable_only_after_descendants_exit(self):
        backend = terminal_tests.LingeringCLI(self.config, self.repo, 'implement', no_terminal=True, exit_code=1)
        self.addCleanup(backend.release)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start('Implement greet', self.plan())
        first = engine.run['dispatches'][-1]
        self.assertFalse(first['exit_confirmed'])
        with self.assertRaises(HarnessError) as caught:
            engine.resume(engine.run['id'])
        assert_stop(self, caught.exception, "process_unconfirmed", "dispatch_exit",
                    source={"dispatch_id": first["id"]})
        self.assertEqual(engine.run['attempts']['greet'], 1)
        backend.release()
        run = engine.resume(engine.run['id'])
        self.assertEqual(run['status'], 'completed')
        self.assertEqual(run['attempts']['greet'], 2)
        self.assertEqual(run['dispatches'][0]['worker_return_evidence']['state'], 'retryable')

    def test_worker_timeout_with_empty_output_is_retried_with_the_listed_limit(self):
        """The JSON-mode counterpart of the stream timeout dead end: a real child times out."""
        stub_provider_clis(self)
        self.config.data['runtime']['agent_timeout_seconds'] = 1
        config, repo = self.config, self.repo

        class TimeoutOnce(DemoBackend):
            first = True
            def invoke(self, **kwargs):
                if kwargs['role'] == 'worker' and self.first:
                    self.first = False
                    cli = CLIBackend(config, repo / '.harness')
                    cli.command = lambda *args: [sys.executable, '-c', 'import time; time.sleep(30)']
                    # The adapter and the failure judgment must use the durable invocation value.
                    config.data['runtime']['agent_timeout_seconds'] = 60
                    return cli.invoke(**kwargs)
                return super().invoke(**kwargs)
        backend = TimeoutOnce()
        engine = self.engine(backend)
        with self.assertRaises(ProcessTimeout):
            engine.start('Implement greet', self.plan())
        config.data['runtime']['agent_timeout_seconds'] = 1
        first = engine.run['dispatches'][-1]
        self.assertEqual(first['call_limits']['agent_timeout_seconds'], 1)
        self.assertEqual(first['worker_receipt_consumed'], 'provider_failure')  # judged at once, before any resume
        job = engine.directory / 'dispatches' / first['id']
        self.assertEqual((job / 'process.stdout').read_bytes(), b'')
        self.assertFalse((job / 'capture-manifest.json').exists())
        self.assertEqual(engine.run['stop']['data']['limit'], 1)
        # Row agent-timeout: the listed --limit exit is a new counted attempt.
        run = walk_exit(self, engine.directory, ('budget', 'agent_timeout'), backend=backend,
                        expect_status='completed', choose=1)
        self.assertEqual(run['attempts'], {'greet': 2})
        entry = run['dispatches'][0]
        self.assertEqual((entry['worker_return_evidence']['state'], entry['worker_return_evidence']['reason']),
                         ('retryable', 'direct JSON output is absent or empty after exit'))
        self.assertEqual(entry['worker_receipt_consumed'], 'provider_failure')
        # The failure was judged when it happened, from the process record: a counted timeout.
        self.assertEqual(entry['worker_return_evidence']['provider'], {'code': 'agent_timeout', 'http_status': None})
        self.assertNotIn('attempt_exemption', entry)
        from harness.cli import status_summary
        verdicts = status_summary(run)['budget_explanation']['dimensions']['worker_failure_verdicts']
        self.assertEqual(verdicts['agent_timeout'], 1)

    def test_deadline_exhausted_during_adapter_preparation_has_a_timeout_exit(self):
        stub_provider_clis(self)
        self.config.data["runtime"]["agent_timeout_seconds"] = 7

        class TimeoutBeforeLaunch(DemoBackend):
            first = True

            def invoke(backend, **kwargs):
                if kwargs["role"] != "worker" or not backend.first:
                    return super().invoke(**kwargs)
                backend.first = False
                cli = CLIBackend(self.config, self.repo / ".harness")
                never_started = kwargs["job"] / "started"
                # Expire the deadline in adapter preparation. The real supervisor
                # should retain an outcome without starting this command.
                def command(*args):
                    return [sys.executable, "-c", f"from pathlib import Path; Path({str(never_started)!r}).touch()"]

                cli.command = command
                expired = time.monotonic() - 60
                with patch("harness.adapters.time", SimpleNamespace(monotonic=lambda: expired)):
                    return cli.invoke(**kwargs)

        backend = TimeoutBeforeLaunch()
        engine = self.engine(backend)
        with self.assertRaises(ProcessTimeout):
            engine.start("Implement greet", self.plan())
        first = engine.run["dispatches"][-1]
        job = engine.directory / "dispatches" / first["id"]
        outcome = read_json(job / "process.outcome.json")
        self.assertEqual((outcome["termination_reason"], outcome["started"], outcome["exit_confirmed"]),
                         ("timeout", False, True))
        self.assertFalse((job / "started").exists())
        self.assertEqual(engine.run["stop"]["data"]["limit"], 7)
        run = walk_exit(self, engine.directory, ("budget", "agent_timeout"), backend=backend,
                        expect_status="completed", choose=1)
        self.assertEqual(run["dispatches"][1]["call_limits"]["agent_timeout_seconds"], 14)

    def test_unsealed_result_cannot_be_deleted_to_turn_into_retry(self):
        class ReturnedThenInterrupted(DemoBackend):
            def invoke(self, **kwargs):
                result = super().invoke(**kwargs)
                if kwargs['role'] == 'worker':
                    raise KeyboardInterrupt()
                return result
        engine = self.engine(ReturnedThenInterrupted())
        with self.assertRaises(KeyboardInterrupt):
            engine.start('Implement greet', self.plan())
        first = engine.run['dispatches'][-1]
        with self.assertRaises(HarnessError) as caught:
            engine.resume(engine.run['id'], confirm_exited=[first['id']])
        assert_stop(self, caught.exception, "evidence", "unsealed_return", source={"task_id": "greet"})
        entry = engine.run['dispatches'][0]
        self.assertEqual(entry['worker_return_evidence']['state'], 'returned')
        self.assertIn('before immutable seal', entry['error'])
        self.assertEqual(engine.run['stop']['data']['detail'], stops.bounded(entry['error']))
        (engine.directory / 'dispatches' / first['id'] / 'response.json').unlink()
        ledger = engine.directory / 'state.json'
        before = ledger.read_bytes()
        with self.assertRaises(HarnessError) as caught:
            engine.resume(engine.run['id'])
        assert_stop(self, caught.exception, "evidence", "load_integrity")
        self.assertEqual(ledger.read_bytes(), before)
        self.assertEqual(engine.run['attempts']['greet'], 1)

    def test_sealed_replay_records_candidate_error_without_new_dispatch(self):
        engine = receipt_tests.WorkerReceiptTests.interrupted(self, 'after_seal')
        (engine.worktree / 'hello.py').write_text('tampered = True\n')
        with self.assertRaises(HarnessError) as caught:
            engine.resume(engine.run['id'])
        assert_stop(self, caught.exception, "workspace_mismatch", "candidate_changed")
        worker = engine.run['dispatches'][-1]
        self.assertIn('candidate changed', worker['error'])
        self.assertEqual(engine.run['stop']['data']['detail'], stops.bounded(worker['error']))
        self.assertEqual(engine.run['attempts']['greet'], 1)

    def crash_controller(self, boundary):
        """Run only Python stubs and kill their Harness controller at a real boundary."""
        script = r'''
import json, os, signal, sys
from pathlib import Path
from types import SimpleNamespace
from harness.adapters import CLIBackend, DemoBackend
from harness.config import Config
from harness.runtime import Runtime
from harness.util import HarnessError, read_json
root, repo, boundary = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
config = Config.load(root / 'harness.toml')
config.data['verification']['commands'] = [{'cwd': '.', 'argv': [sys.executable, '-m', 'unittest', '-v']}]
if boundary == 'timeout':
    config.data['runtime']['agent_timeout_seconds'] = 1
if boundary == 'before_publication':
    # The child's complete terminal is in process.stdout; nothing derived from it is published.
    def killed(self, job, provider):
        os.kill(os.getpid(), signal.SIGKILL)
    CLIBackend.completed_result = killed
class Stub(DemoBackend):
    def invoke(self, **kwargs):
        if kwargs['role'] != 'worker':
            return super().invoke(**kwargs)
        cli = CLIBackend(config, repo / '.harness')
        terminal = {'type': 'result', 'subtype': 'success', 'is_error': False,
                    'structured_output': {'status': 'completed'}}
        program = ('import json; print(' + repr(json.dumps(terminal)) + ', flush=True)')
        if boundary == 'no_output':
            program = 'import sys; sys.exit(1)'
        if boundary == 'timeout':
            program = 'import time; time.sleep(15)'
        if boundary == 'truncated':
            program = 'print(\'{"type":"result","subtype":"succ\', end="", flush=True)'
        if boundary == 'quota':
            quota = {'type': 'result', 'subtype': 'success', 'is_error': True, 'api_error': 'usage_limit_reached',
                     'api_error_status': 429, 'result': 'SYNTHETIC'}
            program = 'import sys; print(' + repr(json.dumps(quota)) + ', flush=True); sys.exit(1)'
        cli.command = lambda *args: [sys.executable, '-c', program]
        try:
            return cli.invoke(**kwargs)
        except HarnessError:
            # Killed after the adapter's verdict, before any judgment is saved.
            if boundary in ('no_output', 'truncated', 'quota', 'timeout'):
                os.kill(os.getpid(), signal.SIGKILL)
            raise
Runtime(config, repo, backend=Stub()).start('Implement greet', read_json(root / 'examples/plan.json'))
'''
        process = subprocess.run([sys.executable, '-c', script, str(ROOT), str(self.repo), boundary],
                                 env={**os.environ, 'PYTHONPATH': str(ROOT)}, capture_output=True, timeout=20)
        self.assertEqual(process.returncode, -signal.SIGKILL, process.stderr.decode())
        path = next((self.repo / '.harness' / 'runs').glob('*/state.json'))
        run = read_json(path)
        self.assertNotIn('worker_recovery', run)
        return run, path.parent

    def test_controller_death_after_no_output_failure_recovers_original_provenance(self):
        stub_provider_clis(self)
        run, directory = self.crash_controller('no_output')
        engine = self.engine()
        # Observe the atomic successor before the next task can erase recovery.
        failure = HarnessError('stop before new work')
        with patch.object(engine.services.tasks, 'task_attempt', side_effect=failure):
            with self.assertRaises(HarnessError) as caught:
                engine.resume(run['id'])
        self.assertIs(caught.exception, failure)
        saved = read_json(directory / 'state.json')
        self.assertFalse(saved['worker_receipts'])
        self.assertEqual(saved['worker_recovery']['greet']['dispatch_id'], run['dispatches'][0]['id'])
        self.assertEqual(saved['dispatches'][0]['worker_return_evidence']['state'], 'retryable')
        result = engine.resume(run['id'])
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['attempts']['greet'], 2)

    def test_controller_death_after_timeout_retains_spent_limits_and_judgment(self):
        stub_provider_clis(self)
        run, directory = self.crash_controller('timeout')
        first = run['dispatches'][0]
        self.assertNotIn('worker_return_evidence', first)
        self.assertEqual(first['call_limits']['agent_timeout_seconds'], 1)
        self.config.data['runtime']['agent_timeout_seconds'] = 1
        run['limit_raises'].append(limits.prepare(run, {'agent_timeout_seconds': 30}))
        write_json(directory / 'state.json', run)

        result = self.engine().resume(run['id'])
        self.assertEqual(result['status'], 'completed')
        retired, successor = [entry for entry in result['dispatches'] if entry['role'] == 'worker']
        self.assertEqual(retired['id'], first['id'])
        self.assertEqual(retired['call_limits'], first['call_limits'])
        self.assertEqual(retired['worker_return_evidence']['provider'], {'code': 'agent_timeout', 'http_status': None})
        self.assertEqual(successor['call_limits']['agent_timeout_seconds'], 30)
        self.assertEqual(result['attempts'], {'greet': 2})

    def test_controller_death_after_quota_failure_reaches_the_same_exemption(self):
        """Window A (spec-5 3.5): killed after the adapter raised, before the failure was even recorded."""
        stub_provider_clis(self)
        run, directory = self.crash_controller('quota')
        first = run['dispatches'][0]
        self.assertIn('worker:implement:greet', run['worker_receipts'])
        self.assertNotIn('error', first)
        result = self.engine().resume(run['id'])
        self.assertEqual(result['status'], 'completed')
        entry = result['dispatches'][0]
        self.assertEqual(entry['worker_return_evidence']['provider'], {'code': 'usage_limit', 'http_status': 429})
        self.assertEqual(entry['attempt_exemption']['code'], 'usage_limit')
        self.assertTrue(entry['error'].startswith('Worker invocation requires a fresh attempt'))
        self.assertEqual(result['attempts'], {'greet': 2})

    def test_success_terminal_survives_sigkill_before_publication(self):
        stub_provider_clis(self)
        run, directory = self.crash_controller('before_publication')
        worker = run['dispatches'][0]
        job = directory / 'dispatches' / worker['id']
        self.assertEqual(read_json(job / 'process.stdout')['type'], 'result')
        self.assertFalse((job / 'response.json').exists())
        self.assertFalse((job / 'provider-result.json').exists())
        engine = self.engine()
        for confirm in ([worker['id']], ()):
            with self.assertRaises(HarnessError) as caught:
                engine.resume(run['id'], confirm_exited=confirm)
            assert_stop(self, caught.exception, "evidence", "unsealed_return", source={"task_id": "greet"})
        entry = engine.run['dispatches'][0]
        self.assertEqual((entry['worker_return_evidence']['state'], entry['worker_return_evidence']['reason']),
                         ('returned', 'non-error or ambiguous direct JSON output'))
        self.assertEqual(engine.run['attempts'], {'greet': 1})
        self.assertEqual(list(engine.run['worker_receipts']), ['worker:implement:greet'])
        self.assertEqual(sum(d['role'] == 'worker' for d in engine.run['dispatches']), 1)
        self.assertFalse(engine.run['accepted'])

    def test_truncated_output_is_an_invalid_delivery_and_the_next_attempt_runs(self):
        stub_provider_clis(self)
        config, repo = self.config, self.repo

        class Truncated(DemoBackend):
            workers = 0

            def invoke(self, **kwargs):
                if kwargs['role'] != 'worker':
                    return super().invoke(**kwargs)
                self.workers += 1
                if self.workers > 1:
                    return super().invoke(**kwargs)
                cli = CLIBackend(config, repo / '.harness')
                cli.command = lambda *args: [sys.executable, '-c',
                                             'print(\'{"type":"result","subtype":"succ\', end="", flush=True)']
                return cli.invoke(**kwargs)
        engine = self.engine(Truncated())
        run = engine.start('Implement greet', self.plan())
        self.assertEqual(run['status'], 'completed')
        entry = run['dispatches'][0]
        evidence = entry['worker_return_evidence']
        self.assertEqual((evidence['state'], evidence['reason']),
                         ('invalid', 'worker output is not a decodable object result: JSONDecodeError'))
        self.assertEqual(set(evidence), {'version', 'state', 'reason', 'sources', 'provider'})
        self.assertIsNone(evidence['provider'])
        self.assertEqual(set(evidence['sources']), set(SOURCES))
        stdout = engine.directory / 'dispatches' / entry['id'] / 'process.stdout'
        self.assertEqual(evidence['sources']['process.stdout'], hashlib.sha256(stdout.read_bytes()).hexdigest())
        self.assertEqual((entry['status'], entry['worker_receipt_consumed']), ('invalid', 'result_rejected'))
        self.assertEqual(entry['invalid_output']['artifact'], str(stdout))
        self.assertEqual(run['attempts'], {'greet': 2})
        self.assertEqual(sum(d['role'] == 'worker' for d in run['dispatches']), 2)

    def test_controller_death_after_undecodable_output_reaches_the_same_verdict(self):
        stub_provider_clis(self)
        run, directory = self.crash_controller('truncated')
        worker = run['dispatches'][0]
        self.assertIn('worker:implement:greet', run['worker_receipts'])
        self.assertNotIn('worker_return_evidence', worker)
        engine = self.engine()
        result = engine.resume(run['id'])
        self.assertEqual(result['status'], 'completed')
        entry = result['dispatches'][0]
        self.assertEqual((entry['worker_return_evidence']['state'], entry['worker_return_evidence']['reason']),
                         ('invalid', 'worker output is not a decodable object result: JSONDecodeError'))
        self.assertEqual((entry['status'], entry['worker_receipt_consumed']), ('invalid', 'result_rejected'))
        self.assertEqual(result['attempts'], {'greet': 2})

    def test_explicit_provider_error_allows_counted_retry(self):
        stub_provider_clis(self)
        config, repo = self.config, self.repo
        class ErrorOnce(DemoBackend):
            first = True
            def invoke(self, **kwargs):
                if kwargs['role'] == 'worker' and self.first:
                    self.first = False
                    cli = CLIBackend(config, repo / '.harness')
                    code = 'import json,sys; print(json.dumps({"type":"result","is_error":True,"subtype":"error_during_execution"})); sys.exit(1)'
                    cli.command = lambda *args: [sys.executable, '-c', code]
                    return cli.invoke(**kwargs)
                return super().invoke(**kwargs)
        backend = ErrorOnce()
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start('Implement greet', self.plan())
        worker = engine.run['dispatches'][0]
        assert_stop(self, caught.exception, "provider_failure", "invocation_failed",
                    source={"dispatch_id": worker["id"], "task_id": "greet"}, data={"provider": "claude"})
        self.assertEqual(worker['process_outcome']['exit_code'], 1)
        # Row provider-failed: the listed plain resume is a new counted attempt.
        self.assertEqual(stops.project_ledger(engine.run)['exits'], [f"resume {engine.run['id']}"])
        run = walk_exit(self, engine.directory, ('provider_failure', 'invocation_failed'), backend=backend,
                        expect_status='completed')
        self.assertEqual(run['attempts']['greet'], 2)
        self.assertEqual(run['dispatches'][0]['worker_return_evidence']['state'], 'retryable')
