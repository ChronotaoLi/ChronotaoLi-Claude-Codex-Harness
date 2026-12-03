"""Offline startup recovery uses real Git and simulated model responses."""
import copy
from pathlib import Path
from unittest.mock import patch

from harness import git, stops
from harness.cleanup import cleanup_run
from harness.util import HarnessError, read_json, write_json
from test_engine_repairs import RecordingBackend
from test_harness import ROOT, RepoCase, approve_first_plan, refused_by_cli, walk_notice_exit, assert_stop


class StartupRecoveryTests(RepoCase):
    def plan(self):
        plan = read_json(ROOT / "examples" / "plan.json")
        command = copy.deepcopy(self.config.data["verification"]["commands"][0])
        plan["tasks"][0]["required_commands"] = [command]
        for ident, dependency, filename in (("farewell", "greet", "farewell.py"),
                                             ("message", "farewell", "message.py")):
            plan["tasks"].append({
                "id": ident, "title": f"Implement {ident}",
                "description": f"Implement and test {ident} after {dependency}",
                "depends_on": [dependency], "allowed_paths": [filename, f"test_{filename}"],
                "acceptance": [f"{ident}('Ada') returns the expected message", "All unittest checks pass"],
                "skills": [], "required_commands": [] if ident == "farewell" else [command],
            })
        return plan

    @staticmethod
    def implement_tasks(backend, kwargs, packet, result):
        if kwargs["role"] != "worker":
            return
        ident = kwargs["task"]["id"]
        if ident == "greet":
            return
        cwd = kwargs["cwd"]
        if ident == "farewell":
            code = 'def farewell(name):\n    return f"Goodbye, {name}!"\n'
            expected = "Goodbye, Ada!"
        else:
            code = ('from hello import greet\nfrom farewell import farewell\n'
                    'def message(name):\n    return greet(name) + " " + farewell(name)\n')
            expected = "Hello, Ada! Goodbye, Ada!"
        (cwd / f"{ident}.py").write_text(code)
        (cwd / f"test_{ident}.py").write_text(
            f"import unittest\nfrom {ident} import {ident}\n"
            f"class Tests(unittest.TestCase):\n    def test_{ident}(self):\n"
            f"        self.assertEqual({ident}('Ada'), {expected!r})\n")
        result.update(summary=f"Implemented and tested {ident}", evidence=[f"{ident}.py", f"test_{ident}.py"])

    def saved(self, engine):
        return read_json(engine.directory / "state.json")

    def interrupt_save(self, engine, predicate, plan, **kwargs):
        save = engine.context.save
        interrupted = False

        def interrupt(**options):
            nonlocal interrupted
            save(**options)
            if not interrupted and predicate(engine.run):
                interrupted = True
                raise KeyboardInterrupt()

        with patch.object(engine.context, "save", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greeting, farewell, and combined message", plan, **kwargs)
        self.assertTrue(interrupted)
        return self.saved(engine)

    def assert_registered(self, result, plan, backend):
        self.assertEqual(result["tasks"], plan["tasks"])
        self.assertEqual(result["original_tasks"], plan["tasks"])
        self.assertEqual(len(result["plan_history"]), 1)
        self.assertEqual(set(result["plan_history"][0]), {"revision", "artifact", "artifact_digest"})
        self.assertEqual(read_json(Path(result["plan_history"][0]["artifact"]))["tasks"], plan["tasks"])
        self.assertFalse(any(call["role"] == "commander" for call in backend.calls))

    def test_supplied_multitask_plan_recovers_after_the_binding_save(self):
        plan = self.plan()
        backend = RecordingBackend(self.implement_tasks)
        engine = self.engine(backend)
        saved = self.interrupt_save(engine, lambda run: bool(run["worktree_binding"]) and not run["tasks"], plan)
        self.assertEqual(saved["tasks"], [])
        self.assertEqual(saved["original_tasks"], plan["tasks"])
        self.assertEqual(backend.calls, [])
        resumed = self.engine(backend)
        result = resumed.resume(saved["id"])
        self.assertEqual(result["status"], "completed")
        self.assert_registered(result, plan, backend)
        self.assertEqual(list(result["accepted"]), [task["id"] for task in plan["tasks"]])
        self.assertEqual([call["task_id"] for call in backend.calls if call["role"] == "worker"],
                         [task["id"] for task in plan["tasks"]])
        self.assertEqual(sum(call["kind"] == "review" for call in backend.calls), 3)
        self.assertEqual(sum(call["kind"] == "final_review" for call in backend.calls), 1)
        for accepted in result["accepted"].values():
            checks = read_json(Path(accepted["verification"]))
            self.assertTrue(checks)
            self.assertTrue(all(check["exit_code"] == 0 for check in checks))
        self.assertEqual(result["final_history"][-1]["status"], "approved")
        self.assertEqual(result["expected_head"], git.head(resumed.worktree, binding=result["worktree_binding"]))
        self.assertFalse((self.repo / "hello.py").exists())

    def test_interrupt_after_binding_save_preserves_plan_and_approval_pause(self):
        backend = RecordingBackend()
        engine = self.engine(backend)
        plan = self.plan()
        saved = self.interrupt_save(engine, lambda run: bool(run["worktree_binding"]) and not run["tasks"],
                                    plan, pause_after_plan=True)
        self.assertTrue(saved["worktree_binding"])
        self.assertEqual(saved["tasks"], [])
        self.assertEqual(saved["original_tasks"], plan["tasks"])
        result = self.engine(backend).resume(saved["id"])
        self.assertEqual(result["status"], "awaiting_approval")
        self.assertFalse(result["plan_approvals"])
        self.assertEqual((result["tasks"], result["plan_history"]), ([], []))
        again = self.engine(backend).resume(saved["id"])  # repeats the same approval gate
        self.assertEqual((again["status"], again["stop"]), ("awaiting_approval", result["stop"]))
        published = approve_first_plan(self.engine(backend), again["id"], no_dispatch=True)
        self.assert_registered(published, plan, backend)
        self.assertEqual(backend.calls, [])

    def fail_plan_artifact(self, engine, plan=None):
        def fail(path, value):
            if Path(path).name == "revision-0.json":
                raise OSError("injected plan artifact write failure")
            write_json(path, value)

        pending = engine.start("Implement messages", plan, pause_after_plan=True)
        with patch("harness.planning.write_json", side_effect=fail), self.assertRaises(OSError):
            approve_first_plan(engine, pending["id"], no_dispatch=True)
        saved = self.saved(engine)
        self.assertEqual(saved["plan_approvals"], [pending["stop"]["source"]["request_id"]])
        self.assertEqual(saved["tasks"], [])
        self.assertEqual(saved["plan_history"], [])
        self.assertTrue(saved["worktree_binding"])
        self.assertEqual(saved["status"], "blocked")
        return saved

    def test_supplied_plan_artifact_write_failure_recovers_without_planning(self):
        backend = RecordingBackend()
        engine = self.engine(backend)
        plan = self.plan()
        saved = self.fail_plan_artifact(engine, plan)
        self.assertEqual(saved["original_tasks"], plan["tasks"])
        result = self.engine(backend).resume(saved["id"], no_dispatch=True)
        self.assertEqual(result["status"], "paused")
        self.assert_registered(result, plan, backend)
        self.assertEqual(backend.calls, [])

    def test_without_supplied_plan_startup_recovery_still_plans_once(self):
        backend = RecordingBackend()
        engine = self.engine(backend)
        saved = self.interrupt_save(engine, lambda run: bool(run["worktree_binding"]), None)
        self.assertEqual(saved["original_tasks"], [])
        result = self.engine(backend).resume(saved["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(sum(call["kind"] == "decide" for call in backend.calls), 1)
        self.assertEqual(len(result["plan_history"]), 1)

    def test_model_plan_artifact_write_failure_reuses_and_revalidates_receipt(self):
        for mode in ("intact", "changed_result", "missing_result", "changed_candidate"):
            with self.subTest(mode=mode):
                backend = RecordingBackend()
                engine = self.engine(backend)
                saved = self.fail_plan_artifact(engine)
                # The model plan, its first version and the receipt land in one save.
                self.assertEqual(saved["original_tasks"], [])
                receipt = saved["commander_receipts"]["commander:decide:run"]
                artifact = Path(receipt["artifact"])
                if mode == "changed_result":
                    value = read_json(artifact)
                    value["new_tasks"][0]["acceptance"].append("Changed after receipt validation")
                    write_json(artifact, value)
                elif mode == "missing_result":
                    artifact.unlink()
                elif mode == "changed_candidate":
                    (engine.worktree / "test_hello.py").write_text("# changed since planning\n")
                calls = copy.deepcopy(backend.calls)
                if mode == "intact":
                    result = self.engine(backend).resume(saved["id"], no_dispatch=True)
                    self.assertEqual(result["status"], "paused")
                    self.assertEqual(result["tasks"], read_json(artifact)["new_tasks"])
                    self.assertEqual(result["original_tasks"], result["tasks"])
                    self.assertEqual(len(result["plan_history"]), 1)
                    self.assertEqual(result["commander_receipts"], {})
                else:
                    with self.assertRaises(HarnessError):
                        self.engine(backend).resume(saved["id"])
                    result = self.saved(engine)
                    self.assertEqual(result["tasks"], [])
                    self.assertEqual(result["plan_history"], [])
                    self.assertEqual(result["commander_receipts"], saved["commander_receipts"])
                self.assertEqual(backend.calls, calls)
                self.assertEqual(sum(call["kind"] == "decide" for call in backend.calls), 1)

    def assert_unbound_resume_rejected(self, engine, backend):
        saved = self.saved(engine)
        with patch("harness.git.capture_worktree_binding", side_effect=AssertionError("must not infer a new binding")):
            notice = refused_by_cli(self, backend, ["resume", saved["id"]], ("workspace_mismatch", "binding_missing"), 1)
        self.assertEqual(notice["exits"], [f"abandon {saved['id']}"])
        self.assertEqual(self.saved(engine), saved)
        with self.assertRaises(HarnessError) as caught:
            cleanup_run(self.repo, saved["id"], remove=True)
        assert_stop(self, caught.exception, "evidence", "runtime_integrity",
                    source={"artifact": str(engine.directory / "state.json")})
        self.assertEqual(self.saved(engine), saved)
        # Row binding-missing: the listed exit, abandon.
        result = walk_notice_exit(self, notice, ("workspace_mismatch", "binding_missing"), backend=backend,
                                  directory=engine.directory, expect_status="abandoned")
        self.assertEqual(result["original_tasks"], saved["original_tasks"])
        self.assertEqual(backend.calls, [])

    def test_first_save_preserves_independent_plan_but_cannot_resume_without_binding(self):
        backend = RecordingBackend()
        engine = self.engine(backend)
        plan = self.plan()
        original = copy.deepcopy(plan)
        refs = git.git(self.repo, "show-ref")
        saved = self.interrupt_save(engine, lambda run: not run["worktree_binding"], plan)
        plan["tasks"][0]["acceptance"].append("caller mutation")
        self.assertEqual(saved["original_tasks"], original["tasks"])
        self.assertEqual(engine.run["original_tasks"], original["tasks"])
        self.assertFalse(engine.worktree.exists())
        self.assertEqual(git.git(self.repo, "show-ref"), refs)
        self.assert_unbound_resume_rejected(engine, backend)

    def test_failed_binding_capture_removes_checkout_but_leaves_branch_and_unbound_run(self):
        backend = RecordingBackend()
        engine = self.engine(backend)
        plan = self.plan()
        initial_registrations = git.git(self.repo, "worktree", "list", "--porcelain")
        binding_failure = HarnessError("injected binding capture failure",
                                       stop=stops.make("workspace_mismatch", "binding_changed"))
        with patch("harness.git.capture_worktree_binding", side_effect=binding_failure):
            with self.assertRaises(HarnessError) as error:
                engine.start("Implement messages", plan)
        self.assertIs(error.exception, binding_failure)
        assert_stop(self, error.exception, "workspace_mismatch", "binding_changed")
        saved = self.saved(engine)
        self.assertEqual(saved["worktree_binding"], {})
        self.assertEqual(saved["original_tasks"], plan["tasks"])
        refs = git.git(self.repo, "show-ref")
        self.assertIn(f"refs/heads/{saved['branch']}\n", refs)
        self.assertFalse(engine.worktree.exists())
        self.assertEqual(git.git(self.repo, "worktree", "list", "--porcelain"), initial_registrations)
        self.assert_unbound_resume_rejected(engine, backend)
        self.assertFalse(engine.worktree.exists())
        self.assertEqual(git.git(self.repo, "show-ref"), refs)
        self.assertEqual(git.git(self.repo, "worktree", "list", "--porcelain"), initial_registrations)
