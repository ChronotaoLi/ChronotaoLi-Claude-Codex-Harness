"""Finite verification responsibilities and deterministic candidate evidence checks.

Declarations describe obligations; they never authorize commands or establish
semantic coverage. Every accepted candidate still requires full runtime gates.
"""
from __future__ import annotations

import hashlib
import json
import math
from copy import deepcopy
from pathlib import Path, PurePosixPath

from . import git, stops
from .context import prompt_json
from .recovery import bound_bytes, snapshot_digest
from .state_files import StateFiles, StateReadError
from .util import EvidenceError, HarnessError, same_json


def recent_costs(context, *, limit=64):
    """Project measured formal commands from the owned in-memory run ledger.

    Nested worker tool time is deliberately excluded: it is already included in
    dispatch wall time. Samples inform planning only, never gate reuse.
    """
    samples = []
    for entry in reversed(context.run.get("dispatches", [])):
        duration = entry.get("duration_seconds")
        if (entry.get("role") != "verification" or not entry.get("command")
                or not isinstance(duration, (int, float)) or isinstance(duration, bool)
                or not math.isfinite(duration) or duration < 0
                or not entry.get("exit_confirmed") or not entry.get("evidence_complete")):
            continue
        samples.append({"command": deepcopy(entry["command"]), "seconds": duration,
                        "source": "measured_formal_command",
                        "provenance": {"dispatch_id": entry["id"],
                            "finished_at": entry.get("finished_at"),
                            "scope": entry.get("timing_scope")}})
        if len(samples) >= limit:
            break
    return samples


def _cost_estimate(command, samples):
    # Only the same command, directory included, estimates a check's time.
    for sample in samples or ():
        seconds = sample.get("seconds")
        if (sample.get("command") == command and sample.get("source") == "measured_formal_command"
                and sample.get("provenance", {}).get("dispatch_id")
                and isinstance(seconds, (int, float)) and not isinstance(seconds, bool)
                and math.isfinite(seconds) and seconds >= 0):
            return deepcopy({key: sample[key] for key in ("seconds", "source", "provenance")})
    return {"seconds": None, "source": "unknown"}


def build_verification_plan(config, task=None, *, cost_samples=None):
    verification = config["verification"]
    task = task or {}
    obligations = [{"task_id": task.get("id"), "acceptance_index": i, "text": text}
                   for i, text in enumerate(task.get("acceptance", []))]
    checks = []
    for responsibility, commands in (
        ("worker_self_check", task.get("self_checks", task.get("required_commands", []))),
        ("task_gate", verification["commands"]),
        ("final_setup", verification.get("setup_commands", []) if verification.get("fresh_checkout") else []),
        ("final_gate", verification["commands"]),
    ):
        previous = ("final_setup:" + str(len(verification.get("setup_commands", [])) - 1)
                    if responsibility == "final_gate" and verification.get("fresh_checkout")
                    and verification.get("setup_commands") else None)
        for index, command in enumerate(commands):
            identity = f"{responsibility}:{index}"
            checks.append({"id": identity, "responsibility": responsibility, "command": deepcopy(command),
                           "after": [previous] if previous else [],
                           "obligation_refs": [{"task_id": o["task_id"], "acceptance_index": o["acceptance_index"]}
                                               for o in obligations] if responsibility == "task_gate" else [],
                           "cost_estimate": _cost_estimate(command, cost_samples),
                           "applicability": "current candidate and environment only",
                           "mapping": "configured gate; semantic coverage requires independent review"})
            previous = identity
    return {"version": 1, "task_id": task.get("id"), "obligations": obligations,
            "evidence_requirements": deepcopy(task.get("evidence_requirements", [])), "checks": checks,
            "policy": {"order": "configured", "task_gates": "all", "final_gates": "all",
                       "worker_checks_replace_gates": False, "cache_gate_success": False,
                       "fresh_checkout": verification.get("fresh_checkout", False)}}


def verification_role_view(plan, role):
    result = deepcopy(plan)
    # Common applicability/cost facts are emitted once in role views.
    # What a plan entry does and does not prove is shared protocol (RULES).
    result["check_defaults"] = {"cost_estimate": {"seconds": None, "source": "unknown"},
                                "after": [], "obligation_refs": []}
    for check in result["checks"]:
        for field in ("applicability", "mapping"):
            check.pop(field, None)
        if check.get("cost_estimate", {}).get("source") == "unknown":
            check.pop("cost_estimate", None)
        for field in ("after", "obligation_refs"):
            if not check.get(field):
                check.pop(field, None)
    result["obligations"] = [{"task_id": o["task_id"], "acceptance_index": o["acceptance_index"]}
                             for o in result["obligations"]]
    result["role"] = role
    return result


def _regular(path, boundary=None):
    current = path
    while current != current.parent and current != boundary:
        if current.is_symlink():
            return False
        if boundary is None:
            break
        current = current.parent
    return path.is_file()


def candidate_preflight(task, worker_result, *, worktree, candidate_snapshot, current_snapshot,
                        worker_artifact, worker_artifact_digest, worker_dispatch_id=None,
                        prior_findings=(), worker_files=None):
    """Return mechanical gaps before expensive gates; never returns acceptance.

    The caller supplies the already-owned candidate snapshot and original worker
    artifact. An owned worker_files handle binds the registered artifact to its
    dispatch. Required evidence files come from the task's evidence_requirements:
    each must be a regular, non-symlink file inside the candidate snapshot, and
    its SHA256 is computed here; the worker declares nothing.
    """
    failures, checked = [], []
    digest = snapshot_digest(candidate_snapshot)
    if snapshot_digest(current_snapshot) != digest:
        failures.append({"code": "candidate_changed"})
    source = Path(worker_artifact)
    reference = {"artifact": str(worker_artifact), "artifact_digest": worker_artifact_digest}
    try:
        if worker_files is None:
            path = source.absolute()
            files = StateFiles(path.parent).under(path.name)
            raw, _ = bound_bytes(files, {**reference, "artifact": str(path)}, "worker")
        else:
            raw, _ = bound_bytes(worker_files, reference, "worker")
    except (EvidenceError, StateReadError, ValueError) as error:
        if worker_files is not None:
            raise
        failures.append({"code": "worker_source_invalid", "detail": str(error)})
    else:
        try:
            if worker_files is None:
                saved = json.loads(raw)
            else:
                with stops.evidence_reads(source=reference):
                    saved = json.loads(raw)
            # Adapter artifacts contain the validated response, sometimes wrapped.
            response = saved.get("response", saved) if isinstance(saved, dict) else saved
            if not same_json(response, worker_result):
                raise ValueError("worker declarations differ from source")
            if worker_dispatch_id is not None and worker_result.get("dispatch_id") != worker_dispatch_id:
                raise ValueError("worker dispatch mismatch")
            if worker_result.get("task_id") != task["id"]:
                raise ValueError("worker task mismatch")
        except (ValueError, TypeError) as error:
            failures.append({"code": "worker_source_invalid", "detail": str(error)})
    for requirement in task.get("evidence_requirements", []):
        identity, expected = requirement["id"], requirement["path"]
        path = PurePosixPath(expected)
        failure = {"code": "evidence_invalid", "requirement_id": identity, "path": expected}
        if (path.is_absolute() or ".." in path.parts or not path.parts
                or any(git.protected_name(p) for p in path.parts)):
            failures.append({**failure, "reason": "unsafe_path"})
            continue
        root = Path(worktree)
        file = root / path
        try:
            # The plan owns the path and kind; the runtime computes the digest.
            if any((root / Path(*path.parts[:depth])).is_symlink() for depth in range(1, len(path.parts) + 1)):
                failures.append({**failure, "reason": "symlink"})
                continue
            if not file.exists():
                failures.append({**failure, "reason": "missing"})
                continue
            if not _regular(file, root):
                failures.append({**failure, "reason": "not_regular_file"})
                continue
            actual = hashlib.sha256(file.read_bytes()).hexdigest()
            snapshot_value = current_snapshot.get("files", {}).get(str(path), "")
            if not snapshot_value.endswith(":" + actual) or snapshot_value.startswith(("link:", "deleted:")):
                failures.append({**failure, "reason": "outside_candidate"})
                continue
            checked.append({"requirement_id": identity, "path": str(path), "sha256": actual,
                            "kind": requirement["kind"], "acceptance_index": requirement["acceptance_index"]})
        except OSError as error:
            failures.append({**failure, "reason": "unreadable", "detail": str(error)})
    return {"version": 1, "passed": not failures, "candidate_digest": digest,
            "worker_source": {"artifact": str(source), "sha256": worker_artifact_digest},
            "evidence": checked, "failures": failures,
            "semantic_coverage": "requires independent review"}


def project_finding_sources(packet):
    """Factor repeated source paths while preserving every required reference."""
    if not packet.get('required_findings'):
        return packet
    sources = deepcopy(packet.get('required_finding_sources', {}))
    rows = []
    for original in packet['required_findings']:
        row = deepcopy(original)
        dispatch = row['review_dispatch_id']
        artifact = row.pop('artifact', None)
        if artifact is not None:
            reference = {'artifact': artifact}
            if dispatch in sources and sources[dispatch] != reference:
                raise HarnessError('required finding source artifacts disagree')
            sources[dispatch] = reference
        if dispatch not in sources:
            raise HarnessError('required finding source artifact missing')
        rows.append(row)
    # How to read a row and its source table is shared protocol (RULES).
    result = {**packet, 'required_findings': rows, 'required_finding_sources': sources}
    # Small packets need no reference scaffolding. Keep the inline form when
    # adding a source table would cost more context.
    return result if len(prompt_json(result)) < len(prompt_json(packet)) else packet
