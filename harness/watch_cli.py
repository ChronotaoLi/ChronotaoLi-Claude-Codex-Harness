"""Compact JSONL observation using native events, independent of model execution."""
from __future__ import annotations

import json
import sys

from . import observe, rework, stops
from .util import HarnessError
from .versions import require_current_ledger
from .watch import RunWatcher, watching

STOPPED = frozenset(("completed", "abandoned", "blocked", "interrupted", "paused", "awaiting_approval"))


def _watch_budgets(block, accepted_tasks):
    if "unavailable" in block:
        return block

    def count_view(row):
        return row if "unavailable" in row else {key: row[key] for key in ("used", "limit", "remaining")}

    accepted = set(accepted_tasks)
    return {"tasks": {task_id: count_view(row) for task_id, row in block["tasks"].items()
                      if task_id not in accepted},
            "final_rejections": count_view(block["final_rejections"]),
            "agent_dispatches": count_view(block["agent_dispatches"])}


def watch_run(state, run_id, *, follow=False, stdout=None):
    stdout = sys.stdout if stdout is None else stdout

    def watch_observer(observer):
        def snapshot_loop(watcher):
            previous = None
            while True:
                try:
                    run, error = observer._read_ledger(run_id)
                except observe.ObserveError as failure:
                    stop = stops.make("runtime_failure", "io", data={
                        "error_type": observe.error_type(failure, ledger=True),
                    })
                    raise HarnessError(f"无法观察运行 {run_id}：{failure}", stop=stop) from failure
                integrity_stop = stops.make("evidence", "load_integrity")
                if error:
                    raise HarnessError(error, stop=integrity_stop)
                require_current_ledger(run)
                if run.get("id") != run_id:
                    raise HarnessError("运行台账 ID 与观察目录不符", stop=stops.make(
                        "invalid_input", "cli_arguments", data={"option": "run_id"}))
                summary = observer.run_summary(run, run_id, integrity_stop=integrity_stop, include_held=False)
                dispatches = run.get("dispatches")
                active = [{key: item.get(key) for key in ("id", "role", "task_id", "pgid", "process_state")}
                          for item in (dispatches if isinstance(dispatches, list) else [])
                          if isinstance(item, dict) and item.get("status") == "running"]
                snapshot = {"type": "snapshot", "id": run_id, "backend": watcher.backend,
                            "status": summary["status"], "current_task": summary["current_task"],
                            "accepted_tasks": summary["accepted_tasks"][:50],
                            "accepted_task_count": len(summary["accepted_tasks"]),
                            "budgets": _watch_budgets(summary["budgets"], summary["accepted_tasks"]),
                            "stop": ({key: summary["stop"][key] for key in ("kind", "reason", "title", "exit_code")}
                                     if summary.get("stop") else None),
                            "active_dispatches": active[:20],
                            "active_dispatch_count": len(active),
                            "rework": rework.watch_view(summary),
                            # A recorded quota wait (still running): when it ends and which window, not a liveness proof.
                            "quota_wait": ({key: summary["quota_wait"][key] for key in ("window", "until", "recorded_at")}
                                           if summary.get("quota_wait") else None),
                            "task_constraints": summary.get("task_constraints"),
                            "process_observation": "ledger_only"}
                for key in ("pending_plan", "scope_summary"):
                    if key in summary:
                        snapshot[key] = summary[key]
                if snapshot != previous:
                    # Keep ledger task order and escape lone surrogates for UTF-8 stdout.
                    encoded = json.dumps(snapshot, ensure_ascii=False).encode(
                        "utf-8", errors="backslashreplace").decode("utf-8")
                    print(encoded, file=stdout, flush=True)
                    previous = snapshot
                if not follow and summary["status"] in STOPPED:
                    return 0
                while not watcher.wait(30):
                    pass  # timeout is only an interrupt boundary; no state read

        # Register first: writes racing the initial read remain queued.
        return watching(lambda: RunWatcher(observer.reader, run_id), snapshot_loop)

    try:
        return observe.observing(state, watch_observer, required=True)
    except observe.ObserveError as error:
        if isinstance(error, observe.InvalidPath) or getattr(error, "_initial_run_missing", False):
            stop = stops.make("invalid_input", "cli_arguments", data={"option": "run_id"})
        else:
            # Native registration can refuse the ledger before the first snapshot reads it.
            step = error.step if isinstance(error, observe.PathRefused) else None
            ledger = step is not None and step.leaf and step.name == "state.json"
            stop = stops.make("runtime_failure", "io", data={"error_type": observe.error_type(error, ledger=ledger)})
        raise HarnessError(f"无法观察运行 {run_id}：{error}", stop=stop) from error
