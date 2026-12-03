"""Operator environment updates and read-only prerequisite observations.

These records clarify task assumptions. They do not grant capabilities, amend
task obligations, or turn a worker's evidence into an accepted result.
"""

from . import stops
from .versions import RUN_SCHEMA_VERSION
from .services import RuntimeService
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil
import time

from .contracts import validate_work_core
from .worker_receipts import delivered_work_contract
from .commands import available_through, validate_command
from .recovery import RECOVERY_BUSY_KEYS, bound_result, evidence_path, returned_result_files, run_files, snapshot_digest
from .runtime_evidence import optional_bytes, read_or_write
from .util import EvidenceError, HarnessError, dump, same_json, write_json


def _text(value, label, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\0" in value:
        raise HarnessError(f"环境更新 {label} 必须是非空文本，最多 {limit} 字符且不含 NUL")


def validate_update(value):
    required = {"schema_version", "task_id", "blocker_dispatch_id", "summary"}
    if (not isinstance(value, dict) or not required <= value.keys()
            or value.keys() - required - {"checks"}):
        raise HarnessError("环境更新字段无效；需要 schema_version、task_id、blocker_dispatch_id、summary，可选 checks")
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise HarnessError("环境更新 schema_version 必须为 1")
    for key, limit in (("task_id", 120), ("blocker_dispatch_id", 120), ("summary", 4000)):
        _text(value[key], key, limit)
    checks = value.get("checks", [])
    if not isinstance(checks, list) or len(checks) > 16:
        raise HarnessError("环境更新 checks 必须是最多 16 项的数组")
    for check in checks:
        if not isinstance(check, dict):
            raise HarnessError("环境检查必须是对象")
        kind = check.get("kind")
        if kind == "path" and set(check) == {"kind", "path", "path_type"}:
            _text(check["path"], "checks.path", 4096)
            if not Path(check["path"]).is_absolute() or check["path_type"] not in ("file", "directory", "any"):
                raise HarnessError("环境路径检查需要绝对路径和 file/directory/any 类型")
        elif kind == "executable" and set(check) == {"kind", "name"}:
            _text(check["name"], "checks.name", 4096)
            if "/" in check["name"] and not Path(check["name"]).is_absolute():
                raise HarnessError("环境可执行程序检查只接受程序名或绝对路径")
        elif kind == "worker_command" and set(check) == {"kind", "command"}:
            validate_command(check["command"], "checks.command")
            argv = check["command"]["argv"]
            if len(argv) > 128 or any(len(arg) > 4096 for arg in argv):
                raise HarnessError("环境命令检查的 argv 最多 128 项，每项最多 4096 个字符")
        else:
            raise HarnessError("环境检查只支持 path、executable、worker_command（command 为 {cwd, argv}）的规定字段")
    return {**deepcopy(value), "checks": deepcopy(checks)}


def read_update(path):
    def unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise HarnessError(f"环境更新含重复字段：{key}")
            result[key] = value
        return result

    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise HarnessError("环境更新文件超过 64 KiB")
        return validate_update(json.loads(raw, object_pairs_hook=unique_pairs))
    except (OSError, ValueError, UnicodeError) as error:
        raise HarnessError(f"无法读取环境更新 JSON：{error}") from error


class EnvironmentRecovery(RuntimeService):
    @stops.reads_evidence
    def validate_environment_links(self):
        updates = self.context.run.get("environment_updates", [])
        checks = self.context.run.get("environment_checks", [])
        if not isinstance(updates, list) or not isinstance(checks, list):
            raise HarnessError("环境恢复台账字段无效")
        if self.context.run["schema_version"] != RUN_SCHEMA_VERSION:
            raise HarnessError(f"环境恢复台账必须使用版本 {RUN_SCHEMA_VERSION}")
        ids = set()
        tasks = {task["id"] for task in self.context.run["tasks"]}
        for sequence, row in enumerate(updates, 1):
            if (not isinstance(row, dict) or type(row.get("sequence")) is not int
                    or row["sequence"] != sequence or not isinstance(row.get("task_id"), str)
                    or row["task_id"] not in tasks
                    or not isinstance(row.get("id"), str) or row["id"] in ids
                    or row["id"] != "env_" + str(row.get("update_digest", ""))
                    or len(row["id"]) != 68
                    or any(c not in "0123456789abcdef" for c in row["id"][4:])
                    or not isinstance(row.get("artifact_digest"), str)
                    or row.get("artifact") != str(self.context.directory / "environment" / (row["id"] + ".json"))):
                raise HarnessError("环境更新台账引用无效；保留现场")
            ids.add(row["id"])
            if not any(d["id"] == row.get("blocker_dispatch_id") and d["role"] == "worker"
                       and d["task_id"] == row["task_id"] for d in self.context.run["dispatches"]):
                raise HarnessError("环境更新引用未知 worker dispatch")
        update_tasks = {row["id"]: row["task_id"] for row in updates}
        for row in checks:
            if (not isinstance(row, dict) or not isinstance(row.get("update_id"), str)
                    or row["update_id"] not in ids or not isinstance(row.get("task_id"), str)
                    or row["task_id"] != update_tasks[row["update_id"]]
                    or not isinstance(row.get("artifact"), str)
                    or not isinstance(row.get("artifact_digest"), str) or type(row.get("passed")) is not bool):
                raise HarnessError("环境检查引用或字段无效")
            name = Path(row["artifact"]).name
            if (not name.startswith("checks-") or not name.endswith(".json")
                    or not name[7:-5].isdigit()
                    or row["artifact"] != str(self.context.directory / "environment" / name)):
                raise HarnessError("环境检查产物路径无效")

    @stops.reads_evidence
    def environment_context(self, *, include_reports=False):
        self.validate_environment_links()
        files = run_files(self.context).under("environment")
        records = []
        for row in self.context.run.get("environment_updates", []):
            record, _ = bound_result(files.under(row["id"] + ".json"), row, "环境更新")
            if not isinstance(record, dict):
                raise HarnessError("环境更新产物必须为对象")
            update = validate_update({key: record[key] for key in
                ("schema_version", "task_id", "blocker_dispatch_id", "summary", "checks") if key in record})
            digest = snapshot_digest({"run_id": self.context.run["id"], "update": update})
            if (digest != row["update_digest"] or record.get("sequence") != row["sequence"]
                    or record.get("id") != row["id"] or record.get("task_id") != row["task_id"]
                    or record.get("blocker_dispatch_id") != row["blocker_dispatch_id"]):
                raise HarnessError("环境更新产物与台账不一致")
            self.environment_source(record["task_id"], record["blocker_dispatch_id"], record.get("source"))
            records.append({**record, "artifact": row["artifact"], "artifact_digest": row["artifact_digest"]})
        by_id = {record["id"]: record for record in records}
        reports = []
        for row in self.context.run.get("environment_checks", []):
            report, _ = bound_result(files.under(Path(row["artifact"]).name), row, "环境检查")
            record = by_id.get(row.get("update_id"))
            if (not isinstance(report, dict) or record is None
                    or report.get("update_id") != row["update_id"]
                    or report.get("task_id") != row["task_id"]
                    or report.get("passed") != row["passed"]
                    or not isinstance(report.get("results"), list)
                    or len(report["results"]) != len(record["checks"])
                    or any(not isinstance(result, dict) or result.get("check") != check
                           or type(result.get("passed")) is not bool
                           for result, check in zip(report["results"], record["checks"]))
                    or report["passed"] != all(result["passed"] for result in report["results"])):
                raise HarnessError("环境检查产物与台账不一致")
            reports.append({**report, "artifact": row["artifact"], "artifact_digest": row["artifact_digest"]})

        return (records, reports) if include_reports else records

    def _environment_index(self):
        # Complete navigation remains immutable as later observations arrive.
        value = {"version": 1, "updates": self.context.run.get("environment_updates", []),
                 "checks": self.context.run.get("environment_checks", [])}
        raw = (dump(value) + "\n").encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        folder = self.context.directory / "environment" / "indexes"
        artifact = folder / (digest + ".json")
        try:
            actual = read_or_write(run_files(self.context), ("environment", "indexes", artifact.name),
                                   artifact, value)
        except OSError as error:
            raise HarnessError("cannot write environment index",
                               stop=stops.make("runtime_failure", "io", data={"error_type": type(error).__name__})) from error
        with stops.evidence_reads(source={"artifact": str(artifact)}):
            if actual != raw:
                raise HarnessError("environment index changed")
        return {"artifact": str(artifact), "artifact_digest": digest,
                "update_count": len(value["updates"]), "check_count": len(value["checks"])}

    def environment_packet(self, packet, *, task_id=None, role=None, kind=None):
        # Validate all sources and reports, including those omitted below.
        records, reports = self.environment_context(include_reports=True)
        if not records:
            return packet
        task = packet.get("task")
        trigger = packet.get("trigger")
        if task_id is None:
            task_id = packet.get("task_id") or (task.get("id") if isinstance(task, dict) else None)
        if kind == "final_review" or task_id == "final" or (
                kind == "decide" and (not isinstance(trigger, dict) or trigger.get("kind") != "task")):
            relevant = {record["task_id"] for record in records}
        elif kind == "decide":
            relevant = set(trigger.get("ready", []))
        elif task_id and task_id not in ("final", "run"):
            relevant = {task_id}
        elif isinstance(trigger, dict) and trigger.get("task_id"):
            relevant = {trigger["task_id"]}
        else:
            # Final review/capacity and callers without a task receive
            # latest facts for all tasks, each explicitly names its scope.
            relevant = {record["task_id"] for record in records}
        latest = {record["task_id"]: record for record in records}
        latest_reports = {report["update_id"]: report for report in reports}

        def reference(record):
            return {key: record[key] for key in ("artifact", "artifact_digest")}

        updates, observations, history = [], [], []
        for record in records:
            current = latest[record["task_id"]]["id"] == record["id"]
            if record["task_id"] not in relevant:
                continue
            history.append({"id": record["id"], "task_id": record["task_id"],
                            "sequence": record["sequence"], "latest": current,
                            **reference(record)})
            if not current:
                continue
            counts = {}
            for check in record["checks"]:
                counts[check["kind"]] = counts.get(check["kind"], 0) + 1
            update = {key: record[key] for key in
                      ("id", "sequence", "task_id", "blocker_dispatch_id", "summary", "source")}
            update.update(reference(record), check_count=len(record["checks"]), check_kinds=counts)
            if not record["checks"]:
                update["checks"] = []
            updates.append(update)
            report = latest_reports.get(record["id"])
            if report:
                observations.append({"task_id": report["task_id"], "update_id": report["update_id"],
                    "passed": report["passed"], "observed_at": report["observed_at"],
                    "check_count": len(report["results"]),
                    "failed_check_indices": [i for i, result in enumerate(report["results"]) if not result["passed"]],
                    **reference(report)})
        lists = {"environment_updates": updates, "environment_observations": observations,
                 "environment_history": history,
                 "environment_check_history": [{"update_id": report["update_id"],
                     "task_id": report["task_id"], "passed": report["passed"], **reference(report)}
                     for report in latest_reports.values() if report["task_id"] in relevant]}
        # Navigation semantics live in shared RULES; an unrelated task gets only the index.
        if not any(lists.values()):
            lists = {}
        return {**packet, **lists, "environment_index": self._environment_index()}

    def environment_source(self, task_id, dispatch_id, source):
        expected = self.context.directory / "dispatches" / dispatch_id / "returned-result.json"
        if (not isinstance(source, dict) or source.get("artifact") != str(expected)
                or not isinstance(source.get("artifact_digest"), str)):
            raise HarnessError("环境阻断原始证据引用无效")
        result, _ = bound_result(returned_result_files(self.context, dispatch_id), source, "环境阻断")
        validate_work_core(result, delivered_work_contract(self.context.run, self.context.directory, dispatch_id),
                           self.context.state)
        if result["status"] != "blocked" or result["blocker_kind"] != "environment":
            raise HarnessError("环境更新必须绑定 worker 环境阻断结果")
        return result

    def prepare_environment_update(self, path):
        update = read_update(path)
        self.environment_context()
        task_id, dispatch_id = update["task_id"], update["blocker_dispatch_id"]
        feedback = self.context.run.get("feedback")
        if not isinstance(feedback, dict) or not isinstance(feedback.get("worker"), dict):
            raise HarnessError("环境更新缺少当前 worker 环境阻断反馈", stop=stops.make("invalid_input", "stale_request", data={"option": "--environment-update"}))
        # A pre-invocation interruption can leave interrupted/running status
        # without invalidating the saved blocker. Resume guards terminal runs;
        # the evidence and pending-state checks below guard this update boundary.
        if (self.context.run.get("current_task") != task_id
                or task_id in self.context.run["accepted"] or feedback.get("task_id") != task_id):
            raise HarnessError("--environment-update 仅用于当前未接受任务的环境阻断", stop=stops.make("invalid_input", "run_state", data={"status": self.context.run.get("status")}))
        busy = RECOVERY_BUSY_KEYS
        if any(self.context.run.get(key) for key in busy):
            raise HarnessError("已有待处理阶段、指令、receipt 或修正；不能用环境更新替换原请求", stop=stops.make("invalid_input", "run_state", data={"status": self.context.run.get("status")}))
        matches = [i for i, d in enumerate(self.context.run["dispatches"])
                   if d["id"] == dispatch_id and d["role"] == "worker" and d["task_id"] == task_id]
        if not matches or any(d.get("role") in ("worker", "commander", "reviewer")
                              and d.get("invoked", True) for d in self.context.run["dispatches"][matches[0] + 1:]):
            raise HarnessError("环境阻断来源已过期；后续模型调用已开始，保留原恢复路径", stop=stops.make("invalid_input", "stale_request", data={"option": "--environment-update"}))
        source = {"artifact": feedback.get("worker_artifact"), "artifact_digest": feedback.get("worker_artifact_digest")}
        result = self.environment_source(task_id, dispatch_id, source)
        stored = {k: v for k, v in result.items() if k not in ("task_id", "dispatch_id")}
        supplied = {k: v for k, v in feedback["worker"].items() if k not in ("task_id", "dispatch_id")}
        if not same_json(stored, supplied):
            raise EvidenceError("当前环境反馈与原始 worker 证据不一致", stop=stops.make("evidence", "runtime_integrity"))
        task = next(t for t in self.context.run["tasks"] if t["id"] == task_id)
        self.services.tasks.check_task_scope(task)
        digest = snapshot_digest({"run_id": self.context.run["id"], "update": update})
        ident = "env_" + digest
        if any(row["id"] == ident for row in self.context.run.get("environment_updates", [])):
            return None
        if len(self.context.run.get("environment_updates", [])) >= 32:
            raise HarnessError("环境更新最多 32 条；保留全部历史，不静默裁剪", stop=stops.make("invalid_input", "input_schema", data={"option": "--environment-update"}))
        return {**update, "id": ident, "sequence": len(self.context.run.get("environment_updates", [])) + 1,
                "source": source, "recorded_at": time.time(), "update_digest": digest}

    def record_environment_update(self, record):
        if record is None:
            return
        artifact = self.context.directory / "environment" / (record["id"] + ".json")
        files = run_files(self.context)
        parts = ("environment", artifact.name)
        source = {"artifact": str(artifact)}
        raw = optional_bytes(files, parts, source)
        if raw is not None:
            # Recover artifact-before-ledger interruption without replacing evidence.
            try:
                existing = json.loads(raw)
            except (ValueError, UnicodeError) as error:
                raise HarnessError("未登记环境更新产物损坏；保留证据") from error
            if not isinstance(existing, dict) or not same_json(
                    {k: v for k, v in existing.items() if k != "recorded_at"},
                    {k: v for k, v in record.items() if k != "recorded_at"}):
                raise EvidenceError("未登记环境更新产物冲突；保留证据",
                                    stop=stops.make("evidence", "runtime_integrity", source=source))
            record = existing
        else:
            write_json(artifact, record)
            raw = files.read(parts, limit=None).evidence(source)
        row = {key: record[key] for key in ("id", "sequence", "task_id", "blocker_dispatch_id", "update_digest")}
        row.update(artifact=str(artifact), artifact_digest=hashlib.sha256(raw).hexdigest())
        # Audit before use. A crash can repeat the event with the same stable ID;
        # only the single ledger entry authorizes injection into model context.
        self.context.event("environment_update_recorded", **row)
        self.context.run["environment_updates"].append(row)
        self.context.save()

    def check_environment(self, task_id):
        records = [record for record in self.environment_context() if record["task_id"] == task_id]
        if not records or not records[-1]["checks"]:
            return
        record = records[-1]
        results = []
        for check in record["checks"]:
            try:
                if check["kind"] == "path":
                    path = Path(check["path"])
                    passed = {"file": path.is_file, "directory": path.is_dir, "any": path.exists}[check["path_type"]]()
                elif check["kind"] == "executable":
                    passed = shutil.which(check["name"]) is not None
                else:
                    source = available_through(check["command"], self.context.config.data)
                    if source == "builtin_git_query":
                        # Built-in read-only capability exists; nothing was executed.
                        results.append({"check": check, "passed": True, "coverage": source})
                        continue
                    passed = source is not None
                results.append({"check": check, "passed": passed})
            except OSError as error:
                results.append({"check": check, "passed": False, "error": str(error)})
        ident = len(self.context.run["environment_checks"]) + 1
        artifact = self.context.directory / "environment" / f"checks-{ident}.json"
        report = {"update_id": record["id"], "task_id": task_id, "observed_at": time.time(),
                  "results": results, "passed": all(item["passed"] for item in results),
                  "limitation": "Local observations only; no commands executed, permissions granted, or acceptance proven."}
        # Independent artifacts survive repeated failed resumes.
        files = run_files(self.context)
        while True:
            parts = ("environment", artifact.name)
            evidence_source = {"artifact": str(artifact)}
            evidence_path(files.under(*parts), evidence_source)
            outcome = files.probe(parts).or_local_io()
            if outcome.state == "absent" and outcome.step.leaf:
                break
            if outcome.state != "present":
                outcome.evidence(evidence_source)
            ident += 1
            artifact = artifact.with_name(f"checks-{ident}.json")
        write_json(artifact, report)
        raw = files.read(parts, limit=None).evidence(evidence_source)
        self.context.run["environment_checks"].append({"update_id": record["id"], "task_id": task_id,
            "passed": report["passed"], "artifact": str(artifact),
            "artifact_digest": hashlib.sha256(raw).hexdigest()})
        self.context.save()
        self.context.event("environment_checked", task_id=task_id, passed=report["passed"], artifact=str(artifact))
        if not report["passed"]:
            raise HarnessError(f"环境前置检查未通过；未派发本次 worker、未消耗本次 worker 尝试；"
                               f"已发生的指挥调用仍计入派发预算。检查日志：{artifact}", stop=stops.make("environment", "checks_failed", source={"task_id": task_id, "artifact": str(artifact)}))
