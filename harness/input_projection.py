"""Immutable, retrievable role-input projections; never command authority."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

from . import stops
from .commands import command_id
from .context import prompt_json
from .state_files import StateFiles
from .util import EvidenceError, HarnessError, dump, write_json

INLINE_CHARS = 4000


def _components(digest):
    return 'input-indexes', digest + '.json'


@stops.reads_evidence
def validate_indexes(directory, references):
    if not isinstance(references, list):
        raise HarnessError('invalid input index references')
    for ref in references:
        if not isinstance(ref, dict) or set(ref) != {'artifact', 'artifact_digest', 'count'}:
            raise HarnessError('invalid input index reference')
        digest = ref['artifact_digest']
        if (not isinstance(digest, str) or len(digest) != 64
                or any(c not in '0123456789abcdef' for c in digest)
                or type(ref['count']) is not int or ref['count'] < 0):
            raise HarnessError('invalid input index identity')
        components = _components(digest)
        path = Path(directory).joinpath(*components)
        if ref['artifact'] != str(path):
            raise HarnessError('input index reference path changed')
        raw = StateFiles.nofollow_directory(directory).read(components, limit=None).evidence()
        try:
            value = json.loads(raw)
        except ValueError as error:
            raise HarnessError('input index missing or unreadable') from error
        if (hashlib.sha256(raw).hexdigest() != digest or not isinstance(value, dict)
                or set(value) != {'version', 'records'} or type(value['version']) is not int or value['version'] != 1
                or not isinstance(value['records'], list) or len(value['records']) != ref['count']):
            raise HarnessError('input index changed')


def publish_index(directory, records):
    """Write ``records`` as one content-addressed input index, an entry of a packet's input_evidence_indexes; its checked reference."""
    value = {'version': 1, 'records': records}
    raw = (dump(value) + '\n').encode('utf-8')
    digest = hashlib.sha256(raw).hexdigest()
    components = _components(digest)
    path = Path(directory).joinpath(*components)
    with stops.evidence_reads():
        probe = StateFiles.nofollow_directory(directory).probe(components).or_local_io()
    if probe.state == 'absent':
        write_json(path, value)
    elif probe.state != 'present':
        probe.evidence()
    ref = {'artifact': str(path), 'artifact_digest': digest, 'count': len(records)}
    validate_indexes(directory, [ref])
    return ref


def project_history(packet, directory):
    """Call only after source validation; inspection remains read-only."""
    result = deepcopy(packet)
    indexes = result.setdefault('input_evidence_indexes', {})
    if not isinstance(indexes, dict) or any(not isinstance(ref, dict) or key != ref.get('artifact_digest') for key, ref in indexes.items()):
        raise HarnessError('invalid input index map')
    validate_indexes(directory, list(indexes.values()))
    for key, active_key in (('continuation_history', 'pending_continuation'),
                            ('continuation_rejections', 'active_continuation_rejection')):
        rows = result.get(key, [])
        if not isinstance(rows, list) or len(prompt_json(rows)) <= INLINE_CHARS:
            continue
        active = [r for r in rows if r.get('id') == result.get(active_key)]
        history = [r for r in rows if r not in active]
        if not history:
            continue
        ref = publish_index(directory, history)
        indexes[ref['artifact_digest']] = ref
        result[key] = active
        # How to read the index is shared protocol (RULES), not packet data.
        result[key + '_index'] = {'input_index': ref['artifact_digest'], 'count': len(history)}
    if not indexes:
        result.pop('input_evidence_indexes', None)
    return result


STATUSES = ('open', 'resolved', 'not_checked')


def _source_dispatch(record):
    source = record.get('review_source')
    return source.get('dispatch_id') if isinstance(source, dict) else None


def review_positions(packet):
    """Each place a packet holds a past review, as (holder, review dispatch ID): every prior_reviews entry,
    then the review content its saved feedback or decide trigger holds, nested as packets._feedback_histories reads it."""
    for item in packet.get('prior_reviews') or []:
        if isinstance(item, dict):
            yield item, _source_dispatch(item)
    pending = [('feedback', packet.get('feedback')), ('trigger', packet.get('trigger'))]
    while pending:
        kind, value = pending.pop()
        if not isinstance(value, dict):
            continue
        if kind == 'feedback' and not {'review', 'review_in_prior_reviews'}.isdisjoint(value):
            yield value, value.get('review_dispatch_id')
        if isinstance(value.get('final_review'), dict):
            yield value['final_review'], _source_dispatch(value['final_review'])
        pending.append(('trigger', value.get('trigger')) if kind == 'feedback' else ('feedback', value.get('feedback')))


def _spine(packet):
    """A copy of the objects review_positions walks below feedback and trigger, each shallow: a holder can change
    without its review being read or copied."""
    result = dict(packet)
    pending = [(result, 'feedback'), (result, 'trigger')]
    while pending:
        parent, kind = pending.pop()
        if isinstance(parent.get(kind), dict):
            value = parent[kind] = dict(parent[kind])
            if isinstance(value.get('final_review'), dict):
                value['final_review'] = dict(value['final_review'])
            pending.append((value, 'trigger' if kind == 'feedback' else 'feedback'))
    return result


def _damaged(message):
    return EvidenceError(message + '；保留证据', stop=stops.make('evidence', 'runtime_integrity'))


def project_dispositions(packet, keyed):
    """Authenticate, deduplicate and project the past reviews a packet holds (runtime_packet steps 1 to 3).

    ``keyed`` is the checked records of the traversed histories by dispatch ID. Until a review is kept, only its
    holder's dispatch identity and the review's field names are read. First, every held review must name its
    dispatch, and one held with dispositions (its own or an earlier projection's) a dispatch keyed holds: else
    damaged evidence. Then a feedback review that prior_reviews holds is omitted, by its dispatch, never by equal
    content, whatever its shape: its body is neither read nor copied. Each review left must be an object whose
    findings is a list of objects, else damaged evidence; one with dispositions shows its dispatch's open rows,
    whole, and disposition_counts over all its rows; the mapping copy beside any review is dropped. Neither the
    review's own keys nor a saved copy is decoded.
    """
    prior = packet.get('prior_reviews', [])
    if not (isinstance(prior, list) and all(isinstance(item, dict) for item in prior)):
        raise _damaged('包内的 prior_reviews 不是对象列表')
    for holder, ident in review_positions(packet):
        review = holder.get('review')
        if 'review' in holder and not (isinstance(ident, str) and ident):
            raise _damaged('包内审阅没有可读的派发身份')
        if (isinstance(review, dict) and not {'finding_dispositions', 'dispositions'}.isdisjoint(review)
                and ident not in keyed):
            raise _damaged('包内审阅的处置没有已认证的派发映射')
    supplied = {_source_dispatch(item) for item in prior if 'review' in item}
    result = _spine(packet)
    for holder, ident in review_positions({'feedback': result.get('feedback'), 'trigger': result.get('trigger')}):
        if 'review' in holder and ident in supplied:
            items = [('review_in_prior_reviews', True) if key == 'review' else (key, value) for key, value in holder.items()]
            holder.clear()
            holder.update(items)
    result = deepcopy(result)
    for holder, ident in review_positions(result):
        holder.pop('required_findings', None)
        if 'review' not in holder:
            continue
        review = holder['review']
        if not (isinstance(review, dict) and isinstance(review.get('findings'), list)
                and all(isinstance(finding, dict) for finding in review['findings'])):
            raise _damaged('包内审阅副本不是审阅的形状')
        if {'finding_dispositions', 'dispositions'}.isdisjoint(review):
            continue
        rows = keyed[ident]['dispositions']
        holder['review'] = {**{key: value for key, value in review.items()
                               if key not in ('finding_dispositions', 'dispositions', 'disposition_counts')},
                            'dispositions': [deepcopy(row) for row in rows if row['status'] == 'open'],
                            'disposition_counts': {status: sum(row['status'] == status for row in rows) for status in STATUSES}}
    return result


def inline_complete(packet):
    """The review dispatches a projected packet shows every disposition of inline: none resolved or not_checked.
    Counts a held copy keeps in another shape are damaged evidence."""
    try:
        return {ident for holder, ident in review_positions(packet)
                if 'disposition_counts' in (holder.get('review') or {})
                and not any(holder['review']['disposition_counts'][status] for status in ('resolved', 'not_checked'))}
    except (KeyError, TypeError) as error:
        raise _damaged('包内审阅的处置计数不是计数的形状') from error


def project_review_dispositions(packet, directory, records):
    """Publish past reviews' dispositions, one record per dispatch with every row and its evidence, as one digest-bound index.

    Call only with records a history traversal has checked; no runtime decision reads this.
    """
    if not records:
        return packet
    ref = publish_index(directory, records)
    indexes = {**packet.get('input_evidence_indexes', {}), ref['artifact_digest']: ref}
    # How to read the index is shared protocol (RULES), not packet data.
    return {**packet, 'input_evidence_indexes': indexes,
            'prior_dispositions_index': {'input_index': ref['artifact_digest'], 'count': len(records)}}


def _command(value):
    return (isinstance(value, dict) and set(value) == {'cwd', 'argv'} and isinstance(value['cwd'], str)
            and isinstance(value['argv'], list) and all(isinstance(x, str) for x in value['argv']))


def project_commands(packet, directory):
    """Deduplicate whole commands ({cwd, argv}) only in input views; grants and broker config stay exact."""
    result = deepcopy(packet)
    indexes = result.get('input_evidence_indexes', {})
    if not isinstance(indexes, dict) or any(not isinstance(ref, dict) or key != ref.get('artifact_digest') for key, ref in indexes.items()):
        raise HarnessError('invalid input index map')
    validate_indexes(directory, list(indexes.values()))
    occurrences = {}
    def visit(value):
        children = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
        for key, child in list(children):
            if _command(child):
                # Keyed by command ID, so key order never splits one command into two entries.
                occurrences.setdefault(command_id(child), []).append((value, key, child))
            else:
                visit(child)
    visit(result)
    records = []
    for identity, rows in occurrences.items():
        encoded = prompt_json(rows[0][2])
        replacement = {'exact_command_ref': identity}
        # Count both the catalog entry and every replacement before deciding.
        if len(encoded) <= INLINE_CHARS and len(encoded) * len(rows) <= len(prompt_json(replacement)) * len(rows) + len(encoded) + len(identity) + 60:
            continue
        records.append({'id': identity, 'command': rows[0][2]})
        for parent, key, _ in rows:
            parent[key] = replacement.copy()
    if not records:
        return result
    catalog = records
    if len(prompt_json(records)) > INLINE_CHARS:
        ref = publish_index(directory, records)
        result.setdefault('input_evidence_indexes', {})[ref['artifact_digest']] = ref
        catalog = {'input_index': ref['artifact_digest'], 'count': len(records)}
    result['exact_command_catalog'] = catalog
    # Include catalog costs; small payloads retain their old shape.
    return result if len(prompt_json(result)) < len(prompt_json(packet)) else deepcopy(packet)


@stops.reads_evidence
def validate_dispatch_indexes(directory, dispatches):
    """Read-only validation of every durable input projection on recovery."""
    for entry in dispatches:
        if 'input_evidence' in entry:
            validate_indexes(directory, entry['input_evidence'])
