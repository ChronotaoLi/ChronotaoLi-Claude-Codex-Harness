import contextlib
import io
import json
import subprocess
from unittest.mock import Mock, patch

from harness.cli import main
from harness.util import HarnessError, read_json, write_json
from harness.versions import RUN_SCHEMA_VERSION
from test_harness import ROOT, RepoCase, cli_notice, published_and_paused
from test_runtime_changes import ScriptedBackend


class OperationalControlsTests(RepoCase):
    def invoke(self, args, **patches):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch("harness.cli.Config.load", return_value=self.config))
            stack.enter_context(patch("harness.operations.probe_cli", return_value={"path": None, "version": None}))
            for name, value in patches.items():
                stack.enter_context(patch("harness.cli." + name, value))
            stack.enter_context(contextlib.redirect_stdout(output))
            stack.enter_context(contextlib.redirect_stderr(errors))
            code = main(["--repo", str(self.repo), *args])
        return code, output.getvalue(), errors.getvalue()

    def test_status_summary_and_full_ledger_preserve_budget_and_evidence(self):
        engine = self.engine()
        published_and_paused(engine, "Implement greet", read_json(ROOT / "examples/plan.json"))
        for full in (False, True):
            code, output, errors = self.invoke(["status", engine.run["id"], *(["--full"] if full else [])])
            self.assertEqual(code, 0, errors)
            state = json.loads(output)
            self.assertEqual(state["status"], "paused")
            if full:
                self.assertEqual(state, read_json(engine.directory / "state.json"))
            else:
                self.assertNotIn("dispatches", state)
                self.assertEqual(state["budgets"]["worker_invocations"], 0)
                self.assertEqual(set(state["budgets"]), {"tasks", "final_rejections", "agent_dispatches", "limits", "raises", "worker_invocations"})

    def test_cli_question_answer_and_abandon_preserve_engine_behavior(self):
        def blocker(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                result.update(status="blocked", blockers=["Needs prerequisite"], blocker_kind="task")
        backend = ScriptedBackend(blocker)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", read_json(ROOT / "examples/plan.json"))
        factory = lambda *args, **kwargs: self.engine(backend)
        calls = len(backend.calls)
        code, _, _ = self.invoke(["resume", engine.run["id"]], Runtime=factory)
        self.assertEqual(code, 3)
        self.assertEqual(len(backend.calls), calls)
        state_path = engine.directory / "state.json"
        before = read_json(state_path)
        request = before["decision_requests"][-1]
        self.assertEqual(request["kind"], "commander")
        code, _, errors = self.invoke(["resume", engine.run["id"]], Runtime=factory)
        self.assertEqual(code, 3)
        self.assertIn(request["id"], errors)
        self.assertIn("--operator-decision", errors)
        self.assertEqual(len(backend.calls), calls)
        after = read_json(state_path)
        for key in ("attempts", "agent_dispatches", "dispatches", "decision_requests", "operator_decisions", "plan_history"):
            self.assertEqual(after[key], before[key], key)
        answer = self.repo / "continue-decision.json"
        write_json(answer, {"schema_version": 1, "request_id": request["id"], "task_id": "greet",
                            "decision": "continue", "summary": "Decide again with this answer"})
        code, _, _ = self.invoke(["resume", engine.run["id"], "--operator-decision", str(answer)], Runtime=factory)
        self.assertEqual(code, 3)  # The demo commander asks again.
        self.assertEqual(len(backend.calls), calls + 1)
        self.assertEqual(backend.calls[-1]["kind"], "decide")
        self.assertNotEqual(read_json(state_path)["decision_requests"][-1]["id"], request["id"])
        code, _, errors = self.invoke(["abandon", engine.run["id"]], Runtime=factory)
        self.assertEqual(code, 0, errors)
        self.assertEqual(read_json(engine.directory / "state.json")["status"], "abandoned")

    def test_doctor_checks_only_configured_provider_clis(self):
        for role in self.config.data["roles"].values():
            role["cli"] = "claude"
        run = subprocess.run   # Git runs for real: doctor locates the target's project file
        process = Mock(side_effect=lambda command, *args, **kwargs: run(command, *args, **kwargs) if command[0] == "git"
                       else Mock(returncode=0, stdout="test-version"))
        with patch("harness.cli.shutil.which", side_effect=lambda cli: "/tools/claude" if cli == "claude" else None), \
                patch("harness.cli.subprocess.run", process):
            code, output, errors = self.invoke(["doctor"])
        self.assertEqual(code, 0, errors)
        self.assertEqual(set(json.loads(output)["checks"]), {"claude"})
        self.assertTrue(all(call.args[0][0] in ("claude", "git") for call in process.call_args_list))

    def test_cli_does_not_hide_programming_key_errors(self):
        self.engine()  # Existing database; absent read-only queries need no Memory instance.
        with self.assertRaises(KeyError):
            self.invoke(["memory", "export"], Memory=Mock(side_effect=KeyError("programming defect")))

    def test_malformed_summary_fields_report_diagnostic_and_full_keeps_evidence(self):
        path = self.repo / ".harness" / "runs" / "run_damaged" / "state.json"
        damaged = {"id": "run_damaged", "schema_version": RUN_SCHEMA_VERSION, "accepted": None}
        write_json(path, damaged)
        code, output, errors = self.invoke(["status", "run_damaged"])
        self.assertEqual(code, 1)
        self.assertEqual(output, "")
        notice = cli_notice(errors)
        self.assertEqual((notice["kind"], notice["reason"]), ("evidence", "load_integrity"))
        code, output, errors = self.invoke(["status", "run_damaged", "--full"])
        self.assertEqual(code, 0, errors)
        self.assertEqual(json.loads(output), damaged)

    def test_damaged_attempt_accounting_keeps_status_readable_and_ledger_unchanged(self):
        path = self.repo / ".harness" / "runs" / "run_damaged" / "state.json"
        base = {"id": "run_damaged", "schema_version": RUN_SCHEMA_VERSION, "attempts": {"task": 1}, "dispatches": [],
                "review_history": {}, "final_history": [], "config_snapshot": self.config.data, "tasks": [{"id": "task"}]}
        exemption = {"id": "dispatch_a", "role": "worker", "task_id": "task", "status": "completed", "invoked": True,
                     "worker_receipt": {"attempt": 1}, "attempt_exemption": {"blocker_kind": "operator"}}
        variants = [{"attempts": value} for value in
                    (None, 5, ["a"], [["task", 1]], {"task": "1"}, {"task": True}, {"task": -1})]
        variants += [{"dispatches": value} for value in (None, 5, {})]
        variants += [
            {"dispatches": [dict(exemption, task_id=[])]},
            {"dispatches": [dict(exemption, task_id="missing")]},
            {"dispatches": [dict(exemption, attempt_exemption=True)]},
            {"dispatches": [exemption, exemption]},
        ]
        for fields in variants:
            with self.subTest(fields=fields):
                damaged = {**base, **fields}
                write_json(path, damaged)
                original = path.read_bytes()
                code, output, errors = self.invoke(["status", "run_damaged"])
                self.assertEqual(code, 0, errors)
                shown = json.loads(output)["rework"]
                self.assertIsInstance(shown.get("unavailable") or shown["tasks"]["task"]["unavailable"], str)
                code, output, errors = self.invoke(["status", "run_damaged", "--full"])
                self.assertEqual(code, 0, errors)
                self.assertEqual(json.loads(output), damaged)
                self.assertEqual(path.read_bytes(), original)
