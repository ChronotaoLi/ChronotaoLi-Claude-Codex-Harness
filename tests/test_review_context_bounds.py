import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from harness.config import Config, DEFAULTS
from harness.context import (REVIEW_CONTEXT_CHARS, compact_feedback, compact_held_reviews, compact_review,
                             prompt_json, review_digest, review_view)
from harness import stops
from harness.contracts import BASIS_KINDS, review_approved
from harness.input_projection import project_dispositions, review_positions
from harness.packets import PacketBuilder
from harness.util import HarnessError, dump, read_json, write_json
from test_dispatch_local_keys import index_records
from test_final_attempt_switch import before_judgment
from test_harness import RepoCase, ROOT, approve_first_plan, run_cli, walk_exit, write_project_config
from test_review_batches import interrupt_at_event
from test_runtime_changes import ScriptedBackend, finding, review_output, revised, set_review, trigger_kind, validated_review
from test_review_conflicts import accept_conflict


def maximum_review():
    def detail(label, size=4000):
        return (label + "\\\n" * size)[:size - 8] + "END-TEXT"

    findings = []
    for index in range(30):
        # Every fourth finding is advisory: only its basis's shape is checked, so its ref takes the bound too.
        advisory = index % 4 == 3
        findings.append({
            "id": (f"finding-{index:02}-" + "x" * 96)[:96],
            "severity": "advisory" if advisory else "blocking",
            "location": detail(f"hello.py:{index + 1} ", 300),
            "message": detail(f"Finding {index} ", 500),
            "evidence": [detail(f"Evidence {index}/{item} ") for item in range(20)],
            "basis": {"kind": BASIS_KINDS[index % len(BASIS_KINDS)] if advisory else "candidate",
                      "ref": detail(f"ref {index} ", 300) if advisory else "hello.py",
                      "quote": detail(f"Quote {index} ", 300)},
            "suggestion": detail(f"Suggestion {index} ", 600),
        })
    result = review_output(findings, summary=detail("Independent review "), approved_memory_keys=[])
    validated_review(result)
    return result


def identities(review):
    return [(item["id"], item["severity"], item["basis"]["kind"]) for item in review["findings"]]


# Keep room for shared role text while keeping the review and redo prompts constrained.
CONSTRAINED_CONTEXT_CHARS = 34000
# A rework of the maximum rejection comes close to the default context: each required row carries its finding's
# statement whole. These budgets leave about 3% above the largest prompts, measured on the merged tree with a 116-
# and a 215-character temporary directory: the task's rework worker 118.9K and 119.6K, the whole run's next final
# review 89.0K and 90.2K.
MAXIMUM_REWORK_CONTEXT_CHARS = {"review": 123500, "final_review": 93000}


class BoundedReviewLifecycleTests(RepoCase):
    def setUp(self):
        super().setUp()
        # Exercise bounded retrieval under an explicitly constrained budget. A review
        # excerpt fills its fixed share, and shared RULES text sets the rest of the floor.
        self.config.data["runtime"]["context_chars"] = CONSTRAINED_CONTEXT_CHARS

    def plan(self):
        return read_json(ROOT / "examples" / "plan.json")

    def assert_full_evidence(self, record, original):
        excerpt = record["review"]
        self.assertTrue(excerpt["details_truncated"])
        self.assertEqual(identities(excerpt), identities(original))
        # Retrieval is by reference and digest; how to read it lives in shared RULES.
        self.assertNotIn("read_instruction", excerpt)
        # The complete review is in the artifact of the record holding the excerpt, cited once.
        self.assertNotIn("full_review_artifact", excerpt)
        path = Path(record["artifact"])
        self.assertTrue(path.is_absolute())
        self.assertEqual(read_json(path)["review"]["findings"], original["findings"])
        self.assertEqual(read_json(path)["review"]["summary"], original["summary"])
        self.assertEqual(excerpt["review_content_sha256"], review_digest(read_json(path)["review"]))

    def test_maximum_task_rejection_reaches_rework_and_review_with_constrained_context(self):
        rejected = maximum_review()
        sizes = []
        inspected = []

        def repair(backend, kwargs, packet, result):
            sizes.append(len(kwargs["prompt"]))
            count = sum(call["kind"] == "review" for call in backend.calls)
            if kwargs["kind"] == "review" and count == 1:
                result.update(copy.deepcopy(rejected))
            elif kwargs["kind"] == "decide":
                inspected.append("decide")
                self.assert_full_evidence(packet["trigger"]["feedback"], rejected)
                self.assertEqual(engine.run["accepted"], {})
            elif kwargs["role"] == "worker" and engine.run["attempts"]["greet"] == 2:
                self.assert_full_evidence(packet["latest_prior_review"], rejected)
                self.assertTrue(packet["feedback"]["review_ref"])
                with (kwargs["cwd"] / "hello.py").open("a") as file:
                    file.write("# correction reviewed in a fresh dispatch\n")
            elif kwargs["kind"] == "review" and count == 2:
                self.assert_full_evidence(packet["latest_prior_review"], rejected)

        self.config.data["runtime"]["context_chars"] = MAXIMUM_REWORK_CONTEXT_CHARS["review"]
        backend = ScriptedBackend(repair)
        engine = self.engine(backend)
        result = engine.start("Implement greet", self.plan())
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["attempts"], {"greet": 2})
        self.assertEqual(result["review_history"]["greet"][0]["review"]["findings"], rejected["findings"])
        self.assertEqual(sum(call["kind"] == "review" for call in backend.calls), 2)
        self.assertEqual(inspected, ["decide"])
        self.assertLessEqual(max(sizes), MAXIMUM_REWORK_CONTEXT_CHARS["review"])
        dispatches = [item["id"] for item in result["dispatches"] if item["role"] in ("worker", "reviewer")]
        self.assertEqual(len(dispatches), len(set(dispatches)))

    def test_maximum_final_rejection_reaches_decide_and_new_final_review(self):
        rejected = maximum_review()
        sizes = []

        def repair(backend, kwargs, packet, result):
            sizes.append(len(kwargs["prompt"]))
            final_count = sum(call["kind"] == "final_review" for call in backend.calls)
            if kwargs["kind"] == "final_review" and final_count == 1:
                result.update(copy.deepcopy(rejected))
            elif trigger_kind(kwargs, packet) == "final":
                self.assert_full_evidence(packet["trigger"]["final_review"], rejected)
                self.assertEqual(engine.run["status"], "running")
                task = copy.deepcopy(packet["original_tasks"][0])
                task.update(id="correct", description="Resolve every final finding", depends_on=["greet"])
                revised(result, packet, "Resolve the saved final findings", new_tasks=[task])
            elif kwargs["role"] == "worker" and kwargs["task"]["id"] == "correct":
                with (kwargs["cwd"] / "hello.py").open("a") as file:
                    file.write("# whole-run correction independently reviewed\n")
            elif kwargs["kind"] == "final_review" and final_count == 2:
                self.assert_full_evidence(packet["latest_prior_review"], rejected)

        self.config.data["runtime"]["context_chars"] = MAXIMUM_REWORK_CONTEXT_CHARS["final_review"]
        backend = ScriptedBackend(repair)
        engine = self.engine(backend)
        result = engine.start("Implement greet", self.plan())
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(result["plan_history"]), 2)
        self.assertEqual(len(result["final_history"]), 2)
        self.assertEqual(set(result["accepted"]), {"greet", "correct"})
        first, second = result["final_history"]
        self.assertEqual(first["review"]["findings"], rejected["findings"])
        self.assertEqual((first["status"], second["status"]), ("rejected", "approved"))
        self.assertNotEqual(first["snapshot_digest"], second["snapshot_digest"])
        self.assertLessEqual(max(sizes), MAXIMUM_REWORK_CONTEXT_CHARS["final_review"])

    def test_large_review_with_blocking_findings_still_cannot_accept(self):
        rejected = maximum_review()
        self.config.data["runtime"]["max_attempts"] = 1

        def reject(backend, kwargs, packet, result):
            if kwargs["kind"] == "review":
                result.update(copy.deepcopy(rejected))

        engine = self.engine(ScriptedBackend(reject))
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]), ("budget", "task_attempts"))
        self.assertEqual(engine.run["accepted"], {})
        record, = engine.run["review_history"]["greet"]
        self.assertEqual(record["review"]["findings"], rejected["findings"])
        self.assertFalse(review_approved(record["review"]))

    def test_maximum_findings_with_bad_summary_are_redone_within_the_bound(self):
        rejected = maximum_review()
        sizes = []

        def redo(backend, kwargs, packet, result):
            sizes.append(len(kwargs["prompt"]))
            count = sum(call["kind"] == "review" for call in backend.calls)
            if kwargs["kind"] == "review" and count == 1:
                # Thirty blocking findings with an over-long summary: invalid output, never a veto for a worker.
                result.update(copy.deepcopy(rejected))
                result["summary"] = "x" * 4001

        backend = ScriptedBackend(redo)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):   # its vetoes hold the redo's approval for the operator
            engine.start("Implement greet", self.plan())
        result = accept_conflict(self, backend, engine,
                                 [next(d["id"] for d in engine.run["dispatches"] if d.get("kind") == "review")])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["attempts"], {"greet": 1})
        self.assertEqual([call["role"] for call in backend.calls if call["task_id"] == "greet"],
                         ["worker", "reviewer", "reviewer"])
        invalid, redone = [d for d in result["dispatches"] if d.get("kind") == "review"]
        self.assertEqual((invalid["status"], redone["retry_of"]), ("invalid", invalid["id"]))
        returned = engine.directory / "dispatches" / invalid["id"] / "returned-result.json"
        self.assertEqual(invalid["invalid_output"]["artifact"], str(returned))
        self.assertEqual(len(read_json(returned)["summary"]), 4001)
        self.assertEqual([record["review_source"]["dispatch_id"] for record in result["review_history"]["greet"]],
                         [redone["id"]])
        self.assertLessEqual(max(sizes), CONSTRAINED_CONTEXT_CHARS)


def reject_finals(case, rejections, long_dispositions=False):
    def change(backend, kwargs, packet, result):
        finals = sum(call["kind"] == "final_review" for call in backend.calls)
        if kwargs["kind"] == "final_review" and finals <= rejections:
            set_review(result, [{**finding(), "id": f"final{finals}-{i}"} for i in range(30)])
            if long_dispositions:
                for row in result.get("finding_dispositions", {}).values():
                    row["evidence"] = ["Checked the whole-run candidate against this finding " * 6]
        elif trigger_kind(kwargs, packet) == "final":
            task = copy.deepcopy(packet["original_tasks"][0])
            task.update(id=f"correct{finals}", depends_on=["greet"])
            revised(result, packet, "Resolve final findings", new_tasks=[task])
        elif kwargs["role"] == "worker" and kwargs["task"]["id"].startswith("correct"):
            with (kwargs["cwd"] / "hello.py").open("a") as file:
                file.write(f"# correction {finals}\n")
    case.config.data["runtime"].update(max_attempts=10, max_final_rejections=rejections + 1)
    backend = ScriptedBackend(change)
    return backend, case.engine(backend)

class RepeatedFinalRejectionTests(RepoCase):
    """A final excerpt reaches the correction worker inside the persisted decide trigger."""

    def assert_bound_final_feedback(self, backend, engine, task_id):
        """The correction worker got the last rejection's excerpt, bound to the saved review."""
        worker = [call for call in backend.calls if call["role"] == "worker" and call["task_id"] == task_id]
        self.assertEqual(len(worker), 1)
        record = worker[0]["packet"]["feedback"]["trigger"]["final_review"]
        excerpt = record["review"]
        rejected = engine.run["final_history"][int(task_id.removeprefix("correct")) - 1]
        self.assertNotIn("review_ref", record)
        self.assertIn(rejected["review_source"]["dispatch_id"],
                      [row["dispatch_id"] for row in index_records(worker[0]["packet"])])
        # The decide's excerpt reached the worker inside the saved trigger, its dispositions as identity rows: every
        # row was resolved, so none is inline and the counts hold them all.
        self.assertTrue(excerpt["details_truncated"])
        self.assertEqual((excerpt["dispositions"], excerpt["disposition_counts"]),
                         ([], {"open": 0, "resolved": len(rejected["required_findings"]), "not_checked": 0}))
        # The excerpt's complete review is the artifact of the record holding it.
        self.assertNotIn("full_review_artifact", excerpt)
        self.assertEqual(record["artifact"], rejected["artifact"])
        self.assertEqual(excerpt["review_content_sha256"], review_digest(rejected["review"]))
        self.assertEqual(identities(excerpt), identities(rejected["review"]))

    def test_three_full_final_rejections_dispatch_correction_then_review_ninety_findings_in_two_batches(self):
        backend, engine = reject_finals(self, 3)
        result = engine.start("Implement greet", read_json(ROOT / "examples" / "plan.json"))
        self.assert_bound_final_feedback(backend, engine, "correct3")
        self.assertIn("correct3", result["accepted"])
        # The later gates still apply: the 90 findings are reviewed in two batches on one snapshot.
        self.assertEqual(result["status"], "completed")
        self.assertEqual([item["status"] for item in result["final_history"]], ["rejected"] * 3 + ["approved"])
        finals = [call for call in backend.calls if call["kind"] == "final_review"]
        self.assertEqual([len(call["packet"]["required_findings"]) for call in finals], [0, 30, 60, 60, 30])
        last = result["final_history"][-1]
        self.assertEqual((len(last["approved_batches"]), len(last["required_findings"])), (1, 30))

    def test_identity_only_final_excerpt_dispatches_correction_and_final_acceptance_completes(self):
        backend, engine = reject_finals(self, 2, long_dispositions=True)
        result = engine.start("Implement greet", read_json(ROOT / "examples" / "plan.json"))
        self.assert_bound_final_feedback(backend, engine, "correct2")
        self.assertEqual(result["status"], "completed")
        self.assertEqual([item["status"] for item in result["final_history"]], ["rejected", "rejected", "approved"])
        self.assertEqual(len(result["final_history"][-1]["required_findings"]), 60)
        self.assertEqual(set(result["accepted"]), {"greet", "correct1", "correct2"})


def long_finding(round_number, index, **fields):
    """A blocking finding of realistic length: a 27-character location, a 459-character message, two evidence lines.
    ``fields`` replace its others (its basis, say)."""
    return finding(id=f"r{round_number}-{index}", location=f"src/module_{index}/handler.py:{100 + round_number}",
                   message=("The handler accepts an unchecked value and writes it without the guard the "
                            "acceptance criterion requires; the earlier fix covered only the first branch. ") * 3,
                   evidence=["Read src/module/handler.py lines 90-140: the second branch has no guard and "
                             "the test only covers the first one.",
                             "tests/test_handler.py exercises only the happy path; no case drives the "
                             "rejected-value branch the criterion names."], **fields)


# A 123-character quote the runtime checks and finds: the fixture's test_hello.py at every base commit of these runs
# (RepoCase.init_repo), its whitespace folded as the match rule allows.
HELD_QUOTE_BASIS = {"kind": "repository", "ref": "test_hello.py",
                    "quote": 'from hello import greet class Tests(unittest.TestCase): def test_greet(self): '
                             'self.assertEqual(greet("Ada"), "Hello, Ada!")'}


# The regression line of the rework's capacity guarantee, set explicitly: a packet shows only the open rows of a past
# review's dispositions (every row is in its index), which gives back the space the rows' statements take. The peak is
# the fourteenth candidate's first batch, 60 rows. Every artifact path in a prompt grows with the temporary directory's
# path (about 62 characters of prompt for each character of path: 92.8K, 97.6K and 103.1K under paths of 48, 116 and
# 215 characters, measured with every task merged), so the case that holds this line pins a short temporary directory
# instead of depending on the machine's.
LONG_REWORK_CONTEXT_CHARS = 100000
SHORT_TEMPORARY_DIRECTORY = "/tmp"


class LongReworkContextTests(RepoCase):
    """Rule 14: a long rework stays within a fixed context once earlier mappings leave the inline history."""

    PINNED_TEMPORARY_DIRECTORY = frozenset({"test_fourteen_rounds_reach_approval_within_a_fixed_context"})

    def setUp(self):
        usable = os.access(SHORT_TEMPORARY_DIRECTORY, os.W_OK | os.X_OK)
        if usable and self._testMethodName in self.PINNED_TEMPORARY_DIRECTORY:
            self.addCleanup(setattr, tempfile, "tempdir", tempfile.tempdir)
            tempfile.tempdir = SHORT_TEMPORARY_DIRECTORY
        super().setUp()

    def rework(self, rejections, new=5, *, reject_batch=None, before_result=None, **fields):
        """Every worker changes the candidate; the first ``rejections`` task reviews each report ``new`` findings
        (``fields`` replace a long finding's others). ``reject_batch=(rejections, batch)`` adds one rejection in
        the next candidate's specified batch.

        Returns the backend, the run and each dispatch kind's required_chars in dispatch order.
        """
        self.config.data["runtime"]["max_attempts"] = 30
        rejected = []
        batches = 0

        def change(backend, kwargs, packet, result):
            nonlocal batches
            if kwargs["role"] == "worker":
                batches = 0
                with (Path(kwargs["cwd"]) / "hello.py").open("a", encoding="utf-8") as stream:
                    stream.write(f"# rework {sum(call['role'] == 'worker' for call in backend.calls)}\n")
                for claim in result.get("repair_claims", {}).values():
                    claim["summary"] = ("Added the guard to the second branch and a test that drives the "
                                        "rejected value through it; the first branch keeps its earlier fix.")
            elif kwargs["kind"] == "review":
                batches += 1
                for row in result.get("finding_dispositions", {}).values():
                    row["evidence"] = ["Re-read the changed handler: the guard now covers both branches and "
                                       "the new test drives the rejected value through the second branch.",
                                       "Verification output shows the new test passing on this candidate."]
                if len(rejected) < rejections or reject_batch == (len(rejected), batches):
                    rejected.append(True)
                    set_review(result, [long_finding(len(rejected), index, **fields) for index in range(new)],
                               summary="Changes requested. " * 20)
        backend = ScriptedBackend(change)
        backend.before_result = before_result
        engine = self.engine(backend)
        result = engine.start("Implement greet", read_json(ROOT / "examples" / "plan.json"))
        chars = {}
        for entry in result["dispatches"]:
            if entry.get("invoked") and entry["role"] in ("commander", "worker", "reviewer"):
                report = read_json(engine.directory / "dispatches" / entry["id"] / "context-report.json")
                chars.setdefault(entry["kind"], []).append(report["required_chars"])
        return backend, result, chars

    def assert_review_row(self, row, record, *, batch=None):
        item = record if batch is None else batch
        expected = {**item["review_source"], "attempt": record["attempt"],
                    "status": record.get("status") if batch is None else None,
                    "diff_artifact": record["diff_artifact"], "verification": record["verification"]}
        expected.update({key: record[key] for key in ("worker_source", "head") if key in record})
        original = Path(expected["artifact"]).read_bytes()
        self.assertEqual(hashlib.sha256(original).hexdigest(), expected["artifact_digest"])
        dispositions = json.loads(original).get("finding_dispositions")
        if dispositions is not None:
            expected["dispositions"] = [
                {**{key: required[key] for key in ("review_dispatch_id", "finding_index", "label")},
                 **dispositions[required["key"]]}
                for required in item["required_findings"]
            ]
        self.assertEqual(row, expected)

    def test_nine_rounds_of_thirty_findings_bound_review_history_in_every_task_packet(self):
        required_sizes, without_claims = [], []

        def measure_review(backend, kwargs, packet):
            if kwargs["kind"] == "review":
                core = kwargs["prompt"].split("\n\nREFERENCE MEMORY", 1)[0]
                required = json.loads(core)
                required_sizes.append(len(core))
                del required["packet"]["repair_claims"]
                without_claims.append(len(prompt_json(required)))

        backend, run, chars = self.rework(8, new=30, before_result=measure_review)
        self.assertEqual((run["status"], run["attempts"]), ("completed", {"greet": 9}))
        history = run["review_history"]["greet"]
        self.assertEqual([record["attempt"] for record in history], [*range(1, 9), *[9] * 4])
        self.assertEqual([review_approved(record["review"]) for record in history], [False] * 8 + [True] * 4)
        dispatches = [entry for entry in run["dispatches"] if entry.get("invoked")
                      and entry["role"] in {"commander", "worker", "reviewer"}]
        self.assertEqual([entry["kind"] for entry in dispatches], [call["kind"] for call in backend.calls])
        self.assertTrue(all(entry["status"] == "completed" for entry in dispatches))
        for sizes in (chars["implement"][2:], chars["review"][2:9], chars["review"][9:]):
            self.assertLessEqual(max(sizes) - min(sizes), 100, sizes)
        self.assertEqual(len(chars["implement"]), 9)
        self.assertEqual(len(chars["review"]), 12)
        self.assertEqual(required_sizes, chars["review"])
        self.assertLess(max(required_sizes), DEFAULTS["runtime"]["context_chars"])
        reviews = [call["packet"] for call in backend.calls if call["kind"] == "review"]
        self.assertEqual([len(packet["required_findings"]) for packet in reviews], [0, 30] + [60] * 10)
        self.assertEqual([len(packet["repair_claims"]) for packet in reviews[-4:]], [30, 0, 0, 0])
        # Only the first batch has findings the worker submitted claims for.
        # Compare the remaining required context across all four batches.
        review_sizes = without_claims[2:]
        self.assertLessEqual(max(review_sizes) - min(review_sizes), 100, review_sizes)
        workers = 0
        judged = 0
        for call, entry in zip(backend.calls, dispatches):
            kind, packet = call["kind"], call["packet"]
            with self.subTest(kind=kind, registered=judged):
                self.assertNotIn("prior_reviews", packet)
                held = [holder for holder, _ in review_positions(packet) if "review" in holder]
                self.assertLessEqual(len(held), 1)
                if kind in {"implement", "review", "decide"}:
                    records = index_records(packet) if judged else []
                    self.assertEqual(len(records), judged)
                    if not judged:
                        self.assertNotIn("prior_reviews_index", packet)
                    else:
                        index = packet["prior_reviews_index"]["input_index"]
                        self.assertIn(packet["input_evidence_indexes"][index], entry["input_evidence"])
                    for row, record in zip(records, history[:judged]):
                        self.assert_review_row(row, record)
                if kind == "implement":
                    workers += 1
                prior = packet.get("latest_prior_review")
                if kind in {"implement", "review"} and workers > 1:
                    previous = history[workers - 2]
                    self.assertEqual(prior["review_source"], previous["review_source"])
                    self.assertEqual(prior["batch_count"], 1)
                    original = read_json(Path(previous["review_source"]["artifact"]))
                    self.assertEqual(prior["review"]["review_content_sha256"], review_digest(original))
                    self.assertEqual(prior["worker_source"], previous["worker_source"])
                    self.assertEqual(prior["diff_artifact"], previous["diff_artifact"])
                    self.assertEqual(prior["verification"], previous["verification"])
                    if kind == "implement":
                        self.assertEqual(packet["feedback"]["review_ref"],
                                         {"dispatch_id": previous["review_source"]["dispatch_id"]})
                        self.assertNotIn("review", packet["feedback"])
                else:
                    self.assertIsNone(prior)
                    if kind == "decide":
                        self.assertEqual(len(held), 1)
                    elif kind == "final_review":
                        self.assertNotIn("prior_reviews_index", packet)
                if kind == "review":
                    judged += 1
        self.assertEqual(judged, len(history))

    def test_rejection_in_the_third_batch_is_the_next_workers_latest_review(self):
        backend, run, _ = self.rework(5, new=30, reject_batch=(5, 3))
        self.assertEqual(run["status"], "completed")
        history = run["review_history"]["greet"]
        batches = [record for record in history if record["attempt"] == 6]
        self.assertEqual(len(batches), 3)
        self.assertEqual([review_approved(record["review"]) for record in batches], [True, True, False])
        worker = [call["packet"] for call in backend.calls if call["role"] == "worker"][-1]
        latest = worker["latest_prior_review"]
        self.assertEqual((latest["review_source"], latest["batch_count"]), (batches[-1]["review_source"], 3))
        records = index_records(worker)
        self.assertEqual(len(records), 8)
        for row, batch in zip(records[-3:], batches):
            self.assert_review_row(row, batch)

    def assert_damaged_history_stops(self, target, *, ledger_copy=False):
        build = PacketBuilder.runtime_packet
        observed = []
        publishes = {}

        def damage(builder, packet, *, role, kind, task_id):
            run = builder.context.run
            history = run["review_history"].get("greet", [])
            if kind == target and len(history) >= 3 and not observed:
                if kind == "review":
                    self.assertEqual(run["pending_task"]["stage"], "reviewing")
                elif kind == "final_review":
                    self.assertIn("greet", run["accepted"])
                indexes = builder.context.directory / "input-indexes"
                publishes.update({path: path.read_bytes() for path in indexes.glob("*.json")})
                observed.append((builder.context, len(run["dispatches"]), len(builder.context.backend.calls),
                                 copy.deepcopy(run["review_receipts"])))
                record = history[1]
                if ledger_copy:
                    record["review"]["summary"] += " changed in the ledger"
                else:
                    path = Path(record["review_source"]["artifact"])
                    original = path.read_bytes()
                    self.assertIn(b"Changes requested.", original)
                    path.write_bytes(original.replace(b"Changes requested.", b"changes requested.", 1))
            return build(builder, packet, role=role, kind=kind, task_id=task_id)

        with patch.object(PacketBuilder, "runtime_packet", damage), self.assertRaises(HarnessError) as caught:
            self.rework(3, new=30)
        (context, dispatches, calls, receipts), = observed
        self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]),
                         ("evidence", "runtime_integrity"))
        saved = read_json(context.directory / "state.json")
        self.assertEqual(len(saved["dispatches"]), dispatches)
        self.assertEqual(len(context.backend.calls), calls)
        self.assertEqual(saved["review_receipts"], receipts)
        self.assertEqual((saved["stop"]["kind"], saved["stop"]["reason"]), ("evidence", "runtime_integrity"))
        self.assertEqual({path: path.read_bytes() for path in (context.directory / "input-indexes").glob("*.json")},
                         publishes)

    def test_old_original_corruption_stops_the_next_worker_packet(self):
        self.assert_damaged_history_stops("implement")

    def test_old_original_corruption_stops_the_pending_candidate_review_packet(self):
        self.assert_damaged_history_stops("review")

    def test_old_original_corruption_stops_the_whole_run_review_packet(self):
        self.assert_damaged_history_stops("final_review")

    def test_changed_ledger_review_copy_cannot_supply_the_excerpt(self):
        self.assert_damaged_history_stops("review", ledger_copy=True)

    def test_source_only_record_corruption_stops_before_a_new_whole_run_review(self):
        def missing_summary(backend, kwargs, packet, result):
            if kwargs["kind"] == "final_review":
                result.pop("summary")

        backend = ScriptedBackend(missing_summary)
        engine = self.engine(backend)
        with before_judgment(backend, 1), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", read_json(ROOT / "examples" / "plan.json"))
        hello = engine.worktree / "hello.py"
        mode = hello.stat().st_mode & 0o777
        hello.chmod(mode ^ 0o020)
        resumed = self.engine(backend)
        with interrupt_at_event(resumed, "final_attempt_left"), self.assertRaises(KeyboardInterrupt):
            resumed.resume(engine.run["id"])
        saved = read_json(engine.directory / "state.json")
        invalidated, = saved["final_history"]
        self.assertEqual(invalidated["status"], "invalidated")
        self.assertNotIn("review", invalidated)
        artifact = Path(invalidated["review_source"]["artifact"])
        original = artifact.read_bytes()
        artifact.write_bytes(original.replace(b"{", b" ", 1))
        indexes = set((engine.directory / "input-indexes").glob("*.json"))
        calls = len(backend.calls)
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(saved["id"])
        self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]),
                         ("evidence", "runtime_integrity"))
        self.assertEqual(set((engine.directory / "input-indexes").glob("*.json")), indexes)
        self.assertEqual(len(backend.calls), calls)
        old, started = read_json(engine.directory / "state.json")["final_history"]
        self.assertEqual(old, invalidated)
        self.assertNotIn("review_source", started)

    def test_final_index_includes_a_source_only_record_a_left_rejection_and_a_batch(self):
        backend, engine = reject_finals(self, 4)
        change = backend.change

        def source_only_first(backend, kwargs, packet, result):
            change(backend, kwargs, packet, result)
            if kwargs["kind"] == "final_review" and sum(call["kind"] == "final_review" for call in backend.calls) == 1:
                result.pop("summary")

        backend.change = source_only_first
        with before_judgment(backend, 1, 2):
            with self.assertRaises(KeyboardInterrupt):
                engine.start("Implement greet", read_json(ROOT / "examples" / "plan.json"))
            hello = engine.worktree / "hello.py"
            initial_mode = hello.stat().st_mode & 0o777
            # Permissions change the review snapshot while Git still reports a clean tree.
            hello.chmod(initial_mode ^ 0o020)
            with self.assertRaises(KeyboardInterrupt):
                self.engine(backend).resume(engine.run["id"])
            hello.chmod(initial_mode ^ 0o002)
            run = self.engine(backend).resume(engine.run["id"])

        self.assertEqual(run["status"], "completed")
        history = run["final_history"]
        self.assertEqual([record["status"] for record in history],
                         ["invalidated", "left_rejected", "rejected", "rejected", "approved"])
        self.assertNotIn("review", history[0])
        batch, = history[-1]["approved_batches"]
        calls = [call["packet"] for call in backend.calls if call["kind"] == "final_review"]
        self.assertEqual([len(packet["required_findings"]) for packet in calls], [0, 0, 30, 60, 60, 30])
        self.assertNotIn("prior_reviews_index", calls[0])
        for count, packet in enumerate(calls):
            rows = index_records(packet) if count else []
            self.assertEqual(len(rows), count)
            for row, record in zip(rows, history[:-1]):
                self.assert_review_row(row, record)
        self.assert_review_row(rows[-1], history[-1], batch=batch)
        self.assertNotIn("dispositions", rows[0])
        for packet in calls[-2:]:
            latest = packet["latest_prior_review"]
            self.assertEqual((latest["review_source"], latest["batch_count"]),
                             (history[-2]["review_source"], 1))

    def test_resume_between_batches_rebuilds_the_same_review_packet_from_the_ledger(self):
        build = PacketBuilder.runtime_packet
        projections = []
        original_engine = self.engine
        started = []

        def remember(backend):
            engine = original_engine(backend)
            started.append((backend, engine))
            return engine

        def interrupt(builder, packet, *, role, kind, task_id):
            built = build(builder, packet, role=role, kind=kind, task_id=task_id)
            pending = builder.context.run.get("pending_task", {})
            history = builder.context.run["review_history"].get("greet", [])
            if kind == "review" and pending.get("attempt") == 4 and len(history) == 4:
                projections.append(built)
                if len(projections) == 1:
                    raise KeyboardInterrupt()
            return built

        with patch.object(PacketBuilder, "runtime_packet", interrupt):
            with patch.object(self, "engine", remember), self.assertRaises(KeyboardInterrupt):
                self.rework(3, new=30)
            backend, engine = started[0]
            saved = read_json(engine.directory / "state.json")
            self.assertEqual(saved["pending_task"]["stage"], "reviewing")
            self.assertNotIn("prior_reviews", saved["pending_task"])
            self.assertEqual(len(saved["review_history"]["greet"]), 4)
            self.assertEqual(len(projections), 1)
            called = len(backend.calls)
            result = self.engine(backend).resume(saved["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(projections, [projections[0]] * 2)
        self.assertEqual([call["kind"] for call in backend.calls[called:]], ["review", "final_review"])
        resumed = backend.calls[called]["packet"]
        prior = saved["review_history"]["greet"][-2]
        self.assertEqual(resumed["latest_prior_review"]["review_source"], prior["review_source"])
        self.assertEqual(resumed["prior_reviews_index"], projections[0]["prior_reviews_index"])
        self.assertEqual(index_records(resumed)[-1]["dispatch_id"],
                         saved["review_history"]["greet"][-1]["review_source"]["dispatch_id"])

    def test_fourteen_rounds_reach_approval_within_a_fixed_context(self):
        """T6-1: thirteen rejections of five long findings, then approval, at context_chars 100000."""
        self.config.data["runtime"]["context_chars"] = LONG_REWORK_CONTEXT_CHARS
        backend, result, chars = self.rework(13)
        self.assertEqual(result["status"], "completed")
        self.assertIn("greet", result["accepted"])
        workers = [call for call in backend.calls if call["role"] == "worker"]
        reviews = [call for call in backend.calls if call["kind"] == "review"]
        self.assertEqual([len(call["packet"].get("required_findings", [])) for call in workers], [0] + [5] * 13)
        # The fourteenth candidate lacks 65 resolutions: two batches on one candidate.
        self.assertEqual([len(call["packet"].get("required_findings", [])) for call in reviews],
                         [5 * n for n in range(13)] + [60, 5])
        self.assertEqual((len(chars["implement"]), len(chars["review"])), (14, 15))
        self.assertLess(max(chars["implement"] + chars["review"]), LONG_REWORK_CONTEXT_CHARS)

    def test_fourteen_rounds_of_quoted_findings_reach_approval_within_the_default_context(self):
        """The same rework at the default context_chars, every finding quoting about 120 characters its basis holds.
        Measured: the fourteenth candidate's first batch, 60 rows, about 99.7K (the quotes add about 8.1K, which
        left about 0.3K under the earlier 100000); the largest worker about 55.4K, decide about 46.8K, the final
        review about 24.2K."""
        budget = self.config.data["runtime"]["context_chars"]
        self.assertEqual(budget, DEFAULTS["runtime"]["context_chars"])   # the checked-in harness.toml's is the default
        backend, result, chars = self.rework(13, basis=HELD_QUOTE_BASIS)
        self.assertEqual(result["status"], "completed")
        self.assertIn("greet", result["accepted"])
        # Every quote held: no review output was judged invalid and redone.
        self.assertEqual([entry["id"] for entry in result["dispatches"] if entry.get("status") == "invalid"], [])
        workers = [call for call in backend.calls if call["role"] == "worker"]
        reviews = [call for call in backend.calls if call["kind"] == "review"]
        self.assertEqual([len(call["packet"].get("required_findings", [])) for call in workers], [0] + [5] * 13)
        self.assertEqual([len(call["packet"].get("required_findings", [])) for call in reviews],
                         [5 * n for n in range(13)] + [60, 5])
        self.assertTrue(all(row["basis"] == HELD_QUOTE_BASIS for row in reviews[13]["packet"]["required_findings"]))
        self.assertLess(max(size for sizes in chars.values() for size in sizes), budget)


# Two whole-run rejections of thirty long findings, the second keeping the first thirty open: the registered plan's
# final review then needs more than the budget, every earlier dispatch less. Measured on the merged tree with a 116-
# and a 215-character temporary directory: the registered plan 79.3K and 80.7K (about 13 fewer for each character
# less), the largest earlier dispatch 56.6K and 58.2K; once raised to 100000, the largest dispatch 83.0K and 85.2K.
HISTORY_OVERFLOW_CONTEXT_CHARS = 67000
# A hundred verification commands: the first plan's commander input fits, while the empty plan's final review alone
# does not. Measured on the merged tree with a 116- and a 215-character temporary directory: the commander input (its
# redo) 55.4K and 55.5K, the empty plan's final review 61.3K at both.
FIXED_PART_OVERFLOW_CONTEXT_CHARS = 58400
DECIDE_KEY = "commander:decide:run"


def stop_fields(saved):
    """A saved stop without its diagnostic text: (the stop without data, its data without detail)."""
    return ({key: value for key, value in saved["stop"].items() if key != "data"},
            {key: value for key, value in saved["stop"]["data"].items() if key != "detail"})


class RegisteredPlanCapacityTests(RepoCase):
    """A revision's final review overflows only because the registered plan's history already does: no redo removes it."""

    def history(self, blocker=None):
        """Two whole-run rejections of thirty long findings, each answered by a revision; ``blocker`` blocks the first worker."""
        self.config.data["runtime"].update(context_chars=HISTORY_OVERFLOW_CONTEXT_CHARS, max_attempts=10)

        def change(backend, kwargs, packet, result):
            finals = sum(call["kind"] == "final_review" for call in backend.calls)
            if blocker and kwargs["role"] == "worker" and len(backend.calls) == 1:
                result.update(status="blocked", blocker_kind=blocker, blockers=["Dependency unavailable"])
            elif kwargs["kind"] == "final_review" and finals <= 2:
                for row in result.get("finding_dispositions", {}).values():
                    row.update(status="open", evidence=["hello.py still has the defect on this candidate"])
                set_review(result, [long_finding(finals, index) for index in range(30)])
            elif trigger_kind(kwargs, packet) == "final":
                task = copy.deepcopy(packet["original_tasks"][0])
                task.update(id=f"correct{finals}", depends_on=["greet"])
                revised(result, packet, "Resolve the final findings", new_tasks=[task])
            elif kwargs["role"] == "worker" and kwargs["task"]["id"].startswith("correct"):
                with (kwargs["cwd"] / "hello.py").open("a") as file:
                    file.write(f"# correction {finals}\n")
        return ScriptedBackend(change)

    def test_history_over_the_budget_keeps_the_judged_revision_until_the_budget_grows(self):
        backend = self.history()
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", read_json(ROOT / "examples" / "plan.json"))
        state = engine.directory / "state.json"
        held = read_json(state)
        stop, data = stop_fields(held)
        self.assertEqual((stop["kind"], stop["reason"]), ("budget", "proposal_capacity"))
        self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]), ("budget", "proposal_capacity"))
        # The registered plan alone overflows the budget: the load is its history's, not the proposal's.
        self.assertGreater(data["baseline_chars"], HISTORY_OVERFLOW_CONTEXT_CHARS)
        self.assertGreater(data["required_chars"], HISTORY_OVERFLOW_CONTEXT_CHARS)
        # The second revision was judged once and kept: no redo, nothing invalid, its receipt and original stay.
        commanders = [call for call in backend.calls if call["role"] == "commander"]
        self.assertEqual([call["packet"]["trigger"]["kind"] for call in commanders], ["final", "final"])
        self.assertNotIn("previous_invalid", commanders[-1]["packet"])
        receipt = held["commander_receipts"][DECIDE_KEY]
        entry = next(d for d in held["dispatches"] if d["id"] == receipt["dispatch_id"])
        self.assertEqual((entry["status"], [d for d in held["dispatches"] if d.get("status") == "invalid"]), ("completed", []))
        self.assertEqual((stop["source"]["dispatch_id"], stop["source"]["artifact_digest"]),
                         (receipt["dispatch_id"], receipt["artifact_digest"]))
        self.assertEqual(hashlib.sha256(Path(receipt["artifact"]).read_bytes()).hexdigest(), receipt["artifact_digest"])
        self.assertEqual((len(held["plan_history"]), set(held["accepted"])), (2, {"greet", "correct1"}))

        # A plain resume without a larger budget replays the same original to the same stop, calling no model.
        calls = len(backend.calls)
        with self.assertRaises(HarnessError):
            self.engine(backend).resume(held["id"])
        again = read_json(state)
        self.assertEqual(stop_fields(again), (stop, data))
        self.assertEqual((len(backend.calls), again["commander_receipts"], again["plan_history"]),
                         (calls, held["commander_receipts"], held["plan_history"]))

        # The measured proposal value lands the original. The later final review needs more.
        landed = walk_exit(self, engine.directory, ("budget", "proposal_capacity"), backend=backend,
                           expect_status="blocked", expect_code=3)
        self.assertEqual(landed["stop"]["data"]["scope"], "dispatch")
        self.assertIn("correct2", landed["accepted"])
        after = walk_exit(self, engine.directory, ("budget", "context_capacity"), backend=backend,
                          expect_status="completed")
        self.assertEqual([call["role"] for call in backend.calls[calls:]].count("commander"), 0)
        self.assertEqual(read_json(Path(after["plan_history"][2]["artifact"]))["source"]["dispatch_id"],
                         receipt["dispatch_id"])
        self.assertEqual((after["commander_receipts"], [d for d in after["dispatches"] if d.get("status") == "invalid"]),
                         ({}, []))
        self.assertEqual([record["status"] for record in after["final_history"]], ["rejected", "rejected", "approved"])
        self.assertIn("correct2", after["accepted"])

    def assert_recorded_input_replays_the_kept_revision(self, blocker):
        """Records holding an environment update or an operator answer: the scheduler's estimate of the
        registered plan would overflow first, yet a plain resume replays the kept revision to the same stop."""
        backend = self.history(blocker)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", read_json(ROOT / "examples" / "plan.json"))
        state = engine.directory / "state.json"
        blocked = read_json(state)
        if blocker == "environment":
            source = next(d["id"] for d in blocked["dispatches"] if d["role"] == "worker")
            value, option, field = ({"schema_version": 1, "task_id": "greet", "blocker_dispatch_id": source,
                                     "summary": "Operator installed the dependency", "checks": []},
                                    "environment_update", "environment_updates")
        else:
            value, option, field = ({"schema_version": 1, "request_id": blocked["decision_requests"][0]["id"],
                                     "task_id": "greet", "decision": "continue", "summary": "Continue as planned"},
                                    "operator_decision", "operator_decisions")
        path = self.outside / f"{blocker}.json"
        write_json(path, value)
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(blocked["id"], **{option: path})
        held = read_json(state)
        stop, data = stop_fields(held)
        self.assertEqual((len(held[field]), stop["kind"], stop["reason"]), (1, "budget", "proposal_capacity"))
        self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]), ("budget", "proposal_capacity"))
        self.assertGreater(data["baseline_chars"], HISTORY_OVERFLOW_CONTEXT_CHARS)
        receipt = held["commander_receipts"][DECIDE_KEY]
        original = Path(receipt["artifact"]).read_bytes()

        # The same budget: the plain resume replays the same original to the same stop, data and exits, calling no model.
        calls = len(backend.calls)
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(held["id"])
        again = read_json(state)
        self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]), ("budget", "proposal_capacity"))
        self.assertEqual(stop_fields(again), (stop, data))
        self.assertEqual(stops.project_ledger(again)["exits"], stops.project_ledger(held)["exits"])
        self.assertEqual((len(backend.calls), again["commander_receipts"], again["plan_history"], again[field]),
                         (calls, held["commander_receipts"], held["plan_history"], held[field]))
        self.assertEqual(Path(receipt["artifact"]).read_bytes(), original)

        # The proposal exit lands the original. A separate capacity gate guards the later review.
        landed = walk_exit(self, engine.directory, ("budget", "proposal_capacity"), backend=backend,
                           expect_status="blocked", expect_code=3)
        self.assertEqual(landed["stop"]["data"]["scope"], "dispatch")
        self.assertIn("correct2", landed["accepted"])
        after = walk_exit(self, engine.directory, ("budget", "context_capacity"), backend=backend,
                          expect_status="completed")
        self.assertNotIn("commander", [call["role"] for call in backend.calls[calls:]])
        self.assertEqual(read_json(Path(after["plan_history"][2]["artifact"]))["source"]["dispatch_id"],
                         receipt["dispatch_id"])
        self.assertEqual((after["commander_receipts"], [d for d in after["dispatches"] if d.get("status") == "invalid"]),
                         ({}, []))

    def test_an_environment_update_on_record_replays_the_kept_revision_to_the_same_stop(self):
        self.assert_recorded_input_replays_the_kept_revision("environment")

    def test_an_operator_answer_on_record_replays_the_kept_revision_to_the_same_stop(self):
        self.assert_recorded_input_replays_the_kept_revision("operator")

    def test_empty_plan_lower_bound_prevents_planning_until_raised(self):
        self.config.data["runtime"]["context_chars"] = FIXED_PART_OVERFLOW_CONTEXT_CHARS
        self.config.data["verification"]["commands"] = [
            {"cwd": ".", "argv": ["true", str(index)]} for index in range(100)
        ]
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", pause_after_plan=True)
        held = read_json(engine.directory / "state.json")
        stop, data = stop_fields(held)
        self.assertEqual((stop["kind"], stop["reason"]), ("budget", "context_capacity"))
        report = held["context_capacity"]
        self.assertEqual(report["assumptions"]["tasks"], 0)
        self.assertEqual(data, {
            "limit_key": "context_chars", "limit": FIXED_PART_OVERFLOW_CONTEXT_CHARS,
            "limit_value": report["required_chars"], "limit_basis": "required",
            "required_chars": report["required_chars"], "scope": "final_review", "empty_plan": True,
        })
        self.assertEqual((held["plan_history"], held["dispatches"], backend.calls), ([], [], []))
        code, errors = run_cli(self, backend, ["resume", held["id"], "--no-dispatch"])
        self.assertEqual(code, 3, errors)
        self.assertEqual(stop_fields(read_json(engine.directory / "state.json")), (stop, data))
        self.assertEqual(backend.calls, [])

        # The listed lower bound clears this gate. The returned plan adds
        # context and still needs more room.
        after = walk_exit(self, engine.directory, ("budget", "context_capacity"), backend=backend,
                          expect_status="blocked", expect_code=3)
        self.assertEqual(after["stop"]["reason"], "redo_exhausted")
        self.assertEqual([call["role"] for call in backend.calls], ["commander"] * 2)
        after = self.engine(backend).resume(held["id"], **self.raise_resume_limits(
            {"context_chars": report["projected_chars"] + 20000}))
        self.assertEqual(after["status"], "awaiting_approval")
        self.assertEqual([call["role"] for call in backend.calls], ["commander"] * 3)

    def test_worker_grants_added_before_first_judgment_make_empty_baseline_overflow(self):
        project = write_project_config(self.repo)
        self.config = Config.load(ROOT / "harness.toml", project)
        self.config.data["runtime"]["context_chars"] = FIXED_PART_OVERFLOW_CONTEXT_CHARS
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with patch.object(engine.services.receipts, "finish_commander_receipt", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                engine.start("Implement greet", pause_after_plan=True)
        state_path = engine.directory / "state.json"
        returned = read_json(state_path)
        receipt, = returned["commander_receipts"].values()
        original = Path(receipt["artifact"]).read_bytes()

        write_project_config(self.repo, worker_commands=[
            {"cwd": ".", "argv": ["true", str(index), "x" * 400]} for index in range(100)
        ])
        self.config = Config.load(ROOT / "harness.toml", project)
        self.config.data["runtime"]["context_chars"] = FIXED_PART_OVERFLOW_CONTEXT_CHARS
        resumed = self.engine(backend)
        with self.assertRaises(HarnessError):
            resumed.resume(returned["id"], no_dispatch=True)
        held = read_json(state_path)
        stop, data = stop_fields(held)
        self.assertEqual((stop["kind"], stop["reason"]), ("budget", "proposal_capacity"))
        self.assertEqual(stop["source"]["dispatch_id"], receipt["dispatch_id"])
        self.assertEqual(held["plan_history"], [])
        self.assertGreater(data["required_chars"], data["baseline_chars"])
        self.assertGreater(data["baseline_chars"], data["limit"])
        self.assertEqual(held["dispatches"][0]["status"], "completed")
        self.assertEqual(len(backend.calls), 1)

        after = walk_exit(self, engine.directory, ("budget", "proposal_capacity"), backend=backend,
                          expect_status="awaiting_approval")
        self.assertEqual(len(backend.calls), 1)
        self.assertEqual(after["plan_history"], [])
        self.assertEqual(after["stop"]["source"]["request_id"], stop["source"]["request_id"])
        after = approve_first_plan(self.engine(backend), after["id"], no_dispatch=True)
        self.assertEqual(after["commander_receipts"], {})
        revision = read_json(Path(after["plan_history"][0]["artifact"]))
        self.assertEqual(revision["source"]["dispatch_id"], receipt["dispatch_id"])
        self.assertEqual(Path(receipt["artifact"]).read_bytes(), original)


class BoundedReviewEvidenceTests(unittest.TestCase):
    def test_each_retained_review_has_a_full_excerpt_budget(self):
        review = maximum_review()
        tail = copy.deepcopy(review)
        tail["findings"][0]["evidence"][-1] = tail["findings"][0]["evidence"][-1][:-1] + "Z"
        latest = {"review": review, "artifact": "/run/latest.json", "review_source": {"dispatch_id": "R1"}}
        feedback = {"review": tail, "artifact": "/run/feedback.json", "review_dispatch_id": "R2"}
        digests = {"R1": review_digest(review), "R2": review_digest(tail)}
        projected = project_dispositions({"latest_prior_review": latest, "feedback": feedback}, {})
        packet = compact_held_reviews(projected, digests)
        for holder, original, dispatch in ((packet["latest_prior_review"], review, "R1"),
                                           (packet["feedback"], tail, "R2")):
            view = holder["review"]
            self.assertEqual(view, compact_review(original, holder["artifact"], REVIEW_CONTEXT_CHARS,
                                                  digest=digests[dispatch]))
            self.assertEqual(identities(view), identities(original))
            self.assertTrue(view["details_truncated"])
        self.assertNotEqual(packet["latest_prior_review"]["review"]["review_content_sha256"],
                            packet["feedback"]["review"]["review_content_sha256"])

    def test_feedback_deduplicates_a_review_by_its_dispatch_never_by_equal_content(self):
        """Design 1, 7.1 case 19: two dispatches that returned the same review are two reviews."""
        review = maximum_review()
        latest = {"review": review, "artifact": "/run/review.json", "review_source": {"dispatch_id": "R1"}}
        feedback = {"final_review": {"review": review, "artifact": "/run/review.json", "review_source": {"dispatch_id": "R1"}}}

        def shown(value):
            # Projection checks dispatch identity before replacing a review body.
            projected = project_dispositions({"latest_prior_review": latest, "feedback": compact_feedback(value)}, {})
            return compact_held_reviews(projected, {"R1": review_digest(review), "R2": review_digest(review)})["feedback"]
        compacted = shown(feedback)
        self.assertEqual(compacted["final_review"]["review_ref"], {"dispatch_id": "R1"})
        other = copy.deepcopy(feedback)
        other["final_review"].update(artifact="/run/other.json", review_source={"dispatch_id": "R2"})
        compacted = shown(other)
        self.assertIn("review", compacted["final_review"])
        self.assertNotIn("review_ref", compacted["final_review"])
        self.assertEqual(identities(compacted["final_review"]["review"]), identities(review))
        self.assertLess(len(dump(compacted)), 12000)
        # A task rejection names its dispatch beside its review.
        task = {"task_id": "greet", "review": review, "artifact": "/run/other.json", "review_dispatch_id": "R2"}
        self.assertNotIn("review_ref", shown(task))
        self.assertEqual(shown({**task, "review_dispatch_id": "R1"})["review_ref"], {"dispatch_id": "R1"})

    def test_review_without_full_artifact_is_never_silently_truncated(self):
        review = maximum_review()
        compacted = compact_held_reviews({"feedback": compact_feedback({"task_id": "t", "review": review})}, {})["feedback"]
        # Every finding and its evidence stay; only the memory approvals are not projected.
        self.assertEqual(compacted["review"], review_view(review))
        self.assertEqual(compacted["review"]["findings"], review["findings"])
        self.assertGreater(len(json.dumps(compacted)), 32000)

    def test_compacted_review_compacts_again_with_its_original_binding(self):
        review = maximum_review()
        review["finding_dispositions"] = {f"f{index}": {"status": "open", "evidence": ["x" * 200]}
                                          for index in range(1, 61)}
        artifact = "/run/final-3/final.json"
        digests = {"R3": review_digest(review)}
        # A decide packet bounds the trigger's record; a revision persists that trigger as feedback.
        record = {"artifact": artifact, "review": review, "review_source": {"dispatch_id": "R3"}}
        trigger = compact_held_reviews({"trigger": {"kind": "final", "final_review": record}}, digests)["trigger"]
        excerpt = trigger["final_review"]["review"]
        self.assertTrue(all(set(item) == {"id", "severity", "basis"} and set(item["basis"]) == {"kind"} for item in excerpt["findings"]))
        again = compact_held_reviews(
            {"feedback": compact_feedback({"revision": 2, "plan_artifact": "/run/plan-2.json", "trigger": trigger})}, digests)
        self.assertEqual(again["feedback"]["trigger"]["final_review"]["review"], excerpt)
        self.assertNotIn("full_review_artifact", excerpt)
        self.assertEqual((trigger["final_review"]["artifact"], excerpt["review_content_sha256"]),
                         (artifact, review_digest(review)))
        # A smaller share trims only the fields an excerpt still has, keeping its original digest;
        # the complete review is the caller's (enclosing record's) artifact, and without it nothing is trimmed.
        original = maximum_review()
        digest = review_digest(original)
        partial = compact_review(original, artifact, REVIEW_CONTEXT_CHARS, digest=digest)
        self.assertEqual(compact_review(partial, None, 2000, digest=digest), partial)
        smaller = compact_review(partial, artifact, 2000, digest=digest)
        self.assertTrue(all(set(item) == {"id", "severity", "basis"} and set(item["basis"]) == {"kind"} for item in smaller["findings"]))
        for value in (partial, smaller, compact_review(smaller, artifact, 2000, digest=digest)):
            self.assertNotIn("full_review_artifact", value)
            self.assertEqual(value["review_content_sha256"], review_digest(original))
            self.assertEqual(identities(value), identities(original))


if __name__ == "__main__":
    unittest.main()
