"""Bound worker evidence for fresh dispatches; never an acceptance checkpoint."""

from . import git, stops
from .versions import RUN_SCHEMA_VERSION
from .services import RuntimeService
from copy import deepcopy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time

from .contracts import validate_work_core
from .recovery import evidence_path, returned_result_files, run_files
from .runtime_evidence import optional_bytes, read_or_write
from .worker_receipts import delivered_work_contract
from .util import EvidenceError, HarnessError, dump, fold_name, same_json, write_json

_SHA = re.compile(r"[0-9a-f]{64}\Z")
_SAFE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\Z")


class CheckpointDeclarationError(HarnessError):
    """An optional current declaration is unusable; bound state remains authoritative."""


class _CheckpointValidation:
    """Validated data owned by one synchronous operation, never by a runtime."""

    def __init__(self):
        self.sources = {}
        self.manifests = {}
        self.records = {}


def validate_checkpoints(items):
    if not isinstance(items, list) or len(items) > 16:
        raise HarnessError("checkpoints must be an array of at most 16 entries")
    ids = set()
    for item in items:
        if not isinstance(item, dict) or set(item) != {"id", "summary", "inputs", "evidence", "freshness", "max_age_seconds"}:
            raise HarnessError("invalid checkpoint fields")
        if not isinstance(item["id"], str) or not _SAFE.fullmatch(item["id"]) or fold_name(item["id"]) in ids:
            raise HarnessError("invalid or duplicate checkpoint id")
        ids.add(fold_name(item["id"]))
        if not isinstance(item["summary"], str) or not item["summary"].strip() or len(item["summary"]) > 4000 or "\0" in item["summary"]:
            raise HarnessError("invalid checkpoint summary")
        age = item["max_age_seconds"]
        if type(age) is not int or not 0 <= age <= 86400 or item["freshness"] not in ("content", "volatile"):
            raise HarnessError("invalid checkpoint freshness")
        if item["freshness"] == "content" and (age != 0 or not item["inputs"]):
            raise HarnessError("content checkpoint needs inputs and zero max_age_seconds")
        for field in ("inputs", "evidence"):
            refs = item[field]
            if not isinstance(refs, list) or len(refs) > 8 or field == "evidence" and not refs:
                raise HarnessError("checkpoint file lists must have at most 8 entries and nonempty evidence")
            for ref in refs:
                if (not isinstance(ref, dict) or set(ref) != {"path", "sha256"}
                        or not isinstance(ref["path"], str) or not ref["path"] or len(ref["path"]) > 4096
                        or "\0" in ref["path"] or not isinstance(ref["sha256"], str) or not _SHA.fullmatch(ref["sha256"])):
                    raise HarnessError("invalid checkpoint file reference")
    return items


def _regular_file(path):
    path = Path(path)
    # Reject symlinks in every component, including dangling links.
    if any(p.is_symlink() for p in (path, *path.parents)) or not path.is_file():
        raise HarnessError(f"checkpoint path is not a regular non-symlink file: {path}")
    return path


def _file_digest(path):
    path = _regular_file(path)
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(65536), b""):
                digest.update(chunk)
    except OSError as error:
        stops.keep_local_io(error)
        raise HarnessError(f"cannot read checkpoint file: {path}") from error
    return digest.hexdigest()


def _read(path, limit=None):
    path = _regular_file(path)
    try:
        with path.open("rb") as stream:
            raw = stream.read() if limit is None else stream.read(limit + 1)
    except OSError as error:
        stops.keep_local_io(error)
        raise HarnessError(f"cannot read checkpoint file: {path}") from error
    if limit is not None and len(raw) > limit:
        raise HarnessError("checkpoint evidence exceeds 1 MiB")
    return raw


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _valid_time(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


class ProgressRecovery(RuntimeService):
    def _checkpoint_path(self, path, *, evidence_dispatch=None):
        source = Path(path)
        try:
            checked = source.relative_to(self.context.worktree) if source.is_absolute() else source
        except ValueError:
            checked = source
        if ".." in checked.parts:
            raise HarnessError("checkpoint source uses reserved or unsafe path")
        if any(git.protected_name(p) for p in checked.parts):
            # Only the current worker's command evidence can cross the private
            # state boundary. Check symlinks before canonicalizing the path.
            if source.is_absolute() and evidence_dispatch is not None:
                source = _regular_file(source)
                commands = (self.context.directory / "dispatches" / evidence_dispatch / "commands").resolve()
                if source.resolve().is_relative_to(commands):
                    return source
            raise HarnessError("checkpoint source uses reserved or unsafe path")
        return source if source.is_absolute() else Path(self.context.worktree) / source

    def _checkpoint_source(self, task_id, dispatch_id, source, *, validate_declarations=True, _validation=None):
        expected = self.context.directory / "dispatches" / dispatch_id / "returned-result.json"
        if (not isinstance(source, dict) or source.get("artifact") != str(expected)
                or not isinstance(source.get("artifact_digest"), str) or not _SHA.fullmatch(source["artifact_digest"])):
            raise HarnessError("checkpoint requires bound original result SHA256")
        key = task_id, dispatch_id, source["artifact_digest"], validate_declarations
        if _validation is not None and key in _validation.sources:
            return _validation.sources[key]
        reference = {"artifact": str(expected), "artifact_digest": source["artifact_digest"], "dispatch_id": dispatch_id}
        files = returned_result_files(self.context, dispatch_id)
        evidence_path(files, reference)
        raw = files.read((), limit=None).evidence(reference)
        if _digest(raw) != source["artifact_digest"]:
            # Changed evidence, by class: the load boundary and settling make it load_integrity.
            raise EvidenceError("checkpoint original result changed", stop=stops.make(
                "evidence", "runtime_integrity",
                source=reference))
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError) as error:
            raise HarnessError("checkpoint original result is invalid JSON") from error
        if not isinstance(result, dict) or result.get("task_id") != task_id or result.get("dispatch_id") != dispatch_id:
            raise HarnessError("checkpoint source identity mismatch")
        if not any(d["id"] == dispatch_id and d["role"] == "worker" and d["task_id"] == task_id for d in self.context.run["dispatches"]):
            raise HarnessError("checkpoint source is not a known worker dispatch")
        # The core contract excludes checkpoints and memory proposals; declared
        # checkpoints are checked on their own only when they are being relied on.
        validate_work_core(result, delivered_work_contract(self.context.run, self.context.directory, dispatch_id),
                           self.context.state)
        if validate_declarations:
            validate_checkpoints(result.get("checkpoints", []))
        if _validation is not None:
            _validation.sources[key] = result
        return result

    def _declared_checkpoint_file(self, path, *, digest=False, evidence_dispatch=None):
        # Only reads of worker-declared sources are discardable. Private artifacts
        # and all writes deliberately remain outside this classification.
        try:
            source = self._checkpoint_path(path, evidence_dispatch=evidence_dispatch)
            return _file_digest(source) if digest else _read(source, 1024 * 1024)
        except (HarnessError, OSError) as error:
            raise CheckpointDeclarationError(str(error)) from error

    def record_checkpoints(self, task_id, dispatch_id, result, source):
        # Check authoritative state before interpreting optional new declarations.
        self.validate_checkpoint_links()
        original = self._checkpoint_source(task_id, dispatch_id, source, validate_declarations=False)
        if not same_json({k: v for k, v in original.items() if k not in ("task_id", "dispatch_id")}, result):
            raise EvidenceError("checkpoint result differs from bound original",
                                stop=stops.make("evidence", "runtime_integrity", source=source))
        items = result.get("checkpoints", [])
        if not isinstance(items, list) or len(items) > 16:
            raise CheckpointDeclarationError("checkpoints must be an array of at most 16 entries")
        # Each ID names files in one folder: IDs one filesystem may treat as the
        # same name are duplicates, found before anything is published.
        ids = {}
        for value in (item["id"] for item in items if isinstance(item, dict) and isinstance(item.get("id"), str)):
            if fold_name(value) in ids:
                raise CheckpointDeclarationError("duplicate checkpoint id (compared as file names, ignoring case): "
                                                 + json.dumps([ids[fold_name(value)][:120], value[:120]]))
            ids[fold_name(value)] = value
        if not items:
            return []
        folder = self.context.directory / "checkpoints" / dispatch_id
        resolution_path = self.context.directory / "checkpoints" / "batches" / (dispatch_id + ".json")
        files = run_files(self.context)
        resolution_parts = ("checkpoints", "batches", resolution_path.name)
        folder_status = files.probe(("checkpoints", dispatch_id), expect="directory").or_local_io()
        if folder_status.state == "refused":
            folder_status.evidence({"artifact": str(folder)})
        batches = self.context.run.get("checkpoint_batches")
        batch = next((b for b in batches if b["dispatch_id"] == dispatch_id), None)
        if batch is not None:
            resolution = self._checkpoint_resolution(batch)
            if resolution["source"] != source:
                raise HarnessError("checkpoint batch source conflict")
            return resolution["discarded"]
        resolution_raw = optional_bytes(files, resolution_parts, {"artifact": str(resolution_path)})
        if resolution_raw is not None:
            resolution = self._checkpoint_resolution({"task_id": task_id, "dispatch_id": dispatch_id,
                "artifact": str(resolution_path), "artifact_digest": _digest(resolution_raw)}, raw=resolution_raw)
            if resolution["source"] != source:
                raise HarnessError("checkpoint recovery resolution conflict")
            prepared, discarded = resolution["rows"], resolution["discarded"]
            return self._register_checkpoint_batch(task_id, dispatch_id, source, prepared, discarded, resolution_path)
        existing = [r for r in self.context.run.get("task_checkpoints", []) if r["dispatch_id"] == dispatch_id]
        if existing:
            if len(existing) != len(items):
                raise HarnessError("checkpoint dispatch ledger is incomplete")
            return []
        prepared, discarded, total = [], [], 0
        for item_index, item in enumerate(items):
            try:
                validate_checkpoints([item])
            except HarnessError as error:
                discarded.append({"index": item_index, "reason": str(error)[:2000]})
                continue
            artifact = folder / (item["id"] + ".json")
            parts = ("checkpoints", dispatch_id, artifact.name)
            reference = {"artifact": str(artifact)}
            manifest_raw = optional_bytes(files, parts, reference)
            if manifest_raw is not None:
                try:
                    record = json.loads(manifest_raw)
                except (ValueError, UnicodeError) as error:
                    raise HarnessError("checkpoint recovery artifact corrupt") from error
                if (not same_json(record.get("checkpoint"), item) or record.get("source") != source
                        or record.get("task_id") != task_id or record.get("dispatch_id") != dispatch_id):
                    raise EvidenceError("checkpoint recovery artifact conflict",
                                        stop=stops.make("evidence", "runtime_integrity", source=reference))
                total += self._validate_checkpoint_record(record, folder)
                if total > 16 * 1024 * 1024:
                    raise HarnessError("checkpoint batch exceeds 16 MiB")
            else:
                try:
                    for ref in item["inputs"]:
                        if self._declared_checkpoint_file(ref["path"], digest=True) != ref["sha256"]:
                            raise CheckpointDeclarationError("checkpoint declared input SHA256 mismatch")
                    contents = []
                    for ref in item["evidence"]:
                        raw = self._declared_checkpoint_file(ref["path"], evidence_dispatch=dispatch_id)
                        if _digest(raw) != ref["sha256"]:
                            raise CheckpointDeclarationError("checkpoint declared evidence SHA256 mismatch")
                        contents.append(raw)
                    if total + sum(map(len, contents)) > 16 * 1024 * 1024:
                        raise CheckpointDeclarationError("checkpoint batch exceeds 16 MiB")
                except CheckpointDeclarationError as error:
                    discarded.append({"index": item_index, "reason": str(error)[:2000]})
                    continue
                total += sum(map(len, contents))
                evidence = []
                for index, (ref, raw) in enumerate(zip(item["evidence"], contents)):
                    target = folder / f"{item['id']}-{index}.bin"
                    copied = optional_bytes(files, ("checkpoints", dispatch_id, target.name), {"artifact": str(target)})
                    if copied is not None:
                        if copied != raw:
                            raise HarnessError("checkpoint evidence recovery conflict")
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with target.open("xb") as stream:
                            stream.write(raw)
                            stream.flush()
                            os.fsync(stream.fileno())
                    evidence.append({**ref, "artifact": str(target), "artifact_digest": _digest(raw)})
                recorded_at = time.time()
                dispatch = next(d for d in self.context.run["dispatches"] if d["id"] == dispatch_id)
                origin = dispatch.get("invoked_at")
                if not _valid_time(origin) or origin > recorded_at:
                    origin = None
                record = {"task_id": task_id, "dispatch_id": dispatch_id, "checkpoint": deepcopy(item),
                          "source": deepcopy(source), "recorded_at": recorded_at,
                          "freshness_origin": origin, "evidence": evidence}
                write_json(artifact, record)
                manifest_raw = files.read(parts, limit=None).evidence(reference)
            prepared.append({"task_id": task_id, "dispatch_id": dispatch_id, "checkpoint_id": item["id"],
                             "artifact": str(artifact), "artifact_digest": _digest(manifest_raw)})
        write_json(resolution_path, {"task_id": task_id, "dispatch_id": dispatch_id,
                   "source": deepcopy(source), "rows": prepared, "discarded": discarded})
        return self._register_checkpoint_batch(task_id, dispatch_id, source, prepared, discarded, resolution_path)

    def _register_checkpoint_batch(self, task_id, dispatch_id, source, prepared, discarded, resolution_path):
        files = run_files(self.context).under("checkpoints", "batches", dispatch_id + ".json")
        reference = {"artifact": str(resolution_path)}
        evidence_path(files, reference)
        raw = files.read((), limit=None).evidence(reference)
        batch = {"task_id": task_id, "dispatch_id": dispatch_id,
                 "artifact": str(resolution_path), "artifact_digest": _digest(raw)}
        checkpoints = [*self.context.run["task_checkpoints"], *prepared]
        batches = [*self.context.run["checkpoint_batches"], batch]
        result = deepcopy(discarded)
        for row in prepared:
            self.context.event("task_checkpoint_recorded", **row)
        with self.context.publish():
            self.context.run["task_checkpoints"] = checkpoints
            self.context.run["checkpoint_batches"] = batches
        return result

    def _checkpoint_manifest(self, row, validation):
        files = run_files(self.context).under("checkpoints", row["dispatch_id"], row["checkpoint_id"] + ".json")
        evidence_path(files, row)
        cached = validation.manifests.get(row["artifact"])
        if cached is not None:
            digest, record = cached
            if digest != row["artifact_digest"]:
                raise HarnessError("checkpoint manifest changed")
            return record
        source = {key: row[key] for key in ("artifact", "artifact_digest", "dispatch_id", "task_id")}
        raw = files.read((), limit=None).evidence(source)
        digest = _digest(raw)
        if digest != row["artifact_digest"]:
            raise HarnessError("checkpoint manifest changed")
        try:
            record = json.loads(raw)
        except (ValueError, UnicodeError) as error:
            raise HarnessError("checkpoint manifest invalid JSON") from error
        validation.manifests[row["artifact"]] = digest, record
        return record

    def _checkpoint_resolution(self, batch, *, _validation=None, raw=None):
        validation = _validation if _validation is not None else _CheckpointValidation()
        if (not isinstance(batch, dict) or set(batch) != {"task_id", "dispatch_id", "artifact", "artifact_digest"}
                or not all(isinstance(v, str) for v in batch.values())
                or not _SAFE.fullmatch(batch["dispatch_id"]) or not _SHA.fullmatch(batch["artifact_digest"])):
            raise HarnessError("invalid checkpoint batch reference")
        folder = self.context.directory / "checkpoints" / batch["dispatch_id"]
        if batch["artifact"] != str(self.context.directory / "checkpoints" / "batches" / (batch["dispatch_id"] + ".json")):
            raise HarnessError("invalid checkpoint batch path")
        files = run_files(self.context).under("checkpoints", "batches", batch["dispatch_id"] + ".json")
        evidence_path(files, batch)
        if raw is None:
            raw = files.read((), limit=None).evidence(batch)
        if _digest(raw) != batch["artifact_digest"]:
            raise HarnessError("checkpoint batch resolution changed")
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeError) as error:
            raise HarnessError("checkpoint batch resolution corrupt") from error
        if (not isinstance(value, dict) or set(value) != {"task_id", "dispatch_id", "source", "rows", "discarded"}
                or value["task_id"] != batch["task_id"] or value["dispatch_id"] != batch["dispatch_id"]
                or not isinstance(value["rows"], list) or not isinstance(value["discarded"], list)):
            raise HarnessError("invalid checkpoint batch resolution")
        original = self._checkpoint_source(batch["task_id"], batch["dispatch_id"], value["source"],
                                           validate_declarations=False, _validation=validation)
        items = original.get("checkpoints", [])
        if not isinstance(items, list) or not 1 <= len(items) <= 16:
            raise HarnessError("invalid checkpoint batch declarations")
        discarded = {}
        for entry in value["discarded"]:
            if (not isinstance(entry, dict) or set(entry) != {"index", "reason"}
                    or type(entry["index"]) is not int or not 0 <= entry["index"] < len(items)
                    or entry["index"] in discarded or not isinstance(entry["reason"], str)
                    or not entry["reason"] or len(entry["reason"]) > 2000):
                raise HarnessError("invalid checkpoint discard resolution")
            discarded[entry["index"]] = entry
        expected_items = [item for i, item in enumerate(items) if i not in discarded]
        if len(value["rows"]) != len(expected_items):
            raise HarnessError("checkpoint batch resolution incomplete")
        total = 0
        for row, item in zip(value["rows"], expected_items):
            if (not isinstance(row, dict) or set(row) != {"task_id", "dispatch_id", "checkpoint_id", "artifact", "artifact_digest"}
                    or row["task_id"] != batch["task_id"] or row["dispatch_id"] != batch["dispatch_id"]
                    or not isinstance(item, dict) or row["checkpoint_id"] != item.get("id")
                    or not isinstance(row["checkpoint_id"], str) or not _SAFE.fullmatch(row["checkpoint_id"])
                    or row["artifact"] != str(folder / (row["checkpoint_id"] + ".json"))):
                raise HarnessError("checkpoint batch row conflict")
            record = self._checkpoint_manifest(row, validation)
            if (not isinstance(record, dict) or not same_json(record.get("checkpoint"), item)
                    or record.get("source") != value["source"]):
                raise EvidenceError("checkpoint batch manifest conflict",
                                    stop=stops.make("evidence", "runtime_integrity",
                                                    source={"artifact": row["artifact"]}))
            total += self._validate_checkpoint_record(record, folder, _validation=validation)
            if total > 16 * 1024 * 1024:
                raise HarnessError("checkpoint batch exceeds 16 MiB")
        return value

    def _validate_checkpoint_record(self, record, folder, *, _validation=None):
        validation = _validation if _validation is not None else _CheckpointValidation()
        key = id(record), folder
        if key in validation.records:
            return validation.records[key][1]
        item = record.get("checkpoint")
        validate_checkpoints([item])
        if type(record.get("recorded_at")) not in (int, float) or not 0 <= record["recorded_at"] < float("inf"):
            raise HarnessError("checkpoint timestamp invalid")
        original = self._checkpoint_source(record["task_id"], record["dispatch_id"], record.get("source"),
                                           validate_declarations=False, _validation=validation)
        origin = record.get("freshness_origin")
        if origin is not None:
            dispatch = next(d for d in self.context.run["dispatches"] if d["id"] == record["dispatch_id"])
            invoked_at = dispatch.get("invoked_at")
            if (not _valid_time(origin) or not _valid_time(invoked_at) or origin != invoked_at
                    or origin > record["recorded_at"]):
                raise HarnessError("checkpoint freshness origin differs from source invocation")
        if item not in original.get("checkpoints", []):
            raise HarnessError("checkpoint declaration not bound to source")
        evidence = record.get("evidence")
        if not isinstance(evidence, list) or len(evidence) != len(item["evidence"]):
            raise HarnessError("checkpoint evidence references invalid")
        total = 0
        files = run_files(self.context).under("checkpoints", record["dispatch_id"])
        for index, (ref, declared) in enumerate(zip(evidence, item["evidence"])):
            expected = folder / f"{item['id']}-{index}.bin"
            if ref != {**declared, "artifact": str(expected), "artifact_digest": declared["sha256"]}:
                raise HarnessError("checkpoint cached evidence changed")
            source = {"artifact": str(expected), "artifact_digest": declared["sha256"]}
            raw = files.read((expected.name,), limit=1024 * 1024).evidence(source)
            if _digest(raw) != declared["sha256"]:
                raise HarnessError("checkpoint cached evidence changed")
            total += len(raw)
        # Keep the record alive with its result so object IDs cannot be reused.
        validation.records[key] = record, total
        return total

    @stops.reads_evidence
    def validate_checkpoint_links(self):
        self._validated_checkpoint_links()

    def _validated_checkpoint_links(self):
        validation = _CheckpointValidation()
        rows = self.context.run["task_checkpoints"]
        if self.context.run["schema_version"] != RUN_SCHEMA_VERSION or not isinstance(rows, list):
            raise HarnessError("invalid checkpoint ledger schema")
        seen = set()
        tasks = {t["id"] for t in self.context.run["tasks"]}
        for row in rows:
            if not isinstance(row, dict) or set(row) != {"task_id", "dispatch_id", "checkpoint_id", "artifact", "artifact_digest"}:
                raise HarnessError("invalid checkpoint ledger row")
            if not all(isinstance(row[k], str) for k in row) or not _SAFE.fullmatch(row["dispatch_id"]) or not _SAFE.fullmatch(row["checkpoint_id"]):
                raise HarnessError("invalid checkpoint ledger identity")
            key = row["dispatch_id"], fold_name(row["checkpoint_id"])
            folder = self.context.directory / "checkpoints" / row["dispatch_id"]
            if key in seen or row["task_id"] not in tasks or row["artifact"] != str(folder / (row["checkpoint_id"] + ".json")):
                raise HarnessError("checkpoint ledger reference invalid")
            seen.add(key)
            record = self._checkpoint_manifest(row, validation)
            if not isinstance(record, dict) or record.get("task_id") != row["task_id"] or record.get("dispatch_id") != row["dispatch_id"] or record.get("checkpoint", {}).get("id") != row["checkpoint_id"]:
                raise HarnessError("checkpoint manifest identity mismatch")
            self._validate_checkpoint_record(record, folder, _validation=validation)
        batches = self.context.run.get("checkpoint_batches")
        if not isinstance(batches, list):
            raise HarnessError("invalid checkpoint batch ledger")
        batch_ids = set()
        for batch in batches:
            resolution = self._checkpoint_resolution(batch, _validation=validation)
            dispatch_id = batch["dispatch_id"]
            if dispatch_id in batch_ids or batch["task_id"] not in tasks:
                raise HarnessError("duplicate or unknown checkpoint batch")
            batch_ids.add(dispatch_id)
            if [r for r in rows if r["dispatch_id"] == dispatch_id] != resolution["rows"]:
                raise HarnessError("checkpoint dispatch ledger is incomplete")
        return validation

    def _checkpoint_index(self, rows):
        # Immutable navigation artifact, not new recovery state. Older packets
        # keep their exact index even after the ledger gains more checkpoints.
        value = {"version": 1, "checkpoints": rows}
        raw = (dump(value) + "\n").encode("utf-8")
        digest = _digest(raw)
        folder = self.context.directory / "checkpoints" / "indexes"
        artifact = folder / (digest + ".json")
        if read_or_write(run_files(self.context), ("checkpoints", "indexes", artifact.name), artifact, value) != raw:
            raise HarnessError("checkpoint index changed")
        return {"artifact": str(artifact), "artifact_digest": digest, "count": len(rows)}

    def progress_packet(self, packet, *, task_id=None, role=None, kind=None):
        validation = self._validated_checkpoint_links()
        rows = self.context.run["task_checkpoints"]
        if not rows:
            return packet
        task = packet.get("task", {})
        task_id = task_id or packet.get("task_id") or (task.get("id") if isinstance(task, dict) else None)
        trigger = packet.get("trigger")
        relevant = None
        if kind == "decide":
            # A task decision sees its ready tasks; plan and final decisions only the index.
            relevant = (set(trigger.get("ready", [])) if isinstance(trigger, dict) and trigger.get("kind") == "task"
                        else set())
        if relevant is None and task_id and task_id not in ("final", "run"):
            relevant = {task_id}
        if kind == "final_review" or task_id == "final":
            # Final review runs only after every task is accepted. Its capacity
            # preflight must use that same index-only view, even mid-task.
            relevant = set()
        if relevant is None:
            relevant = {t["id"] for t in self.context.run["tasks"] if t["id"] not in self.context.run.get("accepted", {})}
        def key(row):
            # A later dispatch's checkpoint replaces an earlier one of its task under the
            # same ID, compared as within a batch; entries keep their original spelling.
            return row["task_id"], fold_name(row["checkpoint_id"])
        latest = {key(r): r for r in rows}
        current, history, sources = [], [], {}
        relevant_count = sum(1 for tid, _ in latest if tid in relevant)
        summary_limit = min(500, 4000 // max(1, relevant_count))
        inline_limit = 4000 // max(1, relevant_count)
        for row in rows:
            selected = latest[key(row)] == row
            if not selected and row["task_id"] in relevant:
                history.append(row)
            if not selected or row["task_id"] not in relevant:
                continue
            record = self._checkpoint_manifest(row, validation)
            sources[row["dispatch_id"]] = record["source"]
            item = record["checkpoint"]
            reasons, inputs, changed_indices = [], [], []
            for index, ref in enumerate(item["inputs"]):
                try:
                    actual = _file_digest(self._checkpoint_path(ref["path"]))
                except HarnessError:
                    actual = None
                inputs.append({**ref, "current_sha256": actual})
                if actual != ref["sha256"]:
                    changed_indices.append(index)
            if changed_indices:
                reasons.append("declared inputs changed or missing at indices: " + ",".join(map(str, changed_indices)))
            origin, now = record.get("freshness_origin"), time.time()
            if item["freshness"] == "volatile":
                if not _valid_time(origin) or origin > now:
                    reasons.append("volatile evidence has no valid source invocation time")
                elif item["max_age_seconds"] == 0 or now - origin >= item["max_age_seconds"]:
                    reasons.append("volatile evidence expired")
            entry = {**{k: v for k, v in row.items() if k != "checkpoint_id"},
                     "id": item["id"], "summary": item["summary"][:summary_limit],
                     "summary_truncated": len(item["summary"]) > summary_limit, "freshness": item["freshness"],
                     "max_age_seconds": item["max_age_seconds"],
                     "freshness_origin": record.get("freshness_origin"),
                     "status": "stale" if reasons else "reusable", "reasons": reasons,
                     "input_count": len(inputs), "evidence_count": len(record["evidence"]),
                     "changed_input_indices": changed_indices}
            details = {"inputs": inputs, "evidence": record["evidence"]}
            if len(json.dumps(details, ensure_ascii=True)) <= inline_limit:
                entry.update(details, file_details_omitted=False)
            else:
                # Every original path/hash and copied raw-output reference stays
                # in the SHA-bound manifest. Keep all validity reasons in view.
                entry["file_details_omitted"] = True
            current.append(entry)
        history_count = len(history)
        if len(dump(history)) > 4000:
            history = []
        lists = {"task_checkpoints": current, "checkpoint_sources": sources,
                 "checkpoint_history": history, "checkpoint_history_omitted": history_count - len(history)}
        # Navigation semantics live in shared RULES; an unrelated task gets only the index.
        if not any(lists.values()):
            lists = {}
        return {**packet, **lists, "checkpoint_index": self._checkpoint_index(rows)}
