"""The release gate (design 1, 3.2): an unresolved veto on a candidate holds its qualified approval for the operator.

A review original that fails the whole contract is redone and never reworked; when it still holds a recognisable
veto (a blocking finding with a statement, or ``open`` on a key of its frozen batch), that veto stays on its
candidate until a later qualified rejection registered in the history resolves it. A qualified approval later
than every unresolved veto then commits no task and completes no run: the run stops at a conflict, and the
operator accepts the approval or rejects it with a reason. Nothing is stored for a veto: every gate and every
choice derives it again from the dispatch entries, the histories, the originals and the frozen requests. The
operator's choice is the one record, ``review_conflict`` on the approval's dispatch entry.
"""
from __future__ import annotations

import hashlib
import re
from copy import deepcopy

from . import git, quota_wait, stops
from .contracts import _envelope_matches, review_approved
from .recovery import bound_bytes, bound_result, run_files, snapshot_digest
from .review_progress import _frozen_judgment, frozen_rows, kept_original
from .runtime_evidence import read_or_write
from .util import HarnessError, json_bytes

CONFLICT_ID = re.compile(r"conflict_([0-9a-f]{64})")
OPTIONS = {"accept": "--accept-review", "reject": "--reject-request"}
# The approval is earlier than an unresolved veto: it is released by no one, a later review decides.
HELD = "held"
IDENTITY = ("review_dispatch_id", "finding_index", "label", "artifact")


class Conflict:
    """A qualified approval later than every unresolved veto on its candidate, and the identity binding them."""

    def __init__(self, run, kind, task_id, digest, approval, vetoes, registered):
        self.kind, self.task_id, self.snapshot_digest = kind, task_id, digest
        self.approval, self.vetoes, self.registered = approval, vetoes, registered
        self.sha = snapshot_digest({
            "run_id": run["id"], "kind": kind, "task_id": task_id, "snapshot_digest": digest,
            "approval": {"dispatch_id": approval["dispatch_id"], "artifact_digest": approval["artifact_digest"]},
            "vetoes": [{"dispatch_id": veto["dispatch_id"], "artifact_digest": veto["artifact_digest"]} for veto in vetoes]})
        self.ident = "conflict_" + self.sha
        self.scope, self.outcome = ("final", "complete_run") if kind == "final_review" else ("task", "commit_task")


def _facts(original, rows):
    """The recognisable veto of an original: blocking findings with a statement, and open on frozen keys.

    Read from the object as returned: a defect elsewhere in it never hides them.
    """
    findings = original.get("findings")
    blocking = [(index, finding) for index, finding in enumerate(findings if isinstance(findings, list) else [])
                if isinstance(finding, dict) and finding.get("severity") == "blocking"
                and isinstance(finding.get("message"), str) and finding["message"].strip()]
    dispositions = original.get("finding_dispositions")
    dispositions = dispositions if isinstance(dispositions, dict) else {}
    opened = [(row, dispositions[row["key"]]) for row in rows
              if isinstance(dispositions.get(row["key"]), dict) and dispositions[row["key"]].get("status") == "open"]
    return blocking, opened


@stops.reads_evidence
def derive(context, kind, task_id, digest, approval):
    """None when ``approval`` (the source of a qualified approval this history registers on candidate ``digest``)
    is released, HELD when an unresolved veto is later than it, else the Conflict.

    The review dispatches of this run, kind, task and candidate, in dispatch order, each bound once by its ID: a
    dispatch the history registers (an invalidated or left record and an approved batch included) by its
    ``review_source``, else an invalid output kept as its own returned result. A strictly decoded original under
    its dispatch's identity that holds a recognisable veto and fails the whole contract is a veto; a later qualified
    rejection registered in the history resolves every veto before it, and nothing else does. Read on a settled
    history only: the gates run after its receipts are consumed. A bound original that is missing or changed is
    damaged evidence.
    """
    run, files = context.run, run_files(context)
    history = run["final_history"] if kind == "final_review" else run["review_history"].get(task_id, [])
    registered = {}
    for record in history:
        for item in (*record.get("approved_batches", ()), record):
            source = item.get("review_source")
            if isinstance(source, dict) and isinstance(source.get("dispatch_id"), str):
                registered[source["dispatch_id"]] = source
    if registered.get(approval["dispatch_id"]) != approval:
        raise HarnessError("待放行的批准不是这个候选上登记的审阅；保留证据")
    vetoes, found = [], None
    for position, entry in enumerate(run["dispatches"]):
        if (entry.get("role"), entry.get("kind"), entry.get("task_id"), entry.get("snapshot_digest")) != (
                "reviewer", kind, task_id, digest):
            continue
        ident = entry["id"]
        source = registered.get(ident)
        output = entry.get("invalid_output")
        if (source is None and entry.get("status") == "invalid" and isinstance(output, dict)
                and output.get("artifact") == str(context.directory / "dispatches" / ident / "returned-result.json")):
            source = output
        if source is None:
            continue
        raw, _ = bound_bytes(files.under("dispatches", ident, "returned-result.json"), source, "审阅")
        original = kept_original(raw)
        if not isinstance(original, dict):
            continue
        request, judgment = _frozen_judgment(run, ident, original, files=files)
        rows = frozen_rows(request)
        item = {"dispatch_id": ident, "artifact": source["artifact"], "artifact_digest": source["artifact_digest"],
                "original": original, "rows": rows}
        if judgment.state == "valid":
            if ident not in registered:
                continue
            if not review_approved(original):
                vetoes = []
                continue
            if ident == approval["dispatch_id"]:
                found = (position, item)
            continue
        blocking, opened = _facts(original, rows)
        if _envelope_matches(original, request["schema"]) and (blocking or opened):
            vetoes.append({**item, "position": position, "error": str(judgment.error), "blocking": blocking, "opened": opened})
    if found is None:
        raise HarnessError("待放行的批准在冻结请求下不是合格的批准；保留证据")
    if not vetoes:
        return None
    if vetoes[-1]["position"] > found[0]:
        return HELD
    return Conflict(run, kind, task_id, digest, found[1], vetoes, registered)


def _statement(context, conflict, row):
    """The finding an ``open`` row names, from the original of the review that reported it."""
    source = conflict.registered.get(row["review_dispatch_id"])
    if source is None:
        raise HarnessError("否决重开的问题在审阅历史中没有来源；保留证据")
    result, _ = bound_result(run_files(context).under("dispatches", source["dispatch_id"], "returned-result.json"),
                             source, "审阅")
    try:
        return deepcopy(result["findings"][row["finding_index"]])
    except (KeyError, IndexError, TypeError) as error:
        raise HarnessError("否决重开的问题不在来源审阅的 findings 中；保留证据") from error


@stops.reads_evidence
def report(context, conflict):
    """The conflict report: what the operator decides, decided by the originals and frozen requests alone.

    Each veto's original, the error its judgment gives, its blocking findings as written and its open rows as
    the findings they reopen; each item with the disposition of the same identity in this conflict's approval and
    its frozen request alone, null where that approval did not answer it one by one; and the approval's original,
    summary and identity rows.
    """
    approval = conflict.approval
    dispositions = approval["original"].get("finding_dispositions") or {}
    answers = {(row["review_dispatch_id"], row["finding_index"]): dispositions[row["key"]] for row in approval["rows"]}

    def answer(identity):
        return deepcopy(answers.get(identity))

    return {"run_id": context.run["id"], "conflict_id": conflict.ident, "kind": conflict.kind,
            "task_id": conflict.task_id, "snapshot_digest": conflict.snapshot_digest, "outcome": conflict.outcome,
            "approval": {"dispatch_id": approval["dispatch_id"], "artifact": approval["artifact"],
                         "artifact_digest": approval["artifact_digest"], "summary": approval["original"].get("summary"),
                         "dispositions": [{**{key: row[key] for key in IDENTITY if key != "artifact"},
                                           **deepcopy(dispositions[row["key"]])} for row in approval["rows"]]},
            "vetoes": [{"dispatch_id": veto["dispatch_id"], "artifact": veto["artifact"],
                        "artifact_digest": veto["artifact_digest"], "error": veto["error"],
                        "blocking": [{"finding_index": index, "finding": deepcopy(finding),
                                      "approval_disposition": answer((veto["dispatch_id"], index))}
                                     for index, finding in veto["blocking"]],
                        "open": [{**{key: row[key] for key in IDENTITY}, "finding": _statement(context, conflict, row),
                                  "disposition": deepcopy(value),
                                  "approval_disposition": answer((row["review_dispatch_id"], row["finding_index"]))}
                                 for row, value in veto["opened"]]}
                       for veto in conflict.vetoes]}


def _report_reference(context, conflict, value):
    path = context.directory / "review-conflicts" / f"{conflict.sha}.json"
    return path, {"artifact": str(path), "artifact_digest": hashlib.sha256(json_bytes(value)).hexdigest()}


def _publish_file(context, parts, path, value, label):
    """Reuse the bytes already written for this name, or write them; any other bytes are damaged evidence."""
    with stops.evidence_reads(source={"artifact": str(path)}):
        if read_or_write(run_files(context), parts, path, value) != json_bytes(value):
            raise HarnessError(f"{label}与原件推导的内容不符；保留证据")


def write_report(context, conflict):
    """Write (or find unchanged) the conflict report; its reference."""
    value = report(context, conflict)
    path, reference = _report_reference(context, conflict, value)
    _publish_file(context, ("review-conflicts", path.name), path, value, "审阅冲突报告")
    return reference


def conflict_stop(conflict, reference):
    source = {"request_id": conflict.ident, "task_id": conflict.task_id, "dispatch_id": conflict.approval["dispatch_id"],
              **reference}
    return stops.make("review_conflict", "unresolved_veto", source=source, data={
        "scope": conflict.scope, "outcome": conflict.outcome, "vetoes": [veto["dispatch_id"] for veto in conflict.vetoes]})


def _entry(run, dispatch_id):
    return next(entry for entry in run["dispatches"] if entry.get("id") == dispatch_id)


def _choice_path(context, digest):
    return context.directory / "review-conflicts" / "choices" / f"{digest}.json"


@stops.reads_evidence
def recorded_choice(context, dispatch_id):
    """The operator's choice saved on an approval's dispatch entry, read by its digest; None without one.

    The link to an operator's choice: a record's ``review_source.dispatch_id``; a record the choice rejected also
    names the conflict in its own ``review_conflict``.
    """
    reference = _entry(context.run, dispatch_id).get("review_conflict")
    if reference is None:
        return None
    digest = reference.get("artifact_digest") if isinstance(reference, dict) else None
    if (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest) or set(reference) != {"artifact", "artifact_digest"}
            or reference["artifact"] != str(_choice_path(context, digest))):
        raise HarnessError("审阅冲突选择的引用无效；保留证据")
    record, _ = bound_result(run_files(context).under("review-conflicts", "choices", f"{digest}.json"), reference, "审阅冲突选择")
    if (not isinstance(record, dict) or set(record) != {"run_id", "conflict_id", "choice", "reason", "report"}
            or record["run_id"] != context.run["id"] or record["choice"] not in OPTIONS
            or not isinstance(record["conflict_id"], str) or not CONFLICT_ID.fullmatch(record["conflict_id"])):
        raise HarnessError("审阅冲突选择文件与派发条目不符；保留证据")
    return record


def release(context, kind, task_id, digest, approval):
    """The release gate after a gate's own checks: None (released), HELD, or the conflict stop raised.

    An operator's accepting choice of this very conflict, saved on the approval's dispatch entry, releases it;
    the report is written before the stop, so a plain resume reports the same conflict and identity.
    """
    found = derive(context, kind, task_id, digest, approval)
    if not isinstance(found, Conflict):
        return found
    chosen = recorded_choice(context, approval["dispatch_id"])
    if chosen is not None and (chosen["conflict_id"], chosen["choice"]) == (found.ident, "accept"):
        return None
    reference = write_report(context, found)
    target = "完成 run" if found.scope == "final" else f"提交任务 {task_id}"
    raise HarnessError(f"候选上有 {len(found.vetoes)} 份未解除的否决（读得出但不合格的审阅），合格批准不能直接{target}；"
                       f"报告：{reference['artifact']}。所有者核对后接受：resume RUN --accept-review {found.ident}；"
                       f"或附理由退回：resume RUN --reject-request FILE（request_id={found.ident}）；或 abandon",
                       stop=conflict_stop(found, reference))


def read_accept(value):
    """``--accept-review CONFLICT_ID``: a conflict identity, checked before any write."""
    if not isinstance(value, str) or not CONFLICT_ID.fullmatch(value):
        raise HarnessError("--accept-review 需要冲突停止的 request_id（conflict_<sha256>）",
                           stop=stops.make("invalid_input", "cli_arguments", data={"option": "--accept-review"}))
    return value


def live(context):
    """The conflict of the live candidate at the run's actual stage, or None; it reads only, as the gates do.

    The approval is the one the gate's own derivation would release but for this conflict (``pending_approval``,
    ``releasable``), never the saved stop, nor a pending acceptance's candidate when the worktree holds another
    one. An acceptance intent is written only after its gate passed, so its recovery has nothing to choose.
    """
    from .finalization import releasable
    from .task_lifecycle import pending_approval
    run = context.run
    snapshot = context.snapshot()
    digest = snapshot_digest(snapshot)
    pending = run.get("pending_acceptance")
    if pending is not None:
        if "intent" in pending or pending.get("snapshot_digest") != digest:
            return None
        found = derive(context, "review", pending["task_id"], digest, pending_approval(context, pending))
    elif (not run["tasks"] or any(task["id"] not in run["accepted"] for task in run["tasks"])
          or any(key in run for key in ("pending_task", "pending_post_accept", "pending_revision"))
          or snapshot["head"] != run["expected_head"]):
        return None
    else:
        commit = run["expected_head"]
        tree = git.git(context.worktree, "rev-parse", "--verify", f"{commit}^{{tree}}", effect=git.READ,
                       binding=run["worktree_binding"]).strip()
        approved = releasable(context, digest, commit, tree)
        if approved is None:
            return None
        found = derive(context, "final_review", "final", digest, approved[-1][1]["review_source"])
    return found if isinstance(found, Conflict) else None


def stale(conflict_id, choice):
    return HarnessError("request_id 不是 run 此刻停在的审阅冲突（候选、阶段或否决已变，run 已离开这次停止，或有待结算的结果）；"
                        "用 status RUN 核对，普通 resume RUN（已保存的接受由放行门重放）再次停在同一冲突时再选择",
                        stop=stops.make("invalid_input", "stale_request", data={"option": OPTIONS[choice]},
                                        source={"request_id": conflict_id}))


def _standing(context, conflict_id, choice):
    """The live conflict ``conflict_id`` names and the choice its approval holds, or the stale request raised.

    A choice holds while the ledger's saved stop is this conflict, the one place its identity is given to the owner,
    and the live candidate derives it again. A choice already saved also holds in the ledger the scheduling's first
    save leaves before the release gate replays it: running, without a stop or a wait. Any other stop, a pause or a
    wait means the run went on after the conflict; a plain resume replays the saved choice there. The stop is read
    as every observer reads it, its projection: a precondition of the owner's input, never of scheduling.
    """
    run = context.run
    shown = stops.project_ledger(run, omit_detail=True)
    if shown is not None and (shown["kind"], shown["reason"], shown["source"].get("request_id")) != (
            "review_conflict", "unresolved_veto", conflict_id):
        raise stale(conflict_id, choice)
    found = live(context)
    if found is None or found.ident != conflict_id:
        raise stale(conflict_id, choice)
    saved = _entry(run, found.approval["dispatch_id"]).get("review_conflict")
    if shown is None and (saved is None or run["status"] != "running" or quota_wait.project(run) is not None):
        raise stale(conflict_id, choice)
    return found, saved


def prepare_choice(context, conflict_id, choice, reason=None):
    """Every check of an operator's choice on a conflict, before any write; ``publish_choice`` writes it.

    The conflict stands first (``_standing``): once the run went elsewhere, a choice contradicting the saved one is
    as stale as any other. An approval that already holds another choice refuses this one; the same choice, already
    saved, is adopted unchanged.
    """
    option = OPTIONS[choice]
    found, saved = _standing(context, conflict_id, choice)
    _, report_reference = _report_reference(context, found, report(context, found))
    record = {"run_id": context.run["id"], "conflict_id": conflict_id, "choice": choice, "reason": reason,
              "report": report_reference}
    digest = hashlib.sha256(json_bytes(record)).hexdigest()
    reference = {"artifact": str(_choice_path(context, digest)), "artifact_digest": digest}
    if saved is not None and saved != reference:
        raise HarnessError("这份批准已有操作者的另一个选择；保留原选择",
                           stop=stops.make("invalid_input", "conflicting_retry", data={"option": option}))
    return {"conflict": found, "record": record, "reference": reference, "adopted": saved is not None}


def publish_choice(context, prepared, *, adopted=None, limit_raise=None):
    """Check the conflict once more as ``prepare_choice`` did, then write the choice file and save the choice, its
    effect, configuration adoption and limit increase together: a stale choice writes nothing at all.

    The same choice already saved (``adopted``) is checked the same way and saves only the new adoption and increase. Accepting
    writes only the choice: every gate still runs, and replays it. Rejecting voids the approval in the same save
    and leaves the conflict and its reason on its record, in either history, so a record without them is one no
    rejection voided: a task's pending acceptance ends, its approval record is invalidated and the commander
    decides with the reason; a whole-run approval becomes a rejection of its snapshot (``final.json`` is not
    rewritten).
    """
    from .finalization import feedback_view
    conflict, record, reference = prepared["conflict"], prepared["record"], prepared["reference"]
    again, _ = _standing(context, conflict.ident, record["choice"])
    run, approval = context.run, conflict.approval["dispatch_id"]
    def apply_resume_inputs():
        if adopted is not None:
            run["adopted_config"] = adopted
        if limit_raise is not None:
            run["limit_raises"] = [*run["limit_raises"], limit_raise]

    if prepared["adopted"]:
        if adopted is not None or limit_raise is not None:
            with context.publish():
                apply_resume_inputs()
        return
    write_report(context, again)
    path = _choice_path(context, reference["artifact_digest"])
    _publish_file(context, ("review-conflicts", "choices", path.name), path, record, "审阅冲突选择文件")
    entry = _entry(run, approval)
    link = {"conflict_id": conflict.ident, "reason": record["reason"], **record["report"]}
    rejected = record["choice"] == "reject"
    if rejected and conflict.scope == "task":
        voided = next(item for item in run["review_history"][conflict.task_id]
                      if (item.get("review_source") or {}).get("dispatch_id") == approval)
    elif rejected:
        voided = next(item for item in run["final_history"]
                      if item.get("status") == "approved" and (item.get("review_source") or {}).get("dispatch_id") == approval)
    with context.publish():
        apply_resume_inputs()
        entry["review_conflict"] = dict(reference)
        if rejected and conflict.scope == "task":
            voided.update(status="invalidated", review_conflict=dict(link))
            run.pop("pending_acceptance")
            run["feedback"] = {"task_id": conflict.task_id, "review_conflict": link}
        elif rejected:
            voided.update(status="rejected", review_conflict=link)
            run["feedback"] = {"final_review": feedback_view(voided)}
    context.observe("review_conflict_chosen", conflict_id=conflict.ident, choice=record["choice"], dispatch_id=approval,
                    artifact=reference["artifact"], **({"task_id": conflict.task_id} if conflict.scope == "task" else {}))
