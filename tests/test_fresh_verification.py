from copy import deepcopy
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from harness import git
from harness.config import Config
from harness.runtime import Runtime
from harness.util import HarnessError, read_json, write_json
from test_harness import RepoCase, ROOT, walk_exit, approve_first_plan, assert_stop, crash_after_save
from test_runtime_changes import ScriptedBackend


class FreshVerificationTests(RepoCase):
    def setUp(self):
        super().setUp()
        self.engines = []
        self.addCleanup(self.cleanup_checkouts)
        self.config.data["verification"]["fresh_checkout"] = True
        (self.repo / ".gitignore").write_text("__pycache__/\nignored-helper\n")
        git.git(self.repo, "add", ".gitignore")
        git.git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost",
                "-c", "commit.gpgsign=false", "commit", "-m", "Ignore fixture helper")

    def engine(self, backend=None):
        engine = super().engine(backend)
        self.engines.append(engine)
        return engine

    def cleanup_checkouts(self):
        roots = set()
        for engine in self.engines:
            if not getattr(engine, "directory", None):
                continue
            for artifact in engine.directory.glob("verification/final/*/verification-*/checkout.json"):
                checkout = Path(read_json(artifact)["worktree"])
                root = checkout.parents[1]
                if root.name.startswith("harness-verify-") and not root.is_relative_to(self.repo):
                    roots.add(root)
        for root in roots:
            shutil.rmtree(root, ignore_errors=True)

    @staticmethod
    def plan():
        return read_json(ROOT / "examples" / "plan.json")

    @staticmethod
    def checkout_artifacts(engine):
        return sorted(engine.directory.glob("verification/final/*/verification-*/checkout.json"))

    @staticmethod
    def final_checks(run):
        return [entry for entry in run["dispatches"]
                if entry["role"] == "verification" and entry["task_id"] == "final"]

    def need_ignored_helper(self):
        self.config.data["verification"]["commands"] = [{"cwd": ".", "argv": [sys.executable, "-c",
            "from pathlib import Path; from hello import greet; "
            "assert greet('Ada') == 'Hello, Ada!'; assert Path('ignored-helper').read_text() == 'ready'"]}]

    @staticmethod
    def helper_worker(backend, kwargs, packet, result):
        if kwargs["role"] == "worker":
            (kwargs["cwd"] / "ignored-helper").write_text("ready")

    def test_ignored_worker_helper_passes_task_but_fails_fresh_final_verification(self):
        self.need_ignored_helper()
        backend = ScriptedBackend(self.helper_worker)
        engine = self.engine(backend)
        # The failure is decided by the commander; the demo commander asks.
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "operator_decision", "answer_required", source={
            "task_id": "final", "request_id": engine.run["decision_requests"][-1]["id"]})
        trigger = [c for c in backend.calls if c["kind"] == "decide"][-1]["packet"]["trigger"]
        self.assertEqual(trigger["final_review"]["status"], "verification_failed")
        self.assertEqual(set(engine.run["accepted"]), {"greet"})
        self.assertEqual(engine.run["status"], "blocked")
        self.assertEqual(engine.run["final_history"][-1]["status"], "verification_failed")
        self.assertFalse(any(call["kind"] == "final_review" for call in backend.calls))
        artifacts = self.checkout_artifacts(engine)
        self.assertEqual(len(artifacts), 1)
        environment = read_json(artifacts[0])
        self.assertEqual(environment["status"], "verification_failed")
        checkout = Path(environment["worktree"])
        self.assertTrue(checkout.is_dir())
        self.assertFalse(checkout.is_relative_to(self.repo))
        self.assertFalse((checkout / "ignored-helper").exists())
        self.assertTrue((engine.worktree / "ignored-helper").exists())
        self.assertEqual(git.head(checkout), engine.run["expected_head"])
        self.assertEqual(git.git(checkout, "branch", "--show-current"), "")

    def test_explicit_setup_builds_ignored_dependency_and_fresh_review_gets_evidence(self):
        self.need_ignored_helper()
        self.config.data["verification"]["setup_commands"] = [{"cwd": ".", "argv": [sys.executable, "-c",
            "from pathlib import Path; Path('ignored-helper').write_text('ready')"]}]
        backend = ScriptedBackend(self.helper_worker)
        engine = self.engine(backend)
        result = engine.start("Implement greet", self.plan())
        self.assertEqual(result["status"], "completed")
        artifact = self.checkout_artifacts(engine)[0]
        environment = read_json(artifact)
        self.assertEqual(environment["status"], "verified")
        # The verified checkout was reclaimed after the verdict; its evidence stays.
        self.assertFalse(Path(environment["worktree"]).exists())
        self.assertEqual(read_json(artifact.with_name("cleanup.json"))["status"], "removed")
        self.assertEqual(read_json(Path(environment["setup_artifact"]))[0]["exit_code"], 0)
        review = next(call["packet"] for call in backend.calls if call["kind"] == "final_review")
        self.assertEqual(review["verification"][0]["checkout_artifact"], str(artifact))
        self.assertEqual(review["verification"][0]["worktree"], environment["worktree"])
        reviewed_environment = read_json(Path(review["verification"][0]["checkout_artifact"]))
        setup_evidence = read_json(Path(reviewed_environment["setup_artifact"]))
        self.assertEqual(setup_evidence[0]["command"], self.config.data["verification"]["setup_commands"][0])
        self.assertEqual(setup_evidence[0]["exit_code"], 0)
        self.assertEqual(setup_evidence[0]["phase"], "setup")
        self.assertEqual(len(self.final_checks(result)), 2)

    def test_resume_reclaims_saved_successful_round_before_review(self):
        removals = []
        git_process = git.git_process

        def record_removal(repo, *args, **kwargs):
            if args[:2] == ("worktree", "remove"):
                removals.append(args[2])
            return git_process(repo, *args, **kwargs)

        def check_reclaimed_checkout(backend, kwargs, packet, result):
            if kwargs["kind"] == "final_review":
                checkout = read_json(artifact)["worktree"]
                self.assertEqual(removals, [checkout])
                self.assertFalse(Path(checkout).exists())
                receipt = read_json(artifact.with_name("cleanup.json"))
                self.assertEqual((receipt["status"], receipt["by"]), ("removed", "runtime"))

        backend = ScriptedBackend(check_reclaimed_checkout)
        engine = self.engine(backend)
        interrupt, reached = crash_after_save(engine, lambda run: (
            bool(run["final_history"]) and run["final_history"][-1]["phase"] == "reviewing"))
        with patch.object(git, "git_process", side_effect=record_removal):
            with interrupt, self.assertRaises(KeyboardInterrupt):
                engine.start("Implement greet", self.plan())
            self.assertTrue(reached["fired"])
            held = read_json(engine.directory / "state.json")
            [attempt] = held["final_history"]
            [verification] = attempt["verification_rounds"]
            self.assertEqual(verification["status"], "completed")
            [artifact] = self.checkout_artifacts(engine)
            checkout = Path(read_json(artifact)["worktree"])
            self.assertTrue(checkout.exists())
            self.assertFalse(artifact.with_name("cleanup.json").exists())
            self.assertEqual(removals, [])

            completed = self.engine(backend).resume(held["id"])
            self.assertEqual(completed["status"], "completed")
            self.assertEqual(completed["final_history"][0]["verification_rounds"], [verification])
            self.assertEqual(self.final_checks(completed), self.final_checks(held))
            self.assertEqual(self.engine(backend).resume(held["id"])["result"], completed["result"])
            self.assertEqual(removals, [str(checkout)])

    def assert_reclaims_checkout_using_state(self, state):
        def worker_journal(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                job = Path(kwargs["job"])
                folder = job / "commands" / ("a" * 32)
                folder.mkdir()
                write_json(folder / "process.json", {"id": f"{job.name}:command:{folder.name}",
                    "command_id": "fixture", "process_state": "exited", "pgid": None, "exit_confirmed": True})

        engine = Runtime(self.config, self.repo, state=state, backend=ScriptedBackend(worker_journal))
        self.engines.append(engine)
        result = engine.start("Implement greet", self.plan())
        self.assertEqual(result["status"], "completed")
        [artifact] = self.checkout_artifacts(engine)
        checkout = Path(read_json(artifact)["worktree"])
        receipt = read_json(artifact.with_name("cleanup.json"))
        self.assertEqual((receipt["status"], receipt["by"]), ("removed", "runtime"))
        self.assertFalse(checkout.exists())
        self.assertNotIn(str(checkout), git.git(self.repo, "worktree", "list", "--porcelain"))

    def test_reclaims_verified_checkout_with_external_state(self):
        self.assert_reclaims_checkout_using_state(self.outside.resolve() / "state")

    def test_reclaims_verified_checkout_with_alternate_case_state_path(self):
        repo = self.repo.resolve()
        alias = repo.with_name(repo.name.upper())
        if alias == repo or not alias.exists() or not alias.samefile(repo):
            self.skipTest("requires a case-insensitive fixture volume")
        self.assert_reclaims_checkout_using_state(alias / "custom-state")

    def test_setup_cannot_modify_tracked_checkout_files(self):
        self.config.data["verification"]["setup_commands"] = [{"cwd": ".", "argv": [sys.executable, "-c",
            "from pathlib import Path; Path('hello.py').write_text('tampered')"]}]
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "verification", "checks_modified_files", data={"scope": "final", "phase": "setup"})
        self.assertEqual(engine.run["status"], "blocked")
        self.assertEqual(engine.run["final_history"][-1]["phase"], "verifying")
        self.assertFalse(any(call["kind"] == "final_review" for call in backend.calls))
        checkout = Path(read_json(self.checkout_artifacts(engine)[0])["worktree"])
        self.assertEqual((checkout / "hello.py").read_text(), "tampered")
        self.assertNotEqual((engine.worktree / "hello.py").read_text(), "tampered")

    def test_failed_setup_resume_uses_new_checkout_same_attempt_and_no_extra_worker(self):
        external = tempfile.TemporaryDirectory()
        self.addCleanup(external.cleanup)
        marker = Path(external.name) / "environment-ready"
        self.config.data["verification"]["setup_commands"] = [{"cwd": ".", "argv": [sys.executable, "-c",
            f"from pathlib import Path; assert Path({str(marker)!r}).exists(), 'environment unavailable'"]}]
        self.config.data["runtime"]["max_attempts"] = 1
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "verification", "setup_failed", data={"attempt": 1})
        first_artifact = self.checkout_artifacts(engine)[0]
        first = read_json(first_artifact)
        self.assertEqual(first["status"], "setup_failed")
        self.assertEqual(len(engine.run["final_history"]), 1)
        self.assertEqual(engine.run["final_history"][-1]["phase"], "verifying")
        marker.write_text("ready")
        # Row setup-failed: the listed plain resume uses a new checkout for the same attempt.
        result = walk_exit(self, engine.directory, ("verification", "setup_failed"), backend=backend,
                           expect_status="completed")
        self.assertEqual(len(result["final_history"]), 1)
        self.assertEqual(sum(result["attempts"].values()), 1)
        self.assertEqual(sum(call["role"] == "worker" for call in backend.calls), 1)
        artifacts = self.checkout_artifacts(engine)
        self.assertEqual(len(artifacts), 2)
        second = read_json(artifacts[1])
        self.assertNotEqual(first["worktree"], second["worktree"])
        self.assertTrue(Path(first["worktree"]).is_dir())
        self.assertFalse(Path(second["worktree"]).exists())
        self.assertFalse(first_artifact.with_name("cleanup.json").exists())
        self.assertEqual(read_json(first_artifact), first)

    def test_final_reviewer_service_recovery_reuses_finished_fresh_verification(self):
        failure = HarnessError("Reviewer service unavailable")

        def fail_once(backend, kwargs, packet, result):
            if kwargs["kind"] == "final_review" and sum(call["kind"] == "final_review" for call in backend.calls) == 1:
                raise failure

        backend = ScriptedBackend(fail_once)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        self.assertIs(caught.exception, failure)
        before = self.final_checks(engine.run)
        artifacts = self.checkout_artifacts(engine)
        self.assertEqual(len(artifacts), 1)
        self.assertEqual(engine.run["final_history"][-1]["phase"], "reviewing")
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(result["final_history"]), 1)
        self.assertEqual(sum(result["attempts"].values()), 1)
        self.assertEqual(self.final_checks(result), before)
        self.assertEqual(self.checkout_artifacts(engine), artifacts)

    def test_setup_failure_stops_later_steps_then_resume_starts_setup_on_new_checkout(self):
        external = tempfile.TemporaryDirectory()
        self.addCleanup(external.cleanup)
        ready = Path(external.name) / "ready"
        sentinel = Path(external.name) / "second-step"
        self.config.data["verification"]["setup_commands"] = [
            {"cwd": ".", "argv": [sys.executable, "-c", f"from pathlib import Path; assert Path({str(ready)!r}).exists()"]},
            {"cwd": ".", "argv": [sys.executable, "-c", f"from pathlib import Path; Path({str(sentinel)!r}).write_text(str(Path.cwd()))"]},
        ]
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "verification", "setup_failed", data={"attempt": 1})
        self.assertFalse(sentinel.exists())
        self.assertFalse(any(call["kind"] == "final_review" for call in backend.calls))
        first_artifact = self.checkout_artifacts(engine)[0]
        first_checkout = read_json(first_artifact)["worktree"]
        failed_setup = read_json(first_artifact.parent / "setup" / "results.json")
        self.assertEqual(len(failed_setup), 1)
        self.assertNotEqual(failed_setup[0]["exit_code"], 0)
        ready.write_text("ready")
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(result["final_history"]), 1)
        self.assertEqual(sum(result["attempts"].values()), 1)
        second_checkout = read_json(self.checkout_artifacts(engine)[1])["worktree"]
        self.assertNotEqual(first_checkout, second_checkout)
        self.assertEqual(sentinel.read_text(), second_checkout)
        self.assertEqual(read_json(first_artifact.parent / "setup" / "results.json"), failed_setup)

    def test_fresh_git_pointer_tampering_blocks_without_changing_main_branch(self):
        main_head = git.head(self.repo)
        main_git = str(self.repo / ".git")
        self.config.data["verification"]["setup_commands"] = [{"cwd": ".", "argv": [sys.executable, "-c",
            f"from pathlib import Path; Path('.git').write_text('gitdir: ' + {main_git!r} + '\\n')"]}]
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", self.plan())
        self.assertEqual(engine.run["status"], "blocked")
        self.assertEqual(git.head(self.repo), main_head)
        self.assertEqual(git.git(self.repo, "branch", "--show-current").strip(), "main")
        self.assertFalse(any(call["kind"] == "final_review" for call in backend.calls))

    def test_setup_cannot_change_source_run_candidate(self):
        run_root = str(self.repo.resolve() / ".harness" / "worktrees")
        self.config.data["verification"]["setup_commands"] = [{"cwd": ".", "argv": [sys.executable, "-c",
            "from pathlib import Path; import subprocess; "
            "trees = subprocess.check_output(['git', 'worktree', 'list', '--porcelain'], text=True); "
            f"source = next(Path(line[9:]) for line in trees.splitlines() if line.startswith('worktree ') and line[9:].startswith({run_root!r})); "
            "file = source / 'hello.py'; file.write_text(file.read_text() + '# source modified by setup\\n')"]}]
        backend = ScriptedBackend()
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "workspace_mismatch", "candidate_changed")
        self.assertTrue((engine.worktree / "hello.py").read_text().endswith("# source modified by setup\n"))
        self.assertEqual(engine.run["status"], "blocked")
        self.assertFalse(any(call["kind"] == "final_review" for call in backend.calls))

    def test_resume_rejects_changes_to_fresh_verification_environment(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        engine.start("Implement greet", self.plan(), pause_after_plan=True)
        saved = deepcopy(self.config.data["verification"])
        alternatives = [{**saved, "fresh_checkout": False},
                        {**saved, "setup_commands": [{"cwd": ".", "argv": [sys.executable, "-c", "pass"]}]}]
        for verification in alternatives:
            self.config.data["verification"] = verification
            with self.subTest(verification=verification):
                with self.assertRaises(HarnessError) as caught:
                    approve_first_plan(self.engine(backend), engine.run["id"])
                assert_stop(self, caught.exception, "config_mismatch", "immutable_config")
                self.assertEqual(backend.calls, [])

    def test_normal_verification_exposes_a_bounded_ignored_listing_without_claiming_content_coverage(self):
        self.config.data["verification"]["fresh_checkout"] = False
        self.need_ignored_helper()
        backend = ScriptedBackend(self.helper_worker)
        engine = self.engine(backend)
        result = engine.start("Implement greet", self.plan())
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.checkout_artifacts(engine), [])
        reviews = [call["packet"] for call in backend.calls if call["role"] == "reviewer"]
        self.assertEqual(len(reviews), 2)
        for packet in reviews:
            listing = packet["ignored_paths"]
            self.assertEqual(listing["coverage"], "paths_only_not_contents")
            self.assertIn("ignored-helper", listing["entries"])
            self.assertEqual(listing["entry_count"], len(listing["entries"]) + listing["omitted_count"])
            self.assertNotIn("artifact", listing)


class FreshVerificationConfigTests(unittest.TestCase):
    def test_fresh_checkout_and_setup_require_valid_explicit_configuration(self):
        config = Config.load(ROOT / "harness.toml")
        self.assertIs(config.data["verification"]["fresh_checkout"], False)
        self.assertEqual(config.data["verification"]["setup_commands"], [])
        invalid = [
            {"fresh_checkout": "true"}, {"fresh_checkout": 1},
            {"fresh_checkout": True, "setup_commands": "npm install"},
            {"fresh_checkout": True, "setup_commands": [{"cwd": ".", "argv": []}]},
            {"fresh_checkout": True, "setup_commands": [{"cwd": ".", "argv": ["python3", None]}]},
            {"fresh_checkout": True, "setup_commands": [["python3", "-c", "pass"]]},
            {"fresh_checkout": False, "setup_commands": [{"cwd": ".", "argv": ["python3", "-c", "pass"]}]},
        ]
        for updates in invalid:
            candidate = deepcopy(config.data)
            candidate["verification"].update(updates)
            with self.subTest(updates=updates), self.assertRaisesRegex(HarnessError, "verification"):
                Config.validate(candidate)


if __name__ == "__main__":
    unittest.main()
