"""Worker repair claims follow runtime-keyed delivered obligations; closure stays candidate-bound."""
import copy
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

from harness.contracts import review_approved
from harness.recovery import run_files
from harness.util import HarnessError, read_json, write_json
from harness.review_progress import claim_gaps, delivered_worker_findings, repair_findings, required_findings
from test_engine_repairs import RecordingBackend
from test_harness import assert_stop, RepoCase, ROOT, after_role_input
from test_runtime_changes import finding, finding_key, set_review


def labels(rows):
    return [row["label"] for row in rows]


class WorkerRepairObligationsTests(RepoCase):
    def plan(self):
        return read_json(ROOT / "examples/plan.json")

    def scenario(self, *, new_finding=True, unchanged=False, reopen_old=False):
        schemas = []
        candidates = {}

        def change(backend, kwargs, packet, result):
            count = sum(call["role"] == "worker" for call in backend.calls)
            if kwargs["role"] == "worker":
                schemas.append("repair_claims" in kwargs["schema"]["properties"])
                path = kwargs["cwd"] / "hello.py"
                value = path.read_text() + f"# candidate {count}\n"
                if unchanged and count == 3:
                    value = candidates[2]
                path.write_text(value)
                candidates[count] = value
            elif kwargs["kind"] == "review":
                if count == 1:
                    set_review(result, [finding()])
                elif count == 2:
                    result.update(findings=[
                        {**finding(), "id": "second-defect"}] if new_finding else [])
                elif reopen_old:
                    # The reopened finding stays open even though the worker made no claim for it.
                    result["finding_dispositions"][finding_key(packet, "edge-case")]["status"] = "open"

        backend = RecordingBackend(change)
        return backend, schemas

    def assert_completed(self, engine, result, backend):
        self.assertEqual(self.config.data["runtime"]["max_attempts"], 5)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["attempts"], {"greet": 3})
        self.assertEqual(sum(call["role"] == "worker" for call in backend.calls), 3)
        events = [json.loads(line) for line in (engine.directory / "events.jsonl").read_text().splitlines()]
        self.assertFalse(any(row["event"] == "candidate_preflight_failed" for row in events))

    def test_partial_resolution_and_new_finding_complete_with_default_budget(self):
        backend, _ = self.scenario()
        engine = self.engine(backend)
        result = engine.start("Implement greet", self.plan())
        self.assert_completed(engine, result, backend)
        workers = [call for call in backend.calls if call["role"] == "worker"]
        self.assertEqual(labels(workers[2]["packet"]["required_findings"]), ["second-defect"])
        review = [call for call in backend.calls if call["kind"] == "review"][-1]
        self.assertEqual(labels(review["packet"]["required_findings"]), ["edge-case", "second-defect"])
        self.assertEqual([row["key"] for row in review["packet"]["required_findings"]], ["f1", "f2"])
        record = result["review_history"]["greet"][-1]
        self.assertEqual(set(record["review"]["finding_dispositions"]), {"f1", "f2"})
        # The worker claimed only its delivered finding; the review sees it under its own key.
        self.assertEqual(set(review["packet"]["repair_claims"]), {"f2"})

    def test_all_resolved_review_without_findings_is_an_approval(self):
        """No blocking finding and every row resolved: the runtime derives approval, there is no verdict to
        make it a rejection, so no worker is dispatched without a row to repair."""
        backend, schemas = self.scenario(new_finding=False)
        engine = self.engine(backend)
        result = engine.start("Implement greet", self.plan())
        self.assertEqual(result["status"], "completed")
        self.assertEqual((result["attempts"], set(result["accepted"])), ({"greet": 2}, {"greet"}))
        self.assertEqual(schemas, [False, True])
        record = result["review_history"]["greet"][-1]
        self.assertTrue(review_approved(record["review"]))
        self.assertEqual(labels(record["required_findings"]), ["edge-case"])

    def test_unchanged_candidate_retains_existing_independent_resolution(self):
        backend, _ = self.scenario(unchanged=True)
        engine = self.engine(backend)
        result = engine.start("Implement greet", self.plan())
        self.assert_completed(engine, result, backend)
        review = [call for call in backend.calls if call["kind"] == "review"][-1]
        self.assertEqual(labels(review["packet"]["required_findings"]), ["second-defect"])

    def test_compacted_delivered_source_table_expands_to_authenticated_originals(self):
        def reject_once(backend, kwargs, packet, result):
            if kwargs["kind"] == "review" and sum(call["kind"] == "review" for call in backend.calls) == 1:
                set_review(result, [
                    {**finding(), "id": f"issue-{index}"} for index in range(12)])

        backend = RecordingBackend(reject_once)
        engine = self.engine(backend)
        result = engine.start("Implement greet", self.plan())
        self.assertEqual(result["status"], "completed")
        worker = [call for call in backend.calls if call["role"] == "worker"][-1]
        self.assertIn("required_finding_sources", worker["packet"])
        self.assertTrue(all("artifact" not in row for row in worker["packet"]["required_findings"]))
        entry = [row for row in result["dispatches"] if row["role"] == "worker"][-1]
        delivered = delivered_worker_findings(engine.context, "greet", entry["id"])
        self.assertEqual([row["key"] for row in delivered], [f"f{n}" for n in range(1, 13)])
        self.assertEqual([row["finding_index"] for row in delivered], list(range(12)))
        self.assertTrue(all(row["artifact"] == result["review_history"]["greet"][0]["review_source"]["artifact"]
                            for row in delivered))

    def test_candidate_change_after_packet_stops_the_directed_worker_and_restores(self):
        backend, _ = self.scenario()
        engine = self.engine(backend)
        original = {}

        def after_second_worker(run):
            return sum(row["role"] == "worker" for row in run["dispatches"]) == 2

        def mutate():
            # The packet is built; the candidate changes before the invocation binds it.
            original["bytes"] = (engine.worktree / "hello.py").read_bytes()
            with (engine.worktree / "hello.py").open("a") as stream:
                stream.write("# changed after packet construction\n")

        change, state = after_role_input(engine, "worker", mutate, when=after_second_worker)
        with change, self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "workspace_mismatch", "candidate_changed", source={"task_id": "greet"})
        self.assertTrue(state["fired"])
        saved = read_json(engine.directory / "state.json")
        self.assertEqual(saved["attempts"], {"greet": 2})
        self.assertEqual(sum(row["role"] == "worker" for row in saved["dispatches"]), 2)
        self.assertIn("pending_directive", saved)
        self.assertEqual(sum(call["role"] == "worker" for call in backend.calls), 2)
        (engine.worktree / "hello.py").write_bytes(original["bytes"])
        result = self.engine(backend).resume(engine.run["id"])
        self.assert_completed(engine, result, backend)
        # The call binds the snapshot its packet was built on, so the delivered
        # requirements are exactly those of that snapshot.
        worker = [row for row in result["dispatches"] if row["role"] == "worker" and row.get("invoked")][-1]
        packet = read_json(Path(worker["worker_receipt"]["packet_artifact"]))
        self.assertEqual(labels(packet["required_findings"]), ["second-defect"])
        self.assertEqual(labels(required_findings(result, "greet", worker["snapshot_digest"], files=run_files(engine.context))),
                         labels(packet["required_findings"]))

    def test_worker_claim_scope_cannot_remove_reviewer_obligation(self):
        """The third worker is given only second-defect, yet every later review must answer edge-case on its own
        candidate; answered open, it is a rejection and the row goes back to the next worker."""
        backend, _ = self.scenario(reopen_old=True)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]), ("budget", "task_attempts"))
        self.assertEqual(engine.run["accepted"], {})
        workers = [call for call in backend.calls if call["role"] == "worker"]
        self.assertEqual([labels(call["packet"].get("required_findings", [])) for call in workers],
                         [[], ["edge-case"], ["second-defect"], ["edge-case"], ["edge-case"]])
        record = engine.run["review_history"]["greet"][-1]
        self.assertFalse(review_approved(record["review"]))
        opened = [key for key, value in record["review"]["finding_dispositions"].items() if value["status"] == "open"]
        row, = [item for item in record["required_findings"] if item["key"] in opened]
        self.assertEqual((row["label"], row["finding_index"]), ("edge-case", 0))

    @staticmethod
    def new_candidate(backend, kwargs):
        path = kwargs["cwd"] / "hello.py"
        path.write_text(path.read_text() + f"# candidate {sum(c['role'] == 'worker' for c in backend.calls)}\n")

    def test_more_than_sixty_open_findings_give_the_worker_the_oldest_sixty(self):
        self.config.data["runtime"]["max_attempts"] = 4

        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                self.new_candidate(backend, kwargs)
            elif kwargs["kind"] == "review":
                number = sum(call["kind"] == "review" for call in backend.calls)
                set_review(result, [{**finding(), "id": f"r{number}-{index}"} for index in range(30)])
                for row in result.get("finding_dispositions", {}).values():
                    row.update(status="open", evidence=["hello.py still has the defect"])

        backend = RecordingBackend(change)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", self.plan())
        workers = [call for call in backend.calls if call["role"] == "worker"]
        self.assertEqual([len(call["packet"].get("required_findings", [])) for call in workers], [0, 30, 60, 60])
        self.assertEqual(labels(workers[-1]["packet"]["required_findings"]),
                         [f"r{number}-{index}" for number in (1, 2) for index in range(30)])
        state = read_json(engine.directory / "state.json")
        entry = [row for row in state["dispatches"] if row["role"] == "worker"][-1]
        delivered = delivered_worker_findings(engine.context, "greet", entry["id"])
        self.assertEqual([row["key"] for row in delivered], [f"f{n}" for n in range(1, 61)])
        # Nothing stops at the count: the fourth candidate's review gets a batch of 60 of
        # its 90, rejects, and the run stops only when the task's attempts run out.
        reviews = [call for call in backend.calls if call["kind"] == "review"]
        self.assertEqual([len(call["packet"].get("required_findings", [])) for call in reviews], [0, 30, 60, 60])
        self.assertEqual((state["stop"]["kind"], state["stop"]["reason"]), ("budget", "task_attempts"))

    def test_ninety_open_findings_back_on_a_reviewed_candidate_rekey_the_shared_claims(self):
        # Candidates A, A, B, A: the second review resolves r1 on A; the third, on B,
        # reopens r1 and r2 and reports r3, so 90 findings are open when A returns.
        candidates = {}

        def change(backend, kwargs, packet, result):
            number = sum(call["role"] == "worker" for call in backend.calls)
            if kwargs["role"] == "worker":
                path = kwargs["cwd"] / "hello.py"
                candidates.setdefault("A", path.read_bytes())
                path.write_bytes(candidates["A"] + (b"# B\n" if number == 3 else b""))
                for key, claim in result.get("repair_claims", {}).items():
                    claim["summary"] = f"worker's {key}"
            elif kwargs["kind"] == "review" and number < 4:
                set_review(result, [{**finding(), "id": f"r{number}-{index}"} for index in range(30)])
                if number == 3:
                    for row in result["finding_dispositions"].values():
                        row.update(status="open", evidence=["hello.py still has the defect"])

        backend = RecordingBackend(change)
        engine = self.engine(backend)
        result = engine.start("Implement greet", self.plan())
        self.assertEqual(result["status"], "completed")
        self.assertIn("greet", result["accepted"])
        workers = [call["packet"] for call in backend.calls if call["role"] == "worker"]
        reviews = [call["packet"] for call in backend.calls if call["kind"] == "review"]
        self.assertEqual([len(packet.get("required_findings", [])) for packet in workers], [0, 30, 30, 60])
        self.assertEqual([len(packet.get("required_findings", [])) for packet in reviews], [0, 30, 60, 60])

        def rounds(*numbers):
            return [f"r{number}-{index}" for number in numbers for index in range(30)]

        # The worker gets the oldest sixty open; back on A, the review lacks only r2 and r3.
        worker = [row for row in result["dispatches"] if row["role"] == "worker"][-1]
        self.assertEqual(labels(delivered_worker_findings(engine.context, "greet", worker["id"])), rounds(1, 2))
        self.assertEqual(labels(reviews[-1]["required_findings"]), rounds(2, 3))
        # The shared r2 rows carry the worker's f31..f60 claims onto the review's f1..f30;
        # r3 reaches the review with no claim, and the review still disposes of all sixty.
        self.assertEqual({key: claim["summary"] for key, claim in reviews[-1]["repair_claims"].items()},
                         {f"f{n}": f"worker's f{n + 30}" for n in range(1, 31)})
        self.assertTrue(read_json(engine.directory / "preflight/greet/4/result.json")["passed"])
        approval = result["review_history"]["greet"][-1]
        self.assertEqual(set(approval["review"]["finding_dispositions"]), {f"f{n}" for n in range(1, 61)})
        self.assertEqual(required_findings(result, "greet", approval["snapshot_digest"], files=run_files(engine.context)), [])
        # r1, reopened on B, stays on the repair list: its resolution holds only on A.
        self.assertEqual(labels(repair_findings(result, "greet", files=run_files(engine.context))), rounds(1))

    def test_not_checked_keeps_repair_status_and_open_reopens(self):
        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                self.new_candidate(backend, kwargs)
            elif kwargs["kind"] == "review":
                number = sum(call["kind"] == "review" for call in backend.calls)
                if number == 1:
                    set_review(result, [{**finding(), "id": name} for name in "AB"])
                elif number == 2:
                    # Resolves A and B, and reports C.
                    set_review(result, [{**finding(), "id": "C"}])
                elif number == 3:
                    # A rejection that leaves A unchecked; B is still wrong, so it stays open on its key.
                    result["finding_dispositions"][finding_key(packet, "A")] = {"status": "not_checked", "evidence": []}
                    result["finding_dispositions"][finding_key(packet, "B")] = {
                        "status": "open", "evidence": ["hello.py still has defect B"]}
                    set_review(result)

        backend = RecordingBackend(change)
        result = self.engine(backend).start("Implement greet", self.plan())
        self.assertEqual(result["status"], "completed")
        workers = [call for call in backend.calls if call["role"] == "worker"]
        self.assertEqual([labels(call["packet"].get("required_findings", [])) for call in workers],
                         [[], ["A", "B"], ["C"], ["B"]])
        # Each new candidate is still checked against every earlier finding.
        reviews = [call for call in backend.calls if call["kind"] == "review"]
        self.assertEqual([labels(call["packet"].get("required_findings", [])) for call in reviews],
                         [[], ["A", "B"], ["A", "B", "C"], ["A", "B", "C"]])

    def test_external_citations_never_become_candidate_repair_paths(self):
        delivered = [{"key": "f1", "review_dispatch_id": "review", "finding_index": 0}]
        result = {"evidence": ["/outside/original.log"], "repair_claims": {"f1": {
            "summary": "Changed the candidate and retained the original log", "evidence_paths": ["hello.py"]}}}
        snapshot = {"files": {"hello.py": "digest"}}
        self.assertEqual(claim_gaps(result, delivered, snapshot), [])
        result["repair_claims"]["f1"]["evidence_paths"] = ["/outside/original.log"]
        # A gap names its finding by identity: the worker's key means nothing outside its dispatch.
        self.assertEqual(claim_gaps(result, delivered, snapshot),
                         [{"code": "repair_evidence_outside_candidate", "review_dispatch_id": "review", "finding_index": 0,
                           "path": "/outside/original.log"}])
        del result["repair_claims"]
        self.assertEqual(claim_gaps(result, delivered, snapshot),
                         [{"code": "repair_claim_missing", "review_dispatch_id": "review", "finding_index": 0}])

    def interrupted_preflight(self):
        backend, _ = self.scenario()
        engine = self.engine(backend)
        original = engine.services.tasks.continue_task

        def interrupt():
            if engine.run["attempts"]["greet"] == 3:
                raise KeyboardInterrupt("saved third candidate before preflight")
            return original()

        with patch.object(engine.services.tasks, "continue_task", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                engine.start("Implement greet", self.plan())
        self.assertEqual(engine.run["pending_task"]["stage"], "verifying")
        return engine, backend

    def test_recovery_reuses_saved_delivered_list_without_extra_worker(self):
        engine, backend = self.interrupted_preflight()
        worker = [row for row in engine.run["dispatches"] if row["role"] == "worker"][-1]
        packet_path = Path(worker["worker_receipt"]["packet_artifact"])
        before = packet_path.read_bytes()
        delivered = delivered_worker_findings(engine.context, "greet", worker["id"])
        resumed = self.engine(backend)
        result = resumed.resume(engine.run["id"])
        self.assert_completed(resumed, result, backend)
        # The same published packet maps the worker's claims after the interruption.
        self.assertEqual(packet_path.read_bytes(), before)
        self.assertEqual(delivered_worker_findings(resumed.context, "greet", worker["id"]), delivered)
        review = [call for call in backend.calls if call["kind"] == "review"][-1]
        self.assertEqual(review["packet"]["repair_claims"],
                         {finding_key(review["packet"], "second-defect"): read_json(
                             Path(worker["worker_receipt"]["artifact"]))["repair_claims"]["f1"]})

    def test_a_damaged_ledger_copy_fails_its_preflight_without_converting_its_claims(self):
        """The saved worker result gains a claim under a key its worker was never delivered, citing a path outside
        the candidate: the copy differs from its original, so the preflight records that failure alone and the
        rework completes; nothing reads the copy's claims."""
        engine, backend = self.interrupted_preflight()
        state_path = engine.directory / "state.json"
        saved = read_json(state_path)
        claims = saved["pending_task"]["worker_result"]["repair_claims"]
        self.assertNotIn("f99", claims)
        claims["f99"] = {"summary": "not in the delivered packet", "evidence_paths": ["missing.py"]}
        write_json(state_path, saved)
        before = len(backend.calls)
        resumed = self.engine(backend)
        result = resumed.resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["attempts"], {"greet": 4})
        self.assertEqual([call["role"] for call in backend.calls[before:] if call["role"] != "commander"],
                         ["worker", "reviewer", "reviewer"])
        report = read_json(resumed.directory / "preflight" / "greet" / "3" / "result.json")
        self.assertFalse(report["passed"])
        self.assertEqual([failure["code"] for failure in report["failures"]], ["worker_source_invalid"])

    def test_missing_tampered_or_rebound_delivered_evidence_blocks_recovery(self):
        engine, backend = self.interrupted_preflight()
        state_path = engine.directory / "state.json"
        saved = read_json(state_path)
        worker = next(row for row in reversed(saved["dispatches"]) if row["role"] == "worker")
        intent = copy.deepcopy(worker["worker_receipt"])
        packet_path, schema_path = Path(intent["packet_artifact"]), Path(intent["schema_artifact"])
        packet_bytes, schema_bytes = packet_path.read_bytes(), schema_path.read_bytes()
        source_artifact = Path(saved["review_history"]["greet"][-1]["review_source"]["artifact"])
        source_bytes = source_artifact.read_bytes()
        calls = len(backend.calls)
        for mode in ("missing_artifact", "bytes", "symlink", "index", "label", "source_bytes",
                     "capacity", "schema_keys"):
            with self.subTest(mode=mode):
                state = read_json(state_path)
                entry = next(row for row in state["dispatches"] if row["id"] == worker["id"])
                entry["worker_receipt"] = copy.deepcopy(intent)
                if packet_path.is_symlink():
                    packet_path.unlink()
                packet_path.write_bytes(packet_bytes)
                schema_path.write_bytes(schema_bytes)
                source_artifact.write_bytes(source_bytes)
                packet, schema = read_json(packet_path), read_json(schema_path)
                if mode == "missing_artifact":
                    packet_path.unlink()
                elif mode == "bytes":
                    packet_path.write_bytes(packet_bytes + b" ")
                elif mode == "source_bytes":
                    source_artifact.write_bytes(source_bytes + b" ")
                elif mode == "symlink":
                    other = packet_path.with_name("other-packet.json")
                    other.write_bytes(packet_bytes)
                    packet_path.unlink()
                    packet_path.symlink_to(other)
                else:
                    # Rebind consistent digests: only the delivered identity check can object.
                    if mode == "index":
                        packet["required_findings"][0]["finding_index"] = 5
                    elif mode == "label":
                        packet["required_findings"][0]["label"] = "invented"
                    elif mode == "capacity":
                        packet["required_findings"] *= 61
                    else:
                        schema["properties"]["repair_claims"]["required"] = ["f2"]
                    write_json(packet_path, packet)
                    write_json(schema_path, schema)
                    for field, path in (("packet", packet_path), ("schema", schema_path)):
                        entry["worker_receipt"][field + "_artifact_digest"] = hashlib.sha256(path.read_bytes()).hexdigest()
                write_json(state_path, state)
                with self.assertRaises(HarnessError):
                    self.engine(backend).resume(engine.run["id"])
                self.assertEqual(len(backend.calls), calls)
                self.assertEqual(read_json(state_path)["accepted"], {})
