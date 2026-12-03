"""Bound path-list inputs without discarding their complete, immutable evidence."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path

from . import stops
from .input_projection import spine_nodes
from .state_files import StateFiles
from .util import EvidenceError, HarnessError, dump, write_json


INLINE_PATH_CHARS = 4000


def _read_index(files, components, artifact):
    outcome = files.read(components, limit=None).or_local_io()
    if outcome.found == "symlink":
        raise HarnessError(
            f"path evidence index reference changed: expected {ascii(str(artifact))}, actual {ascii(str(artifact))}")
    if outcome.state != "read":
        raise HarnessError(f"path evidence index missing or unreadable: {ascii(str(artifact))}")
    return outcome.data


@stops.reads_evidence
def _write_index(directory, paths):
    value = {"version": 1, "paths": paths}
    raw = (dump(value) + "\n").encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    components = ("path-indexes", digest + ".json")
    artifact = Path(directory).joinpath(*components)
    files = StateFiles.nofollow_directory(directory)
    probe = files.probe(components).or_local_io()
    try:
        if probe.state == "absent":
            write_json(artifact, value)
    except OSError as error:
        raise HarnessError(f"cannot read or write path evidence index: {ascii(str(artifact))}", stop=stops.make("runtime_failure", "io", data={"error_type": type(error).__name__})) from error
    if probe.state == "refused" or _read_index(files, components, artifact) != raw:
        raise HarnessError(f"path evidence index changed: {ascii(str(artifact))}; preserve the original evidence")
    return {"artifact": str(artifact), "artifact_digest": digest, "count": len(paths)}


@stops.reads_evidence
def validate_indexes(directory, references):
    """Verify durable references without recreating missing or damaged evidence: each digest's complete list."""
    if not isinstance(references, list):
        raise HarnessError("invalid path evidence references")
    lists = {}
    for ref in references:
        if not isinstance(ref, dict) or set(ref) != {"artifact", "artifact_digest", "count"}:
            raise HarnessError("invalid path evidence reference")
        digest = ref["artifact_digest"]
        if (not isinstance(digest, str) or len(digest) != 64
                or any(c not in "0123456789abcdef" for c in digest)
                or type(ref["count"]) is not int or ref["count"] < 0):
            raise HarnessError("invalid path evidence digest or count")
        components = ("path-indexes", digest + ".json")
        artifact = Path(directory).joinpath(*components)
        if ref["artifact"] != str(artifact):
            raise HarnessError(
                f"path evidence index reference changed: expected {ascii(str(artifact))}, "
                f"actual {ascii(ref['artifact'])}")
        raw = _read_index(StateFiles.nofollow_directory(directory), components, artifact)
        if hashlib.sha256(raw).hexdigest() != digest:
            raise HarnessError(f"path evidence index changed: {ascii(str(artifact))}")
        try:
            value = json.loads(raw)
        except ValueError as error:
            raise HarnessError(f"path evidence index missing or unreadable: {ascii(str(artifact))}") from error
        if (not isinstance(value, dict) or set(value) != {"version", "paths"}
                or type(value["version"]) is not int or value["version"] != 1
                or not isinstance(value["paths"], list)
                or any(not isinstance(p, str) for p in value["paths"])
                or len(value["paths"]) != ref["count"]):
            raise HarnessError(f"path evidence index content disagrees with reference: {ascii(str(artifact))}")
        lists[digest] = value["paths"]
    return lists


@stops.reads_evidence
def validate_dispatch_indexes(directory, dispatches):
    references, seen = [], set()
    for entry in dispatches:
        if "path_evidence" in entry:
            if not isinstance(entry["path_evidence"], list):
                raise HarnessError("invalid path evidence references")
            for ref in entry["path_evidence"]:
                identity = dump(ref)
                if identity not in seen:
                    references.append(ref)
                    seen.add(identity)
    validate_indexes(directory, references)


def _path_slots(packet):
    if "changed_files" in packet:
        yield packet, "changed_files"
    instructions = packet.get("instruction_file_changes")
    if isinstance(instructions, dict) and "paths" in instructions:
        yield instructions, "paths"
    for _, node in spine_nodes(packet):
        recovery = node.get("recovery")
        if isinstance(recovery, dict) and "changed_files" in recovery:
            yield recovery, "changed_files"


def project_paths(packet, directory):
    """Project generated path evidence, never acceptance/scope or caller-owned state.

    The allowance is shared across current and nested recovery lists. Lists retain
    their ordering and exact strings in content-addressed artifacts; identical
    lists share an index while their original parent/source fields remain intact.
    """
    result = deepcopy(packet)
    indexes = result.get("path_evidence_indexes", {})
    if not isinstance(indexes, dict) or any(
            not isinstance(ref, dict) or key != ref.get("artifact_digest") for key, ref in indexes.items()):
        raise EvidenceError("invalid path evidence index map", stop=stops.make("evidence", "runtime_integrity"))
    validate_indexes(directory, list(indexes.values()))
    lists = []

    for parent, key in _path_slots(result):
        value = parent[key]
        if isinstance(value, dict) and set(value) == {"path_index"}:
            if not isinstance(value["path_index"], str) or value["path_index"] not in indexes:
                raise EvidenceError("unresolved path evidence index", stop=stops.make("evidence", "runtime_integrity"))
        elif isinstance(value, list) and all(isinstance(path, str) for path in value):
            lists.append((len(dump(value)), parent, key, value))
        else:
            raise EvidenceError("invalid generated path evidence list", stop=stops.make("evidence", "runtime_integrity"))
    remaining = sum(size for size, *_ in lists)
    for size, parent, key, paths in sorted(lists, key=lambda item: item[0], reverse=True):
        if remaining <= INLINE_PATH_CHARS:
            break
        reference = _write_index(directory, paths)
        digest = reference["artifact_digest"]
        indexes[digest] = reference
        parent[key] = {"path_index": digest}
        remaining -= size
    if indexes:
        result["path_evidence_indexes"] = indexes
    return result
