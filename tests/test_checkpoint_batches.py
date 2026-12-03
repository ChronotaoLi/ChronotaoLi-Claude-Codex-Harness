"""Partial optional evidence batches retain bindings and recover atomically."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from harness import progress
from harness.util import HarnessError, write_json
from test_progress_checkpoints import Runtime, sha
from test_harness import add_worker_dispatch, assert_stop


class CheckpointBatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.rt = Runtime(Path(temp.name).resolve())
        (self.rt.context.worktree / 'out').write_bytes(b'proof')
        self.item = {'id': 'valid', 'summary': 'observed', 'inputs': [],
                     'evidence': [{'path': 'out', 'sha256': sha(b'proof')}],
                     'freshness': 'volatile', 'max_age_seconds': 10}

    def bind(self, items):
        rt = self.rt
        result = {'status': 'blocked', 'blocker_kind': 'environment', 'blockers': ['offline'],
                  'summary': 'blocked', 'evidence': [], 'proposed_memories': [], 'checkpoints': items}
        path = rt.context.directory / 'dispatches' / 'worker1' / 'returned-result.json'
        write_json(path, {**result, 'task_id': 'task', 'dispatch_id': 'worker1'})
        rt.context.run['dispatches'] = []
        add_worker_dispatch(rt.context.run, rt.context.directory, 'worker1', 'task', invoked_at=100)
        return result, {'artifact': str(path), 'artifact_digest': sha(path.read_bytes())}

    def record(self, result, source):
        return self.rt.record_checkpoints('task', 'worker1', result, source)

    def test_mixed_schema_and_source_failures_keep_valid_and_recovery_time(self):
        bad = copy.deepcopy(self.item)
        bad.update(id='missing', evidence=[{'path': 'missing', 'sha256': '0' * 64}])
        result, source = self.bind([bad, self.item, {'id': 'malformed'}])
        with patch('harness.progress.time.time', return_value=105):
            discarded = self.record(result, source)
        self.assertEqual([d['index'] for d in discarded], [0, 2])
        row = copy.deepcopy(self.rt.context.run['task_checkpoints'][0])
        manifest = Path(row['artifact']).read_bytes()
        (self.rt.context.worktree / 'out').unlink()
        with patch('harness.progress.time.time', return_value=200):
            self.assertEqual(self.record(result, source), discarded)
            check = self.rt.progress_packet({})['task_checkpoints'][0]
        self.assertEqual(check['freshness_origin'], 100)
        self.assertEqual(check['status'], 'stale')
        self.assertEqual(Path(row['artifact']).read_bytes(), manifest)
        self.assertEqual(self.rt.context.run['task_checkpoints'], [row])

    def test_resolution_before_ledger_recovers_only_approved_rows(self):
        bad = copy.deepcopy(self.item)
        bad.update(id='bad', summary='\0')
        result, source = self.bind([self.item, bad])
        failure = HarnessError('audit failure')
        with patch.object(self.rt, 'event', side_effect=failure):
            with self.assertRaises(HarnessError) as caught:
                self.record(result, source)
        self.assertIs(caught.exception, failure)
        self.assertEqual(self.rt.context.run['task_checkpoints'], [])
        (self.rt.context.worktree / 'out').unlink()
        self.assertEqual(self.record(result, source)[0]['index'], 1)
        self.assertEqual(len(self.rt.context.run['task_checkpoints']), 1)
        self.rt.context.run['task_checkpoints'] = []
        with self.assertRaisesRegex(HarnessError, 'incomplete'):
            self.rt.progress_packet({})

    def test_resolution_digest_failure_leaves_no_registration_and_is_replayable(self):
        result, source = self.bind([self.item])
        digest = progress._digest
        failure = RuntimeError('resolution digest failed')

        def fail_on_resolution(raw):
            if b'"discarded":' in raw:
                raise failure
            return digest(raw)

        with patch.object(progress, '_digest', fail_on_resolution):
            with self.assertRaises(RuntimeError) as caught:
                self.record(result, source)
        self.assertIs(caught.exception, failure)
        self.assertEqual(self.rt.context.run['task_checkpoints'], [])
        self.assertEqual(self.rt.context.run['checkpoint_batches'], [])
        self.assertEqual(self.rt.events, [])
        self.assertEqual(self.rt.saved, 0)

        (self.rt.context.worktree / 'out').unlink()
        self.assertEqual(self.record(result, source), [])
        self.assertEqual(len(self.rt.context.run['task_checkpoints']), 1)
        self.assertEqual(len(self.rt.context.run['checkpoint_batches']), 1)
        self.assertEqual(self.rt.saved, 1)

    def test_resolution_tampering_and_duplicate_batch_fail_closed(self):
        result, source = self.bind([self.item])
        self.record(result, source)
        batch = self.rt.context.run['checkpoint_batches'][0]
        self.rt.context.run['checkpoint_batches'].append(copy.deepcopy(batch))
        with self.assertRaisesRegex(HarnessError, 'duplicate'):
            self.rt.progress_packet({})
        self.rt.context.run['checkpoint_batches'].pop()
        Path(batch['artifact']).write_text('{}')
        with self.assertRaises(HarnessError) as caught:
            self.record(result, source)
        assert_stop(self, caught.exception, 'evidence', 'runtime_integrity')

    def test_write_failure_never_registers_partial_batch(self):
        result, source = self.bind([self.item])
        real = write_json
        failure = OSError('disk failure')
        def write(path, value):
            if path.parent.name == 'batches':
                raise failure
            real(path, value)
        with patch('harness.progress.write_json', side_effect=write):
            with self.assertRaises(OSError) as caught:
                self.record(result, source)
        self.assertIs(caught.exception, failure)
        self.assertEqual(self.rt.context.run['task_checkpoints'], [])
        (self.rt.context.worktree / 'out').unlink()
        self.assertEqual(self.record(result, source), [])
        self.assertEqual(len(self.rt.context.run['task_checkpoints']), 1)

    def test_old_broker_evidence_remains_readable_without_new_dispatch_refresh(self):
        rt = self.rt
        rt.context.directory = rt.context.worktree.parent / '.harness' / 'runs' / 'run'
        broker_output = rt.context.directory / 'dispatches' / 'worker1' / 'commands' / 'command' / 'stdout'
        broker_output.parent.mkdir(parents=True)
        broker_output.write_bytes(b'proof')
        self.item['evidence'][0]['path'] = str(broker_output)
        result, source = self.bind([self.item])
        with patch('harness.progress.time.time', return_value=105):
            self.record(result, source)
        old_row = copy.deepcopy(rt.context.run['task_checkpoints'][0])
        path = rt.context.directory / 'dispatches' / 'worker2' / 'returned-result.json'
        write_json(path, {**result, 'task_id': 'task', 'dispatch_id': 'worker2'})
        add_worker_dispatch(rt.context.run, rt.context.directory, 'worker2', 'task', invoked_at=200)
        source2 = {'artifact': str(path), 'artifact_digest': sha(path.read_bytes())}
        with patch('harness.progress.time.time', return_value=201):
            discarded = rt.record_checkpoints('task', 'worker2', result, source2)
            packet = rt.progress_packet({})
        self.assertIn('reserved or unsafe', discarded[0]['reason'])
        self.assertEqual(rt.context.run['task_checkpoints'], [old_row])
        self.assertEqual(packet['task_checkpoints'][0]['freshness_origin'], 100)
        self.assertEqual(packet['task_checkpoints'][0]['status'], 'stale')
        index = json.loads(Path(packet['checkpoint_index']['artifact']).read_bytes())
        record = json.loads(Path(index['checkpoints'][0]['artifact']).read_bytes())
        self.assertEqual(Path(record['evidence'][0]['artifact']).read_bytes(), b'proof')
