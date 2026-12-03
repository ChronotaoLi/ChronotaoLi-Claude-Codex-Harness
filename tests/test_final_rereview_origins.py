"""Whole-run rereview shares one verification binding and one cleanup target."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from unittest.mock import patch

from harness import cli, git, observe, stops
from harness.cleanup import cleanup_run
from harness.cli import status_summary
from harness.finalization import FinalAcceptance
from harness.util import HarnessError, read_json, write_json

import test_harness as fixtures
from test_final_attempt_switch import KEY, before_judgment
from test_review_batches import interrupt_at_event, plan, touch
from test_review_conflicts import extra_field, qualified_rejection, scripted
from test_rework import two_tasks
from test_runtime_changes import finding, set_review


class FinalRereviewOriginsTests(fixtures.RepoCase):
    def assert_stop(self, action, kind, reason):
        with self.assertRaises(HarnessError) as caught:
            action()
        stop = stops.of(caught.exception)
        self.assertEqual((stop["kind"], stop["reason"]), (kind, reason))
        return stop

    def waive_last(self, engine, run_id):
        source = engine.run["final_history"][-1]["review_source"]["dispatch_id"]
        registration = engine.waive(run_id, {"scope": "final", "reason": "Owner accepts the identified issue",
                                             "findings": [{"review_dispatch_id": source, "finding_index": 0}]})
        self.assertTrue(registration["rereview_expected"])
        return registration["waiver"]["id"]

    def public_summary(self, run_id):
        output = StringIO()
        with redirect_stdout(output), redirect_stderr(StringIO()):
            self.assertEqual(cli.main(["--repo", str(self.repo), "status", run_id]), 0)
        summary = json.loads(output.getvalue())
        observed = observe.run_detail(self.repo / ".harness", run_id)
        self.assertIsNone(observed["summary_error"])
        self.assertEqual(observed["summary"]["rework"], summary["rework"])
        self.assertEqual(observed["summary"].get("result"), summary.get("result"))
        return summary

    def test_public_rework_attributes_dispatch_damage_after_a_real_final_rereview(self):
        self.config.data["runtime"].update(max_attempts=1, max_final_rejections=1)
        backend = scripted(task=[qualified_rejection("task-veto")],
                           final=[qualified_rejection("final-veto")], worker=touch)
        engine = self.engine(backend)
        self.assert_stop(lambda: engine.start("Implement greet", two_tasks()), "budget", "task_attempts")
        run_id = engine.run["id"]
        task_source = engine.run["review_history"]["greet"][-1]["dispatch_id"]
        registration = engine.waive(run_id, {"scope": "greet", "reason": "Owner accepts the task finding",
                                             "findings": [{"review_dispatch_id": task_source, "finding_index": 0}]})
        engine.withdraw_waiver(run_id, registration["waiver"]["id"])
        self.assert_stop(lambda: engine.resume(run_id, limit=("task_attempts.greet=2",)),
                         "budget", "final_rejections")
        final_waiver = self.waive_last(engine, run_id)
        paused = engine.resume(run_id, no_dispatch=True)
        self.assertEqual(paused["status"], "paused")
        self.assertIn("rereview", paused["final_history"][-1])
        ledger = engine.directory / "state.json"
        raw = ledger.read_bytes()
        damaged = deepcopy(paused)
        damaged["dispatches"][0]["id"] = None
        write_json(ledger, damaged)
        damaged_bytes, calls = ledger.read_bytes(), list(backend.calls)
        self.assert_stop(lambda: self.engine(backend).resume(run_id), "evidence", "load_integrity")
        self.assertEqual(ledger.read_bytes(), damaged_bytes)
        self.assertEqual(backend.calls, calls)
        ledger.write_bytes(raw)
        completed = engine.resume(run_id)
        source = completed["final_history"][-1]["rereview"]["review_dispatch_id"]
        worker = next(index for index, row in enumerate(completed["dispatches"]) if row["role"] == "worker")
        task = completed["dispatches"][worker]["task_id"]
        final = next(index for index, row in enumerate(completed["dispatches"]) if row["id"] == source)
        other = next(index for index, row in enumerate(completed["dispatches"])
                     if row["role"] == "worker" and row["task_id"] == "polish")

        healthy = self.public_summary(run_id)
        baseline = healthy["rework"]
        self.assertEqual(healthy["result"], completed["result"])
        self.assertNotIn("unavailable", baseline["final"])
        self.assertEqual(baseline["final"]["attempts"][-1]["rereview_of"], 1)
        calls = list(backend.calls)
        worktree = Path(completed["worktree"])
        evidence = {path: path.read_bytes() for path in engine.directory.rglob("*")
                    if path.is_file() and path != ledger}
        def dispatch_change(index, **fields):
            return lambda run: run["dispatches"][index].update(fields)

        def waiver_change(index, **fields):
            return lambda run: run["finding_waivers"][index].update(fields)

        for name, unavailable, result_visible, mutate in (
            ("worker id null", {task}, True, dispatch_change(worker, id=None)),
            ("worker id missing", {task}, True, lambda run: run["dispatches"][worker].pop("id")),
            ("worker waiver binding", {task}, False, dispatch_change(worker, finding_waivers=[None])),
            ("premature final waiver binding on worker", {task, "final"}, False,
             dispatch_change(worker, finding_waivers=[final_waiver])),
            ("task withdrawal artifact digest", {task}, False, waiver_change(1, artifact_digest="bad")),
            ("task withdrawal dispatch count", {task, "final"}, False, waiver_change(1, dispatch_count=None)),
            ("ambiguous withdrawal and registration", {task, "final"}, False, waiver_change(1, scope="final")),
            ("final source id null", {"final"}, False, dispatch_change(final, id=None)),
            ("final waiver binding", {"final"}, False, dispatch_change(final, finding_waivers=[None])),
            ("duplicate final source id", {task, "final"}, False, dispatch_change(worker, id=source)),
            ("duplicate task ids", {task, "polish"}, True,
             dispatch_change(other, id=completed["dispatches"][worker]["id"])),
            ("duplicate task waiver source id", {task}, False, dispatch_change(worker, id=task_source)),
            ("changed final source scope", {"final"}, False, dispatch_change(final, task_id=task)),
            ("unknown dispatch scope", {task, "final"}, False, dispatch_change(worker, task_id=None, id=None)),
            ("unknown waiver scope", {"all"}, False, waiver_change(1, withdraws="unknown")),
        ):
            with self.subTest(name=name):
                damaged = deepcopy(completed)
                mutate(damaged)
                write_json(ledger, damaged)
                raw = ledger.read_bytes()
                summary = self.public_summary(run_id)
                view = summary["rework"]
                self.assertEqual(summary.get("result"), completed["result"] if result_visible else None)
                if "all" in unavailable:
                    self.assertEqual(view["tasks"], {})
                    self.assertIsNone(view["final"])
                    self.assertIn("unavailable", view)
                else:
                    before = {**baseline["tasks"], "final": baseline["final"]}
                    after = {**view["tasks"], "final": view["final"]}
                    self.assertEqual(set(after), set(before))
                    for scope, original in before.items():
                        with self.subTest(scope=scope):
                            if scope in unavailable:
                                self.assertEqual(set(after[scope]), {"unavailable"})
                            else:
                                self.assertEqual(after[scope], original)
                self.assert_stop(lambda: self.engine(backend).resume(run_id), "evidence", "load_integrity")
                with self.assertRaises(HarnessError):
                    cleanup_run(self.repo, run_id, remove=True, remove_ignored=True)
                self.assertTrue(worktree.is_dir())
                self.assertEqual(backend.calls, calls)
                self.assertEqual(ledger.read_bytes(), raw)
                self.assertEqual({path: path.read_bytes() for path in engine.directory.rglob("*")
                                  if path.is_file() and path != ledger}, evidence)

    def test_exact_terminal_waiver_retry_uses_frozen_basis_after_confirmed_cleanup(self):
        self.config.data["runtime"]["max_final_rejections"] = 1

        def baseline_rejection(result, packet):
            set_review(result, [finding(id="first", basis={"kind": "baseline", "ref": "test_hello.py",
                                                            "quote": "from hello import greet"})])

        backend = scripted(final=[baseline_rejection])
        engine = self.engine(backend)
        self.assert_stop(lambda: engine.start("Implement greet", plan()), "budget", "final_rejections")
        run_id = engine.run["id"]
        source = engine.run["final_history"][0]["review_source"]
        value = {"scope": "final", "reason": "Owner accepts the identified baseline issue",
                 "findings": [{"review_dispatch_id": source["dispatch_id"], "finding_index": 0}]}
        engine.waive(run_id, value)
        self.assertEqual(engine.resume(run_id)["status"], "completed")
        before_cleanup = engine.waive(run_id, value)
        self.assertFalse(before_cleanup["changed"])
        worktree = engine.worktree
        moved = worktree.with_name(worktree.name + "-temporarily-missing")
        worktree.rename(moved)
        try:
            self.assert_stop(lambda: engine.waive(run_id, value), "workspace_mismatch", "binding_changed")
        finally:
            moved.rename(worktree)

        removed = cleanup_run(self.repo, run_id, remove=True, remove_ignored=True)
        self.assertEqual(removed["worktree"]["status"], "removed")
        self.assertFalse(worktree.exists())
        # The basis comes from the frozen commit, even after the live source has changed.
        (self.repo / "test_hello.py").write_text("# changed after removal\n")
        state_files = [path for path in engine.directory.rglob("*") if path.is_file()]
        before = {path: path.read_bytes() for path in state_files}
        calls = list(backend.calls)
        self.assertEqual(self.engine(backend).waive(run_id, value), before_cleanup)
        self.assertEqual(self.assert_stop(lambda: engine.waive(run_id, {**value, "reason": "Another reason"}),
                                          "invalid_input", "run_state")["data"]["stage"], "terminal")

        receipt = engine.directory / "worktree-cleanup.json"
        write_json(receipt, {**read_json(receipt), "status": "pending"})
        try:
            self.assert_stop(lambda: engine.waive(run_id, value), "workspace_mismatch", "binding_changed")
        finally:
            receipt.write_bytes(before[receipt])

        original = Path(source["artifact"])
        retained = original.with_name("temporarily-unavailable.json")
        original.rename(retained)
        try:
            self.assert_stop(lambda: engine.waive(run_id, value), "evidence", "load_integrity")
        finally:
            retained.rename(original)
        base = engine.run["base_commit"]
        loose_commit = self.repo / ".git" / "objects" / base[:2] / base[2:]
        retained_commit = loose_commit.with_name("temporarily-unavailable")
        loose_commit.rename(retained_commit)
        try:
            self.assert_stop(lambda: engine.waive(run_id, value), "evidence", "runtime_integrity")
        finally:
            retained_commit.rename(loose_commit)
        self.assertEqual({path: path.read_bytes() for path in engine.directory.rglob("*") if path.is_file()}, before)
        self.assertEqual(backend.calls, calls)

    def test_two_rereviews_keep_immediate_sources_and_cleanup_reclaims_once(self):
        self.config.data["runtime"]["max_final_rejections"] = 1
        self.config.data["verification"]["fresh_checkout"] = True
        def baseline_rejection(result, packet):
            set_review(result, [finding(id="first", basis={"kind": "baseline", "ref": "test_hello.py",
                                                            "quote": "from hello import greet"})])

        backend = scripted(final=[baseline_rejection, qualified_rejection("second")])
        engine = self.engine(backend)
        reclaimed = []
        git_process = git.git_process

        def record_removal(repo, *args, **kwargs):
            if args[:2] == ("worktree", "remove"):
                reclaimed.append(args[2])
            return git_process(repo, *args, **kwargs)

        # Leave the original checkout registered so this run exercises explicit removal.
        with patch.object(FinalAcceptance, "reclaim_verified_checkout"):
            self.assert_stop(lambda: engine.start("Implement greet", plan()), "budget", "final_rejections")
            run_id = engine.run["id"]
            first_waiver = self.waive_last(engine, run_id)
            self.assertEqual(engine.resume(run_id, no_dispatch=True)["status"], "paused")
            prepared = engine.run["final_history"][-1]
            self.assertFalse(Path(prepared["artifact"]).parent.exists())
            self.assert_stop(lambda: engine.resume(run_id, reverify=True), "budget", "final_rejections")
            second_waiver = self.waive_last(engine, run_id)
            result = engine.resume(run_id)
        self.assertEqual(result["status"], "completed")
        original, first, second = result["final_history"]
        self.assertEqual([row["status"] for row in (original, first, second)], ["rejected", "rejected", "approved"])
        for prior, current in ((original, first), (first, second)):
            self.assertEqual(current["rereview"]["review_dispatch_id"], prior["review_source"]["dispatch_id"])
            self.assertEqual(current["rereview"]["attempt"], prior["attempt"])
            self.assertEqual(current["verification_rounds"], [])
            for key in ("head", "tree", "snapshot_digest", "accepted_tasks", "snapshot_artifact", "verification", "diff_artifact"):
                self.assertEqual(current[key], original[key])
        self.assertEqual(result["result"]["attempts"], [3])
        self.assertEqual(result["result"]["finding_waivers"], [first_waiver, second_waiver])
        summary = status_summary(result)
        self.assertEqual(summary["result"], result["result"])
        self.assertEqual(summary["budgets"]["final_rejections"],
                         {"used": 2, "initial": 1, "added": 0, "limit": 1, "remaining": 0})
        self.assertEqual(summary["rework"]["final"]["final_rejections"],
                         {"used": 2, "limit": 1, "remaining": 0})
        rework_attempts = summary["rework"]["final"]["attempts"]
        self.assertEqual([(row["rereview_of"], row["waived"], row["open_after"]) for row in rework_attempts],
                         [(None, 0, 1), (1, 1, 1), (2, 2, 0)])
        self.assertEqual([call["kind"] for call in backend.calls], ["implement", "review", "final_review", "final_review", "final_review"])
        verification = [entry for entry in result["dispatches"]
                        if entry["role"] == "verification" and entry["task_id"] == "final"]
        self.assertEqual(len(verification), len(self.config.data["verification"]["commands"]))
        checkout, = result["verification_checkouts"]
        state_path = engine.directory / "state.json"
        for field in ("source", "verification"):
            with self.subTest(field=field):
                damaged = deepcopy(result)
                last = damaged["final_history"][-1]
                if field == "source":
                    last["rereview"].update(attempt=1, review_dispatch_id=original["review_source"]["dispatch_id"])
                else:
                    last["verification"] = str(Path(last["artifact"]).with_name("results.json"))
                write_json(state_path, damaged)
                summary = status_summary(damaged)
                self.assertNotIn("result", summary)
                self.assertIn("unavailable", summary["rework"]["final"])
                self.assert_stop(lambda: self.engine(backend).resume(run_id), "evidence", "load_integrity")
                with self.assertRaises(HarnessError) as error:
                    cleanup_run(self.repo, run_id, remove=True)
                self.assertEqual(stops.of(error.exception)["kind"], "evidence")
                self.assertTrue(Path(checkout["worktree"]).exists())
        write_json(state_path, result)

        with patch("harness.cleanup.git.git_process", side_effect=record_removal):
            for _ in range(2):
                cleanup = cleanup_run(self.repo, run_id, remove=True)
                removed, = cleanup["checkouts"]
                self.assertEqual(removed["status"], "removed")
        self.assertEqual(reclaimed.count(checkout["worktree"]), 1)
        self.assertEqual(read_json(state_path)["final_history"], result["final_history"])
        self.assertTrue(all(Path(original[key]).is_file() for key in ("snapshot_artifact", "verification", "diff_artifact")))

    def test_rereview_reclaims_the_original_verified_checkout_before_dispatch(self):
        self.config.data["runtime"]["max_final_rejections"] = 1
        self.config.data["verification"]["fresh_checkout"] = True
        removals = []
        git_process = git.git_process

        def record_removal(repo, *args, **kwargs):
            if args[:2] == ("worktree", "remove"):
                removals.append(args[2])
            return git_process(repo, *args, **kwargs)

        def confirm_original_reclaimed(result, packet):
            self.assertEqual(removals, [checkout["worktree"]])
            self.assertFalse(Path(checkout["worktree"]).exists())
            self.assertEqual(packet["verification"][0]["checkout_artifact"], str(checkout_artifact))

        backend = scripted(final=[qualified_rejection("first"), confirm_original_reclaimed])
        engine = self.engine(backend)
        with patch.object(FinalAcceptance, "reclaim_verified_checkout"):
            self.assert_stop(lambda: engine.start("Implement greet", plan()), "budget", "final_rejections")
        run_id = engine.run["id"]
        [checkout] = engine.run["verification_checkouts"]
        [checkout_artifact] = engine.directory.glob("verification/final/*/verification-*/checkout.json")
        self.assertTrue(Path(checkout["worktree"]).exists())
        self.waive_last(engine, run_id)

        with patch.object(git, "git_process", side_effect=record_removal):
            completed = engine.resume(run_id)
            self.assertEqual(completed["status"], "completed")
            [cleaned] = cleanup_run(self.repo, run_id, remove=True)["checkouts"]
            self.assertEqual(cleaned["status"], "removed")
            self.assertEqual(removals.count(checkout["worktree"]), 1)
        self.assertEqual(read_json(checkout_artifact.with_name("cleanup.json"))["by"], "runtime")

    def test_total_budget_preserves_preparation_and_uninvoked_entry_remains_cancellable(self):
        self.config.data["runtime"].update(max_final_rejections=1, max_agent_dispatches=3)
        backend = scripted(final=[qualified_rejection("first")])
        engine = self.engine(backend)
        self.assert_stop(lambda: engine.start("Implement greet", plan()), "budget", "final_rejections")
        run_id = engine.run["id"]
        waiver = self.waive_last(engine, run_id)
        self.assert_stop(lambda: engine.resume(run_id), "budget", "agent_dispatches")
        prepared = engine.run["final_history"][-1]
        self.assertEqual((prepared["attempt"], engine.run["agent_dispatches"]), (2, 3))

        with interrupt_at_event(engine, "dispatch_prepared"), self.assertRaises(KeyboardInterrupt):
            engine.resume(run_id, limit=("max_agent_dispatches=4",))
        self.assertEqual(engine.run["final_history"][-1], prepared)
        self.assertFalse(engine.run["dispatches"][-1]["invoked"])
        self.assertTrue(engine.withdraw_waiver(run_id, waiver)["cancelled_rereview"])
        self.assertEqual(len(engine.run["final_history"]), 1)

        replacement = self.waive_last(engine, run_id)
        completed = engine.resume(run_id)
        self.assertEqual(completed["result"]["finding_waivers"], [replacement])
        self.assertEqual([call["kind"] for call in backend.calls].count("final_review"), 2)

    def test_committed_invalid_redo_keeps_preparation(self):
        self.config.data["runtime"]["max_final_rejections"] = 1
        backend = scripted(final=[qualified_rejection("first"), extra_field, extra_field])
        engine = self.engine(backend)
        self.assert_stop(lambda: engine.start("Implement greet", plan()), "budget", "final_rejections")
        run_id = engine.run["id"]
        waiver = self.waive_last(engine, run_id)
        self.assert_stop(lambda: engine.resume(run_id), "invalid_output", "redo_exhausted")
        self.assertFalse(engine.run["review_receipts"])
        prepared = engine.run["final_history"][-1]
        self.assertEqual(prepared["status"], "running")
        first, second = engine.run["dispatches"][-2:]
        self.assertTrue(first["invoked"] and second["invoked"])
        refusal = self.assert_stop(lambda: engine.withdraw_waiver(run_id, waiver), "invalid_input", "waiver_bound")
        self.assertEqual(refusal["source"]["dispatch_id"], first["id"])
        self.assert_stop(lambda: engine.waive(run_id, {
            "scope": "final", "reason": "A distinct registration",
            "findings": [{"review_dispatch_id": engine.run["final_history"][0]["review_source"]["dispatch_id"],
                          "finding_index": 0}],
        }), "invalid_input", "run_state")
        completed = engine.resume(run_id)
        approved = completed["final_history"][-1]
        self.assertEqual((approved["attempt"], approved["rereview"]), (prepared["attempt"], prepared["rereview"]))
        self.assertEqual(completed["result"]["finding_waivers"], [waiver])

    def test_returned_rereview_replays_its_committed_dispatch(self):
        self.config.data["runtime"]["max_final_rejections"] = 1
        backend = scripted(final=[qualified_rejection("first")])
        engine = self.engine(backend)
        self.assert_stop(lambda: engine.start("Implement greet", plan()), "budget", "final_rejections")
        run_id = engine.run["id"]
        self.waive_last(engine, run_id)
        with before_judgment(backend, 2), self.assertRaises(KeyboardInterrupt):
            engine.resume(run_id)
        held = read_json(engine.directory / "state.json")
        receipt = held["review_receipts"][KEY]
        prepared = held["final_history"][-1]["rereview"]
        calls = list(backend.calls)
        ledger = engine.directory / "state.json"
        original = ledger.read_bytes()
        baseline = self.public_summary(run_id)["rework"]
        damages = (None, [], {key: value for key, value in receipt.items() if key != "dispatch_id"})
        for damaged_receipt in damages:
            with self.subTest(receipt_type=type(damaged_receipt).__name__):
                damaged = deepcopy(held)
                damaged["review_receipts"][KEY] = damaged_receipt
                write_json(ledger, damaged)
                raw = ledger.read_bytes()
                projection = self.public_summary(run_id)["rework"]
                self.assertEqual(set(projection["final"]), {"unavailable"})
                self.assertEqual(projection["tasks"], baseline["tasks"])
                self.assert_stop(lambda: self.engine(backend).resume(run_id), "evidence", "load_integrity")
                self.assertEqual(ledger.read_bytes(), raw)
                self.assertEqual(backend.calls, calls)
        ledger.write_bytes(original)
        completed = self.engine(backend).resume(run_id)
        last = completed["final_history"][-1]
        self.assertEqual(last["review_source"]["dispatch_id"], receipt["dispatch_id"])
        self.assertEqual(last["rereview"], prepared)
        self.assertEqual(backend.calls, calls)
        self.assertEqual(completed["status"], "completed")
