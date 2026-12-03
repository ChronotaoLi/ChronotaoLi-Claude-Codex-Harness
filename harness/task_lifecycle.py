"""Own task verification/review stages and the atomic acceptance/post-accept handoffs."""
from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from pathlib import Path

from . import acceptance, finding_waivers, git, interrupts, review_conflicts, stops
from .config import PROJECT_FILE
from .context import compact_checks, compact_feedback, instruction_file_changes
from .contracts import review_approved, WORK
from .memory import Memory, MemoryRecordError, validate_proposals
from .input_projection import require_verification_projection, validate_dispatch_indexes as validate_input_dispatch_indexes
from .path_evidence import validate_dispatch_indexes
from .progress import CheckpointDeclarationError
from .recovery import (
    acceptance_review_records, bound_bytes, evidence_json, evidence_path, returned_result_files, run_files,
    snapshot_digest, worker_recovery_context,
)
from .services import RuntimeService
from .continuation import apply_continuation, prepare_continuation
from .review_progress import (
    _frozen_judgment, batch_after, bind_review_source, kept_original, validate_review_source, claim_gaps, claims_for_review,
    bound_deduction, current_deduction, required_findings, delivered_worker_findings, require_frozen_rows,
    require_saved_batch, frozen_request, verify_history,
)
from .verification_plan import candidate_preflight
from .verification import checks_passed
from .worker_receipts import read_worker_source, require_candidate_handoff
from .util import dump, EvidenceError, HarnessError, read_json, same_json, write_json

# The environment-blocked stop message reaches the stop detail and run_stopped;
# it carries an excerpt and the digest-bound full artifact.
ENVIRONMENT_BLOCKER_EXCERPT_CHARS = 2000


def pending_approval(context, pending):
    """The source of a pending acceptance's review that the acceptance gate releases unless an unresolved veto holds it.

    Read only: the gate and an operator's choice on a task conflict derive the same answer; a review that is not
    a qualified approval covering the task's whole history is damaged evidence or a broken invariant.
    """
    tid, run, files = pending["task_id"], context.run, run_files(context)
    validate_review_source(run, tid, pending, files=files, candidate_digest=pending["snapshot_digest"])
    source = pending["review_source"]
    # The pending original is judged again under its frozen request, with the mapping its record saved:
    # it must pass the whole contract and derive approval.
    records = [record for record in run["review_history"].get(tid, []) if record.get("review_source") == source]
    original = {"task_id": tid, "dispatch_id": source["dispatch_id"], **pending["review"]}
    with stops.evidence_reads(source={"dispatch_id": source["dispatch_id"]}):
        if len(records) != 1:
            raise HarnessError("待接受的审阅原件在审阅历史中没有唯一的记录；未提交")
        request, judgment = _frozen_judgment(run, source["dispatch_id"], original, files=files)
        require_frozen_rows(request, records[0].get("required_findings"), dispatch_id=source["dispatch_id"])
        if judgment.state != "valid" or not review_approved(pending["review"]):
            raise HarnessError("待接受的审阅原件在冻结请求下不是合格的批准；未提交")
        if bound_deduction(run, tid, source["dispatch_id"])[0] != current_deduction(run, tid)[0]:
            raise HarnessError("待接受的审阅批准不属于当前裁定轮次；未提交")
    # The coverage gate, on the whole history: every historical blocking
    # finding has a usable resolution on this very snapshot.
    if required_findings(run, tid, pending["snapshot_digest"], files=files):
        raise HarnessError("批准没有覆盖该任务全部历史阻断问题的独立解决处置；未提交", stop=stops.make("runtime_failure", "invariant"))
    return source


def environment_blocked(result, task_id, dispatch_id, artifact, digest, *, invalid_output):
    """The environment-blocked stop: an excerpt in the text, the full artifact in the stop's source."""
    return HarnessError(f"worker 环境受阻：{environment_blocker_excerpt(result)}。"
                        f"完整 worker 结果：{artifact}（SHA256 {digest}）。"
                        f"若必要命令被拒绝，可在{PROJECT_FILE}的 permissions.worker_commands 追加精确命令（目录与 argv）后 resume；"
                        "环境事实有变化可使用 --environment-update FILE 记录补充说明与本地检查；"
                        "原尝试和派发预算仍保留。",
                        stop=stops.make("environment", "worker_blocked", data={"invalid_output": invalid_output},
                                        source={"task_id": task_id, "dispatch_id": dispatch_id,
                                                "artifact": str(artifact), "artifact_digest": digest}))


def environment_blocker_excerpt(result):
    """Blockers then summary, together at most the excerpt bound, truncation stated."""
    text = f"{'；'.join(result['blockers'])} {result['summary']}"
    if len(text) <= ENVIRONMENT_BLOCKER_EXCERPT_CHARS:
        return text
    return (text[:ENVIRONMENT_BLOCKER_EXCERPT_CHARS]
            + f"……（已截断：共 {len(text)} 字符，保留前 {ENVIRONMENT_BLOCKER_EXCERPT_CHARS} 字符）")


class TaskLifecycle(RuntimeService):
    def finish_post_accept(self):
        interrupts.deliver()
        runtime = self.context
        pending = self.context.run.get("pending_post_accept")
        if not pending:
            return False
        completion = pending["completion"]
        payload = pending["payload"]
        tid, commit = payload["task_id"], payload["commit"]
        # These IDs are committed in the same SQLite transaction as the records.
        # A crash after a successful write but before save must not create a version.
        try:
            if not completion.get("task_memory_id"):
                self.context.store.check_current()
                completion["task_memory_id"] = self.context.memory.remember(
                    **completion["task_memory"], operation_id=completion["id"] + ":task")
                self.context.save()
            if completion["knowledge"]["status"] == "pending":
                self.context.store.check_current()
                try:
                    identifiers = self.context.memory.remember_proposals(
                        completion["proposals"], completion["approved_keys"], commit, self.context.run["id"], tid,
                        completion["knowledge_ttl_days"], operation_id=completion["id"] + ":knowledge")
                except MemoryRecordError:
                    raise
                except HarnessError as error:
                    completion["knowledge"] = {"status": "discarded", "reason": str(error)}
                else:
                    completion["knowledge"] = {"status": "promoted", "memory_ids": identifiers}
                self.context.save()
        except MemoryRecordError as error:
            raise HarnessError(f"已接受任务 {tid} 的记忆无法写入；保留接受证据：{error}",
                               stop=stops.make("runtime_failure", "invariant")) from error
        if completion["knowledge"]["status"] == "discarded":
            self.acceptance_event_once("memory_proposals_discarded", completion["id"] + ":discarded",
                                       task_id=tid, reason=completion["knowledge"]["reason"])
        self.acceptance_event_once("task_accepted", completion["id"], task_id=tid, commit=commit)
        # Memory completion precedes any subsequent dispatch.
        self.context.run.pop("pending_post_accept")
        self.context.save()
        self.services.workflow.synchronize_decision_requests()
        return True

    def acceptance_event_once(self, event, event_id, **fields):
        """Recover the event-append/state-save boundary using the stable acceptance ID."""
        path = self.context.directory / "events.jsonl"
        source = {"artifact": str(path)}
        outcome = run_files(self.context).read((path.name,), limit=None)
        with stops.evidence_reads(source=source):
            content = ("" if outcome.state == "absent" and outcome.step.leaf
                       else outcome.evidence(source).decode("utf-8"))
        content = content.replace("\r\n", "\n").replace("\r", "\n")
        for line in content.splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and record.get("event_id") == event_id:
                return
        if content and not content.endswith("\n"):
            # Preserve a partial final append as evidence without joining the retry to it.
            with path.open("a", encoding="utf-8") as stream:
                stream.write("\n")
        self.context.event(event, event_id=event_id, **fields)

    def task_attempt(self, task, directive):
        """Start one worker for a saved directive or a direct dispatch (instruction None)."""
        tid = task["id"]
        self.services.budgets.require_task_attempt(tid)
        self.context.run["current_task"] = tid
        self.context.save()
        self.context.checkpoint()
        feedback = compact_feedback(self.context.run.get("feedback"))
        result = self.services.dispatch.dispatch("worker", "implement", tid, WORK,
                 {"goal": self.context.run["goal"], "task": task, "base_commit": self.context.run["expected_head"],
                  "instruction": directive["instruction"],
                  "feedback": feedback,
                  "recovery": worker_recovery_context(self.context.run, self.context.directory, tid, feedback=feedback),
                  "dependencies": {d: self.services.packets.accepted_context()[d] for d in task["depends_on"]},
                  "handoff_targets": self.services.workflow.handoff_targets(tid),
                  "verification_commands": self.context.config.data["verification"]["commands"],
                  "tool_constraints": self.services.packets.tool_constraints()}, task=task)
        if result is None:
            # An invalid output was one spent work attempt; scheduling continues.
            return False
        return self.publish_worker_result(task, result)

    def replay_worker(self):
        key = self.services.worker_receipts.pending()
        if key is None:
            return None
        receipt = self.context.run["worker_receipts"][key]
        entry = self.services.worker_receipts.entry(receipt)
        task = next(t for t in self.context.run["tasks"] if t["id"] == entry["task_id"])
        result = self.services.dispatch.dispatch("worker", "implement", task["id"], WORK, {}, task=task)
        if result is None:
            return False
        return self.publish_worker_result(task, result)

    def publish_worker_result(self, task, result):
        runtime = self.context
        tid = task["id"]
        key = f"worker:implement:{tid}"
        receipt = self.context.run["worker_receipts"][key]
        # The handoff binds the candidate of the sealed return, never a later one.
        candidate_digest = self.services.worker_receipts.sealed_candidate(key)
        if snapshot_digest(self.context.snapshot()) != candidate_digest:
            raise HarnessError("worker candidate changed before handoff publication", stop=stops.make("workspace_mismatch", "candidate_changed", source={"task_id": tid}))
        attempt = receipt["attempt"]
        paths = git.check_scope(self.context.worktree, task["allowed_paths"], binding=self.context.run["worktree_binding"],
                                task_id=tid)
        worker_dispatch = self.services.worker_receipts.entry(receipt)
        worker_artifact = receipt["artifact"]
        raw_worker, worker_digest = bound_bytes(returned_result_files(self.context, worker_dispatch["id"]),
                                                receipt, "worker")
        with stops.evidence_reads(source={"artifact": str(worker_artifact), "dispatch_id": worker_dispatch["id"],
                                          "task_id": tid}):
            stored_worker = json.loads(raw_worker)
            if (not isinstance(stored_worker, dict) or worker_dispatch["role"] != "worker"
                    or worker_dispatch["task_id"] != tid
                    or stored_worker.get("dispatch_id") != worker_dispatch["id"]
                    or stored_worker.get("task_id") != tid
                    or not same_json({key: value for key, value in stored_worker.items()
                                      if key not in ("task_id", "dispatch_id")}, result)):
                raise HarnessError("worker 返回产物与当前任务结果不一致；保留现场")
        worker_source = {"worker_artifact": worker_artifact, "worker_artifact_digest": worker_digest}
        if result["status"] == "blocked" and result.get("decision_requests"):
            self.context.event("decision_requests_discarded", task_id=tid, dispatch_id=worker_dispatch["id"],
                          reason="handoff requests do not apply to blocked worker results",
                          count=len(result["decision_requests"]), **worker_source)
        checkpoints_discarded = None
        try:
            discarded = self.services.progress.record_checkpoints(tid, worker_dispatch["id"], result,
                                    {"artifact": str(worker_artifact), "artifact_digest": worker_source["worker_artifact_digest"]})
            if discarded:
                reason = "; ".join(f"checkpoint[{item['index']}]: {item['reason']}" for item in discarded)
                self.context.event("checkpoints_discarded", task_id=tid, dispatch_id=worker_dispatch["id"],
                           reason=reason, discarded=discarded)
                checkpoints_discarded = {"task_id": tid, "dispatch_id": worker_dispatch["id"],
                                         "reason": reason[:2000], "count": len(discarded)}
        except CheckpointDeclarationError as error:
            self.context.event("checkpoints_discarded", task_id=tid, dispatch_id=worker_dispatch["id"], reason=str(error))
            checkpoints_discarded = {"task_id": tid, "dispatch_id": worker_dispatch["id"],
                                     "reason": str(error)[:2000]}
        try:
            self.services.workflow.validate_handoff_requests(tid, result)
        except HarnessError as error:
            # An invalid output like any other: one spent attempt, no stop. Its
            # valid checkpoints stay registered for the next worker (R8).
            self.services.worker_receipts.reject(key, error, "result_rejected", status="invalid", invalid_output={
                "artifact": str(worker_artifact), "artifact_digest": worker_source["worker_artifact_digest"]})
            return False
        if snapshot_digest(self.context.snapshot()) != candidate_digest:
            raise HarnessError("worker candidate changed during handoff preparation", stop=stops.make("workspace_mismatch", "candidate_changed", source={"task_id": tid}))
        if result["status"] == "blocked":
            snapshot = self.context.snapshot()
            if snapshot_digest(snapshot) != candidate_digest:
                raise HarnessError("worker candidate changed before blocker publication", stop=stops.make("workspace_mismatch", "candidate_changed", source={"task_id": tid}))
            worker_receipts = self.services.worker_receipts
            feedback = {"task_id": tid, "worker": result, "attempt": attempt,
                        "snapshot_digest": candidate_digest, **worker_source}
            if result["blocker_kind"] == "continuation":
                continuation = prepare_continuation(runtime, tid, result,
                    {"dispatch_id": worker_dispatch["id"], "artifact": str(worker_artifact),
                     "artifact_digest": worker_source["worker_artifact_digest"]}, snapshot)
                consumption = worker_receipts.prepare_consume(key, "continuation")
                with runtime.publish():
                    runtime.run["feedback"] = feedback
                    apply_continuation(runtime, continuation)
                    worker_receipts.apply_consume(consumption)
                return False
            budgets = self.services.budgets
            exemption = budgets.prepare_attempt_exemption(worker_dispatch, result, worker_source)
            if checkpoints_discarded is not None:
                feedback["checkpoints_discarded"] = checkpoints_discarded
            consumption = worker_receipts.prepare_consume(key, result["blocker_kind"] + "_blocked")
            with runtime.publish():
                runtime.run["feedback"] = feedback
                budgets.apply_attempt_exemption(worker_dispatch, exemption)
                worker_receipts.apply_consume(consumption)
            if result["blocker_kind"] == "operator":
                self.services.workflow.synchronize_decision_requests()
                raise self.services.workflow.decision_required(self.services.workflow.task_decision_gate(tid))
            if result["blocker_kind"] != "task":
                raise environment_blocked(result, tid, worker_dispatch["id"], worker_artifact,
                                          worker_source["worker_artifact_digest"], invalid_output=False)
            return False
        pending = {"task_id": tid, "attempt": attempt, "stage": "verifying",
            "snapshot_digest": candidate_digest,
            "worker_result": result, **worker_source, "verification_rounds": 0}
        worker_receipts = self.services.worker_receipts
        consumption = worker_receipts.prepare_consume(key, "pending_task")
        with runtime.publish():
            runtime.run["pending_task"] = pending
            worker_dispatch["candidate_handoff"] = {"snapshot_digest": candidate_digest,
                                                    "artifact_digest": worker_digest}
            worker_receipts.apply_consume(consumption)
        return self.continue_task()

    def publish_invalid_blocker(self, task, key, result, judgment):
        """Keep an invalid blocked report binding: feedback, route and consumption in one save.

        A readable environment, operator or task blocker keeps its route with the
        original result in feedback; any other blocked output is a task blocker
        without a ``worker`` entry, so the next step derives a commander decide.
        Neither earns an exemption.
        """
        tid = task["id"]
        receipt = self.context.run["worker_receipts"][key]
        entry = self.services.worker_receipts.entry(receipt)
        artifact = Path(receipt["artifact"])
        digest = receipt["artifact_digest"]
        error, route = judgment.error, judgment.route
        feedback = {"task_id": tid, "attempt": receipt["attempt"],
                    "snapshot_digest": snapshot_digest(self.context.snapshot()),
                    "worker_artifact": str(artifact), "worker_artifact_digest": digest, "output_error": str(error)}
        if judgment.readable and route == result.get("blocker_kind"):
            feedback["worker"] = result
        # Inspect Git before any handoff field changes: an interruption inside it
        # must not leave new feedback beside the unconsumed receipt.
        recovery = self.services.workflow.worker_recovery(tid, entry["id"], artifact.parent)
        changes = {"status": "invalid_blocked", "error": feedback["output_error"],
                   "worker_outcome": route + "_blocked"}
        worker_receipts = self.services.worker_receipts
        consumption = worker_receipts.prepare_consume(key, "invalid_blocker")
        with self.context.publish():
            self.context.run["feedback"] = feedback
            entry.update(changes)
            self.context.run.setdefault("worker_recovery", {})[tid] = recovery
            worker_receipts.apply_consume(consumption)
        self.services.receipts.observe_invalid(entry)
        if route == "operator":
            self.services.workflow.synchronize_decision_requests()
            raise self.services.workflow.decision_required(self.services.workflow.task_decision_gate(tid))
        if route == "environment":
            raise environment_blocked(result, tid, entry["id"], artifact, digest, invalid_output=True)
        return None

    def check_task_scope(self, task):
        runtime = self.context
        try:
            return git.check_scope(self.context.worktree, task["allowed_paths"], binding=self.context.run["worktree_binding"],
                                   task_id=task["id"])
        except HarnessError as error:
            raise HarnessError(f"{error}。工作树：{self.context.worktree}；请先核对并清理越界修改，再 resume。"
                               "现场与证据已保留，本次预检不会派发 worker。", stop=error.stop) from error

    def read_invalidated_review(self, pending, key):
        """Read the unregistered original and its digest without changing the ledger."""
        source = self.context.run["review_receipts"].get(key)
        if not source:
            return None
        receipts = self.services.receipts
        if not receipts.returned(source):
            return None  # A provider invocation that never returned a result.
        artifact = Path(source["artifact"])
        dispatch_id = source["dispatch_id"]
        # Check the original batch before reading or binding the artifact. Registration consumes its receipt in the
        # same save, so a receipt of a registered dispatch is damaged evidence, refused by the replay's gate.
        if "required_findings" not in pending:
            raise HarnessError("审阅阶段缺少必需问题对照；保留证据", stop=stops.make("runtime_failure", "invariant"))
        require_saved_batch(self.context.run, pending["task_id"], pending["snapshot_digest"],
                            pending["required_findings"], files=run_files(self.context), receipt=source)
        origin = {"artifact": str(artifact), "dispatch_id": dispatch_id}
        read = receipts.artifact_files(source).read(("returned-result.json",), limit=None)
        # Retain the source contract of the evidence validator for unsafe file types.
        raw = read.evidence(None if read.found in ("symlink", "fifo") else origin)
        return raw, hashlib.sha256(raw).hexdigest(), origin

    def invalidated_review(self, pending, source, raw, digest, origin):
        """Prepare an independent history record once the receipt has a saved digest."""
        if digest != source["artifact_digest"]:
            raise EvidenceError("审阅原始结果已改变；禁止通过候选变化丢弃证据", stop=stops.make("evidence", "runtime_integrity", source=origin))
        result = kept_original(raw)
        # Judged under the request its dispatch froze; the traversals judge it again, never by this record's marks.
        judgment = self.services.receipts.review_judgment(source, result)
        review_source = {**origin, "artifact_digest": digest, "snapshot_digest": source["snapshot_digest"]}
        record = deepcopy({
            "status": "invalidated", "attempt": pending["attempt"], **review_source,
            "verification": pending.get("verification"), "diff_artifact": pending.get("diff_artifact"),
            "reason": "候选已变化；原结果仅作待复核证据，不构成当前候选的批准",
            "review_source": review_source, "required_findings": pending["required_findings"],
        })
        if "candidate_size" in pending:
            record["candidate_size"] = deepcopy(pending["candidate_size"])
        if not judgment.readable:
            # Kept with only its source: malformed data remains inspectable without presenting it as a review.
            record["validation_error"] = str(judgment.error)
        else:
            record["review"] = {k: v for k, v in result.items() if k not in ("task_id", "dispatch_id")}
            if judgment.error is not None:
                record["validation_error"] = str(judgment.error)
        return record

    @stops.reads_evidence
    def start_rereview(self, grant, *, reverify=False):
        tid, source = grant
        runtime, run = self.context, self.context.run
        files = run_files(runtime)
        progress = verify_history(run, tid, files=files)
        if not finding_waivers.rejection_covered(progress.steps[-1], progress.waived):
            raise HarnessError("重审来源无法证实原否决已获裁定；保留现场")
        attempt = source["attempt"]
        worker = source["worker_source"]
        original = read_worker_source(runtime, tid, worker)
        require_candidate_handoff(run, tid, worker, attempt, source["snapshot_digest"])
        if original["status"] != "completed":
            raise HarnessError("重审来源的 worker 未完成任务；保留现场")
        request = frozen_request(run, source["review_source"]["dispatch_id"], files=files)
        packet = request["input"]["packet"]
        proposals = packet.get("proposed_memories")
        evidence_fields = ("snapshot_digest", "diff_artifact", "snapshot_artifact", "verification")
        if (not isinstance(proposals, list) or not isinstance(source.get("candidate_size"), dict)
                or any(not isinstance(source.get(key), str) or not source[key] for key in evidence_fields)):
            raise HarnessError("重审来源缺少已验证的候选或记忆提议；保留现场")
        pending = {key: deepcopy(source[key]) for key in (*evidence_fields, "attempt", "candidate_size")}
        pending.update(task_id=tid, stage="reviewing", proposals=proposals,
                       worker_result={key: value for key, value in original.items() if key not in ("task_id", "dispatch_id")},
                       worker_artifact=worker["artifact"], worker_artifact_digest=worker["artifact_digest"],
                       rereview=finding_waivers.preparation_marker(run, tid, source))
        folder = self.services.verification.verification_directory(tid, attempt)
        verification = Path(pending["verification"])
        match = re.fullmatch(r"retry-([1-9][0-9]*)", verification.parent.name)
        round_number = int(match[1]) if match else 1
        expected = folder if round_number == 1 else folder / f"retry-{round_number}"
        if verification != expected / "results.json":
            raise HarnessError("重审验证路径与原任务尝试不符；保留现场")
        pending["verification_rounds"] = round_number
        self.rereview_evidence(pending, packet=packet)
        pending["required_findings"] = required_findings(run, tid, pending["snapshot_digest"], files=files)
        if "pending_directive" in run:
            pending["superseded_directive"] = deepcopy(run["pending_directive"])
        finding_waivers.validate_task_preparation(run, pending)
        interrupts.deliver()
        with runtime.publish():
            run["pending_task"] = pending
            run.pop("pending_directive", None)
        scope = pending["task_id"]
        runtime.observe("rereview_prepared", scope=scope, task_id=scope,
                        review_dispatch_id=pending["rereview"]["review_dispatch_id"],
                        snapshot_digest=pending["snapshot_digest"], attempt=pending["attempt"])

    @stops.reads_evidence
    def rereview_evidence(self, pending, *, packet=None):
        folder = run_files(self.context).under("verification", "tasks", pending["task_id"], str(pending["attempt"]))
        if pending["verification_rounds"] > 1:
            folder = folder.under(f"retry-{pending['verification_rounds']}")
        checks = evidence_json(folder.under("results.json"), pending["verification"])
        if not isinstance(checks, list) or not all(isinstance(check, dict) for check in checks) or not checks_passed(checks):
            raise HarnessError("重审来源的验证未通过；保留现场")
        if packet is None:
            request = frozen_request(self.context.run, pending["rereview"]["review_dispatch_id"],
                                     files=run_files(self.context))
            packet = request["input"]["packet"]
        require_verification_projection(self.context.directory, packet, compact_checks(checks))
        if not same_json(pending["proposals"], packet.get("proposed_memories")):
            raise HarnessError("重审记忆提议与原冻结请求不符；保留现场")
        snapshot = evidence_json(folder.under("snapshot.json"), pending["snapshot_artifact"])
        if snapshot_digest(snapshot) != pending["snapshot_digest"]:
            raise HarnessError("重审来源的快照与原候选不符；保留现场")
        diff = folder.under("change.diff")
        source = {"artifact": pending["diff_artifact"]}
        evidence_path(diff, source)
        diff.read((), limit=None).evidence(source)
        return checks

    def continue_task(self):
        runtime = self.context
        pending = self.context.run["pending_task"]
        tid, attempt = pending["task_id"], pending["attempt"]
        task = next(t for t in self.context.run["tasks"] if t["id"] == tid)
        self.context.ensure_exited()
        if git.head(self.context.worktree, binding=self.context.run["worktree_binding"]) != self.context.run["expected_head"]:
            raise HarnessError("任务恢复前 HEAD 与检查点不同；保留现场", stop=stops.make("workspace_mismatch", "head_changed", data={"expected_head": self.context.run["expected_head"]}, source={"task_id": tid}))
        paths = self.check_task_scope(task)
        key = f"reviewer:review:{tid}"
        snapshot = self.context.snapshot()
        if snapshot_digest(snapshot) != pending["snapshot_digest"]:
            # The kept original, the gate's end and the receipt's consumption are one step: a kept
            # original beside its receipt would make a resumed gate replay a registered dispatch.
            source = self.context.run["review_receipts"].get(key)
            original = None
            if source is not None:
                receipts = self.services.receipts
                settlement = receipts.settlement(key)
                if settlement.kind == "captured":
                    receipts.validate_terminal_capture(source)
                if settlement.kind == "recoverable":
                    receipts.settle_return(key)
                if settlement.kind in ("returned", "recoverable"):
                    original = self.read_invalidated_review(pending, key)
                elif settlement.kind == "invalid":
                    # Undecodable, it is consumed below without a record; its request is checked like any original's.
                    receipts.review_request(source)
            kept = []
            if original is not None:
                raw, digest, origin = original
                if "artifact_digest" not in source:
                    # A returned artifact can precede its receipt's digest. Bind the
                    # first bytes durably before using them or accepting a later read.
                    source["artifact_digest"] = digest
                    self.context.save()
                kept.append(self.invalidated_review(pending, source, raw, digest, origin))
            feedback = {"task_id": tid, "recovery": {
                "error": "任务候选已变化；旧验证及审阅失效，重新执行任务",
                "verification": pending.get("verification")}}
            interrupts.deliver()
            with self.context.publish():
                self.context.run["review_history"].setdefault(tid, []).extend(kept)
                self.context.run.pop("pending_task")
                self.context.run["review_receipts"].pop(key, None)
                self.context.run["feedback"] = feedback
            self.context.event("pending_task_invalidated", task_id=tid)
            return False
        if pending["stage"] == "verifying":
            worker_id = Path(pending["worker_artifact"]).parent.name
            full_result = {"task_id": tid, "dispatch_id": worker_id, **pending["worker_result"]}
            required = required_findings(self.context.run, tid, pending["snapshot_digest"], files=run_files(self.context))
            delivered = delivered_worker_findings(self.context, tid, worker_id)
            # Only source reads occurred since this snapshot; verification will
            # independently rehash after its commands have run.
            preflight = candidate_preflight(task, full_result, worktree=self.context.worktree,
                candidate_snapshot=snapshot, current_snapshot=snapshot,
                worker_artifact=pending["worker_artifact"],
                worker_artifact_digest=pending["worker_artifact_digest"], worker_dispatch_id=worker_id,
                worker_files=returned_result_files(self.context, worker_id))
            # A copy that differs from its original is damaged: its claims name nothing to check.
            if not any(failure["code"] == "worker_source_invalid" for failure in preflight["failures"]):
                preflight["failures"].extend(claim_gaps(full_result, delivered, snapshot))
            preflight["passed"] = not preflight["failures"]
            preflight_path = self.context.directory / "preflight" / tid / str(attempt) / "result.json"
            write_json(preflight_path, preflight)
            if not preflight["passed"]:
                feedback = {"task_id": tid, "preflight": preflight, "artifact": str(preflight_path)}
                with self.context.publish():
                    self.context.run["feedback"] = feedback
                    self.context.run.pop("pending_task")
                self.context.event("candidate_preflight_failed", task_id=tid, artifact=str(preflight_path))
                return False
            verification_round = pending["verification_rounds"] + 1
            folder = self.services.verification.verification_directory(tid, attempt)
            if verification_round > 1:
                folder /= f"retry-{verification_round}"
            verification = str(folder / "results.json")
            with runtime.publish():
                pending.update(required_findings=required, verification_rounds=verification_round,
                               verification=verification)
            checks = self.services.verification.verify(tid, attempt, artifact_dir=folder, before=snapshot)
            if not checks_passed(checks):
                feedback = {"task_id": tid, "verification": compact_checks(checks)}
                with self.context.publish():
                    self.context.run["feedback"] = feedback
                    self.context.run.pop("pending_task")
                self.context.event("verification_failed", task_id=tid)
                return False
            paths = self.check_task_scope(task)
            evidence = folder / "change.diff"
            raw = git.diff_bytes(self.context.worktree, binding=self.context.run["worktree_binding"])
            evidence.write_bytes(raw)
            # Measured on the bytes just written and published with the stage; readers take it, never recount.
            size = {**git.diff_stats(raw), "base_commit": snapshot["head"]}
            snapshot_artifact = folder / "snapshot.json"
            write_json(snapshot_artifact, snapshot)
            try:
                proposals = validate_proposals(pending["worker_result"].get("proposed_memories", []), self.context.worktree)
            except EvidenceError:
                raise  # an optional proposal is discarded locally; changed evidence is not
            except HarnessError as error:
                proposals = []
                self.context.event("memory_proposals_discarded", task_id=tid, reason=str(error))
            diff_artifact, snapshot_path = str(evidence), str(snapshot_artifact)
            with runtime.publish():
                pending.update(stage="reviewing", proposals=proposals,
                               diff_artifact=diff_artifact, snapshot_artifact=snapshot_path, candidate_size=size)
        evidence = Path(pending["diff_artifact"])
        snapshot_artifact = Path(pending["snapshot_artifact"])
        reviewed_digest = pending["snapshot_digest"]
        files = run_files(runtime).under("verification", "tasks", tid, str(attempt))
        if pending["verification_rounds"] > 1:
            files = files.under(f"retry-{pending['verification_rounds']}")
        checks = (self.rereview_evidence(pending) if "rereview" in pending else
                  evidence_json(files.under("results.json"), pending["verification"]))
        proposals = pending["proposals"]
        if "required_findings" not in pending:
            raise HarnessError("审阅阶段缺少必需问题对照；保留证据")
        required = pending["required_findings"]
        # The saved mapping is rechecked against the history before its review is dispatched or replayed.
        require_saved_batch(self.context.run, tid, reviewed_digest, required, files=run_files(self.context),
                            receipt=self.context.run["review_receipts"].get(key))
        delivered = delivered_worker_findings(self.context, tid, Path(pending["worker_artifact"]).parent.name)
        message = self.review_worker_message(pending)
        review = self.services.receipts.dispatch_review("review", tid,
                 {"goal": self.context.run["goal"], "task": task, "base_commit": self.context.run["expected_head"], "changed_files": paths,
                  "instruction_file_changes": instruction_file_changes(paths),
                  "diff_artifact": str(evidence), "verification": compact_checks(checks),
                  "ignored_paths": self.context.ignored_inventory(),
                  "required_findings": required,
                  "repair_claims": claims_for_review(required, delivered, pending["worker_result"].get("repair_claims")),
                  "recovery": worker_recovery_context(self.context.run, self.context.directory, tid),
                  "proposed_memories": proposals,
                  "decision_requests": deepcopy(pending["worker_result"].get("decision_requests", [])),
                  "commit_message": message,
                  "tool_constraints": self.services.packets.tool_constraints()}, task=task, required=required)
        # One record per review batch of this verified candidate, each in its own file;
        # the history is unchanged until registration, so a replay names the same file.
        batch = 1 + sum(item.get("diff_artifact") == pending["diff_artifact"]
                        for item in self.context.run["review_history"].get(tid, []))
        review_artifact = evidence.parent / ("review.json" if batch == 1 else f"review-{batch}.json")
        record = {"attempt": attempt, "review": review, "diff_artifact": str(evidence),
                  "verification": str(evidence.parent / "results.json"), "artifact": str(review_artifact),
                  "snapshot_digest": reviewed_digest, "snapshot_artifact": str(snapshot_artifact),
                  "candidate_size": deepcopy(pending["candidate_size"]),
                  "required_findings": deepcopy(required)}
        record["review_source"] = bind_review_source(self.context, "review", tid, review, reviewed_digest)
        record["dispatch_id"] = record["review_source"]["dispatch_id"]
        if pending.get("worker_artifact"):
            record["worker_source"] = {"dispatch_id": Path(pending["worker_artifact"]).parent.name,
                                       "artifact": pending["worker_artifact"],
                                       "artifact_digest": pending["worker_artifact_digest"]}
        write_json(review_artifact, record)
        approved = review_approved(review)
        # Computed after the record file and before any ledger change: an approving batch completes
        # the approval only if no historical blocking finding still lacks a resolution on this candidate.
        remaining = (batch_after(self.context.run, tid, reviewed_digest, required, files=run_files(self.context),
                                 records=[*self.context.run["review_history"].get(tid, []), record])
                     if approved else [])
        # Only the batch that completes an approval reads its memory approvals.
        approved_keys = [] if remaining else self.approved_memory_keys(tid, review, proposals)
        if approved and not remaining:
            try:
                self.context.memory.check_proposals(proposals, approved_keys)
            except EvidenceError:
                raise  # an optional proposal is discarded locally; changed evidence is not
            except HarnessError as error:
                approved_keys = []
                self.context.event("memory_proposals_discarded", task_id=tid, reason=str(error))
        outcome = self._finish_review(pending, record, paths, approved_keys, remaining)
        if outcome == "next_batch":
            self.context.event("review_batch_approved", task_id=tid, dispatch_id=record["dispatch_id"],
                               next_batch=len(remaining))
            return False
        if outcome == "rejected":
            self.context.event("review_rejected", task_id=tid)
            return False
        interrupts.deliver()
        return self.accept_pending()

    @stops.reads_evidence
    def review_worker_message(self, pending):
        """The commit message a task review sees, read from the sealed original of this phase.

        Every packet build rereads the original by its bound digest and requires
        the ledger's worker result to equal it, so a resumed review cannot be
        shown a message other than the one acceptance will commit.
        """
        artifact = pending.get("worker_artifact")
        source = {"artifact": artifact, "artifact_digest": pending.get("worker_artifact_digest"),
                  "dispatch_id": Path(artifact).parent.name if isinstance(artifact, str) else None}
        original = read_worker_source(self.context, pending["task_id"], source)
        if (not same_json({k: v for k, v in original.items() if k not in ("task_id", "dispatch_id")},
                          pending["worker_result"])
                or original["status"] != "completed"):
            raise HarnessError("worker 结果台账与原件不同；保留现场")
        return deepcopy(original["commit_message"])

    @stops.reads_evidence
    def approved_worker_message(self, pending):
        """The commit message of the worker result that the approving review bound.

        pending_acceptance.worker_source must equal the source of the review record
        that approved this candidate, for the same work attempt; the original is
        then read by its digest. Read once per acceptance, before its snapshot check.
        """
        tid, source = pending["task_id"], pending.get("worker_source")
        records = [record for record in self.context.run["review_history"].get(tid, [])
                   if record.get("review_source") == pending.get("review_source")]
        entries = [entry for entry in self.context.run["dispatches"]
                   if isinstance(source, dict) and entry.get("id") == source.get("dispatch_id")]
        if (len(records) != 1 or records[0].get("status") == "invalidated"
                or records[0].get("worker_source") != source
                or records[0].get("artifact") != pending.get("review_artifact")
                or records[0].get("attempt") != pending.get("attempt")
                or records[0].get("snapshot_digest") != pending.get("snapshot_digest")
                or len(entries) != 1 or (entries[0].get("worker_receipt") or {}).get("attempt") != pending.get("attempt")):
            raise HarnessError("待接受的 worker 来源与批准它的审阅不符；保留现场")
        original = read_worker_source(self.context, tid, source)
        if original["status"] != "completed":
            raise HarnessError("待接受的 worker 来源与批准它的审阅不符；保留现场")
        return original["commit_message"]

    def approved_memory_keys(self, task_id, review, proposals):
        """Keep only approvals of this candidate's proposals; discard the rest on their own (R8)."""
        raw = review.get("approved_memory_keys")
        known = {proposal["key"] for proposal in proposals}
        kept = (list(dict.fromkeys(key for key in raw if isinstance(key, str) and key in known))
                if isinstance(raw, list) else [])
        discarded = (([key for key in raw if not isinstance(key, str) or key not in known]
                      + [key for index, key in enumerate(raw) if isinstance(key, str) and key in raw[:index]])
                     if isinstance(raw, list) else [raw])
        if discarded:
            # Observation only; an interruption before the review save may repeat it.
            self.context.event("memory_proposals_discarded", task_id=task_id,
                               reason="approved keys that are not proposals of this candidate were discarded",
                               discarded_keys=[key for key in discarded if isinstance(key, str)])
        return kept

    def _require_handoff(self, field, pending, *destinations):
        """Validate the live source before replacing any durable task phase."""
        run = self.context.run
        if (run.get(field) is not pending or pending["task_id"] in run["accepted"]
                or any(destination in run for destination in destinations)):
            raise HarnessError("任务阶段转换冲突；保留原阶段和证据", stop=stops.make("runtime_failure", "invariant"))

    def _finish_review(self, pending, record, paths, approved_keys, remaining):
        """Save review history and its successor phase together, before acceptance.

        An approving batch that leaves findings without a resolution on this
        candidate keeps the reviewing stage with the next batch's mapping,
        saved with its record and the receipt's removal. Every value is
        computed first; the ledger changes in one transition.
        """
        runtime = self.context
        self._require_handoff("pending_task", pending, "pending_acceptance", "pending_post_accept")
        if pending["stage"] != "reviewing":
            raise HarnessError("任务必须完成验证后才能登记审阅结果", stop=stops.make("runtime_failure", "invariant"))
        tid, review = pending["task_id"], record["review"]
        approved = review_approved(review)
        key = f"reviewer:review:{tid}"
        if approved and remaining:
            outcome, mapping = "next_batch", deepcopy(remaining)
        elif approved:
            outcome = "approved"
            successor = {"task_id": tid, "attempt": pending["attempt"], "files": paths,
                "review": review, "review_artifact": record["artifact"],
                "review_source": deepcopy(record["review_source"]),
                "snapshot_digest": record["snapshot_digest"], "snapshot_artifact": record["snapshot_artifact"],
                "verification": record["verification"], "proposals": pending["proposals"],
                "approved_keys": approved_keys}
            if pending.get("worker_artifact"):
                successor.update(
                    worker_source={"artifact": pending["worker_artifact"],
                                   "artifact_digest": pending["worker_artifact_digest"],
                                   "dispatch_id": Path(pending["worker_artifact"]).parent.name},
                    decision_requests=deepcopy(pending["worker_result"].get("decision_requests", [])))
        else:
            outcome = "rejected"
            # Named by its dispatch: its dispositions reach a packet only through that dispatch's checked mapping.
            successor = {"task_id": tid, "review": review, "artifact": record["artifact"],
                         "review_dispatch_id": record["review_source"]["dispatch_id"]}
        with self.context.publish():
            self.context.run["review_history"].setdefault(tid, []).append(record)
            self.context.run["review_receipts"].pop(key, None)
            if outcome == "next_batch":
                pending["required_findings"] = mapping
            else:
                self.context.run.pop("pending_task")
                self.context.run["pending_acceptance" if approved else "feedback"] = successor
        return outcome

    def task_memory_record(self, task, pending, commit, paths):
        """The accepted task's memory record fields; the preflight uses a same-length placeholder commit."""
        run_id, tid = self.context.run["id"], task["id"]
        detail = {"commit": commit, "summary": pending["review"]["summary"], "summary_source": "reviewer",
                  "changed_file_count": len(paths), "finding_count": len(pending["review"]["findings"]),
                  "verification": pending["verification"], "review_artifact": pending["review_artifact"],
                  "snapshot_artifact": pending["snapshot_artifact"]}
        record = {"key": f"task:{run_id}:{tid}", "abstract": task["title"][:500],
                  "overview": pending["review"]["summary"], "detail": dump(detail),
                  "source": f"git:{commit};run:{run_id}",
                  "ttl_days": self.context.config.data["memory"]["task_ttl_days"] or None}
        provenance = {"commit": commit, "run_id": run_id, "task_id": tid, "scope": "run", "reference_only": True}
        return record, provenance

    def _preflight_accept_memory(self, task, pending):
        tid = pending["task_id"]
        placeholder = "0" * len(self.context.run["expected_head"])
        knowledge_ttl_days = self.context.config.data["memory"]["knowledge_ttl_days"] or None
        try:
            task_memory, provenance = self.task_memory_record(task, pending, placeholder, pending["files"])
            Memory.validate_record(**task_memory, kind="accepted_task", provenance=provenance)
            for record in Memory.knowledge_records(pending["proposals"], pending["approved_keys"], placeholder,
                                                   self.context.run["id"], tid, knowledge_ttl_days):
                Memory.validate_record(**record)
        except HarnessError as error:
            raise HarnessError(f"任务记忆记录不合格；未提交：{error}", stop=stops.make("runtime_failure", "invariant")) from error
        return knowledge_ttl_days

    def _check_accept_review(self, pending):
        source = pending_approval(self.context, pending)
        # The release gate: no review is dispatched while an approval waits, so none can be later than it.
        if review_conflicts.release(self.context, "review", pending["task_id"], pending["snapshot_digest"],
                                    source) == review_conflicts.HELD:
            raise HarnessError("待接受的批准早于这个候选上未解除的否决；未提交", stop=stops.make("runtime_failure", "invariant"))

    def accept_pending(self):
        runtime = self.context
        pending = runtime.run["pending_acceptance"]
        self._require_handoff("pending_acceptance", pending, "pending_task", "pending_post_accept")
        tid, attempt = pending["task_id"], pending["attempt"]
        task = next(task for task in runtime.run["tasks"] if task["id"] == tid)
        if "intent" in pending:
            runtime.ensure_exited()
            knowledge_ttl_days = self._preflight_accept_memory(task, pending)
            self._check_accept_review(pending)
            if self._complete_acceptance(task, pending, pending["intent"], knowledge_ttl_days, publish_intent=False):
                return True
            # A missing unreferenced object returns to the first-acceptance gates.

        runtime.ensure_exited()
        knowledge_ttl_days = self._preflight_accept_memory(task, pending)
        message = self.approved_worker_message(pending)
        snapshot = runtime.snapshot()
        if snapshot_digest(snapshot) != pending["snapshot_digest"]:
            feedback = {"task_id": tid, "acceptance": {
                "error": "待接受文件已变化，旧审阅失效；需要重新验证和独立审阅",
                "review_artifact": pending["review_artifact"]}}
            voided = acceptance_review_records(self.context.run, feedback, attempt=attempt,
                                               candidate_digest=pending["snapshot_digest"])
            with self.context.publish():
                for record in voided:
                    record["status"] = "invalidated"
                self.context.run.pop("pending_acceptance")
                self.context.run["feedback"] = feedback
            self.context.event("pending_acceptance_invalidated", task_id=tid)
            return False
        validate_dispatch_indexes(self.context.directory, self.context.run["dispatches"])
        validate_input_dispatch_indexes(self.context.directory, self.context.run["dispatches"])
        paths = git.check_scope(self.context.worktree, task["allowed_paths"], binding=self.context.run["worktree_binding"],
                                task_id=tid)
        self._check_accept_review(pending)
        parent = runtime.run["expected_head"]
        binding = runtime.run["worktree_binding"]
        built = git.build_commit(runtime.worktree, parent, paths, task["allowed_paths"], tid,
                                 git.commit_message_text(message, runtime.run["id"], tid), binding=binding)
        intent: acceptance.Intent = {
            "ref": binding["branch"], "parent": parent, "tree": built.tree, "commit": built.commit,
            "files": paths, "index_before": snapshot["index"], "index_synced": built.index_synced,
        }
        return self._complete_acceptance(task, pending, intent, knowledge_ttl_days, publish_intent=True)

    def _complete_acceptance(self, task, pending, intent: acceptance.Intent, knowledge_ttl_days, *, publish_intent):
        runtime = self.context
        tid, commit, paths = pending["task_id"], intent["commit"], intent["files"]
        with interrupts.hold():
            if publish_intent:
                with runtime.publish():
                    pending["intent"] = intent
            current = acceptance.state(runtime, intent)
            if isinstance(current, acceptance.Rebuild):
                if publish_intent:
                    raise acceptance.integrity(tid)
                return False
            if current.branch != commit:
                acceptance.move_branch(runtime, intent, tid)
            if current.index != intent["index_synced"]:
                acceptance.sync_index(runtime, intent)
            acceptance.confirm(runtime, intent, tid)
            accepted = {"commit": commit, "summary": pending["review"]["summary"], "summary_source": "reviewer",
                        "files": paths, "verification": pending["verification"], "review": pending["review"],
                        "review_artifact": pending["review_artifact"], "review_source": deepcopy(pending["review_source"])}
            if pending.get("worker_source"):
                accepted.update(worker_source=deepcopy(pending["worker_source"]),
                                decision_requests=deepcopy(pending.get("decision_requests", [])))
            task_memory, provenance = self.task_memory_record(task, pending, commit, paths)
            completion = {
                "id": f"acceptance:{self.context.run['id']}:{tid}",
                "task_memory": {**task_memory, "kind": "accepted_task", "provenance": provenance},
                "proposals": pending["proposals"], "approved_keys": pending["approved_keys"],
                "knowledge_ttl_days": knowledge_ttl_days,
                "knowledge": {"status": "pending"},
            }
            successor = {"payload": {"task_id": tid, **accepted}, "completion": completion}
            with runtime.publish():
                runtime.run["expected_head"] = commit
                runtime.run["accepted"][tid] = {**accepted, "tree": intent["tree"]}
                runtime.run["feedback"] = None
                runtime.run["current_task"] = None
                runtime.run.get("worker_recovery", {}).pop(tid, None)
                runtime.run.pop("pending_acceptance")
                runtime.run["pending_post_accept"] = successor
        self.finish_post_accept()
        runtime.checkpoint()
        return True
