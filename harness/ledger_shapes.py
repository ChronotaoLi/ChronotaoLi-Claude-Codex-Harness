"""Pure shape checks shared by recovery and ledger-only rework views."""
from collections import Counter
from dataclasses import dataclass
from enum import Enum
import re

from . import finding_waivers, limits
from .config import Config, DEFAULTS
from .contracts import DISPOSITION, REVIEW, REVIEW_OPTIONAL, core_schema, core_value, validate_structure
from .operations import first_line
from .provider_failures import EXEMPT
from .review_progress import entries
from .util import HarnessError, one_line


class _Unowned(Enum):
    DISPATCH = "unowned"


UNOWNED = _Unowned.DISPATCH


@dataclass(frozen=True)
class Damage:
    """One unreadable ledger field and the records that depend on it."""

    scope: str | None | _Unowned
    field: str
    problem: str

    def __str__(self):
        return one_line(f"{self.field}：{self.problem}")


def _task_ids(run):
    tasks = run.get("tasks")
    if not isinstance(tasks, list):
        return set()
    return {task["id"] for task in tasks if isinstance(task, dict) and isinstance(task.get("id"), str)}


def _scope(ident, tasks):
    if not isinstance(ident, str):
        return UNOWNED
    if ident == "run":
        return None
    if ident == "final" or ident in tasks:
        return ident
    return UNOWNED


REVIEW_CORE = core_schema(REVIEW, REVIEW_OPTIONAL)


def _structure_problem(value, schema, path):
    try:
        validate_structure(value, schema, path)
    except HarnessError as error:
        field, _, problem = str(error).rpartition(": ")
        return field, problem


def review_copy_problems(review, path):
    """Core of a saved copy, without its optional memory approvals or frozen keys."""
    core = core_value(review, (*REVIEW_OPTIONAL, "finding_dispositions"))
    if bad := _structure_problem(core, REVIEW_CORE, path):
        yield bad
        return
    dispositions = review.get("finding_dispositions", {})
    field = path + ".finding_dispositions"
    if not isinstance(dispositions, dict):
        yield field, "必须是对象"
        return
    for key, disposition in dispositions.items():
        if bad := _structure_problem(disposition, DISPOSITION, f"{field}.{key}"):
            yield bad


def _sized(holder, measured):
    if not measured:
        return "candidate_size" not in holder
    value = holder.get("candidate_size")
    counts = {"diff_bytes", "added_lines", "deleted_lines", "binary_files"}
    return (isinstance(value, dict) and set(value) == counts | {"base_commit"}
            and all(type(value[key]) is int and value[key] >= 0 for key in counts)
            and isinstance(value["base_commit"], str))


def _review_history(run):
    if not isinstance(run, dict):
        yield Damage(None, "state.json", "必须是对象")
        return
    history = run.get("review_history")
    if not isinstance(history, dict):
        yield Damage(None, "review_history", "必须是对象")
        return
    tasks = _task_ids(run)
    for tid, records in history.items():
        field = f"review_history.{tid}"
        scope = tid if tid in tasks else UNOWNED
        if not isinstance(records, list):
            yield Damage(scope, field, "必须是列表")
            continue
        try:
            entries(records)
        except HarnessError as error:
            yield Damage(scope, field, first_line(error))
            continue
        for index, record in enumerate(records):
            path = f"{field}[{index}]"
            if not _sized(record, bool(record.get("diff_artifact"))):
                yield Damage(scope, path + ".candidate_size", "必须恰随 diff_artifact 出现且形状合格")
            if "review" in record:
                for bad, problem in review_copy_problems(record["review"], path + ".review"):
                    yield Damage(scope, bad, problem)
    pending = run.get("pending_task")
    stage = pending.get("stage") if isinstance(pending, dict) else None
    if stage in ("reviewing", "verifying") and not _sized(pending, stage == "reviewing"):
        tid = pending.get("task_id")
        scope = tid if isinstance(tid, str) and tid in tasks else UNOWNED
        yield Damage(scope, "pending_task.candidate_size", "必须恰在 reviewing 阶段出现且形状合格")


def _final_history(run, *, observing=False):
    from .finalization import observed_rereview_origins, rereview_origins, validate_final_records

    try:
        validate_final_records(run.get("final_history") if isinstance(run, dict) else None)
        (observed_rereview_origins if observing else rereview_origins)(run)
    except HarnessError as error:
        yield Damage("final", "final_history", first_line(error))


def decision_source_problem(value, decisions, before):
    """Whether the source has the shape and position of an earlier commander decision."""
    if (not isinstance(value, dict) or set(value) != {"dispatch_id", "action", "reason"}
            or not isinstance(value["dispatch_id"], str) or value["action"] not in ("implement", "revise")
            or not isinstance(value["reason"], str) or len(value["reason"]) > 4000):
        return "必须只含 dispatch_id、action（implement 或 revise）与至多 4000 字符的 reason"
    if decisions.get(value["dispatch_id"], before) >= before:
        return "必须引用此前的指挥决定"


def decision_positions(dispatches):
    return {entry["id"]: index for index, entry in enumerate(dispatches)
            if isinstance(entry, dict) and isinstance(entry.get("id"), str)
            and (entry.get("role"), entry.get("kind"), entry.get("task_id")) == ("commander", "decide", "run")}


def attempt_exemption_valid(entry, tasks):
    """Check the stored shape and relative artifact identity without opening evidence."""
    exemption, ident, task = entry["attempt_exemption"], entry.get("id"), entry.get("task_id")
    if (not isinstance(task, str) or task not in tasks or entry.get("role") != "worker" or entry.get("invoked") is not True
            or not isinstance(ident, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}", ident)
            or not isinstance(exemption, dict) or not isinstance(exemption.get("artifact"), str)
            or not exemption["artifact"].startswith("/")
            or not isinstance(exemption.get("artifact_digest"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", exemption["artifact_digest"])):
        return False
    if exemption.get("basis") == "provider_error":
        return (set(exemption) == {"basis", "code", "artifact", "artifact_digest"}
                and exemption["code"] in EXEMPT
                and exemption["artifact"].endswith(f"/dispatches/{ident}/process.stdout")
                and entry.get("worker_receipt_consumed") == "provider_failure" and entry.get("status") == "failed")
    return (set(exemption) == {"blocker_kind", "artifact", "artifact_digest"}
            and exemption["blocker_kind"] in ("environment", "operator")
            and exemption["artifact"].endswith(f"/dispatches/{ident}/returned-result.json"))


def _dispatches(run):
    from .dispatch import JUDGED

    dispatches = run.get("dispatches") if isinstance(run, dict) else None
    if not isinstance(dispatches, list):
        yield Damage(None, "dispatches", "必须是列表")
        return
    tasks, seen, decisions = _task_ids(run), {}, decision_positions(dispatches)
    for index, entry in enumerate(dispatches):
        field = f"dispatches[{index}]"
        if not isinstance(entry, dict):
            yield Damage(UNOWNED, field, "必须是对象")
            continue
        tid, ident, role = entry.get("task_id"), entry.get("id"), entry.get("role")
        scope = _scope(tid, tasks)
        if scope is UNOWNED:
            yield Damage(scope, field + ".task_id", "必须引用派发所属的任务、run 或 final")
        if not isinstance(ident, str):
            yield Damage(scope, field + ".id", "必须是字符串")
        elif ident in seen:
            yield Damage(scope, field + ".id", "派发 ID 重复")
            if seen[ident] != scope:
                yield Damage(seen[ident], field + ".id", "派发 ID 重复")
        else:
            seen[ident] = scope
        if role not in ("commander", "worker", "reviewer", "verification"):
            yield Damage(scope, field + ".role", "角色无效")
        if role in ("commander", "worker", "reviewer"):
            if entry.get("status") not in ("running", "completed", "failed", *JUDGED):
                yield Damage(scope, field + ".status", "模型派发状态无效")
        if (role in ("commander", "worker", "reviewer") or "invoked" in entry) and type(entry.get("invoked")) is not bool:
            yield Damage(scope, field + ".invoked", "必须是布尔值")
        if "directive_source" in entry:
            problem = ("只能在已调用的 worker 派发上" if role != "worker" or entry.get("invoked") is not True
                       else decision_source_problem(entry["directive_source"], decisions, index))
            if problem is not None:
                yield Damage(scope, field + ".directive_source", problem)
        if "attempt_exemption" in entry and not attempt_exemption_valid(entry, tasks):
            yield Damage(scope, field + ".attempt_exemption", "任务尝试豁免来源形状无效")


def _call_limits(run):
    from .dispatch import MODEL_ROLES

    dispatches = run.get("dispatches") if isinstance(run, dict) else None
    if not isinstance(dispatches, list):
        return
    tasks = _task_ids(run)
    snapshot = run.get("config_snapshot")
    roles = snapshot.get("roles") if isinstance(snapshot, dict) else None
    for index, entry in enumerate(dispatches):
        if not isinstance(entry, dict):
            continue
        role = entry.get("role")
        if role in MODEL_ROLES and entry.get("invoked") is True:
            role_key = "fable" if role == "commander" and run.get("commander") == "fable" else role
            model = roles.get(role_key) if isinstance(roles, dict) else None
            cli = model.get("cli") if isinstance(model, dict) else None
            problem = limits.call_limits_problem(entry.get("call_limits"), cli)
        elif "call_limits" in entry:
            problem = "只能在已调用的模型派发上"
        else:
            continue
        if problem is not None:
            yield Damage(_scope(entry.get("task_id"), tasks), f"dispatches[{index}].call_limits", problem)


def _attempts(run):
    attempts = run.get("attempts") if isinstance(run, dict) else None
    if not isinstance(attempts, dict):
        yield Damage(None, "attempts", "必须是对象")
        return
    tasks = _task_ids(run)
    for tid, value in attempts.items():
        if type(value) is not int or value < 0:
            yield Damage(tid if tid in tasks else UNOWNED, f"attempts.{tid}", "必须是非负整数")
    dispatches = run.get("dispatches")
    if not isinstance(dispatches, list):
        return
    actual = Counter()
    for index, entry in enumerate(dispatches):
        if not isinstance(entry, dict) or entry.get("role") != "worker" or entry.get("invoked") is not True:
            continue
        tid, receipt = entry.get("task_id"), entry.get("worker_receipt")
        if not isinstance(tid, str) or tid not in tasks:
            continue
        actual[tid] += 1
        number = receipt.get("attempt") if isinstance(receipt, dict) else None
        if type(number) is not int or number != actual[tid]:
            yield Damage(tid, f"dispatches[{index}].worker_receipt.attempt",
                         f"必须是该任务按派发顺序的调用号 {actual[tid]}")
    for tid in sorted(tasks):
        count = attempts.get(tid, 0)
        if type(count) is int and count >= 0 and count != actual[tid]:
            yield Damage(tid, f"attempts.{tid}", f"与已调用的 worker 派发数 {actual[tid]} 不符")


def _limits(run):
    try:
        limits.effective(run)
    except limits.InvalidLimits as error:
        yield Damage(None, error.field, error.problem)


def _config_snapshot(run):
    snapshot = run.get("config_snapshot") if isinstance(run, dict) else None
    try:
        if not isinstance(snapshot, dict):
            raise HarnessError("必须是对象")
        for section, defaults in DEFAULTS.items():
            values = snapshot.get(section)
            if not isinstance(values, dict):
                raise HarnessError(f"{section} 必须为配置表")
            if missing := sorted(defaults.keys() - values.keys()):
                raise HarnessError(f"{section}.{missing[0]} 缺失；当前协议不补写旧版本默认值")
        Config.validate(snapshot)
    except HarnessError as error:
        yield Damage(None, "config_snapshot", first_line(error))


def _adopted_config(run):
    try:
        Config.validate_adopted(run.get("adopted_config") if isinstance(run, dict) else None)
    except HarnessError as error:
        yield Damage(None, "adopted_config", first_line(error))


PLAN_APPROVAL_ID = re.compile(r"(?:proposal|plan)_[0-9a-f]{64}")


def _plan_approvals(run):
    values = run.get("plan_approvals") if isinstance(run, dict) else None
    if (not isinstance(values, list)
            or any(not isinstance(value, str) or PLAN_APPROVAL_ID.fullmatch(value) is None for value in values)
            or len(set(values)) != len(values)):
        yield Damage(None, "plan_approvals", "必须是唯一的计划批准 ID 列表")


CHECKS = (_review_history, _final_history, _dispatches, _call_limits, _attempts, _limits, _config_snapshot, _adopted_config,
          finding_waivers.validate_rows, _plan_approvals)


def require(run):
    """Refuse the first damaged field before a runtime load can proceed."""
    for check in CHECKS:
        for damage in check(run):
            raise HarnessError(f"运行台账字段无效：{damage}；保留原文件并核对证据")


def by_scope(run):
    """Return the first damage for each affected scope, including unowned fields."""
    result = {}
    for check in CHECKS:
        damages = _final_history(run, observing=True) if check is _final_history else check(run)
        for damage in damages:
            result.setdefault(damage.scope, damage)
    return result
