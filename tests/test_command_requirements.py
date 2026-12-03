"""Offline lifecycle coverage for declared exact command prerequisites."""
import copy
import json
from pathlib import Path
from unittest.mock import patch

from harness import stops
from harness.adapters import CLIBackend, DemoBackend
from harness.contracts import REVIEW, WORK, envelope, output_constraints, validate_plan, validate_revision
from harness.cli import status_summary
from harness.runtime import Runtime
from harness.requirements import missing_commands
from harness.util import HarnessError, read_json
import harness.worker_receipts as worker_receipts_module
from test_harness import ROOT, RepoCase, assert_stop, walk_exit, approve_first_plan
from test_runtime_changes import ScriptedBackend, revised, trigger_kind, update


class CommandRequirementsTests(RepoCase):
    command = {'cwd': '.', 'argv': ['required-tool', 'run', '--exact']}

    def plan(self, commands=None):
        plan = read_json(ROOT / 'examples' / 'plan.json')
        if commands is not None:
            plan['tasks'][0]['required_commands'] = copy.deepcopy(commands)
        return plan

    def saved(self, engine):
        return read_json(engine.directory / 'state.json')

    def test_invalid_supplied_commands_fail_before_run_or_model(self):
        backend = ScriptedBackend()
        invalid = [None, 'tool', ['tool'], [['tool']]] + [[{'cwd': '.', 'argv': argv}] for argv in (
            [], [''], ['  '], [True], ['tool', None], ['tool', 'a\0b'])]
        invalid.extend([[self.command, self.command], [{'cwd': '.', 'argv': ['tool', str(i)]} for i in range(33)]])
        for commands in invalid:
            plan = self.plan()
            plan['tasks'][0]['required_commands'] = commands
            with self.subTest(commands=commands), self.assertRaises(HarnessError):
                self.engine(backend).start('Implement greet', plan)
        self.assertEqual(backend.calls, [])
        self.assertFalse((self.repo / '.harness' / 'runs').exists())

    def test_exact_arguments_and_only_explicit_execution_grants_satisfy(self):
        exact = {'cwd': '.', 'argv': ['tool', '*', 'line\nbreak', '', ' spaced ']}
        task = self.plan([exact])['tasks'][0]
        validate_plan({'tasks': [task]})
        config = copy.deepcopy(self.config.data)
        config['verification']['setup_commands'] = [exact]
        config['permissions']['worker_commands'] = [{'cwd': '.', 'argv': ['tool']},
                                                    {'cwd': '.', 'argv': ['tool', '*', 'line\nbreak', '', 'spaced']}]
        self.assertEqual(missing_commands([task], {}, config), {'greet': [exact]})
        config['permissions']['worker_commands'].append(exact)
        self.assertEqual(missing_commands([task], {}, config), {})
        config['permissions']['worker_commands'] = []
        config['verification']['commands'].append(exact)
        self.assertEqual(missing_commands([task], {}, config), {})

    def test_blocked_resumes_spend_no_budgets_and_append_grant_recovers(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as error:
            engine.start('Implement greet', self.plan([self.command]))
        assert_stop(self, error.exception, 'missing_commands', 'all_ready_tasks',
                    data={'config_key': 'permissions.worker_commands', 'missing': {'greet': [self.command]}})
        self.assertIn(f"resume {engine.run['id']}", stops.project(stops.of(error.exception), engine.run['id'])['exits'])
        before = self.saved(engine)
        for _ in range(2):
            with self.assertRaises(HarnessError):
                self.engine(backend).resume(engine.run['id'])
            saved = self.saved(engine)
            for key in ('attempts', 'agent_dispatches'):
                self.assertEqual(saved[key], before[key])
        self.assertEqual(backend.calls, [])
        self.assertEqual(self.config.data['permissions']['worker_commands'], [])
        self.config.data['permissions']['worker_commands'].append(self.command)
        result = walk_exit(self, engine.directory, ('missing_commands', 'all_ready_tasks'), backend=backend,
                           expect_status='completed')
        self.assertEqual(result['attempts'], {'greet': 1})
        self.assertEqual(result['command_requirements']['missing'], {})

    def test_plan_approval_does_not_grant_commands(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        result = engine.start('Implement greet', self.plan([self.command]), pause_after_plan=True)
        self.assertEqual(result['status'], 'awaiting_approval')
        with self.assertRaises(HarnessError):
            approve_first_plan(self.engine(backend), engine.run['id'])
        self.assertTrue(self.saved(engine)['plan_approvals'])
        self.assertEqual(backend.calls, [])
        self.assertEqual(self.config.data['permissions']['worker_commands'], [])

    def test_appending_grant_refreshes_status_while_plan_still_awaits_approval(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        result = engine.start('Implement greet', self.plan([self.command]), pause_after_plan=True)
        self.assertEqual(result['stop']['data']['missing_commands'], {'greet': [self.command]})
        self.config.data['permissions']['worker_commands'].append(self.command)
        again = self.engine(backend).resume(result['id'])  # the plan still waits; status is refreshed
        self.assertEqual(again['status'], 'awaiting_approval')
        saved = self.saved(engine)
        self.assertFalse(saved['plan_approvals'])
        self.assertEqual(saved['stop']['data']['missing_commands'], {})
        self.assertEqual(backend.calls, [])

    def test_model_plan_is_saved_without_replanning_to_avoid_missing_grant(self):
        def declare(backend, kwargs, packet, result):
            if trigger_kind(kwargs, packet) == 'plan':
                result['new_tasks'][0]['required_commands'] = [self.command]
        backend = ScriptedBackend(declare)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start('Implement greet')
        with self.assertRaises(HarnessError):
            self.engine(backend).resume(engine.run['id'])
        self.assertEqual([call['kind'] for call in backend.calls], ['decide'])
        self.assertEqual(sum(self.saved(engine)['attempts'].values()), 0)
        self.config.data['permissions']['worker_commands'].append(self.command)
        result = self.engine(backend).resume(engine.run['id'])
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(sum(call['kind'] == 'decide' for call in backend.calls), 1)
        self.assertEqual(result['original_tasks'][0]['required_commands'], [self.command])

    def command_repair_cases(self):
        yield 'duplicate', [self.command, self.command], [self.command]
        commands = [{'cwd': '.', 'argv': ['required-tool', 'run', str(i)]} for i in range(33)]
        yield 'too_many', commands, commands[:32]

    def assert_command_redo(self, result, backend):
        """The invalid declaration is kept as evidence and redone once automatically."""
        self.assertEqual(result['status'], 'completed')
        first, second = [d for d in result['dispatches'] if d.get('kind') == 'decide'][:2]
        self.assertEqual((first['status'], second['status']), ('invalid', 'completed'))
        self.assertEqual(second['retry_of'], first['id'])
        self.assertTrue(Path(first['invalid_output']['artifact']).is_file())
        calls = [call for call in backend.calls if call['kind'] == 'decide']
        self.assertNotIn('previous_invalid', calls[0]['packet'])
        self.assertEqual(calls[1]['packet']['previous_invalid']['dispatch_id'], first['id'])

    def test_invalid_model_commands_are_redone_once(self):
        for mode, invalid, corrected in self.command_repair_cases():
            with self.subTest(mode=mode):
                self.config.data['permissions']['worker_commands'] = copy.deepcopy(corrected)
                def declare(backend, kwargs, packet, result):
                    if trigger_kind(kwargs, packet) == 'plan':
                        commands = corrected if 'previous_invalid' in packet else invalid
                        result['new_tasks'][0]['required_commands'] = copy.deepcopy(commands)

                backend = ScriptedBackend(declare)
                result = self.engine(backend).start('Implement greet')
                self.assert_command_redo(result, backend)
                self.assertEqual(result['original_tasks'][0]['required_commands'], corrected)
                self.assertEqual(result['tasks'], result['original_tasks'])
                self.assertEqual(result['attempts'], {'greet': 1})
                self.assertEqual(result['agent_dispatches'], 5)

    def test_invalid_new_task_commands_are_redone_once(self):
        for mode, invalid, corrected in self.command_repair_cases():
            for long_reason in (False, True):
                with self.subTest(mode=mode, long_reason=long_reason):
                    self.config.data['permissions']['worker_commands'] = copy.deepcopy(corrected)
                    plan = self.plan()
                    def declare(backend, kwargs, packet, result):
                        if kwargs['role'] == 'worker' and sum(call['role'] == 'worker' for call in backend.calls) == 1:
                            result.update(status='blocked', blocker_kind='task', blockers=['Need prerequisite'])
                        if trigger_kind(kwargs, packet) == 'task' and packet['trigger']['feedback']:
                            repairing = 'previous_invalid' in packet
                            commands = corrected if repairing else invalid
                            original = copy.deepcopy(plan['tasks'][0])
                            revised(result, packet, 'x' * 4001 if long_reason and not repairing else 'Prepare prerequisite',
                                    new_tasks=[{**original, 'id': 'prep', 'required_commands': copy.deepcopy(commands)}],
                                    updates=[update(original, deps=['prep'])], selected='prep')

                    backend = ScriptedBackend(declare)
                    result = self.engine(backend).start('Implement greet', plan)
                    self.assert_command_redo(result, backend)
                    self.assertEqual(result['original_tasks'], plan['tasks'])
                    self.assertEqual(result['tasks'][1]['required_commands'], corrected)
                    self.assertEqual(list(result['accepted']), ['prep', 'greet'])
                    self.assertEqual(result['attempts'], {'greet': 2, 'prep': 1})
                    self.assertEqual(sum(result['attempts'].values()), 3)
                    self.assertEqual(len(result['plan_history']), 2)
                    # The blocker needs one decide (invalid, then redone); the greet retry one more.
                    self.assertEqual(sum(call['kind'] == 'decide' for call in backend.calls), 3)
                    self.assertEqual(result['agent_dispatches'], 9)

    @staticmethod
    def failed_worker_inputs():
        """Worker input publication fails: a local preparation failure before any budget."""
        original = worker_receipts_module.write_json

        def failing(path, value):
            if path.name == 'packet.json':
                raise OSError(28, 'No space left on device')
            return original(path, value)
        return patch.object(worker_receipts_module, 'write_json', failing)

    def test_selected_directive_survives_worker_preparation_failure(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        self.config.data['permissions']['worker_commands'].append(self.command)
        plan = self.plan([self.command])
        plan['tasks'].append({**copy.deepcopy(plan['tasks'][0]), 'id': 'other'})

        with self.failed_worker_inputs(), self.assertRaises(HarnessError) as caught:
            engine.start('Implement greet', plan)
        assert_stop(self, caught.exception, "runtime_failure", "io", data={"error_type": "OSError"})
        saved = self.saved(engine)
        directive = saved['pending_directive']['directive']
        self.assertEqual(saved['current_task'], directive['selected_task'])
        self.assertEqual(sum(saved['attempts'].values()), 0)
        self.assertEqual(saved['agent_dispatches'], 1)
        self.assertEqual([call['kind'] for call in backend.calls], ['decide'])
        result = self.engine(backend).resume(saved['id'], step=True)
        self.assertEqual(set(result['accepted']), {directive['selected_task']})
        self.assertNotIn('pending_directive', result)
        self.assertEqual(sum(call['kind'] == 'decide' for call in backend.calls), 1)
        worker = next(call for call in backend.calls if call['role'] == 'worker')
        self.assertEqual(worker['packet']['instruction'], directive['instruction'])

    def test_independent_ready_work_can_be_accepted(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        plan = self.plan([self.command])
        other = copy.deepcopy(plan['tasks'][0])
        other.update(id='other', required_commands=[])
        plan['tasks'].append(other)
        result = engine.start('Implement greet', plan, step=True)
        self.assertEqual(result['status'], 'paused')
        self.assertEqual(set(result['accepted']), {'other'})
        self.assertEqual([c['task_id'] for c in backend.calls if c['role'] == 'worker'], ['other'])
        with self.assertRaises(HarnessError):
            self.engine(backend).resume(engine.run['id'])
        self.assertEqual(self.saved(engine)['attempts'], {'other': 1})

    def test_pending_preparation_rechecks_without_consuming_attempt(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        self.config.data['permissions']['worker_commands'].append(self.command)
        with self.failed_worker_inputs():
            with self.assertRaises(HarnessError) as caught:
                engine.start('Implement greet', self.plan([self.command]))
            assert_stop(self, caught.exception, "runtime_failure", "io", data={"error_type": "OSError"})
        self.assertEqual(backend.calls, [])
        before = self.saved(engine)
        self.assertEqual((before['attempts'], before['agent_dispatches']), ({}, 0))
        # Exercise the last dispatch gate directly: persisted diagnostics cannot
        # authorize a worker if its current execution grants are absent.
        self.config.data['permissions']['worker_commands'] = []
        with self.assertRaises(HarnessError):
            engine.services.dispatch.dispatch_once('worker', 'implement', 'greet', WORK, {}, task=engine.run['tasks'][0])
        for key in ('attempts', 'agent_dispatches'):
            self.assertEqual(engine.run[key], before[key])
        self.assertEqual(backend.calls, [])

    def test_requirements_immutable_for_existing_tasks(self):
        # Existing requirements only grow: removing, replacing or reordering is refused, appending is allowed.
        second, additional = {'cwd': '.', 'argv': ['second']}, {'cwd': '.', 'argv': ['additional']}
        old = self.plan([self.command, second])['tasks']
        for changed in ([], [{'cwd': '.', 'argv': ['different']}], [second, self.command], [self.command],
                        [additional, self.command, second]):
            proposed = copy.deepcopy(old)
            proposed[0]['required_commands'] = changed
            with self.subTest(changed=changed), self.assertRaisesRegex(HarnessError, 'required_commands'):
                validate_revision(old, proposed, [])
        proposed = copy.deepcopy(old)
        proposed[0]['required_commands'] = [self.command, second, additional]
        self.assertEqual(validate_revision(old, proposed, []), proposed)

    def test_legacy_plan_stays_unchanged_and_new_task_can_declare(self):
        old = self.plan()['tasks']
        original = copy.deepcopy(old)
        new = copy.deepcopy(old[0])
        new.update(id='new', required_commands=[self.command])
        validate_revision(old, old + [new], [])
        self.assertEqual(old, original)
        self.assertNotIn('required_commands', old[0])


class WireSchemaBackend(CLIBackend):
    """Builds each real provider command, then answers like the demo backend."""
    def __init__(self, config, state):
        super().__init__(config, state)
        self.wire = []

    def invoke(self, **kwargs):
        self.command(kwargs['role'], kwargs['model'], kwargs['cwd'], kwargs['job'],
                     kwargs['schema'], kwargs['run_path'])
        self.wire.append((kwargs['role'], kwargs['kind'], kwargs['model']['cli'],
                          read_json(kwargs['job'] / 'provider-schema.json')))
        return DemoBackend().invoke(**kwargs)


class ProviderWireSchemaTests(RepoCase):
    def objects(self, schema):
        if 'properties' in schema:
            yield schema
            for value in schema['properties'].values():
                yield from self.objects(value)
        if 'items' in schema:
            yield from self.objects(schema['items'])

    def test_codex_outputs_require_every_key_while_local_plan_field_stays_optional(self):
        backend = WireSchemaBackend(self.config, self.repo / '.harness')
        engine = Runtime(self.config, self.repo, backend=backend)
        self.assertEqual(engine.start('Implement greet')['status'], 'completed')
        codex = [(kind, schema) for role, kind, cli, schema in backend.wire if cli == 'codex']
        self.assertIn('decide', [kind for kind, _ in codex])
        self.assertIn('final_review', [kind for kind, _ in codex])
        for kind, schema in codex:
            for node in self.objects(schema):
                with self.subTest(kind=kind, keys=sorted(node['properties'])):
                    self.assertEqual(sorted(node['required']), sorted(node['properties']))
        plan = next(schema for kind, schema in codex if kind == 'decide')
        task = plan['properties']['new_tasks']['items']
        self.assertIn('required_commands', task['required'])
        self.assertEqual(task['properties']['acceptance']['minItems'], 1)
        self.assertNotIn('minLength', task['properties']['acceptance']['items'])
        # The demo plan omits the field; local validation still accepts it.
        self.assertNotIn('required_commands', engine.run['original_tasks'][0])
        worker = [schema for role, _, cli, schema in backend.wire if role == 'worker']
        self.assertTrue(worker)
        self.assertNotIn('checkpoints', worker[0]['required'])
        checkpoints = worker[0]['properties']['checkpoints']['items']['properties']
        self.assertEqual(checkpoints['max_age_seconds'], {'type': 'integer', 'minimum': 0, 'maximum': 86400})
        self.assertNotIn('minItems', checkpoints['evidence'])

    def test_command_projects_only_the_selected_clis_verified_bounds(self):
        backend = CLIBackend(self.config, self.repo / '.harness')
        schema = envelope(REVIEW, 'task', 'dispatch')
        original = copy.deepcopy(schema)
        constraints = output_constraints(schema)
        def wire_for(cli):
            job = self.repo / '.harness' / cli
            job.mkdir(parents=True, exist_ok=True)
            model = {'cli': cli, 'model': 'fixture-model', 'effort': 'low'}
            argv = backend.command('reviewer', model, self.repo, job, schema, job / 'state.json')
            wire = read_json(job / 'provider-schema.json')
            if cli == 'codex':
                self.assertEqual(Path(argv[argv.index('--output-schema') + 1]), job / 'provider-schema.json')
            else:
                self.assertEqual(json.loads(argv[argv.index('--json-schema') + 1]), wire)
            return wire['properties']

        for cli in ('codex', 'claude'):
            with self.subTest(cli=cli):
                wire = wire_for(cli)
                findings = wire['findings']
                finding = findings['items']['properties']
                quote = finding['basis']['properties']['quote']
                self.assertEqual(findings['maxItems'], 30)
                self.assertEqual(quote, {'type': 'string', 'maxLength': 300})
                self.assertNotIn('minLength', finding['message'])
                if cli == 'claude':
                    self.assertNotIn('pattern', finding['id'])
                    self.assertIs(wire['approved_memory_keys']['uniqueItems'], True)
                else:
                    self.assertEqual(finding['id']['pattern'],
                                     schema['properties']['findings']['items']['properties']['id']['pattern'])
                    self.assertNotIn('uniqueItems', wire['approved_memory_keys'])
        self.assertEqual(schema, original)
        self.assertEqual(output_constraints(schema), constraints)
