import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest

from harness.config import DEFAULTS
from harness.context import (REVIEW_CONTEXT_CHARS, compact_feedback, compact_held_reviews, compact_review,
                             compact_reviews, review_digest, review_view)
from harness import stops
from harness.contracts import BASIS_KINDS, review_approved
from harness.input_projection import project_dispositions
from harness.util import HarnessError, dump, read_json, write_json
from test_harness import RepoCase, ROOT, walk_exit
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


# One constrained budget for BoundedReviewLifecycleTests; longer shared role text (RULES, skills) raises its floor.
# The largest prompt of the tests that keep it, the first worker's, measured on the merged tree: 27.7K with a 116- and
# a 215-character temporary directory alike.
CONSTRAINED_CONTEXT_CHARS = 29000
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
                self.assert_full_evidence(packet["prior_reviews"][0], rejected)
                self.assertTrue(packet["feedback"]["review_in_prior_reviews"])
                with (kwargs["cwd"] / "hello.py").open("a") as file:
                    file.write("# correction reviewed in a fresh dispatch\n")
            elif kwargs["kind"] == "review" and count == 2:
                self.assert_full_evidence(packet["prior_reviews"][0], rejected)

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
                self.assert_full_evidence(packet["prior_reviews"][0], rejected)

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


class RepeatedFinalRejectionTests(RepoCase):
    """A final excerpt reaches the correction worker inside the persisted decide trigger."""

    def reject_finals(self, rejections, long_dispositions=False):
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
        self.config.data["runtime"]["max_attempts"] = 10
        backend = ScriptedBackend(change)
        return backend, self.engine(backend)

    def assert_bound_final_feedback(self, backend, engine, task_id):
        """The correction worker got the last rejection's excerpt, bound to the saved review."""
        worker = [call for call in backend.calls if call["role"] == "worker" and call["task_id"] == task_id]
        self.assertEqual(len(worker), 1)
        record = worker[0]["packet"]["feedback"]["trigger"]["final_review"]
        excerpt = record["review"]
        rejected = engine.run["final_history"][int(task_id.removeprefix("correct")) - 1]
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
        backend, engine = self.reject_finals(3)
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
        backend, engine = self.reject_finals(2, long_dispositions=True)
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
    """Rule 14: a long rework stays within a fixed context once earlier mappings leave prior_reviews."""

    PINNED_TEMPORARY_DIRECTORY = frozenset({"test_fourteen_rounds_reach_approval_within_a_fixed_context"})

    def setUp(self):
        usable = os.access(SHORT_TEMPORARY_DIRECTORY, os.W_OK | os.X_OK)
        if usable and self._testMethodName in self.PINNED_TEMPORARY_DIRECTORY:
            self.addCleanup(setattr, tempfile, "tempdir", tempfile.tempdir)
            tempfile.tempdir = SHORT_TEMPORARY_DIRECTORY
        super().setUp()

    def rework(self, rejections, new=5, **fields):
        """Every worker changes the candidate; the first ``rejections`` task reviews each report ``new`` findings
        (``fields`` replace a long finding's others).

        Returns the backend, the run and each dispatch kind's required_chars in dispatch order.
        """
        self.config.data["runtime"]["max_attempts"] = 30
        rejected = []

        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                with (Path(kwargs["cwd"]) / "hello.py").open("a", encoding="utf-8") as stream:
                    stream.write(f"# rework {sum(call['role'] == 'worker' for call in backend.calls)}\n")
                for claim in result.get("repair_claims", {}).values():
                    claim["summary"] = ("Added the guard to the second branch and a test that drives the "
                                        "rejected value through it; the first branch keeps its earlier fix.")
            elif kwargs["kind"] == "review":
                for row in result.get("finding_dispositions", {}).values():
                    row["evidence"] = ["Re-read the changed handler: the guard now covers both branches and "
                                       "the new test drives the rejected value through the second branch.",
                                       "Verification output shows the new test passing on this candidate."]
                if len(rejected) < rejections:
                    rejected.append(True)
                    set_review(result, [long_finding(len(rejected), index, **fields) for index in range(new)],
                               summary="Changes requested. " * 20)
        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        result = engine.start("Implement greet", read_json(ROOT / "examples" / "plan.json"))
        chars = {}
        for entry in result["dispatches"]:
            if entry.get("invoked") and entry["role"] in ("commander", "worker", "reviewer"):
                report = read_json(engine.directory / "dispatches" / entry["id"] / "context-report.json")
                chars.setdefault(entry["kind"], []).append(report["required_chars"])
        return backend, result, chars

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
        self.assertGreater(data["registered_plan_chars"], HISTORY_OVERFLOW_CONTEXT_CHARS)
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

        # Raised: the listed plain resume lands that same original, and the run goes on to its final approval.
        self.config.data["runtime"]["context_chars"] = 100000
        after = walk_exit(self, engine.directory, ("budget", "proposal_capacity"), backend=backend,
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
        self.assertGreater(data["registered_plan_chars"], HISTORY_OVERFLOW_CONTEXT_CHARS)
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

        # Raised: the listed plain resume lands that same original without a commander call.
        self.config.data["runtime"]["context_chars"] = 100000
        after = walk_exit(self, engine.directory, ("budget", "proposal_capacity"), backend=backend,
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

    def test_a_first_plan_over_the_budget_by_the_empty_plan_alone_is_still_invalid_and_redone(self):
        """A first plan has no registered plan: its first judgment over the budget stays invalid output."""
        self.config.data["runtime"]["context_chars"] = FIXED_PART_OVERFLOW_CONTEXT_CHARS
        self.config.data["verification"]["commands"] = [{"cwd": ".", "argv": ["true", str(index)]} for index in range(100)]
        self.config.validate(self.config.data)
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet")
        held = read_json(engine.directory / "state.json")
        stop, data = stop_fields(held)
        self.assertEqual((stop["kind"], stop["reason"], data.get("role")), ("invalid_output", "redo_exhausted", "commander"))
        self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]), ("invalid_output", "redo_exhausted"))
        self.assertNotIn("registered_plan_chars", data)
        commanders = [call for call in backend.calls if call["role"] == "commander"]
        self.assertEqual((len(backend.calls), len(commanders)), (2, 2))
        self.assertIn("previous_invalid", commanders[1]["packet"])
        entries = [d for d in held["dispatches"] if d["role"] == "commander"]
        self.assertEqual([d["status"] for d in entries], ["invalid", "invalid"])
        self.assertEqual(entries[1]["retry_of"], entries[0]["id"])
        self.assertEqual((held["commander_receipts"], held["tasks"], held["plan_history"]), ({}, [], []))


class BoundedReviewEvidenceTests(unittest.TestCase):
    def test_changed_truncated_tail_is_not_deduplicated_or_hidden_by_later_approval(self):
        first = maximum_review()
        second = copy.deepcopy(first)
        second["findings"][0]["evidence"][-1] = second["findings"][0]["evidence"][-1][:-1] + "Z"
        history = [{"review": first, "artifact": "/run/first-review.json"},
                   {"review": second, "artifact": "/run/second-review.json"},
                   {"review": review_output(summary="Reviewed later candidate", approved_memory_keys=[]),
                    "artifact": "/run/third-review.json"}]
        before = copy.deepcopy(history)
        compacted = compact_reviews(history)
        self.assertEqual(history, before)
        self.assertEqual([item["artifact"] for item in compacted], [item["artifact"] for item in history])
        findings = [item for record in compacted for item in record["review"]["findings"]]
        self.assertEqual(len(findings), 31)
        self.assertEqual(sum(item["id"] == first["findings"][0]["id"] for item in findings), 2)
        self.assertEqual(set(identities({"findings": findings})), set(identities(first)))
        self.assertTrue(compacted[0]["review"]["details_truncated"])
        self.assertTrue(compacted[1]["review"]["details_truncated"])

    def test_feedback_deduplicates_a_review_by_its_dispatch_never_by_equal_content(self):
        """Design 1, 7.1 case 19: two dispatches that returned the same review are two reviews."""
        review = maximum_review()
        history = compact_reviews([{"review": review, "artifact": "/run/review.json", "review_source": {"dispatch_id": "R1"}}])
        feedback = {"final_review": {"review": review, "artifact": "/run/review.json", "review_source": {"dispatch_id": "R1"}}}

        def shown(value):
            # A packet omits a feedback review its prior_reviews holds, once its reviews are checked, then bounds the rest.
            projected = project_dispositions({"prior_reviews": history, "feedback": compact_feedback(value)}, {})
            return compact_held_reviews(projected, {"R1": review_digest(review), "R2": review_digest(review)})["feedback"]
        compacted = shown(feedback)
        self.assertTrue(compacted["final_review"]["review_in_prior_reviews"])
        other = copy.deepcopy(feedback)
        other["final_review"].update(artifact="/run/other.json", review_source={"dispatch_id": "R2"})
        compacted = shown(other)
        self.assertIn("review", compacted["final_review"])
        self.assertNotIn("review_in_prior_reviews", compacted["final_review"])
        self.assertEqual(identities(compacted["final_review"]["review"]), identities(review))
        self.assertLess(len(dump(compacted)), 12000)
        # A task rejection names its dispatch beside its review.
        task = {"task_id": "greet", "review": review, "artifact": "/run/other.json", "review_dispatch_id": "R2"}
        self.assertNotIn("review_in_prior_reviews", shown(task))
        self.assertTrue(shown({**task, "review_dispatch_id": "R1"})["review_in_prior_reviews"])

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
