"""Immutable, retrievable role-input projections; never command authority."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

from . import stops
from .commands import command_id
from .context import prompt_json
from .state_files import StateFiles
from .util import EvidenceError, HarnessError, dump, same_json, write_json

INLINE_CHARS = 4000


def _components(digest):
    return 'input-indexes', digest + '.json'


@stops.reads_evidence
def validate_indexes(directory, references):
    if not isinstance(references, list):
        raise HarnessError('invalid input index references')
    for ref in references:
        _index_records(directory, ref)


def _index_records(directory, ref):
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
    return value['records']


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


def spine_nodes(packet):
    """Yield (incoming field, object) for the root and alternating feedback/trigger chains."""
    yield None, packet
    for first in ('trigger', 'feedback'):
        kind, value = first, packet.get(first)
        while isinstance(value, dict):
            yield kind, value
            kind = 'trigger' if kind == 'feedback' else 'feedback'
            value = value.get(kind)


def review_positions(packet):
    """Yield (holder, review dispatch ID) from the latest review and nested feedback or triggers."""
    latest = packet.get('latest_prior_review')
    if isinstance(latest, dict):
        yield latest, _source_dispatch(latest)
    for kind, value in spine_nodes(packet):
        if kind is None:
            continue
        if kind == 'feedback':
            if 'review' in value:
                yield value, value.get('review_dispatch_id')
            elif isinstance(value.get('review_ref'), dict):
                yield value, value['review_ref'].get('dispatch_id')
        final = value.get('final_review')
        if isinstance(final, dict):
            reference = final.get('review_ref')
            ident = (reference.get('dispatch_id') if 'review' not in final and isinstance(reference, dict)
                     else _source_dispatch(final))
            yield final, ident


def _spine(packet):
    """A copy of the objects review_positions walks below feedback and trigger, each shallow: a holder can change
    without its review being read or copied."""
    result = dict(packet)
    for kind, value in spine_nodes(result):
        if kind is not None:
            if isinstance(value.get('final_review'), dict):
                value['final_review'] = dict(value['final_review'])
        children = ('trigger', 'feedback') if kind is None else ('trigger' if kind == 'feedback' else 'feedback',)
        for child in children:
            if isinstance(value.get(child), dict):
                value[child] = dict(value[child])
    return result


def _damaged(message):
    return EvidenceError(message + '；保留证据', stop=stops.make('evidence', 'runtime_integrity'))


def project_dispositions(packet, keyed):
    """Check, deduplicate and project the past reviews a packet holds.

    ``keyed`` is the checked records of the traversed histories by dispatch ID. Until a review is kept, only its
    holder's dispatch identity and the review's field names are read. First, every held review must name its
    dispatch, and one held with dispositions (its own or an earlier projection's) a dispatch keyed holds: else
    damaged evidence. Then a review under feedback or a trigger is replaced with a reference when
    latest_prior_review holds its dispatch. The replaced body is neither read nor copied. A retained review
    must be an object with a list of finding objects. A review with dispositions shows the complete open rows
    of its dispatch and disposition_counts over all its rows. Any counts carried forward must have the count fields.
    The mapping copy beside any review is dropped. Neither the review's own keys nor a saved copy is decoded.
    """
    latest = packet.get('latest_prior_review', {})
    if not isinstance(latest, dict):
        raise _damaged('包内的 latest_prior_review 不是对象')
    for holder, ident in review_positions(packet):
        review = holder.get('review')
        if 'review' in holder and not (isinstance(ident, str) and ident):
            raise _damaged('包内审阅没有可读的派发身份')
        if (isinstance(review, dict) and not {'finding_dispositions', 'dispositions'}.isdisjoint(review)
                and ident not in keyed):
            raise _damaged('包内审阅的处置没有已认证的派发映射')
    supplied = _source_dispatch(latest) if 'review' in latest else None
    result = _spine(packet)
    for holder, ident in review_positions({'feedback': result.get('feedback'), 'trigger': result.get('trigger')}):
        if 'review' in holder and ident == supplied:
            del holder['review']
            holder['review_ref'] = {'dispatch_id': ident}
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
            if 'disposition_counts' in review:
                counts = review['disposition_counts']
                if not isinstance(counts, dict) or not {'resolved', 'not_checked'} <= counts.keys():
                    raise _damaged('包内审阅的处置计数不是计数的形状')
            continue
        rows = keyed[ident]['dispositions']
        holder['review'] = {**{key: value for key, value in review.items()
                               if key not in ('finding_dispositions', 'dispositions', 'disposition_counts')},
                            'dispositions': [deepcopy(row) for row in rows if row['status'] == 'open'],
                            'disposition_counts': {status: sum(row['status'] == status for row in rows) for status in STATUSES}}
    return result


def project_review_index(packet, directory, records):
    """Publish one digest-bound record per past review dispatch with its evidence.

    Call only with records a history traversal has checked; no runtime decision reads this.
    """
    if not records:
        return packet
    ref = publish_index(directory, records)
    indexes = {**packet.get('input_evidence_indexes', {}), ref['artifact_digest']: ref}
    # How to read the index is shared protocol (RULES), not packet data.
    return {**packet, 'input_evidence_indexes': indexes,
            'prior_reviews_index': {'input_index': ref['artifact_digest'], 'count': len(records)}}


def _command(value):
    return (isinstance(value, dict) and set(value) == {'cwd', 'argv'} and isinstance(value['cwd'], str)
            and isinstance(value['argv'], list) and all(isinstance(x, str) for x in value['argv']))


@stops.reads_evidence
def require_verification_projection(directory, packet, original):
    """Check a frozen verification list against its unprojected evidence."""
    frozen = packet.get('verification')
    if not isinstance(frozen, list) or len(frozen) != len(original) or any(
            not isinstance(row, dict) for row in frozen):
        raise HarnessError('重审验证结果与原冻结请求不符；保留现场')
    commands = None
    reconstructed = []
    for saved, check in zip(frozen, original):
        command = saved.get('command')
        if isinstance(command, dict) and 'exact_command_ref' in command:
            identity = command['exact_command_ref']
            if set(command) != {'exact_command_ref'} or not isinstance(identity, str) or not _command(check.get('command')):
                raise HarnessError('冻结验证命令引用形状无效；保留现场')
            if commands is None:
                commands = _exact_commands(directory, packet)
            if identity not in commands or identity != command_id(check['command']):
                raise HarnessError('冻结验证命令引用与原验证命令不符；保留现场')
            saved = {**saved, 'command': commands[identity]}
        reconstructed.append(saved)
    if not same_json(reconstructed, original):
        raise HarnessError('重审验证结果与原冻结请求不符；保留现场')


def _exact_commands(directory, packet):
    catalog = packet.get('exact_command_catalog')
    if isinstance(catalog, dict):
        indexes = packet.get('input_evidence_indexes')
        digest, count = catalog.get('input_index'), catalog.get('count')
        reference = indexes.get(digest) if isinstance(indexes, dict) and isinstance(digest, str) else None
        if (set(catalog) != {'input_index', 'count'} or not isinstance(reference, dict)
                or reference.get('artifact_digest') != digest or type(count) is not int
                or reference.get('count') != count):
            raise HarnessError('冻结验证命令目录的索引引用无效；保留现场')
        catalog = _index_records(directory, reference)
    if not isinstance(catalog, list):
        raise HarnessError('冻结验证命令缺少精确命令目录；保留现场')
    commands = {}
    for record in catalog:
        if (not isinstance(record, dict) or set(record) != {'id', 'command'} or not _command(record['command'])
                or record['id'] != command_id(record['command']) or record['id'] in commands):
            raise HarnessError('冻结验证命令目录的记录无效；保留现场')
        commands[record['id']] = record['command']
    return commands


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
