"""Recovery and observation share ledger shape checks without opening evidence."""
import copy
from pathlib import Path
import shutil
from unittest.mock import patch

from harness import ledger_shapes, observe, stops
from harness.cli import status_summary
from harness.util import HarnessError, write_json
from test_harness import RepoCase, crash_after_save
import test_rework as fixture


def worker(run, tid):
    return next(entry for entry in run["dispatches"]
                if entry["role"] == "worker" and entry["task_id"] == tid and entry["invoked"])


def commander(run):
    return next(entry for entry in run["dispatches"] if entry["task_id"] == "run")


def rework_items(view):
    return {**view["tasks"], "final": view["final"]}


class LedgerShapeTests(RepoCase):
    def test_scoped_damage_reaches_status_watch_dashboard_and_refuses_resume_before_writes(self):
        engine, saved = fixture.stopped_run(self)
        before = status_summary(saved)["rework"]
        ledger = engine.directory / "state.json"
        other_files = {path: path.read_bytes() for path in engine.directory.rglob("*")
                       if path.is_file() and path != ledger}
        cases = (
            ("task review core", "greet", "review_history.greet",
             lambda run: run["review_history"]["greet"][0]["review"].update(findings={})),
            ("task disposition structure", "greet", "finding_dispositions",
             lambda run: run["review_history"]["greet"][0]["review"].update(
                 finding_dispositions={"key": {"status": "resolved", "evidence": [True]}})),
            ("candidate size", "greet", "candidate_size",
             lambda run: run["review_history"]["greet"][0]["candidate_size"].update(diff_bytes=True)),
            ("final review", "final", "final_history",
             lambda run: run["final_history"][0]["review"].update(
                 finding_dispositions={"key": {"status": "waived", "evidence": []}})),
            ("dispatch role", "greet", ".role", lambda run: worker(run, "greet").update(role=[])),
            ("dispatch status", "greet", ".status", lambda run: worker(run, "greet").update(status={})),
            ("dispatch invoked", "greet", ".invoked", lambda run: worker(run, "greet").update(invoked=1)),
            ("worker call limit", "greet", ".call_limits",
             lambda run: worker(run, "greet")["call_limits"].update(verify_timeout_seconds=True)),
            ("final call limit", "final", ".call_limits",
             lambda run: next(entry for entry in run["dispatches"]
                              if entry["task_id"] == "final" and entry["role"] == "reviewer").pop("call_limits")),
            ("Codex call turns", None, ".call_limits",
             lambda run: commander(run)["call_limits"].update(claude_max_turns=1)),
            ("dispatch id", "greet", ".id", lambda run: worker(run, "greet").update(id=None)),
            ("directive source", "greet", ".directive_source",
             lambda run: worker(run, "greet").update(
                 directive_source={"dispatch_id": commander(run)["id"], "action": "implement", "reason": "later"})),
            ("exemption", "greet", ".attempt_exemption",
             lambda run: worker(run, "greet").update(attempt_exemption={"blocker_kind": "operator"})),
            ("strict count", "greet", "attempts.greet", lambda run: run["attempts"].update(greet=True)),
            ("missing count", "greet", "attempts.greet", lambda run: run["attempts"].pop("greet")),
            ("receipt number", "greet", ".worker_receipt.attempt",
             lambda run: worker(run, "greet")["worker_receipt"].update(attempt=1.0)),
            ("unowned worker", "greet", ".task_id", lambda run: worker(run, "greet").update(task_id=[])),
            ("duplicate worker", "greet", ".id",
             lambda run: run["dispatches"].append(copy.deepcopy(worker(run, "greet")))),
            ("run-level dispatch", None, ".status", lambda run: commander(run).update(status="unknown")),
            ("limits", None, "runtime.max_attempts", lambda run: run["config_snapshot"]["runtime"].update(max_attempts=True)),
            ("attempt container", None, "attempts", lambda run: run.update(attempts=[])),
            ("dispatch container", None, "dispatches", lambda run: run.update(dispatches=None)),
        )
        for label, scope, field, mutate in cases:
            with self.subTest(label=label):
                damaged = copy.deepcopy(saved)
                mutate(damaged)
                write_json(ledger, damaged)
                raw = ledger.read_bytes()
                summary = status_summary(damaged)["rework"]
                if scope is None:
                    self.assertEqual(summary, {"source": "ledger", "tasks": {}, "final": None,
                                               "unavailable": summary["unavailable"]})
                else:
                    items = rework_items(summary)
                    self.assertEqual(set(items.pop(scope)), {"unavailable"})
                    old = rework_items(before)
                    old.pop(scope)
                    self.assertEqual(items, old)
                observed = observe.run_detail(self.repo / ".harness", saved["id"])
                self.assertIsNone(observed["summary_error"])
                self.assertEqual(observed["summary"]["rework"], summary)
                watched = fixture.first_snapshot(self, engine, damaged)
                if scope is None:
                    self.assertEqual(watched, {"unavailable": summary["unavailable"]})
                elif scope == "final":
                    self.assertEqual(watched["final"], summary["final"])
                else:
                    self.assertEqual(watched["tasks"][scope], summary["tasks"][scope])
                with self.assertRaises(HarnessError) as rejected:
                    self.engine().resume(saved["id"])
                result = stops.of(rejected.exception)
                self.assertEqual((result["kind"], result["reason"]), ("evidence", "load_integrity"))
                self.assertIn(field, str(rejected.exception))
                self.assertEqual(ledger.read_bytes(), raw)
                self.assertEqual({path: path.read_bytes() for path in engine.directory.rglob("*")
                                  if path.is_file() and path != ledger}, other_files)

    def test_unowned_damage_is_refused_even_when_no_visible_record_uses_it(self):
        engine, saved = fixture.stopped_run(self)
        summary = status_summary(saved)["rework"]
        for orphan in (None, {"id": "unknown", "role": "verification", "task_id": "absent", "status": "completed"}):
            with self.subTest(orphan=orphan):
                damaged = {**saved, "dispatches": [*saved["dispatches"], orphan]}
                self.assertEqual(set(ledger_shapes.by_scope(damaged)), {ledger_shapes.UNOWNED})
                self.assertEqual(status_summary(damaged)["rework"], summary)
                ledger = engine.directory / "state.json"
                write_json(ledger, damaged)
                raw = ledger.read_bytes()
                with self.assertRaises(HarnessError) as rejected:
                    self.engine().resume(saved["id"])
                self.assertEqual(stops.of(rejected.exception)["reason"], "load_integrity")
                self.assertEqual(ledger.read_bytes(), raw)

    def test_missing_in_flight_worker_keeps_other_unaccepted_task_readable(self):
        _, run, _ = fixture.revised_to_shine(self)
        before = status_summary(run)["rework"]
        worker(run, "shine")["task_id"] = []
        after = status_summary(run)["rework"]
        self.assertEqual(set(after["tasks"]["shine"]), {"unavailable"})
        self.assertEqual(after["tasks"]["polish"], before["tasks"]["polish"])
        self.assertEqual(after["tasks"]["greet"], before["tasks"]["greet"])

    def test_status_still_projects_a_saved_run_after_its_worktree_disappears(self):
        engine, saved = fixture.stopped_run(self)
        before = status_summary(saved)["rework"]
        shutil.rmtree(Path(saved["worktree"]))
        with patch("harness.run_lifecycle.RunLifecycle._load_checks",
                   side_effect=AssertionError("status invoked recovery loading")):
            detail = observe.run_detail(self.repo / ".harness", saved["id"])
        self.assertEqual(detail["summary"]["rework"], before)

    def test_recovery_accepts_prepared_worker_verifying_reviewing_and_final_states(self):
        def stage(run):
            pending = run.get("pending_task") or {}
            if pending:
                return pending.get("stage")
            if run["final_history"] and run["final_history"][-1]["phase"] != "finished":
                return "final_" + run["final_history"][-1]["phase"]
            dispatch = run["dispatches"][-1] if run["dispatches"] else {}
            if dispatch.get("role") == "worker" and dispatch.get("invoked") is False:
                return "prepared"

        for name in ("prepared", "verifying", "reviewing", "final_verifying", "final_reviewing"):
            with self.subTest(stage=name):
                def change(backend, kwargs, packet, result):
                    if kwargs["role"] == "worker":
                        fixture.batches.touch(kwargs, backend)

                backend = fixture.ScriptedBackend(change)
                engine = self.engine(backend)
                window, fired = crash_after_save(engine, lambda run: stage(run) == name)
                with window, self.assertRaises(KeyboardInterrupt):
                    engine.start("Implement greet", fixture.two_tasks())
                self.assertTrue(fired["fired"])
                saved = fixture.state(engine)
                self.assertEqual(ledger_shapes.by_scope(saved), {})
                self.assertNotIn("unavailable", status_summary(saved)["rework"])
                restarted = self.engine(backend)
                self.assertEqual(restarted.resume(saved["id"])["status"], "completed")

    def test_each_check_accepts_arbitrary_json_inputs_as_data(self):
        varieties = (None, False, 0, 1.0, "text", [], [None], {}, {"wrong": []})
        for value in varieties:
            for run in (value, {"review_history": {"greet": value}, "final_history": [value],
                                "tasks": [{"id": "greet"}, value], "dispatches": [value, {"task_id": value, "role": value}],
                                "attempts": {"greet": value}, "config_snapshot": value, "pending_task": {"stage": value}}):
                with self.subTest(run=run):
                    for check in ledger_shapes.CHECKS:
                        self.assertTrue(all(isinstance(item, ledger_shapes.Damage) for item in check(run)))
