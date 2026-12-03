"""Resources and persistence barriers shared by named runtime services."""
from __future__ import annotations
import contextlib
import json
import stat
import sys
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from . import git, interrupts, limits
from .adapters import CLIBackend
from .budgets import work_attempts
from .memory import Memory
from .operations import first_line, warn
from .run_store import RunStore, replaced
from .state_files import LockUnavailable, StateFiles, holding
from .util import (HarnessError, append_event, confirm_dispatches_exited, ensure_dispatches_exited, group_alive,
                   one_line, validate_command_directories, write_json)


def ignored_file_order(entry):
    size = entry["bytes"]
    return (size is None, -size if size is not None else 0, entry["path"])


def ignored_file_entry_bytes(entry):
    return len(json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
               .encode("utf-8", errors="backslashreplace"))


class RunContext:
    def __init__(self, config, repo, state=None, backend=None, commander="astra", operation=None):
        self.config = config
        self.repo = git.repository(Path(repo))
        from .private_state import ensure_private_state
        self.state = ensure_private_state(self.repo, state)
        self.memory = Memory(self.state / "memory.sqlite3")
        self.backend = backend or CLIBackend(config, self.state)
        self.commander = commander
        self.operation = operation
        self.store = RunStore(self.state)
        self.saved_stop = None  # (outgoing error, exit code) for a confirmed stop in this call
        self.no_dispatch_requested = False
        self._run_lock = None
        # Optional post-commit observer; failures propagate after durable state.
        self.on_save = None

    @property
    def run(self):
        return self.store.run

    @run.setter
    def run(self, value):
        self.store.attach(value)

    @property
    def directory(self):
        return self.state / "runs" / self.run["id"]

    @property
    def worktree(self):
        return Path(self.run["worktree"])

    def limits(self):
        return limits.effective(self.run)

    def _check_snapshot_workspace(self):
        self.store.check_current()
        git.check_worktree_state(self.worktree)

    def snapshot(self):
        self._check_snapshot_workspace()
        return git.snapshot(self.worktree, binding=self.run["worktree_binding"])

    def read_worktree(self):
        self._check_snapshot_workspace()
        return git.read_worktree(self.worktree, binding=self.run["worktree_binding"])

    def ignored_inventory(self):
        """The run worktree's current ignored set for one packet: bounded, never saved.

        An unreadable listing says so with its reason; it is never an empty list.
        """
        try:
            return git.bounded_paths(git.ignored_paths(self.worktree, binding=self.run["worktree_binding"]))
        except (HarnessError, OSError) as error:
            return {"coverage": "paths_only_not_contents", "entries": None, "entry_count": None,
                    "omitted_count": None, "error": str(error)[:500]}

    def completion_ignored_files(self):
        observation = {"worktree": self.run["worktree"], "observed_at": datetime.now(timezone.utc).isoformat()}
        try:
            names = git.ignored_files(self.worktree, binding=self.run["worktree_binding"])
        except (HarnessError, OSError) as error:
            return {**observation, "status": "unavailable", "error": str(error)[:500] or type(error).__name__}

        entries = []
        for name in dict.fromkeys(names):
            size = None
            if not name.endswith("/"):
                try:
                    info = (self.worktree / name).lstat()
                    if stat.S_ISREG(info.st_mode):
                        size = info.st_size
                except OSError:
                    pass
            entries.append({"path": name, "bytes": size})

        entries.sort(key=ignored_file_order)
        retained, encoded_bytes = [], 2
        for entry in entries[:git.IGNORED_LIMIT_ENTRIES]:
            encoded_bytes += ignored_file_entry_bytes(entry) + bool(retained)
            if encoded_bytes > git.IGNORED_LIMIT_BYTES:
                break
            retained.append(entry)
        return {**observation, "status": "observed", "entries": retained,
                "entry_count": len(entries), "omitted_count": len(entries) - len(retained)}

    @property
    def run_lock_descriptor(self) -> int | None:
        """The lock file descriptor while the lifecycle callback owns it."""
        # An interrupt can skip clearing the reference, but holding still closes the lock.
        lock = self._run_lock
        return None if lock is None else lock.held_descriptor

    def run_lock(self, stop, use):
        """``use()`` with run.lock held, the run directory it lies in bound to the store first.

        Taken through ``holding``, so the lock is released however ``use`` ends, one signal included. A lock
        not taken leaves before ``use`` runs: busy with ``stop``; a run directory other than the one the store
        is bound to, told before run.lock is opened or made there, as the store's replacement stop; a link or
        non-regular file at any level, or a missing run directory, as damaged evidence; a failed open or flock
        as local I/O.
        """
        path = self.directory / "run.lock"
        entered = False

        def held(locked):
            nonlocal entered
            entered = True
            self.store.bind_directory(locked.identity)
            try:
                self._run_lock = locked
                return use()
            finally:
                self._run_lock = None
        try:
            return holding(StateFiles(self.state).lock(("runs", self.run["id"], "run.lock"), create=True,
                                                       identity=self.store.directory_identity), held)
        except LockUnavailable as error:
            if entered:  # not this lock's: one taken inside ``use``
                raise
            if error.outcome.state == "busy":
                raise HarnessError(f"已有进程持有运行锁：{path}", stop=stop) from None
            if error.outcome.state == "replaced":
                raise replaced() from None
            error.outcome.evidence({"artifact": str(path)})
            raise

    def save(self, *, terminal=False, stop=False):
        """Publish through RunStore, then notify the current observer."""
        revision = self.store.commit(terminal=terminal, stop=stop) if terminal or stop else self.store.commit()
        if revision is not RunStore.KEPT and self.on_save is not None:
            self.on_save(self.run)
        return revision

    def save_fact(self, *keys):
        """Publish verification feedback, carrying it into the stop if the save fails."""
        for key in keys:
            self.store.carry(key, self.run[key])
        try:
            self.save()
        except Exception as error:
            try:
                detail = first_line(error)
            except Exception:
                detail = type(error).__name__
            warn(f"验证反馈的提交失败（{detail}）；停止仍按原错误保存")
            return False
        return True

    @contextlib.contextmanager
    def publish(self, *, terminal=False):
        """Assign prepared values, then commit once after the last assignment."""
        interrupts.require_outside_publication("publish")
        with interrupts.publishing():
            try:
                yield
            except BaseException:
                self.store.poison()
                raise
        self.save(terminal=terminal)

    def event(self, event, *, stderr_message=None, **fields):
        interrupts.require_outside_publication("event")
        append_event(self.directory / "events.jsonl", self.run["id"], event, **fields)
        text = stderr_message if stderr_message is not None else f"{event} {one_line(fields.get('task_id', ''))}"
        print(f"[harness] {text}", file=sys.stderr, flush=True)

    def observe(self, event, **fields):
        """Append a best-effort observation that cannot change the lifecycle.

        The ledger and its event log are not written atomically: a crash can omit
        an event, and recovery neither re-emits nor repeats one.
        """
        interrupts.require_outside_publication("observe")
        try:
            self.event(event, **fields)
        except Exception:
            pass

    def checkpoint(self):
        interrupts.require_outside_publication("checkpoint")
        # Model-independent handoff. Full logs remain separate and are never recycled as conversation.
        handoff = {"goal": self.run["goal"], "branch": self.run["branch"], "status": self.run["status"],
                   "accepted": self.run["accepted"], "pending": [t for t in self.run["tasks"] if t["id"] not in self.run["accepted"]],
                   "feedback": self.run.get("feedback"), "expected_head": self.run["expected_head"],
                   "original_tasks": self.run["original_tasks"], "base_commit": self.run["base_commit"],
                   "attempts": deepcopy(self.run["attempts"]),
                   "work_attempts": work_attempts(self.run),
                   "final_history": self.run["final_history"], "plan_revision": len(self.run["plan_history"]),
                   "environment_updates": deepcopy(self.run.get("environment_updates", [])),
                   "environment_checks": deepcopy(self.run.get("environment_checks", [])),
                   "decision_requests": deepcopy(self.run.get("decision_requests", [])),
                   "operator_decisions": deepcopy(self.run.get("operator_decisions", [])),
                   "task_checkpoints": deepcopy(self.run.get("task_checkpoints", [])),
                   "next": "Resume the harness run; every dispatch creates a fresh agent process."}
        if "result" in self.run:
            handoff["result"] = self.run["result"]
        # handoff.json is the only handoff artifact.
        write_json(self.directory / "handoff.json", handoff)

    def ensure_exited(self, *, commit=True):
        interrupts.check_wait("ensure_exited")
        validate_command_directories(self.run["dispatches"], self.directory)
        try:
            exited = ensure_dispatches_exited(self.run["dispatches"], state=self.state, directory=self.directory,
                                             observe=group_alive)
        except HarnessError as error:
            stop = error.stop
            if isinstance(stop, dict) and stop.get("kind") == "process_unconfirmed":
                # The exits listed depend on whether a returned result waits unsealed.
                from .worker_receipts import returned_unsealed
                stop["data"]["returned_unsealed"] = returned_unsealed(
                    self.run, self.directory, stop["source"].get("dispatch_id"))
            raise
        save = commit and exited and self.store.matches_commit()
        for entry in exited:
            entry["exit_confirmed"] = True
        if save:
            self.save()

    def confirm_exited(self, identifiers):
        """Record an operator's explicit assertion; never signal an unowned group."""
        validate_command_directories(self.run["dispatches"], self.directory)
        confirm_dispatches_exited(self.run["dispatches"], identifiers, state=self.state,
                                  audit=self.event, save=self.save, observe=group_alive)
