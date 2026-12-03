import contextlib
import io
import json
from pathlib import Path

from harness import cli, observe
from harness.util import read_json
from test_harness import ROOT, RepoCase, approve_first_plan, crash_after_save
from test_runtime_changes import ScriptedBackend


class PendingPlanObservationTests(RepoCase):
    def status(self, run_id, *, full=False):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
            args = ["--repo", str(self.repo), "status", run_id]
            self.assertEqual(cli.main([*args, "--full"] if full else args), 0)
        return json.loads(stdout.getvalue())

    def watch(self, run_id):
        from harness.watch_cli import watch_run
        stdout = io.StringIO()
        self.assertEqual(watch_run(self.repo / ".harness", run_id, stdout=stdout), 0)
        return json.loads(stdout.getvalue())

    def detail(self, run_id):
        return observe.observing(self.repo / ".harness", lambda observer: observer.run_detail(run_id))

    def test_model_pending_plan_from_original_then_removed_at_publication(self):
        engine = self.engine(ScriptedBackend())
        run = engine.start("Implement greet", pause_after_plan=True, scope=["hello.py"])
        run_id = run["id"]
        self.assertEqual(run["status"], "awaiting_approval")
        ledger = self.status(run_id, full=True)
        self.assertEqual((ledger["tasks"], ledger["original_tasks"], ledger["plan_history"]), ([], [], []))
        self.assertNotIn("pending_plan", ledger)
        source = ledger["stop"]["source"]
        original = read_json(Path(source["artifact"]))
        summary = self.status(run_id)
        self.assertEqual(summary["pending_plan"], {
            **source, "kind": "model", "approved": False,
            "reason": original["reason"], "tasks": original["new_tasks"],
        })
        self.assertEqual(summary["scope_summary"]["tasks"][0]["groups"],
                         {".": [{"pattern": "hello.py", "in_scope": True}]})
        for view in (self.watch(run_id), self.detail(run_id)["summary"]):
            self.assertEqual(view["pending_plan"], summary["pending_plan"])
            self.assertEqual(view["scope_summary"], summary["scope_summary"])
        approve_first_plan(engine, run_id, no_dispatch=True)
        summary = self.status(run_id)
        self.assertNotIn("pending_plan", summary)
        self.assertNotIn("scope_summary", summary)

    def test_supplied_pending_plan_uses_ledger_and_saved_approval(self):
        engine = self.engine(ScriptedBackend())
        tasks = read_json(ROOT / "examples" / "plan.json")["tasks"]
        run = engine.start("Implement greet", {"tasks": tasks}, pause_after_plan=True)
        run_id = run["id"]
        ledger = self.status(run_id, full=True)
        request_id = ledger["stop"]["source"]["request_id"]
        self.assertTrue(request_id.startswith("plan_"))
        summary = self.status(run_id)
        self.assertEqual(summary["pending_plan"], {
            "kind": "supplied", "request_id": request_id, "reason": "Initial plan", "approved": False,
            "tasks": ledger["original_tasks"],
        })
        self.assertFalse(summary["scope_summary"]["declared"])
        # A saved approval can be observed before its subsequent publication.
        resumed = self.engine(ScriptedBackend())
        crash, fired = crash_after_save(resumed, lambda ledger: request_id in ledger["plan_approvals"])
        with crash, self.assertRaises(KeyboardInterrupt):
            resumed.resume(run_id, approve_plan=request_id, no_dispatch=True)
        self.assertTrue(fired["fired"])
        self.assertTrue(self.status(run_id)["pending_plan"]["approved"])
        self.engine(ScriptedBackend()).resume(run_id, no_dispatch=True)
        self.assertNotIn("pending_plan", self.status(run_id))

    def test_unreadable_or_changed_model_original_does_not_hide_other_state(self):
        engine = self.engine(ScriptedBackend())
        run = engine.start("Implement greet", pause_after_plan=True)
        run_id = run["id"]
        original = Path(run["stop"]["source"]["artifact"])
        original.write_bytes(original.read_bytes() + b"\n")
        for damage in ("digest", "missing"):
            if damage == "missing":
                original.unlink()
            summary = self.status(run_id)
            self.assertEqual(set(summary["pending_plan"]), {"error"})
            self.assertNotIn("scope_summary", summary)
            self.assertEqual(summary["status"], "awaiting_approval")
            self.assertIn("budgets", summary)
            detail = self.detail(run_id)
            self.assertIsNone(detail["summary_error"])
            self.assertTrue({"pending_plan", "scope_summary"}.issubset(detail["unavailable"]))
            snapshot = self.watch(run_id)
            self.assertEqual(snapshot["pending_plan"], summary["pending_plan"])
            self.assertNotIn("scope_summary", snapshot)
