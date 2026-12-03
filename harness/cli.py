from __future__ import annotations

import argparse
import copy
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import suppress
from pathlib import Path

from . import config as layers, dashboard, git, interrupts, observe, quota_wait, rework, stops, task_constraints
from . import finding_waivers
from .adapters import DemoBackend
from .budgets import status_budgets
from .cleanup import blocked, cleanup_run
from .config import Config
from .memory import Memory, MemoryRecordError, _cli_input_option, bind_source_files
from .operations import (RUN_ID, OperationRecord, config_identity, digest_assets, first_line, harness_identity,
                         shared_paths, warn)
from .runtime import Runtime
from .shared import mcp_configs, toml_value
from .state_files import StateFiles
from .util import HarnessError, display_text, dump, escape_json_controls, one_line, read_json, write_json
from .versions import missing_ledger, parse_current_ledger, precheck_run, require_current_ledger, unsupported_ledger


def project_report(config, location):
    """The project file at its fixed place, checked over this loaded operator configuration only to report on it.

    It is read once, so the digest and the error describe the same bytes; the operator file is not read again.
    It is never doctor's configuration and never fails doctor; None outside a Git repository.
    """
    try:
        repo = git.repository(location)
    except HarnessError:
        return None
    path = repo / ".harness" / "project.toml"
    report = {"path": str(path), "exists": True, "sha256": None, "error": None}
    try:
        raw, report["sha256"] = layers.read_layer(path)
    except FileNotFoundError:   # as run treats it: a dangling link there is a missing file
        report["exists"] = False
        return report
    except OSError as error:
        report["error"] = first_line(error)
        return report
    try:
        Config.effective(config.data, layers.parse_layer(raw, path, layers.PROJECT_LABEL, layers.PROJECT_SECTIONS))
    except HarnessError as error:   # every refusal of the content, nesting included; anything else is a programming error
        report["error"] = first_line(error)
    return report


def doctor(config, location):
    result = {"python": sys.version.split()[0], "models": config.data["roles"], "checks": {}}
    for cli in sorted({config.data["roles"][name]["cli"] for name in ("commander", "worker", "reviewer", "fable")}):
        if not shutil.which(cli):
            result["checks"][cli] = {"installed": False}
            continue
        version = subprocess.run([cli, "--version"], capture_output=True, text=True, timeout=15)
        auth = subprocess.run([cli, "login", "status"] if cli == "codex" else [cli, "auth", "status"],
                              capture_output=True, text=True, timeout=15)
        result["checks"][cli] = {"installed": True, "version": version.stdout.strip(), "logged_in": auth.returncode == 0}
    if shutil.which("orca"):
        result["orca"] = subprocess.run(["orca", "--version"], capture_output=True, text=True, timeout=15).stdout.strip()
    # Echo what this process actually loaded so a wrong package, revision or
    # configuration copy is visible before any run.
    result["harness"] = harness_identity()
    result["config"] = config_identity(config)
    result["project"] = project_report(config, location)
    result["asset_digest"], asset_error = digest_assets(config)
    if asset_error is not None:
        result["asset_error"] = asset_error
    result["shared"] = shared_paths(config)
    result["note"] = "登录检查不代表指定模型有权限；实际运行不会自动换模型。"
    print(dump(result))
    return 0 if all(c.get("logged_in") for c in result["checks"].values()) else 1


def demo(config, live=False, commander="astra"):
    root = Path(tempfile.mkdtemp(prefix="personal-harness-smoke-" if live else "personal-harness-demo-"))
    (root / ".gitignore").write_text(".harness/\n__pycache__/\n", encoding="utf-8")
    (root / "test_hello.py").write_text('import unittest\nfrom hello import greet\n\nclass TestGreet(unittest.TestCase):\n    def test_greet(self):\n        self.assertEqual(greet("Ada"), "Hello, Ada!")\n', encoding="utf-8")
    git.git(root, "init", "--template=", "-b", "main", effect=git.CHECKOUT, isolated_config=True)
    git.git(root, "add", ".", effect=git.INDEX)
    git.git(root, "commit", "-m", "Demo fixture", effect=git.INDEX_REFS)
    config = copy.deepcopy(config)
    config.data["verification"]["commands"] = [{"cwd": ".", "argv": [sys.executable, "-m", "unittest", "-v"]}]
    config.data["runtime"]["agent_timeout_seconds"] = 180 if live else 1200
    config.data["runtime"]["max_attempts"] = 1 if live else 3
    print(f"[harness] {'LIVE SMOKE' if live else 'OFFLINE DEMO'} repo={one_line(root)}", file=sys.stderr, flush=True)
    result = Runtime(config, root, backend=None if live else DemoBackend(), commander=commander).start(
        "Implement greet(name) in hello.py, returning 'Hello, {name}!'. Keep the existing test unchanged.")
    output = {"simulation": not live, "models_called": live, "verification": "real unittest + git", "repo": str(root),
              "run": result["id"], "branch": result["branch"], "status": result["status"]}
    if "result" in result:
        output["result"] = result["result"]
    print(dump(output))


def main(argv=None):
    if interrupts.active():
        return _main(argv)

    def interrupted(signum, frame):
        raise KeyboardInterrupt()

    previous = {}
    try:
        for name in ("SIGTERM", "SIGHUP"):
            if signum := getattr(signal, name, None):
                previous[signum] = signal.signal(signum, interrupted)
        return _main(argv)
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def observed_completion_result(run):
    """Project the saved completion identity only when its ledger fields agree."""
    if run.get("status") != "completed" or not isinstance(run.get("expected_head"), str):
        return None
    snapshot = run.get("config_snapshot")
    verification = snapshot.get("verification") if isinstance(snapshot, dict) else None
    if not isinstance(verification, dict) or type(verification.get("fresh_checkout")) is not bool:
        return None
    from .finalization import observed_rereview_origins, validate_final_records, validate_result

    try:
        validate_final_records(run.get("final_history"))
        observed_rereview_origins(run)
        if not finding_waivers.completion_waivers_provable(run):
            return None
        validate_result(run)
    except HarnessError:
        return None
    return run["result"]


def status_summary(run, *, integrity_stop=None):
    if not isinstance(run.get("accepted", {}), dict):
        raise HarnessError("运行台账 accepted 字段无效；使用 status --full 查看原始内容",
                           stop=integrity_stop)
    result = {key: run.get(key) for key in ("id", "status", "goal", "branch", "worktree", "current_task")}
    completion = observed_completion_result(run)
    if completion is not None:
        result["result"] = completion
    result["accepted_tasks"] = list(run.get("accepted", {}))
    result["budgets"] = status_budgets(run)
    result["rework"] = rework.status_view(run)
    from .diagnostics import budget_explanation, ledger_stage, remaining_model_calls
    result["ledger_stage"] = ledger_stage(run)
    result["budget_explanation"] = budget_explanation(run)
    remaining = remaining_model_calls(run)
    if remaining is not None:
        result["remaining_model_calls"] = remaining
    dispatches = run.get("dispatches", [])
    dispatches = [entry for entry in dispatches if isinstance(entry, dict)] if isinstance(dispatches, list) else []
    outcomes = dict.fromkeys(("completed", "task_blocked", "environment_blocked", "operator_blocked",
                              "continuation_blocked", "invalid_output", "runtime_failed", "unknown"), 0)
    for entry in dispatches:
        if entry.get("role") == "worker":
            outcome = entry.get("worker_outcome")
            key = outcome if isinstance(outcome, str) and outcome in outcomes else (
                "invalid_output" if entry.get("status") == "invalid" else
                "runtime_failed" if entry.get("status") == "failed" else "unknown")
            outcomes[key] += 1
    result["worker_outcomes"] = outcomes
    # Read-only bindings for the explicit recovery input; this projection does
    # not assert evidence integrity or substitute for resume's source checks.
    continuation_history = run.get("continuation_history", [])
    pending = run.get("pending_continuation")
    if isinstance(continuation_history, list) and pending is not None:
        source = next((row for row in continuation_history if isinstance(row, dict) and row.get("id") == pending), None)
        if source and isinstance(source.get("source"), dict):
            result["continuation"] = {
                "request_id": source["id"], "task_id": source.get("task_id"),
                "source_dispatch_id": source["source"].get("dispatch_id"),
                "source_snapshot_digest": source.get("snapshot_digest"),
                "request": source.get("request"), "state": "awaiting_requirements"}
    directive = run.get("pending_directive")
    if isinstance(directive, dict) and directive.get("continuation_rejection_id"):
        result["continuation"] = {"state": "revision_pending", "task_id": run.get("current_task"),
                                  "rejection_id": directive["continuation_rejection_id"]}
    # Each unaccepted task's last record as saved; status runs no load checks, so rows are only type-guarded.
    rows = run.get("task_constraints", [])
    latest = {row["task_id"]: row for row in (rows if isinstance(rows, list) else [])
              if isinstance(row, dict) and isinstance(row.get("task_id"), str)}
    # A null summary withdraws; a last row with any other mistyped field is damaged and omitted.
    constraints = {tid: {key: row[key] for key in ("id", "sequence", "summary")} for tid, row in latest.items()
                   if tid not in run.get("accepted", {}) and type(row.get("id")) is str
                   and type(row.get("sequence")) is int and type(row.get("summary")) is str}
    if constraints:
        result["task_constraints"] = constraints
    result["finding_waivers"] = finding_waivers.status_view(run)
    command_report = run.get("command_requirements", {})
    if not isinstance(command_report, dict) or not isinstance(command_report.get("missing", {}), dict):
        raise HarnessError("运行台账 command_requirements 诊断无效；使用 status --full 查看原始内容")
    missing = {tid: argv for tid, argv in command_report.get("missing", {}).items()
               if tid not in run.get("accepted", {})}
    if missing:
        result["missing_command_requirements"] = missing
    feedback = run.get("feedback")
    if isinstance(feedback, dict):
        worker = feedback.get("worker")
        if isinstance(worker, dict) and worker.get("status") == "blocked" and worker.get("blocker_kind") == "environment":
            artifact = feedback.get("worker_artifact")
            artifact = artifact if isinstance(artifact, str) else None
            source_id = Path(artifact).parent.name if artifact else None
            task_id = feedback.get("task_id")
            source_index = next((i for i, entry in enumerate(dispatches)
                                 if source_id is not None and entry.get("id") == source_id
                                 and entry.get("role") == "worker"
                                 and entry.get("task_id", task_id) == task_id), None)
            stale = (not isinstance(task_id, str) or task_id != run.get("current_task")
                     or task_id in run.get("accepted", {}) or source_index is None
                     or any(entry.get("role") in ("commander", "worker", "reviewer") and entry.get("invoked") is not False
                            for entry in dispatches[source_index + 1:]))
            blockers = worker.get("blockers")
            summary = {"task_id": task_id if isinstance(task_id, str) else None,
                       "dispatch_id": source_id, "source_artifact": artifact,
                       "source_digest": feedback.get("worker_artifact_digest") if isinstance(feedback.get("worker_artifact_digest"), str) else None,
                       "blockers": [value for value in blockers if isinstance(value, str)] if isinstance(blockers, list) else [],
                       "stale": stale}
            attempt = feedback.get("attempt")
            if type(attempt) is int and attempt > 0:
                summary["attempt"] = attempt
            updates = run.get("environment_updates", [])
            updates = [entry for entry in updates if isinstance(entry, dict) and entry.get("task_id") == task_id
                       and entry.get("blocker_dispatch_id") == source_id] if isinstance(updates, list) else []
            if updates:
                latest = updates[-1]
                if isinstance(latest.get("id"), str):
                    summary["latest_update_id"] = latest["id"]
                if isinstance(latest.get("sequence"), int) and not isinstance(latest["sequence"], bool):
                    summary["latest_update_version"] = latest["sequence"]
            result["last_environment_blocker"] = summary
    stop = stops.project_ledger(run)
    if stop is not None:
        result["stop"] = stop
    waiting = quota_wait.project(run)   # an observation: it does not prove the process is alive
    if waiting is not None:
        result["quota_wait"] = waiting
    declared = run.get("scope")
    if isinstance(declared, list):
        # Read-only projections: they authorize nothing and take no part in recovery.
        result["scope"] = {"entries": list(declared), "declared": bool(declared)}
        if not declared:
            result["scope"]["note"] = "未声明：首版计划不受边界约束，修订只能复用已发布计划的模式"
    responses = run.get("operator_decisions", [])
    requests = run.get("decision_requests", [])
    if not isinstance(responses, list) or not isinstance(requests, list):
        raise HarnessError("操作者决策台账格式无效")
    latest = {r.get("request_id"): r for r in responses if isinstance(r, dict)}
    pending = []
    for request in requests:
        if not isinstance(request, dict):
            raise HarnessError("操作者决策请求格式无效")
        response = latest.get(request.get("id"))
        if request.get("task_id") in run.get("accepted", {}) or (response and response.get("decision") == "continue"):
            continue
        pending.append({key: request.get(key) for key in ("id", "task_id", "kind", "question", "artifact", "artifact_digest")})
    if pending:
        result["pending_decisions"] = pending
    return result


def show_status(args, repo):
    if args.run_id and (not args.run_id.startswith("run_") or not args.run_id[4:].isalnum()):
        raise HarnessError("无效 run ID", stop=stops.make("invalid_input", "cli_arguments", data={"option": "run_id"}))
    state = repo / ".harness"
    # One binding per call: the location line names the directory every read below goes through,
    # so a `.harness` repointed meanwhile cannot put another directory's ledger under it.
    def show(observer):
        print("harness: " + observe.location_text(observer.observed, opened=observer.reader.opened),
              file=sys.stderr, flush=True)
        if args.run_id:
            path = state / "runs" / args.run_id / "state.json"
            try:
                raw = observer.reader.read(["runs", args.run_id, "state.json"], limit=None)["data"]
            except observe.NotFound as error:
                raise missing_ledger(path) from error
            except observe.PathRefused as error:
                raise HarnessError(f"无法读取运行台账 {path}：{error}", stop=stops.make(
                    "runtime_failure", "io", data={"error_type": observe.error_type(error, ledger=True)})) from error
            try:
                ledger = parse_current_ledger(raw)
            except json.JSONDecodeError as error:
                raise HarnessError(str(error), stop=stops.make("evidence", "load_integrity")) from error
            if args.full:
                print(dump(ledger))
                return
            summary = observer.run_summary(ledger, args.run_id, integrity_stop=stops.make("evidence", "load_integrity"))
            # Read after the ledger's version gate; saved samples only, never a CLI.
            summary["quota"] = observer.quota_block(args.run_id)
            print(dump(summary))
            return
        # The read-only observation layer owns the list; stdout fields are unchanged.
        try:
            return observer.list_runs()
        except observe.ObserveError as error:
            failure = observe.error_type(error)
            hint = ("；列表需要运行目录的读权限；按 ID 查看（status RUN）对此目录只需搜索权限"
                    if failure == "PermissionError" else "")
            raise HarnessError(f"无法读取运行目录 {state / 'runs'}：{error}{hint}", stop=stops.make(
                "runtime_failure", "io", data={"error_type": failure})) from error
    listing = observe.observing(state, show, checkout=repo)
    if args.run_id:
        return
    for item in listing["unsupported"]:
        print(f"harness: 运行目录 {one_line(state / item['path'])}：{one_line(item['reason'])}", file=sys.stderr)
    for item in listing["skipped"]:
        print(f"harness: 跳过无法读取的运行台账 {one_line(state / item['path'])}：{one_line(item['reason'])}",
              file=sys.stderr)
    for path in listing["incomplete"]:
        print(f"harness: 运行台账字段不完整 {one_line(state / path)}", file=sys.stderr)
    print(dump([{key: item[key] for key in ("id", "status", "goal", "branch")} for item in listing["runs"]]))


def manage_memory(args, repo, state):
    try:
        return _manage_memory(args, repo, state)
    except HarnessError as error:
        option = _cli_input_option(error)
        if option is not None and error.stop is None:
            error.stop = stops.make("invalid_input", "cli_arguments", data={"option": option})
        raise


def _manage_memory(args, repo, state):
    path = state / "memory.sqlite3"
    adding = args.memory_command == "add"
    if args.memory_command == "search":
        Memory.validate_search(args.query, key=getattr(args, "key", None), level=args.level)
    if adding:
        try:
            Memory.validate_record(args.key, args.title, args.text, args.text, args.source, args.ttl_days)
        except MemoryRecordError as error:
            option = {"key": "--key", "abstract": "--title", "overview": "--text", "detail": "--text",
                      "source": "--source", "ttl_days": "--ttl-days"}[error.field]
            raise HarnessError(f"记忆参数 {option} 无效：{error}",
                               stop=stops.make("invalid_input", "cli_arguments", data={"option": option})) from error
        run_id = getattr(args, "run", None)
        if run_id is not None:
            try:
                ledger = precheck_run(state, run_id)
            except HarnessError as error:
                if error.stop and error.stop["data"] == {"option": "run_id"}:
                    error.stop["data"]["option"] = "--run"
                raise
            try:
                source_status = Memory.source_status(ledger, run_id, repo=repo)
            except ValueError:
                source_status = "invalid"
            if source_status == "invalid":
                raise HarnessError("记忆来源运行无效或不属于当前项目",
                                   stop=stops.make("invalid_input", "cli_arguments", data={"option": "--run"}))
        source_binding = bind_source_files(repo, getattr(args, "source_file", []), cli_option="--source-file")
        git.ignore_state(repo)
    memory = Memory(path, repo=repo, read_only=not adding)
    if not adding and not memory.database_exists():
        if args.memory_command == "read":
            raise HarnessError(f"没有此记忆：{args.id}",
                               stop=stops.make("invalid_input", "cli_arguments", data={"option": "id"}))
        print(dump([]))
        return
    if adding:
        print(memory.remember(key=args.key, abstract=args.title, overview=args.text, detail=args.text,
                              source=args.source, ttl_days=args.ttl_days,
                              provenance={"scope": "run" if run_id else "project",
                                          "reference_only": True, **({"run_id": run_id} if run_id else {}),
                                          **source_binding}))
    elif args.memory_command == "search":
        print(dump(memory.search(args.query, key=args.key, level=args.level, run_id=args.run)))
    elif args.memory_command == "history":
        print(dump(memory.history(args.key)))
    elif args.memory_command == "read":
        print(dump(memory.read(args.id)))
    else:
        print(dump(memory.export()))


def exit_status(error):
    """The exit code for an exception: SystemExit keeps its code; every other one comes from its stop."""
    if isinstance(error, SystemExit):
        return error.code if isinstance(error.code, int) else (0 if error.code is None else 1)
    return stops.exit_code(error)


def reported(error):
    """Exceptions the CLI reports as a stop; anything else propagates as a programming error."""
    if isinstance(error, (sqlite3.ProgrammingError, sqlite3.InterfaceError)):
        return False
    return isinstance(error, (HarnessError, OSError, ValueError, subprocess.TimeoutExpired, sqlite3.Error,
                              KeyboardInterrupt))


def stop_notice(value, run_id, operation_id):
    """The machine-readable stderr line; the same projection as status and the operation record."""
    body = {"event": "stop", "run_id": run_id, "operation_id": operation_id,
            "stop": {key: item for key, item in value.items() if key != "detail"}}
    try:
        print("[harness-json] " + json.dumps(body, ensure_ascii=True, separators=(",", ":")),
              file=sys.stderr, flush=True)
    except Exception:
        pass  # Observation output never changes the exit status or the operation record.


def cause_lines(error, shown):
    """Render a bounded exception chain, skipping text already shown on stderr."""
    lines, shown_causes = [], []
    seen = {id(error)}
    while True:
        cause = error.__cause__
        label = "原因"
        if cause is None and not error.__suppress_context__:
            cause = error.__context__
            label = "处理时另有"
        if cause is None or id(cause) in seen:
            break
        if len(seen) == 8 or len(lines) == 3:
            lines.append("  （更深的原因未显示）")
            break
        error = cause
        seen.add(id(error))
        try:
            message = str(error)[:2000]
        except Exception:
            message = "<无法显示>"
        text = one_line(message)
        if text and (text in shown or any(text in previous for previous in shown_causes)):
            continue
        heading = f"  {label}：{one_line(type(error).__name__)}"
        prefix = f"{heading}: " if text else heading
        line = prefix + text
        body_end = len(line)
        if body_end > 500:
            body_end = 499
            line = line[:body_end] + "…"
        visible = line[len(prefix):]
        # A clipping marker alone does not count as source text.
        if body_end > len(prefix) and (
            visible in shown or any(visible in previous for previous in shown_causes)
        ):
            continue
        lines.append(line)
        shown_causes.append(visible)
    return lines


def report_stop(error, run_id=None, operation_id=None, value=None):
    """Report the diagnostic and its causes, then emit and return the stop projection."""
    value = value if value is not None else stops.project(stops.of(error), run_id)

    shown = ""
    try:
        if isinstance(error, KeyboardInterrupt):
            text = "已中断；运行状态和 worktree 已保留"
        elif isinstance(error, sqlite3.Error):
            text = f"SQLite 记忆数据库错误：{error}"
        else:
            text = str(error)
        text += stops.limit_diagnostic(value, run_id)
        rendered = display_text(text)
        print("harness: " + rendered, file=sys.stderr, flush=True)
        shown = rendered
    except Exception:
        pass

    try:
        lines = cause_lines(error, shown)
    except Exception:
        lines = ["  （原因链无法显示）"]
    try:
        for line in lines:
            line += "\n"
            written = sys.stderr.write(line)
            if written is not None and written < len(line):
                raise OSError("short stderr write")
            sys.stderr.flush()
    except Exception:
        # A failed write or flush may leave a cause prefix in front of the notice.
        with suppress(Exception):
            sys.stderr.write("\n")
            sys.stderr.flush()
    stop_notice(value, run_id, operation_id)
    return value


def operation_arguments(args):
    """Invocation arguments for the record: file options are recorded as path text only."""
    if args.command == "run":
        return {"goal": args.goal, "plan": str(args.plan) if args.plan is not None else None,
                "commander": args.commander, "pause_after_plan": args.pause_after_plan, "step": args.step,
                "scope": list(args.scope or ())}
    return {"run_id": args.run_id, "approve_plan": args.approve_plan, "step": args.step,
            "no_dispatch": args.no_dispatch, "reverify": args.reverify,
            "confirm_exited": list(args.confirm_exited or ()),
            "environment_update": str(args.environment_update) if args.environment_update is not None else None,
            "operator_decision": [str(path) for path in args.operator_decision or ()],
            "reject_request": str(args.reject_request) if getattr(args, "reject_request", None) is not None else None,
            "accept_review": getattr(args, "accept_review", None),
            "scope": list(args.scope or ()), "limit": list(args.limit or ())}


def resume_options(args):
    options = {}
    if args.confirm_exited:
        options["confirm_exited"] = args.confirm_exited
    if args.environment_update is not None:
        options["environment_update"] = args.environment_update
    if args.operator_decision is not None:
        options["operator_decision"] = (args.operator_decision[0] if len(args.operator_decision) == 1
                                        else args.operator_decision)
    if args.scope:
        options["scope"] = args.scope
    if args.limit:
        options["limit"] = args.limit
    if args.no_dispatch:
        options["no_dispatch"] = True
    if getattr(args, "reject_request", None) is not None:
        options["reject_request"] = args.reject_request
    if getattr(args, "accept_review", None) is not None:
        options["accept_review"] = args.accept_review
    return options


def file_inputs_present(args):
    if args.command == "run":
        return args.plan is not None
    return (args.environment_update is not None or bool(args.operator_decision)
            or getattr(args, "reject_request", None) is not None)


def persisted_run_id(args, engine, state):
    """Link only a run whose ledger file exists; never guess from directory listings."""
    if args.command == "run":
        run = getattr(engine, "run", None)
        ident = run.get("id") if isinstance(run, dict) else None
    else:
        ident = args.run_id
    if isinstance(ident, str) and RUN_ID.fullmatch(ident):
        if StateFiles(state).probe(("runs", ident, "state.json")).state == "present":
            return ident
    return None


def observe_command_result(observe_result, *, saved_run_id=None):
    """Protect projection and delivery after the command has chosen its result."""
    try:
        observe_result()
    except (HarnessError, OSError, ValueError, KeyboardInterrupt) as error:
        with suppress(KeyboardInterrupt):
            outcome = (f"终态已保存，用 status {saved_run_id} 查看" if saved_run_id is not None
                       else "按原命令结果退出")
            warn(f"结果输出失败（{first_line(error)}）；{outcome}")
        return error
    return None


def print_saved_result(result):
    """Flush stdout while the caller can still handle an observation failure."""
    stream = sys.stdout
    if stream is None:
        raise OSError("stdout is unavailable")
    payload = dump(result)
    try:
        print(payload, file=stream)
        stream.flush()
    except (OSError, ValueError, KeyboardInterrupt) as error:
        # Encoding fails before writing bytes. A write or flush failure can leave buffered output behind.
        if not isinstance(error, UnicodeEncodeError):
            with suppress(AttributeError, OSError, ValueError, KeyboardInterrupt):
                target = stream.fileno()
                replacement = os.open(os.devnull, os.O_WRONLY)
                # open may already have installed /dev/null as stdout if its fd was closed.
                if replacement != target:
                    try:
                        os.dup2(replacement, target)
                    finally:
                        os.close(replacement)
        raise


def finish_saved_operation(operation, run, keys, *, code=0, error=None):
    """Observe the confirmed outcome, then finish the operation with that outcome."""
    run_id = run["id"]
    status = run["status"]
    value = None

    def project_stop():
        nonlocal value
        value = stops.project_ledger(run)

    def observe_result():
        project_stop()
        if error is None:
            output = {key: run[key] for key in keys}
            output["operation_id"] = operation.id
            if "result" in run:
                output["result"] = run["result"]
                output["finding_waivers"] = finding_waivers.status_view(run)
            print_saved_result(output)
            if value is not None:
                stop_notice(value, run_id, operation.id)
        elif reported(error):
            report_stop(error, run_id, operation.id, value)

    output_error = observe_command_result(observe_result, saved_run_id=run_id)
    if output_error is not None and value is None and status in stops.STOP_STATUSES:
        # Recover record metadata after an interrupted projection without replaying any output.
        observe_command_result(project_stop, saved_run_id=run_id)
    operation.finish(exit_status=code, result_status=status if error is None else None,
                     error=output_error if output_error is not None else error, stop=value, run_id=run_id)
    return code


@interrupts.installed()
def operate(args, config, repo, state):
    """Run or resume under an exclusive operation record; the record never alters the exit code."""
    if args.command == "run":
        print(f"[harness] config={one_line(config.path)}", file=sys.stderr)
        print(f"[harness] project={one_line(config.project_path)}", file=sys.stderr)
        verification = escape_json_controls(dump(config.data["verification"]["commands"]))
        print(f"[harness] verification={verification}", file=sys.stderr)
    operation = OperationRecord.create(state, kind=args.command, arguments=operation_arguments(args),
                                       config=config, repo=repo, operation_id=args.operation_id,
                                       file_inputs=file_inputs_present(args))
    engine = None
    # The engine either returns a result or reports an error, which may already be saved.
    try:
        print(f"[harness] operation_id={one_line(operation.id)} record={one_line(operation.path)}", file=sys.stderr)
        if args.command == "run":
            engine = Runtime(config, repo, commander=args.commander, operation=operation)
            try:
                supplied = read_json(args.plan) if args.plan else None
            except (OSError, ValueError) as error:
                raise HarnessError(f"计划文件无法读取或不是有效 JSON：{error}",
                                   stop=stops.make("invalid_input", "input_schema", data={"option": "--plan"})) from error
            keys = ("id", "status", "branch", "worktree", "accepted")
            result = engine.start(args.goal, supplied, scope=args.scope or (),
                                  pause_after_plan=args.pause_after_plan, step=args.step)
        else:
            engine = Runtime(config, repo, operation=operation)
            keys = ("id", "status", "branch", "worktree")
            result = engine.resume(args.run_id, approve_plan=args.approve_plan, step=args.step,
                                   reverify=args.reverify, **resume_options(args))
    except BaseException as error:
        saved = engine.context.saved_stop if engine is not None else None
        if saved is not None and saved[0] is error:
            code = exit_status(error) if isinstance(error, SystemExit) else saved[1]
            finish_saved_operation(operation, engine.run, keys, code=code, error=error)
            if not reported(error):
                raise
            return code

        code = exit_status(error)
        run_id = operation.run_id
        value = None

        def observe_failure():
            nonlocal run_id, value
            if run_id is None:
                run_id = persisted_run_id(args, engine, state)
            value = stops.project(stops.of(error), run_id)
            if reported(error):
                report_stop(error, run_id, operation.id, value)

        observe_command_result(observe_failure)
        operation.finish(exit_status=code, error=error, stop=value, run_id=run_id)
        if not reported(error):
            raise
        return code

    # A normal engine return already confirms the ledger identity.
    return finish_saved_operation(operation, result, keys)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, f"{one_line(self.prog)}: error: {one_line(message)}\n")


def _command(group, name, text):
    """A subcommand whose entry in the list and whose own help page carry the same sentence."""
    return group.add_parser(name, help=text, description=text)


def _main(argv=None):
    parser = Parser(description="Personal Harness — fresh task agents, independent review")
    parser.add_argument("--config", default=str(Path(__file__).resolve().parent.parent / "harness.toml"),
                        help="操作者配置文件（模型、预算、记忆、共用资源）；默认是源码目录下的 harness.toml。"
                             "run、resume、permission-diagnostics 另读目标仓库 Git 根目录下的 .harness/project.toml")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="目标项目的 Git 仓库；默认当前目录")
    sub = parser.add_subparsers(dest="command", required=True)
    commander = "指挥：astra 或 fable，用配置里同名角色的模型；默认 astra"
    run_id = "run ID（status 列出的 run_…）"
    _command(sub, "doctor", "检查工具和登录状态；不调用模型")
    _command(sub, "demo", "离线模拟模型，运行真实 Git 与测试流程")
    smoke = _command(sub, "smoke", "在临时仓库调用真实模型验证最小工作流，会消耗账号额度")
    smoke.add_argument("--commander", choices=["astra", "fable"], default="astra", help=commander)
    run = _command(sub, "run", "调用真实模型，在独立分支执行目标")
    run.add_argument("goal", help="要完成的目标，一段文字")
    run.add_argument("--commander", choices=["astra", "fable"], default="astra", help=commander)
    run.add_argument("--plan", type=Path, help="使用已编写的 JSON 任务计划")
    run.add_argument("--pause-after-plan", action="store_true", help="等待对首版计划的显式批准，再发布并执行")
    run.add_argument("--step", action="store_true", help="最多接受一个任务后暂停；最后一个任务仍需整体验收")
    run.add_argument("--scope", action="append", metavar="PATTERN",
                     help="声明 run 的范围边界：具体路径、字面子树 p/…/** 或 **；可重复；首版与之后的修订都受它约束")
    run.add_argument("--operation-id", metavar="ID", help="本次操作记录的 ID；默认自动生成，已存在则拒绝")
    resume = _command(sub, "resume", "从停止、中断、暂停或待批准处继续 run：保存的现场与全新 agent，不恢复供应商会话，"
                                     "不清零累计预算")
    resume.add_argument("run_id", help=run_id)
    resume.add_argument("--operation-id", metavar="ID", help="本次操作记录的 ID；默认自动生成，已存在则拒绝")
    resume.add_argument("--approve-plan", nargs="?", const="", metavar="REQUEST_ID",
                        help="批准这个请求对应的待定首版计划并继续")
    resume.add_argument("--limit", action="append", metavar="KEY=VALUE",
                        help="提高此 run 的运行期上限，指定绝对值；可重复，整批校验后保存")
    resume.add_argument("--step", action="store_true", help="最多接受一个任务后暂停")
    resume.add_argument("--no-dispatch", action="store_true",
                        help="照常预检与结算，下一步要新派发模型时暂停为 paused，不调用模型；之后用 status RUN --full 查看实际阶段")
    resume.add_argument("--reverify", action="store_true", help="仅在本次恢复首次整体验收时重验失败快照；不重抽审阅结论；已返回的指挥决定存在时拒绝")
    resume.add_argument("--confirm-exited", action="append", metavar="DISPATCH_ID",
                        help="确认指定旧 dispatch 已退出并记录证据；可重复指定")
    resume.add_argument("--environment-update", type=Path, metavar="FILE",
                        help="提供操作者环境澄清 JSON 文件；不扩展权限、文件范围或命令授权")
    resume.add_argument("--reject-request", type=Path, metavar="FILE",
                        help="拒绝已判定合格而未落地的指挥提案、当前续作请求，或审阅冲突里的批准（{request_id, reason}）；不授权命令、不重置预算")
    resume.add_argument("--accept-review", metavar="CONFLICT_ID",
                        help="接受审阅冲突停止里的合格批准（request_id）；只登记选择，其余接受门照常检查")
    resume.add_argument("--operator-decision", type=Path, action="append", metavar="FILE",
                        help="回答 status 中的操作者决策请求；可重复指定，整批校验保存后继续，不跳过验收或授予命令权限")
    resume.add_argument("--scope", action="append", metavar="PATTERN",
                        help="扩大 run 的范围边界（具体路径、字面子树 p/…/** 或 **）；可重复；持有的提案随后重放")
    status = _command(sub, "status", "列出 run，或显示一个 run 的任务、停止与额度观测；只读，不加载配置")
    status.add_argument("run_id", nargs="?", help="要查看的 run；省略时列出全部 run")
    status.add_argument("--full", action="store_true", help="输出完整运行台账")
    watch = _command(sub, "watch", "用原生文件事件观察 run，输出变化的 JSONL；不轮询台账")
    watch.add_argument("run_id", help=run_id)
    watch.add_argument("--follow", action="store_true", help="在阻塞、暂停或终态之后继续观察，直到中断")
    watch.add_argument("--state", type=Path, help="直接观察指定 .harness 目录，可用于归档后的运行证据")
    dash = _command(sub, "dashboard", "在 127.0.0.1 启动只读观察网页；不加载配置，不探测进程，不修改 run")
    dashboard.add_arguments(dash)
    abandon = _command(sub, "abandon", "放弃运行并保留分支、工作树与证据；之后用 cleanup-run 清理")
    abandon.add_argument("run_id", help=run_id)
    abandon.add_argument("--confirm-exited", action="append", metavar="DISPATCH_ID",
                         help="确认指定旧 dispatch 已退出并记录证据；可重复指定")
    constrain = _command(sub, "constrain", "在停点为一个未接受的任务登记、替换或撤回操作者约束；只登记，不派发模型、"
                                           "不改变 run 的状态与预算，之后用普通 resume 继续")
    constrain.add_argument("run_id", help=run_id)
    constrain.add_argument("file", type=Path, metavar="FILE",
                           help='约束 JSON 文件 {"task_id": …, "summary": …}；summary 为该任务完整的当前约束，null 表示撤回')
    waive = _command(sub, "waive", "登记或撤回问题裁定")
    waive.add_argument("run_id", help=run_id)
    waiver_input = waive.add_mutually_exclusive_group(required=True)
    waiver_input.add_argument("file", nargs="?", type=Path, metavar="FILE", help="问题裁定 JSON 文件")
    waiver_input.add_argument("--withdraw", metavar="WAIVER_ID", help="撤回尚未被派发绑定的裁定")
    retirement = _command(sub, "cleanup-run", "预览 run 保留的全新验证检出与工作树；保留分支、台账与证据，不加载配置")
    retirement.add_argument("run_id", help=run_id)
    retirement.add_argument("--remove", action="store_true",
                            help="逐项移除通过安全检查的资源：验证检出不限 run 状态，工作树仅限终态")
    retirement.add_argument("--remove-input-copies", action="store_true", help="显式删除登记且未修改的依赖副本；保留源文件")
    retirement.add_argument("--remove-ignored", action="store_true",
                            help="任务工作树：预览，或与 --remove 同用时删除 Git 判定为忽略的文件；验证检出的忽略文件不需要此选项")
    retirement.add_argument("--confirm-exited", action="append", metavar="DISPATCH_ID",
                            help="显式确认旧派发及其命令进程已退出；可重复指定")
    prepare = _command(sub, "prepare-run", "在暂停边界按清单准备不可变依赖副本")
    prepare.add_argument("run_id", help=run_id)
    prepare.add_argument("--manifest", type=Path, required=True, help="依赖副本清单 JSON 文件（必填）")
    supervisor = _command(sub, "supervise", "启动一次 Harness run/resume 并记录真实进程退出；不自动重启")
    supervisor.add_argument("--operation-id", metavar="ID", help="交给这次 run/resume 的操作记录 ID；默认自动生成")
    supervisor.add_argument("arguments", nargs=argparse.REMAINDER,
                            help="-- 之后是要启动的 run 或 resume 命令及其参数")
    permission = _command(sub, "permission-diagnostics", "只读比较供应商拒绝证据与本地精确命令能力")
    permission.add_argument("run_id", help=run_id)
    permission.add_argument("dispatch_id", help="要比较的那次调用的 dispatch ID")
    permission.add_argument("--command-json",
                            help='要比较的完整命令 JSON 对象 {"cwd": …, "argv": […]}；出现即比较，不会执行')
    sync = _command(sub, "sync", "生成共用 MCP 的两种客户端配置，不覆盖个人配置")
    sync.add_argument("--role", choices=["commander", "worker", "reviewer"], default="worker",
                      help="按哪个角色生成配置；默认 worker")
    mem = _command(sub, "memory", "项目记忆：添加、检索、读取、查看版本与导出；记忆只作参考，不授予权限")
    msub = mem.add_subparsers(dest="memory_command", required=True)
    add = _command(msub, "add", "保存操作者事实；带 --run 时保存只用于该 run 的参考说明")
    add.add_argument("--key", required=True, help="记忆的 key，在项目内全局唯一；同一 key 再次保存是新版本（必填）")
    add.add_argument("--title", required=True, help="标题，即 L0 摘要（必填）")
    add.add_argument("--text", required=True, help="正文，同时作为 L1 摘要与 L2 详情（必填）")
    add.add_argument("--source", default="operator", help="来源的说明文字，不作核验；默认 operator")
    add.add_argument("--source-file", action="append", default=[],
                     help="绑定一个已提交且工作区原始字节与 Git 一致的仓库文件作为依据；可重复")
    add.add_argument("--ttl-days", type=float, help="有效天数（正数）；默认不过期")
    add.add_argument("--run", help="只用于这个 run 的参考说明；查询时也要带同一个 --run")
    search = _command(msub, "search", "按本地词法检索记忆，或用 --key 原样等值查询")
    search.add_argument("query", nargs="?", help="检索词；用 --key 时可省略")
    search.add_argument("--key", help="按原样 key 等值查询")
    search.add_argument("--level", type=int, choices=[0, 1, 2], default=1,
                        help="返回详略：0 只有标题，1 加摘要，2 加详情；默认 1")
    search.add_argument("--run", help="同时检索只用于这个 run 的参考说明")
    read = _command(msub, "read", "按 ID 读取一条记忆的完整内容")
    read.add_argument("id", help="记忆 ID（search 结果里的 mem_…）")
    history = _command(msub, "history", "列出一个 key 的所有版本、来源状态与替代关系，供审计")
    history.add_argument("key", help="要查看的记忆 key")
    _command(msub, "export", "以 JSON 导出全部记忆，含旧版本")
    args = parser.parse_args(argv)
    if args.command == "status" and args.full and not args.run_id:
        parser.error("status --full 需要 run_id")
    readonly = args.command in ("status", "watch", "dashboard", "permission-diagnostics") or (
        args.command == "cleanup-run" and not (args.remove or args.confirm_exited))
    scope = git.read_only()
    try:
        try:
            if args.command == "resume" and args.approve_plan is not None:
                from .run_lifecycle import validate_approval_id
                validate_approval_id(args.approve_plan)
            if readonly:
                scope.__enter__()
            if args.command in ("prepare-run", "supervise"):
                repo = git.repository(args.repo)
                if args.command == "prepare-run":
                    from .workspace_inputs import prepare_run
                    print(dump(prepare_run(repo, args.run_id, args.manifest)))
                else:
                    from .supervisor import supervise
                    arguments = args.arguments[1:] if args.arguments[:1] == ["--"] else args.arguments
                    receipt = supervise(repo, arguments, config_path=args.config, operation_id=args.operation_id)
                    print(dump(receipt), file=sys.stderr)
                    code = receipt.get("exit_code")
                    return (128 - code if code < 0 else code) if type(code) is int else 1
                return 0
            if args.command == "watch":
                from .watch_cli import watch_run
                state = args.state if args.state is not None else git.repository(args.repo) / ".harness"
                return watch_run(state, args.run_id, follow=args.follow)
            if args.command in ("status", "dashboard", "memory", "cleanup-run"):
                repo = git.repository(args.repo)
                state = repo / ".harness"
                if args.command == "status":
                    show_status(args, repo)
                elif args.command == "dashboard":
                    # Serves until SIGINT/SIGTERM (main() maps them to KeyboardInterrupt,
                    # which serve() absorbs) and then returns 0; stdout is only the URL.
                    try:
                        return dashboard.serve(state, args.port, checkout=repo)
                    except HarnessError as error:
                        cause = error.__cause__
                        if getattr(error, "_dashboard_invalid_port", False):
                            error.stop = stops.make("invalid_input", "cli_arguments", data={"option": "--port"})
                        elif isinstance(cause, observe.ObserveError):
                            error.stop = stops.make("runtime_failure", "io",
                                                    data={"error_type": observe.error_type(cause)})
                        raise
                elif args.command == "cleanup-run":
                    result = cleanup_run(repo, args.run_id, remove=args.remove,
                                         remove_input_copies=args.remove_input_copies,
                                         remove_ignored=args.remove_ignored,
                                         confirm_exited=args.confirm_exited or ())
                    print(dump(result))
                    return 1 if blocked(result) else 0
                else:
                    manage_memory(args, repo, state)
                return 0
            # Only these commands act on the target repository's verification and permissions;
            # its project file has one fixed place: no upward search, no fallback, no option.
            repo = git.repository(args.repo) if args.command in ("run", "resume", "permission-diagnostics") else None
            project = repo / ".harness" / "project.toml" if repo is not None else None
            # Loading writes nothing, so every refusal below comes before the operation record and private state.
            try:
                config = Config.load(args.config, project)
            except layers.MissingLayer as e:
                if e.file == "project":
                    raise HarnessError(f"找不到项目配置文件 {project}；请按 Harness 源码中的 examples/project.toml 在该位置创建它",
                                       stop=stops.make("invalid_input", "cli_arguments", data={"option": "--repo"})) from e
                raise HarnessError(f"找不到配置文件 {e.filename}；请通过 --config 指定配置文件，"
                                   "默认 harness.toml 和 shared 资源仅随源码仓库提供",
                                   stop=stops.make("invalid_input", "cli_arguments", data={"option": "--config"})) from e
            if args.command == "run":
                layers.require_run_commands(config)
            if args.command == "doctor":
                return doctor(config, args.repo)
            if args.command == "permission-diagnostics":
                from .permission_diagnostics import command_capability_projection, permission_diagnostics
                for option, pattern in (("run_id", RUN_ID), ("dispatch_id", r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}")):
                    if not re.fullmatch(pattern, getattr(args, option)):
                        raise HarnessError("无效 run/dispatch ID", stop=stops.make(
                            "invalid_input", "cli_arguments", data={"option": option}))
                state = repo / ".harness"

                def diagnose(observer):
                    try:
                        run, error = observer._read_ledger(args.run_id)
                    except observe.NotFound as failure:
                        raise HarnessError(str(failure), stop=stops.make(
                            "invalid_input", "cli_arguments", data={"option": "run_id"})) from failure
                    if error is None and unsupported_ledger(run) is not None:
                        require_current_ledger(run)  # the shared typed refusal (exit 2)
                    if error:
                        raise HarnessError(error, stop=stops.make("runtime_failure", "io"))
                    if run.get("id") != args.run_id:
                        raise HarnessError("运行 ID 不符", stop=stops.make(
                            "invalid_input", "cli_arguments", data={"option": "run_id"}))
                    entry = next((d for d in run.get("dispatches", []) if d.get("id") == args.dispatch_id), None)
                    if entry is None:
                        raise HarnessError("派发未登记", stop=stops.make(
                            "invalid_input", "cli_arguments", data={"option": "dispatch_id"}))
                    components = ["runs", args.run_id, "dispatches", args.dispatch_id]
                    terminal = None
                    roles = run.get("config_snapshot", {}).get("roles", {})
                    role_key = "fable" if entry.get("role") == "commander" and run.get("commander") == "fable" else entry.get("role")
                    provider = roles.get(role_key, {}).get("cli")
                    if provider == "claude":
                        # Claude's only output is its JSON terminal in process.stdout.
                        try:
                            source = observer.reader.read(components + ["process.stdout"], limit=16*1024*1024)
                            if not source["too_large"] and not source["changed_while_reading"]:
                                terminal = json.loads(source["data"])
                        except (observe.NotFound, ValueError, RecursionError):
                            pass
                    report = permission_diagnostics(config, terminal)
                    # Presence decides: an explicit null, empty string or array is refused, never "not given".
                    if args.command_json is not None:
                        with stops.classify("invalid_input", "cli_arguments", data={"option": "--command-json"}):
                            try:
                                command = json.loads(args.command_json)
                            except (ValueError, RecursionError) as failure:
                                raise HarnessError(str(failure)) from failure
                            report["local_command_capability"] = command_capability_projection(config, command)
                    report.update(run_id=args.run_id, dispatch_id=args.dispatch_id,
                                  local_config_basis="current_configuration_not_historical_provider_policy")
                    print(dump(report))
                    return 0
                try:
                    return observe.observing(state, diagnose, required=True)
                except observe.ObserveError as error:
                    raise HarnessError(str(error), stop=stops.make(
                        "runtime_failure", "io", data={"error_type": observe.error_type(error)})) from error
            if args.command in ("demo", "smoke"):
                demo(config, live=args.command == "smoke", commander=getattr(args, "commander", "astra"))
                return 0
            repo = repo if repo is not None else git.repository(args.repo)
            state = repo / ".harness"
            if args.command in ("run", "resume"):
                return operate(args, config, repo, state)
            if args.command == "abandon":
                with interrupts.installed():
                    precheck_run(state, args.run_id, load=True)
                    options = {"confirm_exited": args.confirm_exited} if args.confirm_exited else {}
                    result = Runtime(config, repo).abandon(args.run_id, **options)
                    observe_command_result(lambda: print_saved_result(status_summary(result)), saved_run_id=args.run_id)
            elif args.command == "constrain":
                with interrupts.installed():
                    # Read and checked once before Runtime, whose construction makes private state.
                    precheck_run(state, args.run_id, load=True)
                    value = task_constraints.read_input(args.file)
                    result = Runtime(config, repo).constrain(args.run_id, value)
                    observe_command_result(lambda: print_saved_result(result), saved_run_id=args.run_id)
            elif args.command == "waive":
                with interrupts.installed():
                    precheck_run(state, args.run_id, load=True)
                    if args.withdraw is None:
                        value = finding_waivers.read_input(args.file)
                        result = Runtime(config, repo).waive(args.run_id, value)
                    else:
                        result = Runtime(config, repo).withdraw_waiver(args.run_id, args.withdraw)
                    observe_command_result(lambda: print_saved_result(result), saved_run_id=args.run_id)
            elif args.command == "sync":
                claude, codex = mcp_configs(config, state, args.role)
                try:
                    codex_toml = ("mcp_servers = " + toml_value(codex) + "\n").encode("utf-8")
                except UnicodeEncodeError as error:
                    raise HarnessError("MCP 配置含无法编码为 UTF-8 的文本",
                                       stop=stops.make("invalid_input", "input_schema", data={"option": "config"})) from error
                git.ignore_state(repo)
                folder = state / "generated" / args.role
                write_json(folder / "claude.mcp.json", claude)
                (folder / "codex.mcp.toml").write_bytes(codex_toml)
                print(str(folder))
            return 0
        finally:
            if readonly:
                scope.__exit__(None, None, None)
    except (HarnessError, OSError, ValueError, subprocess.TimeoutExpired, sqlite3.Error, KeyboardInterrupt) as e:
        if not reported(e):
            raise
        value = report_stop(e, getattr(args, "run_id", None))
        if args.command == "cleanup-run" and not isinstance(e, KeyboardInterrupt):
            return 1  # cleanup-run reports per-resource results, not the run stop protocol
        return value["exit_code"]
    finally:
        # The signal may have arrived at the entry of the first close.
        if readonly:
            scope.__exit__(None, None, None)
