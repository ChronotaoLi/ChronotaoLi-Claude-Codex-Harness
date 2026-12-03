"""A task's definition is fixed by the plan that created it; a revision only appends.

Appending scope or commands to the current task and selecting it retains its owned candidate across durable
boundaries; any other revision archives it; a published plan version that is malformed or rewrites an earlier
version's task stops.
"""
import copy
import hashlib
from pathlib import Path
from unittest.mock import patch

from harness import git
from harness.contracts import review_approved, task_revision_error, validate_plan
from harness.util import HarnessError, read_json, write_json
import harness.worker_receipts as worker_receipts_module
from test_harness import assert_stop, ROOT, RepoCase, walk_exit
from test_runtime_changes import (READ_ONLY, ScriptedBackend, current_tasks, finding, revised, set_review, trigger_kind,
                                  update)


STAGED = 'def greet(name):\n    return f"Hello, {name}!"\n# retained staged candidate\n'
CANDIDATE = STAGED + "# retained unstaged candidate\n"
NOTES = "untracked evidence from the original worker\n"


class DescriptionBackend(ScriptedBackend):
    def __init__(self, case, *, rejected=False, prerequisite=False):
        super().__init__(self.change_result)
        self.case, self.rejected, self.prerequisite = case, rejected, prerequisite
        self.worker_ids = []
        self.retained_seen = []

    def invoke(self, **kwargs):
        if kwargs["role"] == "worker":
            state = read_json(kwargs["run_path"])
            if self.worker_ids and not self.prerequisite:
                self.case.assertEqual(kwargs["task"]["id"], "greet")
                self.case.assert_candidate(kwargs["cwd"])
                self.case.assertNotIn("pending_directive", state)
                self.case.assertEqual(state["current_task"], "greet")
                entry = next(d for d in state["dispatches"] if d["id"] == kwargs["job"].name)
                self.case.assertIs(entry["invoked"], True)
                self.retained_seen.append(sum(state["attempts"].values()))
            if self.worker_ids and self.prerequisite and kwargs["task"]["id"] == "prepare":
                self.case.assertFalse((kwargs["cwd"] / "hello.py").exists())
                self.case.assertFalse((kwargs["cwd"] / "notes.txt").exists())
            self.worker_ids.append(kwargs["job"].name)
        return super().invoke(**kwargs)

    def change_result(self, backend, kwargs, packet, result):
        if kwargs["role"] == "worker" and len(self.worker_ids) == 1:
            (kwargs["cwd"] / "hello.py").write_text(STAGED)
            git.git(kwargs["cwd"], "add", "hello.py")
            (kwargs["cwd"] / "hello.py").write_text(CANDIDATE)
            (kwargs["cwd"] / "notes.txt").write_text(NOTES)
            if not self.rejected:
                result.update(status="blocked", blocker_kind="task", blockers=["Clarify the same task"],
                              summary="Candidate needs a prerequisite check")
        elif kwargs["role"] == "worker":
            with (kwargs["cwd"] / "hello.py").open("a") as stream:
                stream.write("# fresh worker edit after retained guard consumption\n")
        if self.rejected and kwargs["kind"] == "review" and sum(
                call["kind"] == "review" for call in self.calls) == 1:
            set_review(result, [finding()])
        if trigger_kind(kwargs, packet) == "task" and packet["trigger"]["feedback"] and len(packet.get("accepted", {})) == 0:
            task = self.case.plan()["tasks"][0]
            updates = [update(task, deps=["prepare"]) if self.prerequisite else update(task, commands=[READ_ONLY])]
            new_tasks = []
            if self.prerequisite:
                prerequisite = copy.deepcopy(self.case.plan()["tasks"][0])
                prerequisite.update(id="prepare", title="Prepare the greeting prerequisite")
                new_tasks.append(prerequisite)
            revised(result, packet, "Add a prerequisite check", new_tasks=new_tasks, updates=updates,
                    selected="prepare" if self.prerequisite else "greet",
                    instruction="Refine this task without changing its acceptance")


class DescriptionReplanTests(RepoCase):
    def plan(self, *, two_ready=False):
        plan = read_json(ROOT / "examples/plan.json")
        plan["tasks"][0]["allowed_paths"].extend(["notes.txt", "extra.txt"])
        if two_ready:
            other = copy.deepcopy(plan["tasks"][0])
            other.update(id="other", title="Another independently ready task", allowed_paths=["other.txt"])
            plan["tasks"].append(other)
        return plan

    def assert_candidate(self, worktree):
        self.assertEqual((worktree / "hello.py").read_text(), CANDIDATE)
        self.assertEqual(git.git(worktree, "show", ":hello.py"), STAGED)
        self.assertEqual((worktree / "notes.txt").read_text(), NOTES)
        self.assertIn("notes.txt", git.git(worktree, "ls-files", "--others", "--exclude-standard"))

    def assert_no_archive(self, engine):
        self.assertEqual(list((engine.directory / "recovery").glob("revision-*")), [])

    def interrupted(self, boundary="pending", *, rejected=False, two_ready=False):
        """Stop after the revision landed (pending) or after it was published."""
        backend = DescriptionBackend(self, rejected=rejected)
        engine = self.engine(backend)
        planning = engine.services.planning
        if boundary == "pending":
            interruption = patch.object(planning, "apply_pending_revision", side_effect=KeyboardInterrupt())
        else:
            original = planning.apply_pending_revision

            def publish():
                original()
                raise KeyboardInterrupt()
            interruption = patch.object(planning, "apply_pending_revision", side_effect=publish)
        with interruption, self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greeting", self.plan(two_ready=two_ready))
        self.assert_candidate(engine.worktree)
        self.assert_no_archive(engine)
        return engine, backend

    def plan_file(self, engine, revision=1):
        return read_json(engine.directory / "plans" / f"revision-{revision}.json")

    def assert_stops_without_reset_or_calls(self, engine, backend, kind, reason, *, data=None, source=None):
        calls = copy.deepcopy(backend.calls)
        resumed = self.engine(backend)
        with patch("harness.planning.git.archive_and_reset") as archive, self.assertRaises(HarnessError) as caught:
            resumed.resume(engine.run["id"])
        assert_stop(self, caught.exception, kind, reason, data=data, source=source)
        archive.assert_not_called()
        self.assertEqual(backend.calls, calls)
        self.assert_no_archive(engine)
        return resumed

    def test_two_ready_tasks_keep_candidate_bound_to_its_original_task(self):
        backend = DescriptionBackend(self)
        engine = self.engine(backend)
        original = self.plan(two_ready=True)
        result = engine.start("Implement greeting", original, step=True)
        self.assertEqual(result["status"], "paused")
        self.assertEqual(set(result["accepted"]), {"greet"})
        self.assertEqual(result["attempts"], {"greet": 2})
        self.assertEqual(backend.retained_seen, [2])
        self.assertEqual(len(set(backend.worker_ids)), 2)
        self.assertEqual(result["tasks"][1], original["tasks"][1])
        self.assertEqual(result["original_tasks"], original["tasks"])
        self.assertNotIn("pending_directive", result)
        self.assert_no_archive(engine)

    def test_rejected_candidate_gets_fresh_verification_and_review(self):
        backend = DescriptionBackend(self, rejected=True)
        engine = self.engine(backend)
        result = engine.start("Implement greeting", self.plan())
        self.assertEqual(result["status"], "completed")
        self.assertEqual(sum(result["attempts"].values()), 2)
        self.assertEqual(len(result["plan_history"]), 2)
        self.assertEqual(self.plan_file(engine)["candidate"], "retain")
        reviews = result["review_history"]["greet"]
        self.assertEqual([review_approved(item["review"]) for item in reviews], [False, True])
        self.assertNotEqual(reviews[0]["artifact"], reviews[1]["artifact"])
        reviewers = [d for d in result["dispatches"] if d["role"] == "reviewer" and d["kind"] == "review"]
        self.assertEqual(len({d["id"] for d in reviewers}), 2)
        verifications = [d for d in result["dispatches"] if d["role"] == "verification" and d["task_id"] == "greet"]
        self.assertEqual(len(verifications), 2)
        self.assertIn("fresh worker edit", (engine.worktree / "hello.py").read_text())
        self.assert_no_archive(engine)

    def test_interruption_before_publication_reuses_landed_revision(self):
        engine, backend = self.interrupted()
        saved = read_json(engine.directory / "state.json")
        pending = saved["pending_revision"]
        self.assertEqual(set(pending), {"revision", "artifact", "artifact_digest"})
        self.assertEqual(pending["revision"], 1)
        self.assertNotIn("commander:decide:run", saved["commander_receipts"])
        content = self.plan_file(engine)
        self.assertEqual(content["candidate"], "retain")
        self.assertEqual(content["directive"]["selected_task"], "greet")
        # The revision appended one command; the task's definition is the plan's own.
        self.assertEqual(content["tasks"][0], {**self.plan()["tasks"][0], "required_commands": [READ_ONLY]})
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(sum(call["role"] == "commander" for call in backend.calls), 1)
        self.assertEqual(result["attempts"], {"greet": 2})
        self.assertEqual(backend.retained_seen, [2])
        self.assert_no_archive(engine)

    def test_published_revision_binds_directive_task_and_retained_snapshot(self):
        engine, backend = self.interrupted("published", two_ready=True)
        saved = read_json(engine.directory / "state.json")
        content = self.plan_file(engine)
        self.assertNotIn("pending_revision", saved)
        self.assertEqual(saved["plan_history"][-1], {"revision": 1, "artifact": content and str(
            engine.directory / "plans" / "revision-1.json"), "artifact_digest": saved["plan_history"][-1]["artifact_digest"]})
        self.assertEqual(set(saved["plan_history"][-1]), {"revision", "artifact", "artifact_digest"})
        self.assertEqual(saved["current_task"], "greet")
        self.assertEqual(saved["pending_directive"], {"directive": content["directive"],
                                                      "snapshot_digest": content["snapshot_digest"], "revision": 1,
                                                      "source": {"dispatch_id": content["source"]["dispatch_id"],
                                                                 "action": "revise", "reason": content["reason"]}})
        self.assertEqual(saved["tasks"], content["tasks"])
        result = self.engine(backend).resume(engine.run["id"], step=True)
        self.assertEqual(set(result["accepted"]), {"greet"})
        self.assertEqual(sum(result["attempts"].values()), 2)
        # One decide selected among two ready tasks, one revised after the blocker.
        self.assertEqual(sum(call["role"] == "commander" for call in backend.calls), 2)
        # The next model call after the revision was the retained task's worker.
        roles = [call["role"] for call in backend.calls]
        self.assertEqual(roles[len(roles) - roles[::-1].index("commander")], "worker")
        self.assert_no_archive(engine)

    def test_changed_bytes_index_or_untracked_file_stop_without_reset_or_calls(self):
        for mutation in ("bytes", "index", "untracked", "new_untracked"):
            with self.subTest(mutation=mutation):
                engine, backend = self.interrupted()
                if mutation == "bytes":
                    (engine.worktree / "hello.py").write_text(CANDIDATE + "# outside edit\n")
                elif mutation == "index":
                    git.git(engine.worktree, "add", "hello.py")
                elif mutation == "untracked":
                    (engine.worktree / "notes.txt").write_text(NOTES + "changed\n")
                else:
                    (engine.worktree / "extra.txt").write_text("An additional in-scope untracked file\n")
                snapshot = engine.context.snapshot()
                resumed = self.assert_stops_without_reset_or_calls(
                    engine, backend, "workspace_mismatch", "candidate_changed")
                self.assertEqual(resumed.context.snapshot(), snapshot)
                self.assertIn("pending_revision", read_json(engine.directory / "state.json"))

    def test_published_guard_rejects_later_candidate_mutation_before_dispatch(self):
        engine, backend = self.interrupted("published")
        (engine.worktree / "notes.txt").unlink()
        self.assert_stops_without_reset_or_calls(engine, backend, "workspace_mismatch", "candidate_changed",
                                                 source={"task_id": "greet"})
        self.assertEqual((engine.worktree / "hello.py").read_text(), CANDIDATE)

    def test_missing_or_changed_plan_or_original_stops_without_new_calls(self):
        for boundary, target, change in (("pending", "plan", "changed"), ("pending", "plan", "missing"),
                                         ("pending", "original", "changed"), ("published", "plan", "changed"),
                                         ("published", "plan", "missing")):
            with self.subTest(boundary=boundary, target=target, change=change):
                engine, backend = self.interrupted(boundary)
                content = self.plan_file(engine)
                if target == "original":
                    source = content["source"]
                else:
                    ledger = read_json(engine.directory / "state.json")
                    reference = ledger["pending_revision"] if boundary == "pending" else ledger["plan_history"][-1]
                    source = {key: reference[key] for key in ("artifact", "artifact_digest")}
                artifact = Path(source["artifact"])
                if change == "missing":
                    artifact.unlink()
                else:
                    artifact.write_bytes(artifact.read_bytes() + b"\n")
                if boundary == "published" and change == "changed":
                    source = None
                self.assert_stops_without_reset_or_calls(engine, backend, "evidence", "runtime_integrity",
                                                         source=source)
                self.assert_candidate(engine.worktree)

    def test_pending_revision_replays_original_against_ledger_before_any_reset(self):
        for change in ("acceptance", "current_task", "plan_directive"):
            with self.subTest(change=change):
                engine, backend = self.interrupted(two_ready=True)
                saved = read_json(engine.directory / "state.json")
                if change == "acceptance":
                    saved["tasks"][0]["acceptance"].append("An acceptance the revision never saw")
                elif change == "current_task":
                    saved["current_task"] = None
                write_json(engine.directory / "state.json", saved)
                if change == "plan_directive":
                    # A file that is consistent with its own digest but not with the original.
                    path = engine.directory / "plans" / "revision-1.json"
                    content = read_json(path)
                    content["directive"]["instruction"] = "A different instruction"
                    write_json(path, content)
                    saved["pending_revision"]["artifact_digest"] = hashlib.sha256(path.read_bytes()).hexdigest()
                    write_json(engine.directory / "state.json", saved)
                self.assert_stops_without_reset_or_calls(engine, backend, "evidence", "runtime_integrity")
                self.assert_candidate(engine.worktree)

    def plan_with_requirement(self, **kwargs):
        plan = DescriptionReplanTests.plan(self, **kwargs)
        plan["tasks"][0]["evidence_requirements"] = [
            {"id": "greeting", "acceptance_index": 0, "kind": "static", "path": "hello.py"}]
        return plan

    def test_pending_revision_rejects_type_only_change_in_bound_plan(self):
        with patch.object(self, "plan", side_effect=self.plan_with_requirement):
            engine, backend = self.interrupted()
        path = engine.directory / "plans" / "revision-1.json"
        content = read_json(path)
        content["tasks"][0]["evidence_requirements"][0]["acceptance_index"] = False
        write_json(path, content)
        ledger = engine.directory / "state.json"
        saved = read_json(ledger)
        saved["pending_revision"]["artifact_digest"] = hashlib.sha256(path.read_bytes()).hexdigest()
        write_json(ledger, saved)
        calls = list(backend.calls)
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(saved["id"])
        stop = caught.exception.stop
        self.assertEqual((stop["kind"], stop["reason"]), ("evidence", "runtime_integrity"))
        self.assertEqual(backend.calls, calls)
        self.assert_candidate(engine.worktree)
        self.assert_no_archive(engine)

    def test_directive_gate_rechecks_type_of_live_task_copy(self):
        with patch.object(self, "plan", side_effect=self.plan_with_requirement):
            engine, _ = self.interrupted("published")
        planning = engine.services.planning
        snapshot = engine.context.snapshot()
        planning.check_directive("greet", snapshot)
        engine.run["tasks"][0]["evidence_requirements"][0]["acceptance_index"] = False
        with self.assertRaises(HarnessError) as caught:
            planning.check_directive("greet", snapshot)
        stop = caught.exception.stop
        self.assertEqual((stop["kind"], stop["reason"]), ("workspace_mismatch", "directive_mismatch"))
        self.assert_candidate(engine.worktree)

    def test_published_directive_rejects_ledger_tampering_and_task_rebinding(self):
        for change in ("description", "acceptance", "scope", "current_task", "directive"):
            with self.subTest(change=change):
                engine, backend = self.interrupted("published", two_ready=True)
                saved = read_json(engine.directory / "state.json")
                if change == "directive":
                    saved.pop("pending_directive")
                elif change == "current_task":
                    saved["current_task"] = "other"
                elif change == "description":
                    saved["tasks"][0]["description"] = "A different description absent from the original revision"
                elif change == "scope":
                    saved["tasks"][0]["allowed_paths"] = ["hello.py"]
                else:
                    saved["tasks"][0]["acceptance"].append("An unexplained acceptance change")
                write_json(engine.directory / "state.json", saved)
                kind, reason = {
                    "directive": ("runtime_failure", "invariant"),
                    "current_task": ("evidence", "load_integrity"),
                }.get(change, ("evidence", "runtime_integrity"))
                self.assert_stops_without_reset_or_calls(engine, backend, kind, reason)
                self.assert_candidate(engine.worktree)

    def test_head_or_git_binding_change_stops_without_archiving_candidate(self):
        for change in ("head", "binding"):
            with self.subTest(change=change):
                engine, backend = self.interrupted()
                if change == "head":
                    git.git(engine.worktree, "-c", "user.name=Test", "-c", "user.email=test@localhost",
                            "-c", "commit.gpgsign=false", "commit", "--only", "--allow-empty", "-m", "external commit")
                else:
                    gitfile = engine.worktree / ".git"
                    gitfile.write_bytes(gitfile.read_bytes() + b"\n")
                if change == "head":
                    self.assert_stops_without_reset_or_calls(
                        engine, backend, "workspace_mismatch", "head_changed",
                        data={"expected_head": engine.run["expected_head"]})
                else:
                    self.assert_stops_without_reset_or_calls(engine, backend, "workspace_mismatch", "binding_changed")
                self.assertEqual((engine.worktree / "hello.py").read_text(), CANDIDATE)
                self.assertEqual((engine.worktree / "notes.txt").read_text(), NOTES)

    def test_preparation_failure_keeps_directive_and_invocation_budgets(self):
        engine, backend = self.interrupted("published")
        saved = read_json(engine.directory / "state.json")
        resumed = self.engine(backend)
        original = worker_receipts_module.write_json

        def fail_worker(path, value):
            # Worker input publication fails during local preparation.
            if path.name == "packet.json":
                raise OSError(28, "No space left on device")
            return original(path, value)

        with patch.object(worker_receipts_module, "write_json", fail_worker), self.assertRaises(HarnessError) as caught:
            resumed.resume(engine.run["id"])
        assert_stop(self, caught.exception, "runtime_failure", "io",
                    data={"error_type": "OSError"})
        after = read_json(engine.directory / "state.json")
        self.assertEqual(after["pending_directive"], saved["pending_directive"])
        self.assertEqual(after["attempts"], saved["attempts"])
        self.assertEqual(after["agent_dispatches"], saved["agent_dispatches"])
        self.assertEqual(backend.calls[-1]["role"], "commander")
        self.assertEqual(after["agent_dispatches"], sum(d.get("invoked", True) for d in after["dispatches"]
                                                      if d["role"] in ("worker", "reviewer", "commander")))
        self.assertEqual(len(backend.worker_ids), 1)
        self.assert_candidate(engine.worktree)
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(backend.retained_seen, [2])
        self.assertNotIn("pending_directive", result)

    def test_retained_candidate_change_before_dispatch_stops_and_restores(self):
        for target in ("bytes", "index"):
            with self.subTest(target=target):
                engine, backend = self.interrupted("published")
                saved = read_json(engine.directory / "state.json")
                if target == "bytes":
                    (engine.worktree / "hello.py").write_text(CANDIDATE + "# outside edit\n")
                else:
                    git.git(engine.worktree, "add", "hello.py")
                resumed = self.engine(backend)
                with self.assertRaises(HarnessError) as caught:
                    resumed.resume(engine.run["id"])
                assert_stop(self, caught.exception, "workspace_mismatch", "candidate_changed",
                            source={"task_id": "greet"})
                after = read_json(engine.directory / "state.json")
                self.assertEqual(after["pending_directive"], saved["pending_directive"])
                self.assertEqual((after["attempts"], after["agent_dispatches"]), (saved["attempts"], saved["agent_dispatches"]))
                self.assertEqual(after["dispatches"], saved["dispatches"])
                self.assertEqual(len(backend.worker_ids), 1)
                # Restoring the bound candidate lets the same directive dispatch.
                if target == "bytes":
                    (engine.worktree / "hello.py").write_text(CANDIDATE)
                else:
                    git.git(engine.worktree, "reset", "-q", "hello.py")
                    git.git(engine.worktree, "add", "hello.py")
                    (engine.worktree / "hello.py").write_text(STAGED)
                    git.git(engine.worktree, "add", "hello.py")
                    (engine.worktree / "hello.py").write_text(CANDIDATE)
                # Row candidate-changed: the listed plain resume after the restore.
                result = walk_exit(self, engine.directory, ("workspace_mismatch", "candidate_changed"),
                                   backend=backend, expect_status="completed")
                worker, = [entry for entry in result["dispatches"][len(saved["dispatches"]):]
                           if entry["role"] == "worker"]
                self.assertIs(worker["invoked"], True)
                self.assertEqual(worker["id"], backend.worker_ids[-1])
                self.assertEqual(worker["directive_source"], saved["pending_directive"]["source"])
                self.assertEqual(worker["snapshot_digest"], saved["pending_directive"]["snapshot_digest"])
                self.assertEqual(result["attempts"], {"greet": 2})
                self.assertEqual(backend.retained_seen, [2])

    def test_new_prerequisite_still_archives_candidate_before_other_task(self):
        backend = DescriptionBackend(self, prerequisite=True)
        engine = self.engine(backend)
        result = engine.start("Implement greeting", self.plan())
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["attempts"], {"greet": 2, "prepare": 1})
        archive = engine.directory / "recovery" / "revision-1"
        self.assertEqual((archive / "files" / "hello.py").read_text(), CANDIDATE)
        self.assertEqual((archive / "files" / "notes.txt").read_text(), NOTES)
        content = self.plan_file(engine)
        self.assertEqual(content["candidate"], "archive")
        self.assertNotIn("pending_directive", result)

    def test_appended_dependency_archives_candidate_even_when_its_task_stays_selected(self):
        for fields, outcome in (({"commands": [READ_ONLY]}, "retain"), ({"deps": ["first"]}, "archive")):
            with self.subTest(outcome=outcome):
                self.setUp()
                seen = []

                def observe(backend, kwargs, packet):
                    if kwargs["role"] == "worker" and kwargs["task"]["id"] == "greet":
                        seen.append(((kwargs["cwd"] / "hello.py").read_text(), (kwargs["cwd"] / "notes.txt").exists()))

                def change(backend, kwargs, packet, result, fields=fields):
                    greets = [c for c in backend.calls if c["role"] == "worker" and c["task_id"] == "greet"]
                    if kwargs["role"] == "worker" and kwargs["task"]["id"] == "greet":
                        with (kwargs["cwd"] / "hello.py").open("a") as stream:
                            stream.write(f"# greet worker {len(greets)}\n")
                        if len(greets) == 1:
                            (kwargs["cwd"] / "notes.txt").write_text(NOTES)
                            result.update(status="blocked", blocker_kind="task", blockers=["Order greet after first"])
                    elif trigger_kind(kwargs, packet) == "task" and packet["trigger"]["feedback"]:
                        revised(result, packet, "Order greet after first", selected="greet",
                                updates=[update(current_tasks(packet)[1], **fields)])
                plan = self.plan()
                first = {**copy.deepcopy(plan["tasks"][0]), "id": "first", "title": "Write the first greeting",
                         "allowed_paths": ["hello.py"]}
                plan["tasks"].insert(0, first)
                backend = ScriptedBackend(change)
                backend.before_result = observe
                engine = self.engine(backend)
                result = engine.start("Implement greeting", plan)
                self.assertEqual(result["status"], "completed")
                self.assertEqual(self.plan_file(engine)["candidate"], outcome)
                (before, _), (after, notes) = seen
                if outcome == "retain":
                    self.assertEqual((after, notes), (before + "# greet worker 1\n", True))
                    self.assert_no_archive(engine)
                else:
                    # Same task selected, but a new dependency: the next worker starts from the accepted commit.
                    self.assertEqual((after, notes), (before, False))
                    archive = engine.directory / "recovery" / "revision-1" / "files"
                    self.assertEqual((archive / "notes.txt").read_text(), NOTES)

    def published_revisions(self, count, plan):
        """A run interrupted right after its ``count``-th published revision, before that directive's worker starts.

        Revision 1 adds ``prepare`` (a copy of greet) as greet's new dependency; revision 2 appends a command to it.
        """
        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker" and sum(c["role"] == "worker" for c in backend.calls) <= 2:
                result.update(status="blocked", blocker_kind="task", blockers=["A prerequisite is missing"])
            elif trigger_kind(kwargs, packet) == "task" and packet["trigger"]["feedback"]:
                tasks = current_tasks(packet)
                if len(tasks) == 1:
                    prepare = {**copy.deepcopy(tasks[0]), "id": "prepare", "title": "Prepare the greeting"}
                    revised(result, packet, "Add a prerequisite", new_tasks=[prepare], selected="prepare",
                            updates=[update(tasks[0], deps=["prepare"])])
                else:  # The second version appends to the task the first one added.
                    revised(result, packet, "Check the prerequisite", selected="prepare",
                            updates=[update(tasks[1], commands=[READ_ONLY])])
        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        planning = engine.services.planning
        original, published = planning.apply_pending_revision, []

        def publish():
            original()
            published.append(True)
            if len(published) == count:
                raise KeyboardInterrupt()
        with patch.object(planning, "apply_pending_revision", side_effect=publish), \
                self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greeting", plan)
        self.assertEqual(len(engine.run["plan_history"]), count + 1)
        return engine, backend

    def assert_rewritten_version_stops_resume(self, engine, backend, revision, change):
        """Rewrite one published version with ``change`` and rebind its digest (and, for the last, the ledger's mirror),
        so that only the content is wrong: resume stops as evidence/runtime_integrity, with no model call and the
        ledger's bytes unchanged. Returns every version's tasks."""
        path = engine.directory / "plans" / f"revision-{revision}.json"
        content = read_json(path)
        change(content)
        write_json(path, content)
        saved = read_json(engine.directory / "state.json")
        saved["plan_history"][revision]["artifact_digest"] = hashlib.sha256(path.read_bytes()).hexdigest()
        if revision == len(saved["plan_history"]) - 1:
            saved["tasks"] = content["tasks"]
        write_json(engine.directory / "state.json", saved)
        raw, calls = (engine.directory / "state.json").read_bytes(), copy.deepcopy(backend.calls)
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"])
        self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]),
                         ("evidence", "runtime_integrity"))
        self.assertEqual(backend.calls, calls)
        self.assertEqual((engine.directory / "state.json").read_bytes(), raw)
        return [self.plan_file(engine, number)["tasks"] for number in range(len(saved["plan_history"]))]

    def test_published_plan_rewriting_an_earlier_version_stops_resume_before_any_dispatch(self):
        for tamper in ("later task description", "dropped empty commands"):
            with self.subTest(tamper=tamper):
                self.setUp()
                plan = self.plan()
                plan["tasks"][0]["required_commands"] = []
                engine, backend = self.published_revisions(2, plan)
                self.assertEqual(self.plan_file(engine, 2)["tasks"][1]["required_commands"], [READ_ONLY])
                if tamper == "later task description":
                    def change(content):
                        content["tasks"][1]["description"] = "A description the plan that created prepare never had"
                else:
                    def change(content):
                        del content["tasks"][0]["required_commands"]
                versions = self.assert_rewritten_version_stops_resume(engine, backend, 2, change)
                # Every version is a well-formed plan: the append rule between revisions 1 and 2 is what stops.
                for tasks in versions:
                    validate_plan({"tasks": tasks})
                self.assertIsNotNone(task_revision_error(versions[1], versions[2]))

    def test_malformed_published_plan_version_stops_resume_before_any_dispatch(self):
        """Each published version is checked against the plan contract before adjacent versions are compared.

        Each case is one the append rule alone lets through: the last version's new task has no later version, a
        middle version's new task lacks a key the next version supplies, and ``0 == False`` hides a changed index.
        """
        cases = {"latest new task depends_on null": (1, 1, lambda tasks: tasks[1].update(depends_on=None)),
                 "middle new task without allowed_paths": (2, 1, lambda tasks: tasks[1].pop("allowed_paths")),
                 "acceptance_index 0 to false": (2, 2, lambda tasks: tasks[0]["evidence_requirements"][0].update(
                     acceptance_index=False))}
        for name, (count, revision, change) in cases.items():
            with self.subTest(case=name):
                self.setUp()
                plan = self.plan()
                plan["tasks"][0]["evidence_requirements"] = [
                    {"id": "greeting", "acceptance_index": 0, "kind": "static", "path": "hello.py"}]
                engine, backend = self.published_revisions(count, plan)
                versions = self.assert_rewritten_version_stops_resume(
                    engine, backend, revision, lambda content: change(content["tasks"]))
                with self.assertRaises(HarnessError):
                    validate_plan({"tasks": versions[revision]})

    def test_resume_refuses_a_plan_mirror_with_a_different_json_type(self):
        plan = self.plan()
        plan["tasks"][0]["evidence_requirements"] = [
            {"id": "greeting", "acceptance_index": 0, "kind": "static", "path": "hello.py"}]
        engine, backend = self.published_revisions(1, plan)
        ledger = engine.directory / "state.json"
        events = engine.directory / "events.jsonl"
        saved, logged, dispatched = read_json(ledger), events.read_bytes(), copy.deepcopy(backend.calls)
        for field in ("tasks", "original_tasks"):
            for value in (False, 0.0):
                with self.subTest(mirror=field, replacement=type(value)):
                    changed = copy.deepcopy(saved)
                    changed[field][0]["evidence_requirements"][0]["acceptance_index"] = value
                    self.assertEqual(changed, saved)
                    write_json(ledger, changed)
                    raw = ledger.read_bytes()
                    with self.assertRaises(HarnessError) as caught:
                        self.engine(backend).resume(saved["id"])
                    self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]),
                                     ("evidence", "runtime_integrity"))
                    self.assertEqual((ledger.read_bytes(), events.read_bytes(), backend.calls),
                                     (raw, logged, dispatched))
