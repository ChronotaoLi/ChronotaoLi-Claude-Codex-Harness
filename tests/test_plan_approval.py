"""First-plan approval and publication through a real bound Git worktree."""
from pathlib import Path
from unittest.mock import patch

from harness import limits
from harness.planning import DECIDE_KEY
from harness.scope import proposal_request_id, supplied_plan_request_id
from harness.util import HarnessError, read_json, write_json
from test_harness import (ROOT, RepoCase, crash_after_save, crash_point, refused_by_cli, run_cli,
                          scratch, walk_exit)
from test_runtime_changes import ScriptedBackend


class PlanApprovalTests(RepoCase):
    def prepare(self, *, supplied=False):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        plan = self.plan() if supplied else None
        pending = engine.start("Implement greet", plan, pause_after_plan=True)
        return engine, backend, pending, pending["stop"]["source"]["request_id"]

    @staticmethod
    def plan():
        return read_json(ROOT / "examples/plan.json")

    def test_model_waits_with_one_bound_receipt_and_publishes_once(self):
        engine, backend, pending, request_id = self.prepare()
        receipt = pending["commander_receipts"][DECIDE_KEY]
        self.assertEqual(request_id, proposal_request_id(pending, receipt))
        fields = ("original_tasks", "tasks", "plan_history", "plan_approvals")
        self.assertEqual([pending[key] for key in fields], [[], [], [], []])
        self.assertEqual(pending["dispatches"][0]["status"], "completed")
        plan_path = engine.directory / "plans" / "revision-0.json"
        self.assertFalse(plan_path.exists())
        code, detail = run_cli(self, backend, ["resume", pending["id"], "--approve-plan", request_id,
                                               "--no-dispatch", "--operation-id", "approve-first"])
        self.assertEqual(code, 0, detail)
        state = read_json(engine.directory / "state.json")
        self.assertEqual((state["status"], state["plan_approvals"], state["commander_receipts"]),
                         ("paused", [request_id], {}))
        record = read_json(self.repo / ".harness" / "operations" / "approve-first.json")
        self.assertEqual(record["arguments"]["approve_plan"], request_id)
        self.assertEqual(read_json(plan_path)["source"]["dispatch_id"], receipt["dispatch_id"])
        again = self.engine(backend).resume(state["id"], approve_plan=request_id, no_dispatch=True)
        self.assertEqual((again["plan_approvals"], again["plan_history"], len(backend.calls)),
                         ([request_id], state["plan_history"], 1))

    def test_supplied_waits_then_publishes_via_listed_exit(self):
        engine, backend, pending, request_id = self.prepare(supplied=True)
        self.assertEqual(request_id, supplied_plan_request_id(pending, pending["original_tasks"]))
        self.assertEqual((pending["stop"]["source"], pending["tasks"], pending["plan_history"], backend.calls),
                         ({"request_id": request_id}, [], [], []))
        raw = (engine.directory / "state.json").read_bytes()
        rejected = scratch(self) / "rejection.json"
        write_json(rejected, {"request_id": request_id, "reason": "Change the plan."})
        refused_by_cli(self, backend, ["resume", pending["id"], "--reject-request", str(rejected)],
                       ("invalid_input", "input_schema"), 2)
        self.assertEqual((engine.directory / "state.json").read_bytes(), raw)
        after = walk_exit(self, engine.directory, ("plan_approval", "supplied_plan"), backend=backend,
                          choose=1, expect_status="completed")
        first = read_json(Path(after["plan_history"][0]["artifact"]))
        self.assertEqual((after["plan_approvals"], first["source"], first["tasks"]),
                         ([request_id], None, self.plan()["tasks"]))

    def test_syntax_and_conflicts_refuse_without_ledger_writes(self):
        engine, backend, pending, request_id = self.prepare()
        ledger = engine.directory / "state.json"
        before = ledger.read_bytes()
        operations = self.repo / ".harness" / "operations"
        for attempt in ([], ["proposal_" + "A" * 64], ["plan_" + "1" * 63], ["true"]):
            with self.subTest(attempt=attempt):
                notice = refused_by_cli(self, backend, ["resume", pending["id"], "--approve-plan", *attempt],
                                       ("invalid_input", "cli_arguments"), 2)
                self.assertEqual(notice["data"]["option"], "--approve-plan")
                self.assertFalse(operations.exists())
        for conflict in (("--reject-request", "missing.json"), ("--accept-review", "missing.json"),
                         ("--scope", "src/**"), ("--operator-decision", "missing.json"),
                         ("--environment-update", "missing.json"), ("--reverify",),
                         ("--confirm-exited", "unknown")):
            with self.subTest(conflict=conflict):
                refused_by_cli(self, backend, ["resume", pending["id"], "--approve-plan", request_id, *conflict],
                               ("invalid_input", "incompatible_options"), 2)
        refused_by_cli(self, backend, ["resume", pending["id"], "--approve-plan", "proposal_" + "0" * 64],
                       ("invalid_input", "stale_request"), 2)
        self.assertEqual((ledger.read_bytes(), len(backend.calls)), (before, 1))

    def test_limit_batch_and_approval_share_the_same_save(self):
        engine, backend, pending, request_id = self.prepare()
        ledger = engine.directory / "state.json"
        original = ledger.read_bytes()
        context_chars = limits.effective(pending).value("context_chars") + 1000
        options = {"approve_plan": request_id, "limit": [f"context_chars={context_chars}"], "no_dispatch": True}
        notice = refused_by_cli(self, backend, ["resume", pending["id"], "--approve-plan", request_id,
                                               "--limit", f"context_chars={context_chars}",
                                               "--limit", "task_attempts.greet=99"],
                                ("invalid_input", "run_state"), 2)
        self.assertEqual(notice["data"]["stage"], "plan_unpublished")
        self.assertEqual(ledger.read_bytes(), original)

        commit = engine.context.store.commit
        crash, die = crash_point(engine)

        def fail_before_commit(*args, **kwargs):
            if engine.run["plan_approvals"]:
                die()
            commit(*args, **kwargs)

        with crash, patch.object(engine.context.store, "commit", side_effect=fail_before_commit):
            with self.assertRaises(KeyboardInterrupt):
                engine.resume(pending["id"], **options)
        self.assertEqual(ledger.read_bytes(), original)

        resumed = self.engine(backend)
        crash, fired = crash_after_save(resumed, lambda run: bool(run["plan_approvals"]))
        with crash, self.assertRaises(KeyboardInterrupt):
            resumed.resume(pending["id"], **options)
        self.assertTrue(fired["fired"])
        committed = read_json(ledger)
        self.assertEqual((committed["plan_approvals"], committed["plan_history"]), ([request_id], []))
        self.assertEqual(limits.effective(committed).value("context_chars"), context_chars)
        self.assertEqual(committed["store_revision"], pending["store_revision"] + 1)

        after = self.engine(backend).resume(pending["id"], **options)
        self.assertEqual((after["status"], after["plan_approvals"], after["limit_raises"], len(backend.calls)),
                         ("paused", [request_id], committed["limit_raises"], 1))

    def test_crash_before_approval_stop_or_plan_publication_reuses_receipt(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        crash, fired = crash_after_save(engine, lambda run: any(
            entry["status"] == "completed" for entry in run["dispatches"]))
        with crash, self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", pause_after_plan=True)
        self.assertTrue(fired["fired"])
        run = read_json(engine.directory / "state.json")
        receipt = run["commander_receipts"][DECIDE_KEY]
        pending = self.engine(backend).resume(run["id"], no_dispatch=True)
        request_id = proposal_request_id(pending, receipt)
        self.assertEqual(pending["stop"]["source"]["request_id"], request_id)

        publishing = self.engine(backend)
        write_plan = publishing.services.planning.write_plan
        crash, die = crash_point(publishing)

        def prewrite_then_die(*args, **kwargs):
            write_plan(*args, **kwargs)
            die()

        with crash, patch.object(publishing.services.planning, "write_plan", side_effect=prewrite_then_die):
            with self.assertRaises(KeyboardInterrupt):
                publishing.resume(run["id"], approve_plan=request_id, no_dispatch=True)

        plan_path = engine.directory / "plans" / "revision-0.json"
        prewritten = plan_path.read_bytes()
        saved = read_json(engine.directory / "state.json")
        self.assertEqual((saved["plan_approvals"], saved["plan_history"]), ([request_id], []))
        after = self.engine(backend).resume(run["id"], no_dispatch=True)
        self.assertEqual((after["status"], after["plan_approvals"], after["commander_receipts"], len(backend.calls)),
                         ("paused", [request_id], {}, 1))
        self.assertEqual(plan_path.read_bytes(), prewritten)

    def test_changed_candidate_blocks_replay_and_does_not_void_saved_approval(self):
        engine, backend, pending, request_id = self.prepare()
        receipt = pending["commander_receipts"][DECIDE_KEY]
        ledger = engine.directory / "state.json"
        path = engine.worktree / "hello.py"
        returned = Path(receipt["artifact"]).read_bytes()

        def candidate_stop(*options):
            notice = refused_by_cli(self, backend, ["resume", pending["id"], "--no-dispatch", *options],
                                   ("workspace_mismatch", "candidate_changed"), 1)
            self.assertEqual(notice["source"]["dispatch_id"], receipt["dispatch_id"])
            state = read_json(ledger)
            self.assertEqual((state["commander_receipts"][DECIDE_KEY], state["plan_history"], len(backend.calls)),
                             (receipt, [], 1))
            self.assertEqual(Path(receipt["artifact"]).read_bytes(), returned)
            self.assertFalse((engine.directory / "plans" / "revision-0.json").exists())
            return state

        path.write_bytes(b"# changed by owner\n")
        candidate_stop()
        path.unlink()
        resumed = self.engine(backend).resume(pending["id"], no_dispatch=True)
        self.assertEqual(resumed["stop"]["source"]["request_id"], request_id)
        path.write_bytes(b"# changed by owner\n")
        self.assertEqual(candidate_stop("--approve-plan", request_id)["plan_approvals"], [request_id])
        path.unlink()
        resumed = self.engine(backend).resume(pending["id"], no_dispatch=True)
        self.assertEqual((resumed["status"], resumed["plan_approvals"], len(backend.calls)),
                         ("paused", [request_id], 1))

    def test_unpaused_model_plan_publishes_without_approval(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        run = engine.start("Implement greet")
        self.assertEqual((run["status"], run["plan_approvals"], run["commander_receipts"]),
                         ("completed", [], {}))
        self.assertEqual(len(run["plan_history"]), 1)
        refused_by_cli(self, backend, ["resume", run["id"], "--approve-plan", "proposal_" + "0" * 64],
                       ("invalid_input", "plan_not_awaiting"), 2)

    def test_approved_original_waits_for_capacity_after_new_worker_grants(self):
        from harness.config import Config
        from test_harness import write_project_config
        from test_review_context_bounds import FIXED_PART_OVERFLOW_CONTEXT_CHARS

        project = write_project_config(self.repo)
        self.config = Config.load(ROOT / "harness.toml", project)
        self.config.data["runtime"]["context_chars"] = FIXED_PART_OVERFLOW_CONTEXT_CHARS
        engine, backend, pending, request_id = self.prepare()
        crash, fired = crash_after_save(engine, lambda run: bool(run["plan_approvals"]))
        with crash, self.assertRaises(KeyboardInterrupt):
            engine.resume(pending["id"], approve_plan=request_id, no_dispatch=True)
        self.assertTrue(fired["fired"])

        write_project_config(self.repo, worker_commands=[
            {"cwd": ".", "argv": ["true", str(index), "x" * 400]} for index in range(100)
        ])
        self.config = Config.load(ROOT / "harness.toml", project)
        self.config.data["runtime"]["context_chars"] = FIXED_PART_OVERFLOW_CONTEXT_CHARS
        with self.assertRaises(HarnessError):
            self.engine(backend).resume(pending["id"], no_dispatch=True)
        ledger = engine.directory / "state.json"
        held = read_json(ledger)
        self.assertEqual((held["stop"]["kind"], held["stop"]["reason"], held["stop"]["source"]["request_id"]),
                         ("budget", "proposal_capacity", request_id))
        self.assertEqual((held["plan_history"], held["plan_approvals"], len(backend.calls)), ([], [request_id], 1))
        needed = held["stop"]["data"]["limit_value"]
        resumed = self.engine(backend).resume(pending["id"], limit=[f"context_chars={needed}"], no_dispatch=True)
        self.assertEqual((resumed["status"], resumed["commander_receipts"], resumed["plan_approvals"], len(backend.calls)),
                         ("paused", {}, [request_id], 1))

    def test_shape_and_published_authority_fail_before_writes(self):
        for supplied in (False, True):
            with self.subTest(supplied=supplied):
                engine, backend, pending, request_id = self.prepare(supplied=supplied)
                after = self.engine(backend).resume(pending["id"], approve_plan=request_id, no_dispatch=True)
                ledger = engine.directory / "state.json"
                for bad in (None, [request_id, request_id], ["plan_bad"], []):
                    state = {**after, "plan_approvals": bad}
                    write_json(ledger, state)
                    before = ledger.read_bytes()
                    with self.assertRaises(HarnessError) as caught:
                        self.engine(backend).resume(pending["id"], no_dispatch=True)
                    reason = "load_integrity" if bad != [] else "runtime_integrity"
                    self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]),
                                     ("evidence", reason))
                    self.assertEqual(ledger.read_bytes(), before)
