"""Rework records: a task's (or the whole run's) work attempts and blocking findings, by identity.

Derived from one fold of a history (review_progress.fold) and the ledger. Which findings are raised and which
dispositions count is the fold's (Step.raised, Judgment.counted, Step.usable, Step.admissible); a record only
states facts. It grants no budget, closes no finding and takes no part in any gate.
"""
from collections import Counter
from copy import deepcopy

from . import budgets, ledger_shapes, limits, review_progress
from .context import REWORK_CONTEXT_CHARS, shared_text_limit
from .contracts import review_approved
from .input_projection import publish_index
from .operations import first_line
from .util import HarnessError

# The characters of a finding's message, location and latest evidence status RUN shows; records keep the whole text.
TEXT_LIMIT = 600
# A commander's rework shows inline the first measured attempt and the latest RECENT_ATTEMPTS, and at most
# OPEN_FINDINGS open findings; an index holds every row once one is left out.
RECENT_ATTEMPTS, OPEN_FINDINGS = 5, 10
# What a fold or derivation over a damaged ledger raises; only the item it computes is then unavailable.
FAILURES = (HarnessError, KeyError, TypeError, AttributeError)
SIZE_FIELDS = ("added_lines", "deleted_lines", "diff_bytes", "binary_files", "base_commit")
# The links that tie a ledger entry to a task, an attempt or a review, the stage an attempt in flight shows and the
# owner's choice on a review conflict, each read by its type before it is compared: Python equality takes True for 1,
# and a value of another type names nothing.
LINKS = {"task_id": lambda value: isinstance(value, str), "attempt": lambda value: type(value) is int,
         "review_source": review_progress._source_shape, "stage": lambda value: value in ("verifying", "reviewing"),
         "review_artifact": lambda value: isinstance(value, str),
         "review_conflict": lambda value: isinstance(value, dict) and set(value) == {"artifact", "artifact_digest"}
         and all(isinstance(item, str) for item in value.values()),
         "conflict_id": lambda value: isinstance(value, str), "reason": lambda value: isinstance(value, str),
         "artifact": lambda value: isinstance(value, str), "artifact_digest": lambda value: isinstance(value, str)}
# What a rejection leaves on the record it voids (review_conflicts.publish_choice): the conflict, the owner's reason
# and the conflict report's reference.
REJECTION = ("conflict_id", "reason", "artifact", "artifact_digest")
# Per pending entry: the links a record reads from it, and those that must equal one of its task's own entries
# (an invoked worker's receipt, a review record).
PENDING = {"pending_task": (("attempt", "stage"), ("attempt",)),
           "pending_acceptance": (("attempt", "review_source"), ("attempt", "review_source"))}


def _intact(entry, field):
    return isinstance(entry, dict) and LINKS[field](entry.get(field))


def _link(entry, field):
    """A link a record is built on; a damaged one leaves the record no conclusion."""
    if not _intact(entry, field):
        raise HarnessError(f"关联字段 {field} 的类型无效")
    return entry[field]


def _workers(run, task_id):
    return [entry for entry in run["dispatches"] if isinstance(entry, dict) and entry.get("role") == "worker"
            and entry.get("task_id") == task_id and entry.get("invoked") is True]


def _planned(run):
    tasks = run.get("tasks")
    return [task["id"] for task in (tasks if isinstance(tasks, list) else [])
            if isinstance(task, dict) and isinstance(task.get("id"), str)]


def _recorded(run):
    """The tasks with a rework record, in plan order: every planned task with an invoked worker. An entry whose
    task ID is damaged belongs to no task."""
    dispatches = run.get("dispatches", [])
    invoked = {entry["task_id"] for entry in (dispatches if isinstance(dispatches, list) else [])
               if isinstance(entry, dict) and entry.get("role") == "worker" and entry.get("invoked") is True
               and _intact(entry, "task_id")}
    return [task_id for task_id in _planned(run) if task_id in invoked]


def _history(run, task_id=None):
    """A task's review_history, or final_history without one; a present one that is no list is damaged, not empty."""
    history = run.get("final_history", []) if task_id is None else run["review_history"].get(task_id, [])
    if not isinstance(history, list):
        raise HarnessError("审阅历史不是列表")
    return history


def _owner(run, field, unavailable):
    """The task the pending entry ``field`` belongs to, None without one: the task with a rework record its task ID
    names, once every link a record reads from it is intact and it matches that task's own entries. Its key decides
    that there is one, so an emptied value is intact for no task; no other field places it, and one intact for no
    task leaves no unaccepted task's attempts told apart from it. If that task's records are already known to be
    damaged, use the surviving ownership link so that its damage does not hide the other tasks."""
    if field not in run:
        return None
    entry, (read, matched) = run[field], PENDING[field]
    owner, links = _link(entry, "task_id"), {name: _link(entry, name) for name in read}
    if owner in unavailable:
        return owner
    if owner not in _recorded(run):
        raise HarnessError(f"{field} 所指的任务没有返工记录，不知道属于哪个任务")
    own = ([worker.get("worker_receipt") for worker in _workers(run, owner)] if field == "pending_task"
           else _history(run, owner))
    if not any(all(_intact(item, name) and item[name] == links[name] for name in matched) for item in own):
        raise HarnessError(f"{field} 与它所指任务的记录对不上，不知道属于哪个任务")
    return owner


def _reviews(items, *, run=None, scope=None):
    """Task reviews show the round within a work attempt, including reviews without a returned original."""
    rounds = {}
    for number, (item, step) in enumerate(items, 1):
        dispatch_id = item["review_source"]["dispatch_id"]
        row = {"batch": number, "review_dispatch_id": dispatch_id,
               "approved": review_approved(item["review"]) if "review" in item else None,
               "usable": step is not None and step.usable, "status": item.get("status")}
        if run is not None:
            key = (step.round_key if step is not None else
                   (item["snapshot_digest"], review_progress.bound_deduction(run, scope, dispatch_id)[0]))
            row["round"] = rounds.setdefault(key, len(rounds) + 1)
        yield row


def _approves(items):
    """Whether a task record is an approval: its review derives approval and the fold counts it usable."""
    return bool(items) and items[-1][1] is not None and items[-1][1].usable and review_approved(items[-1][0]["review"])


def _choice(run, record):
    """The owner's choice on the approval ``record`` registers (design 1, 3.2), or None: the reference its review
    dispatch entry holds, never the choice file. A rejection leaves the conflict and its reason on the record it
    voids, in either history; a record with a choice and without them was accepted, whatever voided it later (a
    candidate change before its commit). A record holding a rejection its entry does not name, or one of another
    shape than REJECTION, links nothing."""
    ident = review_progress._registered_dispatch(record)
    entry = next((item for item in run["dispatches"] if isinstance(item, dict) and item.get("id") == ident),
                 None) if ident is not None else None
    rejected = "review_conflict" in record
    if entry is None or "review_conflict" not in entry:
        if rejected:
            raise HarnessError("记录带所有者的退回，它的审阅派发条目上却没有选择的引用")
        return None
    choice = {"choice": "reject" if rejected else "accept", "review_dispatch_id": ident, **_link(entry, "review_conflict")}
    if rejected:
        conflict = record["review_conflict"]
        fields = {field: _link(conflict, field) for field in REJECTION}
        if set(conflict) != set(REJECTION):
            raise HarnessError("记录上所有者退回的冲突带有多余的字段")
        choice.update(conflict_id=fields["conflict_id"], reason=fields["reason"])
    return choice


def _verdict(rows):
    """One attempt's judgment of one finding from its rows in every entry of the attempt, and the row chosen:
    a counted open, else a counted resolved, else unjudged (rows none counted) or absent (no row)."""
    for written in ("open", "resolved"):
        chosen = [row for row in rows if row.counted and row.written == written]
        if chosen:
            return written, chosen[-1]
    return ("unjudged", rows[-1]) if rows else ("absent", None)


def _clip_texts(values, room=TEXT_LIMIT):
    """Evidence strings cut to ``room`` characters in all, and whether anything was cut."""
    kept = []
    for value in values:
        if len(value) > room:
            return [*kept, value[:room]], True
        kept.append(value)
        room -= len(value)
    return kept, False


def _clipped(record):
    """A record as status RUN shows it: each finding's message, location and latest evidence cut to TEXT_LIMIT
    characters, with a mark where cut."""
    for row in (*record["findings"], *record["advisory"]):
        for field in ("location", "message"):
            if isinstance(row[field], str) and len(row[field]) > TEXT_LIMIT:
                row[field], row[field + "_truncated"] = row[field][:TEXT_LIMIT], True
        if row.get("latest"):
            row["latest"]["evidence"], cut = _clip_texts(row["latest"]["evidence"])
            if cut:
                row["latest"]["evidence_truncated"] = True
    return record


def _original(row, step, index):
    finding = step.entry["review"]["findings"][index]
    row.update(label=finding["id"], location=deepcopy(finding["location"]), message=deepcopy(finding["message"]))
    return finding


def _review_waivers(run, scope, review):
    item, step = review
    if step is not None:
        return step.waived
    return review_progress.bound_deduction(run, scope, item["review_source"]["dispatch_id"])[1].keys()


def _derive(run, scope, groups, fold):
    """Per attempt counts and finding rows, with groups in attempt order as (attempt, review_items)."""
    rows, raised_in, latest, advisory = {}, {}, {}, []
    for attempt, items in groups:
        steps = (step for _, step in items if step is not None)
        for step in steps:
            for judgment in step.judgments:
                rows.setdefault((judgment.identity, attempt), []).append(judgment)
                if judgment.counted:
                    latest[judgment.identity] = (attempt, step, judgment)
            for ident in step.raised:
                raised_in[ident] = (attempt, step)
            # Reported by the entries that raise blocking findings; an advisory one never enters a disposition.
            for index, finding in enumerate(step.entry["review"]["findings"] if step.admissible else ()):
                if finding["severity"] == "advisory":
                    row = {"review_dispatch_id": step.entry["review_source"]["dispatch_id"], "finding_index": index}
                    _original(row, step, index)
                    row.update(basis=deepcopy(finding.get("basis")), raised_attempt=attempt)
                    advisory.append(row)

    counts, status, last, seen = [], {}, {}, []
    for attempt, items in groups:
        tally = dict.fromkeys(("resolved", "reopened", "still_open", "unobserved"), 0)
        first_waived = _review_waivers(run, scope, items[0]) if items else set()
        last_waived = _review_waivers(run, scope, items[-1]) if items else set()
        for ident in seen:
            if ident in first_waived:
                continue
            verdict, _ = _verdict(rows.get((ident, attempt), []))
            if verdict == "open":
                tally["reopened" if last.get(ident) == "resolved" else "still_open"] += 1
            else:
                tally["resolved" if verdict == "resolved" else "unobserved"] += 1
        kinds = Counter()
        # The fold's rule replayed over what it counted: open after this attempt's entries.
        for step in (step for _, step in items if step is not None):
            for judgment in step.judgments:
                if judgment.counted:
                    status[judgment.identity] = last[judgment.identity] = judgment.written
            for ident in step.raised:
                status[ident] = "open"
                seen.append(ident)
                kinds[step.entry["review"]["findings"][ident[1]]["basis"]["kind"]] += 1
        counts.append({"new_blocking": sum(kinds.values()), "new_by_basis": dict(kinds), **tally,
                       "waived": len(first_waived),
                       "open_after": sum(value == "open" and ident not in last_waived for ident, value in status.items())})

    findings, order = [], [attempt for attempt, _ in groups]
    for ident in fold.issues:
        raised_attempt, step = raised_in[ident]
        source = step.entry["review_source"]
        row = {"review_dispatch_id": ident[0], "finding_index": ident[1]}
        finding = _original(row, step, ident[1])
        row.update(basis=deepcopy(finding["basis"]), artifact=source["artifact"], artifact_digest=source["artifact_digest"],
                   raised_attempt=raised_attempt, status=fold.status[ident])
        if ident in fold.waived:
            row.update(status="waived", waiver_id=fold.waived[ident])
        # Every attempt after the one that raised it; the raising attempt itself is never a judgment.
        later = order[order.index(raised_attempt) + 1:]
        verdicts = [(attempt, *_verdict(rows.get((ident, attempt), []))) for attempt in later]
        row["judgments"] = [{"attempt": attempt, "written": chosen.written, "counted": chosen.counted}
                            for attempt, _, chosen in verdicts if chosen is not None]
        row["open_judgments"] = sum(verdict == "open" for _, verdict, _ in verdicts)
        streak, since, unobserved, skipped = 0, None, 0, 0
        for attempt, verdict, _ in reversed(verdicts):
            if verdict == "resolved":
                break
            if verdict == "open":
                streak, since, unobserved = streak + 1, attempt, skipped
            else:
                skipped += 1
        judged = [verdict for _, verdict, _ in verdicts if verdict in ("open", "resolved")]
        row.update(open_streak=streak, open_streak_since_attempt=since, unobserved_in_streak=unobserved,
                   reopened=sum(a == "resolved" and b == "open" for a, b in zip(judged, judged[1:])))
        row["latest"] = None
        if ident in latest:
            attempt, step, judgment = latest[ident]
            row["latest"] = {"attempt": attempt, "review_dispatch_id": step.entry["review_source"]["dispatch_id"],
                             "written": judgment.written, "evidence": deepcopy(judgment.evidence)}
        findings.append(row)
    return counts, findings, advisory


def task_record(run, task_id, fold, *, limit, unavailable=()):
    """A task's rework record from the fold of its review_history and the ledger (design 2, 3.2).

    One row per invoked worker dispatch, by the attempt its receipt numbered; every record of the attempt is one
    of its reviews. Finding texts are kept whole; a projection cuts them. ``limit`` is the effective limit for this task.
    """
    history = _history(run, task_id)
    # Its key decides acceptance, so a record kept as null or {} is damaged, not absent.
    accepted = task_id in run["accepted"]
    holding = run["accepted"][task_id] if accepted else None
    artifact = _link(holding, "review_artifact") if accepted else None
    workers = _workers(run, task_id)
    attempts = [_link(entry["worker_receipt"], "attempt") for entry in workers]
    # Neither pending entry is ever an accepted task's, so its conclusions rest on accepted[T] and its own records.
    mine = {field: not accepted and _owner(run, field, unavailable) == task_id for field in PENDING}
    pending = run["pending_task"] if mine["pending_task"] else {}
    awaiting = run["pending_acceptance"] if mine["pending_acceptance"] else {}
    kept = {attempt: [] for attempt in attempts}
    for record, items in review_progress.review_items(history, fold.steps, False):
        kept[_link(record, "attempt")].append((record, items))
    # The runtime writes accepted[T] naming the approval it accepted, already one of the task's records and an approval
    # by the rule the conclusions read (one the owner accepted over a veto included), with that record's own source.
    if accepted and not any(record.get("artifact") == artifact and _approves(items)
                            and ("review_source" not in holding or _link(holding, "review_source") == record["review_source"])
                            for records in kept.values() for record, items in records):
        raise HarnessError("accepted 记录所指的不是该任务一条批准且可用的审阅记录")
    rows, groups, sized = [], [], []
    for entry, attempt in zip(workers, attempts):
        records = kept[attempt]
        last = records[-1][0] if records else None
        reviews = [item for _, items in records for item in items]
        choices = [_choice(run, record) for record, _ in records]
        flight = pending.get("attempt") == attempt
        if entry.get("status") == "running":
            outcome = "running"
        elif flight:
            outcome = pending["stage"]
        elif last is None:
            # No record remains; the ledger holds no reliable cause (a failed verification's feedback is overwritten).
            outcome = "no_review"
        elif choices[-1] is not None and choices[-1]["choice"] == "reject":
            # The approval the owner returned through a review conflict, invalidated by that choice.
            outcome = "rejected_by_operator"
        elif last.get("status") == "invalidated":
            outcome = "invalidated"
        elif not _approves(records[-1][1]):
            outcome = "rejected"
        elif ((accepted and artifact == last["artifact"])
              or (awaiting.get("attempt"), awaiting.get("review_source")) == (attempt, last["review_source"])):
            outcome = "approved"
        else:
            outcome = "approval_not_accepted"
        holder = pending if flight else last
        # Its key decides a measurement, so a null one is damaged, not unmeasured; every field is read here, so one
        # missing a field makes this record unavailable, not a later reader fail.
        size = ({key: deepcopy(holder["candidate_size"][key]) for key in SIZE_FIELDS}
                if holder is not None and "candidate_size" in holder else None)
        change = None
        if size is not None:
            base = next(((number, earlier) for number, earlier in reversed(sized)
                         if earlier["base_commit"] == size["base_commit"]), None)
            if base is not None:
                change = {"from_attempt": base[0],
                          **{key: size[key] - base[1][key] for key in ("added_lines", "deleted_lines", "diff_bytes")}}
            sized.append((attempt, size))
        rows.append({"attempt": attempt, "worker_dispatch_id": entry["id"], "exempt": bool(entry.get("attempt_exemption")),
                     "worker_outcome": entry.get("worker_outcome"), "outcome": outcome,
                     "termination_reason": entry.get("termination_reason"),
                     "operator_choice": next((choice for choice in reversed(choices) if choice is not None), None),
                     "decision": deepcopy(entry.get("directive_source")),
                     "snapshot_digest": holder.get("snapshot_digest") if holder is not None else None,
                     "size": size, "change": change,
                     "reviews": list(_reviews(reviews, run=run, scope=task_id))})
        groups.append((attempt, reviews))
    counts, findings, advisory = _derive(run, task_id, groups, fold)
    used = run["attempts"].get(task_id, 0) - sum(bool(entry.get("attempt_exemption")) for entry in workers)
    return {"accepted": accepted,
            "work_attempts": {"used": used, "limit": limit, "remaining": max(limit - used, 0)},
            "attempts": [{**row, **count} for row, count in zip(rows, counts)],
            "findings": findings, "advisory": advisory}


def final_record(run, fold):
    """The whole run's rework record from the fold of final_history (whole_run=True): one row per attempt with its
    approved batches and its own review. An approval the owner returned keeps its record's status, rejected;
    its operator_choice names the source."""
    groups = list(review_progress.review_items(run["final_history"], fold.steps, True))
    counts, findings, advisory = _derive(
        run, "final", [(record["attempt"], items) for record, items in groups], fold)
    used = budgets.final_rejections_used(run)
    limit = limits.effective(run).value("final_rejections")
    return {"final_rejections": {"used": used, "limit": limit, "remaining": max(0, limit - used)},
            "attempts": [{"attempt": record["attempt"], "head": record["head"], "outcome": record["status"],
                          "operator_choice": _choice(run, record),
                          "rereview_of": record["rereview"]["attempt"] if "rereview" in record else None,
                          "reviews": list(_reviews(items)),
                          **count} for (record, items), count in zip(groups, counts)],
            "findings": findings, "advisory": advisory}


def _guarded(compute):
    try:
        return compute()
    except FAILURES as error:
        return {"unavailable": first_line(error)}


def _status_record(record):
    clipped = _clipped(record)
    clipped["open_findings"] = [row for row in clipped["findings"] if row["status"] == "open"]
    return clipped


def status_view(run):
    """Project the saved ledger with shared shape checks and per-record derivation guards."""
    damage = ledger_shapes.by_scope(run)
    view = {"source": "ledger", "tasks": {}, "final": None}
    if None in damage:
        return {**view, "unavailable": str(damage[None])}
    current = limits.effective(run)
    recorded, tasks = set(_recorded(run)), _planned(run)
    unavailable = damage.keys() & set(tasks)
    for task_id in tasks:
        if task_id in damage:
            view["tasks"][task_id] = {"unavailable": str(damage[task_id])}
        elif task_id in recorded:
            view["tasks"][task_id] = _guarded(lambda: _status_record(task_record(
                run, task_id, review_progress.fold(_history(run, task_id),
                                                   **review_progress.fold_deductions(run, task_id)),
                limit=current.task_attempts(task_id), unavailable=unavailable)))

    def final():
        folded = review_progress.fold(_history(run), whole_run=True, **review_progress.fold_deductions(run, "final"))
        return _status_record(final_record(run, folded)) if folded.steps else None
    view["final"] = {"unavailable": str(damage["final"])} if "final" in damage else _guarded(final)
    return view


def _size(row):
    return {"attempt": row["attempt"], "added_lines": row["size"]["added_lines"], "deleted_lines": row["size"]["deleted_lines"]}


def watch_view(summary):
    """watch RUN's rework: a digest of the status summary's, per unaccepted task and, once it has a record, for the
    whole run; every unavailable item is given as it is, an accepted task's too (a damaged accepted record is one).
    It reads only fields the records were built with."""
    view, tasks = summary["rework"], {}
    if "unavailable" in view:
        return {"unavailable": view["unavailable"]}
    for task_id, record in view["tasks"].items():
        if "unavailable" in record:
            tasks[task_id] = record
            continue
        if task_id in summary["accepted_tasks"]:
            continue
        sized = [row for row in record["attempts"] if row["size"] is not None]
        still = [row for row in record["findings"] if row["status"] == "open"]
        tasks[task_id] = {**record["work_attempts"],
                          "latest_attempt": record["attempts"][-1]["attempt"] if record["attempts"] else None,
                          "first_size": _size(sized[0]) if sized else None, "latest_size": _size(sized[-1]) if sized else None,
                          "open_blocking": len(still),
                          "waived_blocking": sum(row["status"] == "waived" for row in record["findings"]),
                          "longest_open_streak": max((row["open_streak"] for row in still), default=0)}
    result, final = {"tasks": tasks}, view["final"]
    if final is not None:
        result["final"] = final if "unavailable" in final else {
            "attempts": len(final["attempts"]),
            "final_rejections": final["final_rejections"],
            "open_blocking": sum(row["status"] == "open" for row in final["findings"]),
            "waived_blocking": sum(row["status"] == "waived" for row in final["findings"])}
    return result


def subject(run, packet, *, role, task_id, whole):
    """The history whose rework a role packet carries, (task ID, False) or ("final", True), or None (design 2, 3.4):
    a worker's own task once it has review history; for a commander, the current task of a task trigger while it is
    unaccepted with an invoked worker, or the whole run on a final trigger once ``whole``, its fold, has an entry.
    A review's packet carries none."""
    if role == "worker":
        return (task_id, False) if run["review_history"].get(task_id) else None
    trigger = packet.get("trigger") if role == "commander" else None
    if not isinstance(trigger, dict):
        return None
    current = trigger.get("current_task")
    if trigger.get("kind") == "task" and current not in run["accepted"] and current in _recorded(run):
        return current, False
    if trigger.get("kind") == "final" and whole is not None and whole.steps:
        return "final", True
    return None


def _texts(view):
    """The texts of a commander's rework that a cut shortens, as (holder, field): each decision's and owner's
    choice's reason, each open finding's location and message, and its latest evidence (a list, cut in all)."""
    for row in view["candidates"]:
        for source in (row.get("decision"), row.get("operator_choice")):
            if source is not None and "reason" in source:
                yield source, "reason"
    for row in view["open_findings"]:
        yield row, "location"
        yield row, "message"
        if row["latest"] is not None:
            yield row["latest"], "evidence"


def _length(text):
    return len(text) if isinstance(text, str) else sum(map(len, text))


def _cut(view, size):
    """``view`` with each of its texts cut to ``size`` characters, details_truncated set where any was cut."""
    result, cut = deepcopy(view), False
    for holder, field in _texts(result):
        text = holder[field]
        if _length(text) > size:
            holder[field] = text[:size] if isinstance(text, str) else _clip_texts(text, size)[0]
            cut = True
    if cut:
        result["details_truncated"] = True
    return result


def _bounded(view):
    """``view`` with its texts within REWORK_CONTEXT_CHARS in all, by the longest share that fits; a share of 0
    always does. Identities, attempt numbers, counts and bases are never cut nor counted (the row limits bound
    them); each cut text stays in the row of its source (the finding's artifact, latest.review_dispatch_id,
    decision.dispatch_id, operator_choice.artifact)."""
    size = shared_text_limit([_length(holder[field]) for holder, field in _texts(view)], REWORK_CONTEXT_CHARS)
    return view if size is None else _cut(view, size)


def _without(row, field):
    return {key: deepcopy(value) for key, value in row.items() if key != field}


def commander_view(record, task_id, directory):
    """A commander's rework from a task's or the whole run's record, the input indexes it publishes by digest, and
    whether it cut a latest evidence.

    Inline: the first measured attempt and the latest RECENT_ATTEMPTS, without their reviews; the open findings by
    open_streak, longest first, then as raised, at most OPEN_FINDINGS, without their judgments. candidates_index
    holds every attempt row and findings_index every finding row, then every advisory one, whole, each only once a
    row of its kind is not inline; cut texts alone publish nothing here. A cut latest evidence is read back through
    the packet's prior_reviews_index.
    """
    attempts, findings, advisory = record["attempts"], record["findings"], record["advisory"]
    first = next((index for index, row in enumerate(attempts) if row.get("size") is not None), None)
    shown = [row for index, row in enumerate(attempts) if index == first or index >= len(attempts) - RECENT_ATTEMPTS]
    still = sorted((row for row in findings if row["status"] == "open"), key=lambda row: -row["open_streak"])
    budget = "final_rejections" if "final_rejections" in record else "work_attempts"
    view, indexes = {"task_id": task_id, budget: deepcopy(record[budget]),
                     "candidates": [_without(row, "reviews") for row in shown]}, {}

    def index(field, rows):
        reference = publish_index(directory, rows)
        indexes[reference["artifact_digest"]] = reference
        view[field] = {"input_index": reference["artifact_digest"], "count": len(rows)}
    if len(shown) < len(attempts):
        index("candidates_index", attempts)
    view["open_findings"] = [_without(row, "judgments") for row in still[:OPEN_FINDINGS]]
    if len(view["open_findings"]) < len(findings) + len(advisory):
        index("findings_index", [*findings, *advisory])
    view["counts"] = {"open": len(still), "resolved": sum(row["status"] == "resolved" for row in findings),
                      "waived": sum(row["status"] == "waived" for row in findings),
                      "advisory": len(advisory)}
    bounded = _bounded(view)
    cut = [row["latest"] for row in bounded["open_findings"]] != [row["latest"] for row in view["open_findings"]]
    return bounded, indexes, cut


def worker_view(record):
    """A worker's rework: the earliest and latest measured attempts on the latest one's base_commit, null without an
    earlier one there. No budget and no streak."""
    sized = [row for row in record["attempts"] if row["size"] is not None]
    same = [row for row in sized if row["size"]["base_commit"] == sized[-1]["size"]["base_commit"]] if sized else []
    if len(same) < 2:
        return {"size": None}
    return {"size": {"base_commit": same[-1]["size"]["base_commit"], "first": _size(same[0]), "latest": _size(same[-1])}}


def packet_rework(run, history, fold, *, role, limits, directory):
    """The rework a role packet carries for ``history`` (as subject names it), derived from ``fold``: the one this
    packet's history check authenticated, None for a task without a review history; with the input indexes it
    publishes and whether it cut a latest evidence. A worker gets worker_view; a commander commander_view.
    The task record uses that task's effective work-attempt limit."""
    task_id, whole_run = history
    fold = review_progress.fold([]) if fold is None else fold
    record = final_record(run, fold) if whole_run else task_record(
        run, task_id, fold, limit=limits.task_attempts(task_id))
    return (worker_view(record), {}, False) if role == "worker" else commander_view(record, task_id, directory)
