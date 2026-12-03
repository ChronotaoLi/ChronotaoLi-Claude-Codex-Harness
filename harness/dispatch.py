"""Own invocation preparation, budgets, and the bounded redo of invalid outputs."""
from __future__ import annotations

import hashlib
import time
import uuid
from copy import deepcopy
from pathlib import Path

from . import finding_waivers, interrupts, limits, stops, task_constraints
from .adapters import provider_usage, UndecodableOutput, _CompletedResultReadError
from .context import compose
from .continuation import validate_continuation_rejection
from .receipts import ERROR_EXCERPT_CHARS, InvalidOutput, judged_decide, RetainedProposal
from .input_projection import (validate_dispatch_indexes as validate_input_dispatch_indexes,
                               validate_indexes as validate_input_indexes)
from .path_evidence import validate_dispatch_indexes, validate_indexes
from .provider_failures import LIMIT, classify, stop_facts
from .recovery import bound_bytes, run_files, snapshot_digest
from .services import RuntimeService
from .shared import validate_mcp
from .state_files import StateFiles
from .util import EvidenceError, HarnessError, group_alive, run_process, write_json
from .worker_receipts import publish_input, require_candidate_handoff

MODEL_ROLES = ("commander", "worker", "reviewer")
JUDGED = ("invalid", "invalid_asked", "invalid_blocked")


PERSISTENCE_STEPS = ("persist_outcome", "on_outcome", "persist_callback_failure", "persist_cancellation")


class DispatchPaused(BaseException):
    """The scheduler's pause: ``resume --no-dispatch`` reached a fresh model call, or ``--step`` accepted a task.

    Not an error, so no dispatch error handler takes it.
    """


def process_stop(failure, dispatch_id, task_id=None):
    """Process facts first (spec 4.3): new cleanup or persistence faults, then an unconfirmed exit.

    The supervisor records every primary exception as an ``execution`` error; that
    record is the original failure, not a fault. Returns None when the facts say nothing.
    """
    outcome = getattr(failure, "outcome", None)
    if outcome is None:
        return None
    source = {"dispatch_id": dispatch_id, **({"task_id": task_id} if task_id else {})}
    faults = list(outcome.cleanup_errors) + [e for e in outcome.errors if e.get("step") in PERSISTENCE_STEPS]
    if faults:
        return stops.make("evidence", "process_incomplete", data={"exit_unconfirmed": not outcome.exit_confirmed},
                          source=source)
    if outcome.started and not outcome.exit_confirmed:
        return stops.make("process_unconfirmed", "dispatch_exit", data={"returned_unsealed": False},
                          source={"dispatch_id": dispatch_id})
    return None


def _original_facts(code, provider, artifacts):
    """The facts read again from the two originals (spec-3 rule 8), or none at all.

    Only when both read and each matches the digest the failure was typed by; a None digest
    (absent or unreadable then) never matches. A timeout or start failure shows no labels.
    """
    job = Path(artifacts["job"])
    files = artifacts.get("files") or StateFiles(job.parent).under(job.name)
    raw = {}
    for name in ("process.outcome.json", "process.stdout"):
        data = files.read((name,), limit=LIMIT).bytes_or_none()
        if data is None or artifacts.get(name) is None or hashlib.sha256(data).hexdigest() != artifacts[name]:
            return {}
        raw[name] = data
    facts = stop_facts(raw["process.outcome.json"], raw["process.stdout"], provider)
    if code in ("agent_timeout", "local_start"):
        facts = {key: value for key, value in facts.items() if key == "exit_confirmed"}
    return facts


def failure_stop(code, http_status, *, role, provider, dispatch_id, task_id, call_limits, artifacts, attempt_charged=None):
    """The stop of a classified call failure (spec-5 8.3); ``artifacts`` maps file name to digest or None.

    The facts from the originals are display only: whether they read again never changes the type.
    ``http_status`` and a worker's ``attempt_charged`` come from the judgment and the ledger.
    """
    from .provider_failures import STOPS
    kind, reason = STOPS[code]
    decisive = ("process.outcome.json" if code in ("agent_timeout", "local_start") or not artifacts.get("process.stdout")
                else "process.stdout")
    source = {"dispatch_id": dispatch_id, "task_id": task_id}
    if artifacts.get(decisive):
        source.update(artifact=str(artifacts["job"] / decisive), artifact_digest=artifacts[decisive])
    if code == "agent_timeout":
        data = {"role": role, **stops.limit_data("agent_timeout_seconds", call_limits["agent_timeout_seconds"],
                                                 "suggested")}
    elif code == "agent_turns":
        data = {"role": role, **stops.limit_data(f"claude_max_turns_by_role.{role}",
                                                 call_limits["claude_max_turns"], "suggested")}
    else:
        data = {"role": role, "provider": provider}
    if http_status is not None and code not in ("agent_timeout", "local_start"):
        data["http_status"] = http_status
    data.update(_original_facts(code, provider, artifacts))
    if attempt_charged is not None:
        data["attempt_charged"] = attempt_charged
    return stops.make(kind, reason, data=data, source=source)


def invocation_stop(failure, *, job, role, provider, dispatch_id, task_id, call_limits, files=None):
    """The type of a failed commander or reviewer invocation (spec-4 4.3, spec-5 6.1).

    Process facts first (persistence or cleanup faults, unconfirmed exit, start
    failure, timeout); everything else is the shared byte classifier, which reads
    Claude's envelope fields and never Codex's messages. A worker's failure is typed
    by its judgment instead (``Dispatcher.judge_worker_failure``).
    """
    from .util import ProcessStartError, ProcessTimeout
    value = process_stop(failure, dispatch_id, task_id)
    if value is not None:
        return value
    outcome = getattr(failure, "outcome", None)
    if isinstance(failure, ProcessTimeout):
        code = "agent_timeout"
    elif isinstance(failure, ProcessStartError) or (outcome is not None and not outcome.started):
        code = "local_start"
    else:
        code = None
    job = Path(job)
    if files is None:
        files = StateFiles(job.parent).under(job.name)
    read = {name: files.read((name,), limit=LIMIT).bytes_or_none()
            for name in ("process.outcome.json", "process.stdout")}
    found = classify(read["process.outcome.json"], read["process.stdout"] or b"", provider)
    digests = {name: hashlib.sha256(data).hexdigest() if data is not None else None for name, data in read.items()}
    artifacts = {"job": job, "files": files, **digests}
    return failure_stop(code or found["code"], None if code else found["http_status"], role=role, provider=provider,
                        dispatch_id=dispatch_id, task_id=task_id, call_limits=call_limits, artifacts=artifacts)


def dispatch_key(entry):
    return f"{entry.get('role')}:{entry.get('kind')}:{entry.get('task_id')}"


def last_model_call(dispatches, before=None):
    """The latest invoked commander, worker or reviewer entry (optionally before an index)."""
    entries = dispatches if before is None else dispatches[:before]
    return next((entry for entry in reversed(entries)
                 if entry.get("role") in MODEL_ROLES and entry.get("invoked") is True), None)


def last_invalid(dispatches, key):
    """The run's last model call when it is an invalid output of the call ``key``, else None."""
    last = last_model_call(dispatches)
    return last if last is not None and dispatch_key(last) == key and last.get("status") == "invalid" else None


def redo_judgment(dispatches, key, digest):
    """The redo judgment of the call ``key`` on the candidate ``digest``: (previous_invalid, retry_of).

    Only the run's last model call counts: when it is an invalid output of
    this same call without retry_of, this call is its one automatic redo.
    When that invalid output was itself a redo, this is a new request (a
    resume after the stop), still shown the previous invalid output. A held
    proposal is ``completed``, never a redo basis. A review's invalid output
    is one only on the candidate it reviewed (spec-1 rule 15); ``digest`` is
    read for nothing else. Takes no snapshot, so the derivation before the
    packet is built and the recheck on the bound snapshot are one rule.
    """
    last = last_invalid(dispatches, key)
    if last is None or last["role"] == "reviewer" and last.get("snapshot_digest") != digest:
        # A review of another candidate is another call: neither a redo nor its hint.
        return None, None
    source = last["invalid_output"]
    previous = {"dispatch_id": last["id"], "artifact": source["artifact"],
                "artifact_digest": source["artifact_digest"],
                "error": str(last.get("error", ""))[:ERROR_EXCERPT_CHARS]}
    return previous, (None if last.get("retry_of") else last["id"])


class Dispatcher(RuntimeService):
    def redo_basis(self, key):
        """The redo judgment of ``key`` on the current candidate, before its packet is built."""
        dispatches = self.context.run["dispatches"]
        last = last_invalid(dispatches, key)
        # Only a review's judgment depends on the candidate; the snapshot is read for nothing else.
        digest = snapshot_digest(self.context.snapshot()) if last is not None and last["role"] == "reviewer" else None
        return redo_judgment(dispatches, key, digest)

    def dispatch(self, role, kind, task_id, schema, packet, task=None):
        """Replay a returned original, else make the call (and its one redo).

        A returned review is judged by what its dispatch received: its packet is projected
        and its contract (``schema``, a function computing it) computed only for a new call,
        while the review histories the packet carries are authenticated before its original
        is settled, as a projection would.
        """
        validate_dispatch_indexes(self.context.directory, self.context.run["dispatches"])
        validate_input_dispatch_indexes(self.context.directory, self.context.run["dispatches"])
        key = f"{role}:{kind}:{task_id}"
        if role == "worker" and key in self.context.run["worker_receipts"]:
            return self.services.worker_receipts.finish(key, task)
        if role != "reviewer":
            packet = self.services.packets.runtime_packet(packet, role=role, kind=kind, task_id=task_id)
        elif key in self.context.run["review_receipts"]:
            self.services.packets.verified_histories(packet, role=role, kind=kind, task_id=task_id,
                                                     project_candidates=False)
        projected = role != "reviewer"
        planning_first = role == "commander" and kind == "decide" and not self.context.run["tasks"]
        # The scheduler checked a new planning call. Check again if settling a
        # receipt leaves no result, or an invalid result needs a fresh redo.
        recheck_planning = planning_first and key in self.context.run["commander_receipts"]
        while True:
            self.context.ensure_exited()
            receipts = self.context.run[{"commander": "commander_receipts", "worker": "worker_receipts"}.get(role, "review_receipts")]
            undecodable = None
            if role != "worker" and key in receipts:
                undecodable = self.services.receipts.settle_return(key)
            try:
                if undecodable is not None:
                    raise undecodable
                if role == "worker" and key in receipts:
                    result = self.services.worker_receipts.finish(key, task)
                elif role == "reviewer" and key in self.context.run["review_receipts"]:
                    result = self.services.receipts.finish_review_receipt(key)
                elif role == "commander" and key in receipts:
                    result = self.services.receipts.finish_commander_receipt(key)
                else:
                    if not projected:
                        packet = self.services.packets.runtime_packet(packet, role=role, kind=kind, task_id=task_id)
                        schema, projected = schema(), True
                    if recheck_planning:
                        self.services.packets.preflight_final_context([], [], empty_plan=True)
                    recheck_planning = planning_first
                    previous, retry_of = (None, None) if role == "worker" else self.redo_basis(key)
                    result = self.dispatch_once(role, kind, task_id, schema, packet, task,
                                                retry_of=retry_of, previous_invalid=previous)
                self.context.ensure_exited()
                validate_dispatch_indexes(self.context.directory, self.context.run["dispatches"])
                validate_input_dispatch_indexes(self.context.directory, self.context.run["dispatches"])
                return result
            except UndecodableOutput as error:
                if self.context.store.poisoned:
                    raise
                if role == "worker":
                    return self.judge_worker_failure(key, error)
                self.context.ensure_exited()
                invalid = self.services.receipts.record_invalid(key, error, source={
                    "artifact": str(error.artifact), "artifact_digest": error.artifact_digest})
                if invalid.entry.get("retry_of"):
                    raise self.stop_invalid(role, invalid) from error
            except InvalidOutput as invalid:
                if self.context.store.poisoned:
                    raise
                if invalid.entry.get("retry_of"):
                    raise self.stop_invalid(role, invalid) from invalid
            except RetainedProposal:
                raise
            except _CompletedResultReadError:
                # A failed local read supplies no verdict on the call's output.
                raise
            except HarnessError as error:
                if self.context.store.poisoned or getattr(error, "worker_handoff_read", False):
                    raise
                if role == "worker" and key in self.context.run["worker_receipts"]:
                    return self.judge_worker_failure(key, error)
                # Also covers post-receipt process/index checks. Worker receipt
                # entry points record their own errors before this outer boundary.
                self.services.receipts.record_receipt_error(receipts.get(key), error)
                raise

    def judge_worker_failure(self, key, error):
        """Judge a failed worker call at once, with the code a replay after a crash runs (spec-5 3.2).

        The exit is confirmed first: unconfirmed or unreadable, the original failure leaves with the
        gate's type and nothing is judged. A sealed return is never judged here. An
        invalid output continues scheduling; any other verdict (retryable) has already
        saved its judgment, exemption and consumption, and stops with its provider type.
        """
        receipts = self.services.worker_receipts
        dispatch_id = self.context.run["worker_receipts"][key]["dispatch_id"]
        try:
            self.context.ensure_exited()
        except HarnessError as gate_error:
            if gate_error.stop is None:
                raise
            error.stop = gate_error.stop
            raise error
        if receipts.pending() is not None:
            self.services.receipts.record_receipt_error(self.context.run["worker_receipts"].get(key), error)
            raise error
        entry = next(d for d in self.context.run["dispatches"] if d.get("id") == dispatch_id)
        if entry.get("worker_receipt_consumed") == "result_rejected":
            return None
        evidence = entry["worker_return_evidence"]
        job = self.context.directory / "dispatches" / dispatch_id
        files = run_files(self.context).under("dispatches", dispatch_id)
        error.stop = failure_stop(evidence["provider"]["code"], evidence["provider"]["http_status"], role="worker",
                                  provider="claude", dispatch_id=dispatch_id, task_id=entry["task_id"],
                                  call_limits=entry["call_limits"],
                                  artifacts={"job": job, "files": files, **evidence["sources"]},
                                  attempt_charged="attempt_exemption" not in entry)
        raise error

    @staticmethod
    def stop_invalid(role, invalid):
        return HarnessError(f"{role} 输出连续两次无效：{invalid}；原件 {invalid.entry['invalid_output']['artifact']}；"
                            "普通 resume 重新请求，或 abandon", stop=stops.make("invalid_output", "redo_exhausted", data={"role": role}, source={"dispatch_id": invalid.entry["id"], "task_id": invalid.entry["task_id"], "artifact": invalid.entry["invalid_output"]["artifact"], "artifact_digest": invalid.entry["invalid_output"]["artifact_digest"]}))

    def require_review_candidate(self, kind, entry, digest, previous_invalid):
        """A review is bound to the candidate its batch mapping, and its redo judgment, belong to (spec-1 rule 15).

        Checked against the freshly computed snapshot digest before any budget, receipt or call: a
        review bound to another candidate could be attributed to no attempt, and a redo judged
        on another candidate (either way: a redo that is none, or a redo taken for a new
        request) is a different call. A local preparation failure, charged nothing.
        """
        run = self.context.run
        batch = run["final_history"][-1] if kind == "final_review" else run["pending_task"]
        source = {"task_id": entry["task_id"]}
        if digest != batch["snapshot_digest"]:
            raise HarnessError("审阅派发前候选已变化，与本批必需问题对照所属的快照不同；未调用模型",
                               stop=stops.make("workspace_mismatch", "candidate_changed", source=source))
        bound, _ = redo_judgment(run["dispatches"], dispatch_key(entry), digest)
        if (bound and bound["dispatch_id"]) != (previous_invalid and previous_invalid["dispatch_id"]):
            raise HarnessError("审阅派发前候选已变化，按绑定的快照推导的重做判定与组包时不同；未调用模型",
                               stop=stops.make("workspace_mismatch", "candidate_changed", source=source))

    @stops.reads_evidence
    def _review_candidate_evidence(self, kind, task_id, digest, packet, before):
        """Bind the runtime references that the reviewer packet does not carry."""
        run = self.context.run
        whole_run = kind == "final_review"
        batch = run["final_history"][-1] if whole_run else run["pending_task"]
        candidate = {"attempt": batch["attempt"], "verification": batch["verification"]}
        # The lifecycle has already read these results at its canonical round path.
        verification = Path(candidate["verification"])
        folder = verification.parents[1] if whole_run else verification.parent
        if (packet.get("diff_artifact") != str(folder / "change.diff")
                or (whole_run and packet.get("head") != before["head"])):
            raise HarnessError("审阅包的候选引用与待派发快照不符；保留证据")
        if not whole_run:
            artifact = batch["worker_artifact"]
            ident = Path(artifact).parent.name
            source = {"dispatch_id": ident, "artifact": artifact, "artifact_digest": batch["worker_artifact_digest"]}
            require_candidate_handoff(run, task_id, source, batch["attempt"], digest)
            candidate["worker_source"] = source
        return candidate

    def dispatch_once(self, role, kind, task_id, schema, packet, task=None, *, retry_of=None, previous_invalid=None):
        if self.context.no_dispatch_requested:
            # Before any entry, quota probe, budget or worker preparation: those gates report on a later resume.
            raise DispatchPaused()
        self.context.ensure_exited()
        # Before this process's first call to the provider; nothing of this dispatch is in the ledger yet.
        self.services.quota.before_use(self.context.config.role(role, self.context.commander)["cli"], role)
        if role == "worker":
            self.services.planning.require_task_commands([task_id], "selected_task")
            # Includes retries after local preparation failure, before either
            # invocation budget is consumed.
            self.services.environment.check_environment(task_id)
            packet = self.services.packets.runtime_packet(packet, role=role, kind=kind, task_id=task_id)
        dispatch_id = str(uuid.uuid4())
        job = self.context.directory / "dispatches" / dispatch_id
        job.mkdir(parents=True)
        job_files = run_files(self.context).under("dispatches", dispatch_id)
        if previous_invalid is not None:
            packet = {**packet, "previous_invalid": previous_invalid}
        contract, required = self.services.packets.role_input(
            role=role, kind=kind, task_id=task_id, schema=schema,
            dispatch_id=dispatch_id, packet=packet, task=task)
        query = (task["title"] + " " + task["description"]) if task else self.context.run["goal"]
        if role == "commander":
            ready = set(packet.get("trigger", {}).get("ready", []))
            query = self.context.run["goal"] + " " + " ".join(
                t["title"] for t in self.context.run["tasks"] if t["id"] in ready)
        memory_diagnostics = {}
        memories = self.context.memory.search(query, level=1, run_id=self.context.run["id"],
                                         diagnostics=memory_diagnostics)
        from .context import ContextCapacityError
        hint_omitted = False
        context_chars = self.context.limits().value("context_chars")
        try:
            try:
                prompt, report = compose(required, memories, context_chars,
                                         memory_diagnostics=memory_diagnostics)
            except ContextCapacityError:
                if previous_invalid is None:
                    raise
                # The hint must not decide whether the redo fits: drop it and
                # compose once more; retry_of is still recorded.
                packet = {key: value for key, value in packet.items() if key != "previous_invalid"}
                contract, required = self.services.packets.role_input(
                    role=role, kind=kind, task_id=task_id, schema=schema,
                    dispatch_id=dispatch_id, packet=packet, task=task)
                prompt, report = compose(required, memories, context_chars,
                                         memory_diagnostics=memory_diagnostics)
                hint_omitted = True
        except ContextCapacityError as error:
            report = {**error.report, "request_id": None}
            write_json(job / "context-report.json", report)
            error.stop = stops.make("budget", "context_capacity", data={
                key: value for key, value in error.stop["data"].items() if key != "detail"},
                source={"artifact": str(job / "context-report.json")})
            raise
        write_json(job / "context-report.json", report)
        entry = {"id": dispatch_id, "role": role, "kind": kind, "task_id": task_id,
                 "status": "running", "pgid": None, "process_state": "prepared", "invoked": False}
        path_evidence = list(required["packet"].get("path_evidence_indexes", {}).values())
        if path_evidence:
            entry["path_evidence"] = path_evidence
        input_evidence = list(required["packet"].get("input_evidence_indexes", {}).values())
        if input_evidence:
            entry["input_evidence"] = input_evidence
        # Reject local preparation failures before publishing a dispatch.
        from .workspace_inputs import validate_inputs
        validate_inputs(self.context.run, self.context.directory)
        validate_indexes(self.context.directory, path_evidence)
        validate_input_indexes(self.context.directory, input_evidence)
        validate_mcp(self.context.config, roles=(role,))
        if previous_invalid is not None:
            # The invalid original this call refers to (as a redo, or as the
            # hint of a new request) is checked by digest once before registration.
            previous_id = previous_invalid["dispatch_id"]
            files = run_files(self.context).under("dispatches", previous_id)
            # Invalid output may be a judged result or the provider's undecodable original.
            names = ("returned-result.json", "response.json", "process.stdout")
            artifact = previous_invalid.get("artifact")
            name = Path(artifact).name if isinstance(artifact, str) else None
            if name not in names:
                raise EvidenceError("无效输出证据路径与派发不符；保留证据",
                                    stop=stops.make("evidence", "runtime_integrity",
                                                    source={"dispatch_id": previous_id}))
            bound_bytes(files.under(name), previous_invalid, "无效输出")
        before = self.context.snapshot()
        digest = snapshot_digest(before)
        if role == "reviewer":
            self.require_review_candidate(kind, entry, digest, previous_invalid)
            candidate = self._review_candidate_evidence(kind, task_id, digest, required["packet"], before)
            if binding := finding_waivers.review_dispatch_binding(self.context.run, kind, before):
                entry.update(deepcopy(binding))
                candidate["rereview_binding"] = binding
        rejection = validate_continuation_rejection(self.context, before,
                                                   worker_task=task_id if role == "worker" else None)
        if rejection and role != "worker":
            raise HarnessError("continuation revision requires a fresh worker before other model calls")
        if self.context.run.get("pending_directive"):
            if role != "worker":
                raise HarnessError("待派发指令存在时不得派发其他模型调用；保留现场")
            # Check the saved directive against the prepared snapshot once,
            # before the directive or any budget is consumed.
            self.services.planning.check_directive(task_id, before)
        elif role == "worker" and task_constraints.decision_owed(self.context.run, task_id):
            # The scheduler's rule, read again where the worker would be counted.
            raise HarnessError("任务约束已作废该任务的指挥指令，派发 worker 之前须先有新的指挥决定；保留现场",
                               stop=stops.make("runtime_failure", "invariant"))
        self.services.budgets.validate_attempt_accounting()
        self.services.budgets.require_dispatch()
        run = self.context.run
        receipt_key = f"{role}:{kind}:{task_id}"
        receipts = run["review_receipts" if role == "reviewer" else f"{role}_receipts"]
        if role == "worker":
            attempt = run["attempts"].get(task_id, 0) + 1
            self.services.budgets.require_task_attempt(task_id)

        interrupts.deliver()
        if role == "worker":
            (job / "commands").mkdir()
            entry["command_directory"] = str(job / "commands")
        with self.context.publish():
            self.context.run["dispatches"].append(entry)

        def on_start(pgid):
            entry["pgid"] = pgid
            entry["process_state"] = "running"
            self.context.save()

        process_outcome = None
        def apply_outcome(value):
            entry.update(process_outcome=value.to_dict(), started=value.started,
                         pid=value.pid, pgid=value.pgid, exit_code=value.exit_code,
                         termination_reason=value.termination_reason,
                         evidence_complete=value.evidence_complete,
                         exit_confirmed=value.exit_confirmed,
                         process_state=("exited" if value.exit_confirmed else
                                        "running" if value.started else "starting"))

        def on_outcome(value):
            nonlocal process_outcome
            process_outcome = value
            apply_outcome(value)
            self.context.save()

        def observe_fallback():
            # Simulated backends have no shared process outcome. Keep their
            # historical exit gate, but observation failure cannot replace the
            # invocation exception or manufacture confirmed exit.
            try:
                entry["exit_confirmed"] = (not startup_interrupted
                    and (not entry["pgid"] or not group_alive(entry["pgid"])))
            except Exception as error:
                entry["exit_confirmed"] = False
                entry["process_observation_error"] = {
                    "type": type(error).__name__, "message": str(error),
                    "errno": getattr(error, "errno", None)}
            if entry["exit_confirmed"]:
                entry["process_state"] = "exited"

        invoked = False
        startup_interrupted = False
        direct_worker = False
        try:
            # Events observe the ledger; the saved invoked flag stays authoritative.
            self.context.observe("dispatch_prepared", task_id=task_id, dispatch_id=dispatch_id, role=role)
            if role == "worker":
                # Publish and verify the immutable packet and contract before any
                # budget, receipt or invoked mutation; a failed write charges nothing.
                inputs = self.services.worker_receipts.publish_inputs(entry, contract, required["packet"])
                receipt = self.services.worker_receipts.prepare_intent(entry, inputs, digest=digest, attempt=attempt)
                receipt_copy = deepcopy(receipt)
                # Check the selection source before the same commit consumes any directive.
                direct_worker = (kind == "implement" and not run.get("pending_directive")
                                 and packet.get("instruction", "") is None
                                 and not run.get("feedback") and not rejection)
            else:
                # Bind the returned result path before calling the model so a
                # crash after the result write does not reroll the call.
                receipt = {"artifact": str(job / "returned-result.json"), "dispatch_id": dispatch_id,
                           "snapshot_digest": digest}
                if role == "commander":
                    request = {"schema": deepcopy(schema), "packet": deepcopy(packet)}
                    receipt.update(request=request, request_digest=snapshot_digest(request), request_id=dispatch_id)
                else:
                    # Every judgment of this review reads the request it receives, published before any accounting.
                    receipt["review_request"] = publish_input(self.context, dispatch_id, "request.json",
                                                              {"schema": contract, "input": required,
                                                               "candidate": candidate}, "review request")
            model = self.context.config.role(role, self.context.commander)
            call_limits = limits.effective(run).call_limits(role, model["cli"])
            invoked_at = time.time()
            interrupts.deliver()
            with self.context.publish():
                entry["snapshot_digest"] = digest
                if role == "worker":
                    run["attempts"][task_id] = attempt
                    # Retrying local preparation keeps the saved selection; the dispatch keeps the decide it came from.
                    directive = run.pop("pending_directive", None) or {}
                    if "source" in directive:
                        entry["directive_source"] = directive["source"]
                    entry["worker_receipt"] = receipt_copy
                elif role == "reviewer":
                    entry["review_request"] = deepcopy(receipt["review_request"])
                run["agent_dispatches"] += 1
                receipts[receipt_key] = receipt
                if retry_of is not None:
                    entry["retry_of"] = retry_of
                    if hint_omitted:
                        entry["previous_invalid_omitted"] = True
                entry["process_state"] = "starting"
                entry["invoked"] = True
                entry["call_limits"] = call_limits
                waivers = finding_waivers.applicable(run, role, kind, task_id)
                if waivers:
                    entry["finding_waivers"] = [row["id"] for row in waivers]
                entry["invoked_at"] = invoked_at
                if rejection:
                    entry["continuation_rejection_id"] = rejection["id"]
            invoked = True
            self.services.quota.mark_used(model["cli"])
            # Only after the durable invoked=True; a failed append never blocks the call.
            self.context.observe("dispatch_started", task_id=task_id, dispatch_id=dispatch_id, role=role, invoked=True)
            try:
                result = self.context.backend.invoke(
                    role=role, model=model, cwd=self.context.worktree, job=job, schema=contract, prompt=prompt,
                    run_path=self.context.directory / "state.json", on_start=on_start, task=task, kind=kind,
                    on_outcome=on_outcome, call_limits=entry["call_limits"].copy())
            except Exception as failure:
                # The call boundary (spec 4.3): an untyped failure, or any failure carrying
                # process facts, gets its type here; typed failures keep theirs. A worker's
                # failure is typed by its judgment (spec-5 3.2); here it only becomes a
                # HarnessError that keeps its process facts.
                if isinstance(failure, HarnessError) and (failure.stop is not None or role == "worker"):
                    raise
                if not isinstance(failure, HarnessError) and getattr(failure, "outcome", None) is None:
                    raise
                stop = None if role == "worker" else invocation_stop(
                    failure, job=job, role=role, dispatch_id=dispatch_id, task_id=task_id,
                    provider=model["cli"], files=job_files,
                    call_limits=entry["call_limits"])
                if isinstance(failure, HarnessError):
                    failure.stop = stop
                    raise
                typed = HarnessError(str(failure) or type(failure).__name__, stop=stop)
                typed.outcome = failure.outcome
                raise typed from failure
            # The synchronous backend has returned through run_process cleanup.
            # Receipt validation may itself check that all processes exited.
            if role == "worker":
                with interrupts.hold():
                    if process_outcome is None:
                        observe_fallback()
                    self.services.worker_receipts.seal(entry, result)
                interrupts.deliver()
                return self.services.worker_receipts.finish(f"worker:{kind}:{task_id}", task)
            if process_outcome is None:
                observe_fallback()
            write_json(job / "returned-result.json", result)
            if role == "reviewer":
                artifact = job / "returned-result.json"
                key = f"{role}:{kind}:{task_id}"
                self.context.run["review_receipts"][key] = {
                    "artifact": str(artifact), "artifact_digest": hashlib.sha256(artifact.read_bytes()).hexdigest(),
                    "dispatch_id": dispatch_id, "snapshot_digest": entry["snapshot_digest"],
                    "review_request": deepcopy(entry["review_request"])}
                self.context.save()
                return self.services.receipts.finish_review_receipt(key)
            if role == "commander":
                return self.services.receipts.finish_commander_receipt(f"{role}:{kind}:{task_id}")
        except BaseException as error:
            if self.context.store.poisoned:
                if isinstance(error, Exception):
                    # Commit refuses a partial publication without I/O and
                    # keeps the original error in the refusal's context.
                    self.context.save()
                raise
            if isinstance(error, (InvalidOutput, RetainedProposal)):
                # Already judged: the entry carries its verdict, never "failed".
                raise
            startup_interrupted = (isinstance(error, (KeyboardInterrupt, SystemExit))
                                   and entry["process_state"] == "starting" and entry["pgid"] is None)
            # Read and inspect first (evidence digests); change the entry after. A worker's
            # recovery record is published by its judgment (spec-5 7.1), not here.
            bound = {}
            receipt = None
            if entry["invoked"] and role in ("reviewer", "commander"):
                receipt = self.context.run["review_receipts" if role == "reviewer" else "commander_receipts"].get(f"{role}:{kind}:{task_id}")
                if receipt:
                    marker = ("terminal-capture.json",)
                    capture = job_files.digest(marker, keep=0)
                    if capture.state == "read":
                        bound["terminal_capture_digest"] = capture.digest
                    # The returned artifact belongs to this capture only when
                    # a marker is present, even if its digest is unavailable.
                    present = capture.state == "read" or (capture.state == "refused" and capture.step.leaf)
                    if capture.state == "failed":
                        present = job_files.probe(marker).state == "present"
                    if present:
                        artifact = job_files.digest(("returned-result.json",), keep=0)
                        if artifact.state == "read":
                            bound["artifact_digest"] = artifact.digest
            if entry["status"] not in JUDGED and not judged_decide(entry):
                # A judged delivery keeps its verdict (e.g. an invalid blocker's
                # stop, or a decide original judged valid); only an unjudged
                # failure becomes "failed".
                entry["status"] = "failed"
                entry["error"] = str(error)
            if receipt is not None:
                receipt.update(bound)
            controller = interrupts.active()
            if (direct_worker and invoked and isinstance(error, KeyboardInterrupt)
                    and controller is not None and controller.delivered_from in (
                        run_process.__qualname__, f"{run_process.__qualname__}.<locals>.start")
                    and process_outcome is not None
                    and getattr(error, "outcome", None) is process_outcome
                    and process_outcome.termination_reason == "cancelled"
                    and process_outcome.startup_state in ("started", "not_started")
                    and process_outcome.exit_confirmed
                    and process_outcome.evidence_complete):
                # Persist with the supervised dispatch facts in this call's settlement.
                entry["direct_worker_cancelled"] = True
            raise
        finally:
            # Stop handling rebases after a failed publication body.
            if not self.context.store.poisoned:
                if not entry["invoked"]:
                    # Preparation published no process, so no exit evidence is owed.
                    entry.update(exit_confirmed=True, process_state="exited")
                elif process_outcome is None:
                    observe_fallback()
                else:
                    # Supervision can add callback/persistence failures after the
                    # callback returns. Preserve those final facts as well.
                    apply_outcome(process_outcome)
                if invoked:
                    # Observe the provider envelope even on CLI/protocol failures.
                    # Telemetry is best effort and cannot change acceptance/recovery.
                    try:
                        from .diagnostics import invocation_diagnostics
                        provider = self.context.config.role(role, self.context.commander)["cli"]
                        entry["diagnostics"] = invocation_diagnostics(job, provider, files=job_files)
                        usage = provider_usage(job, provider, files=job_files)
                        if usage is not None:
                            entry["provider_usage"] = usage
                    except Exception:
                        pass
                self.context.save()
                self.context.observe("dispatch_finished", task_id=task_id, dispatch_id=dispatch_id, role=role,
                                     status=entry["status"], invoked=entry["invoked"], provider_usage=entry.get("provider_usage"))
