"""Offline dispatch preparation/recovery exercises; no provider integration."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

from harness.commands import command_id
from harness.context import ContextCapacityError
from harness.packets import PacketBuilder
from harness.util import HarnessError, read_json
from test_harness import assert_stop, RepoCase, ROOT, walk_exit
from test_runtime_changes import READ_ONLY, ScriptedBackend, revised, trigger_kind, update


class ContextProjectionLifecycleTests(RepoCase):
    def test_decide_overflow_keeps_budgets_and_the_derived_decision_after_more_context(self):
        def change(backend, kwargs, packet, result):
            if kwargs['role'] == 'worker' and sum(c['role'] == 'worker' for c in backend.calls) == 1:
                result.update(status='blocked', blocker_kind='task', blockers=['Clarify implementation'],
                              summary='Retain this candidate and add a prerequisite check')
            elif trigger_kind(kwargs, packet) == 'task' and packet['trigger']['feedback']:
                revised(result, packet, 'Clarify implementation',
                    updates=[update(packet['original_tasks'][0], commands=[READ_ONLY])])
        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        original = PacketBuilder.role_input
        before = []
        requests = []
        def oversized(builder, **kwargs):
            contract, required = original(builder, **kwargs)
            if kwargs['kind'] == 'decide':
                required['packet']['overflow_fixture'] = 'x' * 110000
                before.append({key: deepcopy(builder.context.run.get(key)) for key in
                    ('attempts', 'agent_dispatches', 'dispatches', 'feedback')})
                requests.append(deepcopy(kwargs['packet']['trigger']))
            return contract, required
        with patch.object(PacketBuilder, 'role_input', oversized):
            with self.assertRaises(ContextCapacityError) as caught:
                engine.start('Implement greeting', read_json(ROOT / 'examples/plan.json'))
            state = read_json(engine.directory / 'state.json')
            for key, value in before[-1].items():
                self.assertEqual(state.get(key), value, key)
            # The report is written before the error; the error carries the same report.
            reports = [path for path in (engine.directory / 'dispatches').glob('*/context-report.json')
                       if read_json(path)['kind'] == 'decide']
            self.assertEqual(len(reports), 1)
            report = read_json(reports[0])
            self.assertEqual(report['required_chars'], caught.exception.report['required_chars'])
            self.assertEqual(report['kind'], 'decide')
            self.assertGreater(report['required_chars'], report['budget_chars'])
            self.assertFalse(any(c['kind'] == 'decide' for c in backend.calls))
            self.assertEqual(state['stop']['source']['artifact'], str(reports[0]))
            # Row context-dispatch: the listed --limit resumes with the measured capacity.
            result = walk_exit(self, engine.directory, ('budget', 'context_capacity'), backend=backend,
                               expect_status='completed')
        # The same decision is derived again: the next model call is the decide, not the worker.
        self.assertEqual(requests[0]['feedback'], requests[1]['feedback'])
        self.assertEqual([c['kind'] for c in backend.calls[:3]], ['implement', 'decide', 'implement'])
        self.assertEqual(sum(c['kind'] == 'decide' for c in backend.calls), 1)
        self.assertEqual(sum(result['attempts'].values()), 2)

    def test_new_command_index_tamper_blocks_worker_registration(self):
        grant = {'cwd': '.', 'argv': ['python3', '-c', '#' + 'x' * 9000]}
        self.config.data['permissions']['worker_commands'] = [grant]
        plan = read_json(ROOT / 'examples/plan.json')
        backend = ScriptedBackend()
        engine = self.engine(backend)
        packets = engine.services.packets
        assemble = packets.role_input
        original = {}

        def tamper_index(**kwargs):
            contract, required = assemble(**kwargs)
            if kwargs['role'] == 'worker':
                packet = required['packet']
                digest = packet['exact_command_catalog']['input_index']
                path = Path(packet['input_evidence_indexes'][digest]['artifact'])
                original[path] = path.read_bytes()
                path.write_bytes(b'{}')
            return contract, required

        with patch.object(packets, 'role_input', tamper_index), self.assertRaises(HarnessError) as caught:
            engine.start('Implement greeting', plan)
        self.assertEqual((caught.exception.stop['kind'], caught.exception.stop['reason']),
                         ('evidence', 'runtime_integrity'))
        saved = read_json(engine.directory / 'state.json')
        self.assertEqual(saved['dispatches'], [])
        self.assertEqual(saved['agent_dispatches'], 0)
        self.assertEqual(backend.calls, [])
        job, = (engine.directory / 'dispatches').iterdir()
        self.assertEqual({path.name for path in job.iterdir()}, {'context-report.json'})

        path, = original
        path.write_bytes(original[path])
        completed = self.engine(backend).resume(saved['id'])
        self.assertEqual(completed['status'], 'completed')
        worker, = [entry for entry in completed['dispatches'] if entry['role'] == 'worker']
        self.assertIs(worker['invoked'], True)

    def test_saved_command_index_tamper_blocks_recovery_before_any_model_call(self):
        grant = {'cwd': '.', 'argv': ['python3', '-c', '#' + 'x' * 9000]}
        self.config.data['permissions']['worker_commands'] = [grant]
        plan = read_json(ROOT / 'examples/plan.json')
        second = deepcopy(plan['tasks'][0])
        second.update(id='second', title='Second greeting', depends_on=['greet'])
        plan['tasks'].append(second)
        backend = ScriptedBackend()
        engine = self.engine(backend)
        result = engine.start('Implement greeting', plan, step=True)
        self.assertEqual(result['status'], 'paused')
        saved = read_json(engine.directory / 'state.json')
        (entry,) = [row for row in saved['dispatches']
                    if row['role'] == 'worker' and row['task_id'] == 'greet']
        (worker_packet,) = [call['packet'] for call in backend.calls
                            if call['role'] == 'worker' and call['task_id'] == 'greet']
        identity = command_id(grant)
        self.assertEqual(worker_packet['tool_constraints']['worker_commands'],
                         [{'exact_command_ref': identity}])
        catalog_ref = worker_packet['exact_command_catalog']
        (ref,) = [ref for ref in entry['input_evidence']
                  if ref['artifact_digest'] == catalog_ref['input_index']]
        path = Path(ref['artifact'])
        original = path.read_bytes()
        self.assertEqual(hashlib.sha256(original).hexdigest(), ref['artifact_digest'])
        records = json.loads(original)['records']
        self.assertEqual(len(records), ref['count'])
        self.assertEqual(len(records), catalog_ref['count'])
        self.assertEqual([record['command'] for record in records if record['id'] == identity], [grant])

        tampered = b'{}'
        path.write_bytes(tampered)
        count = len(backend.calls)
        try:
            with self.assertRaises(HarnessError) as caught:
                self.engine(backend).resume(engine.run['id'])
            assert_stop(self, caught.exception, "evidence", "runtime_integrity")
            self.assertEqual(len(backend.calls), count)
            self.assertEqual(path.read_bytes(), tampered)
        finally:
            path.write_bytes(original)
