"""Task constraints (design 3): immutable records, the ledger rows that reference them, their load checks,
and the constrain command that registers them at a stop.

Every model is simulated offline. The record and delivery cases call registration directly under the
run lock, the way the constrain command calls it after its gates; the command cases go through
``Runtime.constrain`` or the real CLI parser in this process.
"""
import contextlib
import copy
import hashlib
import io
import itertools
import json
import shutil
import signal
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from harness import cli, dashboard, stops, task_constraints
from harness.cli import status_summary
from harness.planning import DECIDE_KEY, Planner
from harness.recovery import snapshot_digest
from harness.run_lifecycle import RunLifecycle
from harness.runtime import Runtime
from harness.scheduler import Scheduler, Step
from harness.task_lifecycle import TaskLifecycle
from harness.util import HarnessError, ensure_dispatches_exited, read_json, strict_json_loads, write_json
from git_isolation import fixture_git
from test_dashboard import http_request
from test_decide import DecideCase, Script, ask, implement, reject_first, revise, task as plan_task
from test_harness import (
    ROOT, RepoCase, cli_notice, interrupt_started_agent,
    approve_first_plan, published_and_paused,
)
from test_ledger_references import tamper
from test_runtime_changes import ScriptedBackend, decided, finding, revised, set_review, update
from test_scope_boundary import HeldCase, blocked_then, implement_after_rejection, rejection, request_of
from test_state_files import held_lock
# By module: a TestCase imported by name would be collected again here.
import test_direct_worker_cancellation as direct_cancellation
import test_no_dispatch as no_dispatch
import test_review_batches as review_batches

REFERENCES = ('artifact', 'artifact_digest')


class ConstrainTripwireTests(unittest.TestCase):
    def test_an_unclassified_stop_from_direct_constrain_fails_its_test(self):
        runtime = Runtime.__new__(Runtime)
        runtime.services = SimpleNamespace(lifecycle=RunLifecycle.__new__(RunLifecycle))

        class CallsConstrain(unittest.TestCase):
            def runTest(inner):
                with inner.assertRaises(HarnessError):
                    runtime.constrain("run_fixture", {"task_id": "t", "summary": "Keep the contract"})

        # Use a real untyped exception from runtime code so the tripwire enforces it.
        result = unittest.TestResult()
        with patch.object(runtime.services.lifecycle, "constrain", lambda *_: stops.validate({})):
            CallsConstrain().run(result)
        self.assertEqual(result.testsRun, 1)
        self.assertEqual(result.errors, [])
        (_, failure), = result.failures
        self.assertIn("stop tripwire", failure)
        self.assertIn("untyped_harness_error", failure)


def two_tasks(second='other'):
    plan = read_json(ROOT / 'examples' / 'plan.json')
    other = copy.deepcopy(plan['tasks'][0])
    other.update(id=second, title='Other', description='Another independent task', allowed_paths=['other.py'])
    plan['tasks'].append(other)
    return plan


class TaskConstraintRecordTests(RepoCase):
    def setUp(self):
        super().setUp()
        self.backend = ScriptedBackend()
        original = Planner.land_implement

        def land_implement(planner, decision):
            original(planner, decision)
            raise KeyboardInterrupt()
        # Two ready tasks: the commander's directive is saved, then the run stops before its worker.
        engine = self.engine(self.backend)
        with patch.object(Planner, 'land_implement', land_implement), self.assertRaises(KeyboardInterrupt):
            engine.start('Implement greet and other', two_tasks())
        self.ident, self.directory = engine.run['id'], engine.directory
        self.path = self.directory / 'state.json'
        self.records = self.directory / 'task-constraints'
        self.before = read_json(self.path)
        self.directive = self.before['pending_directive']
        self.task = self.directive['directive']['selected_task']
        self.other = next(task['id'] for task in self.before['tasks'] if task['id'] != self.task)
        self.calls = len(self.backend.calls)

    def register(self, task_id, summary, *, save=None):
        engine = self.engine(self.backend)
        engine.load_run(self.ident)

        def locked():
            engine.load_run(self.ident)
            with patch.object(engine.context, 'save', side_effect=save) if save else contextlib.nullcontext():
                return task_constraints.publish(engine.context, {'task_id': task_id, 'summary': summary})
        return engine.context.run_lock(stops.make('busy', 'run_lock'), locked)

    def test_interrupted_save_keeps_the_ledger_and_an_identical_retry_adopts_the_record(self):
        self.assertEqual(self.before['task_constraints'], [])
        state = self.path.read_bytes()
        with self.assertRaises(KeyboardInterrupt):
            self.register(self.task, 'Keep the change minimal.', save=KeyboardInterrupt)
        self.assertEqual(self.path.read_bytes(), state)
        record, = self.records.glob('*.json')
        written = record.stat()
        # The orphan record is not referenced, so the unchanged ledger still loads.
        self.engine(self.backend).load_run(self.ident)

        row = self.register(self.task, 'Keep the change minimal.')
        self.assertEqual((row['artifact'], list(self.records.glob('*.json'))), (str(record), [record]))
        self.assertEqual((record.stat().st_ino, record.stat().st_mtime_ns), (written.st_ino, written.st_mtime_ns))
        saved = read_json(self.path)
        self.assertEqual(saved['task_constraints'], [row])
        self.assertEqual(read_json(record), {k: v for k, v in row.items() if k not in REFERENCES})
        self.assertEqual(row['artifact_digest'], hashlib.sha256(record.read_bytes()).hexdigest())
        # The directive is voided in the same save; the record keeps its exact copy.
        self.assertNotIn('pending_directive', saved)
        self.assertEqual(row['superseded_directive'], self.directive)
        self.assertEqual((row['sequence'], row['previous'], row['dispatch_count']), (1, None, len(self.before['dispatches'])))
        self.assertEqual(row['scene'], {'status': self.before['status'],
                                        'stop': {k: self.before['stop'][k] for k in ('kind', 'reason')},
                                        'current_task': self.task, 'work_attempts': 0})
        for key in ('status', 'stop', 'attempts', 'agent_dispatches', 'dispatches', 'current_task', 'feedback', 'tasks'):
            self.assertEqual(saved.get(key), self.before.get(key), key)
        self.assertEqual(task_constraints.current(saved, self.task), {'id': row['id'], 'summary': 'Keep the change minimal.'})
        self.assertIsNone(task_constraints.current(saved, self.other))
        self.assertTrue(task_constraints.decision_owed(saved, self.task))
        self.assertEqual(len(self.backend.calls), self.calls)
        self.engine(self.backend).load_run(self.ident)

    def test_an_observation_failure_after_the_commit_still_reports_the_saved_registration(self):
        engine = self.engine(self.backend)

        def observer(run):
            raise OSError('observer failed after the registration was saved')
        engine.context.on_save = observer
        with contextlib.redirect_stderr(io.StringIO()):
            result = engine.constrain(self.ident, {'task_id': self.task, 'summary': 'Keep the change minimal.'})
        saved = read_json(self.path)
        row, = saved['task_constraints']
        self.assertEqual(result, {'run_id': self.ident, 'task_id': self.task, 'changed': True, 'constraint': row,
                                  'voided_directive': True, 'status': self.before['status']})
        self.assertEqual((row['superseded_directive'], 'pending_directive' in saved), (self.directive, False))
        events = [json.loads(line) for line in (self.directory / 'events.jsonl').read_text().splitlines()]
        registered = [event for event in events if event['event'] == 'task_constraint_registered']
        self.assertEqual([(event['constraint_id'], event['voided_directive']) for event in registered], [(row['id'], True)])
        self.assertEqual(len(self.backend.calls), self.calls)
        self.engine(self.backend).load_run(self.ident)

    def test_a_directive_its_voided_copy_could_not_keep_is_refused_before_anything_is_written(self):
        # One key outside the directive: the load and the directive check pass it, the voided copy's shape does not.
        value, raw = {'task_id': self.task, 'summary': 'Keep the change minimal.'}, self.path.read_bytes()
        write_json(self.path, {**self.before, 'pending_directive': {**self.directive, 'extra': 1}})
        self.engine(self.backend).load_run(self.ident)
        events = self.directory / 'events.jsonl'
        written = (self.path.read_bytes(), events.read_bytes())
        with self.assertRaises(HarnessError) as raised:
            self.engine(self.backend).constrain(self.ident, value)
        stop = stops.of(raised.exception)
        self.assertEqual((stop['kind'], stop['reason'], stop['source']), ('evidence', 'runtime_integrity', {'task_id': self.task}))
        self.assertEqual(((self.path.read_bytes(), events.read_bytes()), list(self.records.glob('*'))), (written, []))
        self.path.write_bytes(raw)
        result = self.engine(self.backend).constrain(self.ident, value)
        self.assertEqual((result['changed'], result['voided_directive'], result['constraint']['superseded_directive']),
                         (True, True, self.directive))
        self.engine(self.backend).load_run(self.ident)
        self.assertEqual(len(self.backend.calls), self.calls)

    def forge(self, state, index, change, *, keep_id=False):
        """Rewrite rows ``index`` on as self-consistent records, ``change`` applied to row ``index``."""
        rows, renamed = state['task_constraints'], {}
        for position in range(index, len(rows)):
            record = {k: v for k, v in rows[position].items() if k not in REFERENCES}
            if position == index:
                change(record)
            record['previous'] = renamed.get(record['previous'], record['previous'])
            old = record.pop('id')
            ident = old if keep_id else 'task-constraints_' + snapshot_digest(record)
            renamed[old] = ident
            path = self.records / (ident + '.json')
            write_json(path, {**record, 'id': ident})
            rows[position] = {**record, 'id': ident, 'artifact': str(path),
                              'artifact_digest': hashlib.sha256(path.read_bytes()).hexdigest()}

    def test_load_refuses_changed_records_and_rows_breaking_a_rule(self):
        first = self.register(self.task, 'First constraint.')
        self.register(self.task, 'Replacement constraint.')
        self.register(self.other, 'Constraint on the other task.')
        valid, state = read_json(self.path), self.path.read_bytes()
        files = {path.name: path.read_bytes() for path in self.records.iterdir()}
        count = len(valid['dispatches'])
        # The position of the decide the voided directive came from: a registration that early precedes it.
        decide = next(index for index, entry in enumerate(valid['dispatches'])
                      if entry['id'] == first['superseded_directive']['source']['dispatch_id'])
        forged = lambda index, change, **options: lambda run: self.forge(run, index, change, **options)

        def retyped(run):
            # Only the file's JSON type changes (1 to true) and the row takes its digest; Python equality sees no change.
            path = Path(first['artifact'])
            write_json(path, {**read_json(path), 'sequence': True})
            run['task_constraints'][0]['artifact_digest'] = hashlib.sha256(path.read_bytes()).hexdigest()
        cases = {
            **{f'record {mode}': (lambda mode: lambda run: tamper(first['artifact'], mode))(mode)
               for mode in ('byte', 'delete', 'symlink')},
            'negative dispatch count': forged(0, lambda r: r.update(dispatch_count=-1)),
            'dispatch count beyond the dispatches': forged(2, lambda r: r.update(dispatch_count=count + 1)),
            'decreasing dispatch count': forged(2, lambda r: r.update(dispatch_count=count - 1)),
            'overlong summary': forged(2, lambda r: r.update(summary='x' * 4001)),
            'sequence out of position': forged(2, lambda r: r.update(sequence=4)),
            'another run': forged(2, lambda r: r.update(run_id='run_other')),
            'unknown task': forged(2, lambda r: r.update(task_id='missing')),
            'broken previous link': forged(1, lambda r: r.update(previous=None)),
            'unchanged replacement': forged(1, lambda r: r.update(summary='First constraint.')),
            'first record withdraws': forged(2, lambda r: r.update(summary=None)),
            'copy of a continuation rejection directive': forged(
                0, lambda r: r['superseded_directive'].update(continuation_rejection_id='continuation-rejections_x')),
            'copy of another task directive': forged(
                0, lambda r: r['superseded_directive']['directive'].update(selected_task=self.other)),
            'copy of an unpublished revision': forged(0, lambda r: (r['superseded_directive'].update(revision=1),
                                                                    r['superseded_directive']['source'].update(action='revise'))),
            'copy without its source': forged(0, lambda r: r['superseded_directive'].pop('source')),
            'copy naming a revision source': forged(0, lambda r: r['superseded_directive']['source'].update(action='revise')),
            'copy whose source follows the registration': forged(0, lambda r: r.update(dispatch_count=decide)),
            'identity not the content': forged(2, lambda r: r.update(summary='Edited.'), keep_id=True),
            'row disagrees with its record': lambda run: run['task_constraints'][2].update(summary='Edited.'),
            'record changes only a JSON type': retyped,
            'ledger field not a list': lambda run: run.update(task_constraints={}),
            'ledger field missing': lambda run: run.pop('task_constraints'),
        }
        self.engine(self.backend).load_run(self.ident)
        for name, mutate in cases.items():
            with self.subTest(name):
                run = copy.deepcopy(valid)
                mutate(run)
                if run != valid:
                    write_json(self.path, run)
                ledger = self.path.read_bytes()
                with self.assertRaises(HarnessError) as raised:
                    self.engine(self.backend).resume(self.ident)
                stop = stops.of(raised.exception)
                self.assertEqual((stop['kind'], stop['reason']), ('evidence', 'load_integrity'))
                self.assertEqual(self.path.read_bytes(), ledger)
                self.assertEqual(len(self.backend.calls), self.calls)
                shutil.rmtree(self.records)
                self.records.mkdir()
                for name_, raw in files.items():
                    (self.records / name_).write_bytes(raw)
                self.path.write_bytes(state)
        self.engine(self.backend).load_run(self.ident)


def view(row):
    return {'id': row['id'], 'summary': row['summary']}


def carried(call):
    return {key: call['packet'][key] for key in ('task_constraint', 'task_constraints') if key in call['packet']}


class TaskConstraintDeliveryTests(RepoCase):
    """What each role receives (design 3, 3.5): records are registered at stops, then the run resumes."""

    def scripted(self, reject_first_review=False, second='other'):
        def change(backend, kwargs, packet, result):
            # The demo worker writes only hello.py, which the second task may not change.
            if kwargs['role'] == 'worker' and kwargs['task']['id'] == second:
                (kwargs['cwd'] / 'other.py').write_text('VALUE = 1\n')
                result['evidence'] = ['other.py']
            if reject_first_review and kwargs['kind'] == 'review' and sum(c['kind'] == 'review' for c in backend.calls) == 1:
                set_review(result, [finding()])
        self.backend = ScriptedBackend(change)
        engine = self.engine(self.backend)
        self.ident = published_and_paused(engine, 'Implement greet and other', two_tasks(second))['id']
        self.directory = engine.directory

    def register(self, task_id, summary):
        return TaskConstraintRecordTests.register(self, task_id, summary)

    def loaded(self):
        engine = self.engine(self.backend)
        engine.load_run(self.ident)
        return engine

    def test_later_calls_carry_only_the_current_value_and_the_final_review_the_value_at_acceptance(self):
        self.config.data['runtime']['max_attempts'] = 1
        self.scripted(reject_first_review=True)
        first = self.register('greet', 'Keep greet to one line.')
        # An unchanged value, and withdrawing a constraint the task does not have, write nothing.
        self.assertIsNone(self.register('greet', 'Keep greet to one line.'))
        self.assertIsNone(self.register('other', None))
        self.assertEqual([path.name for path in (self.directory / 'task-constraints').iterdir()], [first['id'] + '.json'])
        other = self.register('other', 'Touch only other.py.')
        summary = status_summary(read_json(self.directory / 'state.json'))
        self.assertEqual(summary['task_constraints'], {
            'greet': {'id': first['id'], 'sequence': 1, 'summary': 'Keep greet to one line.'},
            'other': {'id': other['id'], 'sequence': 2, 'summary': 'Touch only other.py.'}})

        # The first review rejects greet; one attempt is the limit, so the run stops before the next decision.
        with self.assertRaises(HarnessError) as raised:
            approve_first_plan(self.engine(self.backend), self.ident)
        stop = stops.of(raised.exception)
        self.assertEqual((stop['kind'], stop['reason']), ('budget', 'task_attempts'))
        both = {'task_constraints': {'greet': view(first), 'other': view(other)}}
        self.assertEqual([(c['role'], c['kind'], c['task_id'], carried(c)) for c in self.backend.calls], [
            ('commander', 'decide', 'run', both),
            ('worker', 'implement', 'greet', {'task_constraint': view(first)}),
            ('reviewer', 'review', 'greet', {'task_constraint': view(first)})])

        replaced = self.register('greet', 'Keep greet to one line; add no helper.')
        withdrawn = self.register('other', None)
        self.assertEqual((replaced['previous'], withdrawn['previous'], withdrawn['summary']), (first['id'], other['id'], None))
        self.assertEqual(status_summary(read_json(self.directory / 'state.json'))['task_constraints'], {
            'greet': {'id': replaced['id'], 'sequence': 3, 'summary': 'Keep greet to one line; add no helper.'}})
        seen = len(self.backend.calls)
        run = self.engine(self.backend).resume(self.ident, **self.raise_resume_limits({"task_attempts.greet": 4}))
        self.assertEqual(run['status'], 'completed')
        self.assertEqual(run['task_constraints'], [first, other, replaced, withdrawn])
        # Only the replacement reaches greet's later calls; the withdrawn task's calls carry nothing,
        # and the whole-run review gets each task's value at its acceptance, omitting the withdrawn one.
        current = view(replaced)
        self.assertEqual([(c['role'], c['kind'], c['task_id'], carried(c)) for c in self.backend.calls[seen:]], [
            ('commander', 'decide', 'run', {'task_constraints': {'greet': current}}),
            ('worker', 'implement', 'greet', {'task_constraint': current}),
            ('reviewer', 'review', 'greet', {'task_constraint': current}),
            ('worker', 'implement', 'other', {}),
            ('reviewer', 'review', 'other', {}),
            ('reviewer', 'final_review', 'final', {'task_constraints': {'greet': current}})])
        # Status shows current values of unaccepted tasks only.
        self.assertNotIn('task_constraints', status_summary(run))

    def test_a_task_id_spelling_a_path_evidence_field_keys_the_constraint_map_and_every_packet_builds(self):
        # Path projection reads a changed_files key as a path list; as a task ID it only keys the constraints.
        self.scripted(second='changed_files')
        first = self.register('greet', 'Keep greet to one line.')
        named = self.register('changed_files', 'Touch only other.py.')
        # Approval runs the whole-run capacity preflight, whose final-review packet carries the map.
        run = approve_first_plan(self.engine(self.backend), self.ident, step=True)
        self.assertEqual((run['status'], list(run['accepted']), run['context_capacity']['status']), ('paused', ['greet'], 'fits'))
        both = {'task_constraints': {'greet': view(first), 'changed_files': view(named)}}
        self.assertEqual([(c['role'], c['kind'], c['task_id'], carried(c)) for c in self.backend.calls], [
            ('commander', 'decide', 'run', both),
            ('worker', 'implement', 'greet', {'task_constraint': view(first)}),
            ('reviewer', 'review', 'greet', {'task_constraint': view(first)})])

    def test_a_mistyped_last_record_is_omitted_and_status_and_the_page_stay_strict_json(self):
        self.scripted()
        self.register('greet', 'Keep greet to one line.')
        other = self.register('other', 'Touch only other.py.')
        self.register('greet', 'Keep greet to one line; add no helper.')
        server = dashboard.create_server(self.repo / '.harness', 0, log=io.StringIO())
        threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        path = self.directory / 'state.json'
        valid = read_json(path)
        # Status runs no load checks. The damaged last record hides its task; greet's earlier record is not shown instead.
        shown = {'other': {'id': other['id'], 'sequence': 2, 'summary': 'Touch only other.py.'}}
        for field, value in (('summary', '1e999'), ('summary', '7'), ('id', '7'), ('id', 'null'),
                             ('sequence', '1e999'), ('sequence', 'true'), ('sequence', '"3"')):
            with self.subTest(field=field, value=value):
                run = copy.deepcopy(valid)
                run['task_constraints'][2][field] = 'DAMAGED'
                path.write_text(json.dumps(run).replace('"DAMAGED"', value))
                output = io.StringIO()
                with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                    code = cli.main(['--repo', str(self.repo), 'status', self.ident])
                self.assertEqual(code, 0)
                self.assertEqual(strict_json_loads(output.getvalue())['task_constraints'], shown)
                status, _, body = http_request(server.server_port, '/api/runs/' + self.ident)
                self.assertEqual((status, strict_json_loads(body)['summary']['task_constraints']), (200, shown))

    def test_capacity_bound_counts_accepted_constraints_and_a_dispatch_checks_its_full_input(self):
        self.scripted()
        capacity = lambda engine: engine.services.planning.capacity_report(engine.run['tasks'])
        before = capacity(self.loaded())
        self.register('greet', 'g' * 4000)
        self.register('other', 'o' * 4000)
        engine = self.loaded()
        during = capacity(engine)
        # Constraints that can still be replaced or withdrawn are projected, never part of the hard bound.
        self.assertEqual(during['required_chars'], before['required_chars'])
        self.assertGreater(during['projected_chars'] - before['projected_chars'], 8000)
        # A plan that fits only without them is not judged required_overflow, the status that makes a
        # revision invalid on its first judgment and holds it on replay.
        # Substitute the limit in the in-memory ledger used only by this estimate.
        with patch.dict(engine.run['config_snapshot']['runtime'], context_chars=during['required_chars']):
            self.assertEqual(capacity(engine)['status'], 'projected_overflow')

        run = approve_first_plan(self.engine(self.backend), self.ident, step=True)
        self.assertEqual((run['status'], list(run['accepted'])), ('paused', ['greet']))
        engine = self.loaded()
        rows, full = engine.run['task_constraints'], capacity(engine)
        bounds = {}
        for task in ('greet', 'other'):
            engine.run['task_constraints'] = [row for row in rows if row['task_id'] != task]
            bounds[task] = capacity(engine)
        engine.run['task_constraints'] = rows
        # The accepted task's last record is final, so it bounds the plan; the unaccepted one is still only projected.
        self.assertGreater(full['required_chars'] - bounds['greet']['required_chars'], 4000)
        self.assertEqual(full['required_chars'], bounds['other']['required_chars'])
        self.assertGreater(full['projected_chars'] - bounds['other']['projected_chars'], 4000)

        # The dispatch itself checks the complete input. The commander above carried both constraints; a second run
        # with the same plan and constraints, under a budget that input fits only without them, stops before its
        # first model call. Budgets never shrink on resume, so the second run starts with it.
        commander = next(entry for entry in run['dispatches'] if entry['role'] == 'commander')
        report = read_json(self.directory / 'dispatches' / commander['id'] / 'context-report.json')
        field, = [row['chars'] for row in report['field_sizes'] if row['path'] == ['packet', 'task_constraints']]
        self.assertGreater(field, 8000)
        self.config.data['runtime']['context_chars'] = report['required_chars'] - field // 2
        self.scripted()
        rows = [self.register('greet', 'g' * 4000), self.register('other', 'o' * 4000)]
        state = read_json(self.directory / 'state.json')
        with self.assertRaises(HarnessError) as raised:
            approve_first_plan(self.engine(self.backend), self.ident)
        stop = stops.of(raised.exception)
        self.assertEqual((stop['kind'], stop['reason'], stop['data']['scope']), ('budget', 'context_capacity', 'dispatch'))
        overflow = read_json(Path(stop['source']['artifact']))
        self.assertEqual((overflow['role'], overflow['required_chars']), ('commander', report['required_chars']))
        self.assertEqual(self.backend.calls, [])
        saved = read_json(self.directory / 'state.json')
        self.assertEqual((saved['attempts'], saved['agent_dispatches'], saved['task_constraints']),
                         (state['attempts'], state['agent_dispatches'], rows))


TOOL = {'cwd': '.', 'argv': [sys.executable, '-c', "print('prerequisite tool')"]}
AFTER = 'Instruction under the constraint'


def needs(tid, command):
    """A revision update that only declares one more required command for the task."""
    return update({'id': tid}, commands=[command])


def direct_shortcut(original):
    """The scheduler without the owed-decision rule: a sole ready task without feedback goes straight to a worker."""
    def _next_step(self, **options):
        step = original(self, **options)
        if step.kind != 'decide' or step.data.get('kind') != 'task' or len(step.data['ready']) != 1:
            return step
        selected = next(t for t in self.context.run['tasks'] if t['id'] == step.data['ready'][0])
        return Step('worker', (selected, {'selected_task': selected['id'], 'action': 'implement', 'instruction': None}))
    return _next_step


class OwedDecisionTests(DecideCase):
    """Once a constraint voids the commander's unsent directive, the task's next worker follows a new decision (3.4)."""

    def register(self, task_id, summary):
        return TaskConstraintRecordTests.register(self, task_id, summary)

    def saved(self):
        return read_json(self.directory / 'state.json')

    def directive_missing(self):
        """The scheduler's lost-directive gate judged on the saved ledger, by a fresh reader."""
        reader = self.engine(self.backend)
        reader.load_run(self.ident)
        return reader.services.planning.published_directive_missing()

    def first_directive_saved(self, decide=None):
        """Two ready tasks: the first decision's directive for a is saved, then the run is interrupted before a's worker."""
        def script(backend, trigger, packet):
            if trigger['kind'] == 'task' and trigger['ready'] == ['a', 'b']:
                return implement('a', 'First instruction for a')
            if decide is not None:
                return decide(backend, trigger, packet)
            return implement('a', AFTER) if trigger['ready'] == ['a'] else None
        self.backend = Script(script)
        original = Planner.land_implement

        def land_implement(planner, decision):
            original(planner, decision)
            raise KeyboardInterrupt()
        engine = self.engine(self.backend)
        with patch.object(Planner, 'land_implement', land_implement), self.assertRaises(KeyboardInterrupt):
            engine.start('two', {'tasks': [plan_task('a'), plan_task('b')]})
        self.ident, self.directory = engine.run['id'], engine.directory
        saved = self.saved()
        self.assertEqual((saved['pending_directive']['directive']['selected_task'], saved['attempts'], saved.get('feedback')),
                         ('a', {}, None))
        return saved['pending_directive']

    def revision_directive_saved(self, decide_after):
        """a's first review rejects; the decision revises a with a command not yet granted, so its directive waits."""
        def decide(backend, trigger, packet):
            if trigger['kind'] != 'task':
                return None
            if 'task_constraints' not in packet:
                return revise(selected='a', instruction='Revision directive', updates=[needs('a', TOOL)])
            return decide_after(packet)
        self.backend = Script(decide, review=reject_first('a'))
        engine = self.engine(self.backend)
        with self.assertRaises(HarnessError) as raised:
            engine.start('one', {'tasks': [plan_task('a')]})
        self.assertEqual(stops.of(raised.exception)['reason'], 'selected_task')
        self.ident, self.directory = engine.run['id'], engine.directory
        saved = self.saved()
        self.assertEqual((len(saved['plan_history']), saved['pending_directive']['revision']), (2, 1))
        return saved

    def test_a_voided_directive_without_feedback_is_decided_again_before_the_worker(self):
        directive = self.first_directive_saved()
        row = self.register('a', 'Keep a to one line.')
        self.assertEqual(row['superseded_directive'], directive)
        calls = len(self.backend.calls)
        run = self.engine(self.backend).resume(self.ident)
        self.assertEqual(run['status'], 'completed')
        later = self.backend.calls[calls:]
        self.assertEqual([(c['role'], c['task_id']) for c in later], [
            ('commander', 'run'), ('worker', 'a'), ('reviewer', 'a'), ('worker', 'b'), ('reviewer', 'b'), ('reviewer', 'final')])
        decide, worker, _, direct = later[:4]
        self.assertEqual((decide['packet']['trigger']['ready'], decide['packet']['task_constraints']), (['a'], {'a': view(row)}))
        self.assertEqual((worker['packet']['instruction'], worker['packet']['task_constraint']), (AFTER, view(row)))
        # b had no directive voided: once a is accepted it is still dispatched directly.
        self.assertIsNone(direct['packet']['instruction'])

    def test_a_forced_direct_worker_stops_uncharged_and_later_records_keep_the_decision_owed(self):
        self.first_directive_saved()
        self.register('a', 'Keep a to one line.')
        before, calls = self.saved(), len(self.backend.calls)
        with patch.object(Scheduler, '_next_step', direct_shortcut(Scheduler._next_step)), \
                self.assertRaises(HarnessError) as raised:
            self.engine(self.backend).resume(self.ident)
        stop = stops.of(raised.exception)
        self.assertEqual((stop['kind'], stop['reason']), ('runtime_failure', 'invariant'))
        saved = self.saved()
        self.assertEqual(len(self.backend.calls), calls)
        self.assertEqual((saved['attempts'], saved['agent_dispatches'], saved['worker_receipts']),
                         (before['attempts'], before['agent_dispatches'], {}))
        self.assertEqual(saved['dispatches'], before['dispatches'])
        # Replacing and withdrawing the constraint void nothing more; the decision is still owed.
        for summary in ('Keep a to two lines.', None):
            self.assertIsNone(self.register('a', summary)['superseded_directive'])
            self.assertTrue(task_constraints.decision_owed(self.saved(), 'a'))
        run = self.engine(self.backend).resume(self.ident)
        self.assertEqual(run['status'], 'completed')
        decide, worker = self.backend.calls[calls:calls + 2]
        self.assertEqual((decide['role'], 'task_constraints' in decide['packet']), ('commander', False))
        self.assertEqual((worker['role'], worker['packet']['instruction'], 'task_constraint' in worker['packet']),
                         ('worker', AFTER, False))

    def test_only_the_voided_copy_of_the_published_directive_exempts_its_revision(self):
        before = self.revision_directive_saved(lambda packet: implement('a', AFTER))
        plans = {path.name: path.read_bytes() for path in (self.directory / 'plans').iterdir()}
        row = self.register('a', 'Add no further tool.')
        self.assertEqual(row['superseded_directive'], before['pending_directive'])
        self.config.data['permissions']['worker_commands'].append(TOOL)
        calls = len(self.backend.calls)
        # A record whose copy differs from the plan file's directive or source, though it names the same revision,
        # exempts nothing; a changed reason still has design 2's source shape, so the load checks pass.
        self.records = self.directory / 'task-constraints'
        forgeries = {'directive': lambda r: r['superseded_directive']['directive'].update(instruction='Other'),
                     'source reason': lambda r: r['superseded_directive']['source'].update(reason='Another reason')}
        for name, change in forgeries.items():
            with self.subTest(differs=name):
                state = self.saved()
                state['task_constraints'] = [copy.deepcopy(row)]
                TaskConstraintRecordTests.forge(self, state, 0, change)
                write_json(self.directory / 'state.json', state)
                with self.assertRaises(HarnessError) as raised:
                    self.engine(self.backend).resume(self.ident)
                stop = stops.of(raised.exception)
                self.assertEqual((stop['kind'], stop['reason'], len(self.backend.calls)), ('runtime_failure', 'invariant', calls))
                self.assertTrue(self.directive_missing())
        state = self.saved()
        state['task_constraints'] = [row]
        write_json(self.directory / 'state.json', state)
        self.assertFalse(self.directive_missing())
        run = self.engine(self.backend).resume(self.ident)
        self.assertEqual(run['status'], 'completed')
        decide, worker = self.backend.calls[calls:calls + 2]
        self.assertEqual((decide['role'], decide['packet']['task_constraints']), ('commander', {'a': view(row)}))
        self.assertEqual((worker['role'], worker['packet']['instruction']), ('worker', AFTER))
        # The published plan and its files are unchanged.
        self.assertEqual(run['plan_history'], before['plan_history'])
        self.assertEqual({path.name: path.read_bytes() for path in (self.directory / 'plans').iterdir()}, plans)

    def test_a_revision_decided_after_the_void_is_protected_again(self):
        second = {'cwd': '.', 'argv': [sys.executable, '-c', "print('second tool')"]}
        # The second revision repeats the first one's directive, so only the revision number tells them apart.
        before = self.revision_directive_saved(
            lambda packet: revise(selected='a', instruction='Revision directive', updates=[needs('a', second)]))
        self.register('a', 'Add no further tool.')
        self.config.data['permissions']['worker_commands'].append(TOOL)
        with self.assertRaises(HarnessError) as raised:
            self.engine(self.backend).resume(self.ident)
        self.assertEqual(stops.of(raised.exception)['reason'], 'selected_task')
        state = self.saved()
        self.assertEqual((len(state['plan_history']), state['pending_directive']['revision']), (3, 2))
        self.assertEqual(state['pending_directive']['directive'], before['pending_directive']['directive'])
        # Losing the new revision's directive is still the invariant failure: the earlier void covers only revision 1.
        state.pop('pending_directive')
        write_json(self.directory / 'state.json', state)
        self.config.data['permissions']['worker_commands'].append(second)
        calls = len(self.backend.calls)
        with self.assertRaises(HarnessError) as raised:
            self.engine(self.backend).resume(self.ident)
        stop = stops.of(raised.exception)
        self.assertEqual((stop['kind'], stop['reason'], len(self.backend.calls)), ('runtime_failure', 'invariant', calls))
        self.assertTrue(self.directive_missing())

    def test_a_continuation_rejection_directive_is_kept_and_its_worker_gets_the_constraint(self):
        def work(script, tid, n, kwargs, result):
            if n == 1:
                result.update(status='blocked', blocker_kind='continuation', blockers=['need prerequisite'],
                              continuation_request={'kind': 'commands', 'commands': [TOOL], 'minimum_timeout_seconds': 0,
                                                    'reason': 'finish candidate'})
        self.backend = Script(work=work)
        engine = self.engine(self.backend)
        with self.assertRaises(HarnessError):
            engine.start('one', {'tasks': [plan_task('a')]})
        self.ident, self.directory = engine.run['id'], engine.directory
        path = self.outside / 'rejection.json'
        write_json(path, {'request_id': engine.run['continuation_history'][-1]['id'], 'reason': 'Use another approach.'})
        resumed = self.engine(self.backend)
        save = resumed.context.save

        def interrupt_after_save(**kwargs):
            save(**kwargs)
            if resumed.run.get('continuation_rejections'):
                raise KeyboardInterrupt()
        # The rejection's directive is saved, then the run stops before its worker.
        with patch.object(resumed.context, 'save', side_effect=interrupt_after_save), self.assertRaises(KeyboardInterrupt):
            resumed.resume(self.ident, reject_request=path)
        directive = self.saved()['pending_directive']
        rejection = directive['continuation_rejection_id']
        row = self.register('a', 'Keep a to one line.')
        self.assertIsNone(row['superseded_directive'])
        self.assertEqual(self.saved()['pending_directive'], directive)
        calls = len(self.backend.calls)
        run = self.engine(self.backend).resume(self.ident)
        self.assertEqual(run['status'], 'completed')
        worker = self.backend.calls[calls]
        self.assertEqual((worker['role'], worker['packet']['active_continuation_rejection'], worker['packet']['task_constraint']),
                         ('worker', rejection, view(row)))
        self.assertFalse(any(c['role'] == 'commander' for c in self.backend.calls))

    def test_interruptions_after_the_void_and_before_a_returned_decision_still_derive_the_decision(self):
        self.first_directive_saved()
        row = self.register('a', 'Keep a to one line.')
        calls = len(self.backend.calls)
        # Interrupted as the decision step begins: no call.
        with patch.object(Planner, 'decide', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.engine(self.backend).resume(self.ident)
        self.assertEqual(len(self.backend.calls), calls)
        self.assertTrue(task_constraints.decision_owed(self.saved(), 'a'))

        # The commander's process is interrupted before it returns.
        def interrupt(backend, kwargs, packet):
            if kwargs['role'] == 'commander':
                backend.before_result = None
                interrupt_started_agent(kwargs)
        self.backend.before_result = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self.engine(self.backend).resume(self.ident)
        saved = self.saved()
        self.assertIn(DECIDE_KEY, saved['commander_receipts'])
        self.assertTrue(task_constraints.decision_owed(saved, 'a'))
        run = self.engine(self.backend).resume(self.ident)
        self.assertEqual(run['status'], 'completed')
        self.assertEqual([(c['role'], c['task_id']) for c in self.backend.calls[calls:calls + 3]],
                         [('commander', 'run'), ('commander', 'run'), ('worker', 'a')])
        worker = self.backend.calls[calls + 2]
        self.assertEqual((worker['packet']['instruction'], worker['packet']['task_constraint']), (AFTER, view(row)))

    def test_a_question_decided_after_the_void_is_answered_and_the_task_is_decided_again(self):
        def decide(backend, trigger, packet):
            if trigger['ready'] == ['a']:
                return implement('a', 'Instruction after the answer') if 'operator_answer' in packet else ask()
        self.first_directive_saved(decide)
        self.register('a', 'Keep a to one line.')
        with self.assertRaises(HarnessError) as raised:
            self.engine(self.backend).resume(self.ident)
        stop = stops.of(raised.exception)
        self.assertEqual((stop['kind'], stop['reason']), ('operator_decision', 'answer_required'))
        self.assertTrue(task_constraints.decision_owed(self.saved(), 'a'))
        calls = len(self.backend.calls)
        run = self.engine(self.backend).resume(self.ident, operator_decision=[self.answer(self.saved())])
        self.assertEqual(run['status'], 'completed')
        decide, worker = self.backend.calls[calls:calls + 2]
        self.assertEqual((decide['role'], 'operator_answer' in decide['packet']), ('commander', True))
        self.assertEqual((worker['role'], worker['task_id'], worker['packet']['instruction']),
                         ('worker', 'a', 'Instruction after the answer'))


# Under four characters once normalized: the one excerpt a review can quote is the whole text.
SHORT = '删 X'


class ShortConstraintTests(DecideCase):
    """A review quotes a constraint under four characters whole (design 1, 3.1)."""

    def register(self, task_id, summary):
        return TaskConstraintRecordTests.register(self, task_id, summary)

    def test_a_departure_from_a_short_constraint_is_a_valid_rejection_in_task_and_whole_run_review(self):
        """a's first candidate keeps X, which a's constraint removes; after a is accepted, b writes X back into a.txt.
        Each first review rejects with a's record, quoted whole, as its basis: both are valid rejections the run
        reworks (a's next attempt; a corrective task for the whole run), never output redone as invalid."""
        record = {}

        def review(script, tid, n, kwargs, result):
            if tid in ('a', 'final') and n == 1:
                set_review(result, [finding(location='a.txt:2', message='a.txt keeps X', evidence=['a.txt line 2 is X'],
                                            basis={'kind': 'operator', 'ref': record['id'], 'quote': SHORT})])

        def work(script, tid, n, kwargs, result):
            if (tid, n) in (('a', 1), ('b', 1)):
                path = kwargs['cwd'] / 'a.txt'
                path.write_text(path.read_text() + 'X\n')
                result['evidence'] = sorted({*result['evidence'], 'a.txt'})
            if tid == 'fix':
                (kwargs['cwd'] / 'fix.txt').unlink()
                (kwargs['cwd'] / 'a.txt').write_text('a attempt 2\n')
                result['evidence'] = ['a.txt']
                for claim in result.get('repair_claims', {}).values():
                    claim['evidence_paths'] = ['a.txt']

        def decide(script, trigger, packet):
            if trigger['kind'] == 'final':
                return revise(reason='b wrote back the X that a constraint removes', selected='fix',
                              instruction='Remove X from a.txt', new_tasks=[plan_task('fix', ['b'], paths=['a.txt'])])
            return None
        self.backend = Script(decide, work, review)
        tasks = [plan_task('a'), plan_task('b', ['a'], paths=['a.txt', 'b.txt'])]
        self.ident = published_and_paused(self.engine(self.backend), 'two', {'tasks': tasks})['id']
        record.update(self.register('a', SHORT))
        run = approve_first_plan(self.engine(self.backend), self.ident)
        self.assertEqual(run['status'], 'completed')
        firsts = {}
        for tid in ('a', 'final'):
            with self.subTest(tid):
                first, second = [d for d in run['dispatches'] if d['role'] == 'reviewer' and d['task_id'] == tid]
                self.assertEqual(first['status'], 'completed')
                self.assertNotIn('retry_of', second)
                firsts[tid] = first['id']
        self.assertEqual(run['review_history']['a'][0]['dispatch_id'], firsts['a'])
        self.assertEqual(run['final_history'][0]['review_source']['dispatch_id'], firsts['final'])
        self.assertEqual([entry['status'] for entry in run['final_history']], ['rejected', 'approved'])
        self.assertEqual([c['packet']['trigger']['kind'] for c in self.backend.of('commander', 'decide')], ['task', 'final'])
        # Each finding is the next call's required row: a's second worker, the second whole-run review.
        for call, tid in ((self.backend.of('worker', task_id='a')[1], 'a'), (self.backend.of('reviewer', 'final_review')[1], 'final')):
            with self.subTest(call=call['kind'], task=tid):
                self.assertEqual([(row['review_dispatch_id'], row['finding_index']) for row in call['packet']['required_findings']],
                                 [(firsts[tid], 0)])


TEXT = 'Keep greet to one line; add no helper.'
RECEIPTS = ('worker_receipts', 'review_receipts', 'commander_receipts')


def plan():
    return read_json(ROOT / 'examples' / 'plan.json')


def saved_state(engine):
    return read_json(engine.directory / 'state.json')


def reject_first_review(backend, kwargs, packet, result):
    if kwargs['kind'] == 'review' and sum(c['kind'] == 'review' for c in backend.calls) == 1:
        set_review(result, [finding()])


def write_other(backend, kwargs, packet, result):
    """The demo worker writes only hello.py, which the second task of two_tasks() may not change."""
    if kwargs['role'] == 'worker' and kwargs['task']['id'] == 'other':
        (kwargs['cwd'] / 'other.py').write_text('VALUE = 1\n')
        result['evidence'] = ['other.py']


class ConstrainCommandTests(HeldCase):
    """``Runtime.constrain`` at each phase (design 3, 3.3, 3.4, 7.1): what it refuses, what it voids, who reads it first."""
    settle = no_dispatch.NoDispatchTests.settle
    continued = no_dispatch.NoDispatchTests.continued

    def constrain(self, engine, backend, task_id, summary=TEXT):
        """A registration: status, stop, budgets and dispatches unchanged, no model call; returns its result."""
        before, calls = saved_state(engine), len(backend.calls)
        result = self.engine(backend).constrain(before['id'], {'task_id': task_id, 'summary': summary})
        after = saved_state(engine)
        for key in ('status', 'stop', 'attempts', 'agent_dispatches', 'dispatches', 'accepted', 'tasks'):
            self.assertEqual(after.get(key), before.get(key), key)
        self.assertEqual(len(backend.calls), calls)
        self.assertEqual((result['changed'], result['constraint'], result['status']),
                         (True, after['task_constraints'][-1], before['status']))
        self.assertEqual(result['voided_directive'], 'pending_directive' in before and 'pending_directive' not in after)
        # The ledger it wrote loads again.
        self.engine(backend).load_run(before['id'])
        return result

    def refused(self, engine, backend, task_id, stage=None, *, row=('invalid_input', 'run_state')):
        """A refusal: the ledger, the records and the events stay as they were, no model call; returns the stop."""
        directory = engine.directory

        def written():
            files = [directory / 'state.json', directory / 'events.jsonl', *sorted((directory / 'task-constraints').glob('*'))]
            return [(path.name, path.read_bytes()) for path in files if path.exists()]
        before, calls = written(), len(backend.calls)
        with self.assertRaises(HarnessError) as raised:
            self.engine(backend).constrain(engine.run['id'], {'task_id': task_id, 'summary': TEXT})
        stop = stops.of(raised.exception)
        self.assertEqual((stop['kind'], stop['reason']), row)
        if stage is not None:
            self.assertEqual((stop['data']['stage'], stop['source']), (stage, {'task_id': task_id}))
        self.assertEqual((written(), len(backend.calls)), (before, calls))
        return stop

    def first_call(self, engine, backend, **resume_options):
        """The plain resume's model calls after a registration, as (role, kind, the constraint fields it carried)."""
        calls = len(backend.calls)
        self.continued(engine, backend, **resume_options)
        return [(c['role'], c['kind'], carried(c)) for c in backend.calls[calls:]]

    # ---- 7.1 items 1-4: stops after a rejection or an interrupted worker ----------------------------
    def test_a_budget_stop_registers_without_budget_and_a_raised_limit_reads_it_first_in_the_decision(self):
        self.config.data['runtime']['max_attempts'] = 1
        backend = ScriptedBackend(reject_first_review)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start('Implement greet', plan())
        row = view(self.constrain(engine, backend, 'greet')['constraint'])
        # Registering buys no attempt: a plain resume stops before the decision again.
        calls = len(backend.calls)
        with self.assertRaises(HarnessError) as raised:
            self.engine(backend).resume(engine.run['id'])
        self.assertEqual((stops.of(raised.exception)['reason'], len(backend.calls)), ('task_attempts', calls))
        limits = self.raise_resume_limits({"task_attempts.greet": 2})
        self.assertEqual(self.first_call(engine, backend, **limits), [
            ('commander', 'decide', {'task_constraints': {'greet': row}}), ('worker', 'implement', {'task_constraint': row}),
            ('reviewer', 'review', {'task_constraint': row}), ('reviewer', 'final_review', {'task_constraints': {'greet': row}})])

    def test_an_interrupt_after_a_rejection_and_before_the_decision_leaves_nothing_to_settle(self):
        backend = ScriptedBackend(reject_first_review)
        engine = self.engine(backend)
        with patch.object(Planner, 'decide', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.start('Implement greet', plan())
        stopped = saved_state(engine)
        self.assertEqual((stopped['stop']['kind'], [key for key in RECEIPTS if stopped[key]]), ('interrupted', []))
        row = view(self.constrain(engine, backend, 'greet')['constraint'])
        self.assertEqual(self.first_call(engine, backend)[0], ('commander', 'decide', {'task_constraints': {'greet': row}}))

    def test_a_worker_interrupted_mid_call_is_settled_first_then_every_role_reads_the_constraint(self):
        backend = ScriptedBackend(reject_first_review)

        def interrupt(backend, kwargs, packet):
            # The worker after the rejection is interrupted while its process runs: its receipt is left.
            if kwargs['role'] == 'worker' and sum(c['role'] == 'worker' for c in backend.calls) == 2:
                backend.before_result = None
                interrupt_started_agent(kwargs)
        backend.before_result = interrupt
        engine = self.engine(backend)
        with self.assertRaises(KeyboardInterrupt):
            engine.start('Implement greet', plan())
        self.refused(engine, backend, 'greet', 'unsettled')
        worker = [entry for entry in self.settle(engine, backend)['dispatches'] if entry['role'] == 'worker'][-1]
        self.assertEqual(worker['worker_receipt_consumed'], 'provider_failure')
        row = view(self.constrain(engine, backend, 'greet')['constraint'])
        self.assertEqual(self.first_call(engine, backend), [
            ('commander', 'decide', {'task_constraints': {'greet': row}}), ('worker', 'implement', {'task_constraint': row}),
            ('reviewer', 'review', {'task_constraint': row}), ('reviewer', 'final_review', {'task_constraints': {'greet': row}})])

    def test_a_cancelled_first_direct_worker_is_redone_with_the_constraint_and_no_instruction(self):
        # The model process signals the run while it waits: the direct call is cancelled, as Ctrl-C does.
        cancellation = direct_cancellation.DirectWorkerCancellationTests
        engine, stopped, _ = cancellation.interrupted(self, cancellation.backend(self), plan=plan())
        backend = ScriptedBackend()
        self.refused(engine, backend, 'greet', 'unsettled')
        settled = self.settle(engine, backend)
        self.assertEqual((settled['dispatches'][0]['direct_worker_cancelled'], settled['dispatches'][0]['worker_receipt_consumed']),
                         (True, 'provider_failure'))
        row = view(self.constrain(engine, backend, 'greet')['constraint'])
        worker = self.continued(engine, backend)
        self.assertEqual((worker['role'], worker['packet']['instruction'], worker['packet']['task_constraint']),
                         ('worker', None, row))

    # ---- 7.1 item 10: the directive check before a void ------------------------------------------
    def test_the_directive_check_refuses_a_changed_scene_and_the_restored_scene_voids_it(self):
        command = {'cwd': '.', 'argv': [sys.executable, '-c', "print('prerequisite tool')"]}

        def change(backend, kwargs, packet, result):
            if kwargs['role'] == 'worker' and sum(c['role'] == 'worker' for c in backend.calls) == 1:
                result.update(status='blocked', blocker_kind='task', blockers=['Need a prerequisite'])
            elif kwargs['role'] == 'commander' and packet['trigger']['kind'] == 'task' and packet['trigger']['feedback']:
                original = copy.deepcopy(packet['original_tasks'][0])
                revised(result, packet, 'Add a prerequisite with its own command',
                        new_tasks=[{**original, 'id': 'prep', 'required_commands': [command]}],
                        updates=[update(original, deps=['prep'])], selected='prep', instruction='Prepare first')
        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start('Implement greet', plan())
        path = engine.directory / 'state.json'
        raw, state = path.read_bytes(), saved_state(engine)
        self.assertEqual((state['stop']['reason'], state['pending_directive']['revision']), ('selected_task', 1))
        # Design 2's source shape still holds; only the reason differs from the plan file's.
        state['pending_directive']['source']['reason'] = 'Another reason'
        write_json(path, state)
        self.refused(engine, backend, 'prep', row=('workspace_mismatch', 'directive_mismatch'))
        path.write_bytes(raw)
        plan_file = Path(state['plan_history'][-1]['artifact'])
        plan_raw = plan_file.read_bytes()
        plan_file.write_bytes(plan_raw + b'\n')
        self.refused(engine, backend, 'prep', row=('evidence', 'runtime_integrity'))
        plan_file.write_bytes(plan_raw)
        # Staged in the index, HEAD unchanged: the candidate the directive is bound to has changed.
        (engine.worktree / 'staged.txt').write_text('staged\n')
        fixture_git(engine.worktree, 'add', 'staged.txt')
        self.refused(engine, backend, 'prep', row=('workspace_mismatch', 'candidate_changed'))
        fixture_git(engine.worktree, 'rm', '-q', '--cached', 'staged.txt')
        (engine.worktree / 'staged.txt').unlink()
        directive = saved_state(engine)['pending_directive']
        result = self.constrain(engine, backend, 'prep')
        self.assertEqual((result['voided_directive'], result['constraint']['superseded_directive']), (True, directive))

    # ---- 7.1 item 11: what resume --no-dispatch leaves to register ----------------------------------
    def test_a_settled_returned_implement_is_voided_and_the_task_is_decided_again(self):
        backend = blocked_then(lambda backend, packet, result: decided(
            result, 'implement', selected_task='greet', instruction='Retry greet'))
        engine = self.engine(backend)
        with patch.object(Planner, 'land_implement', no_dispatch.once(Planner.land_implement)), \
                self.assertRaises(KeyboardInterrupt):
            engine.start('Implement greet', plan())
        self.refused(engine, backend, 'greet', 'unsettled')
        directive = self.settle(engine, backend)['pending_directive']
        row = self.constrain(engine, backend, 'greet')['constraint']
        self.assertEqual(row['superseded_directive'], directive)
        self.assertEqual(self.first_call(engine, backend)[0], ('commander', 'decide', {'task_constraints': {'greet': view(row)}}))

    def test_a_settled_landed_revision_is_voided_and_the_task_is_decided_again(self):
        command = {'cwd': '.', 'argv': [sys.executable, '-c', "print('prerequisite tool')"]}
        self.config.data['permissions']['worker_commands'].append(command)
        backend = blocked_then(lambda backend, packet, result: revised(
            result, packet, 'Require the tool', selected='greet', instruction='Revision directive',
            updates=[update(packet['original_tasks'][0], commands=[command])]))
        engine = self.engine(backend)
        with patch.object(Planner, 'apply_pending_revision', no_dispatch.once(Planner.apply_pending_revision)), \
                self.assertRaises(KeyboardInterrupt):
            engine.start('Implement greet', plan())
        self.refused(engine, backend, 'greet', 'unsettled')
        directive = self.settle(engine, backend)['pending_directive']
        row = self.constrain(engine, backend, 'greet')['constraint']
        self.assertEqual((row['superseded_directive'], directive['revision']), (directive, 1))
        self.assertEqual(self.first_call(engine, backend)[0], ('commander', 'decide', {'task_constraints': {'greet': view(row)}}))

    def test_a_held_first_plan_widened_by_settling_has_a_task_to_constrain_and_no_directive(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start('Implement greet', scope=['src/**'])
        self.refused(engine, backend, 'greet', 'plan_unpublished')
        self.assertNotIn('pending_directive', self.settle(engine, backend, scope=['hello.py']))
        result = self.constrain(engine, backend, 'greet')
        self.assertIs(result['voided_directive'], False)
        self.assertEqual(self.first_call(engine, backend)[0], ('worker', 'implement', {'task_constraint': view(result['constraint'])}))

    def test_a_held_revision_widened_by_settling_publishes_a_directive_the_constraint_voids(self):
        engine, backend = self.held()
        self.refused(engine, backend, 'prepare', 'unsettled')
        directive = self.settle(engine, backend, scope=['support.txt'])['pending_directive']
        row = self.constrain(engine, backend, 'prepare')['constraint']
        self.assertEqual((row['superseded_directive'], directive['revision']), (directive, 1))
        self.assertEqual(self.first_call(engine, backend)[0], ('commander', 'decide', {'task_constraints': {'prepare': view(row)}}))

    def test_a_rejected_held_first_plan_leaves_no_task_to_constrain(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start('Implement greet', scope=['src/**'], pause_after_plan=True)
        after = self.settle(engine, backend, reject_request=rejection(self, request_of(saved_state(engine)), 'Plan inside src'))
        self.assertEqual(after['tasks'], [])
        self.refused(engine, backend, 'greet', 'plan_unpublished')

    def test_a_rejected_held_revision_leaves_the_task_to_constrain_before_the_decision_that_reads_both(self):
        engine, backend = self.held(implement_after_rejection())
        request_id = request_of(saved_state(engine))
        self.assertNotIn('pending_directive', self.settle(engine, backend, reject_request=rejection(self, request_id)))
        result = self.constrain(engine, backend, 'greet')
        calls = len(backend.calls)
        self.continued(engine, backend)
        decide = backend.calls[calls]
        self.assertEqual((decide['role'], decide['packet']['rejected_proposals'][0]['request_id'], decide['packet']['task_constraints']),
                         ('commander', request_id, {'greet': view(result['constraint'])}))

    # ---- 7.1 items 12-14: unsettled ledgers, reviews and acceptance -------------------------------
    def test_a_sealed_worker_return_is_settled_to_its_review_which_reads_the_constraint(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with patch.object(TaskLifecycle, 'publish_worker_result', no_dispatch.once(TaskLifecycle.publish_worker_result)), \
                self.assertRaises(KeyboardInterrupt):
            engine.start('Implement greet', plan())
        self.refused(engine, backend, 'greet', 'unsettled')
        self.assertEqual(self.settle(engine, backend)['pending_task']['stage'], 'reviewing')
        row = view(self.constrain(engine, backend, 'greet')['constraint'])
        self.assertEqual(self.first_call(engine, backend)[0], ('reviewer', 'review', {'task_constraint': row}))

    def test_a_returned_approving_review_settles_into_acceptance_and_closes_the_task(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with patch.object(TaskLifecycle, '_finish_review', no_dispatch.once(TaskLifecycle._finish_review)), \
                self.assertRaises(KeyboardInterrupt):
            engine.start('Implement greet', plan())
        self.assertTrue(saved_state(engine)['review_receipts'])
        self.refused(engine, backend, 'greet', 'unsettled')
        self.assertEqual(list(self.settle(engine, backend)['accepted']), ['greet'])
        self.refused(engine, backend, 'greet', 'task_accepted')

    def test_an_unsealed_worker_return_stays_unsettled_after_settling(self):
        def commit_candidate(backend, kwargs, packet, result):
            if kwargs['role'] == 'worker':
                fixture_git(kwargs['cwd'], 'add', '-A')
                fixture_git(kwargs['cwd'], '-c', 'user.name=w', '-c', 'user.email=w@localhost', '-c', 'commit.gpgsign=false',
                            'commit', '-q', '-m', 'worker commit')
        backend = ScriptedBackend(commit_candidate)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as raised:
            engine.start('Implement greet', plan())
        self.assertEqual(stops.of(raised.exception)['reason'], 'unsealed_return')
        self.refused(engine, backend, 'greet', 'unsettled')
        fixture_git(engine.worktree, 'reset', '-q', '--soft', saved_state(engine)['expected_head'])
        calls = len(backend.calls)
        with self.assertRaises(HarnessError) as raised:
            self.engine(backend).resume(engine.run['id'], no_dispatch=True)
        self.assertEqual(((stop := stops.of(raised.exception))['kind'], stop['reason'], len(backend.calls)),
                         ('evidence', 'unsealed_return', calls))
        self.refused(engine, backend, 'greet', 'unsettled')

    def test_a_held_proposal_is_unsettled(self):
        engine, backend = self.held()
        self.refused(engine, backend, 'greet', 'unsettled')

    def test_each_exit_the_exit_check_owes_is_unsettled_from_the_saved_fields_alone(self):
        self.config.data['runtime']['max_agent_dispatches'] = 1
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start('Implement greet', plan())
        path, records = engine.directory / 'state.json', engine.directory / 'task-constraints'
        raw, state = path.read_bytes(), saved_state(engine)
        self.assertEqual(([key for key in RECEIPTS if state[key]], state['stop']['reason']), ([], 'agent_dispatches'))
        index = next(i for i, entry in enumerate(state['dispatches']) if entry['role'] == 'worker')
        owed = {}
        # Only the worker's saved exit fields differ.
        for fields in itertools.product(('prepared', 'running', 'exited'), (None, 424242), (False, True)):
            with self.subTest(fields):
                changed = copy.deepcopy(state)
                entry = changed['dispatches'][index]
                entry.update(zip(('process_state', 'pgid', 'exit_confirmed'), fields))
                write_json(path, changed)
                # The exit check, every process group seen alive, refuses each exit it owes.
                try:
                    ensure_dispatches_exited([entry], state=engine.context.state, directory=engine.directory,
                                             observe=lambda pgid: True)
                    owed[fields] = False
                except HarnessError as error:
                    self.assertEqual(stops.of(error)['kind'], 'process_unconfirmed')
                    owed[fields] = True
                # Constrain refuses the same exits and observes no process group.
                with patch('os.killpg') as killpg:
                    if owed[fields]:
                        self.refused(engine, backend, 'greet', 'unsettled')
                    else:
                        self.constrain(engine, backend, 'greet')
                self.assertEqual(killpg.call_count, 0)
                path.write_bytes(raw)
                shutil.rmtree(records, ignore_errors=True)
        # A saved process group owes its exit while the entry still reads prepared; a confirmed exit owes nothing.
        self.assertEqual([owed[fields] for fields in (('prepared', 424242, False), ('prepared', 424242, True),
                                                      ('prepared', None, False), ('running', None, False))],
                         [True, False, False, True])

    def test_an_interrupted_review_is_settled_and_its_new_dispatch_reads_the_constraint(self):
        backend = ScriptedBackend()

        def interrupt(backend, kwargs, packet):
            if kwargs['kind'] == 'review':
                backend.before_result = None
                interrupt_started_agent(kwargs)
        backend.before_result = interrupt
        engine = self.engine(backend)
        with self.assertRaises(KeyboardInterrupt):
            engine.start('Implement greet', plan())
        self.refused(engine, backend, 'greet', 'unsettled')
        self.assertEqual(self.settle(engine, backend)['pending_task']['stage'], 'reviewing')
        row = view(self.constrain(engine, backend, 'greet')['constraint'])
        self.assertEqual(self.first_call(engine, backend)[0], ('reviewer', 'review', {'task_constraint': row}))

    def test_between_review_batches_of_one_candidate_the_last_batch_reads_the_constraint(self):
        self.config.data['runtime']['max_attempts'] = 30
        backend = review_batches.scripted([20, 20, 20, 1])
        original = TaskLifecycle._finish_review

        def stop_between_batches(lifecycle, *args, **kwargs):
            outcome = original(lifecycle, *args, **kwargs)
            if outcome == 'next_batch':
                raise KeyboardInterrupt()
            return outcome
        engine = self.engine(backend)
        with patch.object(TaskLifecycle, '_finish_review', stop_between_batches), self.assertRaises(KeyboardInterrupt):
            engine.start('Implement greet', plan())
        stopped = saved_state(engine)
        self.assertEqual((stopped['pending_task']['stage'], [key for key in RECEIPTS if stopped[key]]), ('reviewing', []))
        row = view(self.constrain(engine, backend, 'greet')['constraint'])
        self.assertEqual(self.first_call(engine, backend)[0], ('reviewer', 'review', {'task_constraint': row}))
        after = saved_state(engine)
        # The approving batch before the registration and the last one after it review one candidate; the last is accepted.
        first, last = after['review_history']['greet'][-2:]
        self.assertEqual((first['snapshot_digest'], after['accepted']['greet']['review_artifact']),
                         (last['snapshot_digest'], last['artifact']))

    def test_a_saved_approval_refuses_and_an_accepted_task_refuses_while_another_stays_open(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with patch.object(TaskLifecycle, 'accept_pending', no_dispatch.once(TaskLifecycle.accept_pending)), \
                self.assertRaises(KeyboardInterrupt):
            engine.start('Implement greet', plan())
        self.assertEqual(saved_state(engine)['pending_acceptance']['task_id'], 'greet')
        self.refused(engine, backend, 'greet', 'pending_acceptance')

        backend = ScriptedBackend(write_other)
        original, state = TaskLifecycle.finish_post_accept, {'raised': False}

        def interrupt_after_the_commit(lifecycle):
            if lifecycle.context.run.get('pending_post_accept') and not state['raised']:
                state['raised'] = True
                raise KeyboardInterrupt()
            return original(lifecycle)
        engine = self.engine(backend)
        with patch.object(TaskLifecycle, 'finish_post_accept', interrupt_after_the_commit), self.assertRaises(KeyboardInterrupt):
            engine.start('Implement greet and other', two_tasks())
        accepted, = saved_state(engine)['accepted']
        self.assertEqual(saved_state(engine)['pending_post_accept']['payload']['task_id'], accepted)
        self.refused(engine, backend, accepted, 'task_accepted')
        other = next(task['id'] for task in saved_state(engine)['tasks'] if task['id'] != accepted)
        row = view(self.constrain(engine, backend, other)['constraint'])
        self.assertEqual(self.first_call(engine, backend)[0][2], {'task_constraint': row})

    # ---- 7.1 item 16: the other stages ------------------------------------------------------------
    def test_unplanned_finished_and_abandoned_runs_and_unknown_tasks_are_refused_with_their_stage(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with patch.object(Planner, 'decide', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.start('Implement greet')
        self.refused(engine, backend, 'greet', 'plan_unpublished')
        self.assertEqual(self.engine(backend).resume(engine.run['id'])['status'], 'completed')
        self.assertEqual(self.refused(engine, backend, 'greet', 'terminal')['data']['status'], 'completed')
        engine = self.engine(backend)
        published_and_paused(engine, 'Implement greet', plan())
        self.refused(engine, backend, 'missing', 'unknown_task')
        self.engine(backend).abandon(engine.run['id'])
        self.assertEqual(self.refused(engine, backend, 'greet', 'terminal')['data']['status'], 'abandoned')


def cli_call(case, backend, argv):
    """The real parser and command entry in this process with an offline backend: (exit code, stdout, stderr)."""
    out, errors = io.StringIO(), io.StringIO()
    runtime = lambda config, repo, **kwargs: Runtime(config, repo, backend=backend, **kwargs)
    previous = signal.getsignal(signal.SIGTERM)
    try:
        with patch.object(cli, 'Runtime', runtime), \
                patch.object(cli, 'Config', SimpleNamespace(load=lambda path, project=None: case.config)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(errors):
            code = cli.main(['--repo', str(case.repo), *argv])
    finally:
        signal.signal(signal.SIGTERM, previous)
    return code, out.getvalue(), errors.getvalue()


class ConstrainCliTests(RepoCase):
    """``harness constrain RUN FILE`` through the parser: its output, refusals, file checks and the first reader."""

    def constrain(self, backend, ident, value):
        path = self.outside / 'constraint.json'
        if isinstance(value, dict):
            write_json(path, value)
        else:
            path.write_bytes(value)
        return cli_call(self, backend, ['constrain', ident, str(path)])

    def test_register_replace_withdraw_and_refuse_after_first_plan_publication(self):
        backend = ScriptedBackend(write_other)
        engine = self.engine(backend)
        ident = published_and_paused(engine, 'Implement greet and other', two_tasks())['id']
        path, records = engine.directory / 'state.json', engine.directory / 'task-constraints'
        code, out, errors = self.constrain(backend, ident, {'task_id': 'other', 'summary': 'Touch only other.py.'})
        self.assertEqual(code, 0, errors)
        first = strict_json_loads(out)
        self.assertEqual(first, {'run_id': ident, 'task_id': 'other', 'changed': True,
                                 'constraint': read_json(path)['task_constraints'][0], 'voided_directive': False,
                                 'status': 'paused'})
        # The current value again, and a withdrawal for a task without one, write nothing.
        raw, files = path.read_bytes(), sorted(records.iterdir())
        for value, current in (({'task_id': 'other', 'summary': 'Touch only other.py.'}, first['constraint']),
                               ({'task_id': 'greet', 'summary': None}, None)):
            code, out, errors = self.constrain(backend, ident, value)
            self.assertEqual((code, strict_json_loads(out)['changed'], strict_json_loads(out)['constraint']), (0, False, current), errors)
        self.assertEqual((path.read_bytes(), sorted(records.iterdir())), (raw, files))
        code, out, errors = self.constrain(backend, ident, {'task_id': 'other', 'summary': 'Touch only other.py; keep VALUE an int.'})
        replaced = strict_json_loads(out)['constraint']
        self.assertEqual((code, replaced['previous'], replaced['sequence']), (0, first['constraint']['id'], 2), errors)
        # A refusal exits 2 with the stage in its notice; a held run lock is busy (3). Neither writes.
        raw = path.read_bytes()
        code, out, errors = self.constrain(backend, ident, {'task_id': 'missing', 'summary': 'x'})
        notice = cli_notice(errors)
        self.assertEqual((code, out, notice['kind'], notice['reason'], notice['data'], notice['source'], notice['exits']),
                         (2, '', 'invalid_input', 'run_state', {'status': 'paused', 'stage': 'unknown_task'},
                          {'task_id': 'missing'}, [f'status {ident}']))
        with held_lock(engine.directory / 'run.lock'):
            code, _, errors = self.constrain(backend, ident, {'task_id': 'other', 'summary': 'y'})
        self.assertEqual((code, cli_notice(errors)['kind'], cli_notice(errors)['reason']), (3, 'busy', 'run_lock'))
        self.assertEqual(path.read_bytes(), raw)
        events = [json.loads(line) for line in (engine.directory / 'events.jsonl').read_text().splitlines()]
        self.assertEqual([(e['task_id'], e['constraint_id'], e['sequence'], e['withdrawn'], e['voided_directive'])
                          for e in events if e['event'] == 'task_constraint_registered'],
                         [('other', first['constraint']['id'], 1, False, False), ('other', replaced['id'], 2, False, False)])
        # A task that has not started yet: the approving decision carries it at once, and so does its first worker.
        run = approve_first_plan(self.engine(backend), ident)
        self.assertEqual(run['status'], 'completed')
        current = {'other': view(replaced)}
        self.assertEqual(carried(backend.calls[0]), {'task_constraints': current})
        worker = next(call for call in backend.calls if call['role'] == 'worker' and call['task_id'] == 'other')
        self.assertEqual(carried(worker), {'task_constraint': current['other']})

    def test_malformed_files_are_refused_before_the_runtime_makes_any_state(self):
        backend = ScriptedBackend()
        ident = self.engine(backend).start('Implement greet', plan(), pause_after_plan=True)['id']
        state = self.repo / '.harness'
        for database in state.glob('memory.sqlite3*'):
            database.unlink()

        def tree():
            return sorted((path.relative_to(state).as_posix(), path.read_bytes() if path.is_file() else None)
                          for path in state.rglob('*'))
        before = tree()
        valid = {'task_id': 'greet', 'summary': 'x'}
        cases = {
            'extra key': json.dumps({**valid, 'extra': 1}).encode(),
            'missing key': json.dumps({'task_id': 'greet'}).encode(),
            'duplicate key': b'{"task_id": "greet", "summary": "x", "summary": "y"}',
            'blank summary': json.dumps({**valid, 'summary': ' \n\t'}).encode(),
            'overlong summary': json.dumps({**valid, 'summary': 'x' * 4001}).encode(),
            'NUL in the summary': json.dumps({**valid, 'summary': 'a\u0000b'}).encode(),
            'task ID outside the task ID shape': json.dumps({**valid, 'task_id': 'greet.x'}).encode(),
            'over 64 KiB': json.dumps(valid).encode() + b' ' * (64 * 1024),
            'non-finite number': b'{"task_id": "greet", "summary": NaN}',
            'not JSON': b'{not json',
        }
        for name, raw in cases.items():
            with self.subTest(name):
                code, out, errors = self.constrain(backend, ident, raw)
                notice = cli_notice(errors)
                self.assertEqual((code, out, notice['kind'], notice['reason'], notice['data']['option']),
                                 (2, '', 'invalid_input', 'input_schema', 'constrain FILE'), errors)
                self.assertEqual(tree(), before)
        self.assertEqual(backend.calls, [])
