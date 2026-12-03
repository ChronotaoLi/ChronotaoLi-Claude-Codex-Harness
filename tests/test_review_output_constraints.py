import copy
import unittest
from types import SimpleNamespace

from harness.adapters import provider_schema
from harness.contracts import (PROTOCOL_DOCUMENTS, REVIEW, envelope, review_output_constraints, review_schema,
                               review_sources, validate_review)
from harness.task_lifecycle import TaskLifecycle
from harness.util import HarnessError
from test_runtime_changes import UNHELD_BASIS, finding as runtime_finding, frozen_review_input, validated_review


def finding(ident="empty-input", **changes):
    return runtime_finding(**{"id": ident, "location": "src/value.py:12", "message": "Empty input raises IndexError",
                              "evidence": ["value([]) raises IndexError"], **changes})


def review(findings=(), approved_keys=()):
    return {"summary": "Inspected the input handling",
            "findings": list(findings), "approved_memory_keys": list(approved_keys)}


class ReviewOutputConstraintTests(unittest.TestCase):
    def constraints(self, proposed_keys=(), schema=REVIEW):
        return {(item["path"], repr(item.get("if"))): item for item in review_output_constraints(
            envelope(schema, "implement", "dispatch-1"), proposed_keys, ["implement"], [])}

    def bound(self, path):
        return self.constraints()[(path, "None")]

    def assert_semantic_rejection(self, result, schema=REVIEW):
        with self.assertRaises(HarnessError):
            validated_review(result, schema)

    def filtered(self, review_result, proposal_keys):
        """Approvals are filtered on their own (R8); return kept keys and discard events."""
        events = []
        lifecycle = SimpleNamespace(context=SimpleNamespace(
            event=lambda name, **fields: events.append((name, fields))))
        kept = TaskLifecycle.approved_memory_keys(
            lifecycle, "implement", review_result, [{"key": key} for key in proposal_keys])
        return kept, [fields["discarded_keys"] for name, fields in events
                      if name == "memory_proposals_discarded"]

    def test_finding_labels_may_repeat_because_identity_is_position(self):
        bounds = self.bound("response.findings")
        self.assertNotIn("uniqueBy", bounds)
        self.assertEqual(bounds["maxItems"], 30)
        first = finding()
        second = finding(message="A different defect uses the same ID")
        validated_review(review([first, second]))

    def test_blocking_condition_preserves_advisory_without_evidence(self):
        constraint = self.constraints()[("response.findings[]", repr({"properties": {"severity": {"enum": ["blocking"]}}}))]
        # Only evidence: whether the basis holds cannot be written as a constraint.
        self.assertEqual(constraint["then"], {"properties": {"evidence": {"minItems": 1}}})
        validated_review(review([finding()]))
        self.assert_semantic_rejection(review([finding(evidence=[])]))
        self.assert_semantic_rejection(review([finding(basis=UNHELD_BASIS)]))
        # An advisory finding needs no evidence, and its basis has only its shape checked.
        validated_review(review([finding(severity="advisory", basis=UNHELD_BASIS, evidence=[])]))

    def test_basis_conditions_name_the_source_each_kind_quotes(self):
        """kind task names a quotable task, goal names nothing, protocol one of the documents the review received,
        operator the constraint record it received; the runtime refuses a blocking finding outside each, and accepts
        one inside with a quote its source holds."""
        record, other = "task-constraints_" + "a" * 64, "task-constraints_" + "b" * 64
        conditions = {item["if"]["properties"]["kind"]["enum"][0]: item["then"]["properties"]["ref"]
                      for item in review_output_constraints(envelope(REVIEW, "implement", "dispatch-1"), (), ["implement"],
                                                            [record])
                      if item["path"] == "response.findings[].basis"}
        self.assertEqual(conditions, {"task": {"enum": ["implement"]}, "goal": {"maxLength": 0},
                                      "protocol": {"enum": list(PROTOCOL_DOCUMENTS)}, "operator": {"enum": [record]}})
        data = frozen_review_input("implement", [])
        data["packet"].update(goal="Keep empty input handling",
                              task={"id": "implement", "title": "Handle empty input",
                                    "description": "value([]) returns None", "acceptance": ["Empty input is accepted"]},
                              task_constraint={"id": record, "summary": "Return None; raise nothing."})
        data.update(rules="RULES: findings name their basis.", role_skill="Skill: check the whole diff.")
        sources = review_sources({"input": data}, None)
        def satisfies(kind, ref):
            rule = conditions[kind]
            return ref in rule["enum"] if "enum" in rule else len(ref) <= rule["maxLength"]

        held = [("task", "implement", "Empty input is accepted"), ("goal", "", "empty input"),
                ("protocol", "RULES", "name their basis"), ("protocol", "harness-reviewer", "the whole diff"),
                ("operator", record, "raise nothing")]
        outside = [("task", "other", "Empty input is accepted"), ("goal", "goal", "empty input"),
                   ("protocol", "harness-worker", "name their basis"), ("operator", other, "raise nothing")]
        for kind, ref, quote in held:
            with self.subTest(held=(kind, ref)):
                self.assertTrue(satisfies(kind, ref))
                validate_review(review([finding(basis={"kind": kind, "ref": ref, "quote": quote})]), REVIEW, sources)
        for kind, ref, quote in outside:
            with self.subTest(outside=(kind, ref)):
                self.assertFalse(satisfies(kind, ref))
                with self.assertRaises(HarnessError):
                    validate_review(review([finding(basis={"kind": kind, "ref": ref, "quote": quote})]), REVIEW, sources)

    def test_resolved_and_open_dispositions_need_evidence(self):
        schema = review_schema([{"key": "f1"}, {"key": "f2"}])
        constraint = self.constraints(schema=schema)[(
            "response.finding_dispositions.*", repr({"properties": {"status": {"enum": ["resolved", "open"]}}}))]
        self.assertEqual(constraint["then"], {"properties": {"evidence": {"minItems": 1}}})
        checked = {"status": "resolved", "evidence": ["Checked the candidate"]}
        for status in ("resolved", "open"):
            with self.subTest(status=status):
                self.assert_semantic_rejection(
                    {**review(), "finding_dispositions": {"f1": checked, "f2": {"status": status, "evidence": []}}}, schema)
        # Outside the condition: not_checked beside an open row needs no evidence.
        validated_review({**review(), "finding_dispositions": {
            "f1": {"status": "open", "evidence": ["Still fails"]}, "f2": {"status": "not_checked", "evidence": []}}}, schema)
        # A review without required findings has no disposition condition.
        self.assertFalse(any(path == "response.finding_dispositions.*" for path, _ in self.constraints()))

    def test_approval_subset_uses_current_proposals_and_does_not_mutate_schema(self):
        schema = envelope(REVIEW, "implement", "dispatch-1")
        before = copy.deepcopy(schema)
        provider_before = provider_schema(schema, "claude")
        keys = ["storage.format", "storage.ttl"]
        constraints = {item["path"]: item for item in review_output_constraints(schema, keys, ["implement"], [])}
        self.assertEqual(schema, before)
        self.assertEqual(provider_schema(schema, "claude"), provider_before)
        approval = constraints["response.approved_memory_keys"]
        self.assertEqual(approval["subsetOf"], keys)
        self.assertEqual(approval["maxItems"], 8)
        self.assertTrue(approval["uniqueItems"])
        # The review contract does not judge approvals; they are filtered alone.
        for approved, kept, discarded in (([keys[0]], [keys[0]], []), (keys, keys, []), ([], [], []),
                                          (["invented"], [], [["invented"]]),
                                          ([keys[0], keys[0]], [keys[0]], [[keys[0]]])):
            with self.subTest(approved=approved):
                result = review(approved_keys=approved)
                self.assertIs(validated_review(result), result)
                self.assertEqual(self.filtered(result, keys), (kept, discarded))
        keys.append("new-proposal")
        self.assertNotIn("new-proposal", approval["subsetOf"])

    def test_final_review_cannot_approve_any_memory(self):
        constraints = {item["path"]: item for item in review_output_constraints(
            envelope(REVIEW, "final", "final-dispatch"), (), ["implement"], [])}
        approval = constraints["response.approved_memory_keys"]
        self.assertEqual(approval["maxItems"], 0)
        self.assertEqual(approval["subsetOf"], [])
        validated_review(review())
        approved = review(approved_keys=["storage.format"])
        self.assertIs(validated_review(approved), approved)
        self.assertEqual(self.filtered(approved, []), ([], [["storage.format"]]))


if __name__ == "__main__":
    unittest.main()
