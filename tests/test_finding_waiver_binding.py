"""Committed dispatches bind applicable waivers and recovery checks their source."""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from harness import finding_waivers, ledger_shapes, review_progress, stops
from harness.continuation import _write
from harness.finalization import validate_result
from harness.recovery import run_files
from harness.util import HarnessError, read_json, write_json
import test_harness as fixtures
import test_derived_approval as derived
import test_review_batches as batches
from test_dispatch_local_keys import index_records


class FindingWaiverBindingTests(fixtures.RepoCase):
    def registered(self):
        self.config.data["runtime"]["max_attempts"] = 1
        backend = batches.scripted([2])
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as stopped:
            engine.start("Implement greet", batches.plan())
        self.assertEqual(stops.of(stopped.exception)["reason"], "task_attempts")
        run = engine.run
        self.assertEqual(run["finding_waivers"], [])
        self.assertTrue(all("finding_waivers" not in row for row in run["dispatches"]))
        source, = run["review_history"]["greet"]
        record = {"run_id": run["id"], "sequence": 1, "scope": "greet",
                  "dispatch_count": len(run["dispatches"]), "reason": "Owner permits this failure",
                  "findings": [{"review_dispatch_id": source["dispatch_id"], "finding_index": 0}]}
        row = _write(engine.context, finding_waivers.CATEGORY, record)
        with engine.context.publish():
            run["finding_waivers"].append(row)
        return engine, backend, row

    def test_never_binds_prepared_or_local_verification_and_binds_before_model_call(self):
        old, backend, waiver = self.registered()
        run_id = old.run["id"]
        paused = self.engine(backend).resume(run_id, no_dispatch=True, **self.raise_resume_limits({"task_attempts.greet": 2}))
        self.assertTrue(all("finding_waivers" not in row for row in paused["dispatches"]))
        seen = []

        def invoked(backend, kwargs, packet):
            ledger = read_json(kwargs["run_path"])
            saved = next(row for row in ledger["dispatches"] if row["id"] == kwargs["job"].name)
            self.assertIs(saved["invoked"], True)
            self.assertEqual([row["id"] for row in packet["finding_waivers"]], [waiver["id"]])
            if saved["kind"] in ("implement", "review"):
                self.assertEqual([row["finding_index"] for row in packet["required_findings"]], [1])
            seen.append((saved["kind"], saved["finding_waivers"]))

        backend.before_result = invoked
        engine = self.engine(backend)
        failure = OSError("injected worker input write failure")
        with patch.object(engine.services.worker_receipts, "publish_inputs", side_effect=failure):
            with self.assertRaises(OSError) as caught:
                engine.resume(run_id)
        self.assertIs(caught.exception, failure)
        self.assertEqual(engine.run["stop"]["reason"], "io")
        prepared = engine.run["dispatches"][-1]
        self.assertIs(prepared["invoked"], False)
        self.assertNotIn("finding_waivers", prepared)

        finished = self.engine(backend).resume(run_id)
        self.assertEqual(finished["status"], "completed")
        self.assertEqual(seen, [(kind, [waiver["id"]]) for kind in ("decide", "implement", "review", "final_review")])
        self.assertTrue(all("finding_waivers" not in row for row in finished["dispatches"]
                            if row["role"] == "verification"))
        self.engine().load_run(run_id)

    def test_frozen_waiver_identity_is_checked_even_with_rebound_request_bytes(self):
        engine, backend, _ = self.registered()
        self.engine(backend).resume(engine.run["id"], **self.raise_resume_limits({"task_attempts.greet": 2}))
        run = read_json(engine.directory / "state.json")
        review = next(item for item in reversed(run["dispatches"]) if item.get("kind") == "review")
        files = run_files(engine.context)
        request = review_progress.frozen_request(run, review["id"], files=files)
        request["input"]["packet"].pop("finding_waivers")
        reference = review["review_request"]
        artifact = Path(reference["artifact"])
        write_json(artifact, request)
        reference["artifact_digest"] = sha256(artifact.read_bytes()).hexdigest()
        with self.assertRaises(HarnessError) as failure:
            review_progress.frozen_request(run, review["id"], files=files)
        self.assertEqual(stops.of(failure.exception)["reason"], "runtime_integrity")

    def test_frozen_order_is_grouped_but_round_uses_ledger_order(self):
        scopes = ["final", "Final", "greet", "Final"]
        registrations = [{"id": f"waiver-{i}", "scope": scope, "dispatch_count": 0,
                          "findings": [{"finding_index": i, "review_dispatch_id": "source"}]}
                         for i, scope in enumerate(scopes)]
        ids = [row["id"] for row in registrations]
        entry = {"id": "review", "kind": "final_review", "invoked": True, "finding_waivers": ids}
        run = {"tasks": [{"id": "Final"}, {"id": "greet"}], "finding_waivers": registrations, "dispatches": [entry]}
        views = [{"id": row["id"], "scope": row["scope"], "reason": "permitted",
                  "findings": [{**row["findings"][0], "label": "label", "location": "source.py", "message": "failure",
                                "basis": {"kind": "goal", "ref": "", "quote": "reference"}}]}
                 for row in finding_waivers.packet_order(run, registrations)]
        self.assertEqual([row["id"] for row in views], [ids[i] for i in (1, 3, 2, 0)])
        finding_waivers.require_frozen(run, 0, {"finding_waivers": views})
        self.assertEqual(review_progress.bound_deduction(run, "Final", "review")[0], (ids[1], ids[3]))
        self.assertEqual(review_progress.bound_deduction(run, "final", "review")[0], (ids[0],))
        bad_scope = {**views[0], "scope": "final"}
        for packet_rows in (views[::-1], views[1:], [*views, views[-1]], [bad_scope, *views[1:]],
                            [*views, {**views[-1], "id": "unbound"}]):
            with self.subTest(packet_rows=packet_rows), self.assertRaises(HarnessError):
                finding_waivers.require_frozen(run, 0, {"finding_waivers": packet_rows})
        for bad_ids in (ids[::-1], ids[:-1], [*ids, ids[-1]], [*ids, "unbound"]):
            entry["finding_waivers"] = bad_ids
            with self.subTest(ids=bad_ids), self.assertRaises(HarnessError):
                finding_waivers.require_frozen(run, 0, {"finding_waivers": views})

    def test_same_candidate_series_counts_only_batches_with_its_bound_waivers(self):
        self.config.data["runtime"]["max_attempts"] = 10

        def reject_second_batch(backend, kwargs, packet, result, number):
            if number == 6:
                batches.set_review(result, [{**batches.finding(), "id": "permitted"}])

        backend = batches.scripted([20, 20, 20, 10], reject_second_batch)
        engine = self.engine(backend)
        rejected, reached = fixtures.crash_after_save(
            engine, lambda run: len(run.get("review_history", {}).get("greet", [])) == 6)
        with rejected, self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", batches.plan())
        self.assertTrue(reached["fired"])
        run = engine.run
        first_approval, rejection = run["review_history"]["greet"][-2:]
        registered = engine.waive(run["id"], {
            "scope": "greet", "reason": "Owner permits this failure",
            "findings": [{"review_dispatch_id": rejection["dispatch_id"], "finding_index": 0}],
        })
        self.assertTrue(registered["rereview_expected"])
        waiver = registered["waiver"]
        digest = rejection["snapshot_digest"]

        engine = self.engine(backend)
        approved, reached = fixtures.crash_after_save(engine, lambda run: "pending_acceptance" in run)
        with approved, self.assertRaises(KeyboardInterrupt):
            engine.resume(run["id"])
        self.assertTrue(reached["fired"])
        history = engine.run["review_history"]["greet"]
        last_approval = history[-1]
        self.assertEqual({row["attempt"] for row in history[-4:]}, {rejection["attempt"]})
        self.assertEqual({row["snapshot_digest"] for row in history[-4:]}, {digest})
        reviews = batches.calls(backend, kind="review")
        self.assertEqual(batches.sizes(reviews[-2:]), [60, 10])
        self.assertEqual({row["label"] for record in history[-2:] for row in record["required_findings"]},
                         {row["label"] for record in (first_approval, rejection) for row in record["required_findings"]})
        for packet in (call["packet"] for call in reviews[-2:]):
            latest = packet["latest_prior_review"]
            self.assertEqual(latest["review_source"], rejection["review_source"])
            self.assertEqual(latest["batch_count"], 2)
        self.assertEqual([row["dispatch_id"] for row in index_records(reviews[-1]["packet"])],
                         [row["dispatch_id"] for row in history[:-1]])
        self.assertEqual(engine.run["pending_acceptance"]["review_source"], last_approval["review_source"])
        worker = engine.services.packets.runtime_packet({}, role="worker", kind="implement", task_id="greet")
        self.assertEqual(worker["latest_prior_review"]["review_source"], last_approval["review_source"])
        self.assertEqual(worker["latest_prior_review"]["batch_count"], 2)
        progress = review_progress.verify_history(engine.run, "greet", files=run_files(engine.context))
        self.assertEqual([step.round_key for step in progress.steps[-4:]],
                         [(digest, ())] * 2 + [(digest, (waiver["id"],))] * 2)

    def test_source_only_record_keeps_its_dispatch_waiver_binding(self):
        old, backend, waiver = self.registered()

        def malformed_second_review(backend, kwargs, packet, result):
            if kwargs["kind"] == "review" and len(batches.calls(backend, kind="review")) == 2:
                result.pop("summary")

        backend.change = malformed_second_review
        engine = self.engine(backend)
        run_id = old.run["id"]
        with derived.task_review_before_judgment(backend, 2), self.assertRaises(KeyboardInterrupt):
            engine.resume(run_id, **self.raise_resume_limits({"task_attempts.greet": 2}))
        pending = deepcopy(engine.run["pending_task"])
        hello = engine.worktree / "hello.py"
        candidate = hello.read_bytes()
        hello.write_bytes(candidate + b"# changed candidate\n")
        engine = self.engine(backend)
        invalidated, reached = fixtures.crash_after_save(
            engine, lambda run: len(run["review_history"]["greet"]) == 2)
        with invalidated, self.assertRaises(KeyboardInterrupt):
            engine.resume(run_id)
        self.assertTrue(reached["fired"])
        hello.write_bytes(candidate)
        run = engine.run
        original, kept = run["review_history"]["greet"]
        self.assertEqual(kept["status"], "invalidated")
        self.assertNotIn("review", kept)
        # Reuse the candidate identity for projection so waiver binding alone determines relevance.
        with engine.context.publish():
            run["pending_task"] = pending
        packets = engine.services.packets
        before = packets.runtime_packet({}, role="reviewer", kind="review", task_id="greet")
        self.assertEqual(before["latest_prior_review"]["review_source"], original["review_source"])
        self.assertEqual([row["dispatch_id"] for row in index_records(before)],
                         [original["dispatch_id"], kept["dispatch_id"]])

        withdrawal = _write(engine.context, finding_waivers.CATEGORY, {
            "run_id": run_id, "sequence": 2, "dispatch_count": len(run["dispatches"]), "withdraws": waiver["id"],
        })
        with engine.context.publish():
            run["finding_waivers"].append(withdrawal)
        after = packets.runtime_packet({}, role="reviewer", kind="review", task_id="greet")
        self.assertEqual(after["latest_prior_review"]["review_source"], kept["review_source"])
        self.assertEqual(after["latest_prior_review"]["batch_count"], 1)

    def test_completed_identity_uses_only_approvals_with_current_final_deduction(self):
        run = {"status": "completed", "expected_head": "commit", "worktree": "/worktree",
               "config_snapshot": {"verification": {"fresh_checkout": False}},
               "result": {"commit": "commit", "tree": "tree", "snapshot_digest": "same",
                          "verification_mode": "run_worktree", "attempts": [2], "finding_waivers": ["waiver"],
                          "ignored_files": {"status": "observed", "worktree": "/worktree",
                                            "observed_at": "2026-12-01T00:00:00Z", "entries": [],
                                            "entry_count": 0, "omitted_count": 0}},
               "finding_waivers": [{"id": "waiver", "scope": "final", "findings": [
                   {"review_dispatch_id": "reported", "finding_index": 0}]}],
               "dispatches": [{"id": "old"}, {"id": "current", "finding_waivers": ["waiver"]}],
               "final_history": [
                   {"status": "approved", "snapshot_digest": "same", "head": "commit", "tree": "tree",
                    "attempt": number, "review_source": {"dispatch_id": ident}}
                   for number, ident in enumerate(("old", "current"), 1)]}
        validate_result(run)
        run["result"]["attempts"] = [1, 2]
        with self.assertRaises(HarnessError):
            validate_result(run)
        run["result"]["attempts"] = [2]
        run["result"]["finding_waivers"] = []
        with self.assertRaises(HarnessError):
            validate_result(run)

    def test_load_refuses_tampered_files_and_ledger_only_checks_keep_scope(self):
        engine, _, waiver = self.registered()
        path = engine.directory / "state.json"
        original = read_json(path)
        wrong = deepcopy(original)
        wrong["finding_waivers"][0]["reason"] = "Changed statement"
        self.assertEqual(set(ledger_shapes.by_scope(wrong)), {"greet"})
        write_json(path, wrong)
        with self.assertRaises(HarnessError) as bad_row:
            self.engine().load_run(original["id"])
        self.assertEqual(stops.of(bad_row.exception)["reason"], "load_integrity")

        write_json(path, original)
        with open(waiver["artifact"], "a") as record:
            record.write("\n")
        self.assertEqual(ledger_shapes.by_scope(original), {})
        with self.assertRaises(HarnessError) as bad_file:
            self.engine().load_run(original["id"])
        self.assertEqual(stops.of(bad_file.exception)["reason"], "load_integrity")
