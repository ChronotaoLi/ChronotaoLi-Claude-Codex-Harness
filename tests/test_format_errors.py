"""Output verdicts keep parallel format failures together through recovery."""
from unittest.mock import patch

from harness.contracts import judge_review, review_schema, validate_plan, validate_required_commands
from harness.util import HarnessError
from test_harness import RepoCase
from test_invalid_output_redo import calls, decides, entries, plan
from test_runtime_changes import (ScriptedBackend, decided, error_paths, finding, frozen_review_input, review_sources,
                                  set_review, trigger_kind)


class FormatErrorTests(RepoCase):
    def test_review_redo_receives_format_and_output_semantic_errors(self):
        def change(backend, kwargs, packet, result):
            if kwargs["kind"] != "review":
                return
            review_number = len(calls(backend, "reviewer", "review"))
            if review_number == 1:
                result["summary"] = "s" * 4001
                basis = {**finding()["basis"], "quote": "q" * 301}
                set_review(result, [finding(evidence=[], basis=basis)])
            elif review_number == 2:
                set_review(result, [finding()])

        backend = ScriptedBackend(change)
        run = self.engine(backend).start("Implement greet", plan())
        self.assertEqual(run["status"], "completed")
        first, redo, next_candidate = entries(run, "reviewer", "review")
        self.assertEqual((first["status"], redo["status"], next_candidate["status"]),
                         ("invalid", "completed", "completed"))
        self.assertEqual(redo["retry_of"], first["id"])
        hint = calls(backend, "reviewer", "review")[1]["packet"]["previous_invalid"]
        self.assertEqual(hint["error"], first["error"])
        self.assertEqual(error_paths(hint["error"]), [
            "response.summary", "response.findings[0].basis.quote", "response.findings[0].evidence",
        ])

    def test_commander_redo_receives_both_format_errors_and_lands_plan(self):
        def change(backend, kwargs, packet, result):
            if trigger_kind(kwargs, packet) == "plan" and len(decides(backend, "plan")) == 1:
                result.update(instruction="i" * 4001, reason="r" * 4001)

        backend = ScriptedBackend(change)
        run = self.engine(backend).start("Implement greet")
        self.assertEqual(run["status"], "completed")
        first, redo = entries(run, "commander", "decide")
        self.assertEqual(redo["retry_of"], first["id"])
        self.assertEqual(run["original_tasks"][0]["id"], "greet")
        hint = decides(backend, "plan")[1]["packet"]["previous_invalid"]
        self.assertEqual(hint["error"], first["error"])
        self.assertEqual(error_paths(hint["error"]), ["response.instruction", "response.reason"])

    def assert_worker_feedback(self, count, paths):
        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker" and len(calls(backend, "worker")) == 1:
                result.update(status="blocked", blocker_kind="task", blockers=["Dependency missing"],
                              evidence=["e" * 4001] * count)
            if kwargs["role"] == "commander":
                decided(result, "implement", selected_task="greet", instruction="Continue with the task")

        backend = ScriptedBackend(change)
        run = self.engine(backend).start("Implement greet", plan())
        self.assertEqual(run["status"], "completed")
        first = entries(run, "worker")[0]
        self.assertEqual(first["status"], "invalid_blocked")
        error = decides(backend)[0]["packet"]["trigger"]["feedback"]["output_error"]
        self.assertEqual(error, first["error"])
        self.assertIn(f"（同一约束 response.evidence[] 共 {count} 处）", error)
        self.assertEqual(error_paths(error), paths)
        self.assertLess(len(error), 200)

    def test_worker_feedback_groups_two_overlong_evidence_entries(self):
        self.assert_worker_feedback(2, ["response.evidence[0]"])

    def test_worker_keeps_one_entry_group_even_when_the_array_is_oversize(self):
        self.assert_worker_feedback(25, ["response.evidence", "response.evidence[0]"])

    def test_review_uses_schema_order_for_fixed_keys_and_defers_basis_reads(self):
        rows = [{"key": "f1"}, {"key": "f2"}]
        inputs = frozen_review_input("t", rows)
        request = {"schema": review_schema(rows), "input": inputs}
        sources = review_sources(request, None)
        disposition = {"status": "resolved", "evidence": ["e" * 4001]}
        result = {"summary": "Review complete", "findings": [finding()], "approved_memory_keys": [],
                  "finding_dispositions": {"f2": disposition, "f1": disposition}}
        with patch("harness.contracts.review_basis_errors", side_effect=AssertionError("format must pass first")):
            judgment = judge_review(result, request, sources)
        self.assertEqual((judgment.state, judgment.readable), ("invalid", True))
        self.assertEqual(error_paths(judgment.error), ["response.finding_dispositions.f1.evidence[0]"])
        self.assertIn("（同一约束 response.finding_dispositions.*.evidence[] 共 2 处）", str(judgment.error))

        result.update(summary=7, findings="unreadable")
        judgment = judge_review(result, request, sources)
        self.assertEqual((judgment.state, judgment.readable), ("invalid", False))
        self.assertEqual(error_paths(judgment.error), ["response.summary"])

    def test_plan_and_command_entries_aggregate_format_errors(self):
        broken_plan = plan()
        task = broken_plan["tasks"][0]
        task.update(title=" ", skills=["invalid skill"])
        with self.assertRaises(HarnessError) as caught:
            validate_plan(broken_plan)
        self.assertEqual(error_paths(caught.exception), ["response.tasks[0].title", "response.tasks[0].skills[0]"])

        task.update(required_commands=[{"cwd": "c" * 4097, "argv": ["make"]}],
                    self_checks=[{"cwd": ".", "argv": []}])
        with self.assertRaises(HarnessError) as caught:
            validate_required_commands(task)
        self.assertEqual([error.split(":")[0] for error in str(caught.exception).split("；")],
                         ["task.required_commands[0].cwd", "task.self_checks[0].argv"])
