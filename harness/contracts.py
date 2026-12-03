"""Small, closed JSON-schema subset; every returned field is validated locally."""
import json
import os
import re
import unicodedata
from copy import deepcopy
from pathlib import PurePosixPath

from . import git
from .commands import CWD_MAX_CHARS, validate_commands
from .util import HarnessError, fold_name


def obj(**fields):
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


TEXT = {"type": "string"}
NONBLANK = {"type": "string", "minLength": 1}
TASK_ID = {"type": "string", "pattern": r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$"}
SKILL_NAME = {"type": "string", "pattern": r"^[a-z0-9-]+$"}
DEPENDENCIES = {"type": "array", "items": TASK_ID}
OBLIGATIONS = {"type": "array", "items": NONBLANK, "minItems": 1}
SAFE_ID = {"type": "string", "pattern": r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}$"}
DETAIL = {"type": "string", "minLength": 1, "maxLength": 4000}
# The worker's own summary only bounds ledger size: feedback projections excerpt
# it with a digest-bound reference to the full artifact. DETAIL stays unchanged
# for blockers, evidence and findings.
WORK_SUMMARY = {"type": "string", "minLength": 1, "maxLength": 32000}
EVIDENCE = {"type": "array", "items": DETAIL, "maxItems": 20}
PROPOSAL = obj(key=SAFE_ID,
               abstract={"type": "string", "minLength": 1, "maxLength": 500},
               content={"type": "string", "minLength": 1, "maxLength": 8000},
               source_paths={"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 500},
                             "minItems": 1, "maxItems": 10, "uniqueItems": True})
PROPOSALS = {"type": "array", "items": PROPOSAL, "maxItems": 8}
TASK = obj(id=TASK_ID, title=NONBLANK, description=NONBLANK, depends_on=DEPENDENCIES,
           allowed_paths=OBLIGATIONS, acceptance=OBLIGATIONS,
           skills={"type": "array", "items": SKILL_NAME})
# Optional for existing plans. These are prerequisites, never command grants.
# The directory rules beyond the schema (protected roots, "..", blank segments) are checked by validate_commands.
CWD = {"type": "string", "minLength": 1, "maxLength": CWD_MAX_CHARS}
COMMAND = obj(cwd=CWD, argv={"type": "array", "items": TEXT, "minItems": 1})
REQUIRED_COMMANDS = {"type": "array", "items": COMMAND, "maxItems": 32, "uniqueItems": True}
TASK["properties"]["required_commands"] = REQUIRED_COMMANDS
TASK["properties"]["self_checks"] = REQUIRED_COMMANDS
EVIDENCE_KIND = {"type": "string", "enum": ["static", "simulation", "host_integration", "device"]}
TASK["properties"]["evidence_requirements"] = {
    "type": "array", "maxItems": 32, "items": obj(
        id=SAFE_ID, acceptance_index={"type": "integer", "minimum": 0},
        kind=EVIDENCE_KIND, path={"type": "string", "minLength": 1, "maxLength": 4096})}
PLAN = obj(tasks={"type": "array", "items": TASK, "minItems": 1})
# Append-only refinements of one unaccepted task; every field is required.
TASK_UPDATE = obj(id=TASK_ID, add_depends_on=DEPENDENCIES,
                  add_allowed_paths={"type": "array", "items": NONBLANK},
                  add_required_commands=REQUIRED_COMMANDS)
# The only task fields a later plan may change, and only by appending; the plan that created a task fixes the rest.
APPENDABLE = ("depends_on", "allowed_paths", "required_commands")
# The one commander call. Every field is required; a field the action does not
# use is an empty string or array. Branch rules are local (validate_decision),
# never a provider-side union.
OPTIONAL_TEXT = {"type": "string", "maxLength": 4000}
DECIDE = obj(action={"type": "string", "enum": ["implement", "revise", "ask"]},
             selected_task={"type": "string", "maxLength": 64}, instruction=OPTIONAL_TEXT,
             reason=OPTIONAL_TEXT, new_tasks={"type": "array", "items": TASK},
             updates={"type": "array", "items": TASK_UPDATE})
# "final" is the whole-run decision target and final-review task; "run" is the
# decide call's task ID. Neither may name a planned task.
RESERVED_TASK_IDS = ("final", "run")
WORK = obj(status={"type": "string", "enum": ["completed", "blocked"]},
           summary=WORK_SUMMARY, evidence=EVIDENCE, blockers=EVIDENCE,
           blocker_kind={"type": "string", "enum": ["none", "task", "environment", "operator", "continuation"]},
           proposed_memories=PROPOSALS)
FILE_EVIDENCE = obj(path={"type": "string", "minLength": 1, "maxLength": 4096},
                    sha256={"type": "string", "pattern": r"^[0-9a-f]{64}$"})
CHECKPOINT = obj(id=SAFE_ID, summary=DETAIL,
                 inputs={"type": "array", "items": FILE_EVIDENCE, "maxItems": 8},
                 evidence={"type": "array", "items": FILE_EVIDENCE, "minItems": 1, "maxItems": 8},
                 freshness={"type": "string", "enum": ["content", "volatile"]},
                 max_age_seconds={"type": "integer", "minimum": 0, "maximum": 86400})
# Optional extensions preserve old returned artifacts and simple worker clients.
# A handoff question gates another task; it is not a blocker of this deliverable.
WORK["properties"].update(
    checkpoints={"type": "array", "items": CHECKPOINT, "maxItems": 16},
    decision_requests={"type": "array", "items": obj(id=SAFE_ID, task_id=TASK_ID, question=DETAIL), "maxItems": 16},
    continuation_request=obj(kind={"type": "string", "enum": ["commands", "budget"]},
        commands=REQUIRED_COMMANDS,
        minimum_timeout_seconds={"type": "integer", "minimum": 0, "maximum": 86400}, reason=DETAIL),
    # Required for completed results (validate_work_semantics); a blocked result
    # never commits, so its value is ignored by every check (work_core_value).
    commit_message=obj(subject={"type": "string", "minLength": 1, "maxLength": 100},
                       body={"type": "string", "maxLength": 4000}),
)
# Lines Git would read as the runtime's own trailers, in any case or spacing.
TRAILER_LINE = re.compile(r"^[ \t]*harness-(run|task)[ \t]*:", re.IGNORECASE | re.MULTILINE)
REPAIR_CLAIM = obj(summary=DETAIL, evidence_paths={"type": "array", "items": NONBLANK, "maxItems": 20})
# Where a failed obligation comes from (basis_error checks a blocking finding's); only candidate is the candidate's own claim.
BASIS_KINDS = ["task", "goal", "repository", "protocol", "baseline", "operator", "candidate"]
# The two protocol documents a review receives: its request's rules and role_skill.
PROTOCOL_DOCUMENTS = ("RULES", "harness-reviewer")
BASIS = obj(kind={"type": "string", "enum": BASIS_KINDS}, ref={"type": "string", "maxLength": 300},
            quote={"type": "string", "maxLength": 300})
FINDING = obj(id=SAFE_ID,
              severity={"type": "string", "enum": ["blocking", "advisory"]},
              location={"type": "string", "minLength": 1, "maxLength": 300},
              message={"type": "string", "minLength": 1, "maxLength": 500},
              evidence=EVIDENCE, basis=BASIS, suggestion={"type": "string", "maxLength": 600})
REVIEW = obj(summary=DETAIL, findings={"type": "array", "items": FINDING, "maxItems": 30},
             approved_memory_keys={"type": "array", "items": SAFE_ID, "maxItems": 8, "uniqueItems": True})
DISPOSITION = obj(status={"type": "string", "enum": ["resolved", "open", "not_checked"]}, evidence=EVIDENCE)
# Runtime-keyed fields: one runtime-generated key per required finding of this
# dispatch, so a model can neither add, omit, repeat nor misattribute an entry.
KEYED_ITEMS = {"finding_dispositions": DISPOSITION, "repair_claims": REPAIR_CLAIM}


def fixed_keys(rows, item):
    """An object whose properties are exactly the rows' keys, all required."""
    keys = [row["key"] for row in rows]
    return {"type": "object", "properties": {key: deepcopy(item) for key in keys},
            "required": keys, "additionalProperties": False}


def with_keys(schema, field, rows):
    """Copy a contract and add its runtime-keyed field, absent when nothing is required."""
    result = deepcopy(schema)
    if rows:
        result["properties"][field] = fixed_keys(rows, KEYED_ITEMS[field])
    return result


def review_schema(rows):
    """A review contract for this dispatch: with required findings, every key must be disposed."""
    result = with_keys(REVIEW, "finding_dispositions", rows)
    if rows:
        result["required"] = [*result["required"], "finding_dispositions"]
    return result


# Optional products are checked on their own: an invalid entry is discarded and
# recorded, it never decides whether the whole output is a result (R8).
WORK_OPTIONAL = ("checkpoints", "proposed_memories")
REVIEW_OPTIONAL = ("approved_memory_keys",)


def core_schema(schema, optional):
    """A contract copy without its optional products."""
    result = deepcopy(schema)
    for field in optional:
        result["properties"].pop(field, None)
    result["required"] = [field for field in result["required"] if field not in optional]
    return result


def core_value(value, optional):
    """An output copy without its optional products; non-objects are returned unchanged."""
    return {k: v for k, v in value.items() if k not in optional} if isinstance(value, dict) else value


def work_core_value(result):
    """The worker result every check sees: no optional products, and no commit message when blocked."""
    core = core_value(result, WORK_OPTIONAL)
    if isinstance(core, dict) and core.get("status") == "blocked":
        core.pop("commit_message", None)
    return core


def envelope(schema, task_id, dispatch_id):
    result = obj(task_id={"type": "string", "enum": [task_id]},
                 dispatch_id={"type": "string", "enum": [dispatch_id]}, **schema["properties"])
    result["required"] = ["task_id", "dispatch_id", *schema["required"]]
    return result


class ScopeExtensionRequired(HarnessError):
    """A proposal whose only defect is patterns not proved inside the boundary: held, never redone."""

    def __init__(self, gaps, proposed=None):
        self.gaps = {task: list(patterns) for task, patterns in gaps.items()}
        self.proposed = proposed
        super().__init__("当前规则无法证明以下模式在范围边界内："
                         + json.dumps(self.gaps, ensure_ascii=False))


def _shared_field_schema(properties):
    values = list(properties.values())
    if len(values) >= 2 and all(value == values[0] for value in values[1:]):
        return values[0]
    return None


def output_constraints(schema, path="response"):
    """Derive the local constraints omitted from the providers' schema subset.

    An object whose properties (at least two) share one schema, such as a
    runtime-keyed field, contributes a single ``.*`` path.
    """
    fields = ("minLength", "maxLength", "pattern", "minItems", "maxItems", "uniqueItems", "minimum", "maximum")
    bounds = {key: deepcopy(schema[key]) for key in fields if key in schema}
    if schema.get("minLength", 0):
        bounds["non_blank"] = True
    result = [{"path": path, **bounds}] if bounds else []
    properties = schema.get("properties", {})
    shared = _shared_field_schema(properties)
    if shared is not None:
        result.extend(output_constraints(shared, f"{path}.*"))
    else:
        for key, field in properties.items():
            result.extend(output_constraints(field, f"{path}.{key}"))
    if "items" in schema:
        result.extend(output_constraints(schema["items"], f"{path}[]"))
    return result


def quotable_tasks(kind, packet):
    """The task definitions a review may quote (basis task): the reviewed task, or for final_review every task of its
    plan, each as the plan that created it defined it."""
    if kind != "final_review":
        return [packet["task"]]
    return [*packet["original_tasks"], *packet.get("tasks_delta", {}).get("new_tasks", [])]


def received_constraints(kind, packet):
    """The operator constraint records a review received (basis operator), text by record id: a task review's
    task_constraint for its task, or for final_review each task's task_constraints entry as of its acceptance."""
    records = (packet.get("task_constraints", {}).values() if kind == "final_review"
               else [packet["task_constraint"]] if "task_constraint" in packet else [])
    return {record["id"]: record["summary"] for record in records}


def review_output_constraints(schema, proposed_keys, task_ids, constraint_ids):
    """Expose review semantics alongside the schema's ordinary format bounds.

    ``subsetOf`` lists all permitted array values. The conditional rules apply
    independently to every finding and disposition, using JSON Schema's if/then
    structure: a blocking finding needs evidence, a basis names its source as
    basis_error requires (``task_ids`` are the quotable tasks, ``constraint_ids``
    the constraint records received, none when the review received none), and resolved
    and open need evidence. Whether a quote is in its source or a ref in
    changed_files cannot be written as a constraint. These input constraints do
    not extend either provider's wire schema.
    """
    result = output_constraints(schema)
    by_path = {constraint["path"]: constraint for constraint in result}
    approved = by_path["response.approved_memory_keys"]
    approved["subsetOf"] = list(dict.fromkeys(proposed_keys))
    if not approved["subsetOf"]:
        approved["maxItems"] = 0
    result.append({"path": "response.findings[]", "if": {"properties": {"severity": {"enum": ["blocking"]}}},
                   "then": {"properties": {"evidence": {"minItems": 1}}}})
    for kind, ref in (("task", {"enum": list(task_ids)}), ("goal", {"maxLength": 0}),
                      ("protocol", {"enum": list(PROTOCOL_DOCUMENTS)}), ("operator", {"enum": list(constraint_ids)})):
        result.append({"path": "response.findings[].basis", "if": {"properties": {"kind": {"enum": [kind]}}},
                       "then": {"properties": {"ref": ref}}})
    if "finding_dispositions" in schema["properties"]:
        result.append({"path": "response.finding_dispositions.*",
                       "if": {"properties": {"status": {"enum": ["resolved", "open"]}}},
                       "then": {"properties": {"evidence": {"minItems": 1}}}})
    return result


def validate_structure(value, schema, path="response"):
    """Check types, enums and exact object fields."""
    expected = {"object": dict, "array": list, "string": str, "integer": int}[schema["type"]]
    if not isinstance(value, expected) or (expected is int and type(value) is not int):
        raise HarnessError(f"{path}: expected {schema['type']}")
    if "enum" in schema and value not in schema["enum"]:
        raise HarnessError(f"{path}: value not in permitted set")
    if expected is dict:
        if not set(schema["required"]) <= set(value) or set(value) - set(schema["properties"]):
            raise HarnessError(f"{path}: missing or unexpected fields")
        for key, field in schema["properties"].items():
            if key in value:
                validate_structure(value[key], field, f"{path}.{key}")
    if expected is list:
        for i, item in enumerate(value):
            validate_structure(item, schema["items"], f"{path}[{i}]")


def format_errors(value, schema, path="response"):
    """Group violations in traversal order after the output's structure has been checked."""
    groups = {}

    def collect(value, schema, path, constraint_path):
        def record(reason):
            first, count = groups.get((constraint_path, reason), (path, 0))
            groups[constraint_path, reason] = (first, count + 1)

        kind = schema["type"]
        if kind == "string":
            minimum = schema.get("minLength", 0)
            if not minimum <= len(value) <= schema.get("maxLength", float("inf")):
                record("string length exceeds permitted bounds")
            if minimum and len(value) >= minimum and not value.strip():
                record("string must not be blank")
            if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
                record("invalid identifier")
        elif kind == "object":
            properties = schema["properties"]
            shared = _shared_field_schema(properties) is not None
            for key, field in properties.items():
                if key in value:
                    constraint_key = "*" if shared else key
                    collect(value[key], field, f"{path}.{key}", f"{constraint_path}.{constraint_key}")
        elif kind == "integer":
            if not schema.get("minimum", value) <= value <= schema.get("maximum", value):
                record("integer exceeds permitted bounds")
        elif kind == "array":
            if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", float("inf")):
                record("array length exceeds permitted bounds")
            if schema.get("uniqueItems"):
                # Structure validation restricts items to JSON types. Sorting keys
                # gives equal objects the same representation regardless of input order.
                keys = {json.dumps(item, sort_keys=True, ensure_ascii=False) for item in value}
                if len(keys) != len(value):
                    record("duplicate entries")
            for index, item in enumerate(value):
                collect(item, schema["items"], f"{path}[{index}]", f"{constraint_path}[]")

    collect(value, schema, path, path)
    errors = []
    for (constraint_path, reason), (first, count) in groups.items():
        error = f"{first}: {reason}"
        if count > 1:
            error += f"（同一约束 {constraint_path} 共 {count} 处）"
        errors.append(error)
    return errors


def validate(value, schema, path="response"):
    validate_structure(value, schema, path)
    if errors := format_errors(value, schema, path):
        raise HarnessError("；".join(errors))


def validate_commit_message(message, state_root):
    """The deterministic part of a completed result's commit message; the reviewer judges the rest."""
    roots = {str(state_root), os.path.realpath(state_root)}
    for field, allowed in (("subject", ""), ("body", "\n\t")):
        text = message[field]
        if any(unicodedata.category(char) in ("Cc", "Cs") and char not in allowed for char in text):
            raise HarnessError(f"commit_message.{field} 含不允许的控制字符或代理码点")
        if TRAILER_LINE.search(text):
            raise HarnessError(f"commit_message.{field} 不得含 Harness-Run／Harness-Task 行")
        if any(root in text for root in roots):
            raise HarnessError(f"commit_message.{field} 不得含运行状态目录路径")


def validate_work_semantics(result, state_root):
    """Check worker completion, blocker and continuation consistency after structural validation."""
    completed = result["status"] == "completed"
    if completed:
        if "commit_message" not in result:
            raise HarnessError("completed 结果必须有 commit_message")
        validate_commit_message(result["commit_message"], state_root)
    if completed != (result["blocker_kind"] == "none") or completed != (not result["blockers"]):
        raise HarnessError("worker 状态、blocker_kind 与 blockers 不一致")
    continuation = result.get("continuation_request")
    if (result["blocker_kind"] == "continuation") != (continuation is not None):
        raise HarnessError("续作请求必须使用 blocked/continuation，且必须提供结构化请求")
    if continuation is not None:
        validate_commands(continuation["commands"], "continuation_request.commands")
        if ((continuation["kind"] == "commands" and (not continuation["commands"] or continuation["minimum_timeout_seconds"] != 0))
                or (continuation["kind"] == "budget" and (continuation["commands"] or continuation["minimum_timeout_seconds"] <= 0))):
            raise HarnessError("续作请求必须明确缺少的精确命令或所需的派发时间预算")
    # Optional checkpoints and memory proposals are checked on their own
    # (progress.record_checkpoints, memory.validate_proposals): an invalid entry
    # or batch is discarded and must not erase completion or a blocker.
    # Handoffs have no effect on a blocked result. Keep their original bytes
    # for source validation, but never let their semantics erase the blocker.
    # Structure and format are still checked by the caller for every result.
    if completed:
        ids = [item["id"] for item in result.get("decision_requests", [])]
        if len(ids) != len(set(ids)):
            raise HarnessError("worker decision_requests 的 id 必须唯一")


# A quote shorter than this, once normalized, is found in almost any text.
QUOTE_MIN_CHARS = 4
# The largest file at a base commit a repository basis quotes.
BASE_TEXT_LIMIT = 4 * 1024 * 1024


def _normalized(text):
    return " ".join(unicodedata.normalize("NFC", text).split())


def quote_matches(quote, text):
    """Whether ``quote`` is one contiguous excerpt of ``text``: the one match rule. A quote of at least QUOTE_MIN_CHARS
    characters may be any part of ``text``; a shorter one holds only when it is the whole of a nonempty ``text``, the
    one excerpt a source that short has.

    Both sides are NFC with every run of whitespace folded to one space; punctuation and Markdown stay as written.
    """
    needle, source = _normalized(quote), _normalized(text)
    return needle in source if len(needle) >= QUOTE_MIN_CHARS else bool(needle) and needle == source


def basis_path_error(path, *, field="basis.ref"):
    """Why ``path`` is not a canonical repository-relative path a basis may name, or None.

    Also used for plan evidence requirements, before any Git process starts. A Git file name that is
    not UTF-8 keeps its bytes as escaped surrogates (os.fsdecode), and a path is taken only in the one spelling
    os.fsdecode gives its bytes: an escaped spelling of decodable bytes names the same tree entry while the rules
    below, which compare characters, would not see the name it decodes to.
    """
    try:
        canonical = os.fsdecode(os.fsencode(path)) == path
    except UnicodeEncodeError:
        canonical = False
    if not canonical:
        return f"{field} {path!r} 不是文件名字节的规范写法（能按 UTF-8 解码的字节必须写成解码后的字符）"
    parts = PurePosixPath(path).parts
    if (not parts or "\0" in path or PurePosixPath(path).is_absolute() or ".." in parts
            or path != str(PurePosixPath(path)) or "\\" in path or any(git.protected_name(part) for part in parts)):
        return f"{field} {path!r} 不是规范的仓库相对路径（相对、无 ..、无反斜杠、无受保护段、无 NUL）"
    return None


def review_sources(request, base):
    """What one review's bases are checked against, all from the request its dispatch froze ({schema, input}).

    ``base(commit, path, text=...)`` reads a path at the frozen base_commit, the
    only source read anywhere else: (text, why none) when ``text``, else whether
    the path exists. A request without these fields raises KeyError or TypeError.
    """
    data = request["input"]
    packet = data["packet"]
    whole_run = data["kind"] == "final_review"
    return {"tasks": {task["id"]: [task["title"], task["description"], *task["acceptance"]]
                      for task in quotable_tasks(data["kind"], packet)},
            "goal": packet["goal"], "documents": {"RULES": data["rules"], "harness-reviewer": data["role_skill"]},
            "constraints": received_constraints(data["kind"], packet),
            "candidate": {*packet["changed_files"], *(() if whole_run else ("commit_message",))},
            "whole_run": whole_run, "base_commit": packet["base_commit"], "base": base}


def basis_error(basis, sources):
    """Why a blocking finding's basis does not hold under its review's ``sources`` (review_sources), or None.

    The runtime checks only that the source exists and the quote is in it;
    whether the quote supports the finding is the review's judgment.
    """
    kind, ref, quote = basis["kind"], basis["ref"], basis["quote"]
    excerpt = f"basis.quote 不是{{}}中的连续原文（不足 {QUOTE_MIN_CHARS} 个字符时须等于整段原文；只允许空白不同）"
    if kind == "task":
        if ref not in sources["tasks"]:
            return (f"basis.ref {ref!r} 不是冻结计划里的任务" if sources["whole_run"]
                    else f"basis.ref {ref!r} 不是被审的任务 {next(iter(sources['tasks']))}")
        if not any(quote_matches(quote, text) for text in sources["tasks"][ref]):
            return excerpt.format(f"任务 {ref} 的标题、说明或验收")
    elif kind == "goal":
        if ref:
            return "basis.ref 必须为空串（goal）"
        if not quote_matches(quote, sources["goal"]):
            return excerpt.format("目标")
    elif kind == "protocol":
        if ref not in PROTOCOL_DOCUMENTS:
            return f"basis.ref 必须是 {'、'.join(PROTOCOL_DOCUMENTS)} 之一（protocol）"
        if not quote_matches(quote, sources["documents"][ref]):
            return excerpt.format(f"送达的 {ref}")
    elif kind == "operator":
        # Only the records this dispatch received: a later replacement or withdrawal changes no judgment of it.
        if ref not in sources["constraints"]:
            return (f"basis.ref {ref!r} 不是这次审阅收到的任务约束记录"
                    + ("" if sources["constraints"] else "（这次审阅没有收到任务约束）"))
        if not quote_matches(quote, sources["constraints"][ref]):
            return excerpt.format(f"任务约束 {ref} 的正文")
    elif kind == "candidate":
        if ref not in sources["candidate"]:
            return (f"basis.ref {ref!r} 不是 changed_files 里的路径" if sources["whole_run"]
                    else f"basis.ref {ref!r} 既不是 commit_message 也不是 changed_files 里的路径")
        if ref != "commit_message" and (error := basis_path_error(ref)):
            return error
    else:
        if error := basis_path_error(ref):
            return error
        commit = sources["base_commit"]
        if kind == "baseline":
            if not sources["base"](commit, ref, text=False):
                return f"basis.ref {ref} 不在基线提交 {commit} 中"
        else:
            text, problem = sources["base"](commit, ref, text=True)
            if problem:
                return f"basis.ref {ref} {problem}（基线提交 {commit}）"
            if not quote_matches(quote, text):
                return excerpt.format(f"基线提交里的 {ref}")
    return None


def review_output_errors(result):
    """What a review's output alone violates, read from no source: every blocking finding has evidence, resolved and
    open dispositions have evidence, and not_checked stands only beside a reason to rework (a blocking finding or an
    open row)."""
    errors, blocking = [], False
    for index, finding in enumerate(result["findings"]):
        if finding["severity"] == "blocking":
            blocking = True
            if not finding["evidence"]:
                errors.append(f"response.findings[{index}].evidence：阻断 finding 必须有证据")
    dispositions = result.get("finding_dispositions") or {}
    for key, row in dispositions.items():
        if row["status"] in ("resolved", "open") and not row["evidence"]:
            errors.append(f"response.finding_dispositions.{key}：{row['status']} 处置必须包含核验依据")
    statuses = {row["status"] for row in dispositions.values()}
    if "not_checked" in statuses and not blocking and "open" not in statuses:
        errors.append("response.finding_dispositions：not_checked 只能与至少一条阻断 finding 或一个 open 处置同时出现")
    return errors


def review_basis_errors(result, sources):
    """Every blocking finding whose basis does not hold under ``sources``, named with its path and reason (an advisory
    basis has only its schema shape). A basis may read Git."""
    return [f"response.findings[{index}].{error}" for index, finding in enumerate(result["findings"])
            if finding["severity"] == "blocking" and (error := basis_error(finding["basis"], sources))]


def validate_review(result, schema, sources):
    """The whole review contract except the optional memory approvals; ``sources`` are its bases' (review_sources).

    The output's own checks are reported with its format errors so one redo can fix both. The bases are read
    only within the bounds, so no unbounded field reaches a process.
    """
    core, contract = core_value(result, REVIEW_OPTIONAL), core_schema(schema, REVIEW_OPTIONAL)
    validate_structure(core, contract)
    bounds = format_errors(core, contract)
    errors = [*bounds, *review_output_errors(core)]
    if not bounds:
        errors.extend(review_basis_errors(core, sources))
    if errors:
        raise HarnessError("；".join(errors))
    return result


def review_approved(result):
    """The runtime's verdict on a review: no blocking finding, and every required finding resolved.

    The fixed keys of the contract (``fixed_keys``) make the dispositions complete."""
    return (not any(finding["severity"] == "blocking" for finding in result["findings"])
            and all(item["status"] == "resolved" for item in (result.get("finding_dispositions") or {}).values()))


def validate_work_core(result, schema, state_root):
    """Structure and semantics of a worker result's core (work_core_value)."""
    core = work_core_value(result)
    validate_structure(core, core_schema(schema, WORK_OPTIONAL))
    validate_work_semantics(core, state_root)


def validate_work_bounds(result, schema):
    """Length, count, pattern and range bounds of a worker result's core (work_core_value)."""
    if errors := format_errors(work_core_value(result), core_schema(schema, WORK_OPTIONAL)):
        raise HarnessError("；".join(errors))


class Judgment:
    """One delivery's verdict: valid, veto (a worker's blocker, binding despite the invalid output) or invalid.

    ``readable`` says whether the core held (a worker's structure and semantics,
    a review's structure), so the original output can still be routed or kept as written.
    """

    def __init__(self, state, error=None, route=None, readable=True):
        self.state, self.error, self.route, self.readable = state, error, route, readable


def _envelope_matches(result, schema):
    """A structurally invalid output may still veto only under the dispatch's own identity."""
    properties = schema.get("properties", {})
    return all(field not in properties or result.get(field) in properties[field].get("enum", [])
               for field in ("task_id", "dispatch_id"))


def judge_review(result, request, sources):
    """Classify a returned review under the request its dispatch froze ({schema, input}): valid or invalid.

    A review has no veto state: an output that fails the whole contract is
    invalid output, readable when only its semantics or bounds failed.
    ``sources`` are the request's (review_sources). A failed source read
    carries its stop (damaged evidence, a changed binding) and leaves as it
    is: it is never a verdict on the review.
    """
    schema = request["schema"]
    core, contract = core_value(result, REVIEW_OPTIONAL), core_schema(schema, REVIEW_OPTIONAL)
    try:
        validate_structure(core, contract)
    except HarnessError as error:
        return Judgment("invalid", error, readable=False)
    try:
        validate_review(result, schema, sources)
    except HarnessError as error:
        if error.stop is not None:
            raise
        return Judgment("invalid", error)
    return Judgment("valid")


def judge_work(result, schema, state_root):
    """Classify a sealed worker result; handoff targets are checked later, at publication.

    A blocked result keeps its veto: a readable environment, operator or task
    blocker keeps its route; any other blocked output is routed as a task blocker.
    """
    try:
        validate_work_core(result, schema, state_root)
    except HarnessError as error:
        if isinstance(result, dict) and result.get("status") == "blocked" and _envelope_matches(result, schema):
            return Judgment("veto", error, "task", readable=False)
        return Judgment("invalid", error, readable=False)
    try:
        validate_work_bounds(result, schema)
    except HarnessError as error:
        if result["status"] == "blocked":
            route = result["blocker_kind"] if result["blocker_kind"] in ("environment", "operator", "task") else "task"
            return Judgment("veto", error, route)
        return Judgment("invalid", error)
    return Judgment("valid")


def validate_required_commands(task):
    fields = [(f"task.{key}", task.get(key, [])) for key in ("required_commands", "self_checks")]
    for path, commands in fields:
        validate_structure(commands, REQUIRED_COMMANDS, path)
    errors = [error for path, commands in fields for error in format_errors(commands, REQUIRED_COMMANDS, path)]
    if errors:
        raise HarnessError("；".join(errors))
    result = []
    for path, commands in fields:
        validate_commands(commands, path)
        result.extend(command for command in commands if command not in result)
    return result


def validate_plan(plan):
    validate_structure(plan, PLAN)
    tasks = plan["tasks"]
    errors = format_errors(plan, PLAN)
    try:
        _validate_plan_semantics(tasks)
    except HarnessError as error:
        if not errors:
            raise
        raise HarnessError("；".join([str(error), *errors])) from error
    if errors:
        raise HarnessError("；".join(errors))
    return tasks


def _validate_plan_semantics(tasks):
    ids = [t["id"] for t in tasks]
    # Task IDs name evidence directories (verification/tasks/<id>, preflight/<id>): IDs one
    # filesystem may resolve to one entry are duplicates, judged by name on every platform.
    spellings = {}
    for ident in ids:
        spellings.setdefault(fold_name(ident), []).append(ident)
    clashes = [group for group in spellings.values() if len(group) > 1]
    if clashes:
        raise HarnessError(f"计划必须至少有 1 个任务，且 ID 唯一（不区分大小写等折叠后比较）：重复的 ID {clashes}")
    reserved = sorted(set(ids) & set(RESERVED_TASK_IDS))
    if reserved:
        raise HarnessError(f"任务 ID 不得使用保留名：{reserved}")
    for task in tasks:
        for field in ("required_commands", "self_checks"):
            validate_commands(task.get(field, []), f"task.{field}")
        requirement_ids = set()
        for requirement in task.get("evidence_requirements", []):
            if (requirement["id"] in requirement_ids
                    or not 0 <= requirement["acceptance_index"] < len(task["acceptance"])):
                raise HarnessError("任务证据要求必须有唯一 ID 和有效验收索引")
            error = basis_path_error(requirement["path"], field="evidence_requirements.path")
            if error:
                raise HarnessError(f"任务 {task['id']} 的证据要求 {requirement['id']}：{error}")
            requirement_ids.add(requirement["id"])
        if not task["description"].strip() or not task["title"].strip():
            raise HarnessError("任务标题和描述不能为空")
        for path in task["allowed_paths"]:
            if PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts:
                raise HarnessError(f"无效文件范围：{path}")
            git.validate_scope_pattern(path)
        if any(d not in ids or d == task["id"] for d in task["depends_on"]):
            raise HarnessError("任务依赖不存在或依赖自身")
    done = set()
    while len(done) < len(tasks):
        ready = {t["id"] for t in tasks if set(t["depends_on"]) <= done} - done
        if not ready:
            raise HarnessError("任务依赖包含环")
        done |= ready


def apply_revision(current_tasks, result, accepted_ids, *, scope=(), gaps=None):
    """Apply only explicit additions and append-only updates to runtime-owned tasks.

    ``result`` carries ``new_tasks`` and ``updates`` (a decide payload). Patterns
    not proved inside (published plan + ``scope``) raise ScopeExtensionRequired
    after every other check, or, when a dict is given, are collected there.
    """
    for field in ("new_tasks", "updates"):
        validate_structure(result.get(field), DECIDE["properties"][field], f"response.{field}")
    validate_plan({"tasks": current_tasks})
    accepted = set(accepted_ids)
    current = {task["id"]: task for task in current_tasks}
    if not accepted <= current.keys():
        raise HarnessError("修订引用未知已接受任务")
    proposed = deepcopy(current_tasks)
    by_id = {task["id"]: task for task in proposed}
    updated = set()
    for update in result["updates"]:
        ident = update["id"]
        if ident not in current or ident in accepted or ident in updated:
            raise HarnessError("修订只能更新未接受的既有任务，且每个任务仅更新一次")
        updated.add(ident)
        task = by_id[ident]
        for dependency in update["add_depends_on"]:
            if dependency not in task["depends_on"]:
                task["depends_on"].append(dependency)
        for pattern in update["add_allowed_paths"]:
            if pattern not in task["allowed_paths"]:
                task["allowed_paths"].append(pattern)
        commands = update["add_required_commands"]
        if commands:
            existing = task.setdefault("required_commands", [])
            for argv in commands:
                if argv not in existing:
                    existing.append(deepcopy(argv))
    proposed.extend(deepcopy(result["new_tasks"]))
    return validate_revision(current_tasks, proposed, accepted, scope=scope, gaps=gaps)


def task_revision_error(old_tasks, new_tasks):
    """Why ``new_tasks`` is not ``old_tasks`` under the append-only rule, or None.

    Old tasks keep their order as a prefix; each keeps every field but APPENDABLE exactly, and an
    APPENDABLE value it has (an empty list included) stays a prefix of the new one. Admission, the
    reread of adjacent published plans and the plan delta all apply this one rule.
    """
    if [task.get("id") for task in new_tasks[:len(old_tasks)]] != [task.get("id") for task in old_tasks]:
        return "既有任务被移除或重排"
    for old, new in zip(old_tasks, new_tasks):
        changed = sorted(key for key in old.keys() | new.keys()
                         if key not in APPENDABLE and (key not in old or key not in new or old[key] != new[key]))
        if changed:
            return f"既有任务 {old.get('id')} 的 {'、'.join(changed)} 不得改变（只能追加 {'、'.join(APPENDABLE)}）"
        for key in APPENDABLE:
            if key in old and not (isinstance(old[key], list) and isinstance(new.get(key), list)
                                   and new[key][:len(old[key])] == old[key]):
                return f"既有任务 {old.get('id')} 的 {key} 只能在原有条目之后追加，不得改变、删除或去掉这个字段"
    return None


def validate_revision(current_tasks, proposed_tasks, accepted_ids, *, scope=(), gaps=None):
    """Allow bounded, append-only refinement while retaining every original obligation."""
    from .scope import gaps as scope_gaps, reusable_patterns
    validate_plan({"tasks": current_tasks})
    tasks = validate_plan({"tasks": proposed_tasks})
    current = {task["id"]: task for task in current_tasks}
    proposed = {task["id"]: task for task in tasks}
    accepted = set(accepted_ids)
    if not accepted <= current.keys():
        raise HarnessError("修订引用未知已接受任务")
    for pattern in scope:
        if not isinstance(pattern, str):
            raise HarnessError("范围边界必须是字符串")
        git.validate_scope_pattern(pattern)
    error = task_revision_error(current_tasks, tasks)
    if error:
        raise HarnessError(f"修订不符合追加规则：{error}")
    if any(proposed[ident] != current[ident] for ident in accepted):
        raise HarnessError("修订不得修改已接受任务")
    if proposed == current:
        raise HarnessError("修订没有产生有效变更")
    added = {}
    for ident, old in current.items():
        if extra := proposed[ident]["allowed_paths"][len(old["allowed_paths"]):]:
            added[ident] = extra
    for task in tasks:
        if task["id"] not in current:
            added[task["id"]] = list(task["allowed_paths"])
    missing = scope_gaps(added, reusable_patterns(current_tasks, scope))
    if missing:
        if gaps is None:
            raise ScopeExtensionRequired(missing, tasks)
        gaps.update(missing)
    return tasks


def _blank(value):
    return not isinstance(value, str) or not value.strip() or "\0" in value


def validate_decision(result, *, tasks, accepted, ready, gated=(), scope=(), validate_tasks=None, after_rejection=False):
    """The original's contract (it and its baseline only) plus its boundary gaps.

    Returns (action, proposed_tasks, gaps). A contract violation raises; gaps
    are returned, never raised: the caller decides hold versus landing. No
    running condition (capacity, environment records) is consulted here.
    """
    from .scope import gaps as scope_gaps
    action = result["action"]
    if action == "ask":
        if result["selected_task"] or result["instruction"] or result["new_tasks"] or result["updates"]:
            raise HarnessError("ask 的 selected_task、instruction、new_tasks、updates 必须为空")
        if _blank(result["reason"]):
            raise HarnessError("ask 的 reason 必须是非空问题")
        return action, None, {}
    if action == "implement":
        if not tasks:
            raise HarnessError("初始规划只能 revise 或 ask")
        if result["new_tasks"] or result["updates"]:
            raise HarnessError("implement 的 new_tasks、updates 必须为空")
        if _blank(result["instruction"]):
            raise HarnessError("implement 必须给出非空 instruction")
        if result["selected_task"] not in list(ready):
            raise HarnessError("implement 的 selected_task 必须是当前就绪任务")
        if after_rejection and _blank(result["reason"]):
            raise HarnessError("审阅退回后的 implement 必须给出非空 reason：写明失败的出处，以及下一步为何保留、删除或重写相关内容")
        return action, None, {}
    if _blank(result["reason"]):
        raise HarnessError("revise 必须给出非空 reason")
    if not tasks:
        if result["selected_task"] or result["instruction"] or result["updates"]:
            raise HarnessError("初始规划的 revise 不带 selected_task、instruction 或 updates")
        proposed = validate_plan({"tasks": result["new_tasks"]})
        if validate_tasks is not None:
            validate_tasks({"tasks": proposed})
        missing = scope_gaps({t["id"]: t["allowed_paths"] for t in proposed}, list(scope)) if scope else {}
        return action, proposed, missing
    if _blank(result["instruction"]):
        raise HarnessError("revise 必须同时给出非空 instruction")
    outside = {}
    proposed = apply_revision(tasks, result, accepted, scope=scope, gaps=outside)
    if validate_tasks is not None:
        validate_tasks({"tasks": proposed})
    done = set(accepted)
    revised_ready = [t["id"] for t in proposed if t["id"] not in done
                     and set(t["depends_on"]) <= done and t["id"] not in set(gated)]
    if result["selected_task"] not in revised_ready:
        raise HarnessError("revise 的 selected_task 必须是修订后计划中的就绪任务")
    return action, proposed, outside
