"""Plan evidence paths use canonical names and the bound worktree's real Git rules."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from git_isolation import fixture_git, user_config
from harness import git, stops
from harness.contracts import validate_plan
from harness.util import HarnessError, read_json
from test_harness import ROOT, RepoCase, approve_first_plan, published_and_paused, walk_exit
from test_runtime_changes import ScriptedBackend, decided, trigger_kind
from test_scope_boundary import blocked_then, new_task, receipt_entry, saved


class PlanEvidencePathTests(unittest.TestCase):
    def plan(self, path):
        return {"tasks": [{
            "id": "build", "title": "Build", "description": "Build the project", "depends_on": [],
            "allowed_paths": ["src/**"], "acceptance": ["Provide evidence"], "skills": [],
            "evidence_requirements": [
                {"id": "E1", "acceptance_index": 0, "kind": "static", "path": path},
            ],
        }]}

    def test_rejects_paths_without_one_canonical_spelling(self):
        for path in ("src/a\0b", "/src/a", "src/../a", "src//a", "src/./a", "src/a/", ".", "src\\a",
                     "src/.GiT/a", "src/.harness/a", "src/\ud800", "src/\udcc3\udca9.txt"):
            with self.subTest(path=path), self.assertRaises(HarnessError):
                validate_plan(self.plan(path))

    def test_accepts_paths_with_canonical_filename_bytes(self):
        for path in ("src/é.txt", "src/a\nb.txt", "src/a\t*.txt", ":colon.exe", os.fsdecode(b"src/\xff.txt")):
            with self.subTest(path=path):
                plan = self.plan(path)
                self.assertEqual(validate_plan(plan), plan["tasks"])


class IgnoredUntrackedTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name).resolve()
        main = self.directory / "main"
        main.mkdir()
        fixture_git(main, "init", "-q", "-b", "main")
        (main / ".gitignore").write_text("build/\n*.exe\n!keep.exe\nout/\n!out/keep.txt\ndist/\n\\!bang\n")
        (main / "sub").mkdir()
        (main / "sub" / ".gitignore").write_text("*.log\n")
        (main / "build").mkdir()
        (main / "build" / "forced.txt").write_text("tracked despite the ignore rule")
        (main / "src.txt").write_text("tracked")
        (main / "link").symlink_to("sub")
        fixture_git(main, "add", ".gitignore", "sub/.gitignore", "src.txt", "link")
        fixture_git(main, "add", "-f", "build/forced.txt")
        fixture_git(main, "commit", "-qm", "base")
        self.main = main
        self.repo = self.directory / "run"
        branch = "harness/run_evidence"
        fixture_git(main, "worktree", "add", "-qb", branch, str(self.repo), "HEAD")
        self.binding = git.capture_worktree_binding(self.repo, branch)
        self.exclude = Path(self.binding["common_dir"]) / "info" / "exclude"
        self.exclude.parent.mkdir(exist_ok=True)
        self.exclude.write_text("# common rules\nprivate-notes.md\n")
        self.global_exclude = self.directory / "global-ignore"
        self.global_exclude.write_text("*.tmp\n")

    def rules(self, paths):
        return git.ignored_untracked(self.repo, paths, binding=self.binding)

    def test_bound_matrix_matches_real_snapshot_listing(self):
        existing = ["build/forced.txt", "build/app.exe", "other.exe", "keep.exe", "out/keep.txt", "sub/a.log",
                    "private-notes.md", "scratch.tmp", "dist", "lit*eral.txt", "src.txt", "link", ":colon.exe",
                    "tab\tline\nbreak.exe", "!bang"]
        (self.repo / "out").mkdir()
        for name in existing:
            if not (self.repo / name).exists():
                (self.repo / name).write_text("fixture")
        paths = existing + ["build/new/never.bin", "build2/x.exe", "sub/deep/b.log", "missing/fine.txt",
                            "link/inside.log", "link/deeper/never.exe", "keep.exe"]
        expected = {
            "build/app.exe": (".gitignore", 1, "build/"),
            "build/new/never.bin": (".gitignore", 1, "build/"),
            "build2/x.exe": (".gitignore", 2, "*.exe"),
            "other.exe": (".gitignore", 2, "*.exe"),
            "out/keep.txt": (".gitignore", 4, "out/"),
            "sub/a.log": ("sub/.gitignore", 1, "*.log"),
            "sub/deep/b.log": ("sub/.gitignore", 1, "*.log"),
            "private-notes.md": (str(self.exclude), 2, "private-notes.md"),
            "scratch.tmp": (str(self.global_exclude), 1, "*.tmp"),
            ":colon.exe": (".gitignore", 2, "*.exe"),
            "tab\tline\nbreak.exe": (".gitignore", 2, "*.exe"),
            "!bang": (".gitignore", 7, r"\!bang"),
        }
        with user_config(f'[core]\n\texcludesFile = "{self.global_exclude}"\n'):
            with patch.object(git, "_launch", wraps=git._launch) as launch:
                actual = self.rules(paths)
            snapshot = git.snapshot(self.repo, binding=self.binding)

        self.assertEqual(actual, expected)
        self.assertEqual(set(existing) - actual.keys(), set(existing) & snapshot["files"].keys())
        query, = (call for call in launch.call_args_list if "check-ignore" in call.args[0])
        argv, env = query.args
        self.assertIn("--git-dir=" + self.binding["git_dir"], argv)
        self.assertEqual(env["GIT_COMMON_DIR"], self.binding["common_dir"])
        self.assertEqual(argv[-5:], ["check-ignore", "-v", "-z", "--stdin", "--no-index"])
        self.assertNotIn("--literal-pathspecs", argv)
        self.assertNotIn("GIT_INDEX_FILE", env)
        self.assertIs(query.kwargs["effect"], git.READ)
        self.assertEqual(query.kwargs["input"].split(b"\0")[:-1],
                         [b"./" + os.fsencode(name) for name in sorted(set(paths) - {
                             "link/inside.log", "link/deeper/never.exe", "build/forced.txt", "link", "src.txt",
                         })])

    def test_real_index_tracking_does_not_depend_on_head_or_file_presence(self):
        (self.repo / "build" / "forced.txt").unlink()
        (self.repo / "new.exe").write_text("staged only")
        fixture_git(self.repo, "add", "-f", "new.exe")
        self.assertEqual(self.rules(["build/forced.txt", "new.exe"]), {})

    def test_index_entries_that_only_match_as_a_pathspec_do_not_suppress_rules(self):
        (self.repo / "abc.exe").write_text("tracked")
        (self.repo / "a*.exe").write_text("untracked")
        fixture_git(self.repo, "add", "-f", "abc.exe")
        self.assertEqual(self.rules(["a*.exe", "a[bc]*.exe", "abc.exe", "build"]), {
            "a*.exe": (".gitignore", 2, "*.exe"),
            "a[bc]*.exe": (".gitignore", 2, "*.exe"),
            "build": (".gitignore", 1, "build/"),
        })

    def test_sparse_rules_remain_available_when_their_index_entry_masks_the_query(self):
        (self.repo / ".gitignore").write_text("*\n!build/\n")
        (self.repo / "build" / ".gitignore").write_text("*\n!keep.exe\n")
        fixture_git(self.repo, "add", "-f", ".gitignore", "build/.gitignore")
        fixture_git(self.repo, "update-index", "--skip-worktree", ".gitignore", "build/.gitignore")
        (self.repo / ".gitignore").unlink()
        (self.repo / "build" / ".gitignore").unlink()
        (self.repo / "*").write_text("literal wildcard")
        (self.repo / "build" / "*").write_text("literal wildcard")
        self.assertEqual(self.rules(["*", "build/*", "build/keep.exe", "build/forced.txt", ".gitignore"]), {
            "*": (".gitignore", 1, "*"),
            "build/*": ("build/.gitignore", 1, "*"),
        })

    def test_sparse_projection_is_read_only_and_preserves_leaf_directory_type(self):
        (self.repo / ".gitignore").write_text("*.exe\nbuild/\n")
        fixture_git(self.repo, "add", ".gitignore")
        fixture_git(self.repo, "update-index", "--skip-worktree", ".gitignore")
        (self.repo / ".gitignore").unlink()
        index = Path(self.binding["git_dir"]) / "index"
        before = index.read_bytes()
        with patch.dict(os.environ, {"TMPDIR": str(self.repo)}):
            self.assertEqual(self.rules(["build", "build/absent.exe", "build2"]), {
                "build": (".gitignore", 2, "build/"),
                "build/absent.exe": (".gitignore", 2, "build/"),
            })
        self.assertFalse((self.repo / ".gitignore").exists())
        self.assertFalse((self.repo / "build" / "absent.exe").exists())
        self.assertEqual(list(self.repo.glob("harness-ignore-*")), [])
        self.assertEqual(index.read_bytes(), before)

    def test_projection_never_creates_files_in_registered_worktrees_or_git_metadata(self):
        sibling = self.directory / "sibling"
        fixture_git(self.main, "worktree", "add", "-qb", "harness/sibling", str(sibling), "HEAD")
        sibling_tmp = sibling / "tmp"
        sibling_tmp.mkdir()
        alias = self.directory / "sibling-tmp-alias"
        alias.symlink_to(sibling_tmp, target_is_directory=True)
        fixture_git(self.repo, "update-index", "--skip-worktree", ".gitignore")
        (self.repo / ".gitignore").unlink()
        common = Path(self.binding["common_dir"])
        admin = Path(self.binding["git_dir"])
        forbidden = (self.main, self.repo, sibling, sibling_tmp, common, admin)

        def directory_states():
            return {d: (d.stat().st_mtime_ns, d.stat().st_ctime_ns, sorted(p.name for p in d.iterdir()))
                    for d in forbidden}

        before = directory_states()
        index_paths = [common / "index", admin / "index", common / "worktrees" / sibling.name / "index"]
        indexes = {index: (index.stat().st_mtime_ns, index.read_bytes()) for index in index_paths}
        for temp in (*forbidden, alias):
            with self.subTest(temp=temp), patch.dict(os.environ, {"TMPDIR": str(temp)}):
                with patch.object(tempfile, "TemporaryDirectory", wraps=tempfile.TemporaryDirectory) as create:
                    self.assertEqual(self.rules(["build"]), {"build": (".gitignore", 1, "build/")})
                create.assert_called_once()
                actual_parent = Path(create.call_args.kwargs["dir"]).resolve()
                self.assertFalse(any(actual_parent.is_relative_to(d.resolve()) for d in forbidden))
        with patch.dict(os.environ, {"TMPDIR": str(self.directory)}):
            with patch.object(tempfile, "TemporaryDirectory", wraps=tempfile.TemporaryDirectory) as create:
                self.assertEqual(self.rules(["build"]), {"build": (".gitignore", 1, "build/")})
            self.assertEqual(create.call_args.kwargs["dir"], self.directory)
        self.assertEqual(directory_states(), before)
        self.assertEqual({index: (index.stat().st_mtime_ns, index.read_bytes()) for index in index_paths}, indexes)

    def test_projection_avoids_main_checkout_with_a_separate_git_directory(self):
        main = self.directory / "separate-main"
        metadata = self.directory / "separate-metadata"
        repo = self.directory / "separate-run"
        branch = "harness/separate"
        main.mkdir()
        fixture_git(main, "init", "-qb", "main", "--separate-git-dir", str(metadata))
        (main / ".gitignore").write_text("build/\n")
        (main / "build").mkdir()
        (main / "build" / "forced.txt").write_text("tracked child")
        fixture_git(main, "add", "-f", ".gitignore", "build/forced.txt")
        fixture_git(main, "commit", "-qm", "base")
        fixture_git(main, "worktree", "add", "-qb", branch, str(repo), "HEAD")
        binding = git.capture_worktree_binding(repo, branch)
        fixture_git(repo, "update-index", "--skip-worktree", ".gitignore")
        (repo / ".gitignore").unlink()

        def states():
            return [(d.stat().st_mtime_ns, d.stat().st_ctime_ns, sorted(p.name for p in d.iterdir()))
                    for d in (main, metadata, repo)]

        before = states()
        with patch.dict(os.environ, {"TMPDIR": str(main)}):
            with patch.object(tempfile, "TemporaryDirectory", wraps=tempfile.TemporaryDirectory) as create:
                self.assertEqual(git.ignored_untracked(repo, ["build"], binding=binding),
                                 {"build": (".gitignore", 1, "build/")})
        create.assert_called_once()
        self.assertFalse(Path(create.call_args.kwargs["dir"]).resolve().is_relative_to(main))
        self.assertEqual(states(), before)

    def test_sparse_no_matches_from_many_parents_share_one_native_query(self):
        fixture_git(self.repo, "update-index", "--skip-worktree", ".gitignore")
        (self.repo / ".gitignore").unlink()
        names = [f"untracked-{n}/missing.txt" for n in range(64)] + ["keep.exe"]
        with patch.object(git, "_launch", wraps=git._launch) as launch:
            self.assertEqual(self.rules(names), {})
        query, = (call for call in launch.call_args_list if "check-ignore" in call.args[0])
        self.assertNotIn("--no-index", query.args[0])
        self.assertEqual(set(query.kwargs["input"].split(b"\0")[:-1]),
                         {b"./" + os.fsencode(name) for name in names})

    def test_projection_does_not_create_a_directory_for_another_query(self):
        (self.repo / ".gitignore").write_text("ghost/\n")
        (self.repo / "ghost").mkdir()
        (self.repo / "ghost" / ".gitignore").write_text("*.txt\n")
        fixture_git(self.repo, "add", "-f", ".gitignore", "ghost/.gitignore")
        fixture_git(self.repo, "update-index", "--skip-worktree", ".gitignore", "ghost/.gitignore")
        (self.repo / ".gitignore").unlink()
        (self.repo / "ghost" / ".gitignore").unlink()
        (self.repo / "ghost").rmdir()
        self.assertEqual(self.rules(["ghost", "ghost/*"]), {"ghost/*": (".gitignore", 1, "ghost/")})

    def test_projection_keeps_worktree_config_and_relative_excludes(self):
        fixture_git(self.main, "config", "extensions.worktreeConfig", "true")
        fixture_git(self.repo, "config", "--worktree", "core.excludesFile", "../global-ignore")
        fixture_git(self.repo, "update-index", "--skip-worktree", ".gitignore")
        (self.repo / ".gitignore").unlink()
        self.global_exclude.write_text("*\n")
        self.assertEqual(self.rules(["sub*", "src.*", "*"]), {
            "sub*": ("../global-ignore", 1, "*"),
            "src.*": ("../global-ignore", 1, "*"),
            "*": ("../global-ignore", 1, "*"),
        })

    def test_only_symlink_ancestors_are_skipped(self):
        (self.repo / "leaf.exe").symlink_to("missing")
        (self.repo / "sub" / "nested").symlink_to("missing")
        self.assertEqual(self.rules(["leaf.exe", "sub/nested/daughter.exe", "src.txt/child.exe"]), {
            "leaf.exe": (".gitignore", 2, "*.exe"),
            "src.txt/child.exe": (".gitignore", 2, "*.exe"),
        })
        with patch.object(git, "git_process", wraps=git.git_process) as process:
            self.assertEqual(self.rules(["link/inside.log", "sub/nested/daughter.exe"]), {})
        process.assert_not_called()

    def test_failure_preserves_the_git_or_io_error_type(self):
        args = ["check-ignore", "-v", "-z", "--stdin", "--no-index"]
        original = git.git_process
        for kind, value in (
            ("GitExit", subprocess.CompletedProcess(args, 128, b"", b"failed")),
            ("TimeoutExpired", subprocess.TimeoutExpired(args, 60)),
            ("PermissionError", PermissionError("fixture")),
        ):
            def run(repo, *git_args, **kwargs):
                if git_args[0] != "check-ignore":
                    return original(repo, *git_args, **kwargs)
                if isinstance(value, BaseException):
                    raise value
                return value

            with self.subTest(kind=kind), patch.object(git, "git_process", side_effect=run):
                with self.assertRaises(HarnessError) as failure:
                    self.rules(["other.exe"])
                self.assertEqual(failure.exception.stop,
                                 stops.make("runtime_failure", "io", data={"error_type": kind}))

    def test_changed_binding_stops_the_query(self):
        (self.repo / ".git").write_text("gitdir: /different\n")
        with patch.object(git, "git_process", wraps=git.git_process) as process:
            with self.assertRaises(HarnessError) as failure:
                self.rules(["other.exe"])
        process.assert_not_called()
        self.assertEqual(failure.exception.stop, stops.make("workspace_mismatch", "binding_changed"))


def evidence(task, path):
    task["evidence_requirements"] = [{"id": "E1", "acceptance_index": 0, "kind": "static", "path": path}]


class PlanAdmissionTests(RepoCase):
    def setUp(self):
        super().setUp()
        self.exclude = self.repo / ".git" / "info" / "exclude"
        self.exclude.write_text("*.exe\n")

    def test_supplied_plan_exits(self):
        plan = read_json(ROOT / "examples" / "plan.json")
        evidence(plan["tasks"][0], "build/app.exe")
        backend = ScriptedBackend()
        recoverable, disposable = (self.engine(backend) for _ in range(2))
        for engine in (recoverable, disposable):
            with self.assertRaises(HarnessError):
                engine.start("Implement greet", plan, pause_after_plan=True)
            run = saved(engine)
            self.assertEqual((run["stop"]["kind"], run["stop"]["reason"]), ("plan_evidence", "ignored_paths"))
            self.assertEqual(run["stop"]["data"]["paths"], {"greet": ["build/app.exe"]})
            self.assertEqual((run["tasks"], run["plan_history"], run["dispatches"]), ([], [], []))
            self.assertFalse((engine.directory / "plans" / "revision-0.json").exists())

        abandoned = walk_exit(self, disposable.directory, ("plan_evidence", "ignored_paths"),
                              backend=backend, expect_status="abandoned", choose=1)
        self.assertEqual(abandoned["plan_history"], [])
        self.exclude.write_text("*.exe\n!build/app.exe\n")
        after = walk_exit(self, recoverable.directory, ("plan_evidence", "ignored_paths"),
                          backend=backend, expect_status="awaiting_approval")
        self.assertFalse((recoverable.directory / "plans" / "revision-0.json").exists())
        after = approve_first_plan(self.engine(backend), after["id"], no_dispatch=True)
        self.assertEqual(read_json(recoverable.directory / "plans" / "revision-0.json")["tasks"], plan["tasks"])
        self.assertEqual(after["agent_dispatches"], 0)
        self.assertEqual(backend.calls, [])

    def test_model_first_plan_redo_uses_the_bound_git_diagnostic(self):
        def change(backend, kwargs, packet, result):
            if trigger_kind(kwargs, packet) == "plan":
                path = "build/app.txt" if "previous_invalid" in packet else "build/app.exe"
                evidence(result["new_tasks"][0], path)

        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        with patch.object(git, "_launch", wraps=git._launch) as launch:
            run = engine.start("Implement greet", pause_after_plan=True)
        first, second = run["dispatches"]
        self.assertEqual((first["status"], second["status"], second["retry_of"]),
                         ("invalid", "completed", first["id"]))
        for piece in ("greet", "E1", "build/app.exe", f"{self.exclude}:1:*.exe"):
            self.assertIn(piece, first["error"])
            self.assertIn(piece, backend.calls[1]["packet"]["previous_invalid"]["error"])
        run = approve_first_plan(self.engine(backend), run["id"], no_dispatch=True)
        self.assertEqual(run["tasks"][0]["evidence_requirements"][0]["path"], "build/app.txt")
        queries = [call.args for call in launch.call_args_list if "check-ignore" in call.args[0] and "--stdin" in call.args[0]]
        self.assertEqual(len(queries), 2)
        binding = run["worktree_binding"]
        for argv, env in queries:
            self.assertIn("--git-dir=" + binding["git_dir"], argv)
            self.assertEqual(env["GIT_COMMON_DIR"], binding["common_dir"])

    def test_ignored_paths_and_fixable_capacity_share_one_invalid_output(self):
        def change(backend, kwargs, packet, result):
            if trigger_kind(kwargs, packet) == "plan" and "previous_invalid" not in packet:
                evidence(result["new_tasks"][0], "build/app.exe")

        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        measure = engine.services.planning.capacity_report

        def report(tasks, original_tasks=None):
            if tasks and tasks[0].get("evidence_requirements"):
                return {"status": "required_overflow", "required_chars": 21000, "budget_chars": 20000}
            return measure(tasks, original_tasks)

        with patch.object(engine.services.planning, "capacity_report", side_effect=report):
            run = engine.start("Implement greet", pause_after_plan=True)
        first, second = run["dispatches"]
        self.assertEqual((first["status"], second["status"], second["retry_of"]),
                         ("invalid", "completed", first["id"]))
        redo = backend.calls[1]["packet"]["previous_invalid"]["error"]
        self.assertIn("build/app.exe", redo)
        self.assertIn("21000 字符超过预算 20000", redo)

    def test_scope_held_original_never_rechecks_ignore_rules(self):
        def change(backend, kwargs, packet, result):
            if trigger_kind(kwargs, packet) == "plan":
                evidence(result["new_tasks"][0], "later.txt")

        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", scope=["src/**"], pause_after_plan=True)
        before = saved(engine)
        self.assertEqual((before["stop"]["kind"], before["stop"]["reason"]), ("scope_extension", "initial_plan"))
        source = receipt_entry(before)
        self.assertEqual(source["status"], "completed")
        self.exclude.write_text("later.txt\n")
        with patch.object(git, "ignored_untracked", wraps=git.ignored_untracked) as query:
            with self.assertRaises(HarnessError):
                self.engine(backend).resume(before["id"])
            pending = self.engine(backend).resume(before["id"], scope=["hello.py"])
            self.assertEqual((pending["status"], pending["plan_history"]), ("awaiting_approval", []))
            after = approve_first_plan(self.engine(backend), pending["id"], no_dispatch=True)
        query.assert_not_called()
        self.assertEqual(len(backend.calls), 1)
        self.assertEqual(after["tasks"][0]["evidence_requirements"][0]["path"], "later.txt")
        self.assertEqual(after["dispatches"], [source])

    def test_query_failure_keeps_unjudged_receipt_for_normal_resume(self):
        def change(backend, kwargs, packet, result):
            if trigger_kind(kwargs, packet) == "plan":
                evidence(result["new_tasks"][0], "build/app.txt")

        process = git.git_process
        for kind in ("GitExit", "TimeoutExpired"):
            def fail(repo, *args, **kwargs):
                if args[0] != "check-ignore" or "--stdin" not in args:
                    return process(repo, *args, **kwargs)
                if kind == "TimeoutExpired":
                    raise subprocess.TimeoutExpired(args, 60)
                return subprocess.CompletedProcess(args, 128, b"", b"fixture check-ignore failure")

            with self.subTest(kind=kind):
                backend = ScriptedBackend(change)
                engine = self.engine(backend)
                with patch.object(git, "git_process", side_effect=fail), self.assertRaises(HarnessError):
                    engine.start("Implement greet", pause_after_plan=True)
                run = saved(engine)
                original = receipt_entry(run)
                self.assertEqual((run["stop"]["kind"], run["stop"]["reason"], run["stop"]["data"]["error_type"]),
                                 ("runtime_failure", "io", kind))
                self.assertEqual((original["status"], run["plan_history"], len(backend.calls)), ("failed", [], 1))
                after = self.engine(backend).resume(run["id"])
                self.assertEqual([(d["id"], d["status"]) for d in after["dispatches"]], [(original["id"], "completed")])
                self.assertEqual((after["status"], len(backend.calls)), ("awaiting_approval", 1))

    def test_nul_fails_pure_validation_at_both_entry_points(self):
        invalid_path = "bad\0name.txt"
        plan = read_json(ROOT / "examples" / "plan.json")
        evidence(plan["tasks"][0], invalid_path)
        with self.assertRaises(HarnessError) as error:
            self.engine().start("Implement greet", plan)
        self.assertEqual(error.exception.stop["reason"], "input_schema")

        def change(backend, kwargs, packet, result):
            if trigger_kind(kwargs, packet) == "plan" and "previous_invalid" not in packet:
                evidence(result["new_tasks"][0], invalid_path)

        backend = ScriptedBackend(change)
        with patch.object(git, "ignored_untracked", wraps=git.ignored_untracked) as query:
            run = self.engine(backend).start("Implement greet", pause_after_plan=True)
        self.assertEqual([d["status"] for d in run["dispatches"]], ["invalid", "completed"])
        self.assertIn("NUL", run["dispatches"][0]["error"])
        query.assert_not_called()

    def test_revision_checks_new_task_and_execution_checks_published_evidence(self):
        def revise(backend, packet, result):
            new_task(backend, packet, result)
            path = "build/new.txt" if "previous_invalid" in packet else "build/new.exe"
            task = result["new_tasks"][0]
            task["allowed_paths"].append("build/**")
            evidence(task, path)

        backend = blocked_then(revise)
        change = backend.change

        def exercise(backend, kwargs, packet, result):
            change(backend, kwargs, packet, result)
            if kwargs["role"] == "worker" and result["task_id"] == "prepare":
                path = kwargs["cwd"] / "build" / "new.txt"
                path.parent.mkdir()
                path.write_text("evidence")
            if trigger_kind(kwargs, packet) == "task" and "preflight" in (packet["trigger"].get("feedback") or {}):
                decided(result, "ask", reason="How should we recover the evidence?")

        backend.change = exercise
        plan = read_json(ROOT / "examples" / "plan.json")
        evidence(plan["tasks"][0], "existing.txt")
        engine = self.engine(backend)
        first = published_and_paused(engine, "Implement greet", plan,
                                     scope=["hello.py", "support.txt", "build/**"])
        worktree = Path(first["worktree"])
        self.exclude.write_text("*.exe\nexisting.txt\n")
        (worktree / "existing.txt").write_text("now ignored")
        with self.assertRaises(HarnessError):
            approve_first_plan(self.engine(backend), first["id"])
        after = saved(engine)
        self.assertEqual((after["stop"]["kind"], after["stop"]["reason"]),
                         ("operator_decision", "answer_required"))
        invalid = [d for d in after["dispatches"] if d["status"] == "invalid"]
        self.assertEqual(len(invalid), 1)
        self.assertIn("prepare", invalid[0]["error"])
        self.assertIn("build/new.exe", invalid[0]["error"])
        self.assertEqual(len(after["plan_history"]), 2, after["stop"])
        self.assertEqual(read_json(Path(after["plan_history"][1]["artifact"]))["tasks"][-1]["id"], "prepare")
        preflight = read_json(engine.directory / "preflight" / "greet" / "2" / "result.json")
        self.assertIn({"code": "evidence_invalid", "requirement_id": "E1", "path": "existing.txt",
                       "reason": "outside_candidate"}, preflight["failures"])
