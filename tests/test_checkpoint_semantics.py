"""Optional checkpoint semantics preserve worker outcomes and acceptance gates.

All agent responses are simulated; Git, verification and recovery are real.
"""
import copy
import json
from pathlib import Path

from harness.budgets import work_attempts
from harness.util import HarnessError, read_json, write_json
from test_checkpoint_lifecycle import digest
from test_harness import ROOT, RepoCase, assert_stop
from test_runtime_changes import ScriptedBackend


class CheckpointSemanticsTests(RepoCase):
    variants = ('empty_inputs', 'content_ttl', 'duplicate_ids', 'folded_ids')
    whole_batch = ('duplicate_ids', 'folded_ids')

    def backend(self, variant, blocker=None, *, always=False):
        def change(backend, kwargs, packet, result):
            if kwargs['role'] != 'worker':
                return
            count = sum(c['role'] == 'worker' for c in backend.calls)
            if count != 1 and not always:
                return
            ref = {'path': 'hello.py', 'sha256': digest(kwargs['cwd'] / 'hello.py')}
            good = {'id': 'valid', 'summary': 'Observed candidate', 'inputs': [ref],
                    'evidence': [ref.copy()], 'freshness': 'content', 'max_age_seconds': 0}
            bad = copy.deepcopy(good)
            bad['id'] = 'invalid'
            if variant == 'empty_inputs':
                bad['inputs'] = []
            elif variant == 'content_ttl':
                bad['max_age_seconds'] = 1
            elif variant == 'duplicate_ids':
                bad['id'] = good['id']
            elif variant == 'folded_ids':
                bad['id'] = good['id'].upper()
            elif variant == 'over_limit':
                result['checkpoints'] = [dict(good, id=f'item_{i}') for i in range(17)]
            else:
                raise AssertionError(variant)
            if variant != 'over_limit':
                result['checkpoints'] = [bad, good]
            if blocker:
                result.update(status='blocked', blocker_kind=blocker, blockers=['Wait for prerequisite'])
        return ScriptedBackend(change)

    def start(self, backend):
        engine = self.engine(backend)
        engine.start('Implement greet', read_json(ROOT / 'examples' / 'plan.json'))
        return engine

    def assert_discard(self, engine, variant):
        run = engine.run
        self.assertEqual([r['checkpoint_id'] for r in run.get('task_checkpoints', [])],
                         [] if variant in self.whole_batch else ['valid'])
        worker = next(d for d in run['dispatches'] if d['role'] == 'worker')
        self.assertEqual(worker['status'], 'completed')
        original = read_json(engine.directory / 'dispatches' / worker['id'] / 'returned-result.json')
        self.assertEqual(len(original['checkpoints']), 2)
        self.assertNotIn('worker_recovery', run)
        events = [json.loads(line) for line in (engine.directory / 'events.jsonl').read_text().splitlines()]
        self.assertTrue(any(e.get('event') == 'checkpoints_discarded' for e in events))
        if variant not in self.whole_batch:
            batch = run['checkpoint_batches'][0]
            resolution = read_json(Path(batch['artifact']))
            self.assertEqual([d['index'] for d in resolution['discarded']], [0])

    def assert_accepted(self, engine, backend):
        self.assertEqual(engine.run['status'], 'completed')
        self.assertEqual(set(engine.run['accepted']), {'greet'})
        for target in ('greet', 'final'):
            self.assertTrue(any(d['role'] == 'verification' and d['task_id'] == target
                                for d in engine.run['dispatches']))
        self.assertEqual([c['kind'] for c in backend.calls if c['role'] == 'reviewer'],
                         ['review', 'final_review'])

    def test_completed_discards_only_optional_evidence_and_still_verifies_reviews(self):
        for variant in self.variants:
            with self.subTest(variant=variant):
                backend = self.backend(variant)
                engine = self.start(backend)
                self.assert_discard(engine, variant)
                self.assert_accepted(engine, backend)
                self.assertEqual(engine.run['attempts'], {'greet': 1})
                self.assertEqual(sum(c['role'] == 'worker' for c in backend.calls), 1)

    def test_operator_semantic_errors_preserve_gate_and_budget_exemption(self):
        self.config.data['runtime']['max_attempts'] = 1
        for variant in self.variants:
            with self.subTest(variant=variant):
                backend = self.backend(variant, 'operator')
                engine = self.engine(backend)
                with self.assertRaises(HarnessError):
                    engine.start('Implement greet', read_json(ROOT / 'examples' / 'plan.json'))
                self.assert_discard(engine, variant)
                self.assertEqual(engine.run['feedback']['worker']['blocker_kind'], 'operator')
                self.assertEqual(engine.run['feedback']['worker']['blockers'], ['Wait for prerequisite'])
                self.assertEqual(work_attempts(engine.run), {'greet': 0})
                self.assertEqual(len(engine.run['decision_requests']), 1)
                self.assertEqual(engine.run['accepted'], {})
                with self.assertRaises(HarnessError) as caught:
                    self.engine(backend).resume(engine.run['id'])
                assert_stop(self, caught.exception, 'operator_decision', 'answer_required',
                            source={'task_id': 'greet', 'request_id': engine.run['decision_requests'][0]['id']})
                self.assertEqual(len(backend.calls), 1)
                self.assertFalse(any(d['role'] == 'verification' for d in engine.run['dispatches']))
                self.assertEqual(work_attempts(read_json(engine.directory / 'state.json')), {'greet': 0})

    def test_environment_semantic_errors_preserve_feedback_update_and_resume(self):
        self.config.data['runtime']['max_attempts'] = 1
        for variant in self.variants:
            with self.subTest(variant=variant):
                backend = self.backend(variant, 'environment')
                engine = self.engine(backend)
                with self.assertRaises(HarnessError) as caught:
                    engine.start('Implement greet', read_json(ROOT / 'examples' / 'plan.json'))
                assert_stop(self, caught.exception, 'environment', 'worker_blocked', source={'task_id': 'greet'})
                self.assert_discard(engine, variant)
                before = read_json(engine.directory / 'state.json')
                self.assertEqual(before['feedback']['worker']['blocker_kind'], 'environment')
                self.assertEqual(before['feedback']['worker']['blockers'], ['Wait for prerequisite'])
                self.assertIn('checkpoints_discarded', before['feedback'])
                self.assertEqual(work_attempts(before), {'greet': 0})
                worker = next(d for d in before['dispatches'] if d['role'] == 'worker')
                update = self.repo / 'environment-update.json'
                write_json(update, {'schema_version': 1, 'task_id': 'greet',
                                    'blocker_dispatch_id': worker['id'], 'summary': 'Prerequisite restored'})
                resumed = self.engine(backend)
                result = resumed.resume(before['id'], environment_update=update)
                self.assert_accepted(resumed, backend)
                self.assertEqual(result['attempts'], {'greet': 2})
                self.assertEqual(work_attempts(result), {'greet': 1})
                self.assertEqual(len(result['environment_updates']), 1)
                workers = [d for d in result['dispatches'] if d['role'] == 'worker']
                self.assertNotEqual(workers[0]['id'], workers[1]['id'])
                self.assertTrue(all((c['packet']['trigger']['feedback'] if c['role'] == 'commander'
                                     else c['packet']['feedback'])['checkpoints_discarded'] ==
                                    before['feedback']['checkpoints_discarded']
                                    for c in backend.calls[1:] if c['role'] in ('worker', 'commander')))

    def test_over_limit_completed_discards_checkpoints_without_another_attempt(self):
        backend = self.backend('over_limit')
        engine = self.start(backend)
        self.assert_accepted(engine, backend)
        self.assertEqual(sum(c['role'] == 'worker' for c in backend.calls), 1)
        self.assertEqual(engine.run['attempts'], {'greet': 1})
        self.assertFalse(engine.run.get('task_checkpoints'))
        events = [json.loads(line) for line in (engine.directory / 'events.jsonl').read_text().splitlines()]
        self.assertTrue(any(e.get('event') == 'checkpoints_discarded' for e in events))

    def test_over_limit_blocked_keeps_blocker_and_exemption(self):
        for blocker in ('operator', 'environment'):
            with self.subTest(blocker=blocker):
                backend = self.backend('over_limit', blocker)
                engine = self.engine(backend)
                with self.assertRaises(HarnessError):
                    engine.start('Implement greet', read_json(ROOT / 'examples' / 'plan.json'))
                self.assertEqual(engine.run['feedback']['worker']['blocker_kind'], blocker)
                self.assertEqual(engine.run['feedback']['worker']['blockers'], ['Wait for prerequisite'])
                self.assertEqual(work_attempts(engine.run), {'greet': 0})
                worker = next(d for d in engine.run['dispatches'] if d['role'] == 'worker')
                self.assertIn('attempt_exemption', worker)
                self.assertFalse(engine.run.get('task_checkpoints'))
                self.assertEqual(len(backend.calls), 1)
                self.assertEqual(engine.run['accepted'], {})
                self.assertFalse(any(d['role'] == 'verification' for d in engine.run['dispatches']))
                if blocker == 'operator':
                    self.assertEqual(len(engine.run['decision_requests']), 1)
                    with self.assertRaises(HarnessError) as caught:
                        self.engine(backend).resume(engine.run['id'])
                    assert_stop(self, caught.exception, 'operator_decision', 'answer_required',
                                source={'task_id': 'greet', 'request_id': engine.run['decision_requests'][0]['id']})
                    self.assertEqual(len(backend.calls), 1)
