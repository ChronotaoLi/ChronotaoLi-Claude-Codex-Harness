"""Read and prepare run-local limits without changing the ledger."""
from dataclasses import dataclass
import re

from . import stops
from .config import DISPATCH_ROLES, claude_turn_limit
from .contracts import TASK_ID
from .util import HarnessError


VALUE_LIMIT = 999_999_999
RUN_KEYS = {
    "final_rejections": "max_final_rejections",
    "max_agent_dispatches": "max_agent_dispatches",
    "context_chars": "context_chars",
    "agent_timeout_seconds": "agent_timeout_seconds",
    "verify_timeout_seconds": "verify_timeout_seconds",
    "claude_max_turns": "claude_max_turns",
}
TASK_PREFIX = "task_attempts."
ROLE_PREFIX = "claude_max_turns_by_role."
ROLE_KEYS = {ROLE_PREFIX + role: role for role in DISPATCH_ROLES}
DECIMAL = re.compile(r"[1-9][0-9]{0,8}")


def call_limits_problem(value, cli):
    """Check the frozen call parameters without folding current limits."""
    if not isinstance(value, dict) or set(value) != {"agent_timeout_seconds", "claude_max_turns", "verify_timeout_seconds"}:
        return "必须包含 agent_timeout_seconds、claude_max_turns 与 verify_timeout_seconds"
    for name, number in value.items():
        if name == "claude_max_turns" and cli == "codex":
            if number is not None:
                return f"{name} 在 Codex 调用上必须为 null"
        elif name == "claude_max_turns" and cli is None and number is None:
            continue  # The configuration check owns a missing or invalid provider.
        elif type(number) is not int or number <= 0:
            return f"{name} 必须为正整数"


def valid_key(key):
    return isinstance(key, str) and (
        key in RUN_KEYS or key in ROLE_KEYS
        or key.startswith(TASK_PREFIX) and re.fullmatch(TASK_ID["pattern"], key[len(TASK_PREFIX):]) is not None
    )


@stops.classifies("invalid_input", "cli_arguments", data={"option": "--limit"})
def parse(arguments):
    """Parse repeated KEY=VALUE arguments, collapsing identical assignments."""
    requested = {}
    for argument in arguments:
        key, _, value = argument.partition("=") if isinstance(argument, str) else ("", "", "")
        if not valid_key(key) or not DECIMAL.fullmatch(value):
            raise HarnessError(f"无效的 --limit 参数：{argument!r}；需要合法的 KEY=VALUE 与 1–9 位正整数")
        number = int(value)
        if key in requested and requested[key] != number:
            raise HarnessError(f"--limit 为 {key} 指定了不同的值")
        requested[key] = number
    return requested


@dataclass(frozen=True)
class Limits:
    _runtime: dict
    _values: dict

    def initial_task_attempts(self, task_id):
        return self._runtime["max_attempts"]

    def initial_value(self, key):
        return self._runtime[RUN_KEYS[key]]

    def initial_turns(self, role):
        return claude_turn_limit(self._runtime, role)

    def task_attempts(self, task_id):
        return self._values.get(TASK_PREFIX + task_id, self.initial_task_attempts(task_id))

    def value(self, key):
        return self._values.get(key, self.initial_value(key))

    def turns(self, role):
        key = ROLE_PREFIX + role
        explicit = self._runtime["claude_max_turns_by_role"]
        return self._values.get(key, explicit.get(role, self.value("claude_max_turns")))

    def call_limits(self, role, cli):
        return {
            "agent_timeout_seconds": self.value("agent_timeout_seconds"),
            "claude_max_turns": self.turns(role) if cli == "claude" else None,
            "verify_timeout_seconds": self.value("verify_timeout_seconds"),
        }

    def _at(self, key):
        if key in RUN_KEYS:
            return self.value(key)
        if key in ROLE_KEYS:
            return self.turns(ROLE_KEYS[key])
        return self.task_attempts(key[len(TASK_PREFIX):])

    def _inherits(self, key):
        return key in ROLE_KEYS and key not in self._values and ROLE_KEYS[key] not in self._runtime["claude_max_turns_by_role"]

    def _keeps_inherited_turns(self, key, old, new, new_default):
        return self._inherits(key) and new == old == self.value("claude_max_turns") < new_default


class InvalidLimits(HarnessError):
    def __init__(self, field, problem):
        self.field = field
        self.problem = problem
        super().__init__(f"{field}：{problem}")


def _initial_runtime(run):
    snapshot = run.get("config_snapshot") if isinstance(run, dict) else None
    runtime = snapshot.get("runtime") if isinstance(snapshot, dict) else None
    field = "config_snapshot.runtime"
    if not isinstance(runtime, dict):
        raise InvalidLimits(field, "必须为配置表")
    initial = {}
    for key in ("max_attempts", *RUN_KEYS.values()):
        value = runtime.get(key)
        if type(value) is not int or value <= 0:
            raise InvalidLimits(f"{field}.{key}", "必须为正整数")
        initial[key] = value
    turns = runtime.get("claude_max_turns_by_role")
    if not isinstance(turns, dict):
        raise InvalidLimits(f"{field}.claude_max_turns_by_role", "必须为角色配置表")
    for role, value in turns.items():
        if role not in DISPATCH_ROLES:
            raise InvalidLimits(f"{field}.claude_max_turns_by_role.{role}", "未知角色")
        if type(value) is not int or value <= 0:
            raise InvalidLimits(f"{field}.claude_max_turns_by_role.{role}", "必须为正整数")
    initial["claude_max_turns_by_role"] = turns.copy()
    return initial


def _task_ids(run):
    tasks = run.get("tasks")
    if not isinstance(tasks, list):
        return set()
    return {task["id"] for task in tasks if isinstance(task, dict) and isinstance(task.get("id"), str)}


def effective(run):
    """Validate budget state and fold all increases against their preceding row."""
    current = Limits(_initial_runtime(run), {})
    rows = run.get("limit_raises")
    if not isinstance(rows, list):
        raise InvalidLimits("limit_raises", "必须为列表")
    if not rows:
        return current
    dispatches = run.get("dispatches")
    if not isinstance(dispatches, list):
        raise InvalidLimits("limit_raises", "无法核对派发条目数")
    task_ids = _task_ids(run)
    previous_count = 0
    for index, row in enumerate(rows):
        field = f"limit_raises[{index}]"
        if not isinstance(row, dict) or set(row) != {"sequence", "dispatch_count", "changes"}:
            raise InvalidLimits(field, "提高记录的字段无效")
        sequence, count, changes = row["sequence"], row["dispatch_count"], row["changes"]
        if type(sequence) is not int or sequence != index + 1:
            raise InvalidLimits(f"{field}.sequence", f"必须为 {index + 1}")
        if type(count) is not int or not previous_count <= count <= len(dispatches):
            raise InvalidLimits(f"{field}.dispatch_count", "必须单调不减且不超过当前派发条目数")
        if not isinstance(changes, list) or not changes:
            raise InvalidLimits(f"{field}.changes", "必须为非空列表")
        updated = {}
        previous_key = ""
        for position, change in enumerate(changes):
            item = f"{field}.changes[{position}]"
            if not isinstance(change, dict) or set(change) != {"key", "old", "new"}:
                raise InvalidLimits(item, "提高项的字段无效")
            key, old, new = change["key"], change["old"], change["new"]
            if not valid_key(key):
                raise InvalidLimits(f"{item}.key", "无效的上限键")
            if key <= previous_key:
                raise InvalidLimits(f"{item}.key", "上限键必须有序且不重复")
            if key.startswith(TASK_PREFIX) and key[len(TASK_PREFIX):] not in task_ids:
                raise InvalidLimits(f"{item}.key", "任务不在已发布计划中")
            expected = current._at(key)
            if type(old) is not int or old != expected:
                raise InvalidLimits(f"{item}.old", f"必须等于上一行折叠后的值 {expected}")
            # The default key sorts before each role key. An equal role value may pin its
            # previous inherited limit only when the same row raises the default.
            new_default = updated.get("claude_max_turns", current.value("claude_max_turns"))
            if (type(new) is not int or new > VALUE_LIMIT
                    or new <= old and not current._keeps_inherited_turns(key, old, new, new_default)):
                raise InvalidLimits(f"{item}.new", "必须为九位数以内的提高值，或同批提高默认轮数时保留角色继承的旧值")
            updated[key] = new
            previous_key = key
        current._values.update(updated)
        previous_count = count
    return current


def _state_error(stage, message, task_id=None):
    source = {"task_id": task_id} if task_id is not None else None
    return HarnessError(message, stop=stops.make("invalid_input", "run_state", data={"stage": stage}, source=source))


def prepare(run, requested):
    """Build one row from parsed arguments, with every old value read before the row."""
    if not requested:
        return None
    current = effective(run)
    task_ids = _task_ids(run)
    keys = sorted(requested)
    for key in keys:
        if not key.startswith(TASK_PREFIX):
            continue
        task_id = key[len(TASK_PREFIX):]
        if not task_ids:
            raise _state_error("plan_unpublished", "首版计划尚未发布", task_id)
        if task_id not in task_ids:
            raise _state_error("unknown_task", f"已发布的计划没有任务 {task_id}", task_id)
        if task_id in run["accepted"]:
            raise _state_error("task_accepted", f"任务 {task_id} 已接受", task_id)
    changes = []
    new_default = requested.get("claude_max_turns", current.value("claude_max_turns"))
    for key in keys:
        old, new = current._at(key), requested[key]
        if current._inherits(key) and new == new_default:
            # The role can inherit the proposed default without acquiring an override.
            continue
        if new < old:
            raise _state_error("limit_below_current", f"上限 {key} 只能保持或增大（{old} → {new}）")
        if new > old or current._keeps_inherited_turns(key, old, new, new_default):
            changes.append({"key": key, "old": old, "new": new})
    if not changes:
        return None
    return {"sequence": len(run["limit_raises"]) + 1, "dispatch_count": len(run["dispatches"]), "changes": changes}
