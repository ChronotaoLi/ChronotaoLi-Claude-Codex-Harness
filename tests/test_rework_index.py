"""A commander's rework (design 2, 3.4): what stays inline, the two input indexes that hold every row once one is
left out, and the soft text bound. Records here are written out by hand, as rework.task_record shapes them."""
import errno
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import uuid

from harness import rework, state_files
from harness.context import REWORK_CONTEXT_CHARS, prompt_json
from harness.util import HarnessError


def attempt(number, *, size=True, reason="Keep the guard; the second branch still fails acceptance 1."):
    """An attempt row; the first was dispatched without a decide."""
    return {"attempt": number, "worker_dispatch_id": f"w{number}", "exempt": False, "worker_outcome": "completed",
            "outcome": "rejected", "operator_choice": None,
            "decision": None if number == 1 else {"dispatch_id": f"d{number}", "action": "implement", "reason": reason},
            "snapshot_digest": f"s{number}",
            "size": {"added_lines": 10 * number, "deleted_lines": 1, "diff_bytes": 100 * number, "binary_files": 0,
                     "base_commit": "b" * 40} if size else None,
            "change": None,
            "reviews": [{"batch": 1, "review_dispatch_id": f"r{number}", "approved": False, "usable": True, "status": None}],
            "new_blocking": 1, "new_by_basis": {"candidate": 1}, "resolved": 0, "reopened": 0, "still_open": number - 1,
            "unobserved": 0, "open_after": number}


def blocking(index, *, status="open", streak=1, evidence=("hello.py still lacks the guard",), basis=None):
    return {"review_dispatch_id": "r1", "finding_index": index, "label": f"f-{index}", "location": f"hello.py:{index}",
            "message": f"Finding {index} fails", "basis": basis or {"kind": "candidate", "ref": "hello.py", "quote": ""},
            "artifact": "/run/dispatches/r1/returned-result.json", "artifact_digest": "a" * 64, "raised_attempt": 1,
            "status": status, "judgments": [{"attempt": 2, "written": status, "counted": True}],
            "open_judgments": int(status == "open"), "open_streak": streak if status == "open" else 0,
            "open_streak_since_attempt": 2 if status == "open" else None, "unobserved_in_streak": 0, "reopened": 0,
            "latest": {"attempt": 2, "review_dispatch_id": "r2", "written": status, "evidence": list(evidence)}}


def advisory(index):
    return {"review_dispatch_id": "r1", "finding_index": index, "label": f"n-{index}", "location": "hello.py:1",
            "message": "A note", "basis": None, "raised_attempt": 1}


def record(attempts, findings, notes=()):
    return {"accepted": False, "work_attempts": {"used": len(attempts), "limit": 30, "remaining": 30 - len(attempts)},
            "attempts": attempts, "findings": findings, "advisory": list(notes)}


def without(row, *fields):
    return {key: value for key, value in row.items() if key not in fields}


def texts(view):
    """The texts a commander's rework counts against REWORK_CONTEXT_CHARS and cuts, by place: each decision's and
    owner's choice's reason, each open finding's location and message, and its latest evidence joined."""
    found = {}
    for row in view["candidates"]:
        for field in ("decision", "operator_choice"):
            if row.get(field) and "reason" in row[field]:
                found[row["attempt"], field] = row[field]["reason"]
    for row in view["open_findings"]:
        place = row["review_dispatch_id"], row["finding_index"]
        found[(*place, "location")], found[(*place, "message")] = row["location"], row["message"]
        if row["latest"] is not None:
            found[(*place, "evidence")] = "".join(row["latest"]["evidence"])
    return found


def chars(view):
    return sum(map(len, texts(view).values()))


# The state root of a run in a repository whose path has 35 characters, as on the measured inventory run.
STATE = "/Users/operator/Coder/inventory-app/.harness/runs/run_3c5522e285914876"


def measured(*, reason, location, message, evidence):
    """The measured inventory decide's record: five attempts, the first dispatched without a decide; eight open
    findings and four resolved ones; IDs, digests, sizes and artifact paths at their real lengths. Each text is the
    given function's value for the attempt number or the finding index; an evidence of None leaves a finding no later
    judgment, the latest review having raised it, and every other one was raised by the first review."""
    ident = lambda number: str(uuid.UUID(int=number))
    attempts = [attempt(number, reason=reason(number)) for number in range(1, 6)]
    for row in attempts:
        number = row["attempt"]
        row.update(worker_dispatch_id=ident(100 + number), snapshot_digest=f"{number:064x}",
                   change=None if number == 1 else {"from_attempt": number - 1, "added_lines": 169, "deleted_lines": 0,
                                                     "diff_bytes": 38821})
        row["size"].update(added_lines=81 + 169 * number, diff_bytes=10748 + 38821 * number,
                           base_commit="e5cb11ab008e5c147a6d0c01a0a731145bfed651")
        row["reviews"][0]["review_dispatch_id"] = ident(300 + number)
        if row["decision"] is not None:
            row["decision"]["dispatch_id"] = ident(200 + number)
    findings = []
    for index in range(12):
        found = evidence(index)
        raised = 1 if found is not None else 5
        row = blocking(index, status="open" if index < 8 else "resolved", streak=4 if found is not None else 0,
                       basis={"kind": "candidate", "ref": "evidence/eg-0/a-handoff/a-results-20261126.md", "quote": ""})
        row.update(review_dispatch_id=ident(300 + raised), raised_attempt=raised,
                   label=f"missing-downstream-dependency-{index}", location=location(index), message=message(index),
                   artifact=f"{STATE}/dispatches/{ident(300 + raised)}/returned-result.json",
                   artifact_digest=f"{index:064x}")
        if found is None:
            row.update(judgments=[], open_judgments=0, open_streak_since_attempt=None, latest=None)
        else:
            row["latest"].update(attempt=5, review_dispatch_id=ident(305), evidence=found)
        findings.append(row)
    return record(attempts, findings)


def index_records(root, view, indexes, field):
    """The records of the view's ``field`` index, read back and checked against its key, its reference and its count."""
    reference = view[field]
    entry = indexes[reference["input_index"]]
    raw = Path(entry["artifact"]).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    assert digest == reference["input_index"] == entry["artifact_digest"], field
    assert entry["artifact"] == str(root / "input-indexes" / f"{digest}.json")
    value = json.loads(raw)
    assert value["version"] == 1 and len(value["records"]) == reference["count"] == entry["count"]
    return value["records"]


def files(root):
    folder = root / "input-indexes"
    return {path.name: path.read_bytes() for path in folder.iterdir()} if folder.is_dir() else {}


class CommanderViewTests(unittest.TestCase):
    def test_left_out_rows_are_published_whole_and_bound_to_their_digests(self):
        # Attempt 1 left no review record: the first measured attempt is 2, then the latest five.
        # Short texts: they stay within REWORK_CONTEXT_CHARS, so only rows are left out.
        attempts = [attempt(1, size=False), *(attempt(number, reason="Keep it.") for number in range(2, 10))]
        streaks = [3, 1, 7, 2, 7, 5, 1, 4, 6, 2, 8, 1]
        findings = [blocking(index, streak=streak, evidence=("Open.",)) for index, streak in enumerate(streaks)]
        findings.insert(4, blocking(12, status="resolved"))
        source = record(attempts, findings, [advisory(13)])
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            view, indexes, cut = rework.commander_view(source, "greet", root)
            self.assertEqual((view["task_id"], view["work_attempts"]), ("greet", source["work_attempts"]))
            self.assertEqual([row["attempt"] for row in view["candidates"]], [2, 5, 6, 7, 8, 9])
            self.assertEqual(view["candidates"], [without(row, "reviews") for row in attempts if row["attempt"] in (2, 5, 6, 7, 8, 9)])
            self.assertEqual(index_records(root, view, indexes, "candidates_index"), attempts)
            # Open findings by open_streak, longest first, equal ones as raised; at most ten, without their judgments.
            opened = sorted((row for row in findings if row["status"] == "open"), key=lambda row: -row["open_streak"])[:10]
            self.assertEqual([row["finding_index"] for row in opened], [10, 2, 4, 8, 5, 7, 0, 3, 9, 1])
            self.assertEqual(view["open_findings"], [without(row, "judgments") for row in opened])
            self.assertEqual(index_records(root, view, indexes, "findings_index"), [*findings, advisory(13)])
            self.assertEqual(view["counts"], {"open": 12, "resolved": 1, "waived": 0, "advisory": 1})
            self.assertNotIn("details_truncated", view)
            self.assertIs(cut, False)
            # The two indexes are the only files written, each named by its digest.
            self.assertEqual({digest + ".json" for digest in indexes}, set(files(root)))
            # Publishing again names the same files and changes none.
            before = files(root)
            self.assertEqual(rework.commander_view(source, "greet", root), (view, indexes, cut))
            self.assertEqual(files(root), before)

    def test_six_rows_all_inline_publish_nothing_however_their_texts_are_cut(self):
        """Six attempts, the first measured: every row is inline, so long reasons and evidence are only cut."""
        attempts = [attempt(number, reason=f"Reason {number}: " + "r" * 3980) for number in range(1, 7)]
        findings = [blocking(0, streak=5, evidence=("e" * 3000, "f" * 3000))]
        source = record(attempts, findings)
        self.assertGreater(chars({"candidates": attempts, "open_findings": findings}), REWORK_CONTEXT_CHARS)
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            view, indexes, cut = rework.commander_view(source, "greet", root)
            self.assertEqual((indexes, files(root)), ({}, {}))
            self.assertTrue({"candidates_index", "findings_index"}.isdisjoint(view))
            self.assertIs(view["details_truncated"], True)
            self.assertLessEqual(chars(view), REWORK_CONTEXT_CHARS)
            # Identities, attempt numbers and counts are kept; each cut text stays beside the reference to its source.
            for row, full in zip(view["candidates"], attempts):
                self.assertEqual(without(row, "decision"), without(full, "decision", "reviews"))
                if full["decision"] is not None:
                    self.assertEqual(without(row["decision"], "reason"), without(full["decision"], "reason"))
                    self.assertTrue(full["decision"]["reason"].startswith(row["decision"]["reason"]))
            self.assertLess(len(view["candidates"][-1]["decision"]["reason"]), len(attempts[-1]["decision"]["reason"]))
            [row] = view["open_findings"]
            self.assertEqual(without(row, "latest"), without(findings[0], "latest", "judgments"))
            self.assertEqual(without(row["latest"], "evidence"), without(findings[0]["latest"], "evidence"))
            self.assertTrue("".join(findings[0]["latest"]["evidence"]).startswith("".join(row["latest"]["evidence"])))
            # A cut latest evidence is reported: its packet then publishes the disposition index it reads back from.
            self.assertIs(cut, True)
            self.assertEqual(view["counts"], {"open": 1, "resolved": 0, "waived": 0, "advisory": 0})
        # Within the bound nothing is cut or marked.
        short = record(attempts[:2], findings[:0])
        with TemporaryDirectory() as directory:
            view, _, _ = rework.commander_view(short, "greet", Path(directory).resolve())
            self.assertEqual(view["candidates"], [without(row, "reviews") for row in attempts[:2]])
            self.assertNotIn("details_truncated", view)

    def test_bases_past_the_bound_are_neither_counted_nor_cut(self):
        """Ten open findings whose bases, with the rows' other fixed fields, pass the bound: their short texts are
        within it, so every row and text is inline whole."""
        basis = {"kind": "task", "ref": "x" * 300, "quote": "q" * 300}
        findings = [blocking(index, basis=basis) for index in range(10)]
        source = record([attempt(1)], findings)
        with TemporaryDirectory() as directory:
            view, indexes, cut = rework.commander_view(source, "greet", Path(directory).resolve())
        self.assertEqual(indexes, {})
        self.assertGreater(len(prompt_json(view)), REWORK_CONTEXT_CHARS)
        self.assertNotIn("details_truncated", view)
        self.assertIs(cut, False)
        self.assertEqual(view["open_findings"], [without(row, "judgments") for row in findings])

    def test_the_measured_decide_keeps_every_text_whole_though_its_other_fields_pass_the_bound(self):
        """The inventory decide measured on a real run: its texts, about 3,500 characters, are within the bound, while
        its identities, digests, artifact paths and counts alone pass it."""
        # Latest evidence per finding; the last three open ones were raised by the latest review, the resolved ones
        # were judged by it.
        lengths = [600, 520, 440, 300, 230, None, None, None, 40, 40, 40, 40]
        source = measured(reason=lambda number: f"Keep the parser from attempt {number}; drop the fallback path.",
                          location=lambda index: f"lib/src/inventory/downstream_service_{index}.dart:{40 + index}",
                          message=lambda index: f"Finding {index}: ".ljust(50 + 14 * index, "m"),
                          evidence=lambda index: lengths[index] and [f"Attempt 5 still lacks {index}: ".ljust(lengths[index], "e")])
        with TemporaryDirectory() as directory:
            view, indexes, cut = rework.commander_view(source, "inventory", Path(directory).resolve())
        self.assertLessEqual(chars(view), REWORK_CONTEXT_CHARS)
        # The fields other than its texts alone pass the bound, so measured with them nothing would be left.
        self.assertGreater(len(prompt_json(view)) - chars(view), REWORK_CONTEXT_CHARS)
        self.assertNotIn("details_truncated", view)
        self.assertIs(cut, False)
        self.assertEqual(view["candidates"], [without(row, "reviews") for row in source["attempts"]])
        self.assertEqual(view["open_findings"], [without(row, "judgments") for row in source["findings"][:8]])
        # The four resolved findings are left out, which alone publishes findings_index.
        self.assertEqual((list(indexes), view["findings_index"]["count"]), ([view["findings_index"]["input_index"]], 12))
        self.assertNotIn("candidates_index", view)

    def test_texts_past_the_bound_are_cut_by_one_share_and_every_message_keeps_its_head(self):
        """The same decide with every text at its contract limit: the texts are cut to the longest share that keeps
        them within the bound in all; no message is emptied."""
        source = measured(reason=lambda number: f"Decide {number}: ".ljust(4000, "r"),
                          location=lambda index: f"lib/src/inventory/downstream_{index}.dart ".ljust(300, "l"),
                          message=lambda index: f"Finding {index}: ".ljust(500, "m"),
                          evidence=lambda index: [f"Evidence {index}: ".ljust(4000, "e"), "f" * 4000])
        with TemporaryDirectory() as directory:
            view, indexes, cut = rework.commander_view(source, "inventory", Path(directory).resolve())
        full, shown = texts({"candidates": source["attempts"], "open_findings": source["findings"][:8]}), texts(view)
        self.assertEqual(set(shown), set(full))
        self.assertIs(view["details_truncated"], True)
        self.assertIs(cut, True)
        self.assertLessEqual(chars(view), REWORK_CONTEXT_CHARS)
        # Each text is a head of its original, every cut one of the same length, the longest within the bound.
        self.assertTrue(all(full[place].startswith(text) for place, text in shown.items()))
        [share] = {len(text) for place, text in shown.items() if text != full[place]}
        self.assertGreater(sum(min(len(text), share + 1) for text in full.values()), REWORK_CONTEXT_CHARS)
        self.assertTrue(all(len(row["message"]) == share for row in view["open_findings"]))
        self.assertGreater(share, 0)
        # Only texts are cut: identities, attempt numbers, counts, bases and the index are the record's.
        for row, whole in zip(view["candidates"], source["attempts"]):
            self.assertEqual(without(row, "decision"), without(whole, "decision", "reviews"))
            self.assertEqual(without(row["decision"] or {}, "reason"), without(whole["decision"] or {}, "reason"))
        for row, whole in zip(view["open_findings"], source["findings"]):
            self.assertEqual(without(row, "location", "message", "latest"),
                             without(whole, "location", "message", "latest", "judgments"))
            self.assertEqual(without(row["latest"], "evidence"), without(whole["latest"], "evidence"))
        self.assertEqual((view["counts"], view["findings_index"]["count"]),
                         ({"open": 8, "resolved": 4, "waived": 0, "advisory": 0}, 12))
        self.assertEqual(list(indexes), [view["findings_index"]["input_index"]])

    def test_owner_reasons_are_cut_beside_their_choice_reference(self):
        """Three approvals the owner returned, each reason at its 4,000-character limit: only texts are cut, and no
        latest evidence is."""
        attempts = [attempt(number) for number in range(1, 4)]
        for row in attempts:
            number = row["attempt"]
            row["operator_choice"] = {"choice": "reject", "review_dispatch_id": f"r{number}",
                                      "artifact": f"/run/review-conflicts/c{number}/choice.json", "artifact_digest": "c" * 64,
                                      "conflict_id": f"c{number}", "reason": f"Owner {number}: ".ljust(4000, "o")}
        findings = [blocking(0)]
        source = record(attempts, findings)
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            view, indexes, cut = rework.commander_view(source, "greet", root)
            self.assertEqual((indexes, files(root)), ({}, {}))
        self.assertIs(view["details_truncated"], True)
        self.assertLessEqual(chars(view), REWORK_CONTEXT_CHARS)
        for row, full in zip(view["candidates"], attempts):
            self.assertEqual(without(row, "operator_choice"), without(full, "operator_choice", "reviews"))
            self.assertEqual(without(row["operator_choice"], "reason"), without(full["operator_choice"], "reason"))
            self.assertTrue(full["operator_choice"]["reason"].startswith(row["operator_choice"]["reason"]))
            self.assertLess(len(row["operator_choice"]["reason"]), len(full["operator_choice"]["reason"]))
        self.assertEqual(view["open_findings"], [without(findings[0], "judgments")])
        self.assertIs(cut, False)

    def test_a_whole_run_view_has_no_work_attempts_and_no_first_measured_attempt(self):
        rows = [without(attempt(number), "size", "change", "decision", "worker_dispatch_id", "exempt", "worker_outcome")
                for number in range(1, 7)]
        source = {"attempts": rows, "findings": [blocking(0)], "advisory": [],
                  "final_rejections": {"used": 1, "limit": 3, "remaining": 2}}
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            view, indexes, _ = rework.commander_view(source, "final", root)
            self.assertEqual(view["task_id"], "final")
            self.assertEqual(view["final_rejections"], {"used": 1, "limit": 3, "remaining": 2})
            self.assertNotIn("work_attempts", view)
            # No whole-run attempt has a size: the latest five are inline and the first is in the index.
            self.assertEqual([row["attempt"] for row in view["candidates"]], [2, 3, 4, 5, 6])
            self.assertEqual(index_records(root, view, indexes, "candidates_index"), rows)

    def test_a_changed_index_is_kept_and_refused(self):
        source = record([attempt(number) for number in range(1, 8)], [blocking(0)])
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            view, indexes, _ = rework.commander_view(source, "greet", root)
            artifact = Path(indexes[view["candidates_index"]["input_index"]]["artifact"])
            artifact.write_bytes(b"changed evidence")
            with self.assertRaises(HarnessError) as caught:
                rework.commander_view(source, "greet", root)
            self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]), ("evidence", "runtime_integrity"))
            self.assertEqual(artifact.read_bytes(), b"changed evidence")

    def test_a_failed_index_probe_publishes_nothing(self):
        source = record([attempt(number) for number in range(1, 8)], [blocking(0)])
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            failed = state_files.Outcome("failed", str(root), state_files.Step(0, "input-indexes", "open", False),
                                         errno=errno.EIO)
            with patch.object(state_files.StateFiles, "probe", return_value=failed), self.assertRaises(HarnessError) as caught:
                rework.commander_view(source, "greet", root)
            self.assertEqual((caught.exception.stop["kind"], caught.exception.stop["reason"]), ("runtime_failure", "io"))
            self.assertEqual(list(root.iterdir()), [])


class WorkerViewTests(unittest.TestCase):
    def test_the_first_and_latest_measured_attempts_on_the_latest_base(self):
        def sized(number, base="b" * 40, size=True):
            row = attempt(number, size=size)
            if size:
                row["size"]["base_commit"] = base
            return row

        def first_latest(*rows):
            size = rework.worker_view({"attempts": list(rows)})["size"]
            return size and (size["base_commit"], size["first"]["attempt"], size["latest"]["attempt"])
        self.assertEqual(first_latest(), None)
        self.assertEqual(first_latest(sized(1)), None)
        self.assertEqual(first_latest(sized(1), sized(2, size=False), sized(3)), ("b" * 40, 1, 3))
        # The base changed: the latest candidate has no earlier one on its base, so nothing is compared.
        self.assertEqual(first_latest(sized(1), sized(2), sized(3, "c" * 40)), None)
        self.assertEqual(first_latest(sized(1), sized(2, "c" * 40), sized(3, "c" * 40), sized(4, size=False)), ("c" * 40, 2, 3))
        self.assertEqual(rework.worker_view({"attempts": [sized(1), sized(2)]})["size"]["latest"],
                         {"attempt": 2, "added_lines": 20, "deleted_lines": 1})


if __name__ == "__main__":
    unittest.main()
