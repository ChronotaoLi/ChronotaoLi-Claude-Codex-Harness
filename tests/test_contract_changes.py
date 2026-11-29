import copy
import tempfile
import unittest
from pathlib import Path

from harness.contracts import (DECIDE, review_approved, review_schema, task_revision_error, validate, validate_decision,
                               validate_plan, validate_revision)
from harness.memory import validate_proposals
from harness.util import HarnessError
from test_runtime_changes import UNHELD_BASIS, finding as runtime_finding, validate_work_contract, validated_review


def task(ident="implement", depends_on=None):
    return {"id": ident, "title": ident, "description": "Implement original requirement",
            "depends_on": depends_on or [], "allowed_paths": ["src/*", "tests/*"],
            "acceptance": ["Original requirement remains observable"], "skills": []}


def finding(ident="edge-case", severity="blocking", **fields):
    return runtime_finding(severity, id=ident, location="src/value.py:12", message="Empty inputs fail",
                           evidence=["An empty input raises IndexError"], **fields)


def review(findings=None, approved_keys=None):
    return {"summary": "Independent inspection complete",
            "findings": findings or [], "approved_memory_keys": approved_keys or []}


class RevisionContractTests(unittest.TestCase):
    def assert_refused_by_append_rule(self, original, revised):
        """``revised`` is a valid plan that the runtime's append-only rule alone refuses."""
        validate_plan({"tasks": revised})
        self.assertIsNotNone(task_revision_error(original, revised))
        with self.assertRaises(HarnessError):
            validate_revision(original, revised, set())

    def test_revision_adds_prerequisite_without_losing_original_obligations(self):
        original = [task()]
        revised = copy.deepcopy(original)
        revised[0]["depends_on"] = ["foundation"]
        prerequisite = task("foundation")
        prerequisite["allowed_paths"] = ["src/*"]
        revised.append(prerequisite)
        self.assertEqual(validate_revision(original, revised, set()), revised)
        self.assertEqual(original[0]["depends_on"], [])
        # Existing tasks keep their places: a new task goes after them.
        self.assert_refused_by_append_rule(original, [prerequisite, revised[0]])

    def test_revision_cannot_rewrite_an_unaccepted_task_definition(self):
        original = [task()]
        original[0]["required_commands"] = []
        for field, value in (("title", "Renamed"), ("description", "Rewritten requirement"),
                             ("skills", ["new-skill"]), ("acceptance", ["Original requirement remains observable", "More"]),
                             ("self_checks", [{"cwd": ".", "argv": ["make", "check"]}])):
            revised = copy.deepcopy(original)
            revised[0][field] = value
            revised[0]["allowed_paths"].append("src/new.py")  # otherwise a valid change: only the field is wrong
            with self.subTest(field=field):
                self.assert_refused_by_append_rule(original, revised)
        # An existing empty list is a field of the definition: dropping it is not appending to it.
        revised = copy.deepcopy(original)
        del revised[0]["required_commands"]
        revised[0]["allowed_paths"].append("src/new.py")
        self.assert_refused_by_append_rule(original, revised)
        revised[0]["required_commands"] = []
        self.assertEqual(validate_revision(original, revised, set()), revised)
        # The same holds for an optional field no revision may touch: keeping it is the only difference.
        original[0]["self_checks"] = []
        self.assert_refused_by_append_rule(original, revised)
        revised[0]["self_checks"] = []
        self.assertEqual(validate_revision(original, revised, set()), revised)

    def test_revision_preserves_accepted_task_exactly(self):
        original = [task("foundation"), task(depends_on=["foundation"])]
        for field, value in (("title", "renamed"), ("description", "different"),
                             ("skills", ["new-skill"]), ("depends_on", ["implement"])):
            revised = copy.deepcopy(original)
            revised[0][field] = value
            with self.subTest(field=field), self.assertRaises(HarnessError):
                validate_revision(original, revised, {"foundation"})

    def test_revision_cannot_drop_rename_weaken_or_expand_existing_task(self):
        original = [task()]
        variants = [[task("renamed")]]
        for field, value in (("acceptance", ["Simpler obligation"]),
                             ("allowed_paths", ["*"]), ("allowed_paths", ["src/*"])):
            revised = copy.deepcopy(original)
            revised[0][field] = value
            variants.append(revised)
        for revised in variants:
            with self.subTest(revised=revised), self.assertRaises(HarnessError):
                validate_revision(original, revised, set())

    def test_revision_cannot_remove_or_reorder_dependency_or_create_cycle(self):
        original = [task("foundation"), task("base"), task(depends_on=["foundation", "base"])]
        for change in ("remove", "reorder", "cycle"):
            revised = copy.deepcopy(original)
            if change == "cycle":
                revised[0]["depends_on"] = ["implement"]
            else:
                # Dependencies only append: the same set in another order is not a prefix.
                revised[2]["depends_on"] = ["foundation"] if change == "remove" else ["base", "foundation"]
            with self.subTest(change=change), self.assertRaises(HarnessError):
                validate_revision(original, revised, set())
        revised = copy.deepcopy(original)
        revised[1]["depends_on"].append("foundation")
        self.assertEqual(validate_revision(original, revised, set()), revised)

    def test_new_tasks_cannot_introduce_new_scope_patterns(self):
        from harness.contracts import ScopeExtensionRequired
        original = [task()]
        for scope in (["*"], ["secrets/*"]):  # not provable inside src/* or tests/*: a gap, never accepted
            corrective = task("corrective")
            corrective["allowed_paths"] = scope
            with self.subTest(scope=scope), self.assertRaises(ScopeExtensionRequired) as caught:
                validate_revision(original, original + [corrective], set())
            self.assertEqual(caught.exception.gaps, {"corrective": scope})
            gaps = {}
            validate_revision(original, original + [corrective], set(), gaps=gaps)
            self.assertEqual(gaps, {"corrective": scope})
        corrective = task("corrective")
        corrective["allowed_paths"] = ["src/new.py"]  # a concrete path src/* already matches
        self.assertEqual(validate_revision(original, original + [corrective], set())[-1]["allowed_paths"], ["src/new.py"])

    def test_revision_rejects_noop_reordering_and_limit_bypass(self):
        original = [task("one"), task("two")]
        # A copy passes the append rule and is still refused: it changes nothing.
        self.assertIsNone(task_revision_error(original, copy.deepcopy(original)))
        with self.assertRaises(HarnessError):
            validate_revision(original, copy.deepcopy(original), set())
        # A valid change in the original order lands; the same change with the tasks reordered does not.
        changed = copy.deepcopy(original)
        changed[1]["allowed_paths"].append("src/new.py")
        self.assertEqual(validate_revision(original, changed, set()), changed)
        self.assert_refused_by_append_rule(original, list(reversed(changed)))
        with self.assertRaises(HarnessError):
            validate_revision(original, original + [task("three")], {"missing"})

    def test_ask_contract_retains_explicit_question(self):
        ask = {"action": "ask", "selected_task": "", "instruction": "", "reason": "External credentials are unavailable",
               "new_tasks": [], "updates": []}
        validate(ask, DECIDE)
        self.assertEqual(validate_decision(ask, tasks=[task()], accepted={}, ready=["one"]), ("ask", None, {}))
        for change in ({"reason": ""}, {"reason": " \n"}, {"selected_task": "one"}, {"new_tasks": [task("two")]}):
            with self.subTest(change=change), self.assertRaises(HarnessError):
                validate_decision({**ask, **change}, tasks=[task()], accepted={}, ready=["one"])

    def test_blank_acceptance_and_scope_do_not_create_obligations(self):
        for field in ("acceptance", "allowed_paths"):
            original = task()
            original[field] = [" \n "]
            with self.subTest(field=field), self.assertRaises(HarnessError):
                validate_plan({"tasks": [original]})


class AcceptanceContractTests(unittest.TestCase):
    def test_advisory_findings_do_not_block_approval(self):
        # An advisory basis has only its shape checked: one no source holds still approves.
        result = review([finding(severity="advisory", basis=UNHELD_BASIS)])
        validated_review(result)
        self.assertTrue(review_approved(result))
        # Approval is derived from the whole output: beside the same advisory finding, a required finding
        # answered open is a valid rejection.
        result["finding_dispositions"] = {"f1": {"status": "open", "evidence": ["Empty inputs still fail"]}}
        validated_review(result, review_schema([{"key": "f1"}]))
        self.assertFalse(review_approved(result))

    def test_a_blocking_finding_is_never_approved(self):
        result = review([finding()])
        validated_review(result)
        self.assertFalse(review_approved(result))

    def test_blocking_findings_need_evidence_and_a_basis_that_holds(self):
        for changes in ({"evidence": []}, {"basis": UNHELD_BASIS}):
            problem = {**finding(), **changes}
            with self.subTest(changes=changes), self.assertRaises(HarnessError):
                validated_review(review([problem]))

    def test_memory_approval_is_independent_of_the_review_verdict(self):
        # Approvals are an optional product: unknown or malformed approvals
        # never make the review itself invalid; they are filtered on their own.
        for approved in (["architecture.storage"], ["unknown"], "not a list"):
            with self.subTest(approved=approved):
                accepted = {**review(), "approved_memory_keys": approved}
                self.assertIs(validated_review(accepted), accepted)
                self.assertTrue(review_approved(accepted))
        self.assertEqual(review()["approved_memory_keys"], [])

    def test_worker_blocker_classification_is_consistent(self):
        completed = {"status": "completed", "summary": "Complete", "evidence": [],
                     "blockers": [], "blocker_kind": "none", "proposed_memories": [],
                     "commit_message": {"subject": "Complete the task", "body": ""}}
        validate_work_contract(completed)
        for change in ({"blocker_kind": "task"}, {"blockers": ["Missing dependency"]},
                       {"status": "blocked"}):
            with self.subTest(change=change), self.assertRaises(HarnessError):
                validate_work_contract({**completed, **change})
        for kind in ("task", "environment"):
            validate_work_contract({**completed, "status": "blocked", "blockers": ["Dependency unavailable"],
                           "blocker_kind": kind})

    def test_worker_proposals_are_bounded_and_unique_on_their_own(self):
        proposal = {"key": "architecture.storage", "abstract": "Storage", "content": "SQLite",
                    "source_paths": ["src/store.py"]}
        result = {"status": "completed", "summary": "Complete", "evidence": [],
                  "blockers": [], "blocker_kind": "none", "proposed_memories": [proposal],
                  "commit_message": {"subject": "Complete the task", "body": ""}}
        validate_work_contract(result)
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "src").mkdir()
            (Path(root) / "src" / "store.py").write_text("store = 1\n")
            self.assertEqual(len(validate_proposals([proposal], root)), 1)
            for proposals in ([proposal, proposal], [{**proposal, "content": "x" * 8001}],
                              [{**proposal, "key": "../operator"}], [{**proposal, "source_paths": []}]):
                with self.subTest(proposals=proposals):
                    # The proposals are rejected alone; the worker result stays valid.
                    validate_work_contract({**result, "proposed_memories": proposals})
                    with self.assertRaises(HarnessError):
                        validate_proposals(proposals, root)


if __name__ == "__main__":
    unittest.main()
