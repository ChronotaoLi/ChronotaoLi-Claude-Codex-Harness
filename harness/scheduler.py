"""Sequential task scheduling; services own their stage implementations.

``next_step`` is the single derivation of what happens next. It reads only the
ledger, the worktree snapshot, the configured command grants and this call's
``--reverify``/``--step`` options; no persistent flag says a decision is needed.
``--no-dispatch`` is not a step: it stops ``Dispatcher.dispatch_once`` before the next fresh call.
"""
from __future__ import annotations
from collections import namedtuple
from copy import deepcopy
from .continuation import continuation_gate, continuation_stop, resolve_continuation, validate_continuation_rejection
from .dispatch import DispatchPaused
from .finalization import needs_decision, same_snapshot_record
from .operations import observe_terminal
from .planning import DECIDE_KEY, PlanApprovalHold, directive_mismatch
from .recovery import acceptance_review_records, snapshot_digest
from .run_store import RunStore
from .util import HarnessError
from . import finding_waivers, interrupts, quota_wait, stops, task_constraints
from .services import RuntimeService

Step = namedtuple("Step", "kind data")
# Steps that advance durable state; none may run beside an unlanded decide receipt.
ADVANCING = ("apply_revision", "continue_task", "supplied_plan", "worker", "final_review", "rereview")


class Scheduler(RuntimeService):
    def admission(self):
        self.context.ensure_exited()
        validate_continuation_rejection(self.context)
        if self.context.run.get("pending_continuation"):
            blocker = continuation_gate(self.context)
            if blocker is not None:
                if blocker["kind"] == "budget":
                    detail = f"等待续作条件：{blocker['task_id']} 请求单次时限至少 {blocker['minimum_timeout_seconds']} 秒"
                else:
                    detail = f"等待续作条件：{blocker}"
                raise HarnessError(detail, stop=continuation_stop(self.context, blocker))
            resolve_continuation(self.context)

    def next_step(self, *, step=False, accepted_this_call=0, resumed=False, reverify=False):
        # Every step derives from the plan: its published files are the authority.
        self.services.planning.verify_plan_authority()
        # A leave whose record file is written is a fact before anything is derived from the whole-run history.
        self.services.finalization.publish_written_leave()
        result = self._next_step(step=step, accepted_this_call=accepted_this_call, resumed=resumed, reverify=reverify)
        receipt = self.context.run["commander_receipts"].get(DECIDE_KEY)
        if (receipt is not None and result.kind in ADVANCING
                and not (result.kind == "final_review" and reverify)):
            self.services.receipts.require_bound_candidate(receipt, receipt["dispatch_id"])
            raise HarnessError("指挥决定回执与当前推导不符；保留现场", stop=stops.make("runtime_failure", "invariant"))
        return result

    def _next_step(self, *, step, accepted_this_call, resumed, reverify):
        run = self.context.run
        workflow, planning = self.services.workflow, self.services.planning
        workflow.require_commander_answer()
        if run.get("pending_revision"):
            return Step("apply_revision", None)
        if run.get("pending_task"):
            return Step("continue_task", None)
        if not run["tasks"]:
            if run["original_tasks"]:
                return Step("supplied_plan", {"tasks": deepcopy(run["original_tasks"])})
            if DECIDE_KEY not in run["commander_receipts"]:
                self.services.packets.preflight_final_context([], [], empty_plan=True)
            return Step("decide", {"kind": "plan"})
        pending = [t for t in run["tasks"] if t["id"] not in run["accepted"]]
        if pending:
            if step and accepted_this_call:
                return Step("pause", None)
            ready = [t for t in pending if set(t["depends_on"]) <= set(run["accepted"])]
            if run.get("current_task"):
                ready = [t for t in ready if t["id"] == run["current_task"]]
            if not ready:
                raise HarnessError("没有可执行任务", stop=stops.make("runtime_failure", "invariant"))
            runnable = [t for t in ready if workflow.task_decision_gate(t["id"]) is None]
            if not runnable:
                raise workflow.decision_required(workflow.task_decision_gate(ready[0]["id"]))
            ready = runnable
            if grant := finding_waivers.rereview_grant(self.context, run.get("current_task")):
                return Step("rereview", grant)
            # An existing selection owns its recovery edits/directive.
            # Otherwise independent work may proceed while an operator
            # supplies another task's explicitly declared commands.
            missing = planning.report_command_requirements()
            if not run.get("pending_directive"):
                runnable = [t for t in ready if t["id"] not in missing]
                if not runnable:
                    planning.require_task_commands([t["id"] for t in ready], "all_ready_tasks")
                ready = runnable
            current = run.get("current_task")
            if current:
                self.services.tasks.check_task_scope(next(t for t in run["tasks"] if t["id"] == current))
                # Settle an existing decision before checking whether a fresh attempt is allowed.
                if DECIDE_KEY not in run["commander_receipts"]:
                    self.services.budgets.require_task_attempt(current)
                # A task's prerequisites must not prevent selecting other ready work.
                # The selected worker is checked again before its invocation is counted.
                self.services.environment.check_environment(current)
            saved = run.get("pending_directive")
            if saved:
                task = next((t for t in ready if t["id"] == saved["directive"]["selected_task"]), None)
                if task is None:
                    raise directive_mismatch(saved["directive"].get("selected_task"))
                return Step("worker", (task, saved["directive"]))
            if planning.published_directive_missing():
                raise HarnessError("修订已发布但待派发指令缺失；保留现场", stop=stops.make("runtime_failure", "invariant"))
            # A task constraint that voided the commander's directive owes the task a new decision first.
            if len(ready) == 1 and not run.get("feedback") and not task_constraints.decision_owed(run, ready[0]["id"]):
                task = ready[0]
                tid = task["id"]
                if (not run["attempts"].get(tid)
                        or (resumed and current == tid and self.services.worker_receipts.can_redo_direct_cancellation(tid))):
                    # Direct dispatch: use the current default, including after a cancelled direct call.
                    return Step("worker", (task, {"selected_task": tid, "action": "implement", "instruction": None}))
            return Step("decide", planning.task_trigger(ready))
        record = None
        if run["final_history"]:
            # Only an earlier whole-run record can bind this snapshot to a decision.
            snapshot = self.context.snapshot()
            record = same_snapshot_record(run["final_history"], snapshot_digest(snapshot), snapshot["head"])
        if grant := finding_waivers.rereview_grant(self.context, "final"):
            return Step("rereview", grant)
        if needs_decision(record, reverify):
            if record["status"] in ("rejected", "left_rejected") and DECIDE_KEY not in run["commander_receipts"]:
                self.services.budgets.require_final_rework(record)
            return Step("decide", self.services.finalization.trigger(record))
        return Step("final_review", None)

    def execute(self, supplied_plan=None, *, step=False, resumed=False, reverify=False):
        quota = self.services.quota
        primary = None
        try:
            self._execute_until_terminal(supplied_plan, step=step, resumed=resumed, reverify=reverify)
            observe_terminal("额度终态登记", quota.terminal_saved)
            observe_terminal("写检查点", self.context.checkpoint)
            event = {"awaiting_approval": "plan_awaiting_approval", "paused": "run_paused",
                     "completed": "run_completed"}[self.context.run["status"]]
            observe_terminal(event, self.context.event, event)
            return self.context.run
        except BaseException as error:
            primary = error
            raise
        finally:
            # A sample is an observation of the saved terminal state and the outgoing error, if any.
            observe_terminal("结束额度采样", quota.end_of_call, primary)

    def _execute_until_terminal(self, supplied_plan, *, step, resumed, reverify=False):
        pending_reverify = reverify
        try:
            try:
                self.admission()
                try:
                    interrupts.deliver()
                    replayed = self.services.tasks.replay_worker()
                except HarnessError as error:
                    # Not yet running: a quota failure of a replayed worker result's review stops, saying why it did not wait.
                    self.services.quota_wait.decline(error, "not_running")
                    raise
                invalidated = acceptance_review_records(self.context.run)
                if invalidated:
                    with self.context.publish():
                        for record in invalidated:
                            record["status"] = "invalidated"
                self.services.workflow.synchronize_decision_requests()
                already_published = bool(self.context.run["tasks"])
                while not self.context.run["tasks"]:
                    interrupts.deliver()
                    planned = self.next_step(reverify=pending_reverify)
                    if planned.kind == "supplied_plan":
                        plan = supplied_plan if supplied_plan is not None else planned.data
                        self.services.planning.record_plan(self.services.planning.validate_tasks(plan), "Initial plan")
                    elif planned.kind == "decide":
                        try:
                            self.services.planning.decide(planned.data)
                        except HarnessError as error:
                            # Not yet running: a quota failure of the first plan stops, saying why it did not wait.
                            self.services.quota_wait.decline(error, "not_running")
                            raise
                    else:
                        raise HarnessError("首版计划尚未登记；保留现场", stop=stops.make("runtime_failure", "invariant"))
                self.services.planning.report_command_requirements()
                # A kept proposal's replay judges the plan it would publish on these same records, so a plain
                # resume reaches its stop again (invariant 36); the registered plan's estimate does not come first.
                if (already_published and (not self.context.run["attempts"] or self.context.run.get("environment_updates")
                                           or self.context.run.get("operator_decisions"))
                        and not self.services.planning.kept_proposal()):
                    # The estimate reads the whole-run history, a written leave included.
                    self.services.finalization.publish_written_leave()
                    self.services.packets.preflight_final_context()
                self.context.run["status"] = "running"
                self.context.run.pop("stop", None)
                quota_wait.clear(self.context.run)   # a killed process's wait is never inherited
                self.context.save()
                accepted_this_call = int(bool(replayed)) + int(self.services.tasks.finish_post_accept())
                if self.context.run.get("pending_acceptance"):
                    interrupts.deliver()
                    if self.services.tasks.accept_pending():
                        accepted_this_call += 1
                while True:
                    interrupts.deliver()
                    self.admission()
                    action = self.next_step(step=step, accepted_this_call=accepted_this_call, resumed=resumed,
                                            reverify=pending_reverify)
                    try:
                        if action.kind == "apply_revision":
                            self.services.planning.apply_pending_revision()
                        elif action.kind == "rereview":
                            lifecycle = self.services.finalization if action.data[0] == "final" else self.services.tasks
                            lifecycle.start_rereview(action.data, reverify=pending_reverify)
                        elif action.kind == "continue_task":
                            if self.services.tasks.continue_task():
                                accepted_this_call += 1
                        elif action.kind == "pause":
                            raise DispatchPaused()  # saved below, where --no-dispatch pauses
                        elif action.kind == "worker":
                            if self.services.tasks.task_attempt(*action.data):
                                accepted_this_call += 1
                        elif action.kind == "decide":
                            self.services.planning.decide(action.data)
                        elif action.kind == "final_review":
                            requested, pending_reverify = pending_reverify, False
                            result = self.services.finalization.final_review(reverify=requested)
                            if result:
                                break
                        else:
                            raise HarnessError(f"调度推导出未知步骤：{action.kind}", stop=stops.make("runtime_failure", "invariant"))
                    except HarnessError as error:
                        # A Claude role's committed usage-limit failure may be waited out in this process
                        # (harness.quota_wait); then every gate runs again and the next step is derived anew.
                        if self.services.quota_wait.after_failure(error):
                            continue
                        raise
                self.services.planning.verify_plan_authority()
                self.context.run.update(status="completed", result=result)
                self.context.save(terminal=True)
            except PlanApprovalHold as hold:
                value = hold.stop
                self.context.run.update(status="awaiting_approval", stop=value)
                quota_wait.clear(self.context.run)
                self.services.lifecycle.settle_publication("plan_approval", value["reason"])
                return self.context.save(terminal=True)
            except DispatchPaused:
                # --step after an accepted task, or --no-dispatch before a fresh model call. One save also ends
                # the stop and wait this call resumed from: a pause can come before the execution loop clears them.
                self.context.run["status"] = "paused"
                self.context.run.pop("stop", None)
                quota_wait.clear(self.context.run)
                return self.context.save(terminal=True)
        except BaseException as error:
            # A quota failure takes its account snapshot before the stop is settled and saved;
            # an interrupt during that probe becomes the error to stop with.
            error = self.services.quota.annotate_failure(error)
            previous_stop = self.context.saved_stop
            try:
                outcome = self.services.workflow.stop(error)
            finally:
                if self.context.saved_stop is not previous_stop:
                    observe_terminal("额度终态登记", self.services.quota.terminal_saved)
            if outcome is RunStore.KEPT:
                return
            raise error
