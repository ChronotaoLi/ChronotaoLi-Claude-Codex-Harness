"""Operator registration, withdrawal and their immutable record recovery."""
from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import uuid4

from harness import finding_waivers, stops
from harness.cli import status_summary
from harness.util import HarnessError, read_json, write_json
import test_harness as fixtures
import test_review_batches as batches
from test_harness import refused_by_cli, walk_notice_exit
from test_state_files import held_lock
from test_runtime_changes import ScriptedBackend, finding, set_review


class WaiverRegistrationTests(fixtures.RepoCase):
    def stopped(self, counts=(2,)):
        self.config.data["runtime"]["max_attempts"] = 1
        backend = batches.scripted(counts)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", batches.plan())
        self.assertEqual(stops.of(caught.exception)["reason"], "task_attempts")
        source, = engine.run["review_history"]["greet"]
        value = {"scope": "greet", "reason": "Owner permits this exception",
                 "findings": [{"review_dispatch_id": source["review_source"]["dispatch_id"], "finding_index": 0}]}
        return engine, backend, value

    def checkpoint(self, engine):
        return [(path.relative_to(engine.directory), path.read_bytes())
                for path in (engine.directory / "state.json", engine.directory / "events.jsonl",
                             *sorted(engine.directory.glob("finding-waivers/*.json")))]

    def failed(self, action, reason, *, kind="invalid_input"):
        with self.assertRaises(HarnessError) as caught:
            action()
        value = stops.of(caught.exception)
        self.assertEqual((value["kind"], value["reason"]), (kind, reason))
        return value

    def test_registration_and_withdrawal_cli_and_runtime(self):
        engine, backend, value = self.stopped()
        run_id = engine.run["id"]
        path = fixtures.scratch(self) / "waive.json"
        write_json(path, value)
        before = batches.state(engine)
        operations = list(engine.context.state.glob("operations/*"))
        calls = len(backend.calls)
        code, errors = fixtures.run_cli(self, backend, ["waive", run_id, str(path)])
        self.assertEqual(code, 0, errors)
        saved = batches.state(engine)
        waiver, = saved["finding_waivers"]
        artifact = Path(waiver["artifact"])
        self.assertEqual(artifact.parent, engine.directory / "finding-waivers")
        self.assertEqual(read_json(artifact), {k: v for k, v in waiver.items() if k not in finding_waivers.REFERENCES})
        self.assertEqual((saved["status"], saved["attempts"], saved["dispatches"], saved["accepted"], saved["stop"]),
                         (before["status"], before["attempts"], before["dispatches"], before["accepted"], before["stop"]))
        self.assertEqual(len(backend.calls), calls)
        self.assertEqual(list(engine.context.state.glob("operations/*")), operations)
        committed = self.checkpoint(engine)
        repeated = self.engine(backend).waive(run_id, value)
        self.assertFalse(repeated["changed"])
        self.assertEqual(repeated["findings"][0]["label"], "r1-0")
        self.assertEqual(self.checkpoint(engine), committed)

        engine = self.engine(backend)
        withdrawn = engine.withdraw_waiver(run_id, waiver["id"])
        self.assertTrue(withdrawn["changed"])
        self.assertEqual(withdrawn["withdrawal"]["withdraws"], waiver["id"])
        self.assertEqual(status_summary(engine.run)["finding_waivers"][0]["state"], "withdrawn")
        withdrawn_checkpoint = self.checkpoint(engine)
        self.assertFalse(engine.withdraw_waiver(run_id, waiver["id"])["changed"])
        self.assertEqual(self.checkpoint(engine), withdrawn_checkpoint)
        self.assertTrue(engine.waive(run_id, value)["changed"])
        self.assertEqual(len(backend.calls), calls)

    def test_bad_identity_exits_to_status(self):
        engine, backend, value = self.stopped()
        ident = value["findings"][0]["review_dispatch_id"]
        value["findings"] = [{"review_dispatch_id": str(uuid4()), "finding_index": 0},
                             {"review_dispatch_id": ident, "finding_index": 101}]
        before = self.checkpoint(engine)
        path = fixtures.scratch(self) / "waive.json"
        write_json(path, value)
        stop = refused_by_cli(self, backend, ["waive", engine.run["id"], str(path)],
                              ("invalid_input", "finding_waiver"), 2)
        self.assertEqual([row["problem"] for row in stop["data"]["problems"]], ["unknown_review", "not_blocking"])
        walk_notice_exit(self, stop, ("invalid_input", "finding_waiver"), backend=backend, directory=engine.directory,
                         expect_status="blocked")
        self.assertEqual(self.checkpoint(engine), before)
        value["findings"] = [{"review_dispatch_id": ident, "finding_index": 0}]
        value["scope"] = "final"
        wrong_scope = self.failed(lambda: engine.waive(engine.run["id"], value), "finding_waiver")
        self.assertEqual(wrong_scope["data"]["problems"][0]["problem"], "other_scope")

    def test_active_waiver_retry_uses_identity_set(self):
        engine, backend, value = self.stopped()
        run_id = engine.run["id"]
        first = value["findings"][0]
        value["findings"] = [{**first, "finding_index": 1}, first]
        result = engine.waive(run_id, value)
        self.assertEqual([item["finding_index"] for item in result["findings"]], [0, 1])
        retry = {**value, "findings": value["findings"][::-1]}
        self.assertFalse(self.engine(backend).waive(run_id, retry)["changed"])
        checkpoint = self.checkpoint(engine)
        conflict = self.failed(lambda: engine.waive(run_id, {**value, "findings": [first]}), "finding_waiver")
        self.assertEqual(conflict["data"]["problems"],
                         [{**first, "problem": "waived", "waiver_id": result["waiver"]["id"]}])
        withdrawal = self.failed(lambda: engine.withdraw_waiver(run_id, "unknown"), "finding_waiver")
        self.assertEqual(withdrawal["data"]["problem"], "unknown_waiver")
        self.assertEqual(self.checkpoint(engine), checkpoint)

    def test_rejected_invalid_output_and_resolved_finding_are_ineligible(self):
        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                batches.touch(kwargs, backend)
            elif kwargs["kind"] == "review":
                number = len(batches.calls(backend, kind="review"))
                set_review(result, [finding(id=f"finding-{number}")])
                if number == 2:
                    result.pop("summary")

        self.config.data["runtime"]["max_attempts"] = 2
        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        self.failed(lambda: engine.start("Implement greet", batches.plan()), "task_attempts", kind="budget")
        reviews = [row for row in engine.run["dispatches"] if row.get("kind") == "review"]
        finished, invalid, _ = reviews
        self.assertEqual(invalid["status"], "invalid")
        value = {"scope": "greet", "reason": "Only a remaining qualified finding may be waived",
                 "findings": [{"review_dispatch_id": row["id"], "finding_index": 0} for row in (finished, invalid)]}
        before = self.checkpoint(engine)
        stop = self.failed(lambda: engine.waive(engine.run["id"], value), "finding_waiver")
        self.assertEqual([row["problem"] for row in stop["data"]["problems"]], ["not_open", "unregistered"])
        self.assertEqual(self.checkpoint(engine), before)

    def test_retained_unqualified_review_cannot_be_waived(self):
        def change(backend, kwargs, packet, result):
            if kwargs["kind"] == "review":
                set_review(result, [finding(basis={"kind": "goal", "ref": "", "quote": "a quote absent from the goal"})])

        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        with patch.object(engine.services.receipts, "finish_review_receipt", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                engine.start("Implement greet", batches.plan())
        receipt, = engine.run["review_receipts"].values()
        work = engine.worktree / "hello.py"
        work.write_bytes(work.read_bytes() + b"# Change before judgment\n")
        run_id = engine.run["id"]
        resumed = self.engine(backend)
        crash, reached = fixtures.crash_after_save(resumed, lambda run: bool(run["review_history"].get("greet")))
        with crash, self.assertRaises(KeyboardInterrupt):
            resumed.resume(run_id)
        self.assertTrue(reached["fired"])
        kept, = batches.state(engine)["review_history"]["greet"]
        self.assertEqual(kept["status"], "invalidated")
        self.assertTrue(kept["review"]["findings"])
        value = {"scope": "greet", "reason": "This candidate change kept the original",
                 "findings": [{"review_dispatch_id": receipt["dispatch_id"], "finding_index": 0}]}
        before = self.checkpoint(engine)
        stop = self.failed(lambda: self.engine(backend).waive(run_id, value), "finding_waiver")
        self.assertEqual(stop["data"]["problems"][0]["problem"], "unqualified")
        self.assertEqual(self.checkpoint(engine), before)

    def test_new_registration_is_refused_after_abandonment(self):
        engine, backend, value = self.stopped()
        run_id = engine.run["id"]
        self.engine(backend).abandon(run_id)
        before = self.checkpoint(engine)
        stop = self.failed(lambda: self.engine(backend).waive(run_id, value), "run_state")
        self.assertEqual(stop["data"]["stage"], "terminal")
        self.assertEqual(self.checkpoint(engine), before)

    def test_final_waiver_keeps_rejection_until_an_independent_review(self):
        def change(backend, kwargs, packet, result):
            if kwargs["kind"] == "final_review":
                set_review(result, [finding()])

        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        crash, reached = fixtures.crash_after_save(
            engine, lambda run: bool(run["final_history"]) and run["final_history"][-1]["status"] == "rejected")
        with crash, self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", batches.plan())
        self.assertTrue(reached["fired"])
        before = batches.state(engine)
        source = before["final_history"][-1]["review_source"]["dispatch_id"]
        value = {"scope": "final", "reason": "Owner accepts this specific whole-run exception",
                 "findings": [{"review_dispatch_id": source, "finding_index": 0}]}
        seen = len(backend.calls)
        result = self.engine(backend).waive(before["id"], value)
        after = batches.state(engine)
        self.assertEqual(len(backend.calls), seen)
        self.assertEqual((after["final_history"], after["accepted"], after["status"]),
                         (before["final_history"], before["accepted"], before["status"]))
        self.assertNotIn("result", after)
        self.assertEqual(result["waiver"]["scope"], "final")

    def test_first_committed_binding_exits_to_status(self):
        engine, backend, value = self.stopped((2, 1))
        run_id = engine.run["id"]
        waiver = engine.waive(run_id, value)["waiver"]
        self.failed(lambda: self.engine(backend).resume(
            run_id, **self.raise_resume_limits({"task_attempts.greet": 2})), "task_attempts", kind="budget")
        saved = batches.state(engine)
        source = next(row for row in saved["dispatches"] if waiver["id"] in row.get("finding_waivers", []))
        self.assertEqual(source["kind"], "decide")
        stop = refused_by_cli(self, backend, ["waive", run_id, "--withdraw", waiver["id"]],
                              ("invalid_input", "waiver_bound"), 2)
        self.assertEqual(stop["source"]["dispatch_id"], source["id"])
        walk_notice_exit(self, stop, ("invalid_input", "waiver_bound"), backend=backend, directory=engine.directory,
                         expect_status="blocked")

    def test_precommit_retry_keeps_same_file_and_conflicting_input_is_refused(self):
        engine, backend, value = self.stopped()
        run_id = engine.run["id"]
        before = self.checkpoint(engine)
        recovering = self.engine(backend)
        with patch.object(recovering.context.store, "commit", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                recovering.waive(run_id, value)
        orphan, = sorted(engine.directory.glob("finding-waivers/*.json"))
        orphan_bytes = orphan.read_bytes()
        self.assertEqual(self.checkpoint(engine)[:2], before)
        self.failed(lambda: self.engine(backend).waive(run_id, {**value, "reason": "A different record"}), "conflicting_retry")
        result = self.engine(backend).waive(run_id, value)
        self.assertEqual(result["waiver"]["artifact"], str(orphan))
        self.assertEqual(orphan.read_bytes(), orphan_bytes)
        self.assertTrue(result["changed"])

    def test_committed_registration_survives_observer_and_rereview_snapshot_errors(self):
        engine, backend, value = self.stopped()
        run_id = engine.run["id"]
        registering = self.engine(backend)

        def failed_observer(run):
            raise OSError("injected post-commit observer error")

        registering.context.on_save = failed_observer
        with patch.object(finding_waivers, "rereview_grant", side_effect=HarnessError("candidate snapshot unavailable")):
            result = registering.waive(run_id, value)
        self.assertTrue(result["changed"])
        self.assertIsNone(result["rereview_expected"])
        self.assertEqual(result["rereview_error"], "candidate snapshot unavailable")
        self.assertEqual(batches.state(engine)["finding_waivers"], [result["waiver"]])
        committed = self.checkpoint(engine)
        self.assertFalse(self.engine(backend).waive(run_id, value)["changed"])
        self.assertEqual(self.checkpoint(engine), committed)

    def test_static_validation_and_lock_refusal_leave_run_unchanged(self):
        engine, backend, value = self.stopped()
        run_id = engine.run["id"]
        before = self.checkpoint(engine)
        path = fixtures.scratch(self) / "waive.json"
        for raw in ('{"scope":"greet","scope":"final","findings":[],"reason":"x"}',
                    '{"scope":"greet","findings":[],"reason":NaN}', " " * 65537):
            path.write_text(raw)
            stop = fixtures.refused_by_cli(self, backend, ["waive", run_id, str(path)],
                                           ("invalid_input", "input_schema"), 2)
            self.assertEqual(stop["data"]["option"], "waive FILE")
        for bad in ({**value, "reason": " "}, {**value, "findings": value["findings"] * 61},
                    {**value, "findings": [{**value["findings"][0], "finding_index": False}]}):
            write_json(path, bad)
            fixtures.refused_by_cli(self, backend, ["waive", run_id, str(path)], ("invalid_input", "input_schema"), 2)
        with held_lock(engine.directory / "run.lock"):
            self.failed(lambda: self.engine(backend).waive(run_id, value), "run_lock", kind="busy")
        self.assertEqual(self.checkpoint(engine), before)

    def test_unpublished_plan_precedes_held_receipt(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        self.failed(lambda: engine.start("Implement greet", scope=["src/**"], pause_after_plan=True),
                    "initial_plan", kind="scope_extension")
        self.assertTrue(engine.run["commander_receipts"])
        before = self.checkpoint(engine)
        value = {"scope": "greet", "reason": "Premature registration",
                 "findings": [{"review_dispatch_id": str(uuid4()), "finding_index": 0}]}
        for action in (lambda: engine.waive(engine.run["id"], value),
                       lambda: engine.withdraw_waiver(engine.run["id"], "unknown")):
            stop = self.failed(action, "run_state")
            self.assertEqual(stop["data"]["stage"], "plan_unpublished")
            self.assertEqual(self.checkpoint(engine), before)

    def test_registration_refuses_task_approval_or_final_completion(self):
        for stage, predicate, scope in (
            ("pending_acceptance", lambda run: "pending_acceptance" in run, "greet"),
            ("task_accepted", lambda run: "greet" in run["accepted"], "greet"),
            ("final_pending_completion", lambda run: bool(run["final_history"])
             and run["final_history"][-1]["status"] == "approved", "final"),
        ):
            with self.subTest(stage=stage):
                backend = batches.scripted([])
                engine = self.engine(backend)
                crash, reached = fixtures.crash_after_save(engine, predicate)
                with crash, self.assertRaises(KeyboardInterrupt):
                    engine.start("Implement greet", batches.plan())
                self.assertTrue(reached["fired"])
                before = self.checkpoint(engine)
                value = {"scope": scope, "reason": "A saved approval exists",
                         "findings": [{"review_dispatch_id": str(uuid4()), "finding_index": 0}]}
                stop = self.failed(lambda: self.engine(backend).waive(engine.run["id"], value), "run_state")
                self.assertEqual(stop["data"]["stage"], stage)
                self.assertEqual(self.checkpoint(engine), before)
                self.engine(backend).abandon(engine.run["id"])

    def test_review_round_unsettled_and_unknown_task(self):
        for stage, predicate, scope in (
            ("review_round", lambda run: run.get("pending_task", {}).get("stage") == "reviewing", "greet"),
            ("unknown_task", lambda run: run.get("pending_task", {}).get("stage") == "reviewing", "other"),
        ):
            with self.subTest(stage=stage):
                backend = batches.scripted([])
                engine = self.engine(backend)
                crash, reached = fixtures.crash_after_save(engine, predicate)
                with crash, self.assertRaises(KeyboardInterrupt):
                    engine.start("Implement greet", batches.plan())
                self.assertTrue(reached["fired"])
                before = self.checkpoint(engine)
                value = {"scope": scope, "reason": "Registration at a checkpoint",
                         "findings": [{"review_dispatch_id": str(uuid4()), "finding_index": 0}]}
                stop = self.failed(lambda: self.engine(backend).waive(engine.run["id"], value), "run_state")
                self.assertEqual(stop["data"]["stage"], stage)
                self.assertEqual(self.checkpoint(engine), before)
                self.engine(backend).abandon(engine.run["id"])

    def test_returned_review_receipt_must_settle_before_registration(self):
        backend = batches.scripted([])
        engine = self.engine(backend)
        with patch.object(engine.services.receipts, "finish_review_receipt", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                engine.start("Implement greet", batches.plan())
        before = self.checkpoint(engine)
        run_id = engine.run["id"]
        receipt, = engine.run["review_receipts"].values()
        self.assertTrue(Path(receipt["artifact"]).is_file())
        value = {"scope": "greet", "reason": "Registration needs a settled review",
                 "findings": [{"review_dispatch_id": receipt["dispatch_id"], "finding_index": 0}]}
        stop = self.failed(lambda: self.engine(backend).waive(run_id, value), "run_state")
        self.assertEqual(stop["data"]["stage"], "unsettled")
        self.assertEqual(self.checkpoint(engine), before)
        self.engine(backend).abandon(run_id)


class WaiverPreparationBoundaryTests(unittest.TestCase):
    def test_only_committed_dispatch_matching_the_preparation_prevents_cancellation(self):
        for scope, kind in (("greet", "review"), ("final", "final_review")):
            with self.subTest(scope=scope):
                source_id = str(uuid4())
                marker = {"review_dispatch_id": source_id, "waivers_digest": "b" * 64, "dispatch_boundary": 1}
                source = {"attempt": 1, "snapshot_digest": "d" * 64, "head": "candidate",
                          "review_source": {"dispatch_id": source_id}, "status": "rejected"}
                batch = {"task_id": scope, "snapshot_digest": source["snapshot_digest"], "head": source["head"],
                         "attempt": 1, "rereview": marker}
                run = {"review_history": {}, "final_history": [], "worker_receipts": {},
                       "review_receipts": {}, "commander_receipts": {},
                       "dispatches": [{"id": source_id, "invoked": True, "task_id": scope, "role": "reviewer",
                                       "kind": kind, "snapshot_digest": source["snapshot_digest"]}]}
                if scope == "final":
                    marker["attempt"] = 1
                    batch.update(attempt=2, status="running", approved_batches=[])
                    run["final_history"] = [source, batch]
                else:
                    run.update(pending_task=batch, review_history={scope: [source]})
                dispatch = {"id": str(uuid4()), "invoked": False, "role": "reviewer", "kind": kind,
                            "task_id": scope, "review_attempt": batch["attempt"], "review_head": batch["head"],
                            "snapshot_digest": batch["snapshot_digest"], "rereview": deepcopy(marker)}
                run["dispatches"].extend([{**dispatch, "id": str(uuid4()), "task_id": "other", "invoked": True},
                                          {**dispatch, "id": str(uuid4()), "snapshot_digest": "e" * 64, "invoked": True},
                                          dispatch])
                self.assertIs(finding_waivers.cancellable_preparation(run, scope), batch)
                for disposition in ("started", "invalid", "redo_exhausted"):
                    dispatch.update(invoked=True, status=disposition)
                    before = deepcopy(run)
                    self.assertIsNone(finding_waivers.cancellable_preparation(run, scope))
                    self.assertEqual(run, before)
