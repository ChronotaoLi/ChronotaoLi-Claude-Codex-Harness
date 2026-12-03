"""Offline evidence and permission gates; no simulated model proves live access."""
from copy import deepcopy
import hashlib
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from harness import limits
from harness.config import DEFAULTS
from harness.continuation import (apply_continuation, continuation_gate, continuation_stop, packet,
                                  prepare_continuation, resolve_continuation)
from harness.util import HarnessError, write_json
from test_harness import add_worker_dispatch, assert_stop


class ContinuationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.candidate = {'head': 'head', 'index': 'index', 'files': {'code': 'candidate'}}
        self.saved = []
        self.context = SimpleNamespace(directory=self.root / '.harness' / 'runs' / 'run', state=self.root / '.harness',
            run={'id': 'run', 'tasks': [{'id': 'task'}], 'accepted': {}, 'dispatches': [],
                 'current_task': 'task', 'status': 'blocked', 'attempts': {'task': 1}, 'rounds': 3,
                 'config_snapshot': {'runtime': {**deepcopy(DEFAULTS['runtime']), 'agent_timeout_seconds': 30}},
                 'limit_raises': []},
            config={'runtime': {'agent_timeout_seconds': 30}, 'permissions': {'worker_commands': []},
                    'verification': {'commands': [{'cwd': '.', 'argv': ['python3', '-m', 'unittest']}]}},
            snapshot=lambda: deepcopy(self.candidate), save=lambda: self.saved.append(True))
        self.context.limits = lambda: limits.effective(self.context.run)
        self.result = dict(task_id='task', dispatch_id='worker1', status='blocked', blocker_kind='continuation',
            summary='remaining edits', evidence=[], blockers=['need exact test'], proposed_memories=[],
            continuation_request={'kind': 'commands', 'commands': [{'cwd': '.', 'argv': ['python3', 'focused.py']}],
                                  'minimum_timeout_seconds': 0, 'reason': 'focused regression'})

    def bind(self, dispatch='worker1'):
        self.result['dispatch_id'] = dispatch
        path = self.context.directory / 'dispatches' / dispatch / 'returned-result.json'
        write_json(path, self.result)
        self.source = {'dispatch_id': dispatch, 'artifact': str(path),
                       'artifact_digest': hashlib.sha256(path.read_bytes()).hexdigest()}
        add_worker_dispatch(self.context.run, self.context.directory, dispatch, 'task')

    def record(self, dispatch='worker1'):
        self.bind(dispatch)
        prepared = prepare_continuation(self.context, 'task', self.result, self.source, self.candidate)
        row = apply_continuation(self.context, prepared)
        self.context.save()
        return row

    def test_prepared_artifact_is_reused_when_handoff_replays_before_registration(self):
        self.bind()
        args = self.context, 'task', self.result, self.source, self.candidate
        before = deepcopy(self.context.run)
        prepare_continuation(*args)
        self.assertEqual(self.context.run, before)
        self.assertEqual(self.saved, [])
        artifact, = (self.context.directory / 'continuations').glob('*.json')
        identity = artifact.stat().st_ino
        original = artifact.read_bytes()

        row = apply_continuation(self.context, prepare_continuation(*args))
        self.assertEqual((artifact.stat().st_ino, artifact.read_bytes()), (identity, original))
        self.assertEqual(self.context.run['continuation_history'], [row])
        self.assertEqual(self.context.run['pending_continuation'], row['id'])
        self.assertEqual(self.saved, [])
        replay = prepare_continuation(*args)
        self.assertEqual(replay[0], {})
        self.assertEqual(apply_continuation(self.context, replay), row)
        self.assertEqual(self.saved, [])

    def test_exact_grant_gate_preserves_candidate_and_cumulative_budgets(self):
        self.record()
        before = deepcopy(self.context.run)
        self.assertEqual(continuation_gate(self.context)['missing_commands'], [{'cwd': '.', 'argv': ['python3', 'focused.py']}])
        self.context.config['permissions']['worker_commands'] = [{'cwd': '.', 'argv': ['python3']}]
        self.assertIsNotNone(continuation_gate(self.context))
        with self.assertRaises(HarnessError):
            resolve_continuation(self.context)
        self.context.config['permissions']['worker_commands'].append({'cwd': '.', 'argv': ['python3', 'focused.py']})
        resolve_continuation(self.context)
        self.assertIsNone(self.context.run['pending_continuation'])
        for key in ('attempts', 'rounds', 'continuation_history', 'accepted'):
            self.assertEqual(self.context.run[key], before[key])
        self.assertEqual(self.context.snapshot(), self.candidate)

    def test_budget_request_does_not_implicitly_extend_or_reset(self):
        self.result['continuation_request'] = {'kind': 'budget', 'commands': [], 'minimum_timeout_seconds': 90, 'reason': 'long computation'}
        row = self.record()
        run = self.context.run
        before = deepcopy(run)
        self.context.config['runtime']['agent_timeout_seconds'] = 200
        blocker = continuation_gate(self.context)
        self.assertEqual(blocker, {'kind': 'budget', 'task_id': 'task', 'minimum_timeout_seconds': 90})
        stop = continuation_stop(self.context, blocker)
        self.assertEqual((stop['kind'], stop['reason']), ('continuation', 'timeout_required'))
        self.assertEqual(stop['data'], {'limit_key': 'agent_timeout_seconds', 'limit': 30,
                                        'limit_value': 90, 'limit_basis': 'required'})
        self.assertEqual(stop['source'], {'continuation_id': row['id'], 'task_id': 'task', 'dispatch_id': 'worker1'})
        self.assertEqual(run, before)

        run['limit_raises'].append(limits.prepare(run, {'agent_timeout_seconds': 90}))
        self.context.config['runtime']['agent_timeout_seconds'] = 10
        self.assertIsNone(continuation_gate(self.context))
        resolve_continuation(self.context)
        self.assertIsNone(run['pending_continuation'])
        self.assertEqual(self.context.limits().value('agent_timeout_seconds'), 90)
        for key in ('attempts', 'rounds', 'dispatches', 'continuation_history', 'accepted'):
            self.assertEqual(run[key], before[key])
        self.assertEqual(self.context.config['permissions']['worker_commands'], [])
        self.assertEqual(self.context.snapshot(), self.candidate)

    def test_satisfied_budget_does_not_interpret_reason_as_a_clock_gate(self):
        self.result['continuation_request'] = {
            'kind': 'budget', 'commands': [], 'minimum_timeout_seconds': 30,
            'reason': 'Do not start before 2999-01-01T00:00:00Z; observation interval incomplete'}
        self.record()
        before = deepcopy(self.context.run)
        self.assertIsNone(continuation_gate(self.context))
        resolve_continuation(self.context)
        self.assertIsNone(self.context.run['pending_continuation'])
        self.assertEqual(self.context.run['attempts'], before['attempts'])
        self.assertEqual(self.context.run['continuation_history'], before['continuation_history'])

    def test_changed_candidate_and_changed_original_source_fail_closed(self):
        self.record()
        self.candidate['files']['code'] = 'edited'
        with self.assertRaises(HarnessError) as caught:
            continuation_gate(self.context)
        assert_stop(self, caught.exception, 'workspace_mismatch', 'candidate_changed', source={'task_id': 'task'})
        Path(self.source['artifact']).write_text('{}')
        with self.assertRaises(HarnessError):
            packet(self.context, 'task')

    def test_pending_request_cannot_be_replayed_after_another_model_call(self):
        self.record()
        self.context.run['dispatches'].append({'id': 'commander2', 'role': 'commander', 'invoked': True})
        with self.assertRaises(HarnessError) as caught:
            continuation_gate(self.context)
        assert_stop(self, caught.exception, 'runtime_failure', 'invariant')

    def test_repeated_requests_preserve_immutable_history(self):
        first = self.record()
        self.context.config['permissions']['worker_commands'] = [{'cwd': '.', 'argv': ['python3', 'focused.py']}]
        resolve_continuation(self.context)
        self.context.run['attempts']['task'] += 1
        second = self.record('worker2')
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual(len(packet(self.context)['continuation_history']), 2)
        self.assertEqual(self.context.run['attempts']['task'], 2)
        self.assertTrue(Path(first['artifact']).exists())

    def test_invalid_pending_pointer_and_symlink_source_block_projection(self):
        row = self.record()
        self.context.run['pending_continuation'] = 'missing'
        with self.assertRaises(HarnessError) as caught:
            packet(self.context)
        assert_stop(self, caught.exception, 'evidence', 'runtime_integrity')
        self.context.run['pending_continuation'] = row['id']
        source = Path(self.source['artifact'])
        other = self.root / 'same-bytes.json'
        other.write_bytes(source.read_bytes())
        source.unlink()
        source.symlink_to(other)
        with self.assertRaises(HarnessError) as caught:
            continuation_gate(self.context)
        assert_stop(self, caught.exception, 'evidence', 'runtime_integrity', source=self.source)


if __name__ == '__main__':
    unittest.main()
