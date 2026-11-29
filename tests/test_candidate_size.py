"""Design 2, 3.3: a candidate's size is measured on the change.diff bytes the runtime wrote.

It is published with stage=reviewing, copied into every review record of that candidate (an invalidated one
included), checked for shape at load and kept out of the prior reviews a role receives. The fixed sample's
counts are written out here, not recounted. Every model is simulated offline; no CLI is called.
"""
import copy
from pathlib import Path
import unittest
from unittest.mock import patch

from git_isolation import fixture_git
from harness import git
from harness.task_lifecycle import TaskLifecycle
from harness.util import HarnessError, read_json, write_json
from test_harness import ROOT, RepoCase
from test_runtime_changes import ScriptedBackend, finding

GREET = 'def greet(name):\n    return f"Hello, {name}!"\n'
# Tracked notes.txt: one line changed and one added whose content starts with "++"; untracked extra.txt has
# three lines; untracked blob.bin is binary. hello.py is committed as the fake worker writes it, so it adds nothing.
SAMPLE = {"notes.txt": b"alpha\nBETA\n++plus\n", "extra.txt": b"one\ntwo\nthree\n", "blob.bin": b"\x00\xff\x00binary\x01\x00"}
# Lines in text files only: +BETA, +++plus, +one, +two, +three; -beta. The binary file has no lines.
SAMPLE_SIZE = {"added_lines": 5, "deleted_lines": 1, "binary_files": 1}


def plan():
    value = read_json(ROOT / "examples" / "plan.json")
    value["tasks"][0]["allowed_paths"] = ["hello.py", *SAMPLE]
    return value


def write_sample(cwd, more=b""):
    for name, data in SAMPLE.items():
        (Path(cwd) / name).write_bytes(data + (more if name == "notes.txt" else b""))


def calls(backend, **match):
    return [call for call in backend.calls if all(call.get(k) == v for k, v in match.items())]


class CandidateSizeTests(RepoCase):
    def setUp(self):
        super().setUp()
        for name, data in (("hello.py", GREET.encode()), ("notes.txt", b"alpha\nbeta\n")):
            (self.repo / name).write_bytes(data)
        fixture_git(self.repo, "add", "--", "hello.py", "notes.txt")
        fixture_git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost",
                    "-c", "commit.gpgsign=false", "commit", "-m", "Track sample files")
        self.base = git.head(self.repo)

    def size(self, holder, **counts):
        """The expected size of a candidate: its diff file's length, the sample's counts and the task's base."""
        return {"diff_bytes": Path(holder["diff_artifact"]).stat().st_size, **SAMPLE_SIZE, **counts,
                "base_commit": self.base}

    def backend(self, reject=0):
        """Worker n writes the sample with n-1 extra lines in notes.txt; the first ``reject`` reviews reject."""
        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                number = len(calls(backend, role="worker"))
                write_sample(kwargs["cwd"], b"".join(b"gamma%d\n" % n for n in range(1, number)))
            elif kwargs["kind"] == "review" and len(calls(backend, kind="review")) <= reject:
                # hello.py is unchanged here: the claim is in the changed notes.txt.
                result.update(findings=[finding(basis={"kind": "candidate", "ref": "notes.txt", "quote": ""})])
        return ScriptedBackend(change)

    def interrupt_registration(self, backend, review):
        """Interrupt before the given task review's registration, after it returned."""
        original = TaskLifecycle._finish_review

        def interrupt(service, *args):
            if len(calls(backend, kind="review")) == review:
                raise KeyboardInterrupt()
            return original(service, *args)
        return patch.object(TaskLifecycle, "_finish_review", autospec=True, side_effect=interrupt)

    def test_each_reviewed_candidate_records_the_size_of_the_diff_written_for_it(self):
        backend = self.backend(reject=1)
        result = self.engine(backend).start("Implement greet", plan())
        self.assertEqual(result["status"], "completed")
        first, second = result["review_history"]["greet"]
        diff = Path(first["diff_artifact"]).read_bytes()
        # The sample is what the counts above describe: the "++" line sits in a hunk, the binary file is a patch.
        self.assertIn(b"\n+++plus\n", diff)
        self.assertIn(b"\nGIT binary patch\n", diff)
        self.assertIn(b"\n+++ b/extra.txt\n", diff)
        self.assertEqual(first["candidate_size"], self.size(first))
        self.assertEqual(second["candidate_size"], self.size(second, added_lines=6))
        self.assertGreater(second["candidate_size"]["diff_bytes"], first["candidate_size"]["diff_bytes"])
        for record in (first, second):
            self.assertEqual(read_json(Path(record["artifact"])), record)
        # No role receives the size through prior reviews: the second worker's and the second review's packets.
        later = [calls(backend, role="worker")[1], calls(backend, kind="review")[1]]
        for call in later:
            self.assertTrue(call["packet"]["prior_reviews"])
            self.assertFalse([item for item in call["packet"]["prior_reviews"] if "candidate_size" in item])

    def test_an_interruption_after_the_diff_is_written_measures_the_regenerated_diff(self):
        backend = self.backend()
        engine = self.engine(backend)
        # Between writing change.diff and publishing stage=reviewing.
        with patch("harness.task_lifecycle.validate_proposals", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", plan())
        saved = read_json(engine.directory / "state.json")
        pending = saved["pending_task"]
        self.assertEqual(pending["stage"], "verifying")
        self.assertNotIn("candidate_size", pending)
        written = Path(pending["verification"]).with_name("change.diff")
        self.assertTrue(written.is_file())
        result = self.engine(backend).resume(saved["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(calls(backend, role="worker")), 1)
        record, = result["review_history"]["greet"]
        self.assertEqual(Path(record["diff_artifact"]).parent.name, "retry-2")
        self.assertEqual(record["candidate_size"], self.size(record))
        self.assertNotIn(str(written), (engine.directory / "state.json").read_text(encoding="utf-8"))

    def test_an_invalidated_review_keeps_the_size_of_the_candidate_it_reviewed(self):
        backend = self.backend()
        engine = self.engine(backend)
        # The review returned and was not registered; the candidate then changes.
        with self.interrupt_registration(backend, 1), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", plan())
        measured = read_json(engine.directory / "state.json")["pending_task"]["candidate_size"]
        with (engine.worktree / "notes.txt").open("ab") as stream:
            stream.write(b"changed after the review\n")
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        kept, accepted = result["review_history"]["greet"]
        self.assertEqual(kept["status"], "invalidated")
        self.assertEqual(kept["candidate_size"], measured)
        self.assertEqual(measured, self.size(kept))
        self.assertEqual(accepted["candidate_size"], self.size(accepted, added_lines=6))

    def test_load_refuses_a_size_out_of_shape_or_place_and_changes_nothing(self):
        backend = self.backend(reject=1)
        engine = self.engine(backend)
        with self.interrupt_registration(backend, 2), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", plan())
        path = engine.directory / "state.json"
        saved = read_json(path)
        self.assertEqual(saved["pending_task"]["stage"], "reviewing")
        self.assertEqual(saved["pending_task"]["candidate_size"], self.size(saved["pending_task"], added_lines=6))
        self.engine(ScriptedBackend()).load_run(saved["id"])

        def record(change):
            return lambda run: change(run["review_history"]["greet"][0])

        def size(key, value):
            return record(lambda item: item["candidate_size"].update({key: value}))

        cases = {
            "record without its size": record(lambda item: item.pop("candidate_size")),
            "record size with another key": size("lines", 1),
            "record size missing a key": record(lambda item: item["candidate_size"].pop("binary_files")),
            "record size negative": size("added_lines", -1),
            "record size a boolean": size("binary_files", True),
            "record size a string": size("diff_bytes", "10"),
            "record base commit not a string": size("base_commit", None),
            "record size not an object": record(lambda item: item.update(candidate_size=[5, 1])),
            "record without a diff carrying a size": record(lambda item: item.update(diff_artifact=None)),
            "reviewing without its size": lambda run: run["pending_task"].pop("candidate_size"),
            "verifying with a size": lambda run: run["pending_task"].update(stage="verifying"),
        }
        for name, change in cases.items():
            with self.subTest(case=name):
                damaged = copy.deepcopy(saved)
                change(damaged)
                write_json(path, damaged)
                before = path.read_bytes()
                with self.assertRaises(HarnessError) as refused:
                    self.engine(ScriptedBackend()).load_run(saved["id"])
                self.assertEqual((refused.exception.stop["kind"], refused.exception.stop["reason"]),
                                 ("evidence", "load_integrity"))
                self.assertEqual(path.read_bytes(), before)


class DiffStatsTests(unittest.TestCase):
    def test_counts_hunk_lines_and_binary_files_but_not_headers(self):
        raw = (b"diff --git a/a.txt b/a.txt\nindex 1..2 100644\n--- a/a.txt\n+++ b/a.txt\n@@ -1,3 +1,3 @@\n"
               b" keep\n---gone\n+++came\n\\ No newline at end of file\n"
               b"diff --git a/b.bin b/b.bin\nnew file mode 100644\nindex 0..3\nGIT binary patch\nliteral 4\n"
               b"Lc${NkV_*z%0RRCP\n\nliteral 0\nHcmV?d00001\n\n"
               b"diff --git a/c.png b/c.png\nindex 4..5 100644\nBinary files a/c.png and b/c.png differ\n"
               b"diff --git a/d.txt b/d.txt\ndeleted file mode 100644\n--- a/d.txt\n+++ /dev/null\n@@ -1,2 +0,0 @@\n"
               b"-one\n-two\n")
        self.assertEqual(git.diff_stats(raw), {"diff_bytes": len(raw), "added_lines": 1, "deleted_lines": 3,
                                               "binary_files": 2})
        self.assertEqual(git.diff_stats(b""), {"diff_bytes": 0, "added_lines": 0, "deleted_lines": 0, "binary_files": 0})


if __name__ == "__main__":
    unittest.main()
