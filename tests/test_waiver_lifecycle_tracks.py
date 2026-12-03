"""Offline waiver acceptance through Runtime and real Git, including process restart."""
from copy import deepcopy
import json
import sys
from pathlib import Path
from unittest.mock import patch

from harness import cleanup, finding_waivers, git, run_context, stops
from harness.recovery import run_files
from harness.review_progress import frozen_request, verify_history
from harness.util import HarnessError, read_json

import test_harness as fixtures
import test_review_batches as batches
from git_isolation import fixture_git
from test_review_conflicts import qualified_rejection, scripted
from test_runtime_changes import ScriptedBackend, finding, revised, set_review, trigger_kind


class WaiverLifecycleTracks(fixtures.RepoCase):
    def assert_stop(self, action, reason):
        with self.assertRaises(HarnessError) as caught:
            action()
        result = stops.of(caught.exception)
        self.assertEqual((result["kind"], result["reason"]), ("budget", reason))
        return result

    def waiver(self, scope, source):
        return {"scope": scope, "reason": "Owner accepts the identified defect",
                "findings": [{"review_dispatch_id": source, "finding_index": 0}]}

    def test_rereview_observation_matches_saved_preparation_and_is_never_replayed(self):
        self.config.data["runtime"].update(max_attempts=1, max_final_rejections=1)
        for scope, fail_append in (("greet", False), ("final", False), ("final", True)):
            with self.subTest(scope=scope, fail_append=fail_append):
                whole_run = scope == "final"
                backend = (scripted(final=[qualified_rejection("final-veto")])
                           if whole_run else batches.scripted((1,)))
                engine = self.engine(backend)
                self.assert_stop(lambda: engine.start("Implement greet", batches.plan()),
                                 "final_rejections" if whole_run else "task_attempts")
                original = batches.state(engine)
                run_id = original["id"]
                calls_before = deepcopy(backend.calls)
                if whole_run:
                    rejected = original["final_history"][-1]
                    source = rejected["review_source"]["dispatch_id"]
                else:
                    rejected = original["review_history"][scope][-1]
                    source = rejected["dispatch_id"]
                self.assertTrue(engine.waive(run_id, self.waiver(scope, source))["rereview_expected"])

                preparations = []
                real_append = run_context.append_event

                def append(path, ident, event, **fields):
                    if event == "rereview_prepared":
                        saved = batches.state(engine)
                        preparations.append(saved["final_history"][-1] if whole_run else saved["pending_task"])
                        if fail_append:
                            raise OSError("fixture cannot append rereview observation")
                    return real_append(path, ident, event, **fields)

                with patch.object(run_context, "append_event", side_effect=append):
                    self.assertEqual(engine.resume(run_id, no_dispatch=True)["status"], "paused")
                    prepared, = preparations
                    self.assertEqual(prepared["attempt"], rejected["attempt"] + int(whole_run))
                    self.assertEqual(prepared["snapshot_digest"], rejected["snapshot_digest"])
                    self.assertEqual(prepared["rereview"]["review_dispatch_id"], source)
                    paused = batches.state(engine)
                    self.assertEqual(paused["dispatches"], original["dispatches"])
                    self.assertEqual(backend.calls, calls_before)
                    if whole_run:
                        self.assertEqual(paused["final_history"], [*original["final_history"], prepared])
                    else:
                        self.assertEqual(paused["pending_task"], prepared)

                    restarted = self.engine(backend)
                    self.assertEqual(restarted.resume(run_id, no_dispatch=True)["status"], "paused")
                    recovered = batches.state(restarted)
                    self.assertEqual(recovered["dispatches"], original["dispatches"])
                    self.assertEqual(backend.calls, calls_before)
                    stage = "final_history" if whole_run else "pending_task"
                    self.assertEqual(recovered[stage], paused[stage])
                    completed = restarted.resume(run_id)

                self.assertEqual(completed["status"], "completed")
                self.assertEqual([call["kind"] for call in backend.calls[len(calls_before):]],
                                 ["final_review"] if whole_run else ["review", "final_review"])
                self.assertEqual(preparations, [prepared])
                if whole_run:
                    self.assertEqual(completed["final_history"][:-1], original["final_history"])
                    self.assertEqual(completed["final_history"][-1]["rereview"], prepared["rereview"])
                events = map(json.loads, (engine.directory / "events.jsonl").read_text().splitlines())
                observed = [event for event in events if event["event"] == "rereview_prepared"]
                if fail_append:
                    self.assertEqual(observed, [])
                else:
                    event, = observed
                    expected = {"scope": scope, "task_id": scope,
                                "review_dispatch_id": prepared["rereview"]["review_dispatch_id"],
                                "snapshot_digest": prepared["snapshot_digest"], "attempt": prepared["attempt"]}
                    self.assertEqual({key: event[key] for key in expected}, expected)

    def test_interrupted_partial_task_waiver_still_needs_a_limit_increase_and_repair(self):
        self.config.data["runtime"]["max_attempts"] = 2
        backend = batches.scripted((1, 3))
        engine = self.engine(backend)
        self.assert_stop(lambda: engine.start("Implement greet", batches.plan()), "task_attempts")
        original = batches.state(engine)
        run_id = original["id"]
        earlier_review, prior_review = original["review_history"]["greet"]
        original_calls = deepcopy(backend.calls)
        waiver_input = self.waiver("greet", prior_review["dispatch_id"])
        initial_fold = verify_history(original, "greet", files=run_files(engine.context))
        historical_request = frozen_request(original, prior_review["dispatch_id"], files=run_files(engine.context))
        waiver_key = (prior_review["dispatch_id"], 0)
        self.assertEqual(initial_fold.status[(earlier_review["dispatch_id"], 0)], "resolved")
        self.assertEqual(initial_fold.keyed[0]["dispatch_id"], prior_review["dispatch_id"])

        # The registration has returned from its durable publication when grant projection begins.
        with (patch.object(finding_waivers, "rereview_grant", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            engine.waive(run_id, waiver_input)

        saved = batches.state(engine)
        row, = saved["finding_waivers"]
        self.assertEqual(read_json(Path(row["artifact"]))["id"], row["id"])
        self.assertEqual(saved["dispatches"], original["dispatches"])
        self.assertEqual(batches.stop_of(saved), ("budget", "task_attempts"))
        self.assertEqual(saved["finding_waivers"][0]["findings"], waiver_input["findings"])

        restarted = self.engine(backend)
        self.assert_stop(lambda: restarted.resume(run_id), "task_attempts")
        blocked = batches.state(restarted)
        self.assertEqual(blocked["dispatches"], original["dispatches"])
        self.assertEqual(backend.calls, original_calls)
        retry = restarted.waive(run_id, waiver_input)
        self.assertFalse(retry["changed"])
        self.assertFalse(retry["rereview_expected"])
        statement, = retry["findings"]
        for key in ("location", "message"):
            self.assertEqual(statement[key], finding()[key])
        self.assertEqual(retry["waiver"], row)
        self.assertEqual(batches.state(restarted), blocked)

        def assert_same_history(run):
            files = run_files(restarted.context)
            replay = verify_history(run, "greet", files=files)
            target = slice(len(initial_fold.steps))
            self.assertEqual(replay.steps[target], initial_fold.steps)
            self.assertEqual([item for item in replay.keyed if item["dispatch_id"] == prior_review["dispatch_id"]],
                             initial_fold.keyed)
            self.assertEqual(replay.review_records[target], initial_fold.review_records)
            self.assertEqual(frozen_request(run, prior_review["dispatch_id"], files=files), historical_request)
            self.assertEqual(replay.waived, {waiver_key: row["id"]})

        assert_same_history(blocked)
        completed = restarted.resume(run_id, limit=("task_attempts.greet=3",))
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["attempts"], {"greet": 3})
        after = backend.calls[len(original_calls):]
        self.assertEqual([call["role"] for call in after], ["commander", "worker", "reviewer", "reviewer"])
        for call in after:
            packet = call["packet"]
            if call["kind"] == "final_review":
                self.assertEqual(packet["required_findings"], [])
            elif call["role"] in ("worker", "reviewer"):
                required = ["r2-1", "r2-2"]
                if call["kind"] == "review":
                    required.insert(0, "r1-0")
                self.assertEqual(batches.labels(packet["required_findings"]), required)
                self.assertEqual([waiver["id"] for waiver in packet["finding_waivers"]], [row["id"]])
        assert_same_history(completed)

    def test_final_waiver_restarts_before_and_after_preparation_then_rechecks_new_round(self):
        self.config.data["runtime"]["max_final_rejections"] = 2

        def change(backend, kwargs, packet, result):
            if kwargs["kind"] == "final_review":
                count = len(batches.calls(backend, kind="final_review"))
                if count <= 2:
                    qualified_rejection(("previously-resolved", "last-open")[count - 1])(result, packet)
            elif trigger_kind(kwargs, packet) == "final":
                task = deepcopy(packet["original_tasks"][0])
                task.update(id="correct", depends_on=["greet"])
                revised(result, packet, "Resolve final findings", new_tasks=[task])
            elif kwargs["role"] == "worker" and kwargs["task"]["id"] == "correct":
                batches.touch(kwargs, backend)

        for boundary in ("before_preparation", "after_preparation"):
            with self.subTest(boundary=boundary):
                backend = ScriptedBackend(change)
                engine = self.engine(backend)
                self.assert_stop(lambda: engine.start("Implement greet", batches.plan()), "final_rejections")
                original = batches.state(engine)
                run_id = original["id"]
                prior, rejected = original["final_history"]
                files = run_files(engine.context)
                progress = verify_history(original, "final", files=files, whole_run=True)
                self.assertEqual(progress.status, {
                    (prior["review_source"]["dispatch_id"], 0): "resolved",
                    (rejected["review_source"]["dispatch_id"], 0): "open",
                })
                original_calls = deepcopy(backend.calls)
                source = rejected["review_source"]["dispatch_id"]
                registered = engine.waive(run_id, self.waiver("final", source))
                self.assertTrue(registered["rereview_expected"])
                waiver_id = registered["waiver"]["id"]

                if boundary == "before_preparation":
                    injection = patch.object(engine.services.finalization, "start_rereview", side_effect=KeyboardInterrupt)
                else:
                    injection = batches.interrupt_at_event(engine, "rereview_prepared")
                with injection, self.assertRaises(KeyboardInterrupt):
                    engine.resume(run_id)
                interrupted = batches.state(engine)
                self.assertEqual(interrupted["finding_waivers"], [registered["waiver"]])
                self.assertEqual(interrupted["dispatches"], original["dispatches"])
                self.assertEqual(backend.calls, original_calls)
                if boundary == "before_preparation":
                    self.assertEqual(interrupted["final_history"], original["final_history"])
                else:
                    prepared = interrupted["final_history"][-1]
                    self.assertEqual(prepared["rereview"]["review_dispatch_id"], source)
                    self.assertEqual(prepared["status"], "running")

                restarted = self.engine(backend)
                completed = restarted.resume(run_id)
                self.assertEqual(completed["status"], "completed")
                call, = backend.calls[len(original_calls):]
                self.assertEqual((call["role"], call["kind"]), ("reviewer", "final_review"))
                accepted = completed["final_history"][-1]
                self.assertEqual(completed["final_history"][:-1], original["final_history"])
                self.assertEqual(accepted["head"], rejected["head"])
                self.assertEqual(accepted["head"], fixture_git(Path(completed["worktree"]), "rev-parse", "HEAD").strip())
                self.assertEqual(accepted["snapshot_digest"], rejected["snapshot_digest"])
                self.assertEqual(completed["result"]["attempts"], [accepted["attempt"]])
                self.assertEqual(completed["result"]["finding_waivers"], [waiver_id])
                fresh = accepted["review_source"]["dispatch_id"]
                self.assertNotEqual(fresh, source)
                request = frozen_request(completed, fresh, files=run_files(restarted.context))
                packet = request["input"]["packet"]
                self.assertEqual(packet, call["packet"])
                self.assertEqual([waiver["id"] for waiver in packet["finding_waivers"]], [waiver_id])
                self.assertEqual(batches.labels(packet["required_findings"]), ["previously-resolved"])

    def test_two_same_head_rereviews_reuse_one_actual_verification_and_cleanup_removes_its_checkout_once(self):
        self.config.data["runtime"]["max_final_rejections"] = 1
        self.config.data["verification"]["fresh_checkout"] = True
        log = self.outside / "verification-cwds.log"
        self.config.data["verification"]["commands"].append({
            "cwd": ".", "argv": [sys.executable, "-c",
                                "import pathlib, sys\nwith open(sys.argv[1], 'a') as log:\n"
                                "    print(pathlib.Path.cwd(), file=log)", str(log)],
        })
        backend = scripted(final=[qualified_rejection("first"), qualified_rejection("second")])
        engine = self.engine(backend)
        real_clean = cleanup.clean_checkout

        def retain_for_explicit_cleanup(*args, **kwargs):
            if kwargs["by"] == "runtime":
                raise cleanup.CheckoutRemovalIncomplete("fixture retains the checkout for explicit cleanup")
            return real_clean(*args, **kwargs)

        with patch.object(cleanup, "clean_checkout", side_effect=retain_for_explicit_cleanup):
            self.assert_stop(lambda: engine.start("Implement greet", batches.plan()), "final_rejections")
            run_id = engine.run["id"]
            waivers = []
            for rejection in ("first", "second"):
                prior = batches.state(engine)["final_history"][-1]
                source = prior["review_source"]["dispatch_id"]
                registered = engine.waive(run_id, self.waiver("final", source))
                self.assertEqual(registered["findings"][0]["label"], rejection)
                self.assertTrue(registered["rereview_expected"])
                waivers.append(registered["waiver"]["id"])
                engine = self.engine(backend)
                if rejection == "first":
                    self.assert_stop(lambda: engine.resume(run_id), "final_rejections")
                else:
                    completed = engine.resume(run_id)

        self.assertEqual(completed["status"], "completed")
        original, first, second = completed["final_history"]
        self.assertEqual([record["status"] for record in (original, first, second)], ["rejected", "rejected", "approved"])
        for previous, current in ((original, first), (first, second)):
            self.assertEqual(current["rereview"]["attempt"], previous["attempt"])
            self.assertEqual(current["rereview"]["review_dispatch_id"], previous["review_source"]["dispatch_id"])
            for binding in ("head", "tree", "snapshot_digest", "verification", "snapshot_artifact", "diff_artifact"):
                self.assertEqual(current[binding], original[binding])
            self.assertEqual(current["verification_rounds"], [])
        self.assertEqual(completed["result"]["attempts"], [second["attempt"]])
        self.assertEqual(completed["result"]["finding_waivers"], waivers)
        self.assertEqual([call["kind"] for call in backend.calls],
                         ["implement", "review", "final_review", "final_review", "final_review"])

        checkout, = completed["verification_checkouts"]
        path = Path(checkout["worktree"])
        delivery = Path(completed["worktree"])
        self.assertTrue(path.exists())
        invocation_cwds = [Path(line) for line in log.read_text().splitlines()]
        self.assertEqual(invocation_cwds, [delivery, path])

        # Keep the delivery worktree protected whether or not verification emitted bytecode.
        marker = delivery / "__pycache__" / "keep-for-cleanup"
        marker.parent.mkdir(exist_ok=True)
        marker.write_text("retain delivery worktree\n")
        relative_marker = str(marker.relative_to(delivery))
        self.assertEqual(fixture_git(delivery, "check-ignore", "--", relative_marker).splitlines(), [relative_marker])
        self.assertEqual(fixture_git(delivery, "rev-parse", "HEAD").strip(), completed["expected_head"])
        self.assertEqual(fixture_git(delivery, "status", "--porcelain"), "")
        registration = f"worktree {path}"
        self.assertIn(registration, fixture_git(self.repo, "worktree", "list", "--porcelain").splitlines())
        checkout_removals = []
        real_git_process = git.git_process

        def record_removal(repo, *args, **kwargs):
            process = real_git_process(repo, *args, **kwargs)
            if args[:3] == ("worktree", "remove", str(path)):
                checkout_removals.append(process.returncode)
            return process

        with patch.object(git, "git_process", side_effect=record_removal):
            for expected_removals in ([0], []):
                checkout_removals.clear()
                result = cleanup.cleanup_run(self.repo, run_id, remove=True)
                removed, = result["checkouts"]
                self.assertEqual(removed["status"], "removed")
                self.assertEqual(removed["worktree"], str(path))
                self.assertEqual(result["worktree"]["status"], "blocked")
                self.assertIn("__pycache__/", result["worktree"]["error"])
                self.assertTrue(marker.is_file())
                self.assertFalse(path.exists())
                self.assertNotIn(registration, fixture_git(self.repo, "worktree", "list", "--porcelain").splitlines())
                self.assertEqual(checkout_removals, expected_removals)
        self.assertEqual([Path(line) for line in log.read_text().splitlines()], invocation_cwds)
