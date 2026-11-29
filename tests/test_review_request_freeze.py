"""A review dispatch freezes its request: every judgment of its original reads request.json (design 1, 3.3)."""
from contextlib import contextmanager, nullcontext
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
from unittest.mock import patch

from harness import contracts, stops
from harness.contracts import review_approved
from harness.adapters import UndecodableOutput
from harness.finalization import FinalAcceptance
from harness.packets import PacketBuilder
from harness.receipts import ResultReceipts
from harness.recovery import run_files
import harness.review_progress as progress   # by attribute: the runtime's own readers, whatever they are
from harness.task_lifecycle import TaskLifecycle
from harness.util import EvidenceError, HarnessError, dump, read_json, write_json
from git_isolation import fixture_git
from test_harness import ROOT, RepoCase
import test_final_attempt_switch as switch   # by module: a TestCase imported by name is collected again here
import test_return_settlement as settlement
import test_review_batches as batches
from test_runtime_changes import ScriptedBackend, finding

TASK_KEY = "reviewer:review:greet"
FINAL_KEY = "reviewer:final_review:final"
KEYS = {"review": TASK_KEY, "final_review": FINAL_KEY}
# What review_schema computes while it is patched in: a contract no returned review satisfies.
ANOTHER_REVIEW = {**contracts.REVIEW, "properties": {**contracts.REVIEW["properties"], "frozen_probe": {"type": "string"}},
                  "required": [*contracts.REVIEW["required"], "frozen_probe"]}
# A claude terminal whose result no strict decoder reads as an object.
UNDECODABLE = b'{"type":"result","result":"broken"}'


@contextmanager
def until_settled(engine, key):
    """While ``key``'s receipt waits in ``engine``'s ledger, computing a review contract or projecting a packet raises,
    except inside the whole-run estimate: a gate that judges nothing and prepares no call. Yields the names called in
    that window and, for each estimate, whether the receipt still waited."""
    seen, estimates, estimating = [], [], []

    def waiting():
        return key in engine.context.run.get("review_receipts", {})

    def guarded(name, original):
        def call(*args, **kwargs):
            if waiting() and not estimating:
                seen.append(name)
                raise HarnessError(f"{name} before the returned review was settled",
                                   stop=stops.make("runtime_failure", "invariant"))
            return original(*args, **kwargs)
        return call

    def estimated(service, *args, **kwargs):
        estimates.append(waiting())
        estimating.append(True)
        try:
            return estimate(service, *args, **kwargs)
        finally:
            estimating.pop()
    estimate = PacketBuilder.final_context_capacity
    with patch("harness.receipts.review_schema", guarded("review_schema", contracts.review_schema)), \
            patch("harness.packets.review_schema", guarded("review_schema", contracts.review_schema)), \
            patch.object(PacketBuilder, "runtime_packet", guarded("runtime_packet", PacketBuilder.runtime_packet)), \
            patch.object(PacketBuilder, "final_context_capacity", estimated):
        yield seen, estimates


class FirstReview(ScriptedBackend):
    """The first review of ``kind`` returns ``original``: "array" a JSON array, "undecodable" bytes no strict decoder
    reads (UndecodableOutput). ``during`` runs inside that call, once its request.json is published."""

    def __init__(self, kind, original, during=None, change=None):
        super().__init__(change)
        self.kind, self.original, self.during = kind, original, during

    def invoke(self, **kwargs):
        first = kwargs["kind"] == self.kind and not batches.calls(self, kind=self.kind)
        result = super().invoke(**kwargs)
        if not first:
            return result
        if self.during:
            self.during(kwargs["job"] / "request.json")
        if self.original == "array":
            return []
        path = kwargs["job"] / "response.json"
        path.write_text('{"summary": "approve", "summary": "request changes"}')
        raise UndecodableOutput(path, path.read_bytes(), "duplicate key")


def damaged(request, damage):
    """Delete or change a published request.json."""
    if damage == "missing":
        request.unlink()
    else:
        request.write_bytes(request.read_bytes() + b"\n")


def before_recording_invalid():
    """Stop once before a returned review is recorded invalid; its receipt stays."""
    original, raised = ResultReceipts.record_invalid, []

    def interrupt(service, key, *args, **kwargs):
        if key.startswith("reviewer:") and not raised:
            raised.append(True)
            raise KeyboardInterrupt()
        return original(service, key, *args, **kwargs)
    return patch.object(ResultReceipts, "record_invalid", autospec=True, side_effect=interrupt)


def model_calls(backend):
    return len(backend.calls()) if callable(backend.calls) else len(backend.calls)


def review_entry(saved, ident):
    return next(entry for entry in saved["dispatches"] if entry["id"] == ident)


def unstopped(saved):
    """A ledger without what settling a stop writes: the run's status, stop and store revision, and the error text
    it leaves on a dispatch entry."""
    result = {key: value for key, value in saved.items() if key not in ("status", "stop", "store_revision")}
    result["dispatches"] = [{key: value for key, value in entry.items() if key != "error"} for entry in saved["dispatches"]]
    return result


def normalized(saved):
    """``unstopped`` as JSON bytes with sorted keys: unlike dict equality, it tells false from 0 and true from 1."""
    return json.dumps(unstopped(saved), sort_keys=True).encode("utf-8")


def estimated_stop(saved):
    """``normalized`` without what a resume stopped by the whole-run estimate writes besides its stop: the
    configuration it adopted and the estimate's report."""
    return normalized({key: value for key, value in saved.items() if key not in ("config_snapshot", "context_capacity")})


def judged(result, kind):
    """What a run concludes from ``kind``'s review: its end, the judged record's status, review and mapping, and the
    accepted tasks."""
    record = (result["review_history"]["greet"] if kind == "review" else result["final_history"])[-1]
    return result["status"], record.get("status"), record["review"], record["required_findings"], sorted(result["accepted"])


def recomputed_elsewhere(owner, name, kind=None):
    """While ``owner.name`` runs (only for ``kind``, when given), review_schema computes another contract; a frozen
    judgment never reads it."""
    original = getattr(owner, name)

    def judged(service, *args, **kwargs):
        if kind is not None and args[0] != kind:
            return original(service, *args, **kwargs)
        with patch.object(contracts, "REVIEW", ANOTHER_REVIEW):
            return original(service, *args, **kwargs)
    return patch.object(owner, name, autospec=True, side_effect=judged)


def before_task_judgment():
    return patch.object(ResultReceipts, "finish_review_receipt", side_effect=KeyboardInterrupt)


def before_final_judgment():
    """Stop once before the first whole-run review receipt is judged; the returned receipt stays."""
    original, raised = ResultReceipts.finish_review_receipt, []

    def interrupt(service, key, *rest):
        if key == FINAL_KEY and not raised:
            raised.append(True)
            raise KeyboardInterrupt()
        return original(service, key, *rest)
    return patch.object(ResultReceipts, "finish_review_receipt", autospec=True, side_effect=interrupt)


def stop_of(engine):
    saved = batches.state(engine)
    return saved, batches.stop_of(saved)


class FrozenTaskReviewTests(RepoCase):
    def returned(self, backend, plan=None, goal="Implement greet"):
        """The task review returns and the run stops before it is judged; the receipt stays."""
        engine = self.engine(backend)
        with before_task_judgment(), self.assertRaises(KeyboardInterrupt):
            engine.start(goal, plan or batches.plan())
        saved = batches.state(engine)
        self.assertIn("artifact_digest", saved["review_receipts"][TASK_KEY])
        return engine, saved

    def test_replay_judges_the_frozen_contract_and_the_asset_gate_still_stands(self):
        """Case 4: the replay reads request.json; it computes no contract, projects no packet and calls no model."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        rules = Path(folder.name) / "RULES.md"
        shutil.copyfile(ROOT / "shared" / "RULES.md", rules)
        self.config.data["shared"]["rules"] = str(rules)
        backend = ScriptedBackend()
        engine, saved = self.returned(backend)
        reviews = len(batches.calls(backend, kind="review"))
        raw = rules.read_bytes()
        rules.write_bytes(raw + b"\nA rule added after the review returned.\n")
        state = (engine.directory / "state.json").read_bytes()
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"])
        self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]),
                         ("config_mismatch", "shared_assets"))
        self.assertEqual((engine.directory / "state.json").read_bytes(), state)
        rules.write_bytes(raw)
        resumed = self.engine(backend)
        with until_settled(resumed, TASK_KEY) as (seen, _):
            result = resumed.resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual((seen, len(batches.calls(backend, kind="review"))), ([], reviews))
        receipt = saved["review_receipts"][TASK_KEY]
        record, = result["review_history"]["greet"]
        self.assertEqual((record["dispatch_id"], review_approved(record["review"])), (receipt["dispatch_id"], True))
        entry = next(d for d in result["dispatches"] if d["id"] == receipt["dispatch_id"])
        request = engine.directory / "dispatches" / entry["id"] / "request.json"
        self.assertEqual(entry["review_request"], {"artifact": str(request),
                                                   "artifact_digest": hashlib.sha256(request.read_bytes()).hexdigest()})
        self.assertEqual(receipt["review_request"], entry["review_request"])

    def test_a_changed_or_missing_frozen_request_stops_and_keeps_the_receipt(self):
        backend = ScriptedBackend()
        engine, saved = self.returned(backend)
        calls = len(backend.calls)
        request = Path(saved["review_receipts"][TASK_KEY]["review_request"]["artifact"])
        raw = request.read_bytes()
        for damage in ("changed", "missing"):
            with self.subTest(damage=damage):
                if damage == "changed":
                    request.write_bytes(raw + b"\n")
                else:
                    request.unlink()
                with self.assertRaises(HarnessError):
                    self.engine(backend).resume(engine.run["id"])
                stopped, stop = stop_of(engine)
                self.assertEqual(stop, ("evidence", "runtime_integrity"))
                self.assertEqual(stopped["review_receipts"], saved["review_receipts"])
                self.assertNotIn("greet", stopped["review_history"])
                self.assertEqual(len(backend.calls), calls)
                request.write_bytes(raw)
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(batches.calls(backend, kind="review")), 1)

    def test_a_receipt_and_entry_naming_different_requests_stop_and_keep_the_receipt(self):
        """The receipt's reference is bound with its dispatch entry's: either side damaged stops before any judgment."""
        backend = ScriptedBackend()
        engine, saved = self.returned(backend)
        path, calls = engine.directory / "state.json", len(backend.calls)
        ident, reference = (saved["review_receipts"][TASK_KEY][field] for field in ("dispatch_id", "review_request"))
        for side in ("receipt", "entry"):
            for value in ([], {**reference, "artifact_digest": "0" * 64}):
                with self.subTest(side=side, value=value):
                    tampered = copy.deepcopy(saved)
                    holder = tampered["review_receipts"][TASK_KEY] if side == "receipt" else review_entry(tampered, ident)
                    holder["review_request"] = value
                    write_json(path, tampered)
                    with self.assertRaises(HarnessError):
                        self.engine(backend).resume(engine.run["id"])
                    stopped, stop = stop_of(engine)
                    self.assertEqual(stop, ("evidence", "runtime_integrity"))
                    self.assertEqual(unstopped(stopped), unstopped(tampered))
                    self.assertEqual(len(backend.calls), calls)
        write_json(path, saved)
        self.assertEqual(self.engine(backend).resume(engine.run["id"])["status"], "completed")

    def test_an_invalid_dispatch_is_read_by_its_id_alone(self):
        """A review recorded invalid has no record naming it; its frozen request is read by the dispatch ID alone."""
        engine = self.engine(FirstReview("review", "array"))
        result = engine.start("Implement greet", batches.plan())
        self.assertEqual(result["status"], "completed")
        invalid, redo = [entry for entry in result["dispatches"] if entry.get("kind") == "review"]
        self.assertEqual((invalid["status"], redo["retry_of"]), ("invalid", invalid["id"]))
        self.assertNotIn(invalid["id"], [record["dispatch_id"] for record in result["review_history"]["greet"]])
        request = progress.frozen_request(result, invalid["id"], files=run_files(engine.context))
        self.assertEqual(request, read_json(Path(invalid["review_request"]["artifact"])))
        self.assertEqual((request["input"]["dispatch_id"], request["input"]["kind"]), (invalid["id"], "review"))

    def test_a_boolean_finding_index_is_not_the_delivered_row(self):
        """Python equality takes False for 0 and True for 1: a saved batch whose index became a JSON boolean stops the
        replay, and nothing of it reaches the history."""
        backend = batches.scripted([2])
        engine = self.engine(backend)
        original, raised = ResultReceipts.finish_review_receipt, []

        def second_returned(service, key):
            if len(batches.calls(backend, kind="review")) == 2 and not raised:
                raised.append(True)
                raise KeyboardInterrupt()
            return original(service, key)
        with patch.object(ResultReceipts, "finish_review_receipt", autospec=True, side_effect=second_returned), \
                self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", batches.plan())
        saved = batches.state(engine)
        self.assertEqual([row["finding_index"] for row in saved["pending_task"]["required_findings"]], [0, 1])
        path, calls = engine.directory / "state.json", len(backend.calls)
        for position, value in ((0, False), (1, True)):
            with self.subTest(finding_index=value):
                tampered = copy.deepcopy(saved)
                tampered["pending_task"]["required_findings"][position]["finding_index"] = value
                write_json(path, tampered)
                with self.assertRaises(HarnessError):
                    self.engine(backend).resume(engine.run["id"])
                stopped, stop = stop_of(engine)
                self.assertEqual(stop, ("evidence", "runtime_integrity"))
                self.assertEqual(normalized(stopped), normalized(tampered))
                self.assertEqual(len(backend.calls), calls)
        write_json(path, saved)
        self.assertEqual(self.engine(backend).resume(engine.run["id"])["status"], "completed")

    def test_a_changed_candidate_keeps_the_original_judged_under_its_frozen_contract(self):
        backend = ScriptedBackend()
        engine, saved = self.returned(backend)
        with (engine.worktree / "hello.py").open("a") as stream:
            stream.write("# operator edit\n")
        with recomputed_elsewhere(TaskLifecycle, "invalidated_review"):
            result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        record = result["review_history"]["greet"][0]
        self.assertEqual((record["status"], record["dispatch_id"]),
                         ("invalidated", saved["review_receipts"][TASK_KEY]["dispatch_id"]))
        self.assertTrue(review_approved(record["review"]))
        self.assertNotIn("validation_error", record)

    def test_a_path_indexed_changed_files_list_is_read_back_whole_from_the_frozen_index(self):
        """Case 5: the frozen packet names changed_files by its index; the request returns the complete list."""
        (self.repo / "legacy").mkdir()
        names = [f"legacy/{number:03}-" + "x" * 100 + ".md" for number in range(60)]
        for name in names:
            (self.repo / name).write_text("historical document\n")
        fixture_git(self.repo, "add", "legacy")
        fixture_git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false",
                    "commit", "-m", "old documents")
        plan = batches.plan()
        plan["tasks"][0]["allowed_paths"].append("legacy/**")

        def remove(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                for name in names:
                    (kwargs["cwd"] / name).unlink()

        backend = ScriptedBackend(remove)
        engine, saved = self.returned(backend, plan, "Replace legacy docs")
        receipt = saved["review_receipts"][TASK_KEY]
        packet = read_json(Path(receipt["review_request"]["artifact"]))["input"]["packet"]
        self.assertEqual(set(packet["changed_files"]), {"path_index"})
        index = Path(packet["path_evidence_indexes"][packet["changed_files"]["path_index"]]["artifact"])
        files, ident = run_files(engine.context), receipt["dispatch_id"]
        request = progress.frozen_request(saved, ident, files=files)
        self.assertEqual(sorted(request["input"]["packet"]["changed_files"]), sorted([*names, "hello.py"]))
        progress.require_frozen_rows(request, saved["pending_task"]["required_findings"], dispatch_id=ident)
        raw = index.read_bytes()
        for damage in ("changed", "missing", "mapping"):
            with self.subTest(damage=damage):
                if damage == "changed":
                    index.write_bytes(raw + b" ")
                elif damage == "missing":
                    index.unlink()
                with self.assertRaises(EvidenceError) as caught:
                    if damage == "mapping":
                        progress.require_frozen_rows(request, [{"key": "f1"}], dispatch_id=ident)
                    else:
                        progress.frozen_request(saved, ident, files=files)
                self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]),
                                 ("evidence", "runtime_integrity"))
                index.write_bytes(raw)
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(batches.calls(backend, kind="review")), 1)


class FrozenFinalReviewTests(RepoCase):
    def test_a_written_leave_is_accounted_by_its_frozen_judgment_on_resume_and_abandon(self):
        """Case 5: the leave's record file is written, the ledger not; recomputing review_schema changes nothing."""
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with before_final_judgment(), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", batches.plan())
        receipt = batches.state(engine)["review_receipts"][FINAL_KEY]
        hello = engine.worktree / "hello.py"
        os.chmod(hello, 0o664)                          # B: the attempt on A is left
        window, hit = switch.at_leave_write(switch.interrupted_cut)
        with window, self.assertRaises(KeyboardInterrupt):
            self.engine(backend).resume(engine.run["id"])
        self.assertTrue(hit)
        os.chmod(hello, 0o644)                          # A again
        state, events = engine.directory / "state.json", engine.directory / "events.jsonl"
        saved, saved_events = state.read_bytes(), events.read_bytes()
        artifact = Path(read_json(state)["final_history"][0]["artifact"])
        written = artifact.read_bytes()
        with recomputed_elsewhere(FinalAcceptance, "_written_record"):
            abandoned = self.engine(backend).abandon(engine.run["id"])
        self.assertEqual(abandoned["status"], "abandoned")
        self.assertNotIn(FINAL_KEY, abandoned["review_receipts"])
        self.assertEqual((dump(abandoned["final_history"][0]) + "\n").encode("utf-8"), written)
        state.write_bytes(saved)
        events.write_bytes(saved_events)
        calls = len(backend.calls)
        request = Path(receipt["review_request"]["artifact"])
        raw = request.read_bytes()
        request.write_bytes(raw + b"\n")
        with self.assertRaises(HarnessError):
            self.engine(backend).resume(engine.run["id"])
        stopped, stop = stop_of(engine)
        self.assertEqual(stop, ("evidence", "runtime_integrity"))
        self.assertEqual((stopped["review_receipts"][FINAL_KEY], switch.statuses(stopped)), (receipt, ["running"]))
        self.assertEqual((artifact.read_bytes(), len(backend.calls)), (written, calls))
        request.write_bytes(raw)
        with recomputed_elsewhere(FinalAcceptance, "_written_record"):
            result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual((result["status"], switch.statuses(result)), ("completed", ["invalidated", "approved"]))
        self.assertEqual((dump(result["final_history"][0]) + "\n").encode("utf-8"), written)
        self.assertEqual(artifact.read_bytes(), written)

    def test_a_saved_approval_is_judged_again_under_its_frozen_contract(self):
        """The completion gate's traversal judges an approved record by the contract its dispatch froze."""
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with switch.after_first_approval(), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", batches.plan())
        self.assertEqual(switch.statuses(batches.state(engine)), ["approved"])
        calls = len(backend.calls)
        with recomputed_elsewhere(FinalAcceptance, "completion_gate"):
            result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual((result["status"], len(backend.calls)), ("completed", calls))


class ReplayInputsTests(RepoCase):
    """From resume's entry until a returned review is settled, nothing prepares a new call: no contract is computed and
    no packet projected for one. The whole-run estimate an operator's answer owes judges nothing: it is a gate, and
    stays before the settlement as it was before review requests were frozen."""

    def returned(self, kind, answered, unreturned=False):
        """``kind``'s review returns and the run stops before it is judged, or with ``unreturned`` its call never
        returns; with ``answered``, an operator answered the first worker's request before that review, so a plain
        resume owes the whole-run estimate."""
        def blocked_first(backend, kwargs, packet, result):
            if answered and kwargs["role"] == "worker" and len(batches.calls(backend, role="worker")) == 1:
                result.update(status="blocked", blocker_kind="operator", blockers=["Choose whether this work should continue"])
            if unreturned and kwargs["kind"] == kind and len(batches.calls(backend, kind=kind)) == 1:
                raise HarnessError("Reviewer service unavailable")
        backend = ScriptedBackend(blocked_first)
        engine = self.engine(backend)
        before = nullcontext if unreturned else before_task_judgment if kind == "review" else before_final_judgment
        ending = HarnessError if unreturned else KeyboardInterrupt
        if answered:
            with self.assertRaises(HarnessError):
                engine.start("Implement greet", batches.plan())
            request, = batches.state(engine)["decision_requests"]
            answer = Path(self.outside) / "answer.json"
            write_json(answer, {"schema_version": 1, "request_id": request["id"], "task_id": request["task_id"],
                                "decision": "continue", "summary": "Continue the task"})
            with before(), self.assertRaises(ending):
                self.engine(backend).resume(engine.run["id"], operator_decision=answer)
        else:
            with before(), self.assertRaises(ending):
                engine.start("Implement greet", batches.plan())
        saved = batches.state(engine)
        self.assertEqual(bool(saved["operator_decisions"]), answered)
        return engine, backend, saved["review_receipts"][KEYS[kind]]

    def test_nothing_prepares_a_new_call_before_a_returned_review_is_settled(self):
        """Each of them raises in that window; the replay judges its original all the same. The estimate an answer
        owes runs once, while the receipt still waits."""
        for kind in ("review", "final_review"):
            for answered in (False, True):
                with self.subTest(kind=kind, answered=answered):
                    self.setUp()
                    engine, backend, receipt = self.returned(kind, answered)
                    reviews = len(batches.calls(backend, kind=kind))
                    resumed = self.engine(backend)
                    with until_settled(resumed, KEYS[kind]) as (seen, estimates):
                        result = resumed.resume(engine.run["id"])
                    self.assertEqual((result["status"], seen, len(batches.calls(backend, kind=kind))),
                                     ("completed", [], reviews))
                    history = result["review_history"]["greet"] if kind == "review" else result["final_history"]
                    self.assertEqual(history[-1]["review_source"]["dispatch_id"], receipt["dispatch_id"])
                    self.assertEqual(estimates, [True] if answered else [])

    def over_budget(self, engine, backend, grants):
        """A plain resume adds ``grants`` and stops at the estimate it owes, really over the budget: no model is
        called, and nothing changes but the stop, the adopted configuration and the estimate's report."""
        saved, calls = batches.state(engine), model_calls(backend)
        self.config.data["permissions"]["worker_commands"] = grants
        with self.assertRaises(HarnessError):
            self.engine(backend).resume(engine.run["id"])
        stopped, stop = stop_of(engine)
        self.assertEqual((stop, stopped["context_capacity"]["status"], model_calls(backend)),
                         (("budget", "context_capacity"), "required_overflow", calls))
        self.assertEqual(stopped["config_snapshot"]["permissions"]["worker_commands"], grants)
        self.assertEqual(estimated_stop(stopped), estimated_stop(saved))
        return saved

    def test_an_estimate_over_the_budget_stops_before_the_review_it_waits_on_and_keeps_it(self):
        """The estimate runs before the receipt is settled and judges nothing. Over the budget it stops keeping the
        receipt and the pending stage, whether the review returned or its call never did; once the budget is raised
        the same original is judged under its frozen request as without the stop, and no review is called again."""
        budget = self.config.data["runtime"]["context_chars"]
        # Exact grants a resume may add; each stays inline in the whole-run review's tool constraints.
        grants = [{"cwd": ".", "argv": ["probe", str(index), "x" * 1000]} for index in range(budget // 1000)]
        for kind in ("review", "final_review"):
            with self.subTest(kind=kind):
                self.setUp()
                engine, backend, _ = self.returned(kind, True)
                expected = judged(self.engine(backend).resume(engine.run["id"]), kind)
                self.setUp()
                engine, backend, receipt = self.returned(kind, True)
                self.over_budget(engine, backend, grants)
                reviews = len(batches.calls(backend, kind=kind))
                self.config.data["runtime"]["context_chars"] = budget * 4
                with recomputed_elsewhere(ResultReceipts, "finish_review_receipt"):
                    result = self.engine(backend).resume(engine.run["id"])
                history = result["review_history"]["greet"] if kind == "review" else result["final_history"]
                self.assertEqual(history[-1]["review_source"]["dispatch_id"], receipt["dispatch_id"])
                self.assertEqual((judged(result, kind), len(batches.calls(backend, kind=kind))), (expected, reviews))
        with self.subTest(kind="review", returned=False):
            self.setUp()
            engine, backend, receipt = self.returned("review", True, unreturned=True)
            self.assertNotIn("artifact_digest", receipt)
            with (engine.worktree / "hello.py").open("a") as stream:
                stream.write("# operator edit\n")
            saved = self.over_budget(engine, backend, grants)
            self.assertEqual(saved["pending_task"]["task_id"], "greet")
            self.config.data["runtime"]["context_chars"] = budget * 4
            self.assertEqual(self.engine(backend).resume(engine.run["id"])["status"], "completed")

    def test_the_next_run_of_a_runtime_that_replayed_an_answered_review_is_estimated_once_its_plan_exists(self):
        """Nothing of a replay stays on its runtime: the commander-planned run it starts next runs the start's estimate
        once, after its first plan is recorded (the proposal's own capacity check is another)."""
        engine, backend, _ = self.returned("final_review", True)
        runtime = self.engine(backend)
        self.assertEqual(runtime.resume(engine.run["id"])["status"], "completed")
        estimates, estimate = [], PacketBuilder.preflight_final_context
        commanders = len(batches.calls(backend, role="commander"))

        def estimated(service, *args, **kwargs):
            estimates.append(bool(service.context.run["tasks"]))
            return estimate(service, *args, **kwargs)
        with patch.object(PacketBuilder, "preflight_final_context", autospec=True, side_effect=estimated):
            result = runtime.start("Implement greet")
        self.assertNotEqual(result["id"], engine.run["id"])
        self.assertEqual((result["status"], estimates), ("completed", [True]))
        self.assertGreater(len(batches.calls(backend, role="commander")), commanders)


class UnjudgedOriginalTests(RepoCase):
    """Whatever a returned review holds, its frozen request is checked before it is recorded invalid, kept as
    invalidated or left, or its receipt consumed (design 1, 3.3 and 3.11)."""

    def returned(self, kind, original):
        """``kind``'s first review returns ``original``; the run stops before it is judged or recorded invalid."""
        if original == "array":
            backend = FirstReview(kind, original)
            window = before_task_judgment() if kind == "review" else before_final_judgment()
        else:
            # Undecodable bytes are replayed from the provider's terminal, so a real process writes them.
            with tempfile.NamedTemporaryFile(dir=self.outside, delete=False) as log:
                backend = settlement.LocalProvider(self.config, self.repo, Path(log.name), kind, "claude",
                                                   [UNDECODABLE, "approve"])
            window = before_recording_invalid()
        engine = self.engine(backend)
        with window, self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", batches.plan())
        saved = batches.state(engine)
        self.assertIn(KEYS[kind], saved["review_receipts"])
        return engine, backend, saved

    def test_a_live_return_stops_on_a_damaged_request_whatever_it_holds(self):
        for kind in ("review", "final_review"):
            for original in ("undecodable", "array"):
                for damage in ("missing", "changed"):
                    with self.subTest(kind=kind, original=original, damage=damage):
                        self.setUp()
                        backend = FirstReview(kind, original, lambda request, damage=damage: damaged(request, damage))
                        engine = self.engine(backend)
                        with self.assertRaises(HarnessError):
                            engine.start("Implement greet", batches.plan())
                        stopped, stop = stop_of(engine)
                        self.assertEqual(stop, ("evidence", "runtime_integrity"))
                        entry, = [item for item in stopped["dispatches"] if item.get("kind") == kind]
                        self.assertEqual(stopped["review_receipts"][KEYS[kind]]["dispatch_id"], entry["id"])
                        self.assertNotEqual(entry["status"], "invalid")
                        self.assertNotIn("invalid_output", entry)
                        self.assertEqual(len(batches.calls(backend, kind=kind)), 1)

    def test_a_replayed_return_stops_on_a_damaged_request_whatever_it_holds(self):
        """On the candidate it reviewed (judged or recorded invalid) and on another (kept as invalidated, left, or
        consumed without a record), for a task and a whole-run review."""
        for kind in ("review", "final_review"):
            for original in ("undecodable", "array"):
                for candidate in ("same", "changed"):
                    with self.subTest(kind=kind, original=original, candidate=candidate):
                        self.setUp()
                        engine, backend, saved = self.returned(kind, original)
                        hello = engine.worktree / "hello.py"
                        if candidate == "changed" and kind == "review":
                            with hello.open("a") as stream:
                                stream.write("# operator edit\n")
                        elif candidate == "changed":
                            os.chmod(hello, 0o664)
                        request = Path(saved["review_receipts"][KEYS[kind]]["review_request"]["artifact"])
                        raw, calls = request.read_bytes(), model_calls(backend)
                        for damage in ("missing", "changed"):
                            with self.subTest(damage=damage):
                                damaged(request, damage)
                                with self.assertRaises(HarnessError):
                                    self.engine(backend).resume(engine.run["id"])
                                stopped, stop = stop_of(engine)
                                self.assertEqual(stop, ("evidence", "runtime_integrity"))
                                self.assertEqual(unstopped(stopped), unstopped(saved))
                                self.assertEqual(model_calls(backend), calls)
                                request.write_bytes(raw)
                        self.assertEqual(self.engine(backend).resume(engine.run["id"])["status"], "completed")

    def test_a_written_leave_of_an_array_stops_on_a_damaged_request_on_resume_and_abandon(self):
        """The leave's record file is written, the ledger not: neither its publication on resume nor abandon's
        recomputation accounts for it while the request is missing or changed; the receipt stays."""
        backend = FirstReview("final_review", "array")
        engine = self.engine(backend)
        with before_final_judgment(), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", batches.plan())
        os.chmod(engine.worktree / "hello.py", 0o664)    # the attempt is left
        window, hit = switch.at_leave_write(switch.interrupted_cut)
        with window, self.assertRaises(KeyboardInterrupt):
            self.engine(backend).resume(engine.run["id"])
        self.assertTrue(hit)
        state, events = engine.directory / "state.json", engine.directory / "events.jsonl"
        saved, saved_events, before = state.read_bytes(), events.read_bytes(), read_json(state)
        artifact = Path(before["final_history"][0]["artifact"])
        written = artifact.read_bytes()
        self.assertEqual((read_json(artifact)["status"], switch.statuses(before)), ("invalidated", ["running"]))
        request = Path(before["review_receipts"][FINAL_KEY]["review_request"]["artifact"])
        raw, calls = request.read_bytes(), len(backend.calls)
        for damage in ("missing", "changed"):
            with self.subTest(damage=damage):
                damaged(request, damage)
                with self.assertRaises(HarnessError):
                    self.engine(backend).resume(engine.run["id"])
                stopped, stop = stop_of(engine)
                self.assertEqual(stop, ("evidence", "runtime_integrity"))
                self.assertEqual(unstopped(stopped), unstopped(before))
                state.write_bytes(saved)
                events.write_bytes(saved_events)
                abandoned = self.engine(backend).abandon(engine.run["id"])
                self.assertEqual(abandoned["status"], "abandoned")
                self.assertEqual((abandoned["review_receipts"], abandoned["final_history"]),
                                 (before["review_receipts"], before["final_history"]))
                observed = [row for row in batches.events(engine, "run_abandoned")]
                self.assertEqual(observed[-1]["written_leave_error"]["stop"], "evidence/runtime_integrity")
                self.assertEqual((artifact.read_bytes(), len(backend.calls)), (written, calls))
                state.write_bytes(saved)
                events.write_bytes(saved_events)
                request.write_bytes(raw)
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual((result["status"], switch.statuses(result)), ("completed", ["invalidated", "approved"]))
        self.assertEqual((dump(result["final_history"][0]) + "\n").encode("utf-8"), written)


class ReplayGateTests(RepoCase):
    """The read-only gates stay before a returned original is settled: the authentication of the review histories its
    call carries, and the registered gate; two faults at once stop at the earlier gate with the receipt kept."""

    def test_replays_authenticate_the_task_reviews_their_call_carries_before_settling(self):
        """A task review's original is removed while a whole-run review, or a decide after that task review rejected,
        waits to be judged: resume stops, keeps the receipt, registers nothing and calls no model."""
        for kind in ("final_review", "decide"):
            with self.subTest(kind=kind):
                self.setUp()
                backend = ScriptedBackend() if kind == "final_review" else batches.scripted([1])
                engine = self.engine(backend)
                before = (before_final_judgment() if kind == "final_review" else
                          patch.object(ResultReceipts, "finish_commander_receipt", side_effect=KeyboardInterrupt))
                with before, self.assertRaises(KeyboardInterrupt):
                    engine.start("Implement greet", batches.plan())
                saved = batches.state(engine)
                key = FINAL_KEY if kind == "final_review" else "commander:decide:run"
                self.assertIn(key, saved["review_receipts" if kind == "final_review" else "commander_receipts"])
                record, = saved["review_history"]["greet"]
                Path(record["review_source"]["artifact"]).unlink()
                calls = len(backend.calls)
                with self.assertRaises(HarnessError):
                    self.engine(backend).resume(engine.run["id"])
                stopped, stop = stop_of(engine)
                self.assertEqual(stop, ("evidence", "runtime_integrity"))
                self.assertEqual(normalized(stopped), normalized(saved))
                self.assertNotIn("pending_directive", stopped)
                self.assertEqual(len(backend.calls), calls)

    def test_a_receipt_beside_the_record_of_its_own_dispatch_stops_before_a_changed_candidate_consumes_it(self):
        """Registration consumes its receipt in the same save, so the pair is damaged evidence: the registered gate
        refuses it, whatever its request holds, before it is kept or consumed. Without the record the run goes on."""
        backend = FirstReview("review", "array")
        engine = self.engine(backend)
        with before_task_judgment(), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", batches.plan())
        saved = batches.state(engine)
        receipt = saved["review_receipts"][TASK_KEY]
        with (engine.worktree / "hello.py").open("a") as stream:
            stream.write("# operator edit\n")
        resumed = self.engine(backend)
        with batches.interrupt_at_event(resumed, "pending_task_invalidated"), self.assertRaises(KeyboardInterrupt):
            resumed.resume(engine.run["id"])
        registered = batches.state(engine)["review_history"]["greet"]
        self.assertEqual([(record["status"], record["dispatch_id"]) for record in registered],
                         [("invalidated", receipt["dispatch_id"])])
        tampered = copy.deepcopy(saved)
        tampered["review_history"]["greet"] = registered
        path, calls = engine.directory / "state.json", model_calls(backend)
        request = Path(receipt["review_request"]["artifact"])
        raw = request.read_bytes()
        for damage in ("none", "missing"):
            with self.subTest(damage=damage):
                write_json(path, tampered)
                if damage == "missing":
                    request.unlink()
                with self.assertRaises(HarnessError):
                    self.engine(backend).resume(engine.run["id"])
                stopped, stop = stop_of(engine)
                self.assertEqual(stop, ("evidence", "runtime_integrity"))
                self.assertEqual(normalized(stopped), normalized(tampered))
                self.assertEqual(model_calls(backend), calls)
                request.write_bytes(raw)
        write_json(path, saved)
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["review_history"]["greet"][0]["dispatch_id"], receipt["dispatch_id"])

    def test_a_live_return_on_a_changed_candidate_stops_there_and_resume_checks_its_request_first(self):
        """The review returns while its candidate changes and its request.json disappears: the candidate gate reports
        first and keeps the receipt; the resume that keeps the original as invalidated (a task's) or leaves the
        attempt (the whole run's) checks the frozen request before consuming the receipt, and stops keeping it."""
        for kind in ("review", "final_review"):
            with self.subTest(kind=kind):
                self.setUp()
                removed = {}

                def during(request):
                    removed.update(path=request, raw=request.read_bytes())
                    request.unlink()
                    hello = engine.worktree / "hello.py"
                    if kind == "review":
                        with hello.open("a") as stream:
                            stream.write("# operator edit\n")
                    else:
                        os.chmod(hello, 0o664)
                backend = FirstReview(kind, "array", during)
                engine = self.engine(backend)
                with self.assertRaises(HarnessError):
                    engine.start("Implement greet", batches.plan())
                first, stop = stop_of(engine)
                self.assertEqual(stop, ("workspace_mismatch", "candidate_changed"))
                entry, = [item for item in first["dispatches"] if item.get("kind") == kind]
                self.assertEqual(first["review_receipts"][KEYS[kind]]["dispatch_id"], entry["id"])
                self.assertNotIn("invalid_output", entry)
                calls = model_calls(backend)
                with self.assertRaises(HarnessError):
                    self.engine(backend).resume(engine.run["id"])
                stopped, stop = stop_of(engine)
                self.assertEqual(stop, ("evidence", "runtime_integrity"))
                self.assertEqual(normalized(stopped), normalized(first))
                self.assertEqual(model_calls(backend), calls)
                removed["path"].write_bytes(removed["raw"])
                self.assertEqual(self.engine(backend).resume(engine.run["id"])["status"], "completed")
