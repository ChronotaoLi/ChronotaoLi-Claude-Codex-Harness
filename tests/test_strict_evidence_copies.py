"""Equal Python numbers can still be different JSON evidence."""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from harness import cleanup, continuation
from harness.recovery import run_files
from harness.review_progress import validate_review_source
from harness.util import HarnessError, read_json, write_json
from harness.verification_plan import candidate_preflight
from test_harness import ROOT, RepoCase, crash_after_save
from test_ledger_references import waiting
from test_runtime_changes import ScriptedBackend


class StrictEvidenceCopyTests(RepoCase):
    def plan(self):
        return read_json(ROOT / "examples" / "plan.json")

    def assert_stop(self, kind, reason, call, *args, **kwargs):
        with self.assertRaises(HarnessError) as caught:
            call(*args, **kwargs)
        self.assertIsNotNone(caught.exception.stop, str(caught.exception))
        self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]), (kind, reason))

    def checkpoint_backend(self, blocker=None):
        def change(backend, kwargs, packet, result):
            if kwargs["role"] != "worker":
                return
            ref = {"path": "hello.py", "sha256": sha256((kwargs["cwd"] / "hello.py").read_bytes()).hexdigest()}
            result["checkpoints"] = [{"id": "check", "summary": "Worker candidate", "inputs": [ref],
                                      "evidence": [ref.copy()], "freshness": "content", "max_age_seconds": 0}]
            if blocker is not None:
                result.update(status="blocked", blocker_kind=blocker, blockers=["Waiting for a prerequisite"])
        return ScriptedBackend(change)

    def test_worker_handoff_detects_type_changed_between_judgment_and_publication(self):
        backend = self.checkpoint_backend()
        engine = self.engine(backend)
        tasks = engine.services.tasks
        publish = tasks.publish_worker_result

        def alter(task, result):
            result = deepcopy(result)
            result["checkpoints"][0]["max_age_seconds"] = False
            return publish(task, result)

        with patch.object(tasks, "publish_worker_result", side_effect=alter):
            self.assert_stop("evidence", "runtime_integrity", engine.start, "Implement greet", self.plan())
        self.assertEqual(len(backend.calls), 1)
        self.assertTrue(engine.run["worker_receipts"])
        self.assertFalse(engine.run.get("checkpoint_batches"))

    def test_pending_worker_copy_blocks_review_without_dispatch(self):
        backend = self.checkpoint_backend()
        engine = self.engine(backend)
        crash, reached = crash_after_save(
            engine, lambda run: run.get("pending_task", {}).get("stage") == "reviewing")
        with crash, self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", self.plan())
        self.assertTrue(reached["fired"])
        path = engine.directory / "state.json"
        saved = read_json(path)
        saved["pending_task"]["worker_result"]["checkpoints"][0]["max_age_seconds"] = False
        write_json(path, saved)
        calls = list(backend.calls)
        self.assert_stop("evidence", "runtime_integrity", self.engine(backend).resume, saved["id"])
        self.assertEqual(backend.calls, calls)
        self.assertFalse(read_json(path)["accepted"])

    def test_worker_copy_preflight_rejects_type_only_change(self):
        backend = self.checkpoint_backend()
        engine = self.engine(backend)
        engine.start("Implement greet", self.plan())
        entry = next(d for d in engine.run["dispatches"] if d["role"] == "worker")
        artifact = engine.directory / "dispatches" / entry["id"] / "returned-result.json"
        original = read_json(artifact)
        copy = deepcopy(original)
        copy["checkpoints"][0]["max_age_seconds"] = False
        snapshot = engine.context.snapshot()
        args = dict(worktree=engine.worktree, candidate_snapshot=snapshot, current_snapshot=snapshot,
                    worker_artifact=artifact, worker_artifact_digest=sha256(artifact.read_bytes()).hexdigest(),
                    worker_dispatch_id=entry["id"])
        task = engine.run["tasks"][0]
        self.assertEqual(candidate_preflight(task, original, **args)["failures"], [])
        self.assertEqual([r["code"] for r in candidate_preflight(task, copy, **args)["failures"]],
                         ["worker_source_invalid"])

    def test_continuation_registration_rejects_false_timeout_from_supplied_worker_copy(self):
        engine, _, _ = waiting(self)
        row = engine.run["continuation_history"][0]
        copy = read_json(Path(row["source"]["artifact"]))
        copy["continuation_request"]["minimum_timeout_seconds"] = False
        self.assert_stop("runtime_failure", "invariant", continuation.prepare_continuation,
                         engine.context, "greet", copy, row["source"], engine.context.snapshot())
        self.assertEqual(len(engine.run["continuation_history"]), 1)

    def test_resume_rejects_type_only_tampering_in_continuation_projection(self):
        engine, backend, _ = waiting(self)
        path = engine.directory / "state.json"
        saved = read_json(path)
        saved["continuation_history"][0]["request"]["minimum_timeout_seconds"] = False
        write_json(path, saved)
        original = path.read_bytes()
        self.assert_stop("evidence", "load_integrity", self.engine(backend).resume, saved["id"])
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(len(backend.calls), 1)

    def environment_wait(self):
        backend = self.checkpoint_backend("environment")
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", self.plan())
        entry = next(d for d in engine.run["dispatches"] if d["role"] == "worker")
        update = self.repo / "environment.json"
        write_json(update, {"schema_version": 1, "task_id": "greet", "blocker_dispatch_id": entry["id"],
                            "summary": "Prerequisite restored"})
        return engine, backend, update

    def test_environment_update_rejects_type_changed_blocker_feedback(self):
        engine, backend, update = self.environment_wait()
        path = engine.directory / "state.json"
        saved = read_json(path)
        saved["feedback"]["worker"]["checkpoints"][0]["max_age_seconds"] = False
        write_json(path, saved)
        self.assert_stop("evidence", "runtime_integrity", self.engine(backend).resume, saved["id"],
                         environment_update=update)
        self.assertEqual(len(backend.calls), 1)
        self.assertFalse(read_json(path)["environment_updates"])

    def test_environment_update_does_not_adopt_an_orphan_with_a_boolean_sequence(self):
        engine, backend, update = self.environment_wait()
        record = engine.services.environment.prepare_environment_update(update)
        artifact = engine.directory / "environment" / (record["id"] + ".json")
        write_json(artifact, {**record, "sequence": True})
        original = artifact.read_bytes()
        self.assert_stop("evidence", "runtime_integrity", self.engine(backend).resume, engine.run["id"],
                         environment_update=update)
        self.assertEqual(artifact.read_bytes(), original)
        self.assertFalse(read_json(engine.directory / "state.json")["environment_updates"])
        self.assertEqual(len(backend.calls), 1)

    def operator_wait(self):
        backend = self.checkpoint_backend("operator")
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", self.plan())
        request = engine.run["decision_requests"][0]
        decision = self.repo / "decision.json"
        write_json(decision, {"schema_version": 1, "task_id": "greet", "request_id": request["id"],
                              "decision": "continue", "summary": "Proceed after checking the evidence"})
        return engine, backend, decision

    def test_resume_rejects_type_changed_decision_projection(self):
        engine, backend, _ = self.operator_wait()
        path = engine.directory / "state.json"
        saved = read_json(path)
        self.assertEqual(saved["decision_requests"][0]["dispatch_count"], 1)
        saved["decision_requests"][0]["dispatch_count"] = True
        write_json(path, saved)
        original = path.read_bytes()
        self.assert_stop("evidence", "load_integrity", self.engine(backend).resume, saved["id"])
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(len(backend.calls), 1)

    def test_operator_decision_does_not_adopt_an_orphan_with_a_boolean_sequence(self):
        engine, backend, decision = self.operator_wait()
        record = engine.services.decisions.prepare_operator_decision(decision)
        artifact = engine.directory / "decisions" / (record["id"] + ".json")
        write_json(artifact, {**record, "sequence": True})
        original = artifact.read_bytes()
        self.assert_stop("invalid_input", "conflicting_retry", self.engine(backend).resume, engine.run["id"],
                         operator_decision=decision)
        self.assertEqual(artifact.read_bytes(), original)
        self.assertFalse(read_json(engine.directory / "state.json")["operator_decisions"])
        self.assertEqual(len(backend.calls), 1)

    def test_review_source_checks_future_numeric_fields_without_changing_review_contract(self):
        engine = self.engine()
        engine.start("Implement greet", self.plan())
        record = deepcopy(engine.run["review_history"]["greet"][0])
        source = record["review_source"]
        artifact = Path(source["artifact"])
        result = read_json(artifact)
        # Source authentication precedes judgment. Model a numeric body field
        # here without introducing it to the current output contract.
        result["new_blocking_finding_index"] = 0
        write_json(artifact, result)
        source["artifact_digest"] = sha256(artifact.read_bytes()).hexdigest()
        record["review"]["new_blocking_finding_index"] = 0
        args = (engine.run, "greet", record)
        kwargs = {"files": run_files(engine.context)}
        self.assertEqual(validate_review_source(*args, **kwargs), result)
        record["review"]["new_blocking_finding_index"] = False
        self.assert_stop("evidence", "runtime_integrity", validate_review_source, *args, **kwargs)

    def test_checkpoint_registration_compares_copy_with_bound_worker_result(self):
        engine = self.engine(self.checkpoint_backend())
        engine.start("Implement greet", self.plan())
        manifest = read_json(Path(engine.run["task_checkpoints"][0]["artifact"]))
        source = manifest["source"]
        result = read_json(Path(source["artifact"]))
        ident = result.pop("dispatch_id")
        result.pop("task_id")
        result["checkpoints"][0]["max_age_seconds"] = False
        self.assert_stop("evidence", "runtime_integrity", engine.services.progress.record_checkpoints,
                         "greet", ident, result, source)
        self.assertEqual(len(engine.run["task_checkpoints"]), 1)

    def test_checkpoint_recovery_refuses_type_changed_orphan_manifest(self):
        backend = self.checkpoint_backend()
        engine = self.engine(backend)
        progress = engine.services.progress
        # Interrupt just before writing a batch resolution, leaving only the
        # manifest and its evidence to be checked again during replay.
        original = progress.record_checkpoints

        def interrupt(*args):
            def fail(path, *values, **kwargs):
                if Path(path).parent.name == "batches":
                    raise KeyboardInterrupt()
                return write_json(path, *values, **kwargs)

            with patch("harness.progress.write_json", side_effect=fail):
                return original(*args)

        with patch.object(progress, "record_checkpoints", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", self.plan())
        manifest, = (engine.directory / "checkpoints").glob("*/check.json")
        value = read_json(manifest)
        value["checkpoint"]["max_age_seconds"] = False
        write_json(manifest, value)
        evidence = manifest.read_bytes()
        # This compare precedes the general manifest validator. The service
        # raises before recording the recovered batch or invoking an agent.
        self.assert_stop("evidence", "runtime_integrity", self.engine(backend).resume, engine.run["id"])
        self.assertEqual(len(backend.calls), 1)
        self.assertEqual(manifest.read_bytes(), evidence)
        self.assertFalse(read_json(engine.directory / "state.json")["checkpoint_batches"])

    def test_checkpoint_batch_refuses_type_changed_manifest_with_matching_digest(self):
        backend = self.checkpoint_backend()
        engine = self.engine(backend)
        with patch.object(engine.services.progress, "_register_checkpoint_batch", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                engine.start("Implement greet", self.plan())
        resolution, = (engine.directory / "checkpoints" / "batches").glob("*.json")
        batch = read_json(resolution)
        row = batch["rows"][0]
        manifest = Path(row["artifact"])
        value = read_json(manifest)
        value["checkpoint"]["max_age_seconds"] = False
        write_json(manifest, value)
        row["artifact_digest"] = sha256(manifest.read_bytes()).hexdigest()
        write_json(resolution, batch)
        before = resolution.read_bytes()
        self.assert_stop("evidence", "runtime_integrity", self.engine(backend).resume, engine.run["id"])
        self.assertEqual(resolution.read_bytes(), before)
        self.assertEqual(len(backend.calls), 1)
        self.assertFalse(read_json(engine.directory / "state.json")["checkpoint_batches"])

    def test_cleanup_rejects_type_changes_at_run_and_worktree_rechecks(self):
        engine = self.engine()
        engine.start("Implement greet", self.plan())
        path = engine.directory / "state.json"
        original = path.read_bytes()
        changed = read_json(path)
        changed["attempts"]["greet"] = True
        read = cleanup.read_run_state

        def change_at(target):
            count = 0

            def reread(*args):
                nonlocal count
                count += 1
                if count == target:
                    write_json(path, changed)
                return read(*args)

            return patch.object(cleanup, "read_run_state", side_effect=reread)

        with change_at(2):
            self.assert_stop("runtime_failure", "invariant", cleanup.cleanup_run, self.repo, engine.run["id"],
                             remove=True)
        path.write_bytes(original)
        with change_at(3):
            result = cleanup.cleanup_run(self.repo, engine.run["id"], remove=True, remove_ignored=True)
        self.assertEqual(result["worktree"]["status"], "blocked")
        self.assertTrue(engine.worktree.exists())
        self.assertEqual(read_json(engine.directory / "worktree-cleanup.json")["status"], "pending")

    def test_cleanup_rejects_type_change_at_checkout_authority_recheck(self):
        self.config.data["verification"]["fresh_checkout"] = True
        engine = self.engine()
        with patch.object(engine.services.finalization, "reclaim_verified_checkout"):
            engine.start("Implement greet", self.plan())
        path = engine.directory / "state.json"
        changed = read_json(path)
        changed["attempts"]["greet"] = True
        clean = cleanup.clean_checkout

        def change(*args, **kwargs):
            write_json(path, changed)
            return clean(*args, **kwargs)

        with patch.object(cleanup, "clean_checkout", side_effect=change):
            result = cleanup.cleanup_run(self.repo, engine.run["id"], remove=True, remove_ignored=True)
        checkout, = result["checkouts"]
        self.assertEqual(checkout["status"], "blocked")
        self.assertTrue(Path(checkout["recorded_worktree"]).exists())
        record = Path(checkout["artifact"]).with_name("cleanup.json")
        self.assertEqual(read_json(record)["status"], "pending")
