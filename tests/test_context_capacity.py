import contextlib
import copy
import io
import json
import unittest
from pathlib import Path

from harness import limits as run_limits
from harness.config import DEFAULTS
from harness.context import ContextCapacityError, compact_plan, compose, prompt_json
from harness.contracts import apply_revision, task_revision_error
from harness.util import HarnessError, dump, read_json
from test_harness import RepoCase, ROOT, walk_exit, published_and_paused
from test_runtime_changes import ScriptedBackend, finding, revised, set_review, trigger_kind, update


def reconstruct(packet):
    tasks = copy.deepcopy(packet[packet.get("tasks_ref", packet.get("tasks_base_ref"))])
    by_id = {task["id"]: task for task in tasks}
    for update in packet.get("tasks_delta", {}).get("updates", []):
        by_id[update["id"]]["depends_on"].extend(update.get("add_depends_on", []))
        by_id[update["id"]]["allowed_paths"].extend(update.get("add_allowed_paths", []))
        if update.get("add_required_commands"):
            by_id[update["id"]].setdefault("required_commands", []).extend(update["add_required_commands"])
    tasks.extend(copy.deepcopy(packet.get("tasks_delta", {}).get("new_tasks", [])))
    return tasks


class PlanCompactionTests(unittest.TestCase):
    def test_consolidated_delta_reconstructs_multiple_revisions_without_repeating_obligations(self):
        original = read_json(ROOT / "examples" / "plan.json")["tasks"]
        first = copy.deepcopy(original[0])
        first.update(id="prepare", title="Prepare", description="First prerequisite")
        current = apply_revision(original, {
            "action": "revise", "reason": "Need prerequisite", "new_tasks": [first],
            "updates": [update(original[0], deps=["prepare"])],
        }, set())
        second = copy.deepcopy(first)
        second.update(id="document", description="Document integration", depends_on=["greet"])
        # A later revision appends to a task an earlier one added: the delta carries it inside new_tasks.
        current = apply_revision(current, {
            "action": "revise", "reason": "Check the prerequisite", "new_tasks": [second],
            "updates": [update(first, commands=[{"cwd": ".", "argv": ["python3", "-m", "unittest", "prepare_test"]}])],
        }, set())
        # A third revision appends scope and a prerequisite command to an unaccepted original task.
        current = apply_revision(current, {
            "action": "revise", "reason": "Widen greet", "new_tasks": [],
            "updates": [update(original[0], paths=["hello_test.py"],
                               commands=[{"cwd": ".", "argv": ["python3", "-m", "unittest", "hello_test"]}])],
        }, set(), scope=["hello_test.py"])
        packet = compact_plan(original, current)
        self.assertEqual(reconstruct(packet), current)
        self.assertEqual((packet["tasks_delta"]["updates"][0]["add_allowed_paths"],
                          packet["tasks_delta"]["updates"][0]["add_required_commands"]),
                         (["hello_test.py"], [{"cwd": ".", "argv": ["python3", "-m", "unittest", "hello_test"]}]))
        self.assertNotIn("tasks", packet)
        self.assertEqual(packet["original_tasks"], original)
        self.assertEqual([task["id"] for task in packet["tasks_delta"]["new_tasks"]], ["prepare", "document"])
        self.assertEqual(len(packet["tasks_delta"]["updates"]), 1)
        self.assertEqual(set(packet["tasks_delta"]["updates"][0]),
                         {"id", "add_depends_on", "add_allowed_paths", "add_required_commands"})
        current[0]["acceptance"].append("A later mutation must not change the packet")
        self.assertEqual(packet["original_tasks"], original)

    def test_dependency_only_update_does_not_duplicate_long_description(self):
        original = read_json(ROOT / "examples" / "plan.json")["tasks"]
        original[0]["description"] = "long original requirement " * 100
        new = copy.deepcopy(original[0])
        new.update(id="prepare", description="Prepare")
        current = copy.deepcopy(original) + [new]
        current[0]["depends_on"].append("prepare")
        packet = compact_plan(original, current)
        self.assertEqual(reconstruct(packet), current)
        self.assertNotIn("description", packet["tasks_delta"]["updates"][0])
        self.assertEqual(dump(packet).count(original[0]["description"]), 1)

    def test_changed_original_obligation_cannot_be_silently_dropped(self):
        original = read_json(ROOT / "examples" / "plan.json")["tasks"]
        for field, value in (("acceptance", ["weaker"]), ("description", "Rewritten by a revision"),
                             ("title", "Renamed")):
            changed = copy.deepcopy(original)
            changed[0][field] = value
            with self.subTest(field=field):
                self.assertIsNotNone(task_revision_error(original, changed))
                with self.assertRaises(HarnessError):
                    compact_plan(original, changed)


class FinalContextCapacityTests(RepoCase):
    def setUp(self):
        super().setUp()
        # Keep capacity pressure independent of the default run budget: between the twenty long tasks' final review,
        # required and projected. Measured on the merged tree with a 116- and a 215-character temporary directory:
        # required 35.0K at both (the shared RULES text every prompt carries sets that floor), projected 68.4K and
        # 72.6K (about 40 fewer for each character less); the largest dispatch of these tests needs 27.7K.
        self.config.data["runtime"]["context_chars"] = 49000

    def plan(self):
        return read_json(ROOT / "examples" / "plan.json")

    def test_twenty_long_tasks_project_overflow_before_workers_run(self):
        tasks = []
        for index in range(20):
            task = copy.deepcopy(self.plan()["tasks"][0])
            task.update(id=f"task{index}", title=f"Task {index}", description="x" * 400)
            tasks.append(task)
        backend = ScriptedBackend()
        engine = self.engine(backend)
        published_and_paused(engine, "Implement greeting throughout the project", {"tasks": tasks})
        report = engine.services.packets.final_context_capacity()
        self.assertEqual(report["status"], "projected_overflow")
        self.assertLess(report["required_chars"], report["budget_chars"])
        self.assertGreater(report["projected_chars"], report["budget_chars"])
        self.assertEqual(backend.calls, [])
        self.assertEqual(sum(engine.run["attempts"].values()), 0)
        self.assertEqual(engine.run["accepted"], {})
        self.config.data["runtime"]["context_chars"] = report["projected_chars"]
        self.assertEqual(engine.services.packets.final_context_capacity(), report)
        engine.run["limit_raises"].append(run_limits.prepare(
            engine.run, {"context_chars": report["projected_chars"]}))
        self.assertEqual(engine.services.packets.final_context_capacity()["status"], "fits")

    def test_required_overflow_stops_before_plan_publication_and_resumes_with_larger_budget(self):
        plan = self.plan()
        plan["tasks"][0]["description"] = "Detailed acceptance context " * 1500
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greeting", plan)
        saved = read_json(engine.directory / "state.json")
        report = saved["context_capacity"]
        self.assertEqual(report["status"], "required_overflow")
        self.assertEqual(saved["status"], "blocked")
        self.assertEqual(saved["tasks"], [])
        self.assertEqual(saved["original_tasks"], plan["tasks"])
        self.assertEqual(saved["plan_history"], [])
        self.assertFalse((engine.directory / "plans" / "revision-0.json").exists())
        self.assertNotIn("empty_plan", saved["stop"]["data"])
        self.assertEqual(sum(saved["attempts"].values()), 0)
        self.assertEqual(backend.calls, [])
        self.assertEqual((saved["stop"]["data"]["scope"], saved["stop"]["source"]), ("final_review", {}))
        # The listed value clears the overall preflight. The worker packet needs more.
        after = walk_exit(self, engine.directory, ("budget", "context_capacity"), backend=backend,
                          expect_status="blocked", expect_code=3)
        self.assertEqual(after["stop"]["data"]["scope"], "dispatch")
        self.assertGreater(after["stop"]["data"]["required_chars"], report["required_chars"])
        self.assertEqual(backend.calls, [])
        result = self.engine(backend).resume(saved["id"], **self.raise_resume_limits(
            {"context_chars": report["projected_chars"] + 20000}))
        self.assertEqual(len(result["plan_history"]), 1)
        self.assertEqual(sum(result["attempts"].values()), 1)
        self.assertFalse(any(call["role"] == "commander" for call in backend.calls))

    def test_projected_overflow_warns_before_worker_but_allows_task_acceptance(self):
        tasks = []
        for index in range(20):
            task = copy.deepcopy(self.plan()["tasks"][0])
            task.update(id=f"task{index}", title=f"Task {index}", description="x" * 400)
            tasks.append(task)
        goal = "Implement greeting throughout the project"
        plan = {"tasks": tasks}
        limits = self.config.data["runtime"]

        def largest_required(engine, result):
            reports = [
                read_json(engine.directory / "dispatches" / entry["id"] / "context-report.json")
                for entry in result["dispatches"] if entry["role"] in ("commander", "worker", "reviewer")
            ]
            self.assertEqual([(report["role"], report["kind"]) for report in reports],
                             [("commander", "decide"), ("worker", "implement"), ("reviewer", "review")])
            return max(report["required_chars"] for report in reports)

        # Calibrate only the first task, using the same ready set and real packets.
        limits["context_chars"] = DEFAULTS["runtime"]["context_chars"]
        calibration = self.engine(ScriptedBackend())
        with contextlib.redirect_stderr(io.StringIO()):
            calibrated = calibration.start(goal, plan, step=True)
        estimate = calibrated["context_capacity"]
        lower = max(estimate["required_chars"], largest_required(calibration, calibrated))
        upper = estimate["projected_chars"]
        budget = (lower + upper) // 2
        self.assertLess(lower, budget)
        self.assertLess(budget, upper)
        limits["context_chars"] = budget

        required_inputs = []

        def capture_input(backend, kwargs, packet):
            required_inputs.append(json.loads(kwargs["prompt"].split("\n\nREFERENCE MEMORY", 1)[0]))

        backend = ScriptedBackend()
        backend.before_result = capture_input
        engine = self.engine(backend)
        output = io.StringIO()
        with contextlib.redirect_stderr(output):
            result = engine.start(goal, plan, step=True)
        self.assertEqual(result["status"], "paused")
        self.assertEqual(sum(result["attempts"].values()), 1)
        self.assertEqual(set(result["accepted"]), {"task0"})
        self.assertEqual(backend.calls[0]["packet"]["trigger"]["ready"], [task["id"] for task in tasks])
        report = result["context_capacity"]
        self.assertEqual(report["status"], "projected_overflow")
        self.assertEqual(report["budget_chars"], budget)
        self.assertGreater(report["projected_chars"], budget)
        self.assertGreater(budget, report["required_chars"])
        required_chars = largest_required(engine, result)
        self.assertGreater(budget, required_chars)

        heaviest = max(required_inputs, key=lambda required: len(prompt_json(required)))
        self.assertEqual(len(prompt_json(heaviest)), required_chars)
        with self.assertRaises(ContextCapacityError) as rejected:
            compose(heaviest, [], required_chars - 1)
        self.assertEqual(rejected.exception.report["required_chars"], required_chars)
        _, fitted = compose(heaviest, [], budget)
        self.assertEqual(fitted["required_chars"], required_chars)

        events = [json.loads(line) for line in (engine.directory / "events.jsonl").read_text().splitlines()]
        preflight_index = next(i for i, event in enumerate(events) if event["event"] == "final_context_preflight")
        worker_index = next(i for i, event in enumerate(events)
                            if event["event"] == "dispatch_started" and event["role"] == "worker")
        self.assertLess(preflight_index, worker_index)
        before_worker, worker_started, _ = output.getvalue().partition("[harness] dispatch_started task0")
        self.assertTrue(worker_started)
        self.assertIn(str(report["projected_chars"]), before_worker)
        self.assertIn(str(report["budget_chars"]), before_worker)

    def test_initial_candidate_defaults_to_its_own_original_obligations(self):
        engine = self.engine()
        published_and_paused(engine, "Implement greeting", self.plan())
        tasks = copy.deepcopy(engine.run["tasks"])
        engine.run.update(tasks=[], original_tasks=[])
        report = engine.services.packets.final_context_capacity(tasks)
        explicit = engine.services.packets.final_context_capacity(tasks, tasks)
        self.assertEqual(report, explicit)
        tasks[0]["description"] = "Detailed acceptance context " * 1500
        self.assertEqual(engine.services.packets.final_context_capacity(tasks)["status"], "required_overflow")
        self.assertEqual(engine.run["dispatches"], [])

    def test_projection_includes_verification_commands_and_bounded_output(self):
        engine = self.engine()
        published_and_paused(engine, "Implement greeting", self.plan())
        first = engine.services.packets.final_context_capacity()
        self.config.data["verification"]["commands"].append({"cwd": ".", "argv": ["python3", "check.py", "x" * 1000]})
        second = engine.services.packets.final_context_capacity()
        self.assertGreater(second["required_chars"], first["required_chars"] + 1000)
        self.assertGreater(second["projected_chars"] - first["projected_chars"],
                           second["required_chars"] - first["required_chars"] + 500)
        self.assertEqual(second["assumptions"]["verification_commands"], 2)

    def test_accepted_context_refers_to_immutable_review_evidence(self):
        def long_review(backend, kwargs, packet, result):
            if kwargs["kind"] == "review":
                result["summary"] = "independently reviewed " * 50
        backend = ScriptedBackend(long_review)
        engine = self.engine(backend)
        result = engine.start("Implement greeting", self.plan())
        packet = next(call["packet"] for call in backend.calls if call["kind"] == "final_review")
        accepted = packet["accepted"]["greet"]
        self.assertEqual(len(accepted["summary"]), 600)
        self.assertTrue(accepted["summary_truncated"])
        self.assertEqual(accepted["details"], result["accepted"]["greet"]["review_artifact"])
        evidence = read_json(Path(accepted["details"]))
        self.assertEqual(evidence["review"]["summary"], result["accepted"]["greet"]["summary"])
        self.assertNotIn(str(engine.directory / "state.json"), dump(packet["accepted"]))

    def test_final_review_after_revision_keeps_original_obligations_only_once(self):
        # The decide prompt carries the 13.5K original plan and must fit, as must the final prompt; the duplicated plan
        # must not. Measured on the merged tree with a 116- and a 215-character temporary directory: the decide 46.1K
        # and 46.9K, the duplicated plan 55.9K and 57.1K (about 11 fewer for each character less).
        self.config.data["runtime"]["context_chars"] = 51000
        final_inputs = []
        def corrective(backend, kwargs, packet, result):
            if kwargs["kind"] == "final_review":
                final_inputs.append(json.loads(kwargs["prompt"].split("\n\nREFERENCE MEMORY")[0]))
            if kwargs["kind"] == "final_review" and sum(c["kind"] == "final_review" for c in backend.calls) == 1:
                set_review(result, [finding()])
            elif trigger_kind(kwargs, packet) == "final":
                task = copy.deepcopy(packet["original_tasks"][0])
                task.update(id="correct", title="Correct final issue", description="Resolve the final finding",
                            depends_on=["greet"])
                revised(result, packet, "Resolve finding", new_tasks=[task])
            elif kwargs["role"] == "worker" and kwargs["task"]["id"] == "correct":
                with (kwargs["cwd"] / "hello.py").open("a") as file:
                    file.write("# corrected integration\n")
        backend = ScriptedBackend(corrective)
        engine = self.engine(backend)
        plan = self.plan()
        plan["tasks"][0]["description"] = "Original detailed requirement " * 450
        result = engine.start("Implement greeting", plan)
        packet = [call["packet"] for call in backend.calls if call["kind"] == "final_review"][-1]
        self.assertEqual(result["status"], "completed")
        self.assertEqual(reconstruct(packet), result["tasks"])
        self.assertNotIn("tasks", packet)
        self.assertEqual(packet["tasks_delta"]["updates"], [])
        self.assertEqual(packet["original_tasks"], plan["tasks"])
        final = final_inputs[-1]
        self.assertLessEqual(len(prompt_json(final)), self.config.data["runtime"]["context_chars"])
        duplicated = copy.deepcopy(final)
        duplicated["packet"]["tasks"] = reconstruct(packet)
        # The delta carries no procedure text; RULES describes how to apply it.
        self.assertNotIn("tasks_reconstruction", packet)
        for key in ("tasks_base_ref", "tasks_delta"):
            duplicated["packet"].pop(key)
        self.assertGreater(len(prompt_json(duplicated)), self.config.data["runtime"]["context_chars"])


if __name__ == "__main__":
    unittest.main()
