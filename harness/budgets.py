"""Runtime budget gates and accounting derived from the ledger."""

from collections import Counter

from . import ledger_shapes, limits, stops
from .config import DISPATCH_ROLES
from .contracts import validate_work_bounds, validate_work_core
from .diagnostics import remaining_model_calls
from .ledger_shapes import attempt_exemption_valid
from .operations import first_line
from .recovery import bound_result, returned_result_files
from .services import RuntimeService
from .util import HarnessError
from .worker_receipts import delivered_work_contract


def work_attempts(run):
    """Project saved accounting without changing the monotonic invocation totals.

    Work counting spares only evidence-bound exemptions: environment/operator
    waits and provider quota, rate-limit, overload, authentication and transport
    failures.
    """
    attempts = dict(run.get("attempts", {}))
    for entry in run.get("dispatches", []):
        if isinstance(entry, dict) and entry.get("attempt_exemption"):
            task_id = entry.get("task_id")
            attempts[task_id] = attempts.get(task_id, 0) - 1
    return attempts


def attempt_limit_error(task_id, limit, used):
    data = stops.limit_data(f"task_attempts.{task_id}", limit, "next", used + 1)
    return HarnessError(
        f"{task_id} 已达工作尝试次数上限（已用 {used}，上限 {limit}）；"
        f"先看 status RUN 的 rework.tasks.{task_id}，也可用 constrain RUN FILE 登记任务约束",
        stop=stops.make("budget", "task_attempts", data={**data, "used": used}, source={"task_id": task_id}))


def final_rejections_used(run):
    """Count qualified final vetoes registered in history, once per review."""
    return sum(record["status"] == "left_rejected"
               or (record["status"] == "rejected" and "review_conflict" not in record)
               for record in run["final_history"])


INTERRUPTED_CALLS = ("cancelled", "interrupted")


def _guarded(compute):
    try:
        return compute()
    except (HarnessError, KeyError, TypeError, AttributeError) as error:
        return {"unavailable": first_line(error)}


def _count_budget(used, initial, limit):
    if type(used) is not int or used < 0:
        raise HarnessError("已用次数必须是非负整数")
    return {"used": used, "initial": initial, "added": limit - initial, "limit": limit,
            "remaining": max(0, limit - used)}


def status_budgets(run):
    """Project run-local budgets from the ledger without consuming evidence."""
    damage = ledger_shapes.by_scope(run)
    if None in damage:
        return {"unavailable": str(damage[None])}
    return _guarded(lambda: _budget_rows(run, damage))


def _budget_rows(run, damage):
    current = limits.effective(run)

    def run_count(used, key):
        return _count_budget(used, current.initial_value(key), current.value(key))

    exempt, interrupted = Counter(), Counter()
    for entry in run["dispatches"]:
        if not isinstance(entry, dict) or (entry.get("role") != "worker" or entry.get("invoked") is not True):
            continue
        task_id = entry.get("task_id")
        if not isinstance(task_id, str):
            continue
        if entry.get("attempt_exemption"):
            exempt[task_id] += 1
        elif entry.get("termination_reason") in INTERRUPTED_CALLS:
            interrupted[task_id] += 1

    def task_row(task_id):
        count = _count_budget(run["attempts"].get(task_id, 0) - exempt[task_id],
                              current.initial_task_attempts(task_id), current.task_attempts(task_id))
        return {"accepted": task_id in run["accepted"], **count,
                "exempt": exempt[task_id], "interrupted": interrupted[task_id]}

    if not isinstance(run.get("tasks"), list):
        raise HarnessError("tasks 必须是列表")
    tasks = {}
    for task in run["tasks"]:
        task_id = task["id"]
        tasks[task_id] = ({"unavailable": str(damage[task_id])} if task_id in damage else
                          _guarded(lambda: task_row(task_id)))
    worker_invocations = next((row for row in tasks.values() if "unavailable" in row), None)
    if worker_invocations is None:
        worker_invocations = sum(row["used"] + row["exempt"] for row in tasks.values())
    final = ({"unavailable": str(damage["final"])} if "final" in damage else
             _guarded(lambda: run_count(final_rejections_used(run), "final_rejections")))
    return {"tasks": tasks, "final_rejections": final,
            "agent_dispatches": _guarded(lambda: run_count(run["agent_dispatches"], "max_agent_dispatches")),
            "limits": {
                **{key: {"initial": current.initial_value(key), "limit": current.value(key)} for key in limits.RUN_KEYS
                   if key not in ("final_rejections", "max_agent_dispatches")},
                "claude_max_turns_by_role": {role: {"initial": current.initial_turns(role), "limit": current.turns(role)}
                                            for role in DISPATCH_ROLES}},
            "raises": len(run["limit_raises"]), "worker_invocations": worker_invocations}


class AttemptAccounting(RuntimeService):
    def task_budget_used(self, task_id):
        return work_attempts(self.context.run).get(task_id, 0)

    def require_task_attempt(self, task_id):
        limit = self.context.limits().task_attempts(task_id)
        used = self.task_budget_used(task_id)
        if used >= limit:
            raise attempt_limit_error(task_id, limit, used)

    def require_final_rework(self, record):
        limit = self.context.limits().value("final_rejections")
        used = final_rejections_used(self.context.run)
        if used < limit:
            return
        source = record["review_source"]
        raise HarnessError(
            f"已达整体否决次数上限（已用 {used}，上限 {limit}）；先看 status RUN 的 rework.final",
            stop=stops.make(
                "budget", "final_rejections",
                data={**stops.limit_data("final_rejections", limit, "next", used + 1),
                      "used": used, "attempt": record["attempt"]},
                source={name: source[name] for name in ("dispatch_id", "artifact", "artifact_digest")}))

    def require_dispatch(self):
        limit = self.context.limits().value("max_agent_dispatches")
        used = self.context.run["agent_dispatches"]
        if used < limit:
            return
        remaining = remaining_model_calls(self.context.run)
        minimum = remaining["lower_bound"] if remaining else None
        data = stops.limit_data("max_agent_dispatches", limit, "lower_bound" if remaining else "next",
                                used + max(1, minimum or 0))
        data["used"] = used
        if remaining:
            data["minimum_remaining_calls"] = minimum
        raise HarnessError(
            f"已达 run 模型派发次数上限（已用 {used}，上限 {limit}）"
            + ("；" + remaining["message"] if remaining else ""),
            stop=stops.make("budget", "agent_dispatches", data=data))

    @stops.reads_evidence
    def validate_attempt_accounting(self, run=None):
        run = self.context.run if run is None else run
        tasks = {task["id"] for task in run["tasks"]}
        for entry in run["dispatches"]:
            if "attempt_exemption" not in entry:
                continue
            if not attempt_exemption_valid(entry, tasks):
                raise HarnessError("任务尝试豁免来源无效；保留台账")
            exemption = entry["attempt_exemption"]
            dispatch_id = entry["id"]
            if exemption.get("basis") == "provider_error":
                self.validate_provider_exemption(entry, exemption)
                continue
            if exemption["artifact"] != str(self.context.directory / "dispatches" / dispatch_id / "returned-result.json"):
                raise HarnessError("任务尝试豁免来源无效；保留台账")
            result, _ = bound_result(returned_result_files(self.context, dispatch_id), exemption, "任务尝试豁免")
            contract = delivered_work_contract(run, self.context.directory, dispatch_id)
            # The whole core contract, as when the exemption was granted.
            validate_work_core(result, contract, self.context.state)
            validate_work_bounds(result, contract)
            if (result["status"] != "blocked" or result["blocker_kind"] != exemption["blocker_kind"]
                    or entry.get("worker_outcome") != exemption["blocker_kind"] + "_blocked"):
                raise HarnessError("任务尝试豁免与原始阻断结果不符；保留台账")
        if any(value < 0 for value in work_attempts(run).values()):
            raise HarnessError("任务尝试豁免超过实际调用次数；保留台账")

    def validate_provider_exemption(self, entry, exemption):
        """A provider exemption stands only on the judged, digest-bound terminal envelope.

        It rereads the five source files through the judgment record; no quota
        snapshot, account state or configuration takes part.
        """
        from .worker_returns import validate_return_evidence
        dispatch_id = entry["id"]
        if exemption["artifact"] != str(self.context.directory / "dispatches" / dispatch_id / "process.stdout"):
            raise HarnessError("任务尝试豁免来源无效；保留台账")
        evidence = entry.get("worker_return_evidence")
        if not isinstance(evidence, dict) or evidence.get("state") != "retryable":
            raise HarnessError("供应商失败豁免缺少可重试判定；保留台账")
        validate_return_evidence(self.context.directory / "dispatches" / dispatch_id, evidence)
        if (evidence["sources"]["process.stdout"] != exemption["artifact_digest"]
                or evidence["provider"]["code"] != exemption["code"]):
            raise HarnessError("任务尝试豁免与供应商失败判定不符；保留台账")

    def prepare_attempt_exemption(self, entry, result, source):
        """Only a fully validated, durably retained wait may spare the task budget.

        Caller saves this with the blocked feedback. Crashes before that boundary
        conservatively retain the invocation's charge. Neither counters nor
        previous results are retroactively rewritten.
        """
        if result["status"] != "blocked" or result["blocker_kind"] not in ("environment", "operator"):
            return
        exemption = {
            "blocker_kind": result["blocker_kind"],
            "artifact": source["worker_artifact"], "artifact_digest": source["worker_artifact_digest"]}
        run = self.context.run
        dispatches = [dict(dispatch, attempt_exemption=exemption) if dispatch is entry else dispatch
                      for dispatch in run["dispatches"]]
        self.validate_attempt_accounting(dict(run, dispatches=dispatches))
        return exemption

    def apply_attempt_exemption(self, entry, exemption):
        if exemption is not None:
            entry["attempt_exemption"] = exemption
