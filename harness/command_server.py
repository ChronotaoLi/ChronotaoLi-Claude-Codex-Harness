"""Exact worker commands, each an argv run in its cwd, over a deliberately closed MCP interface.

Each run_command is a new execution, including repeated explicit requests. Receipts
are evidence, never a retry cache. This is capability routing, not OS isolation.
delete_path unlinks one name that, at its final check, is a tracked regular file
inside the current task scope. It shares the admission checks, lock, journal and
receipts, but starts no command process. delete_lines shares those checks and
atomically replaces the named file with a digest-verified line range removed.
Both operations check the path before changing it and observe concurrent
changes on a best-effort basis.
"""
import argparse
import hashlib
import json
import math
import os
import re
import signal
import stat
import sys
import threading
import time
import uuid
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path

from . import git, stops
from .commands import command_environment, command_id, valid_command, validate_command
from .file_tools import MAX_TEXT_BYTES
from .limits import call_limits_problem
from .state_files import SIGNALS, HeldFiles, LockUnavailable, StateFiles, holding
from .util import (DIRECTORY_FLAGS, PGID_MAX, EvidenceError, HarnessError, ProcessStartError, ProcessTimeout,
                   fold_name, group_alive, json_bytes, observed_alive, one_line, read_process_exit, run_process,
                   strict_json_loads, with_descriptors, write_json)
from .versions import missing_ledger, parse_current_ledger


# Journal identities of deletion records and their intent filenames.
# Configured commands use 64-hex IDs.
DELETE_COMMAND_ID = "delete_path"
DELETE_LINES_COMMAND_ID = "delete_lines"
DELETE_OPERATIONS = {DELETE_COMMAND_ID: "delete-intent.json", DELETE_LINES_COMMAND_ID: "delete-lines-intent.json"}
DELETE_LINES_RESULT = "delete-lines-result.tmp"
MAX_DELETE_PATH_CHARS = 4096
# Call folders are prepared here, beside commands/, and renamed into it once
# their journal is complete. Nothing enumerates this directory.
STAGING_DIRECTORY = "command-staging"
# A valid journal is under 300 bytes; a longer one is never parsed for process facts.
JOURNAL_MAX = 64 * 1024
JOURNAL_FIELDS = frozenset(("id", "command_id", "pgid", "process_state", "exit_confirmed"))
# Created with the manifest; the broker only opens it, so a refused call creates no file.
ADMISSION_LOCK = "command-admission.lock"


def _evidence_digest(files, components):
    outcome = files.digest(components)
    outcome.evidence()
    return outcome.digest


def _read_ledger(path):
    path = Path(path).absolute()
    outcome = StateFiles.nofollow_directory(path.parent).read((path.name,), limit=None)
    if outcome.state == "absent":
        raise missing_ledger(path)
    return parse_current_ledger(outcome.evidence({"artifact": str(path)}))


def _check_directory(files, name):
    outcome = files.probe((name,), expect="directory").or_local_io()
    if outcome.state == "refused":
        raise HarnessError(f"Command directory refused ({outcome.found} at {outcome.step.name}): {outcome.path}")


def _safe(path):
    path = Path(path).absolute()
    for entry in (path, *path.parents):
        try:
            info = entry.lstat()
        except FileNotFoundError:
            continue  # The name may be about to be created.
        if stat.S_ISLNK(info.st_mode):
            raise HarnessError(f"Command artifact symlink refused: {path}")
    return path


def _with_admission(job, use):
    """Run under the dispatch's existing exclusive admission lock."""
    lock = StateFiles.nofollow_directory(job).lock((ADMISSION_LOCK,), create=False)
    try:
        return holding(lock, lambda _locked: use())
    except LockUnavailable as error:
        outcome = error.outcome.or_local_io()
        if outcome.state == "busy":
            raise HarnessError(f"已有进程持有运行锁：{outcome.path}") from error
        raise HarnessError(f"Command admission lock {outcome.state}: {outcome.path} ({outcome.step.name})") from error


def _valid_delete_scope(scope):
    if (not isinstance(scope, dict) or set(scope) != {"task_id", "allowed_paths"}
            or not isinstance(scope["task_id"], str) or not scope["task_id"]
            or not isinstance(scope["allowed_paths"], list) or not scope["allowed_paths"]
            or not all(isinstance(pattern, str) for pattern in scope["allowed_paths"])):
        return False
    try:
        for pattern in scope["allowed_paths"]:
            git.validate_scope_pattern(pattern)
    except HarnessError:
        return False
    return True


def _ledger_worker_dispatch(state, dispatch_id):
    matches = [d for d in state.get("dispatches", []) if isinstance(d, dict) and d.get("id") == dispatch_id]
    if len(matches) == 1 and matches[0].get("role") == "worker" and matches[0].get("invoked") is True:
        return matches[0]


def _worker_delete_scope(state, entry):
    tasks = [t for t in state.get("tasks", []) if isinstance(t, dict) and t.get("id") == entry.get("task_id")]
    return {"task_id": tasks[0]["id"], "allowed_paths": tasks[0].get("allowed_paths")} if len(tasks) == 1 else None


def create_manifest(config, worktree, job, run_path=None, *, parent_deadline=None, delete_scope=None):
    """Write the per-dispatch closed command manifest.

    A run-bound manifest takes delete_path's task scope from the ledger's live
    worker dispatch, along with the time limits. Without a ledger (probes and
    tests) the configuration supplies the time limits and only an explicit
    ``delete_scope`` of {task_id, allowed_paths} enables the tool.
    """
    data = config.data if hasattr(config, "data") else config
    worktree, job = _safe(Path(worktree).resolve()), Path(job).absolute()
    # The ledger's version is checked before anything is created or written.
    run_path = Path(run_path).absolute() if run_path is not None else None
    state = _read_ledger(run_path) if run_path is not None else {}
    run_base = state.get("base_commit")
    if run_path is not None:
        if not isinstance(run_base, str):
            raise EvidenceError("Invalid command source run base",
                                stop=stops.make("evidence", "runtime_integrity",
                                                source={"artifact": str(run_path), "dispatch_id": job.name}))
        if delete_scope is not None:
            raise HarnessError("A run-bound worker takes its delete scope from the run ledger")
        entry = _ledger_worker_dispatch(state, job.name)
        if entry is None or (problem := call_limits_problem(entry.get("call_limits"), "claude")) is not None:
            detail = "missing invoked worker dispatch" if entry is None else problem
            raise EvidenceError(f"Invalid command source call limits: {detail}",
                                stop=stops.make("evidence", "runtime_integrity",
                                                source={"artifact": str(run_path), "dispatch_id": job.name}))
        call_limits = entry["call_limits"]
        delete_scope = _worker_delete_scope(state, entry)
        timeout = call_limits["verify_timeout_seconds"]
        agent_timeout = call_limits["agent_timeout_seconds"]
    else:
        timeout = data["runtime"]["verify_timeout_seconds"]
        agent_timeout = data["runtime"].get("agent_timeout_seconds")
    parent = StateFiles.nofollow_directory(job.parent)
    _check_directory(parent, job.name)
    job.mkdir(parents=True, exist_ok=True)
    files = parent.under(job.name)
    _check_directory(files, "commands")
    (job / "commands").mkdir(exist_ok=True)
    commands = {}
    for command in data["verification"]["commands"] + data["permissions"]["worker_commands"]:
        if not valid_command(command):
            raise HarnessError("Invalid exact command: expected {cwd, argv}")
        commands.setdefault(command_id(command), {"command_id": command_id(command), "command": command})
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout:
        raise HarnessError("Command timeout must be finite and positive")
    if parent_deadline is None:
        parent_deadline = time.monotonic() + (timeout + 5 if agent_timeout is None else agent_timeout)
    if delete_scope is not None:
        if not isinstance(delete_scope, dict):
            raise HarnessError("Invalid delete_path task scope")
        delete_scope = {"task_id": delete_scope.get("task_id"), "allowed_paths": delete_scope.get("allowed_paths")}
        if not _valid_delete_scope(delete_scope):
            raise HarnessError("Invalid delete_path task scope")
    # Bind the worktree root by inode so a later path swap cannot redirect either tool.
    root = os.stat(worktree, follow_symlinks=False)
    manifest = {"version": 4, "role": "worker", "dispatch_id": job.name, "worktree": str(worktree),
                "root_identity": [root.st_dev, root.st_ino],
                "job": str(job), "run_path": str(run_path) if run_path is not None else None,
                "run_base": run_base, "binding": state.get("worktree_binding"), "expected_head": state.get("expected_head"),
                "timeout": timeout, "parent_deadline": parent_deadline, "cleanup_margin": 2.0,
                "commands": list(commands.values()), "delete_scope": delete_scope}
    path = job / "commands.json"
    if files.probe((path.name,)).or_local_io().state != "absent":
        raise HarnessError("Command manifest already exists")
    # Keep the caller's handlers in place and defer delivery until the descriptor is closed.
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, ())
    try:
        signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)
        try:
            fd = os.open(job / ADMISSION_LOCK,
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except FileExistsError as error:
            raise HarnessError("Command admission lock already exists") from error
        os.close(fd)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)
    write_json(path, manifest)
    return {"artifact": str(path), "artifact_digest": _evidence_digest(files, (path.name,)),
            "commands": manifest["commands"]}


def _damaged_journal(message, path):
    return EvidenceError(message, stop=stops.make("evidence", "runtime_integrity", source={"artifact": str(path)}))


def _journal_root(job_or_dir, files):
    """The dispatch directory holding commands/, and its reads walked from ``state`` without following any level.

    ``state`` is the state directory the caller works in, resolved once as every StateFiles root is; nothing above it
    is opened. The dispatch path must be recorded strictly below it as a ledger records one (no other spelling, no
    ``..`` or empty segment), or it is damaged evidence. Every directory below the root, the dispatch directory
    included, is opened from its parent with O_NOFOLLOW, so a link is refused and a lookup that fails is a failed
    read, both decided by the primitive.
    """
    given = os.fspath(job_or_dir)
    components = files.recorded(given)
    job = Path(given)
    if components and components[-1] == "commands":
        components, job = components[:-1], job.parent
    if not components:
        if not files.opened:
            # A held root replays its failure. Only resolution failure made the path comparison impossible.
            root = files.entries()
            if root.step.stage == "resolve":
                root.or_local_io()
        raise _damaged_journal(f"Command journal directory not recorded below the state directory {files.path}: {given}",
                               given)
    return job, files.under(*components)


def _journal_facts(raw, call_id):
    """The journal's five fields when ``raw`` is a whole valid journal of ``call_id``; None for anything else."""
    if len(raw) > JOURNAL_MAX:
        return None
    try:
        entry = strict_json_loads(raw)
    except (ValueError, RecursionError):
        return None
    if (not isinstance(entry, dict) or set(entry) != JOURNAL_FIELDS
            or not isinstance(entry["command_id"], str) or entry["id"] != call_id
            or entry["process_state"] not in ("prepared", "starting", "running", "exited")
            or type(entry["exit_confirmed"]) is not bool
            or entry["pgid"] is not None and (type(entry["pgid"]) is not int or not 0 < entry["pgid"] <= PGID_MAX)):
        return None
    return entry


def command_processes(job_or_dir, *, state):
    """One record per call folder in a dispatch's commands/, from a single read of its process.json.

    ``state`` is a state directory path or the held root borrowed from a batch exit gate.
    ``journal_state`` is valid, invalid (read, but over JOURNAL_MAX, not strict JSON or failing a field
    check), absent or refused (a link, FIFO or directory, or rewritten while read). Only a valid record
    has the journal's process facts; an invalid one has no facts but the digest of the whole file, which
    a confirmation binds; absent and refused have neither. A read that fails is StateReadError, never a
    record; a dispatch path not recorded below ``state``, commands/ or a directory above it refused (a link
    included), or an entry that is not a call folder or is gone since it was listed, is EvidenceError.
    """
    if isinstance(state, HeldFiles):
        return _read_command_processes(job_or_dir, state)
    return holding(StateFiles.held(state), lambda files: _read_command_processes(job_or_dir, files))


def _read_command_processes(job_or_dir, files):
    job, files = _journal_root(job_or_dir, files)
    listing = files.entries(("commands",)).or_local_io()
    if listing.state == "absent":
        return []
    if listing.state != "listed":
        raise _damaged_journal(f"Command journal directory refused ({listing.found} at {listing.step.name}): "
                               f"{job / 'commands'}", job / "commands")
    records = []
    for name, kind in listing.entries:
        folder = job / "commands" / name
        if kind != "dir" or not re.fullmatch(r"[0-9a-f]{32}", name):
            raise _damaged_journal(f"Invalid command journal directory ({kind}): {folder}", folder)
        outcome = files.digest(("commands", name, "process.json"), keep=JOURNAL_MAX).or_local_io()
        if outcome.state != "read" and not outcome.step.leaf:
            # Listed as a directory, then gone or replaced: no call folder any more.
            raise _damaged_journal(f"Command journal directory changed while read ({outcome.state}): {folder}", folder)
        record = {"id": job.name + ":command:" + name, "command_id": None, "pgid": None, "process_state": None,
                  "exit_confirmed": False}
        facts = _journal_facts(outcome.data, record["id"]) if outcome.state == "read" else None
        if facts is not None:
            record.update(facts)
        state = "valid" if facts is not None else "invalid" if outcome.state == "read" else outcome.state
        record.update(journal=str(folder / "process.json"), journal_digest=outcome.digest, journal_state=state)
        records.append(record)
    return records


def command_exit_settled(record, confirmations):
    """A valid journal confirming its own exit, or an operator confirmation bound to this very journal.

    The stored digest must be there and equal: None (no readable journal) matches only a stored None,
    never a missing confirmation.
    """
    if record["journal_state"] == "valid" and record["exit_confirmed"]:
        return True
    confirmation = confirmations.get(record["id"])
    return (isinstance(confirmation, dict) and "journal_digest" in confirmation
            and confirmation["journal_digest"] == record["journal_digest"])


def ensure_command_processes_exited(directory, parent_entry=None, *, state, observe=group_alive):
    if isinstance(state, HeldFiles):
        return _ensure_command_processes_exited(directory, parent_entry, state, observe)
    return holding(StateFiles.held(state),
                   lambda files: _ensure_command_processes_exited(directory, parent_entry, files, observe))


def _ensure_command_processes_exited(directory, parent_entry, files, observe):
    records = command_processes(directory, state=files)
    parent = parent_entry or {}
    for entry in records:
        if command_exit_settled(entry, parent.get("command_exit_confirmations", {})):
            continue
        if entry["journal_state"] == "valid":
            detail = ""
            pgid = entry["pgid"]
            if pgid is None:
                if entry["process_state"] == "prepared":
                    continue
                # The path comes from this observation's journal enumeration, never from the ledger.
                parts = files.recorded(entry["journal"])
                not_started, pgid = read_process_exit(files, (*parts[:-1], "output.outcome.json"))
                if not_started:
                    continue
                if pgid is not None:
                    detail = f" (pgid {pgid})"
            if pgid is not None and observed_alive(observe, pgid) is False:
                continue
        else:
            detail = f" (process.json {entry['journal_state']})"
        raise HarnessError(f"Cannot confirm command process exited: {entry['id']}{detail}",
                           stop=stops.make("process_unconfirmed", "command_exit",
                                           data={"command_id": entry["id"], "returned_unsealed": False},
                                           source={"dispatch_id": parent["id"]} if parent.get("id") else {}))
    return records


class CallSignals:
    """Record broker signals until admission, a process checkpoint or call exit."""

    def __init__(self):
        self._captured = []
        self._previous = {}

    def _record(self, signum, frame):
        self._captured.append(signum)

    def deliver(self):
        if self._captured:
            signum = self._captured[0]
            self._captured.clear()
            raise KeyboardInterrupt(f"Command broker signal {signum}")

    def __enter__(self):
        if threading.current_thread() is threading.main_thread():
            mask = signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)
            try:
                for signum in SIGNALS:
                    self._previous[signum] = signal.signal(signum, self._record)
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        return self

    def __exit__(self, kind, error, traceback):
        preserve = error is not None and not isinstance(error, Exception)
        if self._previous:
            mask = signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)
            try:
                try:
                    # The masked snapshot is the handoff. Restoring SIG_IGN first
                    # would discard an owned signal before we could record it.
                    for signum in signal.sigpending().intersection(SIGNALS):
                        self._record(signal.sigwait({signum}), None)
                finally:
                    for signum, handler in self._previous.items():
                        signal.signal(signum, handler)
            finally:
                try:
                    signal.pthread_sigmask(signal.SIG_SETMASK, mask)
                except KeyboardInterrupt:
                    if not preserve and not self._captured:
                        raise
        if not preserve:
            try:
                self.deliver()
            except KeyboardInterrupt as interrupt:
                if error is not None:
                    raise interrupt from error
                raise


class Broker:
    def __init__(self, manifest, digest):
        self.path, self.digest = Path(manifest).absolute(), digest
        self.files = StateFiles.nofollow_directory(self.path.parent)
        self.manifest = None
        self._load()

    def _load(self):
        raw = self.files.read((self.path.name,), limit=None).evidence({"artifact": str(self.path)})
        if hashlib.sha256(raw).hexdigest() != self.digest:
            raise HarnessError("Command manifest digest mismatch")
        m = json.loads(raw)
        fields = {"version", "role", "dispatch_id", "worktree", "root_identity", "job", "run_path", "run_base", "binding", "expected_head", "timeout", "parent_deadline", "cleanup_margin", "commands", "delete_scope"}
        if (not isinstance(m, dict) or set(m) != fields or m["version"] != 4 or m["role"] != "worker"
                or (m["run_base"] is not None if m["run_path"] is None else not isinstance(m["run_base"], str))
                or not isinstance(m["root_identity"], list) or len(m["root_identity"]) != 2
                or not all(type(value) is int and value >= 0 for value in m["root_identity"])
                or m["delete_scope"] is not None and not _valid_delete_scope(m["delete_scope"])
                or m["job"] != str(self.path.parent) or self.path.name != "commands.json"
                or Path(m["job"]).name != m["dispatch_id"]
                or type(m["timeout"]) not in (int, float) or not math.isfinite(m["timeout"])
                or not 0 < m["timeout"] or not isinstance(m["commands"], list)
                or any(type(m[k]) not in (int, float) or not math.isfinite(m[k]) or m[k] <= 0
                       for k in ("parent_deadline", "cleanup_margin"))):
            raise HarnessError("Invalid closed command manifest")
        ids = set()
        for index, c in enumerate(m["commands"]):
            if not isinstance(c, dict) or set(c) != {"command_id", "command"}:
                raise HarnessError(f"Invalid command manifest entry: commands[{index}]")
            validate_command(c["command"], f"commands[{index}].command")
            if c["command_id"] != command_id(c["command"]) or c["command_id"] in ids:
                raise HarnessError("Invalid or duplicate command ID")
            ids.add(c["command_id"])
        _safe(m["worktree"])
        _check_directory(self.files, "commands")
        if self.manifest is not None and m != self.manifest:
            raise HarnessError("Command manifest changed")
        self.manifest = m
        self._source()
        return m

    def _source(self):
        m = self.manifest
        if m["run_path"] is None:
            return
        state = _read_ledger(m["run_path"])
        entries = [d for d in state.get("dispatches", []) if d.get("id") == m["dispatch_id"]]
        if (state.get("status") != "running" or len(entries) != 1
                or state.get("dispatches", [])[-1].get("id") != m["dispatch_id"]
                or entries[0].get("role") != "worker" or entries[0].get("kind") not in ("implement", "format_repair")
                or entries[0].get("command_directory") != str(Path(m["job"]) / "commands")
                or entries[0].get("status") != "running" or entries[0].get("invoked") is not True
                or state.get("worktree") != m["worktree"] or state.get("worktree_binding") != m["binding"]
                or state.get("expected_head") != m["expected_head"] or state.get("base_commit") != m["run_base"]):
            raise HarnessError("Command source dispatch is no longer live")
        git.check_worktree_binding(Path(m["worktree"]), m["binding"])
        if git.head(Path(m["worktree"]), binding=m["binding"]) != m["expected_head"]:
            raise HarnessError("Command source HEAD changed")

    def list_commands(self):
        return self._load()["commands"]

    def tools(self):
        # delete_path exists only for a worker dispatch with a current task scope.
        return TOOLS + ([DELETE_TOOL, DELETE_LINES_TOOL] if self._load()["delete_scope"] is not None else [])

    def _prior_evidence(self, m):
        """Every earlier command or deletion must have exited with complete evidence."""
        # The gate's own records, from its one read of each journal: no parent, so each one is valid.
        # The manifest's job is the trusted path: the walk starts at its directory, the job's own level not followed.
        records = ensure_command_processes_exited(m["job"], state=Path(m["job"]).parent)
        commands = {c["command_id"]: c["command"] for c in m["commands"]}
        for prior in records:
            if prior["process_state"] == "prepared":
                continue  # No start intent was ever committed.
            folder = Path(prior["journal"]).parent
            files = self.files.under("commands", folder.name)
            try:
                receipt = json.loads(files.read(("receipt.json",), limit=None).evidence().decode("utf-8"))
                if (receipt["call_id"] != prior["id"] or receipt["command_id"] != prior["command_id"]
                        or receipt.get("evidence_complete") is not True
                        or receipt.get("manifest_sha256") != self.digest
                        or receipt.get("journal_sha256") != prior["journal_digest"]
                        or receipt.get("exit_confirmed") != prior["exit_confirmed"]):
                    raise ValueError("receipt identity or completeness")
                operation = prior["command_id"]
                if operation in DELETE_OPERATIONS:
                    if receipt.get("operation") != operation:
                        raise ValueError("deletion receipt kind")
                    if receipt["intent_path"] is not None:
                        name = DELETE_OPERATIONS[operation]
                        if receipt["intent_path"] != str(folder / name) or _evidence_digest(files, (name,)) != receipt["intent_sha256"]:
                            raise ValueError("deletion intent digest")
                    continue
                if receipt["command"] != commands[prior["command_id"]]:
                    raise ValueError("receipt command")
                for stream in ("stdout", "stderr"):
                    name = "output." + stream
                    if receipt[stream + "_path"] != str(folder / name) or _evidence_digest(files, (name,)) != receipt[stream + "_sha256"]:
                        raise ValueError("capture digest")
            except (HarnessError, ValueError, KeyError, TypeError, RecursionError) as error:
                raise HarnessError("Command evidence incomplete: " + prior["id"]) from error

    def _admit(self, arguments, held, signals):
        # Reload authority, inspect every prior child, and durably register intent
        # under one dispatch lock. The active parent delegates this resource.
        # The root is opened into the caller's holder, which closes it however the call ends.
        m = self._load()
        if not isinstance(arguments, dict) or set(arguments) != {"command_id"} or not isinstance(arguments["command_id"], str):
            raise HarnessError("run_command accepts only command_id")
        command = next((c for c in m["commands"] if c["command_id"] == arguments["command_id"]), None)
        if command is None:
            raise HarnessError("Unknown command_id")
        self._prior_evidence(m)
        remaining = m["parent_deadline"] - time.monotonic()
        timeout = min(m["timeout"], remaining - m["cleanup_margin"])
        if timeout <= 0:
            raise HarnessError(f"Command budget exhausted: remaining={remaining:.3f}s cleanup_margin={m['cleanup_margin']:.3f}s; not started")
        root = self._open_root(m, held)
        signals.deliver()
        folder, entry = self._publish_journal(m, command["command_id"], process_state="starting", exit_confirmed=False)
        return m, command, timeout, folder, entry, root

    @staticmethod
    def _open_root(m, held):
        """The root a command starts from: bound (checked through this descriptor) and the manifest's inode.

        A failure here is a tool error before any journal: nothing started and no evidence is owed.
        """
        if m["binding"] is not None:
            root = git.open_bound_root(held, Path(m["worktree"]), m["binding"])
        else:
            # Only manifests without a run (probes and tests) are unbound.
            try:
                root = held.open(m["worktree"], DIRECTORY_FLAGS)
            except OSError as error:
                raise HarnessError(f"worktree root is not the bound directory: {error}") from error
        if _identity(os.fstat(root)) != m["root_identity"]:
            raise HarnessError("worktree root is not the bound directory: its identity changed since this dispatch started")
        return root

    def _publish_journal(self, m, identifier, *, process_state, exit_confirmed):
        """Make one call's folder visible in commands/ only with its whole journal.

        Every exit gate reads every folder in commands/, so a folder there
        without a readable journal would block resume, confirmation and abandon
        alike. The folder and journal are written in STAGING_DIRECTORY, which
        nothing enumerates, and published by one rename. A write failure or a
        kill before the rename leaves at most an ignored staged folder; callers
        start no child and delete nothing until this returns.
        """
        name = uuid.uuid4().hex
        staging = _safe(Path(m["job"]) / STAGING_DIRECTORY)
        staging.mkdir(mode=0o700, exist_ok=True)
        staged = _safe(staging / name)
        staged.mkdir(mode=0o700)
        entry = {"id": m["dispatch_id"] + ":command:" + name, "command_id": identifier,
                 "pgid": None, "process_state": process_state, "exit_confirmed": exit_confirmed}
        write_json(staged / "process.json", entry)
        _fsync_directory(staged)
        folder = _safe(Path(m["job"]) / "commands" / name)
        _rename(staged, folder)
        return folder, entry

    def run_command(self, arguments):
        # The holder exists before admission opens the root into it; a failed close loses no evidence.
        with CallSignals() as signals:
            return with_descriptors(lambda held: self._run_command(arguments, held, signals))

    def _run_command(self, arguments, held, signals):
        m, command, timeout, folder, entry, root = _with_admission(
            self.manifest["job"], lambda: self._admit(arguments, held, signals))
        journal = folder / "process.json"
        result = {"call_id": entry["id"], "command_id": command["command_id"], "command": command["command"], "exit_code": None,
                  "error": None, "evidence_complete": False, "effective_timeout": timeout}
        def started(pgid):
            entry.update(pgid=pgid, process_state="running")
            write_json(journal, entry)
        def outcome(value):
            facts = value.to_dict()
            result.update(lifecycle=facts, exit_code=facts["exit_code"],
                          termination_reason=facts["termination_reason"],
                          evidence_complete=facts["evidence_complete"])
            entry.update(exit_confirmed=facts["exit_confirmed"])
            if facts["exit_confirmed"]:
                entry["process_state"] = "exited"
        started_clock = time.monotonic()
        result["started_at"] = datetime.now(timezone.utc).isoformat()
        fatal_error = None
        try:
            result["exit_code"] = run_process(command["command"]["argv"], Path(m["worktree"]), folder / "output",
                                               relative_cwd=command["command"]["cwd"], root_fd=root,
                                               env=command_environment(m["run_base"]),
                                               timeout=timeout, on_start=started, on_outcome=outcome,
                                               execution_deadline=m["parent_deadline"] - m["cleanup_margin"],
                                               cleanup_deadline=m["parent_deadline"], checkpoint=signals.deliver)
        except BaseException as error:
            if not isinstance(error, (Exception, KeyboardInterrupt, SystemExit)):
                fatal_error = error
            if getattr(error, "outcome", None) is not None:
                outcome(error.outcome)
            result["error"] = str(error) or type(error).__name__
            result["timed_out"] = isinstance(error, ProcessTimeout)
            if isinstance(error, ProcessStartError):
                entry.update(process_state="exited", exit_confirmed=True)
        finally:
            result["finished_at"] = datetime.now(timezone.utc).isoformat()
            result["duration_seconds"] = max(0.0, time.monotonic() - started_clock)
            result["timing_scope"] = "worker_command_nested_in_dispatch"
            self._publish_receipt(folder, entry, result)
        if fatal_error is not None:
            raise fatal_error
        return result

    def _publish_receipt(self, folder, entry, result):
        journal = folder / "process.json"
        deletion = entry["command_id"] in DELETE_OPERATIONS
        prepared = None
        try:
            files = self.files.under("commands", folder.name)
            if not deletion:
                write_json(journal, entry)
                for stream in ("stdout", "stderr"):
                    name = "output." + stream
                    snippet = files.read((name,), limit=4000, part="tail")
                    data = snippet.bytes_or_none()
                    if data is not None:
                        prefix = "[earlier output omitted; see log]\n" if snippet.size > 4000 else ""
                        result[stream] = prefix + data.decode("utf-8", errors="replace")
                    result[stream + "_path"] = str(folder / name)
                    result[stream + "_sha256"] = _evidence_digest(files, (name,))
                result["exit_confirmed"] = entry["exit_confirmed"]
            result["journal_sha256"] = _evidence_digest(files, (journal.name,))
            if not deletion:
                result["manifest_sha256"] = self.digest
            # Prepare the exact serialized value before the sole publication attempt.
            prepared = json_bytes(result)
            write_json(folder / "receipt.json", result)
        except (Exception, KeyboardInterrupt, SystemExit) as error:
            if prepared is not None:
                first_line = one_line((str(error).splitlines() or [type(error).__name__])[0])
                message = f"Command receipt publication could not be confirmed: {entry['id']}: {first_line}"
                try:
                    observed = files.read(("receipt.json",), limit=None)
                except (Exception, KeyboardInterrupt, SystemExit) as read_error:
                    raise SystemExit(message) from read_error
                if observed.state == "read" and observed.data == prepared:
                    print("[harness-commands] 警告：回执写入报告了错误但已落盘，按已写入处理："
                          + first_line, file=sys.stderr)
                    return
                if observed.state != "absent" or not observed.step.leaf:
                    raise SystemExit(message) from error
            operation = "Deletion" if deletion else "Command"
            result.update(evidence_complete=False, exit_confirmed=entry["exit_confirmed"],
                          persistence_error=f"{operation} evidence persistence failed: {error}")

    def _delete_scope(self, m, operation=DELETE_COMMAND_ID):
        scope = m["delete_scope"]
        if scope is None:
            raise HarnessError(f"{operation} is unavailable: this dispatch has no current task scope")
        if m["run_path"] is not None:
            # _load already proved the dispatch live; its task scope must still match.
            state = _read_ledger(m["run_path"])
            entry = _ledger_worker_dispatch(state, m["dispatch_id"])
            if entry is None or _worker_delete_scope(state, entry) != {k: scope[k] for k in ("task_id", "allowed_paths")}:
                raise HarnessError(f"{operation} task scope no longer matches the run ledger")
        return scope

    def _delete_eligibility(self, m, scope, path):
        """Check the path and scope, then return HEAD and the regular file mode if present."""
        _delete_syntax(path)
        if not any(git.path_matches(path, pattern) for pattern in scope["allowed_paths"]):
            raise _DeleteRefused("outside_scope", f"{path[:160]!r} is outside the task scope {scope['allowed_paths']}")
        worktree = Path(m["worktree"])
        # A run-bound broker already proved HEAD equals the ledger's expected head.
        head = m["expected_head"] if m["run_path"] is not None else git.head(worktree)
        target = os.fsencode(path)
        for record in git.git_bytes(worktree, "ls-tree", "-r", "-z", "--full-tree", head, effect=git.READ,
                                     binding=m["binding"]).split(b"\0"):
            metadata, _, name = record.partition(b"\t")
            if name == target:
                mode, kind, _ = metadata.split()
                if kind != b"blob" or mode not in (b"100644", b"100755"):
                    raise _DeleteRefused("not_regular_file",
                                         f"{path[:160]!r} is not a regular file in HEAD (mode {mode.decode()}); "
                                         "links and submodules are refused")
                return head, mode.decode()
        return head, None

    def delete_path(self, arguments):
        """Delete one in-scope tracked regular file and record it like a command.

        Admission is the command broker's own: current dispatch identity, ledger
        source and HEAD, confirmed exit and complete evidence of every earlier
        call, all under the admission lock. There is no child process, so the
        journal is published already exited; it can never become an unknown
        exit. Nothing is inspected or unlinked before that journal is published,
        and if publication fails nothing was done and nothing is recorded.
        Every published call, refused or not, leaves a receipt. Signals wait
        until that receipt is durable. Nothing replays a call; receipts are
        evidence. What the deletion itself guarantees is in _remove_tracked_file.
        """
        with CallSignals() as signals:
            if (not isinstance(arguments, dict) or set(arguments) != {"path"} or not isinstance(arguments["path"], str)
                    or len(arguments["path"]) > MAX_DELETE_PATH_CHARS):
                raise HarnessError(f"delete_path accepts only path, a string of at most {MAX_DELETE_PATH_CHARS} characters")
            return _with_admission(self.manifest["job"], lambda: self._delete_path(arguments["path"], signals))

    def _delete_path(self, path, signals):
        fatal_error = None
        m = self._load()
        scope = self._delete_scope(m)
        self._prior_evidence(m)
        signals.deliver()
        folder, entry = self._publish_journal(m, DELETE_COMMAND_ID, process_state="exited",
                                              exit_confirmed=True)
        files = self.files.under("commands", folder.name)
        started_clock = time.monotonic()
        result = {"call_id": entry["id"], "command_id": DELETE_COMMAND_ID, "operation": "delete_path",
                  "path": path, "task_id": scope["task_id"], "head": None, "head_mode": None,
                  "outcome": None, "deleted": False, "sha256": None, "bytes": None, "error": None,
                  "concurrent_change": None, "intent_path": None, "intent_sha256": None,
                  "started_at": datetime.now(timezone.utc).isoformat()}
        facts = {"deleted": False}
        intent_name = DELETE_OPERATIONS[DELETE_COMMAND_ID]
        def intent(found):
            # Written before the final check: the verified file that is
            # about to be removed. A refusal at that check keeps the
            # intent and records deleted=false.
            result.update(sha256=found["sha256"], bytes=found["bytes"])
            value = {"call_id": entry["id"], "path": path, "head": result["head"],
                     "head_mode": result["head_mode"], "sha256": found["sha256"],
                     "bytes": found["bytes"], "time": datetime.now(timezone.utc).isoformat()}
            write_json(folder / intent_name, value)
            result.update(intent_path=str(folder / intent_name),
                          intent_sha256=_evidence_digest(files, (intent_name,)))
        try:
            head, mode = self._delete_eligibility(m, scope, path)
            if mode is None:
                raise _DeleteRefused("not_candidate_file", f"{path[:160]!r} is not a file tracked in HEAD; "
                                     "untracked files and directories are refused")
            result.update(head=head, head_mode=mode)
            _remove_tracked_file(Path(m["worktree"]), m["root_identity"], path, facts, intent)
            result["concurrent_change"] = facts.get("concurrent_change")
            result["outcome"] = "concurrent_change" if result["concurrent_change"] else "deleted"
            if result["concurrent_change"]:
                result["error"] = result["concurrent_change"]
        except _DeleteRefused as error:
            result.update(outcome="refused", error=str(error))
        except BaseException as error:
            if not isinstance(error, (Exception, KeyboardInterrupt, SystemExit)):
                fatal_error = error
            result.update(outcome="failed", error=str(error) or type(error).__name__)
        finally:
            result["deleted"] = bool(facts["deleted"])
            result.update(finished_at=datetime.now(timezone.utc).isoformat(),
                          duration_seconds=max(0.0, time.monotonic() - started_clock),
                          exit_confirmed=True, evidence_complete=True, manifest_sha256=self.digest)
            self._publish_receipt(folder, entry, result)
        if fatal_error is not None:
            raise fatal_error
        return result

    def delete_lines(self, arguments):
        with CallSignals() as signals:
            if not isinstance(arguments, dict) or set(arguments) != {"path", "start_line", "end_line", "sha256"}:
                raise HarnessError("delete_lines accepts only path, start_line, end_line and sha256")
            path, start, end, digest = (arguments[key] for key in ("path", "start_line", "end_line", "sha256"))
            if (not isinstance(path, str) or len(path) > MAX_DELETE_PATH_CHARS
                    or type(start) is not int or type(end) is not int or not 1 <= start <= end
                    or not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None):
                raise HarnessError("delete_lines requires a literal path of at most 4096 characters, "
                                   "1 <= start_line <= end_line as integers, and a lowercase SHA256")
            return _with_admission(self.manifest["job"],
                                   lambda: self._delete_lines(path, start, end, digest, signals))

    def _delete_lines(self, path, start, end, digest, signals):
        operation = DELETE_LINES_COMMAND_ID
        m = self._load()
        scope = self._delete_scope(m, operation)
        self._prior_evidence(m)
        signals.deliver()
        folder, entry = self._publish_journal(m, operation, process_state="exited", exit_confirmed=True)
        started_clock = time.monotonic()
        result = {
            "call_id": entry["id"], "command_id": operation, "operation": operation,
            "path": path, "start_line": start, "end_line": end, "expected_sha256": digest,
            "task_id": scope["task_id"], "head": None, "head_mode": None,
            "outcome": None, "refusal": None, "deleted": False,
            "sha256": None, "bytes": None, "line_count": None,
            "removed_sha256": None, "removed_bytes": None, "removed_first_line": None, "removed_last_line": None,
            "result_sha256": None, "result_bytes": None, "file_mode": None,
            "error": None, "concurrent_change": None, "intent_path": None, "intent_sha256": None,
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        intent_name = DELETE_OPERATIONS[operation]

        def intent():
            value = {key: result[key] for key in (
                "call_id", "path", "head", "head_mode", "start_line", "end_line", "sha256", "bytes",
                "removed_sha256", "removed_bytes", "result_sha256", "result_bytes", "file_mode",
            )}
            value["time"] = datetime.now(timezone.utc).isoformat()
            write_json(folder / intent_name, value)
            files = self.files.under("commands", folder.name)
            result.update(intent_path=str(folder / intent_name),
                          intent_sha256=_evidence_digest(files, (intent_name,)))

        try:
            head, mode = self._delete_eligibility(m, scope, path)
            result.update(head=head, head_mode=mode)
            root = Path(m["worktree"])
            if mode is None:
                names = git.git_bytes(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard",
                                      "--", path, effect=git.READ, binding=m["binding"], literal_pathspecs=True)
                if os.fsencode(path) not in names.split(b"\0"):
                    raise _DeleteRefused("not_candidate_file", f"{path[:160]!r} is not a candidate file")
            _replace_lines(root, m["root_identity"], folder, result, intent)
            change = result["concurrent_change"]
            result.update(outcome="concurrent_change" if change else "deleted", error=change)
        except _DeleteRefused as error:
            result.update(outcome="refused", refusal=error.reason, error=str(error))
        except BaseException as error:
            result.update(outcome="failed", error=str(error) or type(error).__name__)
            if not isinstance(error, (Exception, KeyboardInterrupt, SystemExit)):
                raise
        finally:
            result.update(finished_at=datetime.now(timezone.utc).isoformat(),
                          duration_seconds=max(0.0, time.monotonic() - started_clock),
                          exit_confirmed=True, evidence_complete=True, manifest_sha256=self.digest)
            self._publish_receipt(folder, entry, result)
        return result


class _DeleteRefused(Exception):
    """An admitted deletion refused before modifying the worktree."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def _delete_syntax(path):
    shown = repr(path[:160])
    if not path:
        raise _DeleteRefused("path", "empty path")
    if "\0" in path:
        raise _DeleteRefused("path", f"path contains NUL: {shown}")
    if path.startswith("/"):
        raise _DeleteRefused("path", f"absolute path {shown}; use a literal repository-relative path")
    segments = path.split("/")
    if any(segment in ("", ".", "..") for segment in segments):
        raise _DeleteRefused("path", f"empty, '.' or '..' segment in {shown}")
    if git.protected_name(segments[0]) or ".git" in map(fold_name, segments):
        raise _DeleteRefused("path", f"protected path {shown}: .git, .harness, .codex and .claude are refused in any letter case")


# Filesystem primitives, kept separate so tests can interpose concurrent changes.
def _openat(name, flags, dir_fd=None):
    return os.open(name, flags, dir_fd=dir_fd)


def _lstatat(name, dir_fd):
    return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)


def _unlinkat(name, dir_fd):
    os.unlink(name, dir_fd=dir_fd)


def _rename(source, target):
    os.rename(source, target)


def _fsync_directory(path):
    # The staged journal's name must be durable before the folder is published.
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _identity(value):
    return [value.st_dev, value.st_ino]


def _file_version(value):
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)


def _chain_change(root, root_identity, held, segments, final=None, *, check_version=False):
    """Describe how the held descriptors no longer name root/segments, if they do not."""
    try:
        current = os.stat(root, follow_symlinks=False)
    except OSError as error:
        return f"worktree root path changed ({error.strerror})"
    if _identity(current) != root_identity:
        return "worktree root path no longer names the bound root"
    for index, segment in enumerate(segments[:-1]):
        try:
            current = _lstatat(segment, held[index])
        except OSError as error:
            return f"parent {segment!r} was replaced or moved ({error.strerror})"
        if not stat.S_ISDIR(current.st_mode) or _identity(current) != _identity(os.fstat(held[index + 1])):
            return f"parent {segment!r} was replaced or moved"
    if final is not None:
        try:
            current = _lstatat(segments[-1], held[-1])
        except OSError as error:
            return f"{segments[-1]!r} was replaced or removed ({error.strerror})"
        if not stat.S_ISREG(current.st_mode) or _identity(current) != _identity(final):
            return f"{segments[-1]!r} was replaced"
        if check_version and _file_version(current) != _file_version(final):
            return f"{segments[-1]!r} changed after it was read"
    return None


def _open_delete_parents(root, root_identity, segments, flags, held):
    """Append descriptors to the caller's cleanup list as they are opened."""
    try:
        held.append(_openat(str(root), flags | os.O_DIRECTORY | os.O_NOFOLLOW))
    except OSError as error:
        raise _DeleteRefused("changed",
                             f"worktree root cannot be opened without following links: {error.strerror}") from error
    if _identity(os.fstat(held[0])) != root_identity:
        raise _DeleteRefused("changed", "worktree root is not the directory bound when this dispatch started")
    for segment in segments[:-1]:
        try:
            held.append(_openat(segment, flags | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=held[-1]))
        except OSError as error:
            raise _DeleteRefused("changed",
                                 f"parent {segment!r} is missing, not a directory, or a link: {error.strerror}") from error


def _inspect_delete_file(path, name, parent):
    try:
        before = _lstatat(name, parent)
    except OSError as error:
        raise _DeleteRefused("not_regular_file", f"cannot inspect {path[:160]!r}: {error.strerror}") from error
    if not stat.S_ISREG(before.st_mode):
        raise _DeleteRefused("not_regular_file", f"{path[:160]!r} is not a regular file in the worktree; "
                             "directories, links and special files are refused")
    return before


def _open_delete_file(path, name, parent, flags):
    try:
        return _openat(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except OSError as error:
        raise _DeleteRefused("not_regular_file", f"cannot open {path[:160]!r} without following links: {error.strerror}") from error


def _remove_tracked_file(root, root_identity, path, facts, before_unlink):
    """Unlink one regular file below the worktree root without following links.

    The root is opened without following a final link and must be the inode
    bound when the manifest was written. Each parent is opened relative to the
    previous descriptor with O_NOFOLLOW. The final entry must be a regular file;
    it is hashed through a no-follow descriptor, the intent is recorded, the
    whole descriptor chain is checked again, and unlinkat() removes the name
    relative to its parent. No directory is removed or created.

    Guaranteed: every parent is opened level by level from the worktree root
    descriptor with O_NOFOLLOW; no symbolic link is followed, unlinkat
    included; at the final check the entry is the tracked, in-scope regular
    file that was hashed; every admitted call leaves a record (written by
    Broker.delete_path).

    Not guaranteed: this is not isolation from concurrently running processes.
    Between the final check and unlinkat, a process that can rename entries in
    the worktree can make the removed file be one that lives elsewhere,
    including outside the worktree. Only adjacent system calls separate the
    check from unlinkat, which narrows but does not close that window. The
    after-the-fact concurrent-change report is best effort and can miss such
    a rename, for example when the directory is moved back. Nothing undoes a
    deletion; the acceptance gate decides only whether the candidate is
    accepted.
    """
    segments = path.split("/")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    held, file_fd, opened = [], None, None
    try:
        _open_delete_parents(root, root_identity, segments, flags, held)
        name = segments[-1]
        before = _inspect_delete_file(path, name, held[-1])
        file_fd = _open_delete_file(path, name, held[-1], flags)
        opened = os.fstat(file_fd)
        if not stat.S_ISREG(opened.st_mode) or _file_version(opened) != _file_version(before):
            raise _DeleteRefused("changed", f"{path[:160]!r} changed before it was read")
        digest, size = hashlib.sha256(), 0
        while chunk := os.read(file_fd, 1024 * 1024):
            size += len(chunk)
            digest.update(chunk)
        if size != opened.st_size or _file_version(os.fstat(file_fd)) != _file_version(opened):
            raise _DeleteRefused("changed", f"{path[:160]!r} changed while it was read")
        # Record the intent before the final check, so that unlinkat directly
        # follows the check's last system call.
        before_unlink({"sha256": digest.hexdigest(), "bytes": size})
        change = _chain_change(root, root_identity, held, segments, opened)
        if change:
            raise _DeleteRefused("changed", change + "; nothing was deleted")
        _unlinkat(name, held[-1])
        # The verified inode lost a link only if its own name was the one removed.
        facts["deleted"] = os.fstat(file_fd).st_nlink < opened.st_nlink
        # Best effort only: a directory moved out and back again is not seen.
        change = _chain_change(root, root_identity, held, segments)
        if not facts["deleted"]:
            change = f"the removed entry {name!r} was not the verified file; it was replaced concurrently"
        elif change:
            change = "deleted the verified file, but " + change + " during the deletion"
        facts["concurrent_change"] = change
    except BaseException:
        if file_fd is not None and opened is not None:
            try:
                facts["deleted"] = os.fstat(file_fd).st_nlink < opened.st_nlink
            except OSError:
                pass
        raise
    finally:
        for descriptor in ([file_fd] if file_fd is not None else []) + held[::-1]:
            os.close(descriptor)


def _line_result(raw, result):
    original_digest = hashlib.sha256(raw).hexdigest()
    if original_digest != result["expected_sha256"]:
        raise _DeleteRefused("stale_sha256", "The file SHA256 differs from the supplied digest")
    result.update(sha256=original_digest, bytes=len(raw))
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise _DeleteRefused("not_text", "The file is not UTF-8") from error
    if b"\0" in raw or re.search(br"\r(?!\n)", raw):
        raise _DeleteRefused("not_text", "The file contains NUL or a CR outside CRLF")

    bom_end = 3 if raw.startswith(b"\xef\xbb\xbf") else 0
    line_count = raw.count(b"\n") + (len(raw) > bom_end and not raw.endswith(b"\n"))
    result["line_count"] = line_count
    start_line, end_line = result["start_line"], result["end_line"]
    if end_line > line_count:
        raise _DeleteRefused("out_of_range", f"The requested range exceeds the file's {line_count} lines")
    cut_start = bom_end
    for _ in range(start_line - 1):
        cut_start = raw.index(b"\n", cut_start) + 1
    cut_end = cut_start
    for _ in range(end_line - start_line + 1):
        newline = raw.find(b"\n", cut_end)
        cut_end = len(raw) if newline == -1 else newline + 1
    removed = raw[cut_start:cut_end]
    excerpts = removed.removesuffix(b"\n")
    first = excerpts.partition(b"\n")[0].removesuffix(b"\r").decode("utf-8")[:200]
    last = excerpts.rpartition(b"\n")[2].removesuffix(b"\r").decode("utf-8")[:200]
    replacement = raw[:cut_start] + raw[cut_end:]
    result.update(removed_sha256=hashlib.sha256(removed).hexdigest(), removed_bytes=len(removed),
                  removed_first_line=first, removed_last_line=last,
                  result_sha256=hashlib.sha256(replacement).hexdigest(), result_bytes=len(replacement))
    return replacement


def _renameat(source, target, source_fd, target_fd):
    os.rename(source, target, src_dir_fd=source_fd, dst_dir_fd=target_fd)


def _replace_lines(root, root_identity, folder, result, intent):
    """Build the replacement privately, then rename it after rechecking the target."""
    path = result["path"]
    segments = path.split("/")
    name = segments[-1]
    flags = os.O_RDONLY | os.O_CLOEXEC
    held = []
    file_fd = folder_fd = temp_fd = None
    try:
        _open_delete_parents(root, root_identity, segments, flags, held)
        parent_fd = held[-1]
        before = _inspect_delete_file(path, name, parent_fd)
        file_fd = _open_delete_file(path, name, parent_fd, flags)
        opened = os.fstat(file_fd)
        if not stat.S_ISREG(opened.st_mode) or _file_version(opened) != _file_version(before):
            raise _DeleteRefused("changed", f"{path[:160]!r} changed before it was read")
        if opened.st_size > MAX_TEXT_BYTES:
            raise _DeleteRefused("too_large", f"The file exceeds {MAX_TEXT_BYTES} bytes")
        with os.fdopen(file_fd, "rb", closefd=False) as stream:
            raw = stream.read(MAX_TEXT_BYTES + 1)
        if len(raw) != opened.st_size or _file_version(os.fstat(file_fd)) != _file_version(opened):
            raise _DeleteRefused("changed", f"{path[:160]!r} changed while it was read")
        replacement = _line_result(raw, result)
        mode = stat.S_IMODE(opened.st_mode)
        result["file_mode"] = f"{mode:04o}"

        folder_fd = _openat(str(folder), DIRECTORY_FLAGS)
        temp_fd = os.open(DELETE_LINES_RESULT, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                          0o600, dir_fd=folder_fd)
        with os.fdopen(temp_fd, "wb", closefd=False) as stream:
            stream.write(replacement)
            stream.flush()
        os.fchmod(temp_fd, mode)
        os.fsync(temp_fd)
        replacement_identity = _identity(os.fstat(temp_fd))
        intent()
        os.fsync(folder_fd)

        change = _chain_change(root, root_identity, held, segments, opened, check_version=True)
        if change:
            raise _DeleteRefused("changed", change)
        try:
            _renameat(DELETE_LINES_RESULT, name, folder_fd, parent_fd)
            result["deleted"] = True
        except BaseException:
            # A fault may be reported after rename committed. Check before cleanup.
            try:
                _lstatat(DELETE_LINES_RESULT, folder_fd)
            except FileNotFoundError:
                result["deleted"] = True
            except OSError:
                pass
            raise
        os.fsync(parent_fd)
        change = _chain_change(root, root_identity, held, segments)
        if os.fstat(file_fd).st_nlink >= opened.st_nlink:
            change = f"{name!r} was replaced before the rename"
        elif change is None:
            try:
                current = _lstatat(name, parent_fd)
            except FileNotFoundError:
                change = f"{name!r} was removed after the rename"
            else:
                if _identity(current) != replacement_identity:
                    change = f"{name!r} was replaced after the rename"
        result["concurrent_change"] = change
    finally:
        if temp_fd is not None and not result["deleted"]:
            with suppress(OSError):
                _unlinkat(DELETE_LINES_RESULT, folder_fd)
        descriptors = [temp_fd, folder_fd, file_fd, *reversed(held)]
        for descriptor in descriptors:
            if descriptor is not None:
                os.close(descriptor)


DELETE_TOOL = {
    "name": "delete_path",
    "description": (
        "Delete one file of the current task. path is a literal repository-relative path that must exactly "
        "equal a regular file (mode 100644 or 100755) tracked in HEAD and match the task's allowed_paths. "
        "Refused: absolute paths, empty, '.' or '..' segments, .git/.harness/.codex/.claude in any letter case, "
        "untracked files, directories, symlinks and submodules. Never removes directories or empty parents and "
        "never moves files. Guaranteed: parents are opened one level at a time from the worktree root without "
        "following links, no symlink is ever followed, at the final check the entry is that tracked in-scope "
        "regular file from HEAD, and it is then unlinked relative to its parent. Not guaranteed: this is not "
        "isolation from concurrently running processes; one that renames directories in the worktree between "
        "the final check and the unlink can make the removed file live elsewhere, including outside the "
        "worktree, and the after-the-fact concurrent_change report is best effort and can miss it. Every "
        "admitted call is recorded with path, prior SHA256 and bytes, outcome and time, and like run_command "
        "it is refused after any recorded receipt with evidence_complete false. The deletion is "
        "immediate; review and acceptance decide the candidate but cannot undo it."),
    "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"],
                    "additionalProperties": False}}


DELETE_LINES_TOOL = {
    "name": DELETE_LINES_COMMAND_ID,
    "description": (
        "Delete whole lines start_line..end_line (1-based, inclusive) from one text file of the current task, "
        "keeping every other byte. path is a literal repository-relative path matching the task's allowed_paths, "
        "using the literal path syntax and protected-name rules of delete_path. The file must be a regular file "
        "tracked in HEAD or a candidate addition that Git does not ignore. Supply the lowercase SHA256 of the "
        "bytes you numbered from harness.file_sha256 or from a previous delete_lines result_sha256 on this file. "
        "A mismatched digest "
        "leaves the file unchanged. Lines end at LF. CRLF stays together and the last line may lack LF. "
        "The file must be UTF-8 of at most 8 MiB without NUL or CR outside CRLF. A leading BOM, permission bits "
        "and the endings of kept lines stay. For several ranges in one file, remove the one nearest the end first. "
        "The server prepares a complete replacement in this dispatch's private record directory and renames it "
        "atomically. It checks the path without following links and verifies the file's identity, size and timestamps "
        "before replacing it. A concurrent write or directory move after that check can affect the outcome. "
        "Every admitted call records the range, before and after SHA256 and byte counts, the removed bytes' "
        "SHA256 and first and last line excerpts, outcome, refusal and time. A prior receipt with "
        "evidence_complete false blocks admission. Deletion takes effect immediately and review or acceptance "
        "cannot undo it."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "start_line": {"type": "integer", "minimum": 1},
            "end_line": {"type": "integer", "minimum": 1},
            "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        },
        "required": ["path", "start_line", "end_line", "sha256"],
        "additionalProperties": False,
    },
}


TOOLS = [{"name": "list_commands", "description": (
              "List exact authorized commands: each command_id with its cwd (relative to the worktree root, "
              "\".\" is the root) and argv."),
          "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
         {"name": "run_command", "description": (
              "Execute one exact authorized command: its argv in its cwd, without a shell; each admitted call "
              "attempts it anew. A receipt with termination_reason start_failed means the command did not start, "
              "for example because its cwd below the worktree root is missing, not a directory, a symlink, too long "
              "or not permitted; its error gives the reason, which the stderr tail can cut off. Admission of "
              "run_command, delete_path and delete_lines checks the recorded receipts of earlier calls to any of them "
              "in this dispatch, skipping journals in the prepared state, and any receipt with evidence_complete false blocks "
              "every later call to any of them regardless of the earlier call's termination_reason, while "
              "start_failed alone does not block admission."),
          "inputSchema": {"type": "object", "properties": {"command_id": {"type": "string"}}, "required": ["command_id"], "additionalProperties": False}}]


def handle(request, broker):
    method, params = request.get("method"), request.get("params", {})
    if method == "initialize":
        version = params.get("protocolVersion", "2025-11-25")
        if version not in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"):
            version = "2025-11-25"
        return {"protocolVersion": version, "capabilities": {"tools": {}}, "serverInfo": {"name": "harness-commands", "version": "1"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": broker.tools()}
    if method != "tools/call":
        raise HarnessError("Unknown method")
    try:
        if not isinstance(params, dict):
            raise HarnessError("Invalid tool fields: expected object")
        unknown = set(params) - {"name", "arguments", "_meta"}
        if unknown:
            raise HarnessError("Invalid tool fields: " + ", ".join(sorted(unknown)))
        args = params.get("arguments", {})
        if params.get("name") == "list_commands":
            if args != {}:
                raise HarnessError("list_commands accepts no fields")
            value = broker.list_commands()
        elif params.get("name") == "run_command":
            value = broker.run_command(args)
        elif params.get("name") in (DELETE_COMMAND_ID, DELETE_LINES_COMMAND_ID):
            operation = broker.delete_lines if params["name"] == DELETE_LINES_COMMAND_ID else broker.delete_path
            value = operation(args)
            # A recorded refusal or failure is a tool error; its receipt is the payload.
            return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=True)}],
                    "isError": value["outcome"] != "deleted"}
        else:
            raise HarnessError("Unknown tool")
        return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=True)}], "isError": False}
    except (HarnessError, ValueError, OSError, TypeError) as error:
        return {"content": [{"type": "text", "text": json.dumps({"status": "blocked", "started": False, "error": str(error)}, ensure_ascii=True)}], "isError": True}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    broker = Broker(args.manifest, args.sha256)
    for line in sys.stdin:
        request = {}
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise HarnessError("Request must be object")
            if "id" not in request:
                continue
            response = {"jsonrpc": "2.0", "id": request["id"], "result": handle(request, broker)}
        except Exception as error:
            response = {"jsonrpc": "2.0", "id": request.get("id") if isinstance(request, dict) else None, "error": {"code": -32603, "message": str(error)}}
        print(json.dumps(response, ensure_ascii=True), flush=True)
