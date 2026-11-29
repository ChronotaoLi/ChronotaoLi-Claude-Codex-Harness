"""Build role inputs and capacity estimates from the live run; no lifecycle transitions."""
from __future__ import annotations

import sys
from copy import deepcopy

from . import git, git_query, rework, stops, task_constraints
from .commands import command_id
from .context import (
    capacity_report, compact_checks, compact_held_reviews, compact_plan, compact_reviews, field_size_report,
    instruction_file_changes,
)
from .contracts import (envelope, output_constraints, quotable_tasks, received_constraints, review_output_constraints,
                        review_schema, with_keys)
from .path_evidence import project_paths
from .input_projection import (inline_complete, project_commands, project_dispositions, project_history,
                               project_review_dispositions, review_positions)
from .services import RuntimeService
from .shared import read_skill, skills_catalog
from .util import HarnessError
from .verification_plan import build_verification_plan, project_finding_sources, verification_role_view, recent_costs
from .continuation import packet as continuation_packet
from .review_progress import entries, repair_findings, required_findings, verify_history, with_statements
from .recovery import run_files, snapshot_digest


def review_constraints(contract, kind, packet):
    """A review's output constraints, from the packet it receives: its memory proposals, quotable tasks and constraint records."""
    return review_output_constraints(contract, [proposal["key"] for proposal in packet.get("proposed_memories", [])],
                                     [task["id"] for task in quotable_tasks(kind, packet)], list(received_constraints(kind, packet)))


def _reviewed(record):
    """Whether a whole-run record view holds review content: a review is registered with it, never after a failed verification."""
    return isinstance(record, dict) and not {"review", "review_in_prior_reviews", "review_source",
                                             "required_findings"}.isdisjoint(record)


def _feedback_histories(feedback):
    """The histories a saved feedback holds review content of, each named by its own kind and source fields.

    A whole-run record counts once reviewed; a task's rejecting review or voided approval
    belongs to the task it records; a revision's saved decide trigger is read the same
    way, its task recovery belonging to its current task, however deeply revisions nest.
    No path or other text inside it names a history.
    """
    found = set()
    while isinstance(feedback, dict):
        tid = feedback.get("task_id")
        if isinstance(tid, str) and not {"review", "review_in_prior_reviews", "acceptance"}.isdisjoint(feedback):
            found.add((tid, False))
        if _reviewed(feedback.get("final_review")):
            found.add(("final", True))
        trigger = feedback.get("trigger")
        if not isinstance(trigger, dict):
            break
        if _reviewed(trigger.get("final_review")):
            found.add(("final", True))
        recovery, current = trigger.get("recovery"), trigger.get("current_task")
        latest = recovery.get("latest") if isinstance(recovery, dict) else None
        if isinstance(current, str) and isinstance(latest, dict) and isinstance(latest.get("review"), dict):
            found.add((current, False))
        feedback = trigger.get("feedback")
    return found


def carried_histories(run, packet):
    """The review histories a task-level packet holds content of: (task ID, False) for a task's, ("final", True) for the whole run's.

    Its own history's positions (prior_reviews, recovery, required_findings) are built
    from its task. The positions that can hold another history's are its feedback, saved
    by an earlier call, and each dependency's summary, which the dependency's approving
    review wrote; each is read from its own source fields. A value elsewhere that
    happens to equal a review's dispatch or original path names nothing.
    """
    found = _feedback_histories(packet.get("feedback"))
    for tid in packet.get("dependencies") or {}:
        if run["accepted"].get(tid, {}).get("summary_source") == "reviewer":
            found.add((tid, False))
    return found


class PacketBuilder(RuntimeService):
    def accepted_context(self):
        # Keep summaries bounded; accepted commits and artifact paths are never removed.
        return {tid: {"commit": item["commit"], "summary": item["summary"][:600],
                      "summary_truncated": len(item["summary"]) > 600,
                      "verification": item["verification"], "details": item["review_artifact"]}
                for tid, item in self.context.run["accepted"].items()}

    def plan_context(self):
        return compact_plan(self.context.run["original_tasks"], self.context.run["tasks"])

    def final_review_packet(self, *, checks, diff_artifact, changed_paths, ignored_paths,
                            tasks=None, original_tasks=None, history=None, required=None):
        """Build the shared final-review evidence before runtime projections.

        Callers supply only the evidence available at their stage. Capacity
        preflight uses empty future evidence; final acceptance supplies the
        verified artifacts and excludes its active attempt from history.
        """
        tasks = self.context.run["tasks"] if tasks is None else tasks
        original_tasks = self.context.run["original_tasks"] if original_tasks is None else original_tasks
        history = self.context.run.get("final_history", []) if history is None else history
        if required is None:
            # Capacity preflight; a final review passes its saved mapping instead.
            required = required_findings(
                self.context.run, "final", snapshot_digest(self.context.snapshot()), files=run_files(self.context),
                whole_run=True, records=history) if entries(history, whole_run=True) else []
        return {
            "goal": self.context.run["goal"], **compact_plan(original_tasks, tasks),
            "accepted": self.accepted_context(), "base_commit": self.context.run["base_commit"],
            "head": self.context.run["expected_head"], "diff_artifact": diff_artifact,
            "verification": compact_checks(checks), "changed_files": changed_paths,
            "instruction_file_changes": instruction_file_changes(changed_paths),
            "ignored_paths": ignored_paths,
            "tool_constraints": self.tool_constraints(),
            "prior_reviews": compact_reviews([item for item in history if item["status"] != "running"]),
            "required_findings": required,
        }

    def role_input(self, *, role, kind, task_id, schema, dispatch_id, packet, task=None):
        """Construct the same mandatory role envelope for dispatch and estimates."""
        # Task IDs key the constraint map, so one may spell a path evidence field; it holds no paths.
        constraints = packet.get("task_constraints")
        packet = project_paths({**packet, "task_constraints": {}} if constraints else packet, self.context.directory)
        if constraints:
            packet = {**packet, "task_constraints": deepcopy(constraints)}
        packet = project_commands(packet, self.context.directory)
        # A worker's runtime-keyed repair_claims follow the required findings
        # computed into this packet; a reviewer's schema arrives already keyed
        # from its saved mapping (ResultReceipts.dispatch_review).
        schema = (with_keys(schema, "repair_claims", packet.get("required_findings", []))
                  if role == "worker" else deepcopy(schema))
        contract = envelope(schema, task_id, dispatch_id)
        required = {
            "role": role, "kind": kind, "task_id": task_id, "dispatch_id": dispatch_id,
            "rules": self.context.config.asset("rules").read_text(encoding="utf-8"),
            "role_skill": read_skill(self.context.config.asset("skills"), "harness-" + role),
            "packet": packet, "output_constraints": output_constraints(contract),
        }
        if role == "worker":
            required["output_constraints"].append({
                "path": "response.decision_requests[].task_id",
                "enum": [target["id"] for target in self.services.workflow.handoff_targets(task_id)],
            })
        if role == "reviewer":
            required["output_constraints"] = review_constraints(contract, kind, packet)
        else:
            required["available_skills"] = skills_catalog(self.context.config.asset("skills"), task_only=True)
        if task and role == "worker":
            required["task_skills"] = {
                skill: read_skill(self.context.config.asset("skills"), skill)
                for skill in task["skills"] if skill != "harness-" + role
            }
        return contract, required

    def final_context_capacity(self, tasks=None, original_tasks=None):
        """Preflight a candidate plan without consuming a dispatch or rejecting estimates.

        Required size excludes unknown future summaries/output/path lengths and
        the revisable, count-dependent decision projection and unaccepted tasks' constraints. The
        projection reserves bounded summaries, output excerpts and generous paths;
        only the required lower bound can establish that a plan cannot fit.
        """
        tasks = self.context.run["tasks"] if tasks is None else tasks
        if original_tasks is None:
            original_tasks = self.context.run["original_tasks"] or tasks
        dispatch_id = "00000000-0000-0000-0000-000000000000"
        checks = [{"command": command, "exit_code": 0, "stdout": "", "stderr": "",
                   "log": "", "timed_out": False}
                  for command in self.context.config.data["verification"]["commands"]]
        # The ignored listing is read when the review is built; the lower bound holds an empty one.
        packet = self.final_review_packet(checks=checks, diff_artifact="", changed_paths=[],
                                          ignored_paths=git.bounded_paths([]),
                                          tasks=tasks, original_tasks=original_tasks)
        packet = self.runtime_packet(packet, role="reviewer", kind="final_review", task_id="final")
        contract, required = self.role_input(role="reviewer", kind="final_review", task_id="final",
                                             schema=review_schema(packet.get("required_findings", [])),
                                             dispatch_id=dispatch_id, packet=packet)
        projected = deepcopy(required)
        # Decisions are still fully validated and included in the estimate.
        # Answers can be revised and shared excerpts shrink as requests grow,
        # so their current projection cannot establish a hard future lower bound.
        for field in ("operator_decisions", "operator_decision_index"):
            required["packet"].pop(field, None)
        # So can an unaccepted task's constraint; an accepted task's last record no longer changes.
        frozen = {tid: value for tid, value in required["packet"].pop("task_constraints", {}).items()
                  if tid in self.context.run["accepted"]}
        if frozen:
            required["packet"]["task_constraints"] = frozen
        # The operator refs the bound permits are those records alone.
        required["output_constraints"] = review_constraints(contract, "final_review", required["packet"])
        packet = projected["packet"]
        limits = self.context.config.data["runtime"]
        # Include a UUID-sized suffix as a reserve for distinct recovery artifacts.
        # A task's raw invocation count may pass max_attempts through exempt waits,
        # but every invocation is also a model dispatch.
        suffix = f"{max(limits['max_attempts'], limits['max_agent_dispatches'])}-{dispatch_id}"
        for task in tasks:
            if task["id"] not in packet["accepted"]:
                folder = self.context.directory / "verification" / "tasks" / task["id"] / suffix
                packet["accepted"][task["id"]] = {
                    "commit": "0" * len(self.context.run["base_commit"]), "summary": "x" * 600,
                    "summary_truncated": False, "verification": str(folder / "results.json"),
                    "details": str(folder / "review.json"),
                }
        # A generous attempt number for the projected artifact path length: no
        # separate final-attempt limit exists, so use the larger of the dispatch
        # limit and the next recorded attempt.
        final_suffix = f"{max(limits['max_agent_dispatches'], len(self.context.run.get('final_history', [])) + 1)}-{dispatch_id}"
        final_folder = self.context.directory / "verification" / "final" / final_suffix
        packet["diff_artifact"] = str(final_folder / "change.diff")
        # Reserve the listing's bound: 100 entries whose JSON list stays within 8 KiB.
        packet["ignored_paths"] = {**packet["ignored_paths"], "entry_count": git.IGNORED_LIMIT_ENTRIES,
                                   "entries": ["x" * 78] * git.IGNORED_LIMIT_ENTRIES}
        for index, check in enumerate(packet["verification"]):
            check.update(stdout="x" * 250, stderr="x" * 250,
                         log=str(final_folder / f"check-{index}"), output_truncated=True)
        report = capacity_report(required, projected, limits["context_chars"])
        # The three largest required packet fields name what an oversized plan must shrink.
        sizes = [row for row in field_size_report(required["packet"]) if len(row["path"]) == 1]
        report["largest_fields"] = [{"field": str(row["path"][0]), "chars": row["chars"]}
                                    for row in sorted(sizes, key=lambda row: -row["chars"])[:3]]
        report["assumptions"] = {
            "pending_summary_chars": 600, "verification_output_chars_per_command": 500,
            "verification_commands": len(checks), "tasks": len(tasks),
            "includes_existing_review_history": True, "includes_future_review_history": False,
            "decisions_in_projection_only": True, "final_checkpoints_index_only": True,
            "ignored_paths_bytes": git.IGNORED_LIMIT_BYTES, "projection_is_guarantee": False,
        }
        return report

    def tool_constraints(self):
        return {"readonly_commands": self.context.config.readonly_commands(),
                "worker_commands": self.context.config.data["permissions"]["worker_commands"],
                "verification_commands": self.context.config.data["verification"]["commands"],
                "command_execution": {"worker_only": True, "tool": "mcp__harness_commands__run_command",
                                      "list_tool": "mcp__harness_commands__list_commands",
                                      "delete_tool": "mcp__harness_commands__delete_path",
                                      "worker_command_ids": [command_id(c) for c in self.context.config.data["permissions"]["worker_commands"]],
                                      "verification_command_ids": [command_id(c) for c in self.context.config.data["verification"]["commands"]]},
                "file_tools": ["mcp__harness__json_check", "mcp__harness__file_sha256", "mcp__harness__file_diff"]}

    def workspace_facts(self):
        """Live facts read together at packet time: the bound HEAD and whether `git status` is clean."""
        return {"head": self.context.run["expected_head"],
                "clean": git.clean(self.context.worktree, binding=self.context.run["worktree_binding"])}

    def verified_histories(self, packet, *, role, kind, task_id):
        """The read-only traversal of the review histories a call's packet projects or carries content of.

        Returns the call's scope (None for a run-level view) and each traversed history's Fold: a
        task's by its ID, the whole run's or None. A packet is projected only after it; a returned
        review's replay runs it alone, before its original is settled (Dispatcher.dispatch).
        """
        run, files = self.context.run, run_files(self.context)
        # The call, never a task's name, makes a run-level view: the commander's decide and the
        # whole-run review see every history, any other call its own task's.
        scope = None if role == "commander" or kind == "final_review" else task_id
        # The packet projects its call's histories. It traverses those and every other history it
        # carries content of (a correction's feedback holds the whole-run review that asked for it,
        # a worker's dependencies their approving reviews), each before any review projection:
        # every source authenticated, every saved mapping and approval checked.
        histories = [tid for tid in run.get("review_history", {}) if scope is None or tid == scope]
        carried = set() if scope is None else carried_histories(run, packet)
        folds = {tid: verify_history(run, tid, files=files) for tid in run.get("review_history", {})
                 if tid in histories or (tid, False) in carried}
        whole = (verify_history(run, "final", files=files, whole_run=True)
                 if scope is None or ("final", True) in carried else None)
        return scope, folds, whole

    def runtime_packet(self, packet, *, role, kind, task_id):
        """The packet a role receives, projected from the one its caller built.

        Each past review it holds, a prior_reviews entry or one nested in its feedback or decide trigger, is
        taken in this order. 1. Authentication: the traversals (verified_histories) check every entry of the
        histories it holds against its original; every review it holds must name its dispatch, and one held with
        dispositions a dispatch they keyed. 2. Deduplication: a feedback review prior_reviews holds is omitted by
        its dispatch, whatever its shape, its body neither read nor copied; a review left without a review's shape
        is damaged evidence. 3. Projection: dispositions become the keyed rows (project_dispositions, steps 1 to 3).
        4. Compaction: each review left is kept whole or excerpted by its size as sent, after projection and with
        its review_content_sha256 (compact_held_reviews). 5. Digest: that field, bound as compaction measures it,
        is the digest authentication took of the original (Fold.digests), never one of a ledger copy, a feedback
        object or a saved projection such as pending_task's prior_reviews. The caller prepared the packet from
        ledger copies before step 1 (compact_reviews, compact_feedback): a copy it could not read is damaged
        evidence too, and the digest field it wrote holds only a digest's length.
        """
        if role == "commander":
            packet = {**packet, "workspace": self.workspace_facts()}
        if role != "worker" and "tool_constraints" in packet:
            constraints = {k: v for k, v in packet["tool_constraints"].items() if k != "command_execution"}
            packet = {**packet, "tool_constraints": constraints}
        elif role == "worker" and git_query.TOOL not in packet.get("tool_constraints", {}).get("file_tools", [git_query.TOOL]):
            # Workers run the queries; the tool's own MCP description carries the
            # form table, so the prompt only names it. Idempotent across replays.
            constraints = dict(packet["tool_constraints"])
            constraints["file_tools"] = [*constraints["file_tools"], git_query.TOOL]
            packet = {**packet, "tool_constraints": constraints}
        task = next((item for item in self.context.run.get("tasks", []) if item["id"] == task_id), None)
        if role == "worker" and self.context.run.get("review_history", {}).get(task_id):
            packet = {**packet, "required_findings": repair_findings(self.context.run, task_id, files=run_files(self.context))}
        scope, folds, whole = self.verified_histories(packet, role=role, kind=kind, task_id=task_id)
        checked = whole if scope is None else folds.get(scope)
        traversed = {**{(tid, False): fold for tid, fold in folds.items()},
                     **({("final", True): whole} if whole is not None else {})}
        owners = {record["dispatch_id"]: history for history, fold in traversed.items() for record in fold.keyed}
        # Keys never leave their dispatch: every past disposition becomes an identity row of this traversal.
        packet = project_dispositions(
            packet, {record["dispatch_id"]: record for fold in traversed.values() for record in fold.keyed})
        packet = compact_held_reviews(
            packet, {ident: digest for fold in traversed.values() for ident, digest in fold.digests.items()})
        if packet.get("required_findings"):
            # Each row carries its finding's statement from the originals this traversal admitted; a ledger copy keeps identity only.
            admitted = [step.entry for step in checked.steps if step.admissible] if checked is not None else []
            packet = {**packet, "required_findings": with_statements(
                admitted, packet["required_findings"], suggestion=role == "worker")}
        continuation = project_history(continuation_packet(self.context, scope), self.context.directory)
        packet = {**packet, **{key: value for key, value in continuation.items() if value}}
        # Each value is bounded, so it is always inline; a withdrawn constraint is omitted.
        if scope is None:
            constraints = {item["id"]: value for item in self.context.run.get("tasks", [])
                           if (value := task_constraints.current(self.context.run, item["id"])) is not None}
            if constraints:
                packet = {**packet, "task_constraints": constraints}
        elif (constraint := task_constraints.current(self.context.run, scope)) is not None:
            packet = {**packet, "task_constraint": constraint}
        # Stale authority is refused before this packet publishes any review or rework index (the
        # continuation projection above may already have written its own).
        self.context.store.check_current()
        reworked = rework.subject(self.context.run, packet, role=role, task_id=task_id, whole=whole)
        # The index covers the histories this packet shows: its own with prior_reviews, each one a review it holds
        # with dispositions belongs to, and the one a commander's rework reads, whose latest evidence is read back
        # there; batch by batch, in the order the run dispatched their reviews. The full ledger decides, not
        # prior_reviews: a review packet's may predate its candidate's earlier batches, and a whole-run one omits
        # its current attempt. Publish when any of those dispositions is not shown inline, or when the rework cuts a
        # latest evidence, whatever is inline: it is read back there.
        shown = [owners[ident] for holder, ident in review_positions(packet) if "dispositions" in holder.get("review", {})]
        own = ([("final", True) if scope is None else (scope, False)]
               if "prior_reviews" in packet and checked is not None else [])
        read = [reworked] if role == "commander" and reworked in traversed else []
        order = {entry["id"]: index for index, entry in enumerate(self.context.run["dispatches"])}
        records = sorted((record for history in dict.fromkeys([*own, *shown, *read]) for record in traversed[history].keyed),
                         key=lambda record: order[record["dispatch_id"]])
        complete = inline_complete(packet)
        # From this traversal's Fold, after the five steps: an entry it could not authenticate stopped it above.
        view, indexes, cut = (rework.packet_rework(self.context.run, reworked, traversed.get(reworked), role=role,
                                                   limit=self.context.config.data["runtime"]["max_attempts"],
                                                   directory=self.context.directory)
                              if reworked is not None else (None, {}, False))
        if cut or any(record["dispatch_id"] not in complete for record in records):
            packet = project_review_dispositions(packet, self.context.directory, records)
        if indexes:
            packet = {**packet, "input_evidence_indexes": {**packet.get("input_evidence_indexes", {}), **indexes}}
        if view is not None:
            packet = {**packet, "rework": view}
        packet = {**packet, "verification_plan": verification_role_view(
            build_verification_plan(self.context.config.data, task, cost_samples=recent_costs(self.context)), role)}
        packet = project_finding_sources(packet)
        packet = self.services.environment.environment_packet(packet, role=role, kind=kind, task_id=task_id)
        packet = self.services.decisions.decision_packet(packet, role=role, kind=kind, task_id=task_id)
        return self.services.progress.progress_packet(packet, role=role, kind=kind, task_id=task_id)

    def preflight_final_context(self, tasks=None, original_tasks=None):
        report = self.final_context_capacity(tasks, original_tasks)
        if report != self.context.run.get("context_capacity"):
            self.context.run["context_capacity"] = report
            self.context.save()
            self.context.event("final_context_preflight", report=report)
        if report["status"] == "required_overflow":
            fields = "、".join(f"{row['field']} {row['chars']}" for row in report["largest_fields"])
            raise HarnessError(f"计划的整体审阅必要上下文 {report['required_chars']} 字符超过预算 "
                               f"{report['budget_chars']}；最大的字段：{fields}；请增加 context_chars 后恢复，尚未派发 worker", stop=stops.make("budget", "context_capacity", data={"config_key": "runtime.context_chars", "required_chars": report["required_chars"], "budget_chars": report["budget_chars"], "scope": "final_review"}))
        if report["status"] == "projected_overflow":
            print(f"[harness] 整体审阅预计上下文 {report['projected_chars']} 字符，超过预算 "
                  f"{report['budget_chars']}；建议提前增加 context_chars。此估计不保证后续历史容量。", file=sys.stderr, flush=True)
