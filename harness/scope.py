"""The operator's run boundary and a sound, incomplete pattern inclusion check.

Every pattern means what ``git.path_matches`` matches. Inclusion is proved by
three rules only; anything else is "cannot prove", never "outside".
"""
from __future__ import annotations

import hashlib
import json

from . import git
from .util import HarnessError, dump, strict_json_loads

WILDCARDS = frozenset("*?[")


def wild(segment):
    return any(char in WILDCARDS for char in segment)


def literal_subtree_prefix(pattern):
    """``p1/.../pk/**`` with literal prefix segments (k may be 0) -> (p1, ..., pk); else None."""
    parts = pattern.split("/")
    if parts[-1] != "**" or any(wild(part) for part in parts[:-1]):
        return None
    return tuple(parts[:-1])


def operator_entry(pattern):
    """Accept only a concrete path, a literal subtree or a standalone ``**``."""
    if not isinstance(pattern, str):
        raise HarnessError("--scope 必须是字符串")
    git.validate_scope_pattern(pattern)
    if not wild(pattern) or literal_subtree_prefix(pattern) is not None:
        return pattern
    raise HarnessError(f"--scope 只接受具体路径、字面子树 p/…/** 或 **：{pattern}")


def operator_entries(patterns):
    """Validate a whole batch; keep order and drop duplicates."""
    return list(dict.fromkeys(operator_entry(pattern) for pattern in patterns))


def contains(pattern, reusable):
    """Whether every path ``pattern`` matches is matched by some reusable pattern (sound, incomplete)."""
    if pattern in reusable:
        return True
    if not wild(pattern) and any(git.path_matches(pattern, other) for other in reusable):
        return True
    parts = pattern.split("/")
    for other in reusable:
        prefix = literal_subtree_prefix(other)
        if prefix is not None and len(parts) >= len(prefix) and tuple(parts[:len(prefix)]) == prefix:
            return True
    return False


def reusable_patterns(published_tasks, scope):
    """Patterns of the plan published before the revision, plus the operator boundary."""
    return list(dict.fromkeys([*(p for task in published_tasks for p in task["allowed_paths"]), *scope]))


def gaps(new_patterns, reusable):
    """{task_id: [patterns not proved inside]} for {task_id: [new patterns]}."""
    result = {}
    for task_id, patterns in new_patterns.items():
        missing = [p for p in dict.fromkeys(patterns) if not contains(p, reusable)]
        if missing:
            result[task_id] = missing
    return result


def supplied_plan_request_id(run, tasks):
    return "plan_" + hashlib.sha256(dump({"run_id": run["id"], "original_tasks": tasks}).encode()).hexdigest()


def proposal_request_id(run, receipt, *, initial=False):
    """Identity of a returned decide proposal; independent of the boundary."""
    history = [] if initial else run["plan_history"]
    value = {"run_id": run["id"], "dispatch_id": receipt["dispatch_id"],
             "artifact_digest": receipt["artifact_digest"],
             "base_revision": len(history) - 1,
             "base_plan_digest": history[-1]["artifact_digest"] if history else None,
             "snapshot_digest": receipt["snapshot_digest"]}
    return "proposal_" + hashlib.sha256(dump(value).encode()).hexdigest()


SUMMARY_PATTERN_LIMIT = 512


def summary(run, pending_tasks):
    """Read-only projection for status while the first plan awaits approval."""
    scope = run.get("scope", [])
    tasks, listed, omitted = [], 0, 0
    for task in pending_tasks:
        patterns = task.get("allowed_paths", [])
        groups = {}
        for pattern in patterns:
            if listed >= SUMMARY_PATTERN_LIMIT:
                omitted += 1
                continue
            listed += 1
            top = pattern.split("/", 1)[0] if "/" in pattern else "."
            groups.setdefault(top, []).append(
                {"pattern": pattern, "in_scope": contains(pattern, scope) if scope else None})
        tasks.append({"task_id": task.get("id"), "concrete": sum(1 for p in patterns if not wild(p)),
                      "wildcard": sum(1 for p in patterns if wild(p)), "groups": groups})
    return {"scope": list(scope), "declared": bool(scope), "tasks": tasks, "patterns_omitted": omitted}


def suggest_entry(pattern):
    """The narrowest operator entry this rule set proves covers ``pattern`` (may be wider)."""
    if not wild(pattern) or literal_subtree_prefix(pattern) is not None:
        return pattern
    prefix = []
    for part in pattern.split("/"):
        if part == "**" or wild(part):
            break
        prefix.append(part)
    return "/".join([*prefix, "**"])


def suggestions(gap_map):
    """Operator entries covering every gap: (entries, widened), minimal under ``contains``."""
    entries = list(dict.fromkeys(suggest_entry(p) for patterns in gap_map.values() for p in patterns))
    entries = [e for e in entries if not any(other != e and contains(e, [other]) for other in entries)]
    widened = [e for e in entries if not any(p == e for patterns in gap_map.values() for p in patterns)]
    return entries, widened


def scope_args(entries):
    """Shell words for ``resume``: always ``--scope=VALUE`` so a leading '-' stays a value."""
    import shlex
    return " ".join("--scope=" + shlex.quote(entry) for entry in entries)


def proposal_gaps(run, result):
    """Gaps of a returned decide original under the current boundary; pure (no I/O)."""
    from .contracts import apply_revision, validate_plan
    if not run["tasks"]:
        tasks = validate_plan({"tasks": result.get("new_tasks")})
        return gaps({t["id"]: t["allowed_paths"] for t in tasks}, list(run["scope"])) if run["scope"] else {}
    missing = {}
    apply_revision(run["tasks"], result, run["accepted"], scope=run["scope"], gaps=missing)
    return missing


def _read_proposal_original(run, receipt, reader, *, run_id):
    from . import observe, provider_failures

    dispatch_id = receipt.get("dispatch_id")
    if not observe.canonical_uuid(dispatch_id):
        raise HarnessError("台账记录的指挥派发 ID 无效")
    observe.validate_run_id(run_id)
    if run.get("id") != run_id:
        raise HarnessError("运行台账 ID 与观察目录不符")
    components = ("runs", run_id, "dispatches", dispatch_id, "returned-result.json")
    artifact = receipt.get("artifact")
    if not isinstance(artifact, str) or tuple(artifact.rsplit("/", 5)[-5:]) != components:
        raise HarnessError("台账记录的原件路径不在该 run 的派发目录")
    original = reader.read(components, limit=provider_failures.LIMIT)
    if original["too_large"]:
        raise HarnessError("指挥原始结果超过 16 MiB")
    raw = original["data"]
    if hashlib.sha256(raw).hexdigest() != receipt["artifact_digest"]:
        raise HarnessError("指挥原始结果摘要与台账不符")
    result = strict_json_loads(raw)
    if not isinstance(result, dict):
        raise HarnessError("指挥原始结果不是 JSON 对象")
    return result


def pending_plan_view(run, reader, *, run_id):
    """Project the supplied task table or a judged, unlanded first-plan original."""
    from . import observe

    if run.get("plan_history") or run.get("tasks") or run.get("status") == "abandoned":
        return None
    awaiting = run.get("status") == "awaiting_approval"
    try:
        from .contracts import validate_plan

        observe.validate_run_id(run_id)
        if run.get("id") != run_id:
            raise HarnessError("运行台账 ID 与观察目录不符")
        supplied = run.get("original_tasks")
        if supplied:
            tasks = validate_plan({"tasks": supplied})
            view = {"kind": "supplied", "request_id": supplied_plan_request_id(run, tasks),
                    "reason": "Initial plan"}
        else:
            receipts = run.get("commander_receipts")
            receipt = receipts.get("commander:decide:run") if isinstance(receipts, dict) else None
            dispatches = run.get("dispatches")
            entries = []
            if isinstance(receipt, dict) and isinstance(dispatches, list):
                entries = [entry for entry in dispatches if isinstance(entry, dict)
                           and entry.get("id") == receipt.get("dispatch_id")]
            if (len(entries) != 1
                    or (entries[0].get("role"), entries[0].get("kind"), entries[0].get("status"))
                    != ("commander", "decide", "completed") or "proposal_rejection" in entries[0]):
                if awaiting:
                    raise HarnessError("未找到待批准的首版计划")
                return None
            result = _read_proposal_original(run, receipt, reader, run_id=run_id)
            if result.get("action") != "revise":
                if awaiting:
                    raise HarnessError("待批准的首版原件不是修订决定")
                return None
            tasks = validate_plan({"tasks": result.get("new_tasks")})
            if not isinstance(result.get("reason"), str):
                raise HarnessError("待定首版计划的理由无效")
            view = {key: receipt[key] for key in ("dispatch_id", "artifact", "artifact_digest")}
            view.update(kind="model", request_id=proposal_request_id(run, receipt, initial=True),
                        reason=result["reason"])
        approvals = run.get("plan_approvals")
        if not isinstance(approvals, list) or any(not isinstance(value, str) for value in approvals):
            raise HarnessError("首版计划批准记录无效")
        return {**view, "approved": view["request_id"] in approvals, "tasks": tasks}
    except (HarnessError, observe.ObserveError, KeyError, ValueError, RecursionError) as error:
        return {"error": str(error)[:500]}


def held_view(run, reader, *, run_id):
    """Project the judged proposal from the original in this observer's held root."""
    if not isinstance(run.get("scope"), list):
        return None
    receipts = run.get("commander_receipts")
    receipt = receipts.get("commander:decide:run") if isinstance(receipts, dict) else None
    if not isinstance(receipt, dict) or "artifact_digest" not in receipt:
        return None
    dispatch_id = receipt.get("dispatch_id")
    dispatches = run.get("dispatches")
    if not isinstance(dispatches, list):
        return None
    entry = next((d for d in dispatches if isinstance(d, dict) and d.get("id") == dispatch_id), None)
    if (not entry or (entry.get("role"), entry.get("kind"), entry.get("status")) != ("commander", "decide", "completed")
            or "proposal_rejection" in entry):
        return None
    try:
        result = _read_proposal_original(run, receipt, reader, run_id=run_id)
        if result.get("action") != "revise":
            return None
        missing = proposal_gaps(run, result)
        entries, widened = suggestions(missing)
        return {"request_id": proposal_request_id(run, receipt), "kind": "revision" if run["tasks"] else "initial_plan",
                "dispatch_id": receipt["dispatch_id"], "gaps": missing, "suggested_scope": entries, "widened": widened}
    except Exception as error:
        return {"error": str(error)[:500]}


def declared(patterns):
    """One ``--scope`` batch: operator entries in order without duplicates; refused whole, naming each refused entry."""
    from . import stops
    refused = []
    for pattern in patterns:
        try:
            operator_entry(pattern)
        except HarnessError:
            refused.append(pattern if isinstance(pattern, str) else repr(pattern))
    if refused:
        raise HarnessError("--scope 只接受具体路径、字面子树 p/…/** 或 **，且不得以受保护根开头："
                           + json.dumps(refused, ensure_ascii=False),
                           stop=stops.make("invalid_input", "scope_pattern", data={"option": "--scope", "patterns": refused}))
    return operator_entries(patterns)
