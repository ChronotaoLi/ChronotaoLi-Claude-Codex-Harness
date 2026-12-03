"""Task rereview reuses a verified candidate but requires fresh independent approval."""
from copy import deepcopy
from io import StringIO
import json
import sys
from pathlib import Path
from unittest.mock import patch

from harness import observe, stops
from harness.cli import status_summary
from harness.recovery import run_files
from harness.review_progress import frozen_request, verify_history
from harness.util import HarnessError, read_json, write_json
from harness.watch_cli import watch_run

import test_harness as fixtures
import test_review_batches as batches
from test_runtime_changes import ScriptedBackend, finding, set_review


class TaskRereviewTests(fixtures.RepoCase):
    def assert_stop(self, action, kind, reason):
        with self.assertRaises(HarnessError) as caught:
            action()
        value = stops.of(caught.exception)
        self.assertEqual((value["kind"], value["reason"]), (kind, reason))
        return value

    def waiver(self, run, index=0, *, count=1):
        original = run["review_history"]["greet"][index]
        return {"scope": "greet", "reason": "Operator permits the identified finding",
                "findings": [{"review_dispatch_id": original["dispatch_id"], "finding_index": offset}
                             for offset in range(count)]}

    def rejected(self, *, prepare=False, after=None):
        self.config.data["runtime"]["max_attempts"] = 1
        backend = batches.scripted((1,), after=after)
        engine = self.engine(backend)
        self.assert_stop(lambda: engine.start("Implement greet", batches.plan()), "budget", "task_attempts")
        ident = engine.run["id"]
        waiver = engine.waive(ident, self.waiver(engine.run))
        self.assertTrue(waiver["rereview_expected"])
        if prepare:
            self.assertEqual(engine.resume(ident, no_dispatch=True)["status"], "paused")
            self.assertIn("rereview", engine.run["pending_task"])
        return engine, backend, waiver["waiver"]["id"]

    def test_rereview_reuses_verification_with_inline_and_indexed_exact_commands(self):
        # Use real successful checks, including a short command that is left inline.
        parent = self.outside.joinpath(*(["long-python-location-" + "x" * 110] * 3))
        parent.mkdir(parents=True)
        executable = parent / "python3"
        executable.symlink_to(sys.executable)
        for indexed in (False, True):
            with self.subTest(indexed=indexed):
                script = "pass" if not indexed else "pass  # " + "x" * 4300
                self.config.data["verification"]["commands"] = [
                    {"cwd": ".", "argv": [str(executable), "-c", script]},
                    {"cwd": ".", "argv": ["python3", "-c", "pass"]},
                ]
                engine, backend, _ = self.rejected()
                run = batches.state(engine)
                review, = run["review_history"]["greet"]
                files = run_files(engine.context)
                def request():
                    return frozen_request(run, review["dispatch_id"], files=files)["input"]["packet"]

                packet = request()
                self.assertIsInstance(packet["exact_command_catalog"], dict if indexed else list)
                self.assertIn("exact_command_ref", packet["verification"][0]["command"])
                self.assertEqual(packet["verification"][1]["command"], {"cwd": ".", "argv": ["python3", "-c", "pass"]})
                self.assertEqual(engine.resume(run["id"], no_dispatch=True)["status"], "paused")
                self.assertEqual(engine.resume(run["id"])["status"], "completed")
                self.assertEqual(request(), packet)
                self.assertEqual(len(batches.calls(backend, role="worker")), 1)

    def test_rereview_refuses_verification_command_changed_after_preparation(self):
        self.config.data["verification"]["commands"] = [
            {"cwd": ".", "argv": [sys.executable, "-c", "pass  # " + "x" * 4300]},
        ]
        engine, backend, _ = self.rejected(prepare=True)
        run = batches.state(engine)
        artifact = Path(run["pending_task"]["verification"])
        evidence = read_json(artifact)
        evidence[0]["command"]["argv"][-1] = "pass"
        write_json(artifact, evidence)
        self.assert_stop(lambda: engine.resume(run["id"]), "evidence", "runtime_integrity")
        self.assertEqual(len(batches.calls(backend, kind="review")), 1)

    def test_reuses_verified_candidate_past_exhausted_work_attempts_and_keeps_old_veto(self):
        def invalid_veto(backend, kwargs, packet, result, number):
            if number == 2:
                set_review(result, [finding()], unexpected_field=True)

        engine, backend, _ = self.rejected(prepare=True, after=invalid_veto)
        run = batches.state(engine)
        ident = run["id"]
        previous = run["review_history"]["greet"][-1]
        self.assertEqual(run["pending_task"]["attempt"], 1)
        for field in ("verification", "diff_artifact", "snapshot_artifact", "snapshot_digest"):
            self.assertEqual(run["pending_task"][field], previous[field])
        self.assert_stop(lambda: engine.resume(ident), "review_conflict", "unresolved_veto")
        saved = batches.state(engine)
        new = saved["review_history"]["greet"][-1]
        self.assertNotEqual(new["dispatch_id"], previous["dispatch_id"])
        self.assertEqual(saved["attempts"], {"greet": 1})
        self.assertEqual([row for row in saved["dispatches"] if row["role"] == "verification"],
                         [row for row in run["dispatches"] if row["role"] == "verification"])
        self.assertEqual(len(batches.calls(backend, role="worker")), 1)
        self.assertEqual(len(batches.calls(backend, role="commander")), 0)
        self.assertEqual(len(batches.calls(backend, kind="review")), 3)
        self.assertEqual(saved["accepted"], {})
        conflict = saved["stop"]["source"]["request_id"]
        completed = engine.resume(ident, accept_review=conflict)
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(len(batches.calls(backend, kind="review")), 3)

    def test_withdraw_cancels_preparation_and_next_resume_checks_work_budget(self):
        engine, backend, waiver = self.rejected(prepare=True)
        ident = engine.run["id"]
        result = engine.withdraw_waiver(ident, waiver)
        self.assertTrue(result["cancelled_rereview"])
        self.assertNotIn("pending_task", batches.state(engine))
        self.assert_stop(lambda: engine.resume(ident), "budget", "task_attempts")
        self.assertEqual(len(batches.calls(backend, kind="review")), 1)

    def test_registration_cancels_old_preparation_and_resume_rederives_new_marker(self):
        self.config.data["runtime"]["max_attempts"] = 2

        def keep_old_open(backend, kwargs, packet, result, number):
            if number == 2:
                key, = result["finding_dispositions"]
                set_review(result, [finding(id="new-veto")],
                           finding_dispositions={key: {"status": "not_checked", "evidence": []}})

        backend = batches.scripted((1,), after=keep_old_open)
        engine = self.engine(backend)
        self.assert_stop(lambda: engine.start("Implement greet", batches.plan()), "budget", "task_attempts")
        saved = batches.state(engine)
        ident = saved["id"]
        self.assertTrue(engine.waive(ident, self.waiver(saved, -1))["rereview_expected"])
        with patch.object(engine.services.tasks, "start_rereview", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                engine.resume(ident)
        self.assertNotIn("pending_task", batches.state(engine))
        engine.resume(ident, no_dispatch=True)
        marker = batches.state(engine)["pending_task"]["rereview"]
        added = engine.waive(ident, self.waiver(saved, 0))
        self.assertTrue(added["cancelled_rereview"])
        self.assertTrue(added["rereview_expected"])
        self.assertNotIn("pending_task", batches.state(engine))
        engine.resume(ident, no_dispatch=True)
        prepared = batches.state(engine)["pending_task"]
        self.assertNotEqual(prepared["rereview"]["waivers_digest"], marker["waivers_digest"])
        self.assertEqual(prepared["required_findings"], [])
        self.assertEqual(len(batches.calls(backend, kind="review")), 2)
        self.assertEqual(engine.resume(ident)["status"], "completed")

    def test_interrupted_preparation_and_invoked_without_result(self):
        engine, backend, waiver = self.rejected()
        ident = engine.run["id"]
        with batches.interrupt_at_event(engine, "rereview_prepared"), self.assertRaises(KeyboardInterrupt):
            engine.resume(ident)
        self.assertIn("pending_task", batches.state(engine))
        with batches.interrupt_at_event(engine, "dispatch_started"), self.assertRaises(KeyboardInterrupt):
            engine.resume(ident)
        prepared = batches.state(engine)
        dispatch = prepared["dispatches"][-1]
        self.assertTrue(dispatch["invoked"])
        self.assertEqual(dispatch["rereview"], prepared["pending_task"]["rereview"])
        self.assertEqual(len(batches.calls(backend, kind="review")), 1)
        engine.resume(ident, no_dispatch=True, confirm_exited=(dispatch["id"],))
        stopped = batches.state(engine)
        refusal = self.assert_stop(lambda: engine.withdraw_waiver(ident, waiver), "invalid_input", "waiver_bound")
        self.assertEqual(refusal["source"]["dispatch_id"], dispatch["id"])
        self.assertEqual(batches.state(engine), stopped)
        self.assertEqual(engine.resume(ident)["status"], "completed")
        self.assertEqual(len(batches.calls(backend, kind="review")), 2)

    def test_partial_waiver_keeps_stop_and_next_worker_and_review_omit_only_that_identity(self):
        self.config.data["runtime"]["max_attempts"] = 1
        backend = batches.scripted((3,))
        engine = self.engine(backend)
        self.assert_stop(lambda: engine.start("Implement greet", batches.plan()), "budget", "task_attempts")
        original = batches.state(engine)
        ident = original["id"]
        waiver_input = self.waiver(original)
        result = engine.waive(ident, waiver_input)
        waiver_id = result["waiver"]["id"]
        self.assertFalse(result["rereview_expected"])
        self.assertEqual(result["findings"][0]["label"], "r1-0")
        self.assertEqual(result["findings"][0]["message"], finding()["message"])
        self.assert_stop(lambda: engine.resume(ident), "budget", "task_attempts")
        self.assertEqual(len(backend.calls), 2)
        summary = status_summary(batches.state(engine))
        record = summary["rework"]["tasks"]["greet"]
        self.assertEqual([(row["status"], row.get("waiver_id")) for row in record["findings"]],
                         [("waived", waiver_id), ("open", None), ("open", None)])
        self.assertEqual(batches.labels(record["open_findings"]), ["r1-1", "r1-2"])
        output = StringIO()
        self.assertEqual(watch_run(self.repo / ".harness", ident, stdout=output), 0)
        counts = json.loads(output.getvalue())["rework"]["tasks"]["greet"]
        self.assertEqual((counts["open_blocking"], counts["waived_blocking"]), (2, 1))
        self.assertIsNone(summary["finding_waivers"][0]["bound_by"])
        completed = engine.resume(ident, limit=("task_attempts.greet=2",))
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(len(batches.calls(backend, role="commander")), 1)
        commander = batches.calls(backend, role="commander")[0]["packet"]["rework"]
        self.assertEqual(commander["counts"], {"open": 2, "resolved": 0, "waived": 1, "advisory": 0})
        self.assertEqual(batches.labels(commander["open_findings"]), ["r1-1", "r1-2"])
        inspected = [batches.calls(backend, role="worker")[-1], batches.calls(backend, kind="review")[-1]]
        for call in inspected:
            self.assertEqual(batches.labels(call["packet"]["required_findings"]), ["r1-1", "r1-2"])
            self.assertEqual(call["packet"]["finding_waivers"][0]["id"], result["waiver"]["id"])
        self.assertEqual(batches.state(engine)["review_history"]["greet"][0],
                         original["review_history"]["greet"][0])
        summary = status_summary(completed)
        record = summary["rework"]["tasks"]["greet"]
        self.assertEqual([(row["waived"], row["open_after"]) for row in record["attempts"]], [(0, 3), (1, 0)])
        self.assertEqual(summary["finding_waivers"][0]["bound_by"], next(
            item["id"] for item in completed["dispatches"] if item["role"] == "commander"))
        Path(original["review_history"]["greet"][0]["review_source"]["artifact"]).unlink()
        detail = observe.run_detail(self.repo / ".harness", ident)
        self.assertEqual(detail["summary"]["rework"]["tasks"]["greet"], record)
        self.assertEqual(detail["summary"]["finding_waivers"], summary["finding_waivers"])

    def test_rereview_rejection_is_registered_once_and_returns_to_work_budget(self):
        def reject_again(backend, kwargs, packet, result, number):
            set_review(result, [finding(id="new-veto")])

        engine, backend, _ = self.rejected(after=reject_again)
        ident = engine.run["id"]
        self.assert_stop(lambda: engine.resume(ident), "budget", "task_attempts")
        saved = batches.state(engine)
        self.assertNotIn("pending_task", saved)
        reviews = saved["review_history"]["greet"]
        self.assertEqual([row["attempt"] for row in reviews], [1, 1])
        self.assertEqual(saved["feedback"]["review_dispatch_id"], reviews[-1]["dispatch_id"])
        self.assert_stop(lambda: engine.resume(ident), "budget", "task_attempts")
        self.assertEqual(batches.state(engine)["review_history"]["greet"], reviews)
        self.assertEqual([call["role"] for call in backend.calls], ["worker", "reviewer", "reviewer"])

    def test_total_dispatch_budget_blocks_before_call_and_can_be_raised(self):
        self.config.data["runtime"]["max_agent_dispatches"] = 2
        engine, backend, _ = self.rejected()
        ident = engine.run["id"]
        self.assert_stop(lambda: engine.resume(ident), "budget", "agent_dispatches")
        saved = batches.state(engine)
        pending = saved["pending_task"]
        self.assertEqual(pending["attempt"], 1)
        self.assertEqual(pending["rereview"]["dispatch_boundary"], len(saved["dispatches"]))
        self.assertEqual(len(backend.calls), 2)
        self.assertEqual(engine.resume(ident, limit=("max_agent_dispatches=4",))["status"], "completed")
        self.assertEqual(len(batches.calls(backend, kind="review")), 2)

    def test_uninvoked_prepared_dispatch_can_be_cancelled_and_directive_is_restored(self):
        self.config.data["runtime"]["max_attempts"] = 2
        engine = self.engine(batches.scripted((1,)))
        crash, reached = fixtures.crash_after_save(engine, lambda run: "pending_directive" in run)
        with crash, self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", batches.plan())
        self.assertTrue(reached["fired"])
        saved = batches.state(engine)
        ident = saved["id"]
        directive = saved["pending_directive"]
        waiver = engine.waive(ident, self.waiver(saved))["waiver"]["id"]
        with batches.interrupt_at_event(engine, "dispatch_prepared"), self.assertRaises(KeyboardInterrupt):
            engine.resume(ident)
        state = batches.state(engine)
        self.assertEqual(state["pending_task"]["superseded_directive"], directive)
        self.assertNotIn("pending_directive", state)
        self.assertIs(state["dispatches"][-1]["invoked"], False)
        self.assertTrue(engine.withdraw_waiver(ident, waiver)["cancelled_rereview"])
        after = batches.state(engine)
        self.assertNotIn("pending_task", after)
        self.assertEqual(after["pending_directive"], directive)
        self.assertEqual(after["dispatches"], state["dispatches"])

    def test_consumed_invalid_redo_remains_committed(self):
        def invalid(backend, kwargs, packet, result, number):
            set_review(result, unexpected_field=True)

        engine, _, waiver = self.rejected(after=invalid)
        ident = engine.run["id"]
        self.assert_stop(lambda: engine.resume(ident), "invalid_output", "redo_exhausted")
        saved = batches.state(engine)
        self.assertFalse(saved["review_receipts"])
        self.assertEqual([item["status"] for item in saved["dispatches"][-2:]], ["invalid", "invalid"])
        first = self.assert_stop(lambda: engine.withdraw_waiver(ident, waiver), "invalid_input", "waiver_bound")
        self.assertEqual(first["source"]["dispatch_id"], saved["dispatches"][-2]["id"])
        value = {**self.waiver(saved), "reason": "A distinct registration attempted after submission"}
        self.assert_stop(lambda: engine.waive(ident, value), "invalid_input", "run_state")
        self.assertEqual(batches.state(engine), saved)
        for changed_field, changed_value in (("review_attempt", 2), ("snapshot_digest", "0" * 64),
                                             ("task_id", "other")):
            with self.subTest(dispatch_field=changed_field):
                damaged = deepcopy(saved)
                damaged["dispatches"][-1][changed_field] = changed_value
                write_json(engine.directory / "state.json", damaged)
                self.assert_stop(lambda: engine.waive(ident, value), "evidence", "load_integrity")
                self.assertEqual(batches.state(engine), damaged)
        damaged = deepcopy(saved)
        damaged["pending_task"]["rereview"]["dispatch_boundary"] = len(saved["dispatches"])
        write_json(engine.directory / "state.json", damaged)
        self.assert_stop(lambda: engine.waive(ident, value), "evidence", "load_integrity")
        self.assertEqual(batches.state(engine), damaged)

    def test_load_rejects_forged_preparation(self):
        engine, _, _ = self.rejected(prepare=True)
        good = batches.state(engine)
        for field, value in (("dispatch_boundary", 0), ("waivers_digest", "0" * 64),
                             ("review_dispatch_id", good["dispatches"][0]["id"])):
            with self.subTest(field=field):
                bad = deepcopy(good)
                bad["pending_task"]["rereview"][field] = value
                write_json(engine.directory / "state.json", bad)
                self.assert_stop(lambda: engine.resume(good["id"]), "evidence", "load_integrity")
                self.assertEqual(batches.state(engine), bad)
        missing = deepcopy(good)
        del missing["pending_task"]["rereview"]
        write_json(engine.directory / "state.json", missing)
        self.assert_stop(lambda: engine.resume(good["id"]), "evidence", "load_integrity")
        self.assertEqual(batches.state(engine), missing)

    def test_seventy_findings_reopen_in_new_round_and_require_two_approving_batches(self):
        self.config.data["runtime"]["max_attempts"] = 4

        def script(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                batches.touch(kwargs, backend)
            elif kwargs["kind"] == "review":
                number = len(batches.calls(backend, kind="review"))
                if number <= 3:
                    count = {1: 30, 2: 30, 3: 10}[number]
                    set_review(result, [{**finding(), "id": f"r{number}-{index}"} for index in range(count)])
                elif number == 5:
                    set_review(result, [{**finding(), "id": "r1-0"}])

        backend = ScriptedBackend(script)
        engine = self.engine(backend)
        self.assert_stop(lambda: engine.start("Implement greet", batches.plan()), "budget", "task_attempts")
        initial = batches.state(engine)
        history = initial["review_history"]["greet"]
        self.assertEqual(len(history), 5)
        waived = engine.waive(initial["id"], self.waiver(initial, -1))
        self.assertTrue(waived["rereview_expected"])
        self.assertEqual(engine.resume(initial["id"])["status"], "completed")
        calls = batches.calls(backend, kind="review")
        self.assertEqual(batches.sizes(calls), [0, 30, 60, 60, 10, 60, 10])
        def identities(*numbers):
            return {(row["review_dispatch_id"], row["finding_index"])
                    for number in numbers for row in calls[number]["packet"]["required_findings"]}

        self.assertEqual(identities(3, 4), identities(5, 6))
        self.assertTrue(identities(3) <= identities(5, 6))
        self.assertIn((history[0]["dispatch_id"], 0), identities(5, 6))
        self.assertNotIn((history[-1]["dispatch_id"], 0), identities(5, 6))
        saved = batches.state(engine)
        self.assertEqual(saved["review_history"]["greet"][:5], history)
        self.assertEqual({row["snapshot_digest"] for row in saved["review_history"]["greet"][3:]},
                         {history[-1]["snapshot_digest"]})
        self.assertEqual(saved["attempts"], {"greet": 4})
        self.assertEqual(len(batches.calls(backend, role="worker")), 4)
        self.assertEqual(len(batches.calls(backend, role="commander")), 3)
        progress = verify_history(saved, "greet", files=run_files(engine.context))
        self.assertEqual(progress.steps[3].round_key, progress.steps[4].round_key)
        self.assertEqual(progress.steps[5].round_key, progress.steps[6].round_key)
        self.assertNotEqual(progress.steps[3].round_key, progress.steps[5].round_key)
        shown = status_summary(saved)["rework"]["tasks"]["greet"]["attempts"][-1]
        self.assertEqual([item["round"] for item in shown["reviews"]], [1, 1, 2, 2])
        self.assertEqual((shown["waived"], shown["open_after"]), (0, 0))
