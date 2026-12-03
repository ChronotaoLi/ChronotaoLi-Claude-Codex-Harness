"""Own run creation, loading, recovery preflight and abandonment."""
from __future__ import annotations

import json
import sys
from copy import deepcopy
from pathlib import Path

from .versions import RUN_SCHEMA_VERSION, missing_ledger, parse_current_ledger, require_run_id
from .config import require_run_commands
from .contracts import validate_required_commands
from . import (acceptance, checkout_identity, finding_waivers, git, interrupts, ledger_shapes, limits, quota_wait,
               review_conflicts, scope as boundary, stops, task_constraints)
from .operations import observe_terminal, warn
from .finalization import FINAL_RECEIPT, rereview_origins, validate_result
from .input_projection import validate_dispatch_indexes as validate_input_dispatch_indexes
from .path_evidence import validate_dispatch_indexes
from .planning import DECIDE_KEY
from .recovery import run_files
from .review_progress import frozen_request
from .services import RuntimeService
from .continuation import (packet as continuation_packet, prepare_continuation_rejection,
                           publish_continuation_rejection, read_request_rejection)
from .shared import asset_digest, validate_mcp
from .state_files import StateFiles
from .util import (HarnessError, ensure_dispatches_exited, escape_json_controls, exit_owed, fold_name, uid,
                   validate_command_directories)
from .workflow import Workflow


def unsettled(run):
    """Saved receipts, an unpublished revision or an exit to confirm: what a resume settles before anything else.

    The exits ensure_dispatches_exited checks, judged from saved fields only: nothing is observed or saved.
    """
    return (any(run[key] for key in ("worker_receipts", "review_receipts", "commander_receipts"))
            or "pending_revision" in run or any(map(exit_owed, run["dispatches"])))


def validate_approval_id(request_id):
    if not isinstance(request_id, str) or ledger_shapes.PLAN_APPROVAL_ID.fullmatch(request_id) is None:
        raise HarnessError("--approve-plan 需要有效的 REQUEST_ID", stop=stops.make(
            "invalid_input", "cli_arguments", data={"option": "--approve-plan"}))


def plan_not_awaiting(run):
    return HarnessError("首版计划未处于待批准状态；用 status RUN 核对", stop=stops.make(
        "invalid_input", "plan_not_awaiting", data={"option": "--approve-plan", "status": run["status"]}))


def stale_approval(request_id):
    return HarnessError("批准的请求已失效；用 status RUN 核对", stop=stops.make(
        "invalid_input", "stale_request", data={"option": "--approve-plan"}, source={"request_id": request_id}))


class RunLifecycle(RuntimeService):
    @interrupts.installed()
    def start(self, goal, plan=None, *, scope=(), pause_after_plan=False, step=False):
        interrupts.bind(self.context.store)
        runtime = self.context
        self.context.saved_stop = None
        if not goal.strip():
            raise HarnessError("目标不能为空", stop=stops.make("invalid_input", "cli_arguments", data={"option": "goal"}))
        scope = boundary.declared(scope)
        untracked = git.check_starting_checkout(self.context.repo)
        require_run_commands(self.context.config)
        git.reject_submodules(self.context.repo)
        with stops.classify("invalid_input", "input_schema", data={"option": "--plan"}):
            supplied_tasks = self.services.planning.validate_tasks(plan) if plan is not None else []
        missing = boundary.gaps({t["id"]: t["allowed_paths"] for t in supplied_tasks}, scope) if scope else {}
        if missing:
            # Before any run directory, ledger or worktree exists.
            entries, _ = boundary.suggestions(missing)
            raise HarnessError("供给的计划越出声明的范围边界（当前规则无法证明包含）：" + json.dumps(missing, ensure_ascii=False)
                               + "；修正计划或调整 --scope 后重新 run；未创建 run",
                               stop=stops.make("invalid_input", "plan_outside_scope",
                                               data={"option": "--plan", "scope": scope, "gaps": missing,
                                                     "suggested_scope": entries}))
        validate_mcp(self.context.config)
        if untracked:
            print("[harness] 主检出存在未跟踪文件；保留原处，不进入隔离 worktree："
                  + git.describe_paths(untracked), file=sys.stderr, flush=True)
        ident = uid("run")
        worktree = self.context.state / "worktrees" / ident
        operation = self.context.operation
        self.context.run = {"schema_version": RUN_SCHEMA_VERSION, "workspace_inputs": None, "id": ident, "repo": str(self.context.repo), "goal": goal, "status": "planning", "commander": self.context.commander,
                    "branch": "harness/" + ident, "worktree": str(worktree), "tasks": [], "accepted": {}, "attempts": {},
                    "dispatches": [], "expected_head": git.head(self.context.repo), "feedback": None,
                    "config_path": str(self.context.config.path), "config_snapshot": deepcopy(self.context.config.data),
                    "adopted_config": self.context.config.adopted(),
                    "asset_digest": asset_digest(self.context.config), "base_commit": git.head(self.context.repo),
                    "original_tasks": deepcopy(supplied_tasks),
                    "review_history": {}, "final_history": [], "verification_checkouts": [], "plan_history": [],
                    "worker_receipts": {}, "review_receipts": {}, "commander_receipts": {},
                    "scope": scope,
                    "environment_updates": [], "environment_checks": [],
                    "decision_requests": [], "operator_decisions": [], "task_checkpoints": [], "checkpoint_batches": [],
                    "continuation_history": [], "task_constraints": [], "limit_raises": [], "finding_waivers": [],
                    "worktree_binding": {},
                    "agent_dispatches": 0,
                    "plan_approval_required": pause_after_plan, "plan_approvals": [],
                    "created_by_operation": getattr(operation, "id", None) if operation is not None else None}
        # The first save makes the run directory.
        self.context.save()
        self.announce("run_created")

        def start_locked():
            try:
                with interrupts.hold():
                    binding = git.add_worktree(
                        self.context.repo, worktree, "HEAD", branch=self.context.run["branch"])
                    with self.context.publish():
                        self.context.run["worktree_binding"] = binding
            except BaseException as error:
                if self.services.workflow.stop(error) is Workflow.KEPT:
                    return self.context.run
                raise
            self.context.memory.repo = self.context.worktree
            self.context.memory.binding = self.context.run["worktree_binding"]
            return self.services.scheduler.execute(plan, step=step)
        return self.context.run_lock(stops.make("busy", "run_lock"), start_locked)

    def announce(self, event):
        """Observation after a successful save: event, machine-readable stderr line, operation link.

        Ordinary observation errors only emit warnings and do not change the
        lifecycle, save order or exit status. Process interrupts still follow
        the existing recovery limits; the first save precedes worktree binding.
        """
        runtime = self.context
        operation = self.context.operation
        run_id = self.context.run["id"]
        operation_id = getattr(operation, "id", None) if operation is not None else None
        notice = json.dumps({"event": event, "run_id": run_id, "operation_id": operation_id},
                            ensure_ascii=True, separators=(",", ":"))
        steps = [("event", lambda: self.context.event(event, operation_id=operation_id)),
                 ("notify", lambda: print("[harness-json] " + notice, file=sys.stderr, flush=True))]
        if operation is not None:
            steps.append(("link", lambda: operation.link(run_id)))
        for name, step in steps:
            try:
                step()
            except Exception as error:
                warn(f"{event} 的观察步骤 {name} 失败，不影响运行：{error}")

    def load_run(self, ident):
        """Load a run; a failure is classified by its own nature (spec 2.2), never as one blanket type."""
        require_run_id(ident)
        path = self.context.state / "runs" / ident / "state.json"
        try:
            # Version and identity are checked on a local value: binding the store
            # reads id and store_revision and locks the directory that id names.
            outcome = StateFiles(self.context.state).read(("runs", ident, "state.json"), limit=None)
            if outcome.state == "absent":
                raise missing_ledger(path)
            raw = outcome.evidence({"artifact": str(path)})
            with stops.evidence_reads(source={"artifact": str(path)}):
                run = parse_current_ledger(raw)
                if run.get("id") != ident:
                    raise HarnessError("运行台账字段缺失或类型无效；保留原文件并核对证据")
            self.context.run = run
            if isinstance(run.get("repo"), str) and run["repo"] != str(self.context.repo):
                raise HarnessError("Run 属于另一个项目",
                                   stop=stops.make("invalid_input", "cli_arguments", data={"option": "repo"}))
            self.load_checks()
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception as error:
            value = stops.load_failure(error)
            if isinstance(error, HarnessError):
                error.stop = value
                raise
            raise HarnessError(str(error) or type(error).__name__, stop=value) from error

    def load_checks(self):
        """The read-only checks load_run applies after reading the ledger; settling reruns them."""
        with stops.evidence_reads():
            self._load_checks()

    def _load_checks(self):
        runtime = self.context
        required = {"id": str, "repo": str, "worktree": str, "status": str, "commander": str,
                    "goal": str, "branch": str, "expected_head": str, "base_commit": str,
                    "tasks": list, "original_tasks": list,
                    "accepted": dict,
                    "review_receipts": dict,
                    "worker_receipts": dict, "commander_receipts": dict, "worktree_binding": dict,
                    "scope": list,
                    "plan_history": list,
                    "agent_dispatches": int, "plan_approval_required": bool,
                    "environment_updates": list, "environment_checks": list,
                    "decision_requests": list, "operator_decisions": list, "task_checkpoints": list, "checkpoint_batches": list,
                    "continuation_history": list, "task_constraints": list, "store_revision": int}
        if any(type(runtime.run.get(k)) is not t for k, t in required.items()):
            raise HarnessError("运行台账字段缺失或类型无效；保留原文件并核对证据")
        ledger_shapes.require(runtime.run)
        self.validate_stop()
        self.validate_quota_wait()
        try:
            if boundary.operator_entries(self.context.run["scope"]) != self.context.run["scope"]:
                raise HarnessError("duplicate entry")
        except HarnessError as error:
            raise HarnessError(f"运行台账的范围边界无效（{error}）；保留原文件并核对证据") from error
        if ("workspace_inputs" not in self.context.run
                or self.context.run["workspace_inputs"] is not None and not isinstance(self.context.run["workspace_inputs"], dict)):
            raise HarnessError("运行输入绑定字段缺失或无效；保留现场")
        validate_command_directories(self.context.run["dispatches"], self.context.directory)
        self.validate_recovery_links()
        validate_result(self.context.run)
        checkout_identity.validate_checkout_entries(self.context.run)
        self.validate_command_shapes()
        self.services.worker_receipts.validate_links()
        self.services.budgets.validate_attempt_accounting()
        self.services.environment.validate_environment_links()
        self.services.decisions.validate_decision_links()
        self.services.progress.validate_checkpoint_links()
        continuation_packet(runtime)
        task_constraints.validate(runtime)
        finding_waivers.validate(runtime)
        rereview_origins(runtime.run, files=run_files(runtime))
        pending = runtime.run.get("pending_task", {})
        prepared = {"rereview", "superseded_directive"} & pending.keys()
        if prepared or pending.get("stage") == "reviewing" and runtime.run["finding_waivers"]:
            if prepared and "pending_directive" in runtime.run:
                raise HarnessError("任务重审与活跃待派发指令同时存在；保留现场")
            files = run_files(runtime)
            reviews = finding_waivers.validate_task_preparation(runtime.run, pending, files=files)
            for entry in runtime.run["dispatches"]:
                if entry["id"] in reviews:
                    frozen_request(runtime.run, entry["id"], files=files)

    def settle_stop(self, error, *, ident=None):
        """Settle a stop before it is saved or leaves (spec 2.2): rerun the load checks.

        A failure makes the load failure the final value, recording the stop it
        replaces in ``superseded``; the final value is written back to the error.
        Interrupts are not settled. Returns the final value (``stops.of``).
        """
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            return stops.of(error)
        wake_stop = getattr(error, "_wake_stop", None)
        original = getattr(error, "_unpublished_stop", None) or wake_stop or stops.of(error)
        final, _ = self._settled(original, ident)
        if final is None:
            final = wake_stop
        if final is not None:
            try:
                error.stop = final
            except (AttributeError, TypeError):
                pass
        return stops.of(error)

    def settle_publication(self, kind, reason):
        """Settle an approval stop against the staged ledger before its save."""
        original = {"kind": kind, "reason": reason}
        final, failure = self._settled(original, None)
        if final is not None:
            # The staged ledger may be discarded by stop rebasing. Preserve this
            # failure, but reserve load_integrity for the final base.
            if (final["kind"], final["reason"]) == ("evidence", "load_integrity"):
                final["reason"] = "runtime_integrity"
            final["data"].pop("superseded")
            error = HarnessError(f"{failure}（未发布停止 {kind}/{reason}）", stop=final)
            error._unpublished_stop = original
            raise error from failure

    def _settled(self, original, ident):
        """Rerun the load checks: (None, None) when they pass, else (final value replacing ``original``, failure)."""
        try:
            if ident is None:
                self.load_checks()      # the in-memory ledger the stop save is about to commit
            else:
                self.load_run(ident)    # what the next resume or abandon will load from disk
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception as failure:
            final = stops.load_failure(failure)
            final["data"].pop("detail", None)
            final["data"]["superseded"] = {"kind": original["kind"], "reason": original["reason"]}
            return final, failure
        return None, None

    def validate_stop(self):
        """``stop`` exists exactly while the status is a stop, matches it, and is registered."""
        stops.validate_ledger(self.context.run)

    def validate_quota_wait(self):
        """A quota wait record exists only while running and has exactly its shape (harness.quota_wait)."""
        quota_wait.validate_ledger(self.context.run)

    # ---- resume()'s read-only preconditions; a quota wait reruns them in its process on waking ----
    def verify_assets_and_plan(self):
        """The shared assets the run was created with, the environment artifacts and the published plans."""
        if self.context.run.get("asset_digest") != asset_digest(self.context.config):
            raise HarnessError("共享规则、skills 或 MCP 已改变；请恢复原版本后继续", stop=stops.make("config_mismatch", "shared_assets"))
        self.services.environment.environment_context()
        # The published plan is the authority.
        self.services.planning.verify_plan_authority()

    def verify_binding_and_indexes(self):
        """The saved worktree Git binding exists; the dispatches' path and input indexes are intact."""
        if not self.context.run["worktree_binding"]:
            raise HarnessError("缺少已保存的 worktree Git 绑定，无法安全恢复；"
                               f"使用 abandon {self.context.run['id']} 保留证据后重新运行；"
                               "若工作树或分支已创建，请核对后手工清理", stop=stops.make("workspace_mismatch", "binding_missing"))
        validate_dispatch_indexes(self.context.directory, self.context.run["dispatches"])
        validate_input_dispatch_indexes(self.context.directory, self.context.run["dispatches"])

    def verify_head_and_inputs(self):
        """Check the worktree against the saved intent or checkpoint, then validate inputs and receipt links."""
        pending = self.context.run.get("pending_acceptance", {})
        if "intent" in pending:
            acceptance.state(self.context, pending["intent"])
        elif git.head(self.context.worktree, binding=self.context.run["worktree_binding"]) != self.context.run["expected_head"]:
            raise HarnessError("worktree HEAD 与检查点不同；请先核对提交，不自动重放", stop=stops.make("workspace_mismatch", "head_changed", data={"expected_head": self.context.run["expected_head"]}))
        from .workspace_inputs import validate_inputs
        validate_inputs(self.context.run, self.context.directory)
        self.services.worker_receipts.validate_links()

    def verify_reverify(self, confirm_exited=()):
        """Require a demonstrably unreturned decision before re-verification may write."""
        run = self.context.run
        receipt = run["commander_receipts"].get(DECIDE_KEY)
        if receipt is None:
            return
        dispatch_id = receipt["dispatch_id"]
        if dispatch_id not in confirm_exited:
            entry = next(d for d in run["dispatches"] if d["id"] == dispatch_id)
            ensure_dispatches_exited([entry], state=self.context.state, directory=self.context.directory)
        settlement = self.services.receipts.settlement(DECIDE_KEY, capture=True)
        if settlement.kind != "unreturned" or settlement.capturable:
            raise HarnessError("--reverify 不能用于已返回、尚未处理的指挥决定；先普通 resume",
                               stop=stops.make("invalid_input", "run_state", data={"status": run["status"]}))

    def wake_checks(self):
        """After a quota wait, before the scheduling loop: resume()'s read-only preconditions, in its order.

        The ledger on disk is still the one this process just committed (``check_current``),
        and the load checks run as ``load_run`` would. A refusal still needs settling on
        the stop's actual ledger if published. Then run the three shared checks. The steps
        of resume() that write (exit confirmation, landing a returned ask, terminal capture
        digests, recovery inputs) and the configuration comparison (this process never
        reloads its configuration) are not part of it.
        """
        self.context.store.check_current()
        try:
            self.load_checks()
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception as failure:
            value = stops.load_failure(failure)
            error = HarnessError(str(failure) or type(failure).__name__, stop=value)
            # Keep the triggering failure for settlement on the ledger that will be published.
            error._wake_stop = ({**value, "reason": "runtime_integrity"}
                                if (value["kind"], value["reason"]) == ("evidence", "load_integrity") else value)
            raise error from failure
        self.verify_assets_and_plan()
        self.verify_binding_and_indexes()
        self.verify_head_and_inputs()

    @stops.reads_evidence
    def validate_command_shapes(self):
        """Check saved task commands, including a supplied plan awaiting registration (rule 21.1)."""
        for field in ("tasks", "original_tasks"):
            for index, task in enumerate(self.context.run[field]):
                if not isinstance(task, dict):
                    raise HarnessError(f"运行台账 {field}[{index}] 不是对象；保留原文件并核对证据")
                try:
                    validate_required_commands(task)
                except HarnessError as error:
                    raise HarnessError(f"运行台账 {field}[{index}] 的命令无效：{error}；保留原文件并核对证据") from error

    def validate_recovery_links(self):
        """Reject inconsistent recovery links before any resumed side effects.

        This checks ledger structure, not artifact integrity or candidate validity;
        the existing phase-specific gates still validate those when consumed.
        """
        runtime = self.context
        def fail(field):
            raise HarnessError(f"运行台账恢复状态无效：{field}；保留原文件并核对证据")

        def mapping(value, field):
            if not isinstance(value, dict):
                fail(field)
            return value

        for field in ("pending_task", "pending_acceptance", "pending_post_accept", "pending_revision",
                      "pending_directive", "worker_recovery"):
            if field in self.context.run:
                mapping(self.context.run[field], field)
        if "pending_revision" in self.context.run and (
                any(field in self.context.run for field in ("pending_task", "pending_acceptance",
                                                            "pending_post_accept", "pending_directive"))
                or "commander:decide:run" in self.context.run["commander_receipts"]):
            fail("pending_revision 不能与任务阶段、待派发指令或指挥决定回执同时存在")

        def plan_reference(value, field, revision):
            value = mapping(value, field)
            digest = value.get("artifact_digest")
            if (set(value) != {"revision", "artifact", "artifact_digest"} or value.get("revision") != revision
                    or value.get("artifact") != str(self.context.directory / "plans" / f"revision-{revision}.json")
                    or not isinstance(digest, str) or len(digest) != 64
                    or any(c not in "0123456789abcdef" for c in digest)):
                fail(field + " 必须只含修订号、计划文件路径与 SHA256")

        history = self.context.run["plan_history"]
        for index, row in enumerate(history):
            plan_reference(row, f"plan_history[{index}]", index)
        if bool(history) != bool(self.context.run["tasks"]):
            fail("plan_history 与 tasks 必须同时为空或同时非空")
        run = self.context.run
        if run["status"] == "awaiting_approval":
            supplied = stops.plan_approval_hold(run)["reason"] == "supplied_plan"
            if (not run["plan_approval_required"] or history
                    or supplied != bool(run["original_tasks"])
                    or (not supplied and DECIDE_KEY not in run["commander_receipts"])):
                fail("待批准停止必须对应尚未发布的首版")
        if "pending_revision" in self.context.run:
            plan_reference(self.context.run["pending_revision"], "pending_revision", len(history))

        task_ids, folded_ids = set(), set()
        for index, task in enumerate(self.context.run["tasks"]):
            field = f"tasks[{index}]"
            ident = mapping(task, field).get("id")
            # validate_plan's rule: IDs equal under fold_name name one evidence directory.
            if not isinstance(ident, str) or not ident or fold_name(ident) in folded_ids:
                fail(field + ".id 缺失、类型无效或重复（不区分大小写等折叠后比较）")
            task_ids.add(ident)
            folded_ids.add(fold_name(ident))

        def task_reference(ident, field):
            if not isinstance(ident, str) or ident not in task_ids:
                fail(field + " 必须引用现有任务的字符串 ID")

        for field in ("pending_task", "pending_acceptance"):
            if field in self.context.run:
                task_reference(self.context.run[field].get("task_id"), field + ".task_id")
        pending = self.context.run.get("pending_acceptance", {})
        if "intent" in pending:
            field = "pending_acceptance.intent"
            intent = mapping(pending["intent"], field)
            expected_head = self.context.run["expected_head"]

            def hex_string(value, length):
                return (isinstance(value, str) and len(value) == length
                        and all(c in "0123456789abcdef" for c in value))

            if set(intent) != {"ref", "parent", "tree", "commit", "files", "index_before", "index_synced"}:
                fail(field + " 键不符")
            if not isinstance(intent["ref"], str) or intent["ref"] != self.context.run["worktree_binding"].get("branch"):
                fail(field + ".ref 必须等于 worktree 绑定分支")
            if intent["parent"] != expected_head:
                fail(field + ".parent 必须等于 expected_head")
            for key in ("tree", "commit"):
                if not expected_head or not hex_string(intent[key], len(expected_head)):
                    fail(field + "." + key + " 必须是与 expected_head 同长度的小写十六进制字符串")
            if not isinstance(intent["files"], list) or any(not isinstance(path, str) for path in intent["files"]):
                fail(field + ".files 必须是字符串列表")
            for key in ("index_before", "index_synced"):
                if not hex_string(intent[key], 64):
                    fail(field + "." + key + " 必须是 64 位小写十六进制字符串")
        for tid, entry in self.context.run["accepted"].items():
            field = f"accepted.{tid}"
            if not isinstance(mapping(entry, field).get("tree"), str):
                fail(field + ".tree 必须是字符串")
        if "pending_post_accept" in self.context.run:
            field = "pending_post_accept.payload"
            payload = mapping(self.context.run["pending_post_accept"].get("payload"), field)
            task_reference(payload.get("task_id"), field + ".task_id")
        if self.context.run.get("current_task") is not None:
            task_reference(self.context.run["current_task"], "current_task")
        directive = self.context.run.get("pending_directive")
        if directive is not None:
            selected = mapping(directive.get("directive"), "pending_directive.directive").get("selected_task")
            if selected != self.context.run.get("current_task"):
                fail("pending_directive 的任务必须等于 current_task")
            if "revision" in directive and (type(directive["revision"]) is not int
                                            or directive["revision"] != len(self.context.run["plan_history"]) - 1):
                fail("pending_directive.revision 必须指向最后一个计划版本")

        dispatches = {entry["id"]: entry for entry in self.context.run["dispatches"]}

        def reference(ident, key, field):
            if not isinstance(ident, str) or ident not in dispatches:
                fail(field + " 引用了不存在的 dispatch")
            entry = dispatches[ident]
            if key != f"{entry.get('role')}:{entry.get('kind')}:{entry.get('task_id')}":
                fail(field + " 与 dispatch 的角色、类型或任务不符")

        def source(value, key, field):
            value = mapping(value, field)
            reference(value.get("dispatch_id"), key, field)

        for field, role in (("worker_receipts", "worker"), ("review_receipts", "reviewer"), ("commander_receipts", "commander")):
            for key, receipt in self.context.run[field].items():
                if not key.startswith(role + ":"):
                    fail(field + "." + key)
                source(receipt, key, field + "." + key)
        # Redo links (dispatch.redo_basis): rechecked here so the derivation holds at load.
        model_roles = ("commander", "worker", "reviewer")
        dispatch_list = self.context.run["dispatches"]
        retried = set()
        for index, entry in enumerate(dispatch_list):
            key = f"{entry.get('role')}:{entry.get('kind')}:{entry.get('task_id')}"
            if entry.get("status") == "invalid":
                output = mapping(entry.get("invalid_output"), "dispatches.invalid_output")
                artifact, digest = output.get("artifact"), output.get("artifact_digest")
                if (not isinstance(artifact, str) or Path(artifact).parent != self.context.directory / "dispatches" / str(entry.get("id"))
                        or not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest)):
                    fail("dispatches.invalid_output 必须指向本派发目录内的原件并带 SHA256")
            if "retry_of" not in entry:
                continue
            previous = next((item for item in reversed(dispatch_list[:index])
                             if item.get("role") in model_roles and item.get("invoked") is True), None)
            if (previous is None or previous.get("id") != entry["retry_of"]
                    or f"{previous.get('role')}:{previous.get('kind')}:{previous.get('task_id')}" != key
                    or previous.get("status") != "invalid" or "retry_of" in previous
                    or entry.get("role") not in ("commander", "reviewer")
                    or entry.get("role") == "reviewer" and previous.get("snapshot_digest") != entry.get("snapshot_digest")):
                fail("dispatches.retry_of 必须指向它之前最后一次模型调用，且那是同一调用、未重做过的无效输出")
            if entry.get("invoked") is True:
                if entry["retry_of"] in retried:
                    fail("dispatches.retry_of 重复")
                retried.add(entry["retry_of"])

        # The decide a directive came from: shape and an earlier decide only; check_directive compares a revision's with its plan.
        positions = ledger_shapes.decision_positions(dispatch_list)

        def decision_source(value, field, before):
            if problem := ledger_shapes.decision_source_problem(value, positions, before):
                fail(field + " " + problem)

        if directive is not None and "source" in directive:
            decision_source(directive["source"], "pending_directive.source", len(dispatch_list))
        # A directive a task constraint voided keeps its source, from a decide before that registration;
        # task_constraints.validate checks the rest of the row.
        for row in self.context.run["task_constraints"]:
            voided = row.get("superseded_directive") if isinstance(row, dict) else None
            if isinstance(voided, dict) and "source" in voided and type(row.get("dispatch_count")) is int:
                decision_source(voided["source"], "task_constraints.superseded_directive.source", row["dispatch_count"])
        for tid, recovery in self.context.run.get("worker_recovery", {}).items():
            source(recovery, f"worker:implement:{tid}", "worker_recovery." + tid)
        # A rejected proposal (spec-6 5.3): shape only; the rejection file is read where it is used.
        receipt = self.context.run["commander_receipts"].get("commander:decide:run") or {}
        for entry in dispatch_list:
            if "proposal_rejection" not in entry:
                continue
            value = mapping(entry["proposal_rejection"], "dispatches.proposal_rejection")
            digest = value.get("artifact_digest")
            if (set(value) != {"artifact", "artifact_digest"} or not isinstance(digest, str) or len(digest) != 64
                    or any(c not in "0123456789abcdef" for c in digest)
                    or value.get("artifact") != str(self.context.directory / "proposal-rejections" / f"{digest}.json")
                    or (entry.get("role"), entry.get("kind"), entry.get("task_id")) != ("commander", "decide", "run")
                    or entry.get("invoked") is not True or entry.get("status") != "completed"
                    or receipt.get("dispatch_id") == entry.get("id")):
                fail("dispatches.proposal_rejection 必须只在已调用、已判定的指挥决定上，引用拒绝文件，且该派发没有回执")

    @interrupts.installed()
    def abandon(self, ident, *, confirm_exited=()):
        """Mark an unfinished run abandoned; the worktree is removed only by cleanup-run."""
        interrupts.bind(self.context.store)
        self.load_run(ident)

        def abandon_locked():
            # Reload under the lock so a concurrent completion cannot be lost.
            self.load_run(ident)
            try:
                interrupts.deliver()
                if self.context.run["status"] == "completed":
                    raise HarnessError("已完成的 run 不能标记为放弃",
                                       stop=stops.make("invalid_input", "run_state", data={"status": "completed"}))
                self.context.confirm_exited(confirm_exited)
                interrupts.deliver()
                self.context.ensure_exited()
                if self.context.run["status"] == "abandoned":
                    interrupts.terminal()
                    return self.context.run
                leave, leave_error = None, None
                try:
                    leave = self.services.finalization.written_leave_for_abandon()
                except Exception as error:
                    value = stops.of(error)
                    leave_error = {"stop": f"{value['kind']}/{value['reason']}",
                                   "error": value["data"].get("detail") or type(error).__name__}
                with self.context.publish(terminal=True):
                    if leave is not None:
                        self.context.run["final_history"][-1] = leave
                        self.context.run["review_receipts"].pop(FINAL_RECEIPT, None)
                    self.context.run["status"] = "abandoned"
                    self.context.run.pop("stop", None)
                    quota_wait.clear(self.context.run)  # a killed process's leftover record
            except BaseException as error:
                # The operation boundary: a refusal after a successful load is settled once.
                if not self.context.store.keep_terminal(error):
                    self.settle_stop(error, ident=ident)
                    raise
            observe_terminal("写检查点", self.context.checkpoint)
            if leave is not None:
                observe_terminal("final_attempt_left", self.context.event, "final_attempt_left",
                                 attempt=leave["attempt"], dispatch_id=leave["review_source"]["dispatch_id"],
                                 status=leave["status"])
            fields = {"written_leave_error": leave_error} if leave_error is not None else {}
            observe_terminal("run_abandoned", self.context.event, "run_abandoned", **fields)
            return self.context.run
        # A busy lock points to a wait the ledger read outside the lock records.
        return self.context.run_lock(quota_wait.busy_stop(self.context.run), abandon_locked)

    @interrupts.installed()
    def constrain(self, ident, value):
        """Register ``value`` (task_constraints.read_input) for one unaccepted task at a settled stop.

        It only registers: no model, no exit confirmation, no change of status, stop or budgets. A refusal
        writes no ledger; the committed registration is the terminal result a later failure keeps.
        """
        interrupts.bind(self.context.store)
        self.load_run(ident)
        task_id = value["task_id"]

        def constrain_locked():
            self.load_run(ident)
            run = self.context.run

            def refuse(stage, text):
                raise HarnessError(text, stop=stops.make("invalid_input", "run_state", source={"task_id": task_id},
                                                         data={"status": run["status"], "stage": stage}))
            changed = False
            try:
                interrupts.deliver()
                if run["status"] in ("completed", "abandoned"):
                    refuse("terminal", "run 已完成或已放弃，不能登记任务约束")
                self.services.planning.verify_plan_authority()
                if not run["tasks"]:
                    refuse("plan_unpublished", "首版计划尚未发布，不能登记任务约束；"
                           "用 status RUN 查看待定首版，待批时可用 resume RUN --approve-plan REQUEST_ID --no-dispatch 发布后登记")
                if unsettled(run):
                    refuse("unsettled", "台账里还有未结算的回执、未确认的退出、未发布的修订或持有的提案；"
                                        "先 resume RUN --no-dispatch（需要时带 --confirm-exited、--scope 或 --reject-request）"
                                        "结算，它不调用模型；之后按 status RUN --full 显示的实际阶段决定能否登记")
                if task_id not in {task["id"] for task in run["tasks"]}:
                    refuse("unknown_task", f"任务 {task_id} 不在当前计划里；先 status RUN 核对任务 ID")
                if task_id in run["accepted"]:
                    refuse("task_accepted", f"任务 {task_id} 已接受，约束只保留历史；需要改动时新开修正任务")
                if run.get("pending_acceptance", {}).get("task_id") == task_id:
                    refuse("pending_acceptance", f"任务 {task_id} 已有保存的批准或提交意图，接受不再调用模型，约束不会被审阅读到；"
                                                 "普通 resume 完成接受，或 abandon")
                if task_constraints.voided_directive(run, task_id) is not None:
                    # The worker dispatch's own directive check: a constraint is no way to switch candidates.
                    self.verify_binding_and_indexes()
                    self.services.planning.check_directive(task_id, self.context.snapshot())
                changed = task_constraints.publish(self.context, value) is not None
            except BaseException as error:
                if not self.context.store.keep_terminal(error):
                    self.settle_stop(error, ident=ident)
                    raise
                changed = True
            row = task_constraints.latest(run, task_id)
            voided = changed and row["superseded_directive"] is not None
            if changed:
                observe_terminal("task_constraint_registered", self.context.event, "task_constraint_registered",
                                 task_id=task_id, constraint_id=row["id"], sequence=row["sequence"],
                                 withdrawn=row["summary"] is None, voided_directive=voided)
            return {"run_id": run["id"], "task_id": task_id, "changed": changed, "constraint": deepcopy(row),
                    "voided_directive": voided, "status": run["status"]}
        return self.context.run_lock(quota_wait.busy_stop(self.context.run), constrain_locked)

    @interrupts.installed()
    def waive(self, ident, value):
        return self._waiver_operation(ident, value=finding_waivers.check_input(value))

    @interrupts.installed()
    def withdraw_waiver(self, ident, waiver_id):
        return self._waiver_operation(ident, waiver_id=waiver_id)

    def _waiver_operation(self, ident, *, value=None, waiver_id=None):
        interrupts.bind(self.context.store)
        self.load_run(ident)

        def locked():
            self.load_run(ident)
            run = self.context.run
            waiver = (finding_waivers.retry(run, value) if value is not None else
                      next((row for row in run["finding_waivers"] if "scope" in row and row["id"] == waiver_id), None))
            scope = value["scope"] if value is not None else waiver["scope"] if waiver else None
            source = {"task_id": scope} if scope is not None else {}

            def refuse(stage, message):
                raise HarnessError(message, stop=stops.make(
                    "invalid_input", "run_state", source=source, data={"status": run["status"], "stage": stage}))

            def review_preparation():
                preparation = finding_waivers.cancellable_preparation(run, scope)
                if preparation is None:
                    if scope == "final":
                        if run["final_history"] and run["final_history"][-1]["status"] == "running":
                            refuse("review_round", "整体审阅轮次正在进行，请先普通 resume")
                    elif run.get("pending_task", {}).get("task_id") == scope:
                        refuse("review_round", "任务审阅轮次正在进行，请先普通 resume")
                return preparation

            changed, preparation, withdrawal, findings = False, None, None, None
            try:
                interrupts.deliver()
                if value is None or waiver is None:
                    if run["status"] in ("completed", "abandoned"):
                        refuse("terminal", "run 已完成或已放弃")
                    self.services.planning.verify_plan_authority()
                    if not run["tasks"]:
                        refuse("plan_unpublished", "首版计划尚未发布")
                    if unsettled(run):
                        refuse("unsettled", "run 尚未结算；请先执行 resume RUN --no-dispatch")
                if value is not None:
                    if waiver is None:
                        if scope == "final":
                            last = run["final_history"][-1] if run["final_history"] else {}
                            if last.get("status") == "approved":
                                refuse("final_pending_completion", "整体审阅已批准，等待完成")
                        else:
                            if scope not in {task["id"] for task in run["tasks"]}:
                                refuse("unknown_task", "任务不在当前计划里")
                            if scope in run["accepted"]:
                                refuse("task_accepted", "任务已接受")
                            if run.get("pending_acceptance", {}).get("task_id") == scope:
                                refuse("pending_acceptance", "任务已有保存的批准或接受意图")
                        preparation = review_preparation()
                    progress = finding_waivers.authenticate(self.context, scope, cleaned_retry=waiver is not None
                                                           and run["status"] in ("completed", "abandoned"))
                    identities = waiver["findings"] if waiver is not None else finding_waivers.eligible(self.context, value, progress)
                    findings = finding_waivers.statements(progress, identities)
                    if waiver is None:
                        waiver = finding_waivers.publish(self.context, value, identities, preparation)
                        changed = True
                else:
                    if waiver is None:
                        raise HarnessError("未找到问题裁定登记", stop=stops.make(
                            "invalid_input", "finding_waiver", data={"problem": "unknown_waiver", "waiver_id": waiver_id}))
                    withdrawal = next((row for row in run["finding_waivers"] if row.get("withdraws") == waiver_id), None)
                    if withdrawal is None:
                        binding = finding_waivers.first_binding(run, waiver_id)
                        if binding is not None:
                            raise HarnessError("派发已绑定这份问题裁定", stop=stops.make(
                                "invalid_input", "waiver_bound", source={**source, "dispatch_id": binding},
                                data={"waiver_id": waiver_id}))
                        preparation = review_preparation()
                        withdrawal = finding_waivers.withdraw(self.context, waiver, preparation)
                        changed = True
            except BaseException as error:
                if not self.context.store.keep_terminal(error):
                    self.settle_stop(error, ident=ident)
                    raise
                if value is not None:
                    waiver = run["finding_waivers"][-1]
                else:
                    withdrawal = run["finding_waivers"][-1]
                changed = True
            cancelled = changed and preparation is not None
            result = {"run_id": run["id"], "changed": changed, "waiver": deepcopy(waiver),
                      "cancelled_rereview": cancelled, "status": run["status"]}
            if value is None:
                if changed:
                    observe_terminal("finding_waiver_withdrawn", self.context.event, "finding_waiver_withdrawn",
                                     waiver_id=waiver_id, withdrawal_id=withdrawal["id"], cancelled_rereview=cancelled)
                return {**result, "withdrawal": deepcopy(withdrawal)}
            if changed:
                observe_terminal("finding_waiver_registered", self.context.event, "finding_waiver_registered",
                                 scope=scope, waiver_id=waiver["id"], sequence=waiver["sequence"],
                                 finding_count=len(findings), cancelled_rereview=cancelled)
            result.update(scope=scope, findings=findings, rereview_expected=False)
            if run["status"] in ("completed", "abandoned"):
                return result
            try:
                result["rereview_expected"] = finding_waivers.rereview_grant(self.context, scope) is not None
            except (HarnessError, OSError) as error:
                result["rereview_expected"] = None
                result["rereview_error"] = stops.bounded(str(error))
            return result

        return self.context.run_lock(quota_wait.busy_stop(self.context.run), locked)

    def prepare_plan_approval(self, request_id, stopped_for_approval):
        run = self.context.run
        if run["original_tasks"]:
            pending = boundary.supplied_plan_request_id(run, run["original_tasks"])
        else:
            proposal = self.services.planning.returned_proposal()
            pending = proposal[2] if proposal is not None else None
        if not stopped_for_approval and pending not in run["plan_approvals"]:
            raise plan_not_awaiting(run)
        if pending != request_id:
            raise stale_approval(request_id)
        return request_id

    @interrupts.installed()
    def resume(self, ident, *, step=False, approve_plan=None, reverify=False, confirm_exited=(),
               scope=(), environment_update=None, operator_decision=None,
               reject_request=None, accept_review=None, no_dispatch=False, limit=()):
        interrupts.bind(self.context.store)
        runtime = self.context
        self.context.saved_stop = None
        if approve_plan is not None:
            validate_approval_id(approve_plan)
        self.load_run(ident)

        def resume_locked():
            self.load_run(ident)
            try:
                interrupts.deliver()

                def state(status):
                    return stops.make("invalid_input", "run_state", data={"status": status})

                def incompatible(*options):
                    return stops.make("invalid_input", "incompatible_options", data={"options": list(options)})
                if self.context.run["status"] == "abandoned":
                    raise HarnessError("该 run 已放弃，不能继续派发；分支与运行证据保留，工作树保留到 cleanup-run 移除为止",
                                       stop=state("abandoned"))
                run = self.context.run
                self.context.commander = run["commander"]
                new_approval = approve_plan
                approval_hold = stops.plan_approval_hold(run) if approve_plan is not None else None
                if approve_plan is not None:
                    conflicts = [option for option, specified in (
                        ("--reject-request", reject_request is not None),
                        ("--accept-review", accept_review is not None), ("--scope", scope),
                        ("--operator-decision", operator_decision is not None),
                        ("--environment-update", environment_update is not None),
                        ("--reverify", reverify), ("--confirm-exited", confirm_exited)) if specified]
                    if conflicts:
                        raise HarnessError("--approve-plan 不能与这些选项合用",
                                           stop=incompatible("--approve-plan", *conflicts))
                    if approve_plan in run["plan_approvals"]:
                        new_approval = None
                    elif not run["plan_approval_required"] or run["plan_history"]:
                        raise plan_not_awaiting(run)
                    elif approval_hold:
                        if approval_hold["source"].get("request_id") != approve_plan:
                            raise stale_approval(approve_plan)
                    elif not run["plan_approvals"]:
                        raise plan_not_awaiting(run)
                if run["status"] == "completed":
                    if (confirm_exited or scope or environment_update is not None or operator_decision is not None
                            or reject_request is not None or accept_review is not None or limit):
                        raise HarnessError("恢复修改选项仅用于未完成的 run（含 --scope、--reject-request、--accept-review 与 --limit）",
                                           stop=state("completed"))
                    interrupts.terminal()
                    return self.context.run
                if reject_request is not None and (operator_decision is not None or environment_update is not None
                        or reverify or scope or accept_review is not None):
                    raise HarnessError("--reject-request 不能与决定、环境更新、重验、扩大范围或接受审阅冲突合用",
                                       stop=incompatible("--reject-request", "--operator-decision", "--environment-update",
                                                         "--reverify", "--scope", "--accept-review"))
                if accept_review is not None and (operator_decision is not None or environment_update is not None
                        or reverify or scope):
                    raise HarnessError("--accept-review 不能与决定、环境更新、重验或扩大范围合用",
                                       stop=incompatible("--accept-review", "--operator-decision", "--environment-update",
                                                         "--reverify", "--scope"))
                if operator_decision is not None and environment_update is not None:
                    raise HarnessError("--operator-decision 不能与环境更新合用",
                                       stop=incompatible("--operator-decision", "--environment-update"))
                if environment_update is not None and (reverify or scope):
                    raise HarnessError("--environment-update 不能与 --reverify 或 --scope 合用",
                                       stop=incompatible("--environment-update", "--reverify", "--scope"))
                declared = boundary.declared(scope)
                requested_limits = limits.parse(limit)
                # Checked before any write, including an exit confirmation: a returned
                # decision is never discarded by re-verification.
                if reverify:
                    self.verify_reverify(confirm_exited)
                parsed_decisions = None
                if operator_decision is not None:
                    # Read and parse the whole batch once, before any write; every later
                    # check, the prewrite and the registration use these same values.
                    from .decisions import read_decision
                    paths = [operator_decision] if isinstance(operator_decision, (str, Path)) else list(operator_decision)
                    with stops.classify("invalid_input", "input_schema", data={"option": "--operator-decision"}):
                        parsed_decisions = [read_decision(path) for path in paths]
                    if reverify and any(value["decision"] == "stop" for value in parsed_decisions):
                        # A stop answer ends this resume before re-verification could happen.
                        raise HarnessError("--reverify 不能与 stop 答复合用",
                                           stop=incompatible("--operator-decision(stop)", "--reverify"))
                # The rejection file is read here too, once, before any write: a file that
                # cannot be read or parsed is refused without rewriting the run.
                rejection = read_request_rejection(reject_request) if reject_request is not None else None
                accepted_conflict = review_conflicts.read_accept(accept_review) if accept_review is not None else None
                conflict_choice = ((accepted_conflict, "accept") if accepted_conflict is not None
                                   else (rejection["request_id"], "reject")
                                   if rejection is not None and rejection["request_id"].startswith("conflict_") else None)
                if conflict_choice is not None and confirm_exited:
                    raise HarnessError("审阅冲突的选择不能与 --confirm-exited 合用；先单独 resume RUN --confirm-exited 结算退出，"
                                       "run 再次停在这次冲突时再选择",
                                       stop=incompatible(review_conflicts.OPTIONS[conflict_choice[1]], "--confirm-exited"))
                with stops.classify("config_mismatch", "immutable_config"):
                    config_changes = self.context.config.resume_changes(
                        self.context.run["config_snapshot"], self.context.run["adopted_config"])
                adopted = self.context.config.adopted() if config_changes else None
                # Checked before any write of this resume, the audited exit confirmation included.
                self.verify_assets_and_plan()
                if conflict_choice is not None and (unsettled(self.context.run)
                                                    or self.services.workflow.commander_gate() is not None):
                    # A choice on a review conflict saves nothing before it is checked: a run with anything left to
                    # settle, or with an open commander question (registered by a process that died before saving its
                    # stop), is not stopped at the conflict; a plain resume settles it or stops at the question.
                    raise review_conflicts.stale(*conflict_choice)
                self.context.confirm_exited(confirm_exited)
                self.context.ensure_exited()
                self.verify_binding_and_indexes()
                # A returned ask lands on the common preconditions alone, before the
                # HEAD gate below; the run then stops at the question.
                if new_approval is None:
                    try:
                        self.services.planning.land_returned_ask()
                    except BaseException as error:
                        if self.services.workflow.stop(error) is Workflow.KEPT:
                            return self.context.run
                        raise
                self.verify_head_and_inputs()
                with stops.classify("invalid_input", "input_schema", data={"option": "--environment-update"}):
                    update = (self.services.environment.prepare_environment_update(environment_update)
                              if environment_update is not None else None)
                decision_values, decisions = (self.services.decisions.prepare_operator_decisions(
                                                  operator_decision, values=parsed_decisions)
                                              if operator_decision is not None else ([], []))
                publish_rejection = choice = None
                if conflict_choice is not None:
                    # The saved stop and the release gate's own derivation on the live candidate; checked again
                    # before publication.
                    choice = review_conflicts.prepare_choice(runtime, *conflict_choice,
                                                             rejection["reason"] if rejection is not None else None)
                elif rejection is not None:
                    if rejection["request_id"].startswith("proposal_"):
                        prepared = self.services.planning.prepare_proposal_rejection(rejection)
                        publish_rejection = lambda: self.services.planning.record_proposal_rejection(prepared)
                    else:
                        prepared = prepare_continuation_rejection(runtime, rejection)
                        publish_rejection = lambda: publish_continuation_rejection(runtime, prepared)
                if new_approval is not None:
                    new_approval = self.prepare_plan_approval(new_approval, approval_hold is not None)
                limit_raise = limits.prepare(self.context.run, requested_limits)
                added = [pattern for pattern in declared if pattern not in self.context.run["scope"]]
                # After every input is prepared: a rejected input never follows this possible digest save.
                self.services.receipts.validate_pending_terminal_captures()
                if choice is not None:
                    # A choice on a review conflict takes no answer or scope; the conflict is checked again on the
                    # live candidate before saving the choice with the other resume inputs.
                    review_conflicts.publish_choice(runtime, choice, adopted=adopted, limit_raise=limit_raise)
                else:
                    # Publish the prepared resume inputs in one commit before scheduling.
                    self.services.decisions.commit_resume_inputs(decisions, scope_added=added, adopted=adopted,
                                                                limit_raise=limit_raise, plan_approval=new_approval)
                if new_approval is not None:
                    self.context.event("plan_approved", request_id=new_approval)
                if config_changes:
                    self.context.event("resume_config_changed", changes=config_changes)
                if limit_raise is not None:
                    raised = "、".join(f"{item['key']} {item['old']} → {item['new']}" for item in limit_raise["changes"])
                    self.context.event("limits_raised", stderr_message=f"运行期上限已提高：{raised}",
                                       sequence=limit_raise["sequence"], changes=limit_raise["changes"])
                if added:
                    displayed = escape_json_controls(json.dumps(added, ensure_ascii=False))
                    print("[harness] 范围边界已扩大：" + displayed
                          + "；当前与之后的提案都可复用这些条目", file=sys.stderr, flush=True)
                if operator_decision is not None:
                    stopped = next((value for value in decision_values if value["decision"] == "stop"), None)
                    if stopped is not None:
                        request = next(item for item in self.context.run["decision_requests"]
                                       if item["id"] == stopped["request_id"])
                        error = HarnessError("操作者决定停止；决定与原证据已保存，未派发模型",
                                             stop=self.services.workflow.operator_stopped(request))
                        if self.services.workflow.stop(error) is Workflow.KEPT:
                            return self.context.run
                        raise error
                self.context.memory.repo = self.context.worktree
                self.context.memory.binding = self.context.run["worktree_binding"]
                self.services.environment.record_environment_update(update)
                if publish_rejection is not None:
                    publish_rejection()
                if run["tasks"]:
                    self.services.planning.report_command_requirements()
                # Announce after resume() gates pass; earlier explicit audit writes
                # survive rejection. Stops inside execute() still emit run_stopped.
                interrupts.deliver()
                self.announce("run_resumed")
                # Scoped to this resume's scheduling: a later call on the same runtime dispatches.
                self.context.no_dispatch_requested = no_dispatch
                try:
                    return self.services.scheduler.execute(step=step, resumed=True, reverify=reverify)
                finally:
                    self.context.no_dispatch_requested = False
            except BaseException as error:
                # A saved stop already checked its ledger.
                saved = self.context.saved_stop
                if saved is None or saved[0] is not error:
                    self.settle_stop(error, ident=ident)
                raise
        # A busy lock points to a wait the ledger read outside the lock records.
        return self.context.run_lock(quota_wait.busy_stop(self.context.run), resume_locked)
