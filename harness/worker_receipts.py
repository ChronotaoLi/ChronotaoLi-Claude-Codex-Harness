"""Durable worker handoff: immutable returned candidates, replayable local gates."""
from copy import deepcopy
from fnmatch import fnmatchcase
import hashlib
import json
from pathlib import Path
import re

from . import git, stops
from .contracts import judge_work, validate_work_core
from .recovery import bound_result, evidence_path, returned_result_files, run_files, snapshot_digest
from .services import RuntimeService
from .state_files import StateFiles, StateReadError
from .util import EvidenceError, HarnessError, json_bytes, same_json, write_json
from .worker_returns import NO_WORKER_OUTPUT, inspect_return, validate_return_evidence, worker_evidence_files

# Worker inputs live beside the dispatch as immutable files; the ledger keeps
# their paths and SHA256.
INPUTS = {'packet': 'packet.json', 'schema': 'schema.json'}


def _handoff_evidence(outcome, source):
    """Keep read failures on the handoff path, outside provider return judgment."""
    try:
        return outcome.evidence(source)
    except (EvidenceError, StateReadError) as error:
        error.worker_handoff_read = True
        raise


@stops.reads_evidence
def read_input(directory, dispatch_id, name, artifact, digest, label):
    """Read one published dispatch input after checking its path, file type and SHA256."""
    if (not isinstance(dispatch_id, str) or dispatch_id in ('', '.', '..')
            or '/' in dispatch_id or '\0' in dispatch_id):
        raise HarnessError(f'{label} dispatch identity invalid; preserve evidence')
    job = Path(directory) / 'dispatches' / dispatch_id
    path = job / name
    if artifact != str(path) or not isinstance(digest, str):
        raise HarnessError(f'{label} reference invalid; preserve evidence')
    raw = worker_evidence_files(job).read((name,), limit=None).evidence({'artifact': str(path)})
    if hashlib.sha256(raw).hexdigest() != digest:
        raise HarnessError(f'{label} artifact changed; preserve evidence: {path}')
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError) as error:
        raise HarnessError(f'{label} artifact is not valid JSON; preserve evidence') from error
    if not isinstance(value, dict):
        raise HarnessError(f'{label} artifact must be an object; preserve evidence')
    return value


def read_worker_input(directory, entry, intent, field):
    return read_input(directory, entry['id'], INPUTS[field], intent.get(field + '_artifact'),
                      intent.get(field + '_artifact_digest'), f'worker {field}')


def publish_input(context, dispatch_id, name, value, label):
    """Write and verify one immutable dispatch input before any accounting: its path and SHA256.

    The caller mutates budgets, the receipt intent and invoked only after this
    returns, then saves them together. A failed write therefore charges nothing;
    an unreferenced file left by an interruption is ignored by later dispatches.
    """
    path = context.directory / 'dispatches' / dispatch_id / name
    raw = json_bytes(value)
    source = {'artifact': str(path)}
    files = run_files(context).under('dispatches', dispatch_id)
    probe = files.probe((name,)).or_local_io()
    if probe.state != 'present' and not (probe.state == 'absent' and probe.step.leaf):
        probe.evidence(source)
    try:
        if probe.state == 'absent' and probe.step.leaf:
            write_json(path, value)
    except OSError as error:
        raise HarnessError(f'cannot publish {label} before invocation; no budget was charged: {error}', stop=stops.make("runtime_failure", "io", data={"error_type": type(error).__name__})) from error
    if files.read((name,), limit=None).evidence(source) != raw:
        raise EvidenceError(f'{label} artifact conflict; preserve evidence',
                            stop=stops.make("evidence", "runtime_integrity", source=source))
    return {'artifact': str(path), 'artifact_digest': hashlib.sha256(raw).hexdigest()}


class WorkerReceipts(RuntimeService):
    def publish_inputs(self, entry, schema, packet):
        """Publish the immutable worker inputs (``publish_input``) before any accounting."""
        key = f"worker:{entry['kind']}:{entry['task_id']}"
        if key in self.context.run['worker_receipts']:
            raise HarnessError('worker receipt already active')
        inputs = {}
        for field, value in (('packet', packet), ('schema', schema)):
            published = publish_input(self.context, entry['id'], INPUTS[field], value, f'worker {field}')
            inputs[field + '_artifact'] = published['artifact']
            inputs[field + '_artifact_digest'] = published['artifact_digest']
        return inputs

    def prepare_intent(self, entry, inputs, *, digest, attempt):
        """Build the worker receipt before the dispatcher publishes its accounting."""
        job = self.context.directory / 'dispatches' / entry['id']
        return {'dispatch_id': entry['id'], 'artifact': str(job / 'returned-result.json'),
                'seal': str(job / 'worker-seal.json'), **deepcopy(inputs),
                'snapshot_digest': digest, 'attempt': attempt, 'phase': 'invoking'}

    def _seal_files(self, receipt):
        files = run_files(self.context).under('dispatches', receipt['dispatch_id'])
        artifact = evidence_path(files.under('returned-result.json'), receipt)
        evidence_path(files.under('worker-seal.json'), {'artifact': receipt.get('seal')})
        return artifact.parent, files

    def seal(self, entry, result):
        self.context.ensure_exited()
        outcome = entry.get('process_outcome')
        if outcome and (outcome.get('exit_code') != 0 or not outcome.get('evidence_complete') or not outcome.get('exit_confirmed') or outcome.get('termination_reason') != 'normal'):
            raise HarnessError('worker process did not return complete normal exit evidence')
        key = f"worker:{entry['kind']}:{entry['task_id']}"
        receipt = self.context.run['worker_receipts'][key]
        job, files = self._seal_files(receipt)
        sources = {}
        names = ('response.json', 'process.stdout', 'process.stderr', 'provider-result.json', 'process.outcome.json')
        for name in names:
            source = {'artifact': str(job / name)}
            outcome = files.digest((name,))
            if outcome.state == 'absent' and outcome.step.leaf:
                continue
            _handoff_evidence(outcome, source)
            sources[name] = outcome.digest

        pending = [('commands',)]
        while pending:
            directory = pending.pop()
            listing = files.entries(directory)
            if directory == ('commands',) and listing.state == 'absent' and listing.step.leaf:
                continue
            if listing.state != 'listed':
                _handoff_evidence(listing, {'artifact': str(job.joinpath(*directory))})
            for name, kind in listing.entries:
                components = (*directory, name)
                if kind == 'dir':
                    pending.append(components)
                    continue
                outcome = files.digest(components)
                _handoff_evidence(outcome, {'artifact': str(job.joinpath(*components))})
                sources['/'.join(components)] = outcome.digest
        candidate_digest = snapshot_digest(self.context.snapshot())
        # Read after the candidate, so a commit during the snapshot is caught here: a seal binding
        # another HEAD could never be handed off, so such a return stays unsealed and is abandoned.
        head = git.head(self.context.worktree, binding=self.context.run['worktree_binding'])
        if head != self.context.run['expected_head']:
            raise HarnessError('worker call left HEAD different from the checkpoint; result not sealed')
        record = {'dispatch_id': entry['id'], 'task_id': entry['task_id'],
                  'intent': deepcopy(entry['worker_receipt']), 'result': deepcopy(result),
                  'result_digest': snapshot_digest(result), 'sources': sources,
                  'candidate_digest': candidate_digest, 'head': head,
                  'git_binding': deepcopy(self.context.run['worktree_binding']),
                  'process': {field: deepcopy(entry.get(field)) for field in
                              ('exit_confirmed', 'process_state', 'process_outcome', 'pgid')}}
        path = job / ('worker-seal.' + snapshot_digest(record) + '.json')
        if self.seal_path(receipt) is not None:
            raise HarnessError('worker seal already exists; refusing replacement')
        write_json(path, record)
        outcome = files.digest((path.name,))
        _handoff_evidence(outcome, {'artifact': str(path)})
        receipt['seal_digest'] = outcome.digest
        receipt['phase'] = 'sealed'
        self.context.save()

    def seal_path(self, receipt):
        job, files = self._seal_files(receipt)
        listing = files.entries()
        source = {'artifact': str(job)}
        if listing.state != 'listed':
            _handoff_evidence(listing, source)
        paths = [job / name for name, _ in listing.entries if fnmatchcase(name, 'worker-seal.*.json')]
        if len(paths) > 1:
            raise EvidenceError('conflicting immutable worker seals',
                                stop=stops.make("evidence", "runtime_integrity", source=source))
        return paths[0] if paths else None

    def entry(self, receipt):
        matches = [e for e in self.context.run['dispatches'] if e['id'] == receipt.get('dispatch_id')]
        if len(matches) != 1:
            raise HarnessError('worker receipt dispatch identity missing or ambiguous')
        return matches[0]

    def delivered_contract(self, entry, intent):
        """Return the exact contract delivered to a worker: both immutable inputs, checked by SHA256."""
        read_worker_input(self.context.directory, entry, intent, 'packet')
        return read_worker_input(self.context.directory, entry, intent, 'schema')

    def can_redo_direct_cancellation(self, task_id):
        """An explicit resume can redo the last charged direct call once it has no return."""
        entry = next((d for d in reversed(self.context.run["dispatches"])
                      if d.get("invoked") is True and d.get("role") in ("worker", "commander", "reviewer")), {})
        if (entry.get("direct_worker_cancelled") is not True or entry["task_id"] != task_id
                or entry.get("worker_receipt_consumed") != "provider_failure"
                or entry.get("attempt_exemption")):
            return False
        evidence = entry["worker_return_evidence"]
        outcome_digest = hashlib.sha256(json_bytes(entry["process_outcome"])).hexdigest()
        return (evidence["reason"] == NO_WORKER_OUTPUT
                and evidence["sources"]["process.outcome.json"] == outcome_digest)

    @stops.reads_evidence
    def validate_links(self):
        receipts = self.context.run['worker_receipts']
        if not isinstance(receipts, dict) or len(receipts) > 1:
            raise HarnessError('invalid/conflicting worker receipts')
        if receipts and any(self.context.run.get(field) for field in ('pending_task', 'pending_acceptance', 'pending_post_accept', 'pending_continuation', 'pending_revision', 'review_receipts', 'commander_receipts')):
            raise HarnessError('active worker receipt conflicts with another handoff')
        for entry in self.context.run['dispatches']:
            if not isinstance(entry, dict):
                raise HarnessError('invalid worker dispatch entry')
            if "direct_worker_cancelled" in entry:
                outcome = entry.get("process_outcome")
                if (entry["direct_worker_cancelled"] is not True or entry.get("role") != "worker"
                        or entry.get("kind") != "implement" or entry.get("invoked") is not True
                        or entry.get("exit_confirmed") is not True or not isinstance(outcome, dict)
                        or type(outcome.get("started")) is not bool
                        or (outcome.get("started"), outcome.get("startup_state")) not in (
                            (True, "started"), (False, "not_started"))
                        or outcome.get("exit_confirmed") is not True
                        or outcome.get("evidence_complete") is not True
                        or outcome.get("termination_reason") != "cancelled"):
                    raise HarnessError("invalid direct worker cancellation provenance")
            if entry.get('role') != 'worker' or not entry.get('invoked'):
                continue
            intent = entry.get('worker_receipt')
            if (not isinstance(intent, dict) or intent.get('dispatch_id') != entry['id']
                    or type(intent.get('attempt')) is not int or intent['attempt'] < 1
                    or intent.get('phase') != 'invoking'):
                raise HarnessError('missing mandatory worker receipt linkage')
            packet = read_worker_input(self.context.directory, entry, intent, 'packet')
            if entry.get("direct_worker_cancelled") and (
                    packet.get("instruction", "") is not None or packet.get("feedback")):
                raise HarnessError("direct worker cancellation conflicts with delivered worker input")
            contract = read_worker_input(self.context.directory, entry, intent, 'schema')
            job = self.context.directory / 'dispatches' / entry['id']
            evidence = entry.get('worker_return_evidence')
            if evidence is not None:
                validate_return_evidence(job, evidence)
            if entry.get('worker_receipt_consumed') == 'provider_failure' and (
                    evidence is None or evidence['state'] != 'retryable'):
                raise HarnessError('worker provider failure lacks retry evidence')
            if evidence is not None and evidence['state'] == 'retryable' and entry.get('worker_receipt_consumed') not in (None, 'provider_failure'):
                raise HarnessError('worker retry evidence has another outcome')
            if evidence is not None and evidence['state'] == 'invalid' and (
                    entry.get('worker_receipt_consumed') != 'result_rejected' or entry.get('status') != 'invalid'):
                raise HarnessError('worker invalid-output evidence lacks its rejection')
            if intent.get('artifact') != str(job / 'returned-result.json') or intent.get('seal') != str(job / 'worker-seal.json'):
                raise HarnessError('worker intent paths invalid')
            properties = contract.get('properties', {})
            if (not isinstance(properties, dict)
                    or properties.get('task_id') != {'type': 'string', 'enum': [entry['task_id']]}
                    or properties.get('dispatch_id') != {'type': 'string', 'enum': [entry['id']]}):
                raise HarnessError('worker delivered contract identity invalid')
            key = f"worker:{entry['kind']}:{entry['task_id']}"
            active = receipts.get(key)
            if not entry.get('worker_receipt_consumed') and (not active or active.get('dispatch_id') != entry['id']):
                raise HarnessError('missing active worker receipt')
        for key, receipt in receipts.items():
            if not isinstance(key, str) or not isinstance(receipt, dict):
                raise HarnessError('invalid worker receipt')
            entry = self.entry(receipt)
            if entry.get('role') != 'worker' or entry.get('invoked') is not True:
                raise HarnessError('worker receipt references non-invoked worker')
            job = self.context.directory / 'dispatches' / entry['id']
            if (any(receipt.get(field) != entry['worker_receipt'].get(field) for field in entry['worker_receipt'] if field != 'phase')
                    or key != f"worker:{entry['kind']}:{entry['task_id']}" or
                    receipt.get('artifact') != str(job / 'returned-result.json') or
                    receipt.get('seal') != str(job / 'worker-seal.json') or
                    entry.get('worker_receipt_consumed')):
                raise HarnessError('invalid worker receipt identity')

    def pending(self):
        """Judge an unsealed worker receipt: the one code for a failed call and its replay.

        An unconfirmed exit stops before any judgment and before the error handler,
        so the dispatch entry keeps its own failure text. A failed judgment records
        its text only on an entry that has none, then saves (with any verdict
        ``_pending`` set for a returned or unknown output).
        """
        self.context.ensure_exited()
        try:
            return self._pending()
        except StateReadError:
            # A filesystem failure is neither a verdict nor a reason to update the receipt.
            raise
        except HarnessError as error:
            receipts = self.context.run['worker_receipts']
            receipt = next(iter(receipts.values())) if isinstance(receipts, dict) and len(receipts) == 1 else None
            if isinstance(receipt, dict):
                matches = [e for e in self.context.run['dispatches']
                           if isinstance(e, dict) and e.get('id') == receipt.get('dispatch_id')]
                if len(matches) == 1:
                    if not matches[0].get('error'):
                        matches[0].update(status='failed', error=str(error))
                    self.context.save()
            raise

    def _pending(self):
        self.context.ensure_exited()
        self.validate_links()
        if not self.context.run['worker_receipts']:
            return None
        key, receipt = next(iter(self.context.run['worker_receipts'].items()))
        entry = self.entry(receipt)
        if self.seal_path(receipt) is None:
            job = Path(receipt['artifact']).parent
            # Classify first; the entry changes only when the verdict is published.
            evidence = entry.get('worker_return_evidence')
            with stops.evidence_reads(source={"dispatch_id": entry["id"], "task_id": entry["task_id"]}):
                if evidence is None:
                    evidence = inspect_return(job)
                else:
                    validate_return_evidence(job, evidence)
            if evidence['state'] == 'retryable':
                from .provider_failures import EXEMPT
                error = HarnessError(entry.get('error') or 'Worker invocation requires a fresh attempt: ' + evidence['reason'])
                exemption = None
                if evidence['provider']['code'] in EXEMPT:
                    # Bound to the envelope the verdict read; rechecked at load and before every dispatch.
                    exemption = {'basis': 'provider_error', 'code': evidence['provider']['code'],
                                 'artifact': str(job / 'process.stdout'),
                                 'artifact_digest': evidence['sources']['process.stdout']}
                # Classification, exemption, failure provenance and receipt retirement
                # share one commit, whether judged at once or on replay after a crash.
                self.reject(key, error, 'provider_failure', evidence=evidence, exemption=exemption)
                return None
            if evidence['state'] == 'invalid':
                # A complete output that is not a decodable object result is an
                # invalid delivery, whether or not the controller crashed first.
                self.reject(key, HarnessError('worker output invalid: ' + evidence['reason']), 'result_rejected',
                            status='invalid', evidence=evidence, invalid_output={
                                'artifact': str(job / 'process.stdout'),
                                'artifact_digest': evidence['sources']['process.stdout']})
                return None
            # The stop reason is saved with this evidence (pending's error handler).
            entry['worker_return_evidence'] = evidence
            raise HarnessError('worker return interrupted before immutable seal; ' + evidence['reason'] +
                               '; preserve evidence; automatic retry forbidden', stop=stops.make("evidence", "unsealed_return" if evidence["state"] == "returned" else "unsealed_unknown", data={"return_reason": stops.bounded(evidence["reason"])}, source={"dispatch_id": entry["id"], "task_id": entry["task_id"]}))
        return key

    def finish(self, key, task):
        try:
            return self._finish(key, task)
        except HarnessError as error:
            if not isinstance(error, StateReadError):
                self.services.receipts.record_receipt_error(self.context.run['worker_receipts'].get(key), error)
            raise

    @stops.reads_evidence
    def sealed_record(self, receipt):
        """Read the immutable seal: path, bound digest (once bound), structure and content name.

        Identity, process facts and source files are checked by ``_finish`` only;
        callers after it rely on the digest it bound to read the same record.
        """
        path = self.seal_path(receipt)
        if path is None:
            raise HarnessError('worker seal missing or unsafe')
        _, files = self._seal_files(receipt)
        raw = _handoff_evidence(files.read((path.name,), limit=None), {'artifact': str(path)})
        digest = hashlib.sha256(raw).hexdigest()
        if receipt.get('seal_digest', digest) != digest:
            raise HarnessError('worker seal changed')
        record = json.loads(raw.decode('utf-8'))
        if (not isinstance(record, dict) or not isinstance(record.get('sources'), dict)
                or not isinstance(record.get('process'), dict) or not isinstance(record.get('result'), dict)
                or not isinstance(record.get('candidate_digest'), str)):
            raise HarnessError('invalid worker seal structure')
        if path.name != 'worker-seal.' + snapshot_digest(record) + '.json':
            raise HarnessError('immutable worker seal content digest changed')
        return path, digest, record

    def sealed_candidate(self, key):
        """The candidate the sealed return bound; the handoff compares against it.

        Requires the seal digest that ``_finish`` bound after its full checks, so
        the record read here is the one it verified.
        """
        receipt = self.context.run['worker_receipts'][key]
        if 'seal_digest' not in receipt:
            raise HarnessError('worker seal not bound')
        return self.sealed_record(receipt)[2]['candidate_digest']

    def _finish(self, key, task):
        self.context.ensure_exited()
        receipt = self.context.run['worker_receipts'][key]
        entry = self.entry(receipt)
        _, digest, record = self.sealed_record(receipt)
        if (record.get('intent') != entry['worker_receipt'] or record.get('dispatch_id') != entry['id']
                or record.get('task_id') != task['id'] or record.get('git_binding') != self.context.run['worktree_binding']
                or record.get('head') != self.context.run['expected_head']
                or record.get('process', {}).get('exit_confirmed') is not True
                or record.get('result_digest') != snapshot_digest(record.get('result'))):
            raise HarnessError('worker seal identity/process binding invalid')
        for field in ('exit_confirmed', 'process_state', 'process_outcome', 'pgid'):
            if record['process'].get(field) != entry.get(field):
                raise HarnessError('worker original process facts changed')
        outcome = record['process'].get('process_outcome')
        if outcome and (outcome.get('termination_reason') != 'normal' or outcome.get('exit_code') != 0 or not outcome.get('evidence_complete') or not outcome.get('exit_confirmed')):
            raise HarnessError('worker original outcome is not normal complete success')
        job, files = self._seal_files(receipt)
        for name, expected in record['sources'].items():
            parts = tuple(name.split('/')) if isinstance(name, str) else ()
            if not parts or any(part in ('', '.', '..') or '\0' in part for part in parts) or not isinstance(expected, str):
                raise EvidenceError('unsafe worker source reference', stop=stops.make("evidence", "runtime_integrity"))
            source = {'artifact': str(job.joinpath(*parts))}
            outcome = files.digest(parts)
            _handoff_evidence(outcome, source)
            if outcome.digest != expected:
                raise EvidenceError('worker source evidence changed', stop=stops.make("evidence", "runtime_integrity", source=source))
        if snapshot_digest(self.context.snapshot()) != record['candidate_digest']:
            raise HarnessError('worker candidate changed since sealed return', stop=stops.make("workspace_mismatch", "candidate_changed"))
        result = record['result']
        artifact = job / 'returned-result.json'
        source = {'artifact': str(artifact)}
        returned = files.read((artifact.name,), limit=None)
        if returned.state == 'absent' and returned.step.leaf and 'artifact_digest' not in receipt:
            write_json(artifact, result)
            returned = files.read((artifact.name,), limit=None)
        raw = _handoff_evidence(returned, source)
        artifact_digest = hashlib.sha256(raw).hexdigest()
        with stops.evidence_reads(source=source):
            if (receipt.get('artifact_digest', artifact_digest) != artifact_digest
                    or json.loads(raw.decode('utf-8')) != result):
                raise HarnessError('worker returned result changed')
        receipt.update(seal_digest=digest, phase='sealed', artifact_digest=artifact_digest)
        self.context.save()
        if git.head(self.context.worktree, binding=self.context.run['worktree_binding']) != record['head']:
            raise HarnessError('worker HEAD changed')
        try:
            git.check_scope(self.context.worktree, task['allowed_paths'], binding=self.context.run['worktree_binding'],
                            task_id=task['id'])
        except git.ScopeViolation as error:
            self.reject(key, error, 'scope_rejected')
            raise
        # The delivered contract is read back from its immutable file and digest.
        judgment = judge_work(result, self.delivered_contract(entry, entry['worker_receipt']), self.context.state)
        if judgment.state == 'veto':
            # A blocked report stays binding; no exemption.
            return self.services.tasks.publish_invalid_blocker(task, key, result, judgment)
        if judgment.state == 'invalid':
            self.reject(key, judgment.error, 'result_rejected', status='invalid',
                        invalid_output={'artifact': receipt['artifact'], 'artifact_digest': receipt['artifact_digest']})
            return None
        worker_outcome = 'completed' if result['status'] == 'completed' else result['blocker_kind'] + '_blocked'
        # The entry records its outcome only after the last interruptible step.
        worker_result = {k: v for k, v in result.items() if k not in ('task_id', 'dispatch_id')}
        with self.context.publish():
            entry.update(worker_outcome=worker_outcome, status='completed')
        return worker_result

    def reject(self, key, error, reason, *, status='failed', invalid_output=None, evidence=None, exemption=None):
        """Retire a deterministically rejected result without accepting it.

        An invalid output (status ``invalid``) is one spent work attempt: the
        receipt is consumed and scheduling continues within max_attempts.
        Every interruptible step (the Git inspection of the recovery record)
        comes first; the verdict, its return evidence, the recovery record and
        the consumption are then published together in one save.
        """
        receipt = self.context.run['worker_receipts'][key]
        entry = self.entry(receipt)
        task_id = entry['task_id']
        job = Path(receipt['artifact']).parent
        recovery = self.services.workflow.worker_recovery(task_id, entry['id'], job)
        consumption = self.prepare_consume(key, reason)
        changes = {'status': status, 'error': str(error)}
        if exemption is not None:
            changes['attempt_exemption'] = exemption
        if evidence is not None:
            changes['worker_return_evidence'] = evidence
        if invalid_output is not None:
            changes['invalid_output'] = invalid_output
        with self.context.publish():
            entry.update(changes)
            self.context.run.setdefault('worker_recovery', {})[task_id] = recovery
            self.apply_consume(consumption)
        if status == 'invalid':
            self.services.receipts.observe_invalid(entry)

    def prepare_consume(self, key, reason):
        """Resolve the dispatch and its recovery cleanup before changing the ledger."""
        receipt = self.context.run['worker_receipts'][key]
        entry = self.entry(receipt)
        task_id = entry['task_id']
        recoveries = self.context.run.get('worker_recovery', {})
        recovery = recoveries.get(task_id)
        rejection = reason in ('provider_failure', 'scope_rejected', 'result_rejected', 'invalid_blocker')
        clear_recovery = not rejection and recovery and recovery.get('dispatch_id') == receipt['dispatch_id']
        return key, reason, entry, task_id if clear_recovery else None

    def apply_consume(self, prepared):
        key, reason, entry, recovery_task = prepared
        self.context.run['worker_receipts'].pop(key)
        entry['worker_receipt_consumed'] = reason
        if recovery_task is not None:
            self.context.run['worker_recovery'].pop(recovery_task)


def returned_unsealed(run, directory, dispatch_id):
    """Whether this dispatch is a worker whose object result was returned but never sealed.

    ``response.json``/``returned-result.json`` exist only after the runtime decoded an
    object result, and then the no-result judgment is ``returned`` whatever the
    process still writes: confirming the exit can only lead to abandoning (spec-5 16.3).
    A read-only look at the ledger and the dispatch directory.
    """
    receipts = run.get('worker_receipts')
    receipt = next((r for r in receipts.values() if isinstance(r, dict) and r.get('dispatch_id') == dispatch_id),
                   None) if isinstance(receipts, dict) else None
    if (receipt is None or not isinstance(dispatch_id, str) or dispatch_id in ("", ".", "..")
            or "/" in dispatch_id or "\0" in dispatch_id):
        return False
    directory = Path(directory)
    files = StateFiles(directory.parent.parent).under("runs", directory.name, "dispatches", dispatch_id)
    listing = files.entries()
    if listing.state != "listed":
        return False
    if any(kind == "file" and fnmatchcase(name, "worker-seal.*.json") for name, kind in listing.entries):
        return False
    return any(files.probe((name,)).state == "present" for name in ("response.json", "returned-result.json"))


def validate_worker_receipt_links(run, directory):
    """Read-only structural check for input preparation and guarded cleanup."""
    from types import SimpleNamespace
    if not isinstance(run.get('worker_receipts'), dict):
        raise HarnessError('missing mandatory worker receipts')
    WorkerReceipts(SimpleNamespace(run=run, directory=Path(directory))).validate_links()


def delivered_work_contract(run, directory, dispatch_id):
    """The exact contract an invoked worker dispatch received, read back by digest.

    Later checks of a sealed worker result (exemptions, continuations, environment
    and decision sources, checkpoints) validate against this, never the static
    WORK: a worker with required findings received runtime-keyed repair_claims.
    """
    entries = [e for e in run.get('dispatches', []) if isinstance(e, dict) and e.get('id') == dispatch_id]
    if (len(entries) != 1 or entries[0].get('role') != 'worker' or entries[0].get('invoked') is not True
            or not isinstance(entries[0].get('worker_receipt'), dict)):
        raise HarnessError('worker dispatch lacks its delivered contract; preserve evidence')
    return read_worker_input(directory, entries[0], entries[0]['worker_receipt'], 'schema')


@stops.reads_evidence
def require_candidate_handoff(run, task_id, source, attempt, digest):
    """Check that the sealed worker dispatch published this exact task candidate."""
    matches = [entry for entry in run["dispatches"] if entry.get("id") == source["dispatch_id"]]
    expected = {"snapshot_digest": digest, "artifact_digest": source["artifact_digest"]}
    if (len(matches) != 1 or matches[0].get("role") != "worker"
            or matches[0].get("kind") != "implement" or matches[0].get("task_id") != task_id
            or matches[0].get("worker_receipt_consumed") != "pending_task"
            or not same_json(matches[0].get("worker_receipt", {}).get("attempt"), attempt)
            or not same_json(matches[0].get("candidate_handoff"), expected)):
        raise HarnessError("审阅候选的 worker 来源与已绑定的交付不同；保留证据")


def read_worker_source(context, task_id, source):
    """Authenticate a sealed worker result by its bound reference, then recheck its core contract.

    The reference must be complete: an absent or malformed digest stops here,
    so current bytes are never taken as bound. Returns the result with envelope.
    """
    if (not isinstance(source, dict) or set(source) != {'artifact', 'artifact_digest', 'dispatch_id'}
            or not all(isinstance(source[key], str) for key in source)
            or not re.fullmatch(r'[0-9a-f]{64}', source['artifact_digest'])):
        raise HarnessError('worker source digest required')
    dispatch_id = source['dispatch_id']
    entries = [d for d in context.run['dispatches'] if d.get('id') == dispatch_id]
    if (len(entries) != 1 or entries[0].get('role') != 'worker' or entries[0].get('kind') != 'implement'
            or entries[0].get('task_id') != task_id or entries[0].get('invoked') is not True
            or source['artifact'] != str(Path(context.directory) / 'dispatches' / dispatch_id / 'returned-result.json')):
        raise HarnessError('worker source identity invalid')
    result, _ = bound_result(returned_result_files(context, dispatch_id), source, 'worker ')
    if not isinstance(result, dict) or result.get('task_id') != task_id or result.get('dispatch_id') != dispatch_id:
        raise HarnessError('worker source identity invalid')
    validate_work_core(result, delivered_work_contract(context.run, context.directory, dispatch_id), context.state)
    return result
