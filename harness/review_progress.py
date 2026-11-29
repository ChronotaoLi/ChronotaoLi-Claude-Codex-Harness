"""Runtime-keyed required findings, repair claims and dispositions; never inferred closure.

A finding's identity is (source review dispatch, position in that review's
findings); its model-written id is only a label. Each dispatch receives keys
f1..fN for its required findings, and the key-to-source mapping is saved before
the dispatch, so a model never writes an identity the runtime already owns.
Two lists derive from the same history: a worker's repair list (findings still
open, whatever the candidate) and a review's batch (findings its candidate still
lacks a usable resolution for, at most BATCH_LIMIT; every batch of a candidate
is a complete review, and only the last one's approval can be accepted).
"""
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath

from . import git, stops
from .context import review_digest
from .contracts import BASE_TEXT_LIMIT, judge_review, review_approved, review_sources
from .path_evidence import validate_indexes
from .recovery import bound_bytes, bound_result, run_files
from .util import EvidenceError, HarnessError, strict_json_loads


def dispositions_usable(entry, admissible):
    """Whether an entry's resolved dispositions close findings: its original passes the whole contract
    (``admissible``, judged on every traversal) and its candidate did not change or leave under it."""
    return admissible and entry.get("status") not in ("invalidated", "left_rejected")


def _blocking(record):
    return [(index, finding) for index, finding in enumerate(record["review"].get("findings", []))
            if finding.get("severity") == "blocking"]


def _blocking_requirements(record):
    source = record["review_source"]
    return [{"review_dispatch_id": source["dispatch_id"], "finding_index": index,
             "label": finding["id"], "artifact": source["artifact"]} for index, finding in _blocking(record)]


# The most runtime-keyed rows one dispatch carries, for a worker and a review alike.
BATCH_LIMIT = 60


def _keyed(rows):
    return [{"key": f"f{number}", **row} for number, row in enumerate(rows, 1)]


def _holds_no_review(record, whole_run):
    """Whether a record's own state is one its writer leaves without a review; the key's absence never decides.

    A whole-run attempt has none while it runs and after its verification
    failed. A record of either history has none only as an original kept when
    its candidate changed (a task's pending gate, or a whole-run attempt left),
    status invalidated: only its source then, never a validation_error, which
    is a description; the traversals judge that original (_require_unqualified).
    Every other record is written together with its review.
    """
    if whole_run and record.get("status") in ("running", "verification_failed"):
        return True
    return record.get("status") == "invalidated"


SOURCE_FIELDS = ("dispatch_id", "artifact", "artifact_digest", "snapshot_digest")


def _source_shape(source):
    return isinstance(source, dict) and all(isinstance(source.get(k), str) and source[k] for k in SOURCE_FIELDS)


def _registered_dispatch(item):
    """The review dispatch a history record or approved batch registers, if it names one.

    Any other value is left to source authentication, which refuses it.
    """
    source = item.get("review_source")
    ident = source.get("dispatch_id") if isinstance(source, dict) else None
    return ident if isinstance(ident, str) else None


def entries(records, whole_run=False):
    """The review entries of a history, in order, each with whether the ledger presents it as an approval.

    An entry is every record that holds a review; presence decides, so an
    emptied review is still authenticated against its original. A whole-run
    attempt first yields its approved batches, each with the attempt's
    snapshot_digest and attempt; every one is an approval written with its review, whatever the attempt's
    status. A record that is not an object, or lacks a review its state
    requires, is damaged evidence, never skipped; so is an invalidated record
    kept without its review whose source is not a complete binding, a whole-run
    record whose approved_batches is not such a list, and a review dispatch that
    records and approved batches register more than once, which would let one
    review count under two mappings. The load checks apply this to every
    history, so in a loaded ledger this is the same invariant checked again
    where it is used. Only approved batches and a whole-run record with status
    approved are approvals; a task record never carries one.
    """
    result, registered = [], set()
    for record in records:
        if not isinstance(record, dict):
            raise EvidenceError("审阅历史记录不是对象；保留证据", stop=stops.make("evidence", "runtime_integrity"))
        if "review" not in record and not _holds_no_review(record, whole_run):
            raise EvidenceError("审阅历史记录的状态要求审阅原文，记录中却没有；保留证据",
                                stop=stops.make("evidence", "runtime_integrity"))
        if "review" not in record and record.get("status") == "invalidated" and not _source_shape(record.get("review_source")):
            raise EvidenceError("只保留原件的失效审阅记录缺少完整的来源绑定；保留证据",
                                stop=stops.make("evidence", "runtime_integrity"))
        batches = []
        if whole_run:
            batches = record.get("approved_batches")
            if not isinstance(batches, list) or not all(isinstance(batch, dict) and "review" in batch for batch in batches):
                raise EvidenceError("整体记录的已批准批次不是带审阅原文的对象列表；保留证据",
                                    stop=stops.make("evidence", "runtime_integrity"))
        for item in (*batches, record):
            ident = _registered_dispatch(item)
            if ident in registered:
                raise EvidenceError("同一次审阅派发在审阅历史中登记了不止一次；保留证据",
                                    stop=stops.make("evidence", "runtime_integrity"))
            if ident is not None:
                registered.add(ident)
        result.extend(({**batch, "snapshot_digest": record.get("snapshot_digest"), "attempt": record.get("attempt")}, True)
                      for batch in batches)
        if "review" in record:
            result.append((record, whole_run and record.get("status") == "approved"))
    return result


def basis_sources(run, dispatch_id, request):
    """The sources one review dispatch's bases are checked against (contracts.review_sources).

    All come from its frozen request; only repository paths are read, from Git
    at the frozen base_commit through the run worktree's binding. A missing
    commit object or a failed read is damaged evidence: the caller keeps its
    receipt and nothing is recorded invalid.
    """
    def base(commit, path, *, text):
        with stops.evidence_reads(source={"dispatch_id": dispatch_id}):
            worktree, binding = Path(run["worktree"]), run["worktree_binding"]
            if text:
                return git.base_file_text(worktree, commit, path, binding=binding, limit=BASE_TEXT_LIMIT)
            return git.base_path_exists(worktree, commit, path, binding=binding)
    with stops.evidence_reads(source={"dispatch_id": dispatch_id}):
        try:
            return review_sources(request, base)
        except (KeyError, TypeError, AttributeError) as error:
            raise HarnessError("冻结的审阅请求缺少出处核对的来源；保留证据") from error


def _frozen_judgment(run, dispatch_id, original, *, files):
    """One review dispatch's frozen request and its original's judgment under it, from a single read.

    A judgment point that holds the record or batch saving the mapping the
    dispatch received checks that copy against this very request (require_frozen_rows).
    """
    request = frozen_request(run, dispatch_id, files=files)
    return request, judge_review(original, request, basis_sources(run, dispatch_id, request))


def frozen_judgment(run, dispatch_id, original, *, files):
    """The judgment of one review dispatch's original under the request it froze, by the dispatch ID alone.

    ``original`` is the returned object with its envelope; no record need name
    the dispatch. Every judgment point reads the request as this does.
    """
    return _frozen_judgment(run, dispatch_id, original, files=files)[1]


def findings_admissible(run, entry, *, files):
    """Whether an authenticated history entry's original passes the whole contract under its frozen request.

    Judged again on every traversal, never read from a ledger mark: it decides
    whether the entry's blocking findings are reported and its open
    dispositions reopen. validation_error is a description only.
    """
    dispatch_id = entry["review_source"]["dispatch_id"]
    task_id = next(item["task_id"] for item in run["dispatches"] if item.get("id") == dispatch_id)
    original = {"task_id": task_id, "dispatch_id": dispatch_id, **entry["review"]}
    request, judgment = _frozen_judgment(run, dispatch_id, original, files=files)
    require_frozen_rows(request, entry.get("required_findings"), dispatch_id=dispatch_id)
    return judgment.state == "valid"


def kept_original(raw):
    """What the bound bytes of a review original kept on a candidate change or leave decode to, None if nothing.

    One rule for the writers of invalidated and left records and every later
    traversal: bytes that match their digest but do not decode strictly are an
    unqualified original, judged unreadable, never damaged evidence.
    """
    try:
        return strict_json_loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        return None


def _require_unqualified(run, task_id, record, *, files, kind):
    """An invalidated record kept with only its source: its original fails the whole contract.

    Such an original is evidence only and reports, reopens and closes nothing;
    a qualified original whose record lacks its review copy is damaged evidence,
    and so are bytes that cannot be read or differ from the saved digest.
    """
    source = _bound_dispatch(run, task_id, record, kind=kind)
    raw, _ = bound_bytes(files.under("dispatches", source["dispatch_id"], "returned-result.json"), source, "审阅历史")
    request, judgment = _frozen_judgment(run, source["dispatch_id"], kept_original(raw), files=files)
    require_frozen_rows(request, record.get("required_findings"), dispatch_id=source["dispatch_id"])
    if judgment.state == "valid":
        raise HarnessError("合格的审阅原件在历史记录中缺少审阅副本；保留证据")


# The fields of a required row that name its finding, with their JSON types; a ledger copy holds exactly these.
ROW_IDENTITY = {"key": str, "review_dispatch_id": str, "finding_index": int, "label": str, "artifact": str}
# What a packet's row adds: its finding's statement as the review wrote it (a worker's row also its suggestion).
STATEMENT = ("location", "message", "basis")


def with_statements(records, rows, *, suggestion):
    """``rows`` as a packet delivers them: each with its finding's location, message and basis, and with
    ``suggestion`` also its suggestion, copied from the original findings of ``records``.

    ``records`` are authenticated history entries, never a ledger copy: a packet passes those its own
    traversal admitted (verify_history), a worker's delivery check the sources it authenticated again.
    A row that names no blocking finding among them is damaged evidence.
    """
    fields = (*STATEMENT, "suggestion") if suggestion else STATEMENT
    findings = {(record["review_source"]["dispatch_id"], index): finding
                for record in records for index, finding in _blocking(record)}
    result = []
    for row in rows:
        finding = findings.get((row["review_dispatch_id"], row["finding_index"]))
        if finding is None or any(field not in finding for field in fields):
            raise EvidenceError("必需问题行没有对应的已认证阻断问题；保留证据", stop=stops.make("evidence", "runtime_integrity"))
        identity = {name: value for name, value in row.items() if name != "artifact"}
        result.append({**identity, **{field: deepcopy(finding[field]) for field in fields},
                       **({"artifact": row["artifact"]} if "artifact" in row else {})})
    return result


def frozen_request(run, dispatch_id, *, files):
    """The request one review dispatch received: {schema, input}, read from its immutable request.json.

    Every judgment of the dispatch's original reads its contract and inputs here, by
    the SHA256 its dispatch entry saved with the budget, never the rules, skills or
    tasks on disk or a contract computed again; the dispatch ID alone selects it,
    whether or not a record names the dispatch. A changed_files list projected to a
    path index is checked against the frozen index and returned whole. Anything
    missing or different is damaged evidence: the caller keeps its receipt.
    """
    from .worker_receipts import read_input
    with stops.evidence_reads(source={"dispatch_id": dispatch_id}):
        matches = [entry for entry in run.get("dispatches", []) if entry.get("id") == dispatch_id]
        reference = matches[0].get("review_request") if len(matches) == 1 and matches[0].get("role") == "reviewer" else None
        if not isinstance(reference, dict):
            raise HarnessError("审阅派发缺少冻结请求的引用；保留证据")
        directory = Path(files.path).joinpath(*files.prefix)
        request = read_input(directory, dispatch_id, "request.json", reference.get("artifact"),
                             reference.get("artifact_digest"), "review request")
        try:
            packet = request["input"]["packet"]
            changed = packet.get("changed_files")
            if isinstance(changed, dict):
                index = packet["path_evidence_indexes"][changed["path_index"]]
                packet["changed_files"] = validate_indexes(directory, [index])[changed["path_index"]]
            if not isinstance(request["schema"], dict):
                raise TypeError("frozen contract is not an object")
        except (KeyError, TypeError, AttributeError) as error:
            raise HarnessError("冻结的审阅请求形状无效；保留证据") from error
    return request


def _identity_rows(rows):
    """Whether ``rows`` is a list of rows holding exactly the identity fields, each of its own JSON type.

    Checked before rows are compared: Python equality takes False for 0 and True for 1.
    """
    return isinstance(rows, list) and all(
        isinstance(row, dict) and set(row) == set(ROW_IDENTITY)
        and all(type(row[field]) is kind for field, kind in ROW_IDENTITY.items()) for row in rows)


def frozen_rows(request):
    """The identity rows one review dispatch's frozen request delivered, each with its key and artifact."""
    try:
        packet = request["input"]["packet"]
        sources = packet.get("required_finding_sources", {})
        # A row's artifact may be factored into required_finding_sources (project_finding_sources).
        return [{**{field: row[field] for field in ROW_IDENTITY if field != "artifact"},
                 "artifact": row["artifact"] if "artifact" in row else sources[row["review_dispatch_id"]]["artifact"]}
                for row in packet["required_findings"]]
    except (KeyError, TypeError, AttributeError) as error:
        raise HarnessError("冻结的审阅请求形状无效；保留证据") from error


def require_frozen_rows(request, required, *, dispatch_id):
    """The mapping a record saved (``required``) names exactly the rows its dispatch's frozen request delivered.

    Every judgment point that holds such a record checks it; a read by dispatch ID alone has none to compare.
    """
    with stops.evidence_reads(source={"dispatch_id": dispatch_id}):
        delivered = frozen_rows(request)
        if not (_identity_rows(delivered) and _identity_rows(required) and delivered == required):
            raise HarnessError("冻结的审阅请求与记录的必需问题对照不符；保留证据")


def _history(run, task_id, whole_run, records=None):
    """The records a traversal reads: those given, else the task's or the whole run's history."""
    if records is not None:
        return records
    return run.get("final_history", []) if whole_run else run.get("review_history", {}).get(task_id, [])


def _batch(issues, status, done):
    """A candidate's next review batch: the findings it lacks a usable resolution for, keyed in source order.

    When they do not all fit, open ones are chosen first, then the rest in
    source order; the chosen rows keep source order, so a list that fits is
    the whole list, unchanged.
    """
    missing = [ident for ident in issues if ident not in done]
    if len(missing) > BATCH_LIMIT:
        chosen = set(([ident for ident in missing if status[ident] == "open"]
                      + [ident for ident in missing if status[ident] != "open"])[:BATCH_LIMIT])
        missing = [ident for ident in missing if ident in chosen]
    return _keyed([issues[ident] for ident in missing])


@dataclass(frozen=True)
class Judgment:
    """One row of an entry's saved mapping: the finding's identity, the status its review wrote, whether the
    fold counted it toward the repair status, and the evidence the review gave."""
    identity: tuple
    written: object
    counted: bool
    evidence: object


@dataclass(frozen=True)
class Step:
    """One history entry as the fold took it: whether its findings and open dispositions count (admissible) and its
    resolved ones close (usable), a Judgment per row of its saved mapping, and the identities it raised, in order."""
    entry: dict
    admissible: bool
    usable: bool
    judgments: list
    raised: list


@dataclass(frozen=True)
class Fold:
    """issues, status and closed as the acceptance gates read them; keyed, one record per entry with dispositions,
    and steps, one per entry, in history order; digests, each authenticated entry's review_digest of its original
    by review dispatch ID, empty on the ledger-only path, which reads no original."""
    issues: dict
    status: dict
    closed: dict
    keyed: list
    steps: list
    digests: dict = field(default_factory=dict)


def fold(records, *, whole_run=False, check=None):
    """One pass over a history's entries: every blocking finding, its repair
    status, the findings each candidate holds a usable resolution for, the
    dispositions of every entry that has them as identity rows read through its
    checked mapping, and a Step per entry, in history order. It reads no file and no run.

    ``check(entry, approval)`` runs first on each entry and returns whether its
    original passes the whole contract (admissible); the shell (_progress)
    authenticates and judges there. Without it, on the ledger-only display
    path that reads no original, an entry is admissible unless it carries a
    validation_error. When the shell completes, the two differ only where a
    record's status or validation_error disagrees with its original, and then
    the shell decides; where an original is missing or differs from its
    digest, the shell stops instead. Role packets and every gate take the
    shell. An entry's dispositions act only
    through its saved copy of the mapping its dispatch received, and that copy
    must equal, row by row, the batch recomputed from the entries before it for
    the entry's own candidate, whether or not the entry is usable; any
    difference stops instead of guessing. Then resolved counts only from a
    usable entry and closes the finding only on that candidate; open from an
    admissible entry is a kept veto; not_checked changes nothing; only an
    admissible entry raises blocking findings.
    """
    issues, status, closed, keyed, steps = {}, {}, {}, [], []
    for entry, approval in entries(records, whole_run):
        admissible = check(entry, approval) if check is not None else "validation_error" not in entry
        usable = dispositions_usable(entry, admissible)
        judgments, raised = [], []
        # The field's presence, not its truth, decides the check: an empty
        # mapping must still equal the batch its dispatch received.
        if "finding_dispositions" in entry["review"]:
            dispositions = entry["review"]["finding_dispositions"]
            done = closed.setdefault(entry["snapshot_digest"], set())
            copy = entry.get("required_findings")
            if (not isinstance(dispositions, dict) or copy != _batch(issues, status, done)
                    or set(dispositions) != {row["key"] for row in copy}
                    or any(not isinstance(value, dict) or "status" not in value for value in dispositions.values())):
                raise HarnessError("审阅处置与键对照不符；保留证据")
            rows = []
            for row in copy:
                ident = (row["review_dispatch_id"], row["finding_index"])
                value = dispositions[row["key"]]
                written = value["status"]
                counted = (written == "resolved" and usable) or (written == "open" and admissible)
                if counted:
                    status[ident] = written
                    if written == "resolved":
                        done.add(ident)
                judgments.append(Judgment(ident, written, counted, deepcopy(value.get("evidence", []))))
                # Its key means nothing outside the dispatch: the row names the finding it judged.
                rows.append({"review_dispatch_id": ident[0], "finding_index": ident[1], "label": row["label"],
                             "status": written, "evidence": deepcopy(value.get("evidence", []))})
            source = entry["review_source"]
            keyed.append({"dispatch_id": source["dispatch_id"], "snapshot_digest": entry["snapshot_digest"],
                          "artifact": source["artifact"], "artifact_digest": source["artifact_digest"],
                          "dispositions": rows})
        if admissible:
            for row in _blocking_requirements(entry):
                ident = (row["review_dispatch_id"], row["finding_index"])
                issues[ident], status[ident] = row, "open"
                raised.append(ident)
        steps.append(Step(entry, admissible, usable, judgments, raised))
    return Fold(issues, status, closed, keyed, steps)


def _progress(run, task_id, *, files, whole_run=False, records=None):
    """The fold of a history whose every entry is authenticated before it is used.

    Each entry's source is authenticated and its original judged again under
    its frozen request (findings_admissible); a ledger mark never decides. An
    entry presented as an approval must pass and derive approval. An
    invalidated record kept with only its source contributes nothing, once its
    original is shown unqualified. Each entry's content digest is taken of
    the original this authentication read, never of the ledger copy: the two
    are equal as objects, and the digest reads field order.
    """
    history, kind = _history(run, task_id, whole_run, records), "final_review" if whole_run else "review"
    for record in history:
        if isinstance(record, dict) and "review" not in record and record.get("status") == "invalidated":
            _require_unqualified(run, task_id, record, files=files, kind=kind)
    digests = {}

    def check(entry, approval):
        digests[entry["review_source"]["dispatch_id"]] = review_digest(
            validate_review_source(run, task_id, entry, files=files, kind=kind))
        admissible = findings_admissible(run, entry, files=files)
        if approval and not (admissible and review_approved(entry["review"])):
            raise HarnessError("批准条目不满足批准契约；保留证据")
        return admissible
    return replace(fold(history, whole_run=whole_run, check=check), digests=digests)


@stops.reads_evidence
def required_findings(run, task_id, candidate_digest, *, files, whole_run=False, records=None):
    """A review's required findings on one candidate: its next batch, empty once every blocking finding has a usable resolution there."""
    progress = _progress(run, task_id, files=files, whole_run=whole_run, records=records)
    return _batch(progress.issues, progress.status, progress.closed.get(candidate_digest, set()))


@stops.reads_evidence
def batch_after(run, task_id, candidate_digest, approved, *, files, whole_run=False, records):
    """The next batch after an approved one is registered: it holds none of the approved batch's findings.

    An approved batch closes every row it was given on its candidate, so a row
    that comes back means the approval closed less than it is registered for;
    that is damaged evidence, never a batch to dispatch again.
    """
    following = required_findings(run, task_id, candidate_digest, files=files, whole_run=whole_run, records=records)
    if ({(row["review_dispatch_id"], row["finding_index"]) for row in following}
            & {(row["review_dispatch_id"], row["finding_index"]) for row in approved}):
        raise EvidenceError("已批准的审阅批没有关闭本批的全部问题；保留证据", stop=stops.make("evidence", "runtime_integrity"))
    return following


@stops.reads_evidence
def require_saved_batch(run, task_id, candidate_digest, saved, *, files, whole_run=False, records=None, receipt=None):
    """Before a saved, unregistered batch is dispatched, replayed or preserved: it is the batch recomputed now.

    A receipt to replay must not be a dispatch the history already registered:
    bound to this batch, one review would count under two mappings.
    """
    if required_findings(run, task_id, candidate_digest, files=files, whole_run=whole_run, records=records) != saved:
        raise EvidenceError("审阅处置与键对照不符；保留证据", stop=stops.make("evidence", "runtime_integrity"))
    ident = receipt.get("dispatch_id") if isinstance(receipt, dict) else None
    if ident is not None and any(_registered_dispatch(item) == ident for record in _history(run, task_id, whole_run, records)
                                 for item in (*(record["approved_batches"] if whole_run else ()), record)):
        raise EvidenceError("审阅回执的派发已登记在审阅历史中；保留证据，禁止登记到当前批",
                            stop=stops.make("evidence", "runtime_integrity"))


@stops.reads_evidence
def verify_history(run, task_id, *, files, whole_run=False):
    """One read-only traversal: every source authenticated, every saved mapping and approval checked.

    Returns its Fold. A packet projects its past dispositions and publishes its
    prior_dispositions_index from the Fold's keyed and derives its rework from the
    steps, so all hold only what this traversal checked.
    """
    return _progress(run, task_id, files=files, whole_run=whole_run)


@stops.reads_evidence
def repair_findings(run, task_id, *, files):
    """A worker's required findings: the first BATCH_LIMIT still open, in source order, whatever the candidate."""
    progress = _progress(run, task_id, files=files)
    return _keyed([row for ident, row in progress.issues.items() if progress.status[ident] == "open"][:BATCH_LIMIT])


@stops.reads_evidence
def delivered_worker_findings(context, task_id, dispatch_id):
    """The required findings one worker dispatch received, read from its published packet.json.

    The packet and contract are the files whose SHA256 the receipt intent saved
    with invoked=true. Every row must name a blocking finding of an authenticated
    review of this task and carry exactly its statement and suggestion as
    with_statements copies them, and the keys must equal the contract's
    repair_claims. The rows returned hold the identity fields only.
    """
    from .worker_receipts import read_worker_input
    entries = [d for d in context.run.get("dispatches", []) if d.get("id") == dispatch_id]
    if (len(entries) != 1 or entries[0].get("role") != "worker"
            or entries[0].get("task_id") != task_id or entries[0].get("invoked") is not True):
        raise HarnessError("worker 必需问题的派发身份无效；保留证据")
    try:
        intent = entries[0].get("worker_receipt")
        if not isinstance(intent, dict):
            raise ValueError("missing worker intent")
        packet = read_worker_input(context.directory, entries[0], intent, "packet")
        schema = read_worker_input(context.directory, entries[0], intent, "schema")
        rows = packet.get("required_findings", [])
        sources = packet.get("required_finding_sources", {})
        # The runtime never publishes more rows; more is damaged evidence, not a capacity limit.
        if not isinstance(rows, list) or len(rows) > BATCH_LIMIT:
            raise ValueError("required findings capacity invalid")
        keys = [row["key"] for row in rows]
        claims = schema["properties"].get("repair_claims")
        if keys != [f"f{n}" for n in range(1, len(rows) + 1)] or (
                claims["required"] if claims else []) != keys:
            raise ValueError("delivered keys differ from delivered contract")
        canonical, authenticated = {}, []
        records = context.run.get("review_history", {}).get(task_id, [])
        result, seen = [], set()
        for row in rows:
            source = row["review_dispatch_id"]
            if source not in canonical:
                matches = [r for r in records if (r.get("review_source") or {}).get("dispatch_id") == source]
                if len(matches) != 1:
                    raise ValueError("review source missing or ambiguous")
                validate_review_source(context.run, task_id, matches[0], files=run_files(context))
                authenticated.append(matches[0])
                canonical[source] = {r["finding_index"]: r for r in _blocking_requirements(matches[0])}
            original = canonical[source].get(row["finding_index"])
            artifact = row.get("artifact", sources.get(source, {}).get("artifact"))
            if (original is None or original["label"] != row["label"] or artifact != original["artifact"]
                    or (source, row["finding_index"]) in seen):
                raise ValueError("required finding differs from original source")
            seen.add((source, row["finding_index"]))
            result.append({"key": row["key"], **original})
        # The artifact was compared above, wherever the packet keeps it.
        published = [{name: value for name, value in row.items() if name != "artifact"} for row in rows]
        if published != [{name: value for name, value in row.items() if name != "artifact"}
                         for row in with_statements(authenticated, result, suggestion=True)]:
            raise ValueError("required finding statement differs from original source")
        return result
    except (HarnessError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise EvidenceError("worker 实际交付的必需问题证据损坏；保留证据，禁止推断清单", stop=stops.make("evidence", "runtime_integrity")) from error


def claim_gaps(result, delivered, snapshot):
    """Mechanical repair-claim gaps, each naming its finding by identity, never by the worker's key; claims never close a finding."""
    claims = result.get("repair_claims")
    if delivered and claims is None:
        return [{"code": "repair_claim_missing", "review_dispatch_id": row["review_dispatch_id"],
                 "finding_index": row["finding_index"]} for row in delivered]
    identity = {row["key"]: {"review_dispatch_id": row["review_dispatch_id"], "finding_index": row["finding_index"]}
                for row in delivered}
    failures = []
    for key, claim in (claims or {}).items():
        for path in claim["evidence_paths"]:
            parts = PurePosixPath(path).parts
            if (not parts or PurePosixPath(path).is_absolute() or ".." in parts
                    or any(git.protected_name(p) for p in parts)
                    or path not in snapshot.get("files", {})):
                failures.append({"code": "repair_evidence_outside_candidate", **identity[key], "path": path})
    return failures


def claims_for_review(required, delivered, claims):
    """Re-key the worker's claims onto this review's keys by source and position."""
    worker = {(row["review_dispatch_id"], row["finding_index"]): row["key"] for row in delivered}
    result = {}
    for row in required:
        key = worker.get((row["review_dispatch_id"], row["finding_index"]))
        if key is not None and key in (claims or {}):
            result[row["key"]] = deepcopy(claims[key])
    return result


def _bound_dispatch(run, task_id, record, *, kind, candidate_digest=None):
    """A record's source binding, naming exactly one review dispatch of this task and kind on the record's candidate."""
    source = record.get("review_source")
    if not isinstance(source, dict) or not all(source.get(k) for k in SOURCE_FIELDS):
        raise HarnessError("审阅缺少原始来源绑定；禁止批准或遗忘阻断问题")
    entries = [d for d in run.get("dispatches", []) if d.get("id") == source["dispatch_id"]]
    if (len(entries) != 1 or entries[0].get("role") != "reviewer"
            or entries[0].get("kind") != kind or entries[0].get("task_id") != task_id
            or entries[0].get("snapshot_digest") != source["snapshot_digest"]
            or source["snapshot_digest"] != record.get("snapshot_digest")
            or (candidate_digest is not None and source["snapshot_digest"] != candidate_digest)):
        raise HarnessError("审阅来源身份或候选绑定无效")
    return source


@stops.reads_evidence
def validate_review_source(run, task_id, record, *, files, kind="review", candidate_digest=None):
    """Authenticate the original returned body before trusting ledger copies; returns that body, in its own field order."""
    source = _bound_dispatch(run, task_id, record, kind=kind, candidate_digest=candidate_digest)
    ident = source["dispatch_id"]
    result, _ = bound_result(files.under("dispatches", ident, "returned-result.json"), source, "审阅历史")
    if (not isinstance(result, dict) or result.get("task_id") != task_id or result.get("dispatch_id") != ident
            or {k: v for k, v in result.items() if k not in ("task_id", "dispatch_id")} != record.get("review")):
        raise HarnessError("审阅台账与原始结果不同")
    return result


def bind_review_source(context, kind, task_id, review, candidate_digest):
    key = f"reviewer:{kind}:{task_id}"
    receipt = context.run.get("review_receipts", {}).get(key)
    source = dict(receipt) if isinstance(receipt, dict) else None
    if source is not None:
        from pathlib import Path
        expected = Path(context.directory) / "dispatches" / source.get("dispatch_id", "") / "returned-result.json"
        if source.get("artifact") != str(expected):
            raise HarnessError("审阅来源不属于当前运行目录")
    record = {"review": review, "snapshot_digest": candidate_digest, "review_source": source}
    validate_review_source(context.run, task_id, record, files=run_files(context), kind=kind, candidate_digest=candidate_digest)
    return {key: source[key] for key in ("dispatch_id", "artifact", "artifact_digest", "snapshot_digest")}
