"""Run creation, verification gates and real broker subprocesses, with simulated roles."""
import hashlib
import os
from unittest.mock import patch

from harness import git
from harness.command_server import Broker, command_id, create_manifest
from harness.util import HarnessError, read_json, write_json
from git_isolation import fixture_git
from test_harness import ROOT, RepoCase, assert_stop
from test_runtime_changes import ScriptedBackend


SCRIPT = {"cwd": ".", "argv": ["/bin/sh", "scripts/check-whitespace.sh"]}
SHELL = {"cwd": ".", "argv": ["/bin/sh", "-c",
         'printf "%s\\n" "${HARNESS_RUN_BASE:?}"; exec git diff --check "$HARNESS_RUN_BASE"']}
SCRIPT_TEXT = """set -eu
printf '%s\\n' "${HARNESS_RUN_BASE:?}"
printf '%s\\n' "${HARNESS_TEST_SENTINEL:?}"
exec git diff --check "$HARNESS_RUN_BASE"
"""


class RunBaseEnvironmentTests(RepoCase):
    def setup_commands(self, *, fresh):
        (self.repo / "scripts").mkdir()
        (self.repo / "scripts" / "check-whitespace.sh").write_text(SCRIPT_TEXT)
        # Git diff --check includes tracked changes. Start with a tracked stub.
        (self.repo / "hello.py").write_text("def greet(name):\n    raise NotImplementedError\n")
        fixture_git(self.repo, "add", ".")
        fixture_git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost",
                    "commit", "-m", "Add check script and greeting stub")
        self.config.data["verification"].update(
            commands=[SCRIPT, SHELL], fresh_checkout=fresh, setup_commands=[SCRIPT] if fresh else [])

    def assert_checks(self, results, base, codes):
        self.assertEqual(len(results), len(codes))
        for row, code in zip(results, codes):
            if code == 0:
                self.assertEqual(row["exit_code"], 0)
            else:
                self.assertNotEqual(row["exit_code"], 0)
                self.assertIn("trailing whitespace", row["stdout"])
            self.assertEqual(row["stdout"].splitlines()[0], base)
            if row["command"] == SCRIPT:
                self.assertEqual(row["stdout"].splitlines()[1], "inherited")

    def exercise_run(self, *, fresh, reject_first):
        self.setup_commands(fresh=fresh)
        plan = read_json(ROOT / "examples" / "plan.json")
        plan["tasks"].append({
            **plan["tasks"][0], "id": "followup", "title": "Annotate the greeting",
            "description": "Document the greeting in hello.py.", "depends_on": ["greet"],
            "acceptance": ["The greeting has an explanatory comment."],
            "self_checks": [SCRIPT],
        })
        base = git.head(self.repo)
        broker_results = []

        def worker(backend, kwargs, packet, result):
            if kwargs["role"] != "worker":
                return
            task = packet["task"]["id"]
            candidate = kwargs["cwd"] / "hello.py"
            bad = reject_first and not broker_results
            if bad:
                with candidate.open("a") as stream:
                    stream.write("# Trailing whitespace  \n")
            if task == "followup":
                self.assertNotEqual(packet["base_commit"], base)
                with candidate.open("a") as stream:
                    stream.write("# greet returns the public greeting.\n")
            ledger = engine.directory / "state.json"
            metadata = create_manifest(self.config, kwargs["cwd"], kwargs["job"], ledger)
            broker = Broker(metadata["artifact"], metadata["artifact_digest"])
            self.assertEqual(broker.manifest["run_base"], base)
            command = {"command_id": command_id(SCRIPT)}
            check = broker.run_command(command)
            self.assert_checks([check], base, [1 if bad else 0])
            broker_results.append(task)
            if task == "followup":
                calls = kwargs["job"] / "commands"
                (record,) = calls.iterdir()
                receipt = (record / "receipt.json").read_bytes()
                candidate_bytes = candidate.read_bytes()
                raw = ledger.read_bytes()
                state = read_json(ledger)
                self.assertNotEqual(state["expected_head"], base)
                write_json(ledger, {**state, "base_commit": state["expected_head"]})
                try:
                    with self.assertRaises(HarnessError):
                        broker.run_command(command)
                finally:
                    ledger.write_bytes(raw)
                self.assertIn(command_id(SCRIPT), {row["command_id"] for row in broker.list_commands()})
                self.assertEqual(list(calls.iterdir()), [record])

                raw = broker.path.read_bytes()
                changed = raw + b"\n"
                broker.path.write_bytes(changed)
                try:
                    authenticated = Broker(broker.path, hashlib.sha256(changed).hexdigest())
                    self.assertEqual(authenticated.manifest, broker.manifest)
                    with self.assertRaises(HarnessError):
                        broker.run_command(command)
                finally:
                    broker.path.write_bytes(raw)
                self.assertEqual(list(calls.iterdir()), [record])
                self.assertEqual((record / "receipt.json").read_bytes(), receipt)
                self.assertEqual(candidate.read_bytes(), candidate_bytes)

        engine = self.engine(ScriptedBackend(worker))
        with patch.dict(os.environ, HARNESS_RUN_BASE="stale", HARNESS_TEST_SENTINEL="inherited"):
            run = engine.start("Implement and document the greeting", plan)
            self.assertEqual(os.environ["HARNESS_RUN_BASE"], "stale")
        self.assertEqual(run["status"], "completed")
        self.assertEqual(engine.run["base_commit"], base)
        self.assertEqual(broker_results, ["greet"] * (2 if reject_first else 1) + ["followup"])

        verification = engine.directory / "verification"
        for task in ("greet", "followup"):
            checks = sorted((verification / "tasks" / task).rglob("results.json"))
            expected = [[1, 1], [0, 0]] if task == "greet" and reject_first else [[0, 0]]
            self.assertEqual(len(checks), len(expected))
            for path, codes in zip(checks, expected):
                self.assert_checks(read_json(path), base, codes)
        (final,) = (verification / "final").glob("*/verification-*/results.json")
        checks = read_json(final)
        self.assert_checks(checks, base, [0, 0])
        if fresh:
            self.assertNotEqual(checks[0]["worktree"], str(engine.worktree))
            self.assert_checks(read_json(final.parent / "setup" / "results.json"), base, [0])

    def test_run_worktree_keeps_starting_commit_across_acceptance_and_rework(self):
        self.exercise_run(fresh=False, reject_first=True)

    def test_detached_setup_and_final_verification_resolve_the_starting_commit(self):
        self.exercise_run(fresh=True, reject_first=False)

    def test_bound_manifest_creation_refuses_missing_or_non_string_base(self):
        self.setup_commands(fresh=False)

        def worker(backend, kwargs, packet, result):
            if kwargs["role"] != "worker":
                return
            ledger = engine.directory / "state.json"
            raw = ledger.read_bytes()
            job = kwargs["job"]
            before = set(job.iterdir())
            state = read_json(ledger)
            base = state["base_commit"]
            del state["base_commit"]
            try:
                for invalid in (state, {**state, "base_commit": 123}):
                    write_json(ledger, invalid)
                    with self.assertRaises(HarnessError) as raised:
                        create_manifest(self.config, kwargs["cwd"], job, ledger)
                    assert_stop(self, raised.exception, "evidence", "runtime_integrity",
                                source={"artifact": str(ledger), "dispatch_id": job.name})
                    self.assertEqual(set(job.iterdir()), before)
            finally:
                ledger.write_bytes(raw)
            metadata = create_manifest(self.config, kwargs["cwd"], job, ledger)
            self.assertEqual(Broker(metadata["artifact"], metadata["artifact_digest"]).manifest["run_base"], base)

        engine = self.engine(ScriptedBackend(worker))
        with patch.dict(os.environ, HARNESS_TEST_SENTINEL="inherited"):
            run = engine.start("Implement the greeting", read_json(ROOT / "examples" / "plan.json"))
        self.assertEqual(run["status"], "completed")

    def test_unbound_broker_removes_inherited_run_base(self):
        self.setup_commands(fresh=False)
        job = self.outside.resolve() / "unbound-worker"
        metadata = create_manifest(self.config, self.repo, job)
        broker = Broker(metadata["artifact"], metadata["artifact_digest"])
        self.assertIsNone(broker.manifest["run_base"])
        with patch.dict(os.environ, HARNESS_RUN_BASE=git.head(self.repo), HARNESS_TEST_SENTINEL="inherited"):
            check = broker.run_command({"command_id": command_id(SCRIPT)})
        self.assertNotEqual(check["exit_code"], 0)
        self.assertIn("HARNESS_RUN_BASE", check["stderr"])
        self.assertEqual(check["stdout"], "")

    def test_unbound_broker_rejects_old_version_or_injected_run_base_even_with_matching_digest(self):
        job = self.outside.resolve() / "unbound-worker"
        metadata = create_manifest(self.config, self.repo, job)
        path = job / "commands.json"
        manifest = Broker(path, metadata["artifact_digest"]).manifest
        before = set(job.iterdir())
        for key, value in (("version", manifest["version"] - 1), ("run_base", git.head(self.repo))):
            with self.subTest(field=key):
                write_json(path, {**manifest, key: value})
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                with self.assertRaises(HarnessError):
                    Broker(metadata["artifact"], digest)
                self.assertEqual(set(job.iterdir()), before)
                self.assertEqual(list((job / "commands").iterdir()), [])
