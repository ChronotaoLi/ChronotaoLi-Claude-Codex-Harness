"""Task constraints: the operator's complete current constraint on how one unaccepted task is done.

Every change is a content-addressed immutable record in ``task-constraints/``; the ledger's
``task_constraints`` keeps each record in order, plus a digest-bound reference to its file. A
task's current value is its last record's ``summary``; a null summary withdraws it. Registering
voids the task's unsent commander directive in the same save. Nothing here calls a model.
"""
from copy import deepcopy
import re

from . import stops
from .budgets import work_attempts
from .continuation import _identity, _write
from .contracts import TASK_ID
from .recovery import bound_result, run_files, snapshot_digest
from .util import EvidenceError, HarnessError, strict_json_loads

CATEGORY = 'task-constraints'
OPTION = 'constrain FILE'
INPUT_LIMIT = 64 * 1024
REFERENCE_KEYS = frozenset(('artifact', 'artifact_digest'))
ROW_KEYS = frozenset(('id', 'run_id', 'sequence', 'task_id', 'summary', 'previous', 'dispatch_count',
                      'superseded_directive', 'scene')) | REFERENCE_KEYS
IDENTITY = re.compile(CATEGORY + '_[0-9a-f]{64}')
DIGEST = re.compile('[0-9a-f]{64}')


def _valid_fields(task_id, summary):
    return (type(task_id) is str and re.fullmatch(TASK_ID['pattern'], task_id) is not None
            and (summary is None or type(summary) is str and bool(summary.strip())
                 and len(summary) <= 4000 and '\0' not in summary))


@stops.classifies('invalid_input', 'input_schema', data={'option': OPTION})
def read_input(path):
    """The operator file ``{task_id, summary}``: strict JSON of at most 64 KiB."""
    try:
        with open(path, 'rb') as stream:
            raw = stream.read(INPUT_LIMIT + 1)
        if len(raw) > INPUT_LIMIT:
            raise HarnessError('task constraint file exceeds 64 KiB')
        value = strict_json_loads(raw)
    except (OSError, ValueError, RecursionError) as error:
        raise HarnessError('cannot read task constraint JSON') from error
    if not isinstance(value, dict) or set(value) != {'task_id', 'summary'} or not _valid_fields(value['task_id'], value['summary']):
        raise HarnessError('task constraint fields invalid')
    return value


def latest(run, task_id):
    return next((row for row in reversed(run['task_constraints']) if row['task_id'] == task_id), None)


def current(run, task_id):
    """``{id, summary}`` of the task's constraint, or None when it has none or it was withdrawn."""
    row = latest(run, task_id)
    return None if row is None or row['summary'] is None else {'id': row['id'], 'summary': row['summary']}


def voided_directive(run, task_id):
    """The pending directive a constraint on the task voids: the commander's, written for that task."""
    saved = run.get('pending_directive')
    if saved and saved['directive'].get('selected_task') == task_id and 'continuation_rejection_id' not in saved:
        return saved
    return None


def decision_owed(run, task_id):
    """A commander directive for the task was voided and no worker for the task was invoked since."""
    voids = [row for row in run['task_constraints']
             if row['task_id'] == task_id and row['superseded_directive'] is not None]
    if not voids or run.get('pending_directive'):
        return False
    return not any(entry.get('role') == 'worker' and entry.get('task_id') == task_id and entry.get('invoked') is True
                   for entry in run['dispatches'][voids[-1]['dispatch_count']:])


def revision_superseded(run, revision, content):
    """A record voided this revision's directive: the same revision, and the directive and source its plan file ``content`` holds."""
    from .planning import Planner
    source = Planner.revision_source(content)
    return any((row['superseded_directive'] or {}).get('revision') == revision
               and row['superseded_directive']['directive'] == content.get('directive')
               and row['superseded_directive']['source'] == source
               for row in run['task_constraints'])


def publish(context, value):
    """Register ``value`` (from read_input); the appended row, or None when it equals the current value.

    The caller holds the run lock and has applied every registration gate, including the directive
    check before a directive is voided. The record file is written first; one save then appends its
    row and removes the voided directive, which the record keeps as a deep copy.
    """
    run = context.run
    task_id, summary = value['task_id'], value['summary']
    previous = latest(run, task_id)
    if (None if previous is None else previous['summary']) == summary:
        return None
    directive = voided_directive(run, task_id)
    stop = stops.project_ledger(run)
    record = {'run_id': run['id'], 'sequence': len(run['task_constraints']) + 1, 'task_id': task_id,
              'summary': summary, 'previous': None if previous is None else previous['id'],
              'dispatch_count': len(run['dispatches']), 'superseded_directive': deepcopy(directive),
              # Audit only: nothing reads it back.
              'scene': {'status': run['status'],
                        'stop': None if stop is None else {'kind': stop['kind'], 'reason': stop['reason']},
                        'current_task': run.get('current_task'), 'work_attempts': work_attempts(run).get(task_id, 0)}}
    # The load accepts a pending directive its voided copy would fail: refuse before a ledger that no longer loads.
    if not _superseded_valid(run, record):
        raise EvidenceError('待派发指令与作废副本要求的形状不符，不能原样记入任务约束；保留现场',
                            stop=stops.make('evidence', 'runtime_integrity', source={'task_id': task_id}))
    # An identical retry after an interrupted save adopts the same bytes.
    with stops.classify('invalid_input', 'conflicting_retry', data={'option': OPTION}):
        row = _write(context, CATEGORY, record)
    # The registration is the constrain command's terminal result: a later observation failure keeps it.
    with context.publish(terminal=True):
        run['task_constraints'] = [*run['task_constraints'], row]
        if directive is not None:
            run.pop('pending_directive')
    return deepcopy(row)


def _superseded_valid(run, row):
    saved = row['superseded_directive']
    if saved is None:
        return True
    if not isinstance(saved, dict) or set(saved) - {'revision'} != {'directive', 'snapshot_digest', 'source'}:
        return False
    directive = saved['directive']
    # Only the commander writes a directive a constraint voids. The recovery-link checks already held its source
    # to the decide-source shape and to a decide before this row's dispatch_count; its action names the kind.
    return (isinstance(directive, dict) and set(directive) == {'selected_task', 'action', 'instruction'}
            and directive['selected_task'] == row['task_id'] and directive['action'] == 'implement'
            and type(directive['instruction']) is str
            and type(saved['snapshot_digest']) is str and DIGEST.fullmatch(saved['snapshot_digest']) is not None
            and ('revision' not in saved
                 or type(saved['revision']) is int and 1 <= saved['revision'] < len(run['plan_history']))
            and isinstance(saved['source'], dict)
            and saved['source'].get('action') == ('revise' if 'revision' in saved else 'implement'))


@stops.reads_evidence
def validate(context):
    """Load checks: each row's shape, position, task chain and dispatch count, and its record file."""
    run = context.run
    tasks = {task['id'] for task in run['tasks']}
    last, count = {}, 0
    for sequence, row in enumerate(run['task_constraints'], 1):
        if (not isinstance(row, dict) or set(row) != ROW_KEYS
                or type(row['id']) is not str or IDENTITY.fullmatch(row['id']) is None
                or type(row['sequence']) is not int or row['sequence'] != sequence or row['run_id'] != run['id']
                or not _valid_fields(row['task_id'], row['summary']) or row['task_id'] not in tasks
                or type(row['dispatch_count']) is not int or not count <= row['dispatch_count'] <= len(run['dispatches'])):
            raise HarnessError('task constraint row invalid')
        before = last.get(row['task_id'])
        if (row['previous'] != (None if before is None else before['id'])
                or (row['summary'] is None if before is None else row['summary'] == before['summary'])):
            raise HarnessError('task constraint chain invalid')
        if not _superseded_valid(run, row):
            raise HarnessError('task constraint superseded directive invalid')
        record = {key: value for key, value in row.items() if key not in REFERENCE_KEYS}
        stored, _ = bound_result(run_files(context).under(CATEGORY, row['id'] + '.json'), row, '任务约束记录')
        # Canonical JSON keeps true apart from 1, which Python equality does not.
        if (snapshot_digest(stored) != snapshot_digest(record)
                or row['id'] != _identity(CATEGORY, {k: v for k, v in stored.items() if k != 'id'})):
            raise HarnessError('task constraint record disagrees with ledger')
        last[row['task_id']], count = row, row['dispatch_count']
