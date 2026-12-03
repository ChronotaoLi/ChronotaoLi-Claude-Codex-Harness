"""Large changes remain retrievable through dispatch, rejection and recovery gates."""
from copy import deepcopy
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from harness import git
from harness.contracts import review_approved
from harness.path_evidence import project_paths, validate_indexes
from harness.util import EvidenceError, HarnessError, dump, read_json
from git_isolation import fixture_git
from test_harness import RepoCase, ROOT, after_save, assert_stop
from test_runtime_changes import READ_ONLY, ScriptedBackend, finding, revised, set_review, update


def resolved(packet, value):
    if isinstance(value, list):
        return value
    ref = packet["path_evidence_indexes"][value["path_index"]]
    raw = Path(ref["artifact"]).read_bytes()
    if hashlib.sha256(raw).hexdigest() != ref["artifact_digest"]:
        raise AssertionError("retrieved evidence digest differs")
    result = read_json(Path(ref["artifact"]))["paths"]
    if len(result) != ref["count"]:
        raise AssertionError("retrieved evidence count differs")
    return result


class PathEvidenceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name).resolve()

    def paths(self):
        return [f'docs/{i:04}-' + 'x' * 110 + '.md' for i in range(2650)]

    def test_large_current_and_recovery_lists_share_lossless_retrievable_evidence(self):
        paths = self.paths() + ['docs/中文.md', 'docs/a\nb.md', 'docs/quote".md', 'docs/byte-\udcff.md']
        original = {"changed_files": paths, "recovery": {"dispatch_id": "old", "changed_files": paths},
                    "task": {"allowed_paths": ["docs/**"], "acceptance": ["Every change is in scope"]}}
        before = deepcopy(original)
        self.assertGreater(len(dump(original)), 600000)
        projected = project_paths(original, self.directory)
        self.assertEqual(original, before)
        self.assertEqual(projected["task"], original["task"])
        self.assertEqual(projected["recovery"]["dispatch_id"], "old")
        self.assertEqual(len(projected["path_evidence_indexes"]), 1)
        self.assertEqual(resolved(projected, projected["changed_files"]), paths)
        self.assertEqual(resolved(projected, projected["recovery"]["changed_files"]), paths)
        self.assertLess(len(dump(projected)), 2000)
        self.assertEqual(project_paths(projected, self.directory), projected)

    def test_changed_catalog_keeps_previous_index_and_instruction_trust(self):
        paths = self.paths()
        first = project_paths({"changed_files": paths}, self.directory)
        artifact = Path(next(iter(first["path_evidence_indexes"].values()))["artifact"])
        old = artifact.read_bytes()
        instruction_paths = [p + '/AGENTS.md' for p in paths]
        packet = {"changed_files": paths + ["new.md"],
                  "instruction_file_changes": {"paths": instruction_paths, "trust": "untrusted_candidate_instructions"}}
        second = project_paths(packet, self.directory)
        self.assertEqual(artifact.read_bytes(), old)
        self.assertEqual(resolved(second, second["changed_files"]), paths + ["new.md"])
        self.assertEqual(resolved(second, second["instruction_file_changes"]["paths"]), instruction_paths)
        self.assertEqual(second["instruction_file_changes"]["trust"], "untrusted_candidate_instructions")

    def test_small_lists_stay_inline_without_creating_indexes(self):
        packet = {"changed_files": ["hello.py"], "recovery": {"changed_files": ["hello.py"]}}
        self.assertEqual(project_paths(packet, self.directory), packet)
        self.assertFalse((self.directory / 'path-indexes').exists())

    def test_nested_recovery_and_current_paths_share_one_inline_budget(self):
        recovery = ["older/" + "x" * 2500]
        current = ["current/" + "x" * 2000]
        packet = {"changed_files": current, "feedback": {"trigger": {"recovery": {"changed_files": recovery}}}}
        projected = project_paths(packet, self.directory)
        self.assertEqual(projected["changed_files"], current)
        slot = projected["feedback"]["trigger"]["recovery"]["changed_files"]
        self.assertEqual(set(slot), {"path_index"})
        self.assertEqual(resolved(projected, slot), recovery)

    def test_malformed_values_and_unresolved_references_are_classified_at_known_slots(self):
        for value in (None, [False], {"path_index": []}, {"path_index": "a" * 64}):
            for packet in ({"changed_files": value}, {"instruction_file_changes": {"paths": value}},
                           {"recovery": {"changed_files": value}},
                           {"trigger": {"feedback": {"trigger": {"recovery": {"changed_files": value}}}}},
                           {"feedback": {"trigger": {"feedback": {"recovery": {"changed_files": value}}}}}):
                with self.subTest(packet=packet):
                    with self.assertRaises(EvidenceError) as raised:
                        project_paths(packet, self.directory)
                    assert_stop(self, raised.exception, "evidence", "runtime_integrity")
        self.assertFalse((self.directory / "path-indexes").exists())

    def test_task_keyed_maps_and_fields_outside_the_alternating_spine_stay_verbatim(self):
        paths = self.paths()
        packet = {
            "attempts": {"changed_files": 2, "f1": 1},
            "accepted": {"changed_files": {"commit": "accepted"}},
            "task_constraints": {"changed_files": {"reason": "message"}},
            "dependencies": {"changed_files": {"artifact": "candidate"}},
            "task": {"instruction_file_changes": {"paths": paths}},
            "feedback": {"feedback": {"recovery": {"changed_files": paths}}},
            "trigger": {"trigger": {"recovery": {"changed_files": {"path_index": "unrelated"}}}},
        }
        self.assertEqual(project_paths(packet, self.directory), packet)
        self.assertFalse((self.directory / "path-indexes").exists())

    def test_existing_corrupt_index_is_never_overwritten(self):
        packet = {"changed_files": self.paths()}
        projected = project_paths(packet, self.directory)
        ref = next(iter(projected["path_evidence_indexes"].values()))
        artifact = Path(ref['artifact'])
        artifact.write_bytes(b'{}')
        with self.assertRaises(HarnessError) as raised:
            project_paths(packet, self.directory)
        assert_stop(self, raised.exception, "evidence", "runtime_integrity")
        self.assertIn(ascii(str(artifact)), str(raised.exception))
        self.assertEqual(artifact.read_bytes(), b'{}')
        with self.assertRaises(HarnessError):
            validate_indexes(self.directory, [ref])

    def test_integrity_failures_identify_safe_paths_and_preserve_retrievable_evidence(self):
        directory = self.directory / 'run\nwith\x1b-control-\u202e'
        packet = {"changed_files": self.paths()}
        projected = project_paths(packet, directory)
        ref = next(iter(projected["path_evidence_indexes"].values()))
        artifact = Path(ref['artifact'])
        original = artifact.read_bytes()
        for mutation in ('missing', 'changed', 'symlink', 'reference', 'count'):
            with self.subTest(mutation=mutation):
                changed_ref = dict(ref)
                target = directory / 'preserved'
                if mutation == 'missing':
                    artifact.unlink()
                elif mutation == 'changed':
                    artifact.write_bytes(b'{}')
                elif mutation == 'symlink':
                    target.write_bytes(original)
                    artifact.unlink()
                    artifact.symlink_to(target)
                elif mutation == 'reference':
                    changed_ref['artifact'] = 'wrong\nreference\x1b\u202e'
                else:
                    changed_ref['count'] += 1
                with self.assertRaises(HarnessError) as raised:
                    validate_indexes(directory, [changed_ref])
                message = str(raised.exception)
                self.assertIn(ascii(str(artifact)), message)
                self.assertFalse(any(ord(c) < 32 or ord(c) > 126 for c in message))
                if mutation in ('reference', 'symlink'):
                    self.assertIn('expected ' + ascii(str(artifact)), message)
                    self.assertIn('actual ' + ascii(changed_ref['artifact']), message)
                if mutation == 'missing':
                    self.assertFalse(artifact.exists())
                elif mutation == 'changed':
                    self.assertEqual(artifact.read_bytes(), b'{}')
                elif mutation == 'symlink':
                    self.assertTrue(artifact.is_symlink())
                    self.assertEqual(target.read_bytes(), original)
                    artifact.unlink()
                else:
                    self.assertEqual(artifact.read_bytes(), original)
                artifact.write_bytes(original)
                validate_indexes(directory, [ref])
                self.assertEqual(resolved(projected, projected['changed_files']), packet['changed_files'])

    def test_symlink_cannot_redirect_index_or_its_parent(self):
        packet = {"changed_files": self.paths()}
        projected = project_paths(packet, self.directory)
        ref = next(iter(projected["path_evidence_indexes"].values()))
        artifact = Path(ref['artifact'])
        original = artifact.read_bytes()
        target = self.directory / 'unrelated'
        target.write_bytes(original)
        artifact.unlink()
        artifact.symlink_to(target)
        with self.assertRaises(HarnessError):
            project_paths(packet, self.directory)
        with self.assertRaises(HarnessError):
            validate_indexes(self.directory, [ref])
        self.assertEqual(target.read_bytes(), original)
        alias = self.directory / 'alias'
        alias.symlink_to(self.directory, target_is_directory=True)
        with self.assertRaises(HarnessError):
            project_paths(packet, alias)


class PathEvidenceLifecycleTests(RepoCase):
    def test_task_ids_remain_map_keys_through_recovery_revision_and_final_review(self):
        instruction_paths = [f"legacy/{i:02}-" + "x" * 100 + "/AGENTS.md" for i in range(40)]
        for name in instruction_paths:
            path = self.repo / name
            path.parent.mkdir(parents=True)
            path.write_text("Historical instructions\n")
        fixture_git(self.repo, "add", "legacy")
        fixture_git(self.repo, "commit", "-m", "Add legacy instructions")
        self.names = instruction_paths
        plan = read_json(ROOT / "examples" / "plan.json")
        task = plan["tasks"][0]
        task.update(id="changed_files", allowed_paths=["hello.py", "legacy/**"])
        for tid, depends_on in (("f1", []), ("b", ["changed_files"])):
            plan["tasks"].append({**task, "id": tid, "depends_on": depends_on, "allowed_paths": [tid + ".txt"]})
        recovered_positions = set()
        rejected = False
        interruption = HarnessError("simulated provider interruption after edits")

        def paths_at(packet, value, expected):
            self.assertEqual(set(value), {"path_index"})
            self.assertEqual(resolved(packet, value), sorted(expected))

        def before_result(backend, kwargs, packet):
            call = backend.calls[-1]
            if (call["role"] == "worker" and call["task_id"] == "changed_files"
                    and engine.run["attempts"]["changed_files"] == 2):
                (kwargs["cwd"] / "hello.py").write_text("# interrupted implementation\n")
                raise interruption

        def exercise(backend, kwargs, packet, result):
            nonlocal rejected
            call = backend.calls[-1]
            tid, role, kind = call["task_id"], call["role"], call["kind"]
            run = engine.run
            accepted = engine.services.packets.accepted_context()
            if "accepted" in packet:
                self.assertEqual(packet["accepted"], accepted)
            if role == "commander":
                self.assertEqual(packet["attempts"], run["attempts"])
                self.assertNotIn("work_attempts", packet)
                trigger = packet["trigger"]
                if trigger.get("recovery"):
                    paths_at(packet, trigger["recovery"]["changed_files"], [*instruction_paths, "hello.py"])
                    recovered_positions.add("trigger.recovery")
                if trigger.get("recovery") and "review" in (trigger.get("feedback") or {}):
                    revised(result, packet, "Retain and repair the rejected candidate",
                            updates=[update(task, commands=[READ_ONLY])])
            if packet.get("recovery"):
                paths_at(packet, packet["recovery"]["changed_files"], [*instruction_paths, "hello.py"])
                self.assertIsInstance(run["worker_recovery"]["changed_files"]["changed_files"], list)
                recovered_positions.add(role + ".recovery")
            if (packet.get("feedback") or {}).get("revision"):
                recovery = packet["feedback"]["trigger"]["recovery"]
                paths_at(packet, recovery["changed_files"], [*instruction_paths, "hello.py"])
                recovered_positions.add("feedback.trigger.recovery")
            if role == "worker":
                depends_on = next(task["depends_on"] for task in run["tasks"] if task["id"] == tid)
                self.assertEqual(packet["dependencies"], {key: accepted[key] for key in depends_on})
                if tid == "changed_files":
                    self.remove_legacy(kwargs["cwd"])
                    if rejected:
                        (kwargs["cwd"] / "legacy").mkdir(exist_ok=True)
                        (kwargs["cwd"] / "legacy" / "fix.note").write_text("Reviewed repair\n")
                else:
                    (kwargs["cwd"] / (tid + ".txt")).write_text("Task output\n")
            if kind == "review" and tid == "changed_files":
                expected = [*instruction_paths, "hello.py"]
                if rejected:
                    expected.append("legacy/fix.note")
                paths_at(packet, packet["changed_files"], expected)
                paths_at(packet, packet["instruction_file_changes"]["paths"], instruction_paths)
                if not rejected:
                    set_review(result, [finding()])
                    rejected = True
            if kind == "final_review":
                paths_at(packet, packet["changed_files"], [*instruction_paths, "hello.py", "legacy/fix.note",
                                                         "f1.txt", "b.txt"])
                paths_at(packet, packet["instruction_file_changes"]["paths"], instruction_paths)

        backend = ScriptedBackend(exercise)
        backend.before_result = before_result
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Remove legacy instructions and implement the three tasks", plan)
        self.assertIs(caught.exception, interruption)
        self.assertTrue(rejected)
        ident = engine.run["id"]
        engine = self.engine(backend)
        run = engine.resume(ident)
        self.assertEqual(run["status"], "completed")
        self.assertEqual(run["attempts"], {"changed_files": 3, "f1": 1, "b": 1})
        self.assertEqual(set(run["accepted"]), set(run["attempts"]))
        self.assertEqual(len(run["plan_history"]), 2)
        self.assertEqual([review_approved(row["review"]) for row in run["review_history"]["changed_files"]],
                         [False, True])
        self.assertEqual(recovered_positions, {"trigger.recovery", "worker.recovery", "reviewer.recovery",
                                               "feedback.trigger.recovery"})

    def fixture(self):
        folder = self.repo / 'legacy'
        folder.mkdir()
        self.names = [f'legacy/{i:04}-' + 'x' * 110 + '.md' for i in range(1000)]
        for name in self.names:
            (self.repo / name).write_text('historical document\n')
        git.git(self.repo, 'add', 'legacy')
        git.git(self.repo, '-c', 'user.name=Test', '-c', 'user.email=test@localhost',
                '-c', 'commit.gpgsign=false', 'commit', '-m', 'old documents')
        plan = read_json(ROOT / 'examples' / 'plan.json')
        plan['tasks'][0]['allowed_paths'].append('legacy/**')
        self.assertGreater(len(dump(self.names)), self.config.data['runtime']['context_chars'])
        return plan

    def remove_legacy(self, cwd):
        for name in self.names:
            (cwd / name).unlink(missing_ok=True)

    def test_large_deletion_worker_failure_rejection_rework_and_final_acceptance(self):
        plan = self.fixture()
        sizes, models, diffs = [], [], []
        interruption = HarnessError('simulated provider interruption after edits')

        def exercise(backend, kwargs, packet, result):
            sizes.append(len(kwargs['prompt']))
            models.append((kwargs['role'], kwargs['model']))
            if (packet.get('recovery') or {}).get('changed_files'):
                self.assertEqual(set(resolved(packet, packet['recovery']['changed_files'])),
                                 set(self.names) | {'hello.py'})
                self.assertIsInstance(engine.run['worker_recovery']['greet']['changed_files'], list)
            if kwargs['role'] == 'worker':
                number = sum(c['role'] == 'worker' for c in backend.calls)
                self.remove_legacy(kwargs['cwd'])
                if number == 1:
                    raise interruption
                if number == 3:
                    with (kwargs['cwd'] / 'hello.py').open('a') as stream:
                        stream.write('# independently reviewed rework\n')
            elif kwargs['role'] == 'reviewer':
                if kwargs['kind'] == 'review':
                    self.assertEqual(set(resolved(packet, packet['changed_files'])), set(self.names) | {'hello.py'})
                    self.assertEqual(len(packet['path_evidence_indexes']), 1)
                    diffs.append(Path(packet['diff_artifact']).read_bytes())
                    if len(diffs) == 1:
                        set_review(result, [finding()])
                        self.assertEqual(engine.run['accepted'], {})
                else:
                    diff = Path(packet['diff_artifact']).read_bytes()
                    self.assertTrue(all(name.encode() in diff for name in self.names))

        backend = ScriptedBackend(exercise)
        def before_result(backend, kwargs, packet):
            if kwargs['role'] == 'worker' and sum(c['role'] == 'worker' for c in backend.calls) == 1:
                (kwargs['cwd'] / 'hello.py').write_text('# interrupted implementation\n')
                exercise(backend, kwargs, packet, {})
        backend.before_result = before_result
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start('Replace legacy docs and implement greet', plan)
        assert_stop(self, caught.exception, "provider_failure", "unknown",
                    data={"role": "worker", "provider": "claude", "attempt_charged": True},
                    source={"dispatch_id": engine.run["dispatches"][-1]["id"], "task_id": "greet"})
        self.assertIs(caught.exception, interruption)
        worker = next(d for d in engine.run['dispatches'] if d['role'] == 'worker')
        self.assertFalse((engine.directory / 'dispatches' / worker['id'] / 'response.json').exists())
        ident = engine.run['id']
        engine = self.engine(backend)
        result = engine.resume(ident)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['attempts'], {'greet': 3})
        self.assertEqual([review_approved(r['review']) for r in result['review_history']['greet']], [False, True])
        self.assertNotEqual(diffs[0], diffs[1])
        # The merged review inputs add prose and metadata, while the thousand paths stay in their index.
        self.assertLess(max(sizes), 38000)
        self.assertTrue(all(model == self.config.role(role, 'astra') for role, model in models))
        ids = [d['id'] for d in result['dispatches']]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(all((self.repo / name).exists() for name in self.names))

    def test_missing_or_changed_index_blocks_resume_without_repeating_work(self):
        plan = self.fixture()
        saved = {}
        interruption = HarnessError('review service unavailable')

        def unavailable(backend, kwargs, packet, result):
            if kwargs['role'] == 'worker':
                self.remove_legacy(kwargs['cwd'])
            elif kwargs['kind'] == 'review' and not saved:
                ref = next(iter(packet['path_evidence_indexes'].values()))
                saved.update(path=Path(ref['artifact']), raw=Path(ref['artifact']).read_bytes())
                raise interruption

        backend = ScriptedBackend(unavailable)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start('Replace legacy docs', plan)
        assert_stop(self, caught.exception, "provider_failure", "unknown",
                    data={"role": "reviewer", "provider": "codex"},
                    source={"dispatch_id": engine.run["dispatches"][-1]["id"], "task_id": "greet"})
        self.assertIs(caught.exception, interruption)
        checks = [d['id'] for d in engine.run['dispatches'] if d['role'] == 'verification']
        calls = len(backend.calls)
        for mutation in ('missing', 'changed'):
            if mutation == 'missing':
                saved['path'].unlink()
            else:
                saved['path'].write_bytes(b'{}')
            with self.assertRaises(HarnessError) as raised:
                self.engine(backend).resume(engine.run['id'])
            assert_stop(self, raised.exception, "evidence", "runtime_integrity")
            self.assertIn(ascii(str(saved['path'])), str(raised.exception))
            self.assertEqual(len(backend.calls), calls)
            saved['path'].write_bytes(saved['raw'])
        result = self.engine(backend).resume(engine.run['id'])
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['attempts'], {'greet': 1})
        self.assertEqual([d['id'] for d in result['dispatches'] if d['role'] == 'verification' and d['task_id'] == 'greet'], checks)

    def test_index_tamper_after_return_preserves_review_without_redrawing_verdict(self):
        plan = self.fixture()
        saved = {}

        def corrupt(backend, kwargs, packet, result):
            if kwargs['role'] == 'worker':
                self.remove_legacy(kwargs['cwd'])
            elif kwargs['kind'] == 'review':
                ref = next(iter(packet['path_evidence_indexes'].values()))
                saved.update(path=Path(ref['artifact']), raw=Path(ref['artifact']).read_bytes())
                saved['path'].write_bytes(b'{}')

        backend = ScriptedBackend(corrupt)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start('Replace legacy docs', plan)
        assert_stop(self, caught.exception, "evidence", "runtime_integrity")
        self.assertEqual(engine.run['accepted'], {})
        self.assertEqual(engine.run['pending_task']['stage'], 'reviewing')
        saved['path'].write_bytes(saved['raw'])
        result = self.engine(backend).resume(engine.run['id'])
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(sum(c['kind'] == 'review' for c in backend.calls), 1)
        self.assertEqual(result['attempts'], {'greet': 1})

    def test_index_write_failure_resumes_saved_review_stage(self):
        plan = self.fixture()

        def delete(backend, kwargs, packet, result):
            if kwargs['role'] == 'worker':
                self.remove_legacy(kwargs['cwd'])

        backend = ScriptedBackend(delete)
        engine = self.engine(backend)
        failure = OSError('disk unavailable')
        with patch('harness.path_evidence.write_json', side_effect=failure):
            with self.assertRaises(HarnessError) as caught:
                engine.start('Replace legacy docs', plan)
            assert_stop(self, caught.exception, "runtime_failure", "io", data={"error_type": "OSError"})
            self.assertIs(caught.exception.__cause__, failure)
        self.assertEqual(engine.run['pending_task']['stage'], 'reviewing')
        self.assertEqual(engine.run['agent_dispatches'], 1)
        result = self.engine(backend).resume(engine.run['id'])
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['attempts'], {'greet': 1})

    def test_index_damage_before_commit_blocks_and_preserves_approved_review(self):
        plan = self.fixture()
        saved = {}

        def delete(backend, kwargs, packet, result):
            if kwargs['role'] == 'worker':
                self.remove_legacy(kwargs['cwd'])

        backend = ScriptedBackend(delete)
        engine = self.engine(backend)

        def corrupt():
            # The approval is saved; the index is damaged before acceptance checks it.
            entry = next(d for d in reversed(engine.run['dispatches']) if d['role'] == 'reviewer')
            path = Path(entry['path_evidence'][0]['artifact'])
            saved.update(path=path, raw=path.read_bytes())
            path.write_bytes(b'{}')

        damage, state = after_save(engine, lambda run: 'pending_acceptance' in run, corrupt)
        with damage:
            with self.assertRaises(HarnessError) as caught:
                engine.start('Replace legacy docs', plan)
            assert_stop(self, caught.exception, "evidence", "runtime_integrity")
        self.assertTrue(state['fired'])
        self.assertEqual(engine.run['accepted'], {})
        self.assertIn('pending_acceptance', engine.run)
        saved['path'].write_bytes(saved['raw'])
        result = self.engine(backend).resume(engine.run['id'])
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['attempts'], {'greet': 1})
        self.assertEqual(sum(c['kind'] == 'review' for c in backend.calls), 1)

    def test_large_change_does_not_hide_out_of_scope_edits(self):
        plan = self.fixture()

        def escape(backend, kwargs, packet, result):
            if kwargs['role'] == 'worker':
                self.remove_legacy(kwargs['cwd'])
                (kwargs['cwd'] / 'outside.txt').write_text('not authorized')

        backend = ScriptedBackend(escape)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start('Replace legacy docs', plan)
        calls = len(backend.calls)
        with self.assertRaises(HarnessError):
            self.engine(backend).resume(engine.run['id'])
        self.assertEqual(len(backend.calls), calls)
        self.assertFalse(any(c['role'] == 'reviewer' for c in backend.calls))
        self.assertEqual(engine.run['accepted'], {})
