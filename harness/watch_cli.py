"""Compact JSONL observation using native events, independent of model execution."""
from __future__ import annotations

import json
import sys

from . import observe, rework, stops
from .util import HarnessError
from .versions import require_current_ledger
from .watch import RunWatcher, watching

STOPPED = frozenset(("completed", "abandoned", "blocked", "interrupted", "paused", "awaiting_approval"))


def watch_run(state, run_id, *, follow=False, stdout=None):
    from .cli import status_summary

    stdout = sys.stdout if stdout is None else stdout

    def watch_observer(observer):
        def snapshot_loop(watcher):
            previous = None
            while True:
                run, error = observer._read_ledger(run_id)
                if error:
                    raise HarnessError(error)
                require_current_ledger(run)
                if run.get("id") != run_id:
                    raise HarnessError("运行台账 ID 与观察目录不符")
                summary = status_summary(run)
                active = [{key: item.get(key) for key in ("id", "role", "task_id", "pgid", "process_state")}
                          for item in run.get("dispatches", [])
                          if isinstance(item, dict) and item.get("status") == "running"]
                snapshot = {"type": "snapshot", "id": run_id, "backend": watcher.backend,
                            "status": summary["status"], "current_task": summary["current_task"],
                            "accepted_tasks": summary["accepted_tasks"][:50],
                            "accepted_task_count": len(summary["accepted_tasks"]),
                            "work_attempts": summary["budgets"]["work_attempts"],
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
                # Ledger strings can hold lone surrogates; escape them as util.dump does so UTF-8 stdout can write the line.
                encoded = json.dumps(snapshot, ensure_ascii=False, sort_keys=True).encode(
                    "utf-8", errors="backslashreplace").decode("utf-8")
                if encoded != previous:
                    print(encoded, file=stdout, flush=True)
                    previous = encoded
                if not follow and summary["status"] in STOPPED:
                    return 0
                while not watcher.wait(30):
                    pass  # timeout is only an interrupt boundary; no state read

        # Register first: writes racing the initial read remain queued.
        return watching(lambda: RunWatcher(observer.reader, run_id), snapshot_loop)

    try:
        return observe.observing(state, watch_observer, required=True)
    except observe.ObserveError as error:
        stop = None
        if getattr(error, "_initial_run_missing", False):
            stop = stops.make("invalid_input", "cli_arguments", data={"option": "run_id"})
        raise HarnessError(f"无法观察运行 {run_id}：{error}", stop=stop) from error
