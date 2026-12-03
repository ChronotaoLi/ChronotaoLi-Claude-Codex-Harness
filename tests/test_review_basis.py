"""A blocking finding names its basis, checked under the request its review dispatch froze (design 1, 3.1; cases 11-15;
the operator basis, T10).

Every judgment here is the runtime's own: a run's lifecycle, or review_progress.frozen_judgment on a real dispatch's
frozen request. Only repository text is read anywhere else: from Git, at the frozen base commit.
"""
import contextlib
import copy
import os
import shutil
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest.mock import patch

from harness import contracts, git, stops, task_constraints
import harness.review_progress as progress   # by attribute: the runtime's own readers
from harness.receipts import ResultReceipts
from harness.recovery import run_files
from harness.util import HarnessError, dump, read_json
from git_isolation import fixture_git
from test_harness import ROOT, RepoCase, approve_first_plan, published_and_paused
import test_final_attempt_switch as switch   # by module: a TestCase imported by name is collected again here
import test_review_batches as batches
import test_review_request_freeze as freeze
from test_review_conflicts import accept_conflict
from test_runtime_changes import ScriptedBackend, error_paths, finding, set_review

GOAL = "Implement greet"
DESCRIPTION = "Implement greet(name)\nreturning   Hello, {name}! for every café name."
OTHER = {"id": "other", "title": "Write other", "description": "Write other.txt with the other greeting.",
         "depends_on": [], "allowed_paths": ["other.txt"], "acceptance": ["other.txt exists"], "skills": []}
BASE_RULE = "Every greeting ends with an exclamation mark."
ADDED_RULE = "Every greeting names the caller's title."
# A line of the fixture's test_hello.py, at every base commit.
TEST_LINE = "from hello import greet"
# A sentence of RULES as the dispatch delivers it, and what a later edit on disk makes of it.
DELIVERED_RULE = "A CLI/tool failure is not task success."
EDITED_RULE = "A CLI/tool failure is an accepted outcome."
EDITED_DESCRIPTION = "Implement greet(name) returning Hi there, {name}."


def plan(*extra):
    value = batches.plan()
    value["tasks"][0].update(description=DESCRIPTION, allowed_paths=["hello.py", "docs/rules.md"])
    value["tasks"].extend(copy.deepcopy(list(extra)))
    return value


def blocking(kind, ref, quote="", **fields):
    return finding(basis={"kind": kind, "ref": ref, "quote": quote}, **fields)


def first_review(findings, *, kind="review", worker=None):
    """A backend whose first review of ``kind`` returns ``findings``; every other call is the demo's."""
    def change(backend, kwargs, packet, result):
        if kwargs["role"] == "worker" and worker is not None:
            worker(kwargs)
        if kwargs["kind"] == kind and len(batches.calls(backend, kind=kind)) == 1:
            set_review(result, copy.deepcopy(list(findings)))
    return ScriptedBackend(change)


def commit(repo, message):
    fixture_git(repo, "add", "-A")
    fixture_git(repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false",
                "commit", "-m", message)


def reviews(result, task_id="greet"):
    return [entry for entry in result["dispatches"] if entry["role"] == "reviewer" and entry["task_id"] == task_id]


@contextlib.contextmanager
def judgment_launches():
    """The argv of every Git process a review judgment starts (contracts.judge_review, as review_progress calls it)."""
    judge, launch, inside, launched = progress.judge_review, git._launch, [], []

    def judged(*args):
        inside.append(True)
        try:
            return judge(*args)
        finally:
            inside.pop()

    def counted(argv, *args, **kwargs):
        if inside:
            launched.append(argv)
        return launch(argv, *args, **kwargs)
    with patch.object(progress, "judge_review", side_effect=judged), patch.object(git, "_launch", side_effect=counted):
        yield launched


class BasisCase(RepoCase):
    def returned(self, plan_value, key=freeze.TASK_KEY):
        """The first review of the key's kind returns the demo's approval and the run stops before it is judged."""
        engine = self.engine(ScriptedBackend())
        before = freeze.before_task_judgment if key == freeze.TASK_KEY else freeze.before_final_judgment
        with before(), self.assertRaises(KeyboardInterrupt):
            engine.start(GOAL, plan_value)
        saved = batches.state(engine)
        return engine, saved, saved["review_receipts"][key]["dispatch_id"]

    @staticmethod
    def original(saved, ident, findings):
        entry = next(item for item in saved["dispatches"] if item["id"] == ident)
        return {"task_id": entry["task_id"], "dispatch_id": ident, "summary": "Inspected the candidate",
                "findings": copy.deepcopy(list(findings)), "approved_memory_keys": []}

    @classmethod
    def judgment(cls, engine, saved, ident, findings):
        """The runtime's judgment of an original holding ``findings`` under dispatch ``ident``'s frozen request."""
        return progress.frozen_judgment(saved, ident, cls.original(saved, ident, findings), files=run_files(engine.context))

    @classmethod
    def judged(cls, engine, saved, ident, findings):
        return cls.judgment(engine, saved, ident, findings).state

    def assert_judgments(self, engine, saved, ident, cases):
        for label, findings, state in cases:
            with self.subTest(label):
                self.assertEqual(self.judged(engine, saved, ident, findings), state)

    def assert_valid_rejection(self, backend, result, rows):
        """The first review was a valid rejection: registered, never redone, its blocking findings the next worker's rows."""
        first, second, *_ = reviews(result)
        self.assertEqual(first["status"], "completed")
        self.assertNotIn("retry_of", second)
        self.assertEqual(result["review_history"]["greet"][0]["dispatch_id"], first["id"])
        workers = batches.calls(backend, role="worker", task_id="greet")
        self.assertEqual([(row["review_dispatch_id"], row["finding_index"]) for row in workers[1]["packet"]["required_findings"]],
                         [(first["id"], index) for index in rows])

    def assert_redone(self, backend, result):
        """The first review was invalid output: redone on the same candidate, never registered or handed to a worker."""
        invalid, redone = reviews(result)
        self.assertEqual((invalid["status"], redone["retry_of"]), ("invalid", invalid["id"]))
        self.assertEqual([record["dispatch_id"] for record in result["review_history"]["greet"]], [redone["id"]])
        self.assertEqual(len(batches.calls(backend, role="worker", task_id="greet")), 1)

    def held(self, engine, begin):
        """``begin()`` runs until the release gate holds the redo's approval: the first review's blocking finding is
        a veto its invalid output leaves unresolved (design 1, 3.2). The stopped ledger."""
        with self.assertRaises(HarnessError):
            begin()
        saved = batches.state(engine)
        invalid, redone = reviews(saved)
        self.assertEqual((saved["stop"]["source"]["dispatch_id"], saved["pending_acceptance"]["review_source"]["dispatch_id"]),
                         (redone["id"], redone["id"]))
        self.assertNotIn("greet", saved["accepted"])
        return saved

    def accepted(self, backend, engine, begin):
        """The run ``begin()`` stops at the release gate (held), resumed with the operator's acceptance."""
        return accept_conflict(self, backend, engine, [reviews(self.held(engine, begin))[0]["id"]])


class FrozenSourceTests(BasisCase):
    """Case 11: task and protocol quotes are checked against the texts the review received, whatever is on disk later."""

    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.rules = Path(folder.name) / "RULES.md"
        shutil.copyfile(ROOT / "shared" / "RULES.md", self.rules)
        self.assertIn(DELIVERED_RULE, self.rules.read_text(encoding="utf-8"))
        self.config.data["shared"]["rules"] = str(self.rules)

    def edit_rules(self):
        self.rules.write_text(self.rules.read_text(encoding="utf-8").replace(DELIVERED_RULE, EDITED_RULE), encoding="utf-8")

    def edited_before_judgment(self):
        """Right before the first task review is judged, in this process: RULES on disk and the saved ledger's task
        table change (the table is saved back after the judgment)."""
        original, done = ResultReceipts.finish_review_receipt, []

        def described(context, description):
            for field in ("tasks", "original_tasks"):
                context.run[field][0]["description"] = description
            context.save()

        def judge(service, key):
            if key != freeze.TASK_KEY or done:
                return original(service, key)
            done.append(True)
            self.edit_rules()
            described(service.context, EDITED_DESCRIPTION)
            try:
                return original(service, key)
            finally:
                described(service.context, DESCRIPTION)
        return patch.object(ResultReceipts, "finish_review_receipt", autospec=True, side_effect=judge)

    def test_task_and_protocol_quotes_are_checked_against_the_texts_the_review_received(self):
        delivered = [blocking("protocol", "RULES", DELIVERED_RULE), blocking("task", "greet", "returning Hello, {name}!")]
        edited = [blocking("protocol", "RULES", EDITED_RULE), blocking("task", "greet", "returning Hi there, {name}.")]
        for label, findings in (("delivered", delivered), ("edited", edited)):
            with self.subTest(label):
                shutil.copyfile(ROOT / "shared" / "RULES.md", self.rules)
                backend = first_review(findings)
                engine = self.engine(backend)
                with self.edited_before_judgment():
                    begin = lambda: engine.start(GOAL, plan())
                    result = begin() if label == "delivered" else self.held(engine, begin)
                self.assertNotIn(DELIVERED_RULE, self.rules.read_text(encoding="utf-8"))
                if label == "delivered":
                    self.assertEqual(result["status"], "completed")
                    self.assert_valid_rejection(backend, result, [0, 1])
                else:
                    # A resume refuses shared assets changed on disk: the operator restores RULES, then accepts.
                    shutil.copyfile(ROOT / "shared" / "RULES.md", self.rules)
                    result = accept_conflict(self, backend, engine, [reviews(result)[0]["id"]])
                    self.assertEqual(result["status"], "completed")
                    self.assert_redone(backend, result)

    def test_abandon_judges_a_written_leave_by_the_rules_the_review_received(self):
        """The leave of a whole-run rejection is written, the ledger not; RULES on disk changes; abandon, which no asset
        gate precedes, recomputes the same record and accounts for it."""
        backend = first_review([blocking("protocol", "RULES", DELIVERED_RULE), blocking("task", "greet", "for every café name")],
                               kind="final_review")
        engine = self.engine(backend)
        with freeze.before_final_judgment(), self.assertRaises(KeyboardInterrupt):
            engine.start(GOAL, plan())
        receipt = batches.state(engine)["review_receipts"][freeze.FINAL_KEY]
        hello = engine.worktree / "hello.py"
        os.chmod(hello, 0o664)                          # another candidate: the attempt is left
        window, hit = switch.at_leave_write(switch.interrupted_cut)
        with window, self.assertRaises(KeyboardInterrupt):
            self.engine(backend).resume(engine.run["id"])
        self.assertTrue(hit)
        os.chmod(hello, 0o644)
        artifact = Path(batches.state(engine)["final_history"][0]["artifact"])
        written = artifact.read_bytes()
        self.assertEqual(read_json(artifact)["status"], "left_rejected")
        self.edit_rules()
        abandoned = self.engine(backend).abandon(engine.run["id"])
        self.assertEqual(abandoned["status"], "abandoned")
        self.assertNotIn(freeze.FINAL_KEY, abandoned["review_receipts"])
        self.assertEqual(abandoned["final_history"][0]["review_source"]["dispatch_id"], receipt["dispatch_id"])
        self.assertEqual((dump(abandoned["final_history"][0]) + "\n").encode("utf-8"), written)


class RepositoryBasisTests(BasisCase):
    """Case 12: a repository quote holds only in a regular UTF-8 file within the limit at base_commit; a baseline path
    only needs to exist there."""

    def setUp(self):
        super().setUp()
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "rules.md").write_text(f"# Rules\n\n{BASE_RULE}\n", encoding="utf-8")
        os.symlink("docs/rules.md", self.repo / "rules-link.md")
        (self.repo / "large.md").write_text(BASE_RULE + "\n" + "x" * contracts.BASE_TEXT_LIMIT, encoding="utf-8")
        (self.repo / "latin1.md").write_bytes(BASE_RULE.encode("ascii") + b"\ncaf\xe9\n")
        (self.repo / "image.bin").write_bytes(bytes(range(256)))
        commit(self.repo, "base documents")

    @staticmethod
    def add_rule(kwargs):
        with (kwargs["cwd"] / "docs" / "rules.md").open("a", encoding="utf-8") as stream:
            stream.write(ADDED_RULE + "\n")

    def test_a_clause_the_candidate_added_to_a_rules_file_is_no_basis_and_one_at_base_commit_is(self):
        for label, quote in (("added", ADDED_RULE), ("base", BASE_RULE)):
            with self.subTest(label):
                backend = first_review([blocking("repository", "docs/rules.md", quote)], worker=self.add_rule)
                engine = self.engine(backend)
                result = (engine.start(GOAL, plan()) if label == "base"
                          else self.accepted(backend, engine, lambda: engine.start(GOAL, plan())))
                self.assertEqual(result["status"], "completed")
                self.assertIn(ADDED_RULE, fixture_git(self.repo, "show", result["accepted"]["greet"]["commit"] + ":docs/rules.md"))
                if label == "added":
                    self.assert_redone(backend, result)
                else:
                    self.assert_valid_rejection(backend, result, [0])

    def test_only_a_regular_utf8_file_within_the_limit_holds_a_repository_quote(self):
        engine, saved, ident = self.returned(plan())
        self.assert_judgments(engine, saved, ident, [
            ("a regular file", [blocking("repository", "docs/rules.md", BASE_RULE)], "valid"),
            ("the link's target text", [blocking("repository", "rules-link.md", "docs/rules.md")], "invalid"),
            ("the linked file's text", [blocking("repository", "rules-link.md", BASE_RULE)], "invalid"),
            ("a directory", [blocking("repository", "docs", BASE_RULE)], "invalid"),
            ("a file over the limit", [blocking("repository", "large.md", BASE_RULE)], "invalid"),
            ("a file not in UTF-8", [blocking("repository", "latin1.md", BASE_RULE)], "invalid"),
            ("a path only the candidate has", [blocking("repository", "hello.py", "def greet")], "invalid"),
        ])

    def test_a_baseline_basis_names_any_path_at_base_commit_with_reproducible_evidence(self):
        engine, saved, ident = self.returned(plan())
        self.assert_judgments(engine, saved, ident, [
            ("a binary file", [blocking("baseline", "image.bin")], "valid"),
            ("a directory", [blocking("baseline", "docs")], "valid"),
            ("a link", [blocking("baseline", "rules-link.md")], "valid"),
            ("without evidence", [blocking("baseline", "image.bin", evidence=[])], "invalid"),
            ("a path only the candidate has", [blocking("baseline", "hello.py")], "invalid"),
            ("a path nowhere", [blocking("baseline", "docs/missing.md")], "invalid"),
        ])


class CandidateAndTaskBasisTests(BasisCase):
    """Case 13: a candidate basis names the review's own changed files (a task review also commit_message); a task
    review quotes only its task, a whole-run review any task of its plan; a path with NUL starts no Git process."""

    def test_a_task_review_names_its_candidate_and_quotes_only_its_own_task(self):
        engine, saved, ident = self.returned(plan(OTHER))
        self.assert_judgments(engine, saved, ident, [
            ("a changed file", [blocking("candidate", "hello.py")], "valid"),
            ("the commit message", [blocking("candidate", "commit_message")], "valid"),
            ("an unchanged file", [blocking("candidate", "test_hello.py")], "invalid"),
            ("the reviewed task", [blocking("task", "greet", "returning Hello, {name}!")], "valid"),
            ("another task", [blocking("task", "other", "Write other.txt")], "invalid"),
            ("the goal", [blocking("goal", "", GOAL)], "valid"),
            ("the goal under a ref", [blocking("goal", "greet", GOAL)], "invalid"),
        ])

    def test_a_whole_run_review_names_its_changed_files_and_quotes_any_task_of_its_plan(self):
        engine, saved, ident = self.returned(plan(OTHER), freeze.FINAL_KEY)
        request = progress.frozen_request(saved, ident, files=run_files(engine.context))
        self.assertEqual(request["input"]["packet"]["changed_files"], ["hello.py"])
        self.assert_judgments(engine, saved, ident, [
            ("a changed file", [blocking("candidate", "hello.py")], "valid"),
            ("the commit message", [blocking("candidate", "commit_message")], "invalid"),
            ("one task", [blocking("task", "greet", "for every café name")], "valid"),
            ("another task", [blocking("task", "other", "Write other.txt")], "valid"),
            ("a task outside the plan", [blocking("task", "missing", "Write other.txt")], "invalid"),
        ])

    def test_a_path_with_nul_is_refused_before_any_git_process_starts(self):
        engine, saved, ident = self.returned(plan())
        launched, launch = [], git._launch

        def counted(argv, *args, **kwargs):
            launched.append(argv)
            return launch(argv, *args, **kwargs)
        for kind, ref, state in (("repository", "test_hello.py\0.md", "invalid"), ("baseline", "test_hello.py\0", "invalid"),
                                 ("candidate", "hello.py\0", "invalid"), ("repository", "test_hello.py", "valid")):
            with self.subTest(kind=kind, ref=ref):
                launched.clear()
                with patch.object(git, "_launch", side_effect=counted):
                    self.assertEqual(self.judged(engine, saved, ident, [blocking(kind, ref, TEST_LINE)]), state)
                if state == "invalid":
                    self.assertEqual(launched, [])
                else:
                    self.assertTrue(any("ls-tree" in argv for argv in launched))

    def test_a_goal_or_protocol_ref_error_names_the_ref_field(self):
        """The redo hint names the failing field by its whole path, for every kind's ref."""
        engine, saved, ident = self.returned(plan())
        for kind, ref, quote in (("goal", "greet", GOAL), ("protocol", "rules", DELIVERED_RULE)):
            with self.subTest(kind):
                judgment = self.judgment(engine, saved, ident, [finding(), blocking(kind, ref, quote)])
                self.assertEqual(judgment.state, "invalid")
                self.assertTrue(str(judgment.error).startswith("response.findings[1].basis.ref"))


class BoundsBeforeBasisTests(BasisCase):
    """A field over its contract bound is invalid output before any basis is checked: it never reaches Git. The
    output's own checks, which read no source, are reported with it."""

    def test_one_redo_fixes_an_overlong_summary_and_a_blocking_finding_without_evidence(self):
        """The reviewer fixes exactly what its redo hint names: both are named at once, so its one redo is a valid
        rejection rather than invalid output again (invalid_output/redo_exhausted)."""
        hints, evidence = [], finding()["evidence"]

        def fix_named(backend, kwargs, packet, result):
            count = len(batches.calls(backend, kind="review"))
            if kwargs["kind"] != "review" or count > 2:
                return
            named = error_paths(packet["previous_invalid"]["error"]) if count == 2 else []
            hints.append(named)
            set_review(result, [blocking("baseline", "test_hello.py",
                                         evidence=evidence if "response.findings[0].evidence" in named else [])],
                       **({} if "response.summary" in named else {"summary": "x" * (contracts.DETAIL["maxLength"] + 1)}))

        backend = ScriptedBackend(fix_named)
        result = self.engine(backend).start(GOAL, plan())
        self.assertEqual(result["status"], "completed")
        self.assertCountEqual(hints[1], ["response.summary", "response.findings[0].evidence"])
        invalid, redone, approval = reviews(result)
        self.assertEqual((invalid["status"], redone["retry_of"]), ("invalid", invalid["id"]))
        # The redo is a valid rejection: registered, and its blocking finding is the next worker's row.
        self.assertEqual([record["dispatch_id"] for record in result["review_history"]["greet"]], [redone["id"], approval["id"]])
        workers = batches.calls(backend, role="worker", task_id="greet")
        self.assertEqual([(row["review_dispatch_id"], row["finding_index"]) for row in workers[1]["packet"]["required_findings"]],
                         [(redone["id"], 0)])

    def test_a_bound_error_still_reads_no_basis_while_the_outputs_own_checks_are_reported(self):
        engine, saved, ident = self.returned(plan())
        unheld = blocking("repository", "docs/missing.md", TEST_LINE, evidence=[])
        for label, first, launches, named in (
                ("over the ref bound", blocking("baseline", "docs/" + "x" * 300), False, "response.findings[0].basis.ref"),
                ("within bounds", blocking("baseline", "test_hello.py"), True, "response.findings[1].basis.ref")):
            with self.subTest(label), judgment_launches() as launched:
                judgment = self.judgment(engine, saved, ident, [first, unheld])
                self.assertEqual(judgment.state, "invalid")
                self.assertEqual(bool(launched), launches)
                self.assertCountEqual(error_paths(judgment.error), [named, "response.findings[1].evidence"])

    def test_an_overlong_ref_is_redone_on_the_same_candidate_and_starts_no_git_process(self):
        backend = first_review([blocking("baseline", "docs/" + "x" * (2 * 1024 * 1024))])
        engine = self.engine(backend)
        with judgment_launches() as launched:   # the release gate's judgments of the veto included
            result = self.accepted(backend, engine, lambda: engine.start(GOAL, plan()))
        self.assertEqual(result["status"], "completed")
        self.assert_redone(backend, result)
        self.assertEqual(len(launched), 0)
        previous = batches.calls(backend, kind="review")[1]["packet"]["previous_invalid"]
        self.assertEqual(previous["dispatch_id"], reviews(result)[0]["id"])
        self.assertTrue(previous["error"].startswith("response.findings[0].basis.ref"))

    def test_every_other_bound_is_checked_before_a_basis_reads_git(self):
        engine, saved, ident = self.returned(plan())
        held, bounds = blocking("repository", "test_hello.py", TEST_LINE), contracts.FINDING["properties"]
        over = {field: "x" * (bounds[field]["maxLength"] + 1) for field in ("location", "message", "suggestion")}
        cases = [("within bounds", [held], "valid"),
                 *((field, [dict(held, **{field: value})], "invalid") for field, value in over.items()),
                 ("findings", [dict(held, id=f"edge-{n}") for n in range(contracts.REVIEW["properties"]["findings"]["maxItems"] + 1)],
                  "invalid")]
        for label, findings, state in cases:
            with self.subTest(label), judgment_launches() as launched:
                self.assertEqual(self.judged(engine, saved, ident, findings), state)
                self.assertEqual(bool(launched), state == "valid")


def tree(repo, entries, base=None):
    """A tree object of ``base``'s entries (a tree-ish) and ``entries`` ({name bytes: (mode, type, object)})."""
    listing = os.fsencode(fixture_git(repo, "ls-tree", "-z", base)) if base else b""
    added = b"".join(f"{mode} {kind} {ident}\t".encode("ascii") + name + b"\0" for name, (mode, kind, ident) in entries.items())
    return fixture_git(repo, "mktree", "-z", input=listing + added).strip()


def text_blob(repo, text):
    return "100644", "blob", fixture_git(repo, "hash-object", "-w", "--stdin", input=text.encode("utf-8")).strip()


# A name that folds to a protected root, and the same bytes (U+FF45 in UTF-8) spelled as escaped surrogates.
ALIAS = ".harnｅss"
ESCAPED_ALIAS = ".harn\udcef\udcbd\udc85ss"


class CanonicalSpellingTests(unittest.TestCase):
    """A basis path is taken only in the spelling os.fsdecode gives its bytes; the other rules judge that spelling."""

    def test_decodable_bytes_are_a_basis_path_only_as_the_characters_they_decode_to(self):
        self.assertTrue(git.protected_name(ALIAS))
        for canonical, escaped, held in (("notes/ｅ.md", "notes/\udcef\udcbd\udc85.md", True),
                                         ("café.md", "caf\udcc3\udca9.md", True),
                                         (f"{ALIAS}/rule.md", f"{ESCAPED_ALIAS}/rule.md", False)):
            with self.subTest(canonical):
                self.assertEqual(os.fsencode(escaped), os.fsencode(canonical))
                self.assertIsNotNone(contracts.basis_path_error(escaped))
                self.assertEqual(contracts.basis_path_error(canonical) is None, held)

    def test_undecodable_bytes_stay_escaped_under_every_other_rule(self):
        for path, held in (("rule-\udcff.md", True), ("notes/\udcc3x.md", True),   # a lead byte without its continuation
                           (f"{ALIAS}/rule-\udcff.md", False), ("../rule-\udcff.md", False),
                           ("rule-\ud800.md", False)):                                # an escape of no byte
            with self.subTest(path=path):
                self.assertEqual(contracts.basis_path_error(path) is None, held)


class GitFileNameTests(BasisCase):
    """A basis path names the very bytes of a base tree entry: a name that is not UTF-8 by its escaped bytes, a
    decomposed name by its own spelling only, whatever core.precomposeunicode says; decodable bytes never by their
    escaped spelling, and a path with an empty segment names no entry. The base trees are written with
    plumbing into the object store the run shares (a volume may refuse such names on disk), and the dispatch's frozen
    request is judged with that commit as its base_commit."""

    def judged_at(self, engine, saved, ident, findings, *, base_commit, changed=()):
        request = copy.deepcopy(progress.frozen_request(saved, ident, files=run_files(engine.context)))
        packet = request["input"]["packet"]
        packet.update(base_commit=base_commit, changed_files=[*packet["changed_files"], *changed])
        return progress.judge_review(self.original(saved, ident, findings), request,
                                     progress.basis_sources(saved, ident, request)).state

    def based(self, engine, saved, ident, entries):
        """A commit on the dispatch's frozen base commit whose tree adds ``entries``."""
        base = progress.frozen_request(saved, ident, files=run_files(engine.context))["input"]["packet"]["base_commit"]
        return fixture_git(self.repo, "commit-tree", "-p", base, "-m", "names", tree(self.repo, entries, base)).strip()

    def test_a_file_name_that_is_not_utf8_holds_every_basis_by_its_escaped_bytes(self):
        engine, saved, ident = self.returned(plan())
        name = os.fsdecode(b"rule-\xff.md")
        commit = self.based(engine, saved, ident, {os.fsencode(name): text_blob(self.repo, BASE_RULE + "\n")})
        self.assertEqual(name, "rule-\udcff.md")
        for label, findings, state in (("repository", [blocking("repository", name, BASE_RULE)], "valid"),
                                       ("baseline", [blocking("baseline", name)], "valid"),
                                       ("candidate", [blocking("candidate", name)], "valid"),
                                       ("another byte", [blocking("baseline", os.fsdecode(b"rule-\xfe.md"))], "invalid")):
            with self.subTest(label):
                self.assertEqual(self.judged_at(engine, saved, ident, findings, base_commit=commit, changed=[name]), state)
        for kind in ("repository", "baseline"):
            with self.subTest(unencodable=kind), judgment_launches() as launched:
                self.assertEqual(self.judged_at(engine, saved, ident, [blocking(kind, "rule-\ud800.md", BASE_RULE)],
                                                base_commit=commit), "invalid")
                self.assertEqual(launched, [])

    def test_a_decomposed_name_is_found_by_its_own_bytes_under_either_precomposition_setting(self):
        engine, saved, ident = self.returned(plan())
        decomposed = "notes/café.md"
        precomposed = unicodedata.normalize("NFC", decomposed)
        self.assertNotEqual(os.fsencode(decomposed), os.fsencode(precomposed))
        notes = tree(self.repo, {os.fsencode("café.md"): text_blob(self.repo, BASE_RULE + "\n")})
        commit = self.based(engine, saved, ident, {b"notes": ("040000", "tree", notes)})
        findings = [blocking("repository", decomposed, BASE_RULE), blocking("baseline", decomposed),
                    blocking("repository", precomposed, BASE_RULE), blocking("baseline", precomposed)]
        judged = {}
        for setting in ("true", "false"):
            fixture_git(self.repo, "config", "core.precomposeunicode", setting)
            judged[setting] = [self.judged_at(engine, saved, ident, [item], base_commit=commit) for item in findings]
        self.assertEqual(judged, {setting: ["valid", "valid", "invalid", "invalid"] for setting in ("true", "false")})

    def test_an_escaped_spelling_of_a_protected_alias_is_refused_before_git_as_its_own_spelling_is(self):
        engine, saved, ident = self.returned(plan())
        folder = ("040000", "tree", tree(self.repo, {b"rule.md": text_blob(self.repo, BASE_RULE + "\n")}))
        commit = self.based(engine, saved, ident, {os.fsencode(ALIAS): folder, os.fsencode("notesｅ"): folder})
        # The escaped spelling names the protected folder's bytes in the base tree: only the path rule keeps it out.
        self.assertTrue(git.base_path_exists(Path(saved["worktree"]), commit, f"{ESCAPED_ALIAS}/rule.md",
                                             binding=saved["worktree_binding"]))
        cases = [(f"{kind} {label}", [blocking(kind, f"{name}/rule.md", BASE_RULE)], "invalid")
                 for kind in ("repository", "baseline") for label, name in (("alias", ALIAS), ("escaped alias", ESCAPED_ALIAS))]
        cases += [("a decodable name", [blocking("repository", "notesｅ/rule.md", BASE_RULE)], "valid"),
                  ("its bytes escaped", [blocking("baseline", "notes\udcef\udcbd\udc85/rule.md")], "invalid")]
        for label, findings, state in cases:
            with self.subTest(label), judgment_launches() as launched:
                self.assertEqual(self.judged_at(engine, saved, ident, findings, base_commit=commit), state)
                self.assertEqual(bool(launched), state == "valid")

    def test_a_path_with_an_empty_segment_names_no_base_entry_whoever_checked_it(self):
        engine, saved, ident = self.returned(plan())
        folder = ("040000", "tree", tree(self.repo, {b"rule.md": text_blob(self.repo, BASE_RULE + "\n")}))
        commit = self.based(engine, saved, ident, {b"docs": folder})
        worktree, binding = Path(saved["worktree"]), saved["worktree_binding"]

        def read(path):
            return (git.base_path_exists(worktree, commit, path, binding=binding),
                    git.base_file_text(worktree, commit, path, binding=binding, limit=contracts.BASE_TEXT_LIMIT))
        missing = read("docs/missing.md")
        self.assertFalse(missing[0])
        self.assertEqual(read("docs/rule.md"), (True, (BASE_RULE + "\n", None)))
        self.assertEqual(read("test_hello.py")[0], True)
        self.assertEqual(read("docs")[0], True)
        for path in ("", "/", "//", "docs/", "/docs", "docs//rule.md", "/docs/rule.md", "docs/rule.md/"):
            with self.subTest(path=path):
                self.assertEqual(read(path), missing)


class MissingBaseCommitTests(BasisCase):
    """Case 14: a base commit Git cannot read is damaged evidence, never a verdict on the review."""

    def test_a_missing_base_commit_stops_with_the_receipt_kept_and_resume_judges_the_same_original(self):
        backend = first_review([blocking("repository", "test_hello.py", TEST_LINE)])
        engine = self.engine(backend)
        base, read = fixture_git(self.repo, "rev-parse", "HEAD").strip(), git.git_bytes

        def missing(repo, *args, **kwargs):
            if args == ("cat-file", "-e", f"{base}^{{commit}}"):
                raise HarnessError(f"git cat-file -e failed: fatal: Not a valid object name {base}^{{commit}}")
            return read(repo, *args, **kwargs)
        with patch.object(git, "git_bytes", side_effect=missing), self.assertRaises(HarnessError):
            engine.start(GOAL, plan())
        saved = batches.state(engine)
        self.assertEqual(batches.stop_of(saved), ("evidence", "runtime_integrity"))
        receipt = saved["review_receipts"][freeze.TASK_KEY]
        entry = next(item for item in saved["dispatches"] if item["id"] == receipt["dispatch_id"])
        self.assertNotIn("invalid_output", entry)
        self.assertNotEqual(entry.get("status"), "invalid")
        self.assertNotIn("greet", saved["review_history"])
        calls = len(backend.calls)
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        # The returned original is judged again, never requested again: the next call is the decide on its rejection.
        self.assertEqual((backend.calls[calls]["role"], len(batches.calls(backend, kind="review"))), ("commander", 2))
        self.assertEqual(result["review_history"]["greet"][0]["review_source"]["dispatch_id"], receipt["dispatch_id"])
        self.assert_valid_rejection(backend, result, [0])


class QuoteMatchTests(BasisCase):
    """Case 15: a quote is one contiguous excerpt up to whitespace and Unicode composition, of at least four
    characters once normalized unless it is the whole of a shorter source text; an advisory quote is never checked."""

    def test_a_quote_may_differ_only_in_whitespace_and_needs_four_characters(self):
        engine, saved, ident = self.returned(plan())

        def task(quote, severity="blocking"):
            return [finding(severity, basis={"kind": "task", "ref": "greet", "quote": quote})]
        self.assert_judgments(engine, saved, ident, [
            ("folded whitespace", task("Implement greet(name) returning Hello, {name}!"), "valid"),
            ("added line breaks", task("Implement  greet(name)\n\n  returning"), "valid"),
            ("decomposed accent", task("for every café name"), "valid"),
            ("protocol text across a line break", [blocking("protocol", "RULES", DELIVERED_RULE.replace(" ", "\n", 1))], "valid"),
            ("removed whitespace", task("Hello,{name}!"), "invalid"),
            ("changed punctuation", task("returning Hello, {name}."), "invalid"),
            ("four characters", task("name"), "valid"),
            ("three characters", task(" nam "), "invalid"),
            ("an empty quote", task(""), "invalid"),
            ("an advisory quote that matches nothing", task("Return a farewell", "advisory"), "valid"),
        ])

    def test_a_task_text_under_four_characters_is_quoted_only_whole(self):
        """Each of the task's texts is a source of its own: a three-character title holds a quote of all of it, while
        the longer description beside it still holds no quote that short."""
        value = plan()
        value["tasks"][0]["title"] = "加问候"
        engine, saved, ident = self.returned(value)
        self.assert_judgments(engine, saved, ident, [
            ("the whole title", [blocking("task", "greet", "加问候")], "valid"),
            ("the whole title, whitespace folded", [blocking("task", "greet", " 加问候\n")], "valid"),
            ("two characters of it", [blocking("task", "greet", "问候")], "invalid"),
            ("another text as short", [blocking("task", "greet", "加问好")], "invalid"),
            ("three characters of the description", [blocking("task", "greet", "nam")], "invalid"),
            ("an empty quote", [blocking("task", "greet", "")], "invalid"),
        ])

    def test_a_whitespace_variant_rejects_and_an_unmatched_advisory_only_rides_along(self):
        backend = first_review([finding("advisory", basis={"kind": "task", "ref": "greet", "quote": "Return a farewell"}),
                                blocking("task", "greet", "Implement greet(name)  returning\tHello, {name}!")])
        result = self.engine(backend).start(GOAL, plan())
        self.assertEqual(result["status"], "completed")
        self.assert_valid_rejection(backend, result, [1])


GREET_LIMIT = "Keep greet to one line; add no helper."
GREET_REPLACED = "Keep greet in hello.py and print nothing."
OTHER_LIMIT = "Write other.txt by hand, never from a script."


def operator(record, quote, **fields):
    return blocking("operator", record["id"], quote, **fields)


def received(request):
    """The operator refs a frozen request's output constraints permit."""
    return next(item["then"]["properties"]["ref"]["enum"] for item in request["input"]["output_constraints"]
                if item["path"] == "response.findings[].basis" and item["if"]["properties"]["kind"]["enum"] == ["operator"])


class OperatorBasisTests(BasisCase):
    """An operator basis names the constraint record the review dispatch received (design 1, 3.1; design 3, 3.5): its
    quote is checked against that record's text as frozen in the request, never against the ledger's current value."""

    def constrained(self, plan_value, *constraints):
        """A run paused after its plan, ``constraints`` ((task_id, summary), ...) registered in order by the constrain
        command; returns the run's ID and the records."""
        ident = published_and_paused(self.engine(ScriptedBackend()), GOAL, plan_value)["id"]
        return ident, [self.engine(ScriptedBackend()).constrain(ident, {"task_id": task_id, "summary": summary})["constraint"]
                       for task_id, summary in constraints]

    def loaded(self, ident, backend):
        engine = self.engine(backend)
        engine.load_run(ident)
        return engine

    def returned_after(self, ident, backend, key=freeze.TASK_KEY):
        """Approve the plan; the first review of the key's kind returns and the run stops before it is judged."""
        engine = self.engine(backend)
        before = freeze.before_task_judgment if key == freeze.TASK_KEY else freeze.before_final_judgment
        with before(), self.assertRaises(KeyboardInterrupt):
            approve_first_plan(engine, ident)
        saved = batches.state(engine)
        receipt = saved["review_receipts"][key]["dispatch_id"]
        return engine, saved, receipt, progress.frozen_request(saved, receipt, files=run_files(engine.context))

    def test_a_task_review_quotes_only_the_constraint_its_task_received(self):
        ident, (greet, other) = self.constrained(plan(OTHER), ("greet", GREET_LIMIT), ("other", OTHER_LIMIT))
        engine, saved, receipt, request = self.returned_after(ident, ScriptedBackend())
        self.assertEqual(request["input"]["packet"]["task_constraint"], {"id": greet["id"], "summary": GREET_LIMIT})
        self.assertEqual(received(request), [greet["id"]])
        self.assert_judgments(engine, saved, receipt, [
            ("its task's constraint", [operator(greet, "add no helper")], "valid"),
            ("its text across a line break", [operator(greet, "one line;\nadd")], "valid"),
            ("another task's constraint", [operator(other, "never from a script")], "invalid"),
            ("a quote its constraint does not hold", [operator(greet, "add one helper")], "invalid"),
            ("an empty ref", [blocking("operator", "", "add no helper")], "invalid"),
        ])

    def test_a_constraint_under_four_characters_is_quoted_whole(self):
        ident, (greet,) = self.constrained(plan(), ("greet", "删 X"))
        engine, saved, receipt, _ = self.returned_after(ident, ScriptedBackend())
        self.assert_judgments(engine, saved, receipt, [
            ("the whole record", [operator(greet, "删 X")], "valid"),
            ("the whole record across a line break", [operator(greet, "删\nX")], "valid"),
            ("two characters of it", [operator(greet, "删 ")], "invalid"),
            ("another text as short", [operator(greet, "删 Y")], "invalid"),
            ("an empty quote", [operator(greet, "")], "invalid"),
        ])

    def test_a_task_review_without_a_constraint_has_no_operator_basis_and_is_redone(self):
        ident, (other,) = self.constrained(plan(OTHER), ("other", OTHER_LIMIT))
        backend = first_review([operator(other, "never from a script")])
        engine = self.engine(backend)
        result = self.accepted(backend, engine, lambda: approve_first_plan(engine, ident))
        self.assertEqual(result["status"], "completed")
        self.assert_redone(backend, result)
        first = progress.frozen_request(result, reviews(result)[0]["id"], files=run_files(engine.context))
        self.assertNotIn("task_constraint", first["input"]["packet"])
        self.assertEqual(received(first), [])

    def test_a_whole_run_review_quotes_each_task_constraint_as_of_acceptance(self):
        ident, (replaced, greet, other) = self.constrained(
            plan(OTHER), ("greet", GREET_REPLACED), ("greet", GREET_LIMIT), ("other", OTHER_LIMIT))
        engine, saved, receipt, request = self.returned_after(ident, ScriptedBackend(), freeze.FINAL_KEY)
        self.assertEqual(request["input"]["packet"]["task_constraints"],
                         {"greet": {"id": greet["id"], "summary": GREET_LIMIT}, "other": {"id": other["id"], "summary": OTHER_LIMIT}})
        self.assertEqual(received(request), [greet["id"], other["id"]])
        self.assert_judgments(engine, saved, receipt, [
            ("one task's constraint", [operator(greet, "add no helper")], "valid"),
            ("another task's constraint", [operator(other, "never from a script")], "valid"),
            ("a constraint replaced before acceptance", [operator(replaced, "print nothing")], "invalid"),
            ("another record's text", [operator(other, "add no helper")], "invalid"),
        ])

    def test_a_returned_review_is_replayed_under_the_constraint_it_received_after_a_replacement(self):
        ident, (greet,) = self.constrained(plan(), ("greet", GREET_LIMIT))
        backend = first_review([operator(greet, "add no helper")])
        engine, saved, receipt, _ = self.returned_after(ident, backend)
        quoted, before = self.original(saved, receipt, [operator(greet, "add no helper")]), saved["task_constraints"]
        # The constrain command refuses while a receipt is held; registering past its gates, as it does under the run
        # lock, gives the replay a ledger whose current constraint is not the one the review received.
        owner = self.engine(backend)
        owner.load_run(ident)

        def locked():
            owner.load_run(ident)
            return task_constraints.publish(owner.context, {"task_id": "greet", "summary": GREET_REPLACED})
        replacement = owner.context.run_lock(stops.make("busy", "run_lock"), locked)
        saved = batches.state(engine)
        self.assertEqual(saved["task_constraints"], [*before, replacement])
        self.assert_judgments(engine, saved, receipt, [
            ("the record it received", [operator(greet, "add no helper")], "valid"),
            ("the ledger's current record", [operator(replacement, "print nothing")], "invalid"),
        ])
        calls, resumed = len(backend.calls), self.engine(backend)
        result = resumed.resume(ident)
        self.assertEqual(result["status"], "completed")
        # The returned original is judged, never requested again: the next call is the decide on its rejection.
        self.assertEqual((backend.calls[calls]["role"], len(batches.calls(backend, kind="review"))), ("commander", 2))
        self.assertEqual(result["review_history"]["greet"][0]["review_source"]["dispatch_id"], receipt)
        self.assert_valid_rejection(backend, result, [0])
        self.assertEqual(batches.calls(backend, kind="review")[1]["packet"]["task_constraint"],
                         {"id": replacement["id"], "summary": GREET_REPLACED})
        files = run_files(resumed.context)
        self.assertTrue(progress.findings_admissible(result, result["review_history"]["greet"][0], files=files))
        self.assertEqual(progress.frozen_judgment(result, receipt, quoted, files=files).state, "valid")

    def test_a_withdrawn_constraint_keeps_its_finding_admissible_and_a_later_review_resolves_it(self):
        """The first review's operator finding is a valid rejection; the operator withdraws the constraint at the
        attempt stop. Every later traversal judges that finding as before, so the next worker must repair it, and the
        next review closes it as resolved because its premise no longer holds."""
        self.config.data["runtime"]["max_attempts"] = 1
        ident, (greet,) = self.constrained(plan(), ("greet", GREET_LIMIT))
        premise = ["The constraint the finding quotes was withdrawn; its premise no longer holds"]

        def change(backend, kwargs, packet, result):
            if kwargs["kind"] != "review":
                return
            if len(batches.calls(backend, kind="review")) == 1:
                set_review(result, [operator(greet, "add no helper")])
            else:
                set_review(result, [], finding_dispositions={"f1": {"status": "resolved", "evidence": premise}})
        backend = ScriptedBackend(change)
        with self.assertRaises(HarnessError):
            approve_first_plan(self.engine(backend), ident)
        saved = batches.state(self.loaded(ident, backend))
        self.assertEqual(batches.stop_of(saved), ("budget", "task_attempts"))
        first = reviews(saved)[0]["id"]
        self.assertEqual(saved["review_history"]["greet"][0]["review_source"]["dispatch_id"], first)
        withdrawn = self.engine(backend).constrain(ident, {"task_id": "greet", "summary": None})["constraint"]
        self.assertEqual((withdrawn["previous"], withdrawn["summary"]), (greet["id"], None))
        engine = self.loaded(ident, backend)
        saved, files = batches.state(engine), run_files(engine.context)
        self.assertTrue(progress.findings_admissible(saved, saved["review_history"]["greet"][0], files=files))

        result = self.engine(backend).resume(ident, **self.raise_resume_limits({"task_attempts.greet": 2}))
        self.assertEqual(result["status"], "completed")
        self.assert_valid_rejection(backend, result, [0])
        worker, review = batches.calls(backend, role="worker", task_id="greet")[1], batches.calls(backend, kind="review")[1]
        self.assertNotIn("task_constraint", worker["packet"])
        self.assertNotIn("task_constraint", review["packet"])
        self.assertEqual([(row["review_dispatch_id"], row["finding_index"]) for row in review["packet"]["required_findings"]],
                         [(first, 0)])
        closing = result["review_history"]["greet"][-1]
        self.assertEqual((closing["review"]["finding_dispositions"], len(result["review_history"]["greet"])),
                         ({"f1": {"status": "resolved", "evidence": premise}}, 2))
        self.assertIn("greet", result["accepted"])
