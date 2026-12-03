"""Durable, task-scoped operator choices, independent of facts and acceptance."""

from . import stops
from .versions import RUN_SCHEMA_VERSION
from .services import RuntimeService
from copy import deepcopy
import hashlib
import json
import re
from os import PathLike
from pathlib import Path
import time

from .contracts import validate_work_core
from .worker_receipts import delivered_work_contract
from .recovery import RECOVERY_BUSY_KEYS, bound_result, returned_result_files, run_files, snapshot_digest
from .runtime_evidence import optional_bytes, read_or_write
from .util import EvidenceError, HarnessError, dump, same_json, write_json


def _text(value, label, limit=4000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or '\0' in value:
        raise HarnessError(f"operator decision {label} must be nonblank text, at most {limit} characters")


def validate_handoff_question(question):
    """Reject new invalid handoffs before their source task can be accepted."""
    _text(question, 'question')


def decision_question(question, kind):
    """Keep an attributable decision gate even when its question is malformed.

    Valid questions keep their identities. Invalid operator questions get a
    bounded notice; the source remains byte-for-byte
    intact and its digest, not the excerpt, binds the operator's answer.
    """
    limit = 80019 if kind == 'worker' else 4000
    try:
        _text(question, 'question', limit)
    except HarnessError:
        if kind not in ('worker', 'handoff', 'commander') or (kind != 'commander' and not isinstance(question, str)):
            raise
        # A non-BMP character expands to twelve ASCII bytes in JSON. Keeping
        # at most 200 source characters leaves room within the 4000-char gate.
        # A commander question may not even be a string: excerpt its JSON.
        excerpt = (json.dumps(question[:200], ensure_ascii=True) if isinstance(question, str)
                   else json.dumps(question, ensure_ascii=True)[:200])
        return (
            "Operator decision required. The original question is blank, contains NUL, "
            f"or exceeds {limit} characters. Read the bound original result "
            "before deciding whether this task may continue. This notice does not "
            "approve any operation or change tool permissions. "
            f"Original question excerpt (JSON-escaped, at most 200 characters): {excerpt}"
        )
    return question


def validate_decision(value):
    if not isinstance(value, dict) or set(value) != {'schema_version', 'request_id', 'task_id', 'decision', 'summary'}:
        raise HarnessError('operator decision fields invalid')
    if type(value['schema_version']) is not int or value['schema_version'] != 1:
        raise HarnessError('operator decision schema_version must be 1')
    for key in ('request_id', 'task_id', 'summary'):
        _text(value[key], key, 4000 if key == 'summary' else 120)
    if value['decision'] not in ('continue', 'stop'):
        raise HarnessError('operator decision must be continue or stop')
    return deepcopy(value)


def read_decision(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise HarnessError('duplicate operator decision field')
            result[key] = value
        return result
    try:
        with Path(path).open('rb') as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise HarnessError('operator decision exceeds 64 KiB')
        return validate_decision(json.loads(raw, object_pairs_hook=unique))
    except (OSError, ValueError, UnicodeError) as error:
        raise HarnessError(f'cannot read operator decision JSON: {error}') from error


class DecisionRecovery(RuntimeService):
    def _decision_source(self, request):
        source = request['source']
        if not isinstance(source, dict) or set(source) != {'artifact', 'artifact_digest', 'dispatch_id'}:
            raise HarnessError('decision source fields invalid')
        dispatch_id = source.get('dispatch_id')
        entries = [d for d in self.context.run['dispatches'] if d.get('id') == dispatch_id]
        if len(entries) != 1:
            raise HarnessError('decision source dispatch unknown')
        entry = entries[0]
        if entry.get('invoked', True) is not True:
            raise HarnessError('decision source model was not invoked')
        expected = self.context.directory / 'dispatches' / dispatch_id / 'returned-result.json'
        if source.get('artifact') != str(expected) or not source.get('artifact_digest'):
            raise HarnessError('decision source reference invalid')
        result, _ = bound_result(returned_result_files(self.context, dispatch_id), source, 'decision source ')
        if request['kind'] in ('worker', 'handoff'):
            if entry.get('role') != 'worker' or entry.get('kind') != 'implement' or entry.get('task_id') != request['source_task_id']:
                raise HarnessError('decision worker source identity invalid')
            validate_work_core(result, delivered_work_contract(self.context.run, self.context.directory, dispatch_id),
                               self.context.state)
            if request['kind'] == 'worker':
                if (request['task_id'] != request['source_task_id'] or result['status'] != 'blocked'
                        or result['blocker_kind'] != 'operator'
                        or request['question'] != decision_question('\n'.join(result['blockers']), 'worker')):
                    raise HarnessError('decision request does not match operator blocker')
            else:
                matches = [r for r in result.get('decision_requests', []) if r.get('id') == request['request_key']]
                if (result['status'] != 'completed' or request['source_task_id'] not in self.context.run['accepted']
                        or self.context.run['accepted'][request['source_task_id']].get('worker_source') != source
                        or self.context.run['accepted'][request['source_task_id']].get('decision_requests') != result.get('decision_requests', [])
                        or len(matches) != 1 or matches[0].get('task_id') != request['task_id']
                        or decision_question(matches[0].get('question'), 'handoff') != request['question']):
                    raise HarnessError('handoff decision is not bound to accepted worker request')
                tasks = {t['id']: t for t in self.context.run['tasks']}
                seen, pending = set(), list(tasks[request['task_id']]['depends_on'])
                while pending:
                    ident = pending.pop()
                    if ident not in seen:
                        seen.add(ident)
                        pending.extend(tasks[ident]['depends_on'])
                if request['source_task_id'] not in seen:
                    raise HarnessError('handoff target must depend on source task')
        elif request['kind'] == 'commander':
            # An ask is a veto read from its identity and action alone.
            if entry.get('role') != 'commander' or entry.get('kind') != 'decide' or entry.get('task_id') != request['source_task_id']:
                raise HarnessError('decision commander source identity invalid')
            if (not isinstance(result, dict) or result.get('task_id') != request['source_task_id']
                    or result.get('dispatch_id') != dispatch_id or result.get('action') != 'ask'
                    or decision_question(result.get('reason'), 'commander') != request['question']):
                raise HarnessError('decision source is not commander ask')
        else:
            raise HarnessError('unknown decision request kind')
        return result

    def _decision_identity(self, request):
        return 'request_' + snapshot_digest({k: request[k] for k in
            ('run_id', 'task_id', 'source_task_id', 'kind', 'source', 'question', 'request_key')})

    def _written_decision_artifact(self, record):
        """Recover the prior artifact and its bytes, if any, or reject a conflicting retry."""
        artifact = self.context.directory / 'decisions' / (record['id'] + '.json')
        raw = optional_bytes(run_files(self.context), ('decisions', artifact.name), {'artifact': str(artifact)})
        if raw is None:
            return None, None
        try:
            old = json.loads(raw)
        except (ValueError, UnicodeError) as error:
            raise HarnessError('unregistered decision artifact damaged') from error
        if not isinstance(old, dict) or not same_json(
                {k: v for k, v in old.items() if k != 'recorded_at'},
                {k: v for k, v in record.items() if k != 'recorded_at'}):
            raise HarnessError('immutable decision artifact conflict', stop=stops.make("invalid_input", "conflicting_retry", data={"option": "--operator-decision"}))
        return old, raw

    def _decision_artifact(self, record, category):
        artifact = self.context.directory / 'decisions' / (record['id'] + '.json')
        old, raw = self._written_decision_artifact(record)
        if old is not None:
            record = old
        else:
            write_json(artifact, record)
            raw = run_files(self.context).read(('decisions', artifact.name), limit=None).evidence({'artifact': str(artifact)})
        row = {**deepcopy(record), 'artifact': str(artifact), 'artifact_digest': hashlib.sha256(raw).hexdigest()}
        self.context.event(category, **{k: v for k, v in row.items() if k != 'run_id'})
        return row

    def register_decision_request(self, task_id, source_task_id, kind, source, question, request_key='', consume=None):
        """Register one request; ``consume=(key, veto, entry_marks)`` lands a commander ask in the same save.

        Every check and the request file come first; the row, the receipt
        removal and the dispatch entry's verdict are published together.
        """
        self.decision_context()
        question = decision_question(question, kind)
        with stops.classify('runtime_failure', 'invariant'):  # registered questions are normalized first
            _text(question, 'question', 80019 if kind == 'worker' else 4000)
        if not isinstance(request_key, str) or len(request_key) > 96 or '\0' in request_key:
            raise HarnessError('decision request key invalid')
        tasks = {t['id'] for t in self.context.run['tasks']}
        if task_id not in tasks | {'final'}:
            raise HarnessError('decision target must be an unaccepted task or final')
        record = dict(run_id=self.context.run['id'], task_id=task_id, source_task_id=source_task_id,
                      kind=kind, source=deepcopy(source), question=question, request_key=request_key)
        self._decision_source(record)
        record['id'] = self._decision_identity(record)
        for old in self.context.run.get('decision_requests', []):
            if old['id'] == record['id']:
                if consume is not None and consume[0] in self.context.run['commander_receipts']:
                    raise HarnessError('commander question registered but its receipt remains; preserve evidence')
                return deepcopy(old)
        if task_id in self.context.run['accepted']:
            raise HarnessError('decision target already accepted')
        if kind == 'worker':
            feedback = self.context.run.get('feedback') or {}
            if (self.context.run.get('current_task') != task_id or feedback.get('task_id') != task_id
                    or feedback.get('worker_artifact') != source['artifact']
                    or feedback.get('worker_artifact_digest') != source['artifact_digest']):
                raise HarnessError('operator request does not match current worker feedback')
        if kind in ('worker', 'commander'):
            position = next(i for i, d in enumerate(self.context.run['dispatches']) if d['id'] == source['dispatch_id'])
            if any(d.get('invoked', True) for d in self.context.run['dispatches'][position + 1:]):
                raise HarnessError('cannot register stale decision source after model invocation')
        if self.context.run.get('status') in ('completed', 'abandoned'):
            raise HarnessError('terminal run cannot request decisions')
        record.update(sequence=len(self.context.run.get('decision_requests', [])) + 1,
                      dispatch_count=len(self.context.run['dispatches']), recorded_at=time.time())
        receipt = None
        if consume is not None:
            receipt = self.context.run['commander_receipts'][consume[0]]
            if receipt['dispatch_id'] != source['dispatch_id']:
                raise HarnessError('commander question does not match its receipt')
        row = self._decision_artifact(record, 'operator_decision_requested')
        self.context.run['decision_requests'].append(row)
        if consume is not None:
            key, veto, marks = consume
            self.context.run['commander_receipts'].pop(key)
            entry = next(d for d in self.context.run['dispatches'] if d['id'] == receipt['dispatch_id'])
            if veto is not None:
                entry.update(status='invalid_asked', error=veto)
            entry.update(marks or {})
        self.context.save()
        if consume is not None and consume[1] is not None:
            self.services.receipts.observe_invalid(entry)
        return deepcopy(row)

    def decision_context(self):
        try:
            return self._decision_context()
        except (KeyError, TypeError, IndexError, AttributeError) as error:
            raise HarnessError('malformed operator decision ledger; preserve evidence') from error

    def _decision_context(self):
        requests, responses = self.context.run.get('decision_requests', []), self.context.run.get('operator_decisions', [])
        if not isinstance(requests, list) or not isinstance(responses, list):
            raise HarnessError('decision ledger must contain arrays')
        if self.context.run['schema_version'] != RUN_SCHEMA_VERSION:
            raise HarnessError(f'decision ledger requires schema {RUN_SCHEMA_VERSION}')
        records, ids = [], set()
        for category, rows in (('request', requests), ('response', responses)):
            for sequence, row in enumerate(rows, 1):
                if not isinstance(row, dict) or not isinstance(row.get('id'), str) or row['id'] in ids:
                    raise HarnessError('decision ledger identity invalid')
                ids.add(row['id'])
                if row.get('artifact') != str(self.context.directory / 'decisions' / (row['id'] + '.json')) or not row.get('artifact_digest'):
                    raise HarnessError('decision artifact reference invalid')
                prefix = 'request_' if category == 'request' else 'decision_'
                if not re.fullmatch(prefix + r'[0-9a-f]{64}', row['id']):
                    raise HarnessError('decision ledger identity invalid')
                files = run_files(self.context).under('decisions', row['id'] + '.json')
                record, _ = bound_result(files, row, 'operator decision ')
                expected = {k: v for k, v in row.items() if k not in ('artifact', 'artifact_digest')}
                if not same_json(record, expected) or type(record.get('sequence')) is not int or record.get('sequence') != sequence:
                    raise HarnessError('decision artifact disagrees with ledger')
                if category == 'request':
                    if record.get('run_id') != self.context.run['id'] or record['id'] != self._decision_identity(record):
                        raise HarnessError('decision request identity invalid')
                    if record['task_id'] not in {t['id'] for t in self.context.run['tasks']} | {'final'}:
                        raise HarnessError('decision target unknown')
                    count = record.get('dispatch_count')
                    if type(count) is not int or not 0 <= count <= len(self.context.run['dispatches']):
                        raise HarnessError('decision dispatch boundary invalid')
                    if not isinstance(record['request_key'], str) or len(record['request_key']) > 96:
                        raise HarnessError('decision request key invalid')
                    _text(record['question'], 'question', 80019 if record['kind'] == 'worker' else 4000)
                    self._decision_source(record)
                    records.append(deepcopy(row))
                else:
                    value = validate_decision({k: record[k] for k in ('schema_version', 'request_id', 'task_id', 'decision', 'summary')})
                    request = next((r for r in records if r['id'] == value['request_id']), None)
                    if (request is None or request['task_id'] != value['task_id'] or record['id'] != self._response_id(value)
                            or type(record.get('dispatch_count')) is not int
                            or not request['dispatch_count'] <= record['dispatch_count'] <= len(self.context.run['dispatches'])):
                        raise HarnessError('operator response request linkage invalid')
        latest = {r['request_id']: r for r in responses}
        return [{**r, 'response': deepcopy(latest.get(r['id']))} for r in records]

    @stops.reads_evidence
    def validate_decision_links(self):
        self.decision_context()

    def pending_decision(self, task_id):
        return next((r for r in self.decision_context() if r['task_id'] == task_id
                     and (r['response'] is None or r['response']['decision'] == 'stop')), None)

    def _response_id(self, value):
        return 'decision_' + snapshot_digest({'run_id': self.context.run['id'], 'response': value})

    def _prepare_decision(self, value):
        records = self.decision_context()
        if self.context.run.get('status') in ('completed', 'abandoned'):
            raise HarnessError('terminal run rejects operator decisions', stop=stops.make("invalid_input", "run_state", data={"status": self.context.run.get("status")}))
        request = next((r for r in records if r['id'] == value['request_id']), None)
        if request is None or request['task_id'] != value['task_id'] or value['task_id'] in self.context.run['accepted']:
            raise HarnessError('operator decision request unknown or task accepted', stop=stops.make("invalid_input", "stale_request", data={"option": "--operator-decision"}))
        active = [key for key in RECOVERY_BUSY_KEYS if self.context.run.get(key)]
        if active:
            raise HarnessError('pending lifecycle gates reject operator decisions: ' + ', '.join(active), stop=stops.make("invalid_input", "run_state", data={"status": self.context.run.get("status")}))
        boundary = request['response']['dispatch_count'] if request['response'] else request['dispatch_count']
        if any(d.get('invoked', True) and (request['kind'] != 'handoff'
                   or d.get('task_id') == request['task_id'])
               for d in self.context.run['dispatches'][boundary:]):
            raise HarnessError('operator decision request stale after subsequent model invocation', stop=stops.make("invalid_input", "stale_request", data={"option": "--operator-decision"}, source={"request_id": value["request_id"]}))
        ident = self._response_id(value)
        if any(r['id'] == ident for r in self.context.run.get('operator_decisions', [])):
            if request['response'] and request['response']['id'] == ident:
                return None
            raise HarnessError('operator decision was superseded; provide a new explicit summary', stop=stops.make("invalid_input", "stale_request", data={"option": "--operator-decision"}, source={"request_id": value["request_id"]}))
        return {**value, 'id': ident, 'sequence': len(self.context.run.get('operator_decisions', [])) + 1,
                'dispatch_count': len(self.context.run['dispatches']), 'recorded_at': time.time()}

    def prepare_operator_decision(self, path):
        return self._prepare_decision(read_decision(path))

    def prepare_operator_decisions(self, paths, values=None):
        """Validate an entire submission before creating any decision artifacts.

        ``values`` are the answers resume already read and parsed: one read per file.
        """
        if values is None:
            if isinstance(paths, (str, PathLike)):
                paths = [paths]
            values = [read_decision(path) for path in paths]
        if not values:
            raise HarnessError('operator decision batch must not be empty', stop=stops.make("invalid_input", "input_schema", data={"option": "--operator-decision"}))
        if len({value['request_id'] for value in values}) != len(values):
            raise HarnessError('duplicate operator decision request in batch', stop=stops.make('invalid_input', 'input_schema', data={'option': '--operator-decision'}))
        records = []
        for value in values:
            record = self._prepare_decision(value)
            if record is not None:
                record['sequence'] += len(records)
                records.append(record)
        return values, records

    def commit_resume_inputs(self, records, *, scope_added=(), adopted=None, limit_raise=None, plan_approval=None):
        """Prewrite immutable answers and audit the boundary, then publish the answers, the
        widened boundary, configuration adoption, limit increase and plan approval in one ledger save.

        All or nothing: every commit holds all old or all new values, and a
        failed save restores them in memory. Orphan answer artifacts from an interrupted
        prewrite are harmless and are reused on retry. No model may run before this
        method has returned successfully.
        """
        prepared_records = []
        seen = set()
        for record in records:
            value = validate_decision({k: record[k] for k in
                ('schema_version', 'request_id', 'task_id', 'decision', 'summary')})
            if value['request_id'] in seen:
                raise HarnessError('duplicate operator decision request in batch', stop=stops.make('invalid_input', 'input_schema', data={'option': '--operator-decision'}))
            seen.add(value['request_id'])
            prepared = self._prepare_decision(value)
            if prepared is None:
                continue
            prepared['sequence'] += len(prepared_records)
            if any(record.get(k) != prepared[k] for k in prepared if k != 'recorded_at'):
                raise HarnessError('prepared operator decision changed')
            prepared_records.append(record)
        # A conflicting retry (answers resubmitted in another order) is refused before
        # any file is written, so the original order still matches afterwards.
        for record in prepared_records:
            self._written_decision_artifact(record)
        rows = [self._decision_artifact(record, 'operator_decision_recorded')
                for record in prepared_records]
        run = self.context.run
        added = [pattern for pattern in scope_added if pattern not in run['scope']] if scope_added else []
        if added:
            # Audit first: an interruption must not leave an unaudited boundary.
            self.context.event('scope_extended', added=added, scope=[*run['scope'], *added])
        if not rows and not added and adopted is None and limit_raise is None and plan_approval is None:
            return
        old = {key: run[key] for key in ('operator_decisions', 'scope', 'adopted_config', 'limit_raises', 'plan_approvals') if key in run}
        run['operator_decisions'] = [*run.get('operator_decisions', []), *rows]
        if added:
            run['scope'] = [*run['scope'], *added]
        if adopted is not None:
            run['adopted_config'] = adopted
        if limit_raise is not None:
            run['limit_raises'] = [*run['limit_raises'], limit_raise]
        if plan_approval is not None:
            run['plan_approvals'] = [*run['plan_approvals'], plan_approval]
        try:
            self.context.save()
        except BaseException:
            run.update(old)
            self.context.store.discard_attempt()
            raise

    def _decision_index(self, records):
        # Navigation only: validation of every ledger/source precedes projection.
        # Content addressing preserves references from earlier dispatches.
        value = {'version': 1, 'requests': records,
                 'responses': self.context.run.get('operator_decisions', [])}
        raw = (dump(value) + '\n').encode('utf-8')
        digest = hashlib.sha256(raw).hexdigest()
        folder = self.context.directory / 'decisions' / 'indexes'
        artifact = folder / (digest + '.json')
        files = run_files(self.context)
        parts = ('decisions', 'indexes', artifact.name)
        source = {'artifact': str(artifact)}
        try:
            actual = read_or_write(files, parts, artifact, value)
        except EvidenceError as error:
            expected_folder = Path(files.path).joinpath(*files.prefix, *parts[:-1])
            message = ('decision index changed' if folder == expected_folder
                       else 'decision index directory is a symlink or differs from the run directory')
            raise EvidenceError(f'{message}: {error}', stop=error.stop) from error
        except OSError as error:
            raise HarnessError('cannot write decision index',
                               stop=stops.make('runtime_failure', 'io', data={'error_type': type(error).__name__})) from error
        with stops.evidence_reads(source=source):
            if actual != raw:
                raise HarnessError('decision index changed')
        return {'artifact': str(artifact), 'artifact_digest': digest, 'count': len(records)}

    def decision_packet(self, packet, *, task_id=None, role=None, kind=None):
        records = self.decision_context()
        if not records:
            return packet
        task = packet.get('task', {})
        task_id = task_id or packet.get('task_id') or (task.get('id') if isinstance(task, dict) else None)
        relevant = None if kind in ('decide', 'final_review') or task_id == 'final' else {task_id}
        selected = [r for r in records if relevant is None or r['task_id'] in relevant]
        # Share an excerpt allowance instead of multiplying full questions and
        # 4000-character answers by the number of decisions. Choices and IDs
        # remain explicit; all originals and superseded answers are retrievable.
        limit = min(500, 4000 // max(1, 2 * len(selected)))
        decisions = []
        for request in selected:
            projected = {k: deepcopy(request[k]) for k in
                         ('id', 'task_id', 'source_task_id', 'kind', 'source')}
            projected.update(question=request['question'][:limit],
                             question_truncated=len(request['question']) > limit,
                             response=None)
            if request['response'] is not None:
                response = request['response']
                projected['response'] = {k: response[k] for k in ('id', 'decision')}
                projected['response'].update(summary=response['summary'][:limit],
                                             summary_truncated=len(response['summary']) > limit)
            decisions.append(projected)
        # Navigation semantics live in shared RULES; an unrelated task gets only the index.
        listed = {'operator_decisions': decisions} if decisions else {}
        return {**packet, **listed, 'operator_decision_index': self._decision_index(records)}
