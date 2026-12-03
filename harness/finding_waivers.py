"""Immutable finding waiver rows and the set bound to each model dispatch."""
from copy import deepcopy
import re
from uuid import UUID

from . import stops
from .continuation import _identity, _write
from .context import shared_text_limit
from .contracts import BASIS_KINDS, TASK_ID
from .input_projection import publish_index
from .recovery import bound_result, run_files, snapshot_digest
from .util import HarnessError, same_json, strict_json_loads

CATEGORY = "finding-waivers"
OPTION = "waive FILE"
INPUT_LIMIT = 64 * 1024
WAIVER_CONTEXT_CHARS = 9000
REFERENCES = {"artifact", "artifact_digest"}
COMMON = {"id", "run_id", "sequence", "dispatch_count"} | REFERENCES
REGISTRATION = COMMON | {"scope", "findings", "reason"}
WITHDRAWAL = COMMON | {"withdraws"}


@stops.classifies("invalid_input", "input_schema", data={"option": OPTION})
def check_input(value):
    if (not isinstance(value, dict) or value.keys() != {"scope", "findings", "reason"}
            or not isinstance(value["scope"], str) or re.fullmatch(TASK_ID["pattern"], value["scope"]) is None
            or _identities(value["findings"]) is None or not _valid_reason(value["reason"])):
        raise HarnessError("问题裁定的范围、身份或理由形状无效")
    return value


@stops.classifies("invalid_input", "input_schema", data={"option": OPTION})
def read_input(path):
    try:
        with open(path, "rb") as stream:
            raw = stream.read(INPUT_LIMIT + 1)
        if len(raw) > INPUT_LIMIT:
            raise HarnessError("问题裁定文件超过 64 KiB")
        value = strict_json_loads(raw)
    except (OSError, ValueError, RecursionError) as error:
        raise HarnessError("无法读取问题裁定 JSON") from error
    return check_input(value)


def _valid_reason(reason):
    return isinstance(reason, str) and bool(reason.strip()) and len(reason) <= 4000 and "\0" not in reason


def retry(run, value):
    wanted = set(_identities(value["findings"]))
    return next((row for row in active(run) if row["scope"] == value["scope"]
                 and row["reason"] == value["reason"] and set(_identities(row["findings"])) == wanted), None)


def first_binding(run, ident):
    return next((entry["id"] for entry in run["dispatches"] if entry.get("invoked") is True
                 and ident in entry.get("finding_waivers", ())), None)


def authenticate(context, scope, *, cleaned_retry=False):
    from .review_progress import verify_history

    files = run_files(context)
    basis = None
    if cleaned_retry:
        from .cleanup import cleaned_worktree_basis_repo
        basis = cleaned_worktree_basis_repo(context.repo, context.run, files)
    return verify_history(context.run, scope, files=files, whole_run=scope == "final", basis_repo=basis)


def eligible(context, value, progress):
    """Check every requested identity against one authenticated traversal."""
    run, scope = context.run, value["scope"]
    reviews = {entry["id"]: entry for entry in run["dispatches"] if entry["role"] == "reviewer"}
    steps = {step.entry["review_source"]["dispatch_id"]: step for step in progress.steps}
    retained = {row["review_source"]["dispatch_id"] for row in progress.history
                if row.get("status") == "invalidated" and "review" not in row}
    problems = []
    for row in value["findings"]:
        ident, index = row["review_dispatch_id"], row["finding_index"]
        source = reviews.get(ident)
        step = steps.get(ident)
        key = ident, index
        extra = {}
        if source is None:
            problem = "unknown_review"
        elif source["task_id"] != scope:
            problem = "other_scope"
        elif ident in retained:
            problem = "unqualified"
        elif step is None:
            problem = "unregistered"
        elif not step.admissible:
            problem = "unqualified"
        elif key not in progress.issues:
            problem = "not_blocking"
        elif key in progress.waived:
            problem = "waived"
            extra["waiver_id"] = progress.waived[key]
        elif progress.status[key] != "open":
            problem = "not_open"
        else:
            continue
        problems.append({**row, "problem": problem, **extra})
    if problems:
        raise HarnessError("问题裁定包含不可登记的身份", stop=stops.make(
            "invalid_input", "finding_waiver", source={"task_id": scope}, data={"problems": problems}))
    wanted = set(_identities(value["findings"]))
    return [{"review_dispatch_id": ident, "finding_index": index}
            for ident, index in progress.issues if (ident, index) in wanted]


def statements(progress, findings):
    from .review_progress import with_statements

    rows = [progress.issues[ident] for ident in _identities(findings)]
    records = [step.entry for step in progress.steps if step.admissible]
    return [{key: value for key, value in row.items() if key != "artifact"}
            for row in with_statements(records, rows, suggestion=False)]


def _scope_ids(run, scope):
    return tuple(row["id"] for row in active(run) if row["scope"] == scope)


def preparation_marker(run, scope, source):
    marker = {"review_dispatch_id": source["review_source"]["dispatch_id"],
              "waivers_digest": snapshot_digest(_scope_ids(run, scope)),
              "dispatch_boundary": len(run["dispatches"])}
    if scope == "final":
        marker["attempt"] = source["attempt"]
    return marker


def _marker_valid(marker, size, *, whole_run):
    fields = {"review_dispatch_id", "waivers_digest", "dispatch_boundary"}
    return (isinstance(marker, dict) and marker.keys() == (fields | {"attempt"} if whole_run else fields)
            and _uuid(marker["review_dispatch_id"])
            and isinstance(marker["waivers_digest"], str)
            and re.fullmatch("[0-9a-f]{64}", marker["waivers_digest"]) is not None
            and type(marker["dispatch_boundary"]) is int and 0 <= marker["dispatch_boundary"] <= size
            and (not whole_run or type(marker["attempt"]) is int and marker["attempt"] > 0))


def _review_matches(entry, scope, batch):
    whole_run = scope == "final"
    return (entry.get("role") == "reviewer"
            and entry.get("kind") == ("final_review" if whole_run else "review")
            and entry.get("task_id") == scope
            and same_json(entry.get("review_attempt"), batch["attempt"])
            and entry.get("snapshot_digest") == batch["snapshot_digest"]
            and (not whole_run or entry.get("review_head") == batch["head"]))


def review_dispatch_binding(run, kind, before):
    """Freeze a preparation's exact identity in both the dispatch and its request."""
    batch = run["final_history"][-1] if kind == "final_review" else run["pending_task"]
    if "rereview" not in batch:
        return {}
    binding = {"rereview": batch["rereview"], "review_attempt": batch["attempt"],
               "snapshot_digest": batch["snapshot_digest"]}
    if kind == "final_review":
        binding["review_head"] = before["head"]
    return binding


@stops.reads_evidence
def require_review_dispatch_binding(run, index, binding):
    entry = run["dispatches"][index]
    fields = {"rereview", "review_attempt", "snapshot_digest", "review_head"}
    saved = {key: entry[key] for key in fields if key in entry}
    if not {"rereview", "review_attempt", "review_head"} & saved.keys() and binding is None:
        return
    if not same_json(saved, binding):
        raise HarnessError("重审派发与冻结的准备绑定不符；保留现场")


def _same_committed_task_round(entry, marker):
    earlier = entry.get("rereview")
    return (entry.get("invoked") is True and isinstance(earlier, dict)
            and earlier.get("review_dispatch_id") == marker["review_dispatch_id"]
            and earlier.get("waivers_digest") == marker["waivers_digest"])


def _review_receipts(run):
    return any(run[key] for key in ("worker_receipts", "review_receipts", "commander_receipts"))


@stops.reads_evidence
def validate_task_preparation(run, pending, *, files=None):
    """Check that a loaded task preparation still belongs to its rejected review."""
    from .contracts import review_approved
    from .ledger_shapes import decision_positions, decision_source_problem
    from .review_progress import _registered_dispatch, fold, fold_deductions, verify_history

    scope, marker = pending["task_id"], pending.get("rereview")
    dispatches = run["dispatches"]

    def fail():
        raise HarnessError("任务重审准备与原否决、候选或派发绑定不符；保留现场")

    if "rereview" not in pending and "superseded_directive" not in pending:
        def same_candidate(row):
            return ("review" in row and row.get("status") != "invalidated"
                    and same_json(row.get("attempt"), pending.get("attempt"))
                    and row.get("snapshot_digest") == pending.get("snapshot_digest"))

        if _scope_ids(run, scope) and any(same_candidate(row) and not review_approved(row["review"])
                                           for row in run["review_history"].get(scope, [])):
            progress = verify_history(run, scope, files=files, index=False)
            if any(same_candidate(step.entry) and rejection_covered(step, progress.waived)
                   for step in progress.steps):
                fail()
        return set()
    if (not _marker_valid(marker, len(dispatches), whole_run=False)
            or scope != run.get("current_task") or pending.get("stage") != "reviewing"
            or not same_json(pending.get("attempt"), run["attempts"].get(scope))
            or type(pending.get("verification_rounds")) is not int or pending["verification_rounds"] < 1
            or not isinstance(pending.get("worker_result"), dict)
            or pending["worker_result"].get("status") != "completed"
            or not isinstance(pending.get("proposals"), list)):
        fail()
    origin, boundary = marker["review_dispatch_id"], marker["dispatch_boundary"]
    history = run["review_history"].get(scope, [])
    source_index = next((index for index, row in enumerate(history)
                         if _registered_dispatch(row) == origin), None)
    dispatch_index = next((index for index, entry in enumerate(dispatches) if entry["id"] == origin), None)
    if source_index is None or dispatch_index is None or dispatch_index >= boundary:
        fail()
    source, parent = history[source_index], dispatches[dispatch_index]
    scope_ids = _scope_ids(run, scope)
    if ("review" not in source or source.get("status") == "invalidated"
            or parent.get("invoked") is not True
            or (parent["role"], parent["kind"], parent["task_id"]) != ("reviewer", "review", scope)
            or parent.get("snapshot_digest") != pending.get("snapshot_digest")
            or any(not same_json(source.get(key), pending.get(key)) for key in
                   ("attempt", "snapshot_digest", "diff_artifact", "snapshot_artifact", "candidate_size", "verification"))
            or not scope_ids or marker["waivers_digest"] != snapshot_digest(scope_ids)
            or any(row["dispatch_count"] > boundary for row in active(run) if row["scope"] == scope)):
        fail()
    worker = source.get("worker_source", {})
    if (not isinstance(worker, dict)
            or not same_json(worker.get("artifact"), pending.get("worker_artifact"))
            or not same_json(worker.get("artifact_digest"), pending.get("worker_artifact_digest"))):
        fail()
    progress = fold(history[:source_index + 1], **fold_deductions(run, scope))
    if not rejection_covered(progress.steps[-1], progress.waived):
        fail()

    matched = set()
    for index, entry in enumerate(dispatches):
        same_preparation = same_json(entry.get("rereview"), marker)
        if not _review_matches(entry, scope, pending):
            if same_preparation:
                fail()
            if (index >= boundary and entry.get("invoked") is True
                    and (entry["role"], entry["kind"], entry["task_id"], entry.get("snapshot_digest"))
                    == ("reviewer", "review", scope, pending["snapshot_digest"])):
                fail()
            continue
        if same_preparation:
            if index < boundary:
                fail()
            if entry.get("invoked") is True:
                matched.add(entry["id"])
        elif index >= boundary or _same_committed_task_round(entry, marker):
            fail()
    if any(_registered_dispatch(row) not in matched for row in history[source_index + 1:]):
        fail()
    key = f"reviewer:review:{scope}"
    if key in run["review_receipts"] and run["review_receipts"][key]["dispatch_id"] not in matched:
        fail()
    saved = pending.get("superseded_directive")
    if "superseded_directive" in pending:
        if not isinstance(saved, dict) or set(saved) - {"revision"} != {"directive", "snapshot_digest", "source"}:
            fail()
        directive, decide = saved["directive"], saved["source"]
        positions = decision_positions(dispatches)
        if (not isinstance(directive, dict) or directive.keys() != {"selected_task", "action", "instruction"}
                or directive["selected_task"] != scope or directive["action"] != "implement"
                or not isinstance(directive["instruction"], str)
                or not isinstance(saved["snapshot_digest"], str)
                or re.fullmatch("[0-9a-f]{64}", saved["snapshot_digest"]) is None
                or decision_source_problem(decide, positions, boundary)
                or positions[decide["dispatch_id"]] <= dispatch_index
                or dispatches[positions[decide["dispatch_id"]]].get("invoked") is not True
                or ("revision" in saved and not same_json(saved["revision"], len(run["plan_history"]) - 1))
                or decide["action"] != ("revise" if "revision" in saved else "implement")):
            fail()
    return matched


def cancellable_preparation(run, scope):
    """Find an uncommitted preparation in this scope using its saved dispatch boundary."""
    whole_run = scope == "final"
    if whole_run:
        history = run["final_history"]
        if len(history) < 2:
            return None
        batch, source = history[-1], history[-2]
        if batch["status"] != "running" or batch["approved_batches"]:
            return None
        if batch.get("head") != source.get("head"):
            return None
    else:
        batch = run.get("pending_task")
        history = run["review_history"].get(scope, [])
        if not batch or batch["task_id"] != scope or not history:
            return None
        source = history[-1]
    marker = batch.get("rereview")
    dispatches = run["dispatches"]
    if not _marker_valid(marker, len(dispatches), whole_run=whole_run) or _review_receipts(run):
        return None
    boundary = marker["dispatch_boundary"]
    if (marker["review_dispatch_id"] != source.get("review_source", {}).get("dispatch_id")
            or batch.get("snapshot_digest") != source.get("snapshot_digest")
            or not same_json(marker["attempt"] if whole_run else batch["attempt"], source.get("attempt"))
            or not any(entry["id"] == marker["review_dispatch_id"] and entry.get("invoked") is True
                       and entry.get("role") == "reviewer" and entry.get("task_id") == scope
                       and entry.get("kind") == ("final_review" if whole_run else "review")
                       and entry.get("snapshot_digest") == source["snapshot_digest"]
                       for entry in dispatches[:boundary])):
        return None
    if any(entry.get("invoked") is True and _review_matches(entry, scope, batch)
           and same_json(entry.get("rereview"), marker) for entry in dispatches[boundary:]):
        return None
    return batch


def _publish(context, fields, preparation, scope, option):
    run = context.run
    record = {"run_id": run["id"], "sequence": len(run["finding_waivers"]) + 1,
              "dispatch_count": len(run["dispatches"]), **fields}
    with stops.classify("invalid_input", "conflicting_retry", data={"option": option}):
        _check_retry_artifact(context, record)
        row = _write(context, CATEGORY, record)
    with context.publish(terminal=True):
        run["finding_waivers"] = [*run["finding_waivers"], row]
        if preparation is not None:
            if scope == "final":
                run["final_history"] = run["final_history"][:-1]
            else:
                del run["pending_task"]
                if "superseded_directive" in preparation:
                    run["pending_directive"] = preparation["superseded_directive"]
    return row


def _check_retry_artifact(context, record):
    """A pre-commit interruption leaves exactly one immutable candidate for this ledger position."""
    files = run_files(context)
    listing = files.entries((CATEGORY,)).or_local_io()
    if listing.state == "absent":
        return
    if listing.state != "listed":
        raise HarnessError("无法检查问题裁定重试记录")
    known = {row["id"] + ".json" for row in context.run["finding_waivers"]}
    expected = _identity(CATEGORY, record) + ".json"
    for filename, _ in listing.entries:
        if filename in known or filename == expected or not re.fullmatch(CATEGORY + r"_[0-9a-f]{64}\.json", filename):
            continue
        raw = files.read((CATEGORY, filename), limit=INPUT_LIMIT).evidence()
        try:
            existing = strict_json_loads(raw)
        except (ValueError, RecursionError) as error:
            raise HarnessError("无效的问题裁定重试记录") from error
        if (not isinstance(existing, dict) or existing.get("run_id") != record["run_id"]
                or (existing.get("sequence"), existing.get("dispatch_count"))
                == (record["sequence"], record["dispatch_count"])):
            raise HarnessError("本次问题裁定与先前未提交的记录不同")


def publish(context, value, findings, preparation):
    return _publish(context, {**value, "findings": findings}, preparation, value["scope"], OPTION)


def withdraw(context, waiver, preparation):
    return _publish(context, {"withdraws": waiver["id"]}, preparation, waiver["scope"], "--withdraw")


def rejection_covered(step, waived):
    from .contracts import review_approved

    if not step.admissible or review_approved(step.entry["review"]):
        return False
    veto = set(step.raised)
    veto.update(judgment.identity for judgment in step.judgments
                if judgment.written == "open" and judgment.counted)
    return bool(veto) and veto <= waived.keys()


@stops.reads_evidence
def rereview_grant(context, scope):
    """Derive eligibility from the current ledger and candidate."""
    from .review_progress import _registered_dispatch, fold, fold_deductions

    run = context.run
    if scope == "final":
        if (_review_receipts(run) or any(key.startswith("pending_") for key in run)
                or not run["tasks"] or {task["id"] for task in run["tasks"]} != set(run["accepted"])
                or not _scope_ids(run, scope) or not run["final_history"]):
            return None
        source = run["final_history"][-1]
        if source["status"] not in ("rejected", "left_rejected") or source["accepted_tasks"] != sorted(run["accepted"]):
            return None
        progress = fold(run["final_history"], whole_run=True, **fold_deductions(run, scope))
        if rejection_covered(progress.steps[-1], progress.waived):
            snapshot = context.snapshot()
            if snapshot["head"] == source["head"] and snapshot_digest(snapshot) == source["snapshot_digest"]:
                return scope, source
        return None
    if run.get("current_task") != scope or _review_receipts(run) or any(
            key in run for key in ("pending_task", "pending_acceptance", "pending_post_accept", "pending_revision")):
        return None
    if not _scope_ids(run, scope):
        return None
    history = run["review_history"].get(scope)
    if not history:
        return None
    source = history[-1]
    if "review" not in source or source.get("status") == "invalidated":
        return None
    if (type(source.get("attempt")) is not int or _registered_dispatch(source) is None
            or not isinstance(source.get("snapshot_digest"), str)):
        raise HarnessError("任务重审来源缺少尝试、派发或候选快照；保留现场")
    if source["attempt"] != run["attempts"].get(scope):
        return None
    marker = preparation_marker(run, scope, source)
    if any(_review_matches(entry, scope, source) and _same_committed_task_round(entry, marker)
           for entry in run["dispatches"]):
        return None  # An abandoned candidate must go back through the worker even if later restored.
    progress = fold(history, **fold_deductions(run, scope))
    if (rejection_covered(progress.steps[-1], progress.waived)
            and snapshot_digest(context.snapshot()) == source["snapshot_digest"]):
        return scope, source
    return None


def status_view(run):
    """Display ledger copies, leaving source authentication to write-side operations."""
    from .review_progress import entries
    from .rework import TEXT_LIMIT

    rows = run.get("finding_waivers")
    if not isinstance(rows, list):
        return [{"state": "unavailable"}]
    damage = list(validate_rows(run))
    damaged_fields = {item.field.split(".")[0] for item in damage}
    result = []
    withdrawals = {row["withdraws"]: row["id"] for index, row in enumerate(rows)
                   if f"finding_waivers[{index}]" not in damaged_fields and "withdraws" in row}
    dispatches = run.get("dispatches")
    for index, row in enumerate(rows):
        if f"finding_waivers[{index}]" in damaged_fields or not isinstance(dispatches, list):
            result.append({"sequence": index + 1, "state": "unavailable"})
            continue
        if "withdraws" in row:
            continue
        scope, ident = row["scope"], row["id"]
        try:
            history = run["final_history"] if scope == "final" else run["review_history"].get(scope, [])
            reviews = {entry["review_source"]["dispatch_id"]: entry["review"]["findings"]
                       for entry, _ in entries(history, scope == "final")}
            statements = []
            for item in row["findings"]:
                finding = reviews[item["review_dispatch_id"]][item["finding_index"]]
                statements.append({**item, "label": finding["id"][:TEXT_LIMIT],
                                   "location": finding["location"][:TEXT_LIMIT],
                                   "message": finding["message"][:TEXT_LIMIT]})
        except (HarnessError, AttributeError, IndexError, KeyError, TypeError):
            result.append({"id": ident, "sequence": index + 1, "scope": scope, "state": "unavailable"})
            continue
        bound = next((entry["id"] for position, entry in enumerate(dispatches)
                      if isinstance(entry, dict) and f"dispatches[{position}]" not in damaged_fields
                      and isinstance(entry.get("id"), str)
                      and entry.get("invoked") is True and ident in entry.get("finding_waivers", ())), None)
        withdrawn = withdrawals.get(ident)
        result.append({"id": ident, "sequence": row["sequence"], "scope": scope,
                       "state": "withdrawn" if withdrawn else "in_force", "withdrawn_by": withdrawn,
                       "bound_by": bound, "reason": row["reason"][:TEXT_LIMIT], "findings": statements})
    return result


def active(run, *, before_dispatch=None):
    rows = run.get("finding_waivers", [])
    if before_dispatch is not None:
        rows = [row for row in rows if row["dispatch_count"] <= before_dispatch]
    withdrawn = {row["withdraws"] for row in rows if "withdraws" in row}
    return [row for row in rows if "scope" in row and row.get("id") not in withdrawn]


def applicable(run, role, kind, task_id, *, before_dispatch=None):
    """Return applicable active registration rows in ledger sequence order."""
    rows = active(run, before_dispatch=before_dispatch)
    if role == "commander":
        return [row for row in rows if row["scope"] == "final" or row["scope"] not in run["accepted"]]
    if role == "reviewer" and kind == "final_review":
        return rows
    if role in ("worker", "reviewer"):
        return [row for row in rows if row["scope"] in (task_id, "final")]
    return []


def packet_order(run, rows):
    """Task groups in plan order followed by final, in ledger order within each group."""
    order = [task["id"] for task in run.get("tasks", [])] + ["final"]
    return [row for scope in order for row in rows if row["scope"] == scope]


def _packet_texts(row):
    yield row, "reason"
    for finding in row["findings"]:
        for field in ("location", "message"):
            yield finding, field
        yield finding["basis"], "quote"


def project_packet(packet, rows, directory):
    """Keep every waiver identity inline and index full rows when the shared text budget clips any."""
    if not rows:
        return packet
    views = [{key: deepcopy(value) for key, value in row.items() if key not in REFERENCES} for row in rows]
    length = shared_text_limit([len(holder[field]) for row in views for holder, field in _packet_texts(row)],
                               WAIVER_CONTEXT_CHARS)
    packet = {**packet, "finding_waivers": views}
    if length is None:
        return packet
    reference = publish_index(directory, rows)
    digest = reference["artifact_digest"]
    packet["finding_waivers_index"] = {"input_index": digest, "count": reference["count"]}
    packet["input_evidence_indexes"] = {**packet.get("input_evidence_indexes", {}), digest: reference}
    for row in views:
        for holder, field in _packet_texts(row):
            if len(holder[field]) > length:
                holder[field] = holder[field][:length]
                row["details_truncated"] = True
    return packet


def require_frozen(run, index, packet):
    """Check a review's binding and packet in their respective canonical orders."""
    entry = run["dispatches"][index]
    rows = applicable(run, "reviewer", entry.get("kind"), entry.get("task_id"), before_dispatch=index)
    ids = entry.get("finding_waivers", [])
    if (not isinstance(ids, list) or any(not isinstance(ident, str) for ident in ids)
            or ids != [row["id"] for row in rows]
            or ("finding_waivers" in entry and (not ids or entry.get("invoked") is not True))):
        raise HarnessError("审阅派发的问题裁定绑定与台账不符；保留证据")
    delivered = packet.get("finding_waivers", [])
    if not isinstance(delivered, list) or any(not isinstance(row, dict) for row in delivered):
        raise HarnessError("冻结请求的问题裁定行无效；保留证据")
    packet_ids = [row.get("id") for row in delivered]
    applicable_rows = {row["id"]: row for row in rows}
    if (any(not isinstance(ident, str) or ident not in applicable_rows for ident in packet_ids)
            or len(set(packet_ids)) != len(packet_ids)
            or ("finding_waivers" in packet and not delivered)):
        raise HarnessError("冻结请求的问题裁定身份无效；保留证据")
    selected = set(packet_ids)
    expected = packet_order(run, [row for row in rows if row["id"] in selected])
    if packet_ids != [row["id"] for row in expected]:
        raise HarnessError("冻结请求的问题裁定顺序与台账不符；保留证据")
    for view, row in zip(delivered, expected):
        if view.get("scope") != row["scope"] or not _packet_row(view, row):
            raise HarnessError("冻结请求的问题裁定范围或记录形状与台账不符；保留证据")
    if selected != set(ids):
        raise HarnessError("冻结请求的问题裁定身份与派发不符；保留证据")


def _packet_row(view, row):
    fields = {"id", "scope", "reason", "findings"}
    if (view.keys() not in (fields, fields | {"details_truncated"})
            or ("details_truncated" in view and view["details_truncated"] is not True)
            or not isinstance(view["reason"], str) or not isinstance(view["findings"], list)):
        return False
    names = {"review_dispatch_id", "finding_index"}
    findings = view["findings"]
    for item in findings:
        if (not isinstance(item, dict) or item.keys() != names | {"label", "location", "message", "basis"}
                or not all(isinstance(item[key], str) for key in ("label", "location", "message"))):
            return False
        basis = item["basis"]
        if (not isinstance(basis, dict) or basis.keys() != {"kind", "ref", "quote"}
                or basis["kind"] not in BASIS_KINDS
                or not all(isinstance(basis[key], str) for key in ("ref", "quote"))):
            return False
    identities = [{key: item[key] for key in names} for item in findings]
    return same_json(identities, row["findings"])


def _record(row):
    return {key: value for key, value in row.items() if key not in REFERENCES}


def _uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def _identities(findings):
    if not isinstance(findings, list) or not 1 <= len(findings) <= 60:
        return None
    result = []
    for item in findings:
        if (not isinstance(item, dict) or set(item) != {"review_dispatch_id", "finding_index"}
                or not _uuid(item["review_dispatch_id"])
                or type(item["finding_index"]) is not int or item["finding_index"] < 0):
            return None
        result.append((item["review_dispatch_id"], item["finding_index"]))
    return result if len(set(result)) == len(result) else None


def _registration_problem(row, reviews, marked):
    identities = _identities(row["findings"])
    if identities is None:
        return "问题身份形状无效或重复"
    reason = row["reason"]
    if not _valid_reason(reason):
        return "理由形状无效"
    order = []
    for dispatch_id, finding_index in identities:
        source = reviews.get(dispatch_id)
        if source is None or source[0] >= row["dispatch_count"] or source[1] != row["scope"]:
            return "问题来源必须是登记前本范围的已调用审阅"
        if (dispatch_id, finding_index) in marked:
            return "问题已有有效裁定"
        order.append((source[0], finding_index))
    if order != sorted(order):
        return "问题身份顺序无效"


def validate_rows(run, *, unrelated_bindings=()):
    """Describe damage using only saved ledger data, including for read-only observation."""
    from .ledger_shapes import Damage, _scope, _task_ids

    rows = run.get("finding_waivers") if isinstance(run, dict) else None
    if not isinstance(rows, list):
        yield Damage(None, "finding_waivers", "必须是列表")
        return
    dispatches = run.get("dispatches")
    if not isinstance(dispatches, list):
        return  # The dispatch shape check owns this field.
    tasks = _task_ids(run)
    reviews = {}
    for index, entry in enumerate(dispatches):
        if isinstance(entry, dict) and entry.get("role") == "reviewer" and entry.get("invoked") is True:
            tid = entry.get("task_id")
            expected_kind = "final_review" if tid == "final" else "review"
            if isinstance(entry.get("id"), str) and entry.get("kind") == expected_kind:
                reviews[entry["id"]] = (index, tid)

    registrations, withdrawn, marked = {}, set(), set()
    count = 0
    for sequence, row in enumerate(rows, 1):
        field = f"finding_waivers[{sequence - 1}]"
        if not isinstance(row, dict):
            yield Damage(None, field, "必须是对象")
            continue
        if type(row.get("sequence")) is not int or row["sequence"] != sequence:
            yield Damage(None, field + ".sequence", "必须等于台账行序号")
            continue
        is_withdrawal = "withdraws" in row
        target_id = row.get("withdraws")
        target = registrations.get(target_id) if isinstance(target_id, str) else None
        scope = target["scope"] if target else row.get("scope") if not is_withdrawal else None
        if scope != "final" and (not isinstance(scope, str) or scope not in tasks
                                 or re.fullmatch(TASK_ID["pattern"], scope) is None):
            scope = None
        if set(row) != (WITHDRAWAL if is_withdrawal else REGISTRATION):
            yield Damage(scope, field, "记录字段不符")
            continue
        size = row["dispatch_count"]
        if type(size) is not int or not count <= size <= len(dispatches):
            yield Damage(scope, field + ".dispatch_count", "必须是不递减的有效派发数")
            continue
        count = size
        digest = row["artifact_digest"]
        if (row["run_id"] != run.get("id") or not isinstance(row["run_id"], str)
                or not isinstance(row["artifact"], str) or not row["artifact"]
                or not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest)):
            yield Damage(scope, field, "运行或记录文件引用无效")
            continue
        if is_withdrawal:
            if target is None or target_id in withdrawn:
                yield Damage(scope, field + ".withdraws", "必须引用更早且有效的登记")
                continue
        else:
            problem = "范围无效" if scope is None else _registration_problem(row, reviews, marked)
            if problem:
                yield Damage(scope, field, problem)
                continue
        if row["id"] != _identity(CATEGORY, {key: value for key, value in _record(row).items() if key != "id"}):
            yield Damage(scope, field + ".id", "与记录内容不符")
            continue
        if is_withdrawal:
            withdrawn.add(target_id)
            marked.difference_update(_identities(target["findings"]))
        else:
            registrations[row["id"]] = row
            marked.update(_identities(row["findings"]))

    for index, entry in enumerate(dispatches):
        if index in unrelated_bindings or not isinstance(entry, dict) or "finding_waivers" not in entry:
            continue
        ids = entry["finding_waivers"]
        role, tid = entry.get("role"), entry.get("task_id")
        if (entry.get("invoked") is not True or role not in ("commander", "worker", "reviewer")
                or not isinstance(ids, list) or not ids or any(not isinstance(ident, str) for ident in ids)
                or len(ids) != len(set(ids))):
            problem = "仅已调用的模型派发可绑定非空且无重复的裁定 ID 列表"
        else:
            bound = [registrations.get(ident) for ident in ids]
            if any(row is None or row["dispatch_count"] > index for row in bound):
                problem = "绑定必须引用派发前的登记"
            elif any(ident in withdrawn for ident in ids):
                problem = "已撤回的裁定不能绑定"
            elif (role == "worker" or role == "reviewer" and entry.get("kind") != "final_review") and any(
                    row["scope"] not in (tid, "final") for row in bound):
                problem = "绑定范围不适用于该派发"
            elif any(before["sequence"] >= after["sequence"] for before, after in zip(bound, bound[1:])):
                problem = "绑定必须按登记顺序"
            else:
                continue
        yield Damage(_scope(tid, tasks), f"dispatches[{index}].finding_waivers", problem)


def final_binding_positions(run):
    """Identify dispatches claiming final waiver IDs, even in invalid bindings."""
    rows = run.get("finding_waivers")
    if not isinstance(rows, list):
        return set()
    ids = {row["id"] for row in rows if isinstance(row, dict) and row.get("scope") == "final"
           and isinstance(row.get("id"), str)}
    positions = set()
    for index, entry in enumerate(run["dispatches"]):
        binding = entry.get("finding_waivers", [])
        values = binding if isinstance(binding, list) else [binding]
        if any(isinstance(ident, str) and ident in ids for ident in values):
            positions.add(index)
    return positions


def has_final_chain_damage(run, unrelated_bindings):
    """Check whether waiver damage prevents deriving the original final deductions."""
    from .ledger_shapes import _task_ids

    task_scopes = _task_ids(run) - {"run", "final"}
    scoped_damage = False
    for damage in validate_rows(run, unrelated_bindings=unrelated_bindings):
        if damage.scope not in task_scopes or not damage.field.startswith("finding_waivers["):
            return True
        scoped_damage = True
    if not scoped_damage:
        return False

    # Even unrelated rows contribute to the shared chronology. The original
    # rows must still establish unambiguous identities and dispatch boundaries.
    seen, count = set(), 0
    for row in run["finding_waivers"]:
        ident, size = row.get("id"), row.get("dispatch_count")
        if (not isinstance(ident, str) or ident in seen or type(size) is not int
                or not count <= size <= len(run["dispatches"])
                or ("withdraws" in row and ("scope" in row or not isinstance(row["withdraws"], str)))):
            return True
        seen.add(ident)
        count = size
    return False


def completion_waivers_provable(run):
    """The completion identity depends on waiver sources from every scope."""
    dispatches = run.get("dispatches")
    if not isinstance(dispatches, list) or any(validate_rows(run)):
        return False
    sources = {finding["review_dispatch_id"] for row in run["finding_waivers"]
               if "findings" in row for finding in row["findings"]}
    seen = set()
    for entry in dispatches:
        ident = entry.get("id") if isinstance(entry, dict) else None
        if isinstance(ident, str) and ident in sources:
            if ident in seen:
                return False
            seen.add(ident)
    return sources == seen


@stops.reads_evidence
def validate(context):
    """Verify immutable files after the pure ledger shape checks pass."""
    files = run_files(context)
    for row in context.run["finding_waivers"]:
        stored, _ = bound_result(files.under(CATEGORY, row["id"] + ".json"), row, "问题裁定记录")
        if not same_json(stored, _record(row)):
            raise HarnessError("问题裁定记录与台账不符；保留现场")
