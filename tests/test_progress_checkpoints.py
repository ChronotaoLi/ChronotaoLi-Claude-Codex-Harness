import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from types import MethodType, SimpleNamespace
from unittest.mock import patch

from harness.progress import CheckpointDeclarationError, ProgressRecovery, validate_checkpoints
from harness.run_context import RunContext
from harness.util import HarnessError, write_json
from harness.versions import RUN_SCHEMA_VERSION
from test_harness import add_worker_dispatch, assert_stop


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


class Runtime(ProgressRecovery):
    def __init__(self, root):
        super().__init__(SimpleNamespace())
        self.context.save = lambda **kwargs: self.save()
        self.context.publish = MethodType(RunContext.publish, self.context)
        self.context.event = lambda event, **fields: self.event(event, **fields)
        self.context.directory = root / '.harness' / 'runs' / 'run'
        self.context.state = root / '.harness'
        self.context.worktree = root / 'worktree'
        self.context.worktree.mkdir()
        self.context.run = {'id': 'run', 'schema_version': RUN_SCHEMA_VERSION, 'tasks': [{'id': 'task'}], 'dispatches': [], 'task_checkpoints': [], 'checkpoint_batches': []}
        self.events = []
        self.saved = 0

    def save(self):
        self.saved += 1

    def event(self, name, **fields):
        self.events.append((name, fields))


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runtime = Runtime(Path(self.temp.name).resolve())
        (self.runtime.context.worktree / 'input').write_bytes(b'input bytes')
        (self.runtime.context.worktree / 'output').write_bytes(b'raw\x00output\xff\n')

    def record(self, dispatch='worker1', freshness='content', age=0, invoked_at='now', checkpoint_id='check', task='task'):
        rt = self.runtime
        item = {'id': checkpoint_id, 'summary': 'computation', 'inputs': [{'path': 'input', 'sha256': sha(b'input bytes')}],
                'evidence': [{'path': 'output', 'sha256': sha(b'raw\x00output\xff\n')}],
                'freshness': freshness, 'max_age_seconds': age}
        result = {'status': 'blocked', 'blocker_kind': 'environment', 'blockers': ['offline'],
                  'summary': 'blocked', 'evidence': [], 'proposed_memories': [], 'checkpoints': [item]}
        path = rt.context.directory / 'dispatches' / dispatch / 'returned-result.json'
        write_json(path, {**result, 'task_id': task, 'dispatch_id': dispatch})
        add_worker_dispatch(rt.context.run, rt.context.directory, dispatch, task,
                            invoked_at=time.time() if invoked_at == 'now' else invoked_at)
        source = {'artifact': str(path), 'artifact_digest': sha(path.read_bytes())}
        self.last_discarded = rt.record_checkpoints(task, dispatch, result, source)
        return result, source

    def test_raw_copy_reuse_without_original_evidence_and_input_invalidation(self):
        self.record()
        rt = self.runtime
        (rt.context.worktree / 'output').unlink()
        packet = rt.progress_packet({'task': {'id': 'task'}})
        check = packet['task_checkpoints'][0]
        self.assertEqual(check['status'], 'reusable')
        self.assertEqual(Path(check['evidence'][0]['artifact']).read_bytes(), b'raw\x00output\xff\n')
        (rt.context.worktree / 'input').write_bytes(b'changed')
        self.assertEqual(rt.progress_packet({}, task_id='task')['task_checkpoints'][0]['status'], 'stale')
        (rt.context.worktree / 'input').unlink()
        self.assertEqual(rt.progress_packet({}, task_id='task')['task_checkpoints'][0]['status'], 'stale')

    def test_volatile_expiry_and_zero(self):
        with patch('harness.progress.time.time', return_value=100):
            self.record(freshness='volatile', age=10)
        with patch('harness.progress.time.time', return_value=109):
            self.assertEqual(self.runtime.progress_packet({})['task_checkpoints'][0]['status'], 'reusable')
        with patch('harness.progress.time.time', return_value=110):
            self.assertEqual(self.runtime.progress_packet({})['task_checkpoints'][0]['status'], 'stale')
        self.record('worker2', freshness='volatile', age=0)
        self.assertEqual(self.runtime.progress_packet({})['task_checkpoints'][0]['status'], 'stale')

    def test_supersession_and_idempotence(self):
        result, source = self.record()
        rt = self.runtime
        rt.record_checkpoints('task', 'worker1', result, source)
        self.assertEqual(len(rt.context.run['task_checkpoints']), 1)
        self.record('worker2')
        packet = rt.progress_packet({}, task_id='task')
        self.assertEqual(len(packet['task_checkpoints']), 1)
        self.assertEqual(packet['task_checkpoints'][0]['dispatch_id'], 'worker2')
        self.assertEqual(len(packet['checkpoint_history']), 1)
        self.assertTrue(Path(packet['checkpoint_history'][0]['artifact']).exists())
        # No checkpoint applies to task other: only the index is carried.
        unrelated = rt.progress_packet({}, task_id='other')
        self.assertFalse({'task_checkpoints', 'checkpoint_history', 'checkpoint_sources'} & set(unrelated))
        self.assertIn('checkpoint_index', unrelated)

    def test_later_dispatch_replaces_checkpoint_with_folded_same_id(self):
        # Build and build are one checkpoint of the task: only the later one is current,
        # while the ledger, manifests and index keep both in their original spelling.
        rt = self.runtime
        self.record(checkpoint_id='Build')
        self.record('worker2', freshness='volatile', age=0, checkpoint_id='build')
        packet = rt.progress_packet({}, task_id='task')
        self.assertEqual([(c['id'], c['dispatch_id'], c['status']) for c in packet['task_checkpoints']],
                         [('build', 'worker2', 'stale')])
        self.assertEqual([(r['checkpoint_id'], r['dispatch_id']) for r in packet['checkpoint_history']], [('Build', 'worker1')])
        self.assertEqual(set(packet['checkpoint_sources']), {'worker2'})
        rows = rt.context.run['task_checkpoints']
        self.assertEqual([(r['checkpoint_id'], r['dispatch_id']) for r in rows], [('Build', 'worker1'), ('build', 'worker2')])
        for row in rows:
            self.assertEqual(json.loads(Path(row['artifact']).read_bytes())['checkpoint']['id'], row['checkpoint_id'])
        self.assertEqual(json.loads(Path(packet['checkpoint_index']['artifact']).read_bytes())['checkpoints'], rows)

    def test_folded_same_ids_of_different_tasks_stay_separate(self):
        rt = self.runtime
        rt.context.run['tasks'].append({'id': 'other'})
        self.record(checkpoint_id='Build')
        self.record('worker2', checkpoint_id='build', task='other')
        for task, expected in (('task', ('Build', 'worker1')), ('other', ('build', 'worker2'))):
            packet = rt.progress_packet({}, task_id=task)
            self.assertEqual([(c['id'], c['dispatch_id']) for c in packet['task_checkpoints']], [expected])
            self.assertEqual(packet['checkpoint_history'], [])
        both = rt.progress_packet({'trigger': {'kind': 'task', 'ready': ['task', 'other']}}, kind='decide')
        self.assertEqual({(c['task_id'], c['id']) for c in both['task_checkpoints']}, {('task', 'Build'), ('other', 'build')})
        self.assertEqual(both['checkpoint_history'], [])

    def test_cached_tampering_and_source_digest_required(self):
        result, source = self.record()
        rt = self.runtime
        check = rt.progress_packet({})['task_checkpoints'][0]
        Path(check['evidence'][0]['artifact']).write_bytes(b'changed')
        with self.assertRaises(HarnessError):
            rt.progress_packet({})
        with self.assertRaises(HarnessError):
            rt.record_checkpoints('task', 'worker1', result, {'artifact': source['artifact']})

    def test_artifact_before_ledger_recovery_preserves_timestamp(self):
        result, source = self.record()
        rt = self.runtime
        row = rt.context.run['task_checkpoints'][0].copy()
        original = Path(row['artifact']).read_bytes()
        rt.context.run['task_checkpoints'] = []
        rt.context.run['checkpoint_batches'] = []
        (rt.context.worktree / 'output').unlink()
        rt.record_checkpoints('task', 'worker1', result, source)
        self.assertEqual(rt.context.run['task_checkpoints'], [row])
        self.assertEqual(Path(row['artifact']).read_bytes(), original)

    def test_changed_unregistered_manifest_is_damage_not_a_declaration(self):
        # Published before the batch file and ledger, then changed: evidence damage stops
        # registration; only colliding declarations are discarded before publication.
        result, source = self.record()
        rt = self.runtime
        artifact = Path(rt.context.run['task_checkpoints'][0]['artifact'])
        rt.context.run['task_checkpoints'] = []
        rt.context.run['checkpoint_batches'] = []
        (rt.context.directory / 'checkpoints' / 'batches' / 'worker1.json').unlink()
        manifest = json.loads(artifact.read_bytes())
        manifest['checkpoint']['summary'] = 'changed after publication'
        write_json(artifact, manifest)
        with self.assertRaises(HarnessError) as error:
            rt.record_checkpoints('task', 'worker1', result, source)
        assert_stop(self, error.exception, 'evidence', 'runtime_integrity', source={'artifact': str(artifact)})
        self.assertNotIsInstance(error.exception, CheckpointDeclarationError)
        self.assertEqual((rt.context.run['task_checkpoints'], rt.context.run['checkpoint_batches']), ([], []))
        self.assertFalse((rt.context.directory / 'checkpoints' / 'batches' / 'worker1.json').exists())

    def test_ids_equal_after_folding_are_one_id(self):
        item = {'id': 'Build', 'summary': 'computation', 'inputs': [{'path': 'input', 'sha256': sha(b'input bytes')}],
                'evidence': [{'path': 'output', 'sha256': sha(b'raw\x00output\xff\n')}],
                'freshness': 'content', 'max_age_seconds': 0}
        validate_checkpoints([item, dict(item, id='build2')])
        for other in ('Build', 'build', 'BUILD.'):
            with self.subTest(other=other):
                equivalent = dict(item, id=other)
                validate_checkpoints([equivalent])
                with self.assertRaises(HarnessError):
                    validate_checkpoints([item, equivalent])

    def test_source_result_tampering_fails_closed(self):
        _, source = self.record()
        Path(source['artifact']).write_text('{}')
        with self.assertRaises(HarnessError):
            self.runtime.progress_packet({})

    def test_symlink_evidence_and_declared_digest_mismatch_rejected(self):
        rt = self.runtime
        output = rt.context.worktree / 'output'
        output.unlink()
        output.symlink_to(rt.context.worktree / 'input')
        self.record()
        self.assertTrue(self.last_discarded)
        self.assertEqual(rt.context.run['task_checkpoints'], [])
        output.unlink()
        output.write_bytes(b'different')
        self.record('worker2')
        self.assertTrue(self.last_discarded)
        self.assertEqual(rt.context.run['task_checkpoints'], [])

    def test_size_bound_rejects_before_recording(self):
        (self.runtime.context.worktree / 'output').write_bytes(b'x' * (1024 * 1024 + 1))
        self.record()
        self.assertTrue(self.last_discarded)
        self.assertEqual(self.runtime.context.run['task_checkpoints'], [])

    def test_audit_failure_does_not_register_checkpoint_and_recovers(self):
        rt = self.runtime
        with patch.object(rt, 'event', side_effect=HarnessError('audit unavailable')):
            with self.assertRaises(HarnessError):
                self.record()
        self.assertEqual(rt.context.run['task_checkpoints'], [])
        artifact = rt.context.directory / 'checkpoints' / 'worker1' / 'check.json'
        original = artifact.read_bytes()
        # Retrying the same dispatch uses its immutable evidence despite deletion.
        result = {key: value for key, value in json.loads((rt.context.directory / 'dispatches' / 'worker1' / 'returned-result.json').read_bytes()).items()
                  if key not in ('task_id', 'dispatch_id')}
        source_path = rt.context.directory / 'dispatches' / 'worker1' / 'returned-result.json'
        source = {'artifact': str(source_path), 'artifact_digest': sha(source_path.read_bytes())}
        (rt.context.worktree / 'output').unlink()
        rt.record_checkpoints('task', 'worker1', result, source)
        self.assertEqual(len(rt.context.run['task_checkpoints']), 1)
        self.assertEqual(artifact.read_bytes(), original)

    def test_reserved_git_state_is_not_evidence(self):
        rt = self.runtime
        # No file in Git administration may be harvested even with a matching hash.
        result, source = self.record()
        item = result['checkpoints'][0]
        item['evidence'][0]['path'] = '.git/config'
        source_path = rt.context.directory / 'dispatches' / 'worker2' / 'returned-result.json'
        write_json(source_path, {**result, 'task_id': 'task', 'dispatch_id': 'worker2'})
        source = {'artifact': str(source_path), 'artifact_digest': sha(source_path.read_bytes())}
        add_worker_dispatch(rt.context.run, rt.context.directory, 'worker2', 'task')
        discarded = rt.record_checkpoints('task', 'worker2', result, source)
        self.assertIn('reserved or unsafe', discarded[0]['reason'])

    def test_large_valid_batch_retains_full_bound_details(self):
        rt = self.runtime
        long_input = './' * 1700 + 'input'
        long_output = './' * 1700 + 'output'
        checkpoints = [{'id': f'check-{i}', 'summary': 's' * 4000,
                        'inputs': [{'path': long_input, 'sha256': sha(b'input bytes')}] * 8,
                        'evidence': [{'path': long_output, 'sha256': sha(b'raw\x00output\xff\n')}] * 8,
                        'freshness': 'content', 'max_age_seconds': 0} for i in range(16)]
        result = {'status': 'blocked', 'blocker_kind': 'environment', 'blockers': ['offline'],
                  'summary': 'blocked', 'evidence': [], 'proposed_memories': [], 'checkpoints': checkpoints}
        source_path = rt.context.directory / 'dispatches' / 'worker1' / 'returned-result.json'
        write_json(source_path, {**result, 'task_id': 'task', 'dispatch_id': 'worker1'})
        source = {'artifact': str(source_path), 'artifact_digest': sha(source_path.read_bytes())}
        add_worker_dispatch(rt.context.run, rt.context.directory, 'worker1', 'task')
        rt.record_checkpoints('task', 'worker1', result, source)
        packet = rt.progress_packet({}, task_id='task')
        self.assertEqual(len(packet['task_checkpoints']), 16)
        self.assertLessEqual(sum(len(c['summary']) for c in packet['task_checkpoints']), 4000)
        for check in packet['task_checkpoints']:
            self.assertTrue(check['summary_truncated'])
            self.assertTrue(check['file_details_omitted'])
            self.assertEqual(check['input_count'], 8)
            self.assertEqual(check['evidence_count'], 8)
            manifest = json.loads(Path(check['artifact']).read_bytes())
            self.assertEqual(manifest['checkpoint']['summary'], 's' * 4000)
            self.assertEqual(manifest['checkpoint']['inputs'][0]['path'], long_input)
            self.assertEqual(sha(Path(check['artifact']).read_bytes()), check['artifact_digest'])
        (rt.context.worktree / 'input').unlink()
        stale = rt.progress_packet({}, task_id='task')['task_checkpoints']
        self.assertTrue(all(c['status'] == 'stale' and c['changed_input_indices'] == list(range(8)) for c in stale))

    def test_accepted_checkpoint_index_is_retrievable_and_still_checks_integrity(self):
        self.record()
        rt = self.runtime
        rt.context.run['accepted'] = {'task': {}}
        packet = rt.progress_packet({}, task_id='final', kind='final_review')
        self.assertFalse({'task_checkpoints', 'checkpoint_history', 'checkpoint_sources'} & set(packet))
        index = packet['checkpoint_index']
        raw = Path(index['artifact']).read_bytes()
        self.assertEqual(sha(raw), index['artifact_digest'])
        self.assertEqual(json.loads(raw)['checkpoints'], rt.context.run['task_checkpoints'])
        row = json.loads(raw)['checkpoints'][0]
        self.assertEqual(sha(Path(row['artifact']).read_bytes()), row['artifact_digest'])
        manifest = json.loads(Path(row['artifact']).read_bytes())
        Path(manifest['evidence'][0]['artifact']).write_bytes(b'tampered')
        with self.assertRaisesRegex(HarnessError, 'cached evidence changed'):
            rt.progress_packet({}, task_id='final', kind='final_review')

    def test_checkpoint_index_corruption_is_not_overwritten(self):
        self.record()
        rt = self.runtime
        artifact = Path(rt.progress_packet({})['checkpoint_index']['artifact'])
        artifact.write_bytes(b'corrupt')
        with self.assertRaisesRegex(HarnessError, 'checkpoint index changed'):
            rt.progress_packet({})
        self.assertEqual(artifact.read_bytes(), b'corrupt')

    def test_historical_schema_cannot_register_new_checkpoint_evidence(self):
        self.runtime.context.run['schema_version'] = 9
        with self.assertRaises(HarnessError) as caught:
            self.record()
        assert_stop(self, caught.exception, 'evidence', 'runtime_integrity')
        self.assertEqual(self.runtime.context.run['schema_version'], 9)
        self.assertEqual(self.runtime.context.run['task_checkpoints'], [])
        self.assertEqual(self.runtime.context.run['checkpoint_batches'], [])

    def test_bound_source_invalid_work_semantics_rejected(self):
        result, source = self.record()
        self.runtime.context.run['task_checkpoints'] = []
        result['blocker_kind'] = 'none'
        source_path = Path(source['artifact'])
        write_json(source_path, {**result, 'task_id': 'task', 'dispatch_id': 'worker1'})
        source['artifact_digest'] = sha(source_path.read_bytes())
        with self.assertRaises(HarnessError):
            self.runtime.record_checkpoints('task', 'worker1', result, source)

    def test_volatile_ttl_includes_long_worker_runtime(self):
        with patch('harness.progress.time.time', return_value=1000):
            self.record(freshness='volatile', age=60, invoked_at=100)
        with patch('harness.progress.time.time', return_value=1001):
            check = self.runtime.progress_packet({})['task_checkpoints'][0]
        self.assertEqual(json.loads(Path(check['artifact']).read_bytes())['recorded_at'], 1000)
        self.assertEqual(check['freshness_origin'], 100)
        self.assertEqual(check['status'], 'stale')
        self.assertIn('volatile evidence expired', check['reasons'])

    def test_invalid_invocation_times_never_refresh_volatile_evidence(self):
        for index, origin in enumerate((None, True, float('inf'), float('nan'), 1001)):
            with self.subTest(origin=origin), patch('harness.progress.time.time', return_value=1000):
                self.record(dispatch=f'worker{index}', freshness='volatile', age=60, invoked_at=origin)
                check = self.runtime.progress_packet({})['task_checkpoints'][0]
                self.assertIsNone(check['freshness_origin'])
                self.assertEqual(check['status'], 'stale')
                self.assertIn('volatile evidence has no valid source invocation time', check['reasons'])

    def test_legacy_manifest_without_origin_is_stale_and_cannot_extend_ttl(self):
        with patch('harness.progress.time.time', return_value=100):
            self.record(freshness='volatile', age=60)
        row = self.runtime.context.run['task_checkpoints'][0]
        record = json.loads(Path(row['artifact']).read_bytes())
        record.pop('freshness_origin')
        self.runtime.context.run['checkpoint_batches'] = []
        write_json(Path(row['artifact']), record)
        row['artifact_digest'] = sha(Path(row['artifact']).read_bytes())
        with patch('harness.progress.time.time', return_value=101):
            self.assertEqual(self.runtime.progress_packet({})['task_checkpoints'][0]['status'], 'stale')

    def test_freshness_origin_stays_bound_to_original_dispatch(self):
        with patch('harness.progress.time.time', return_value=100):
            self.record(freshness='volatile', age=60)
        self.runtime.context.run['dispatches'][0]['invoked_at'] = 101
        with self.assertRaisesRegex(HarnessError, 'freshness origin'):
            self.runtime.progress_packet({})
