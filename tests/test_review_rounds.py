"""Attempt rows of the rework record over offline runs: blocking findings new to an attempt by identity, attempts
read in their stages mid-run, and batches that conclude an attempt only at its last."""
import contextlib
import io
import json
import unittest
from pathlib import Path

from harness import cli, observe
from harness.cli import status_summary
from harness.contracts import review_approved
from harness.util import read_json
from test_harness import RepoCase, ROOT
from test_runtime_changes import ScriptedBackend, finding as runtime_finding, set_review


def finding(ident):
    return runtime_finding(id=ident, message=f"Defect {ident}")


def calls(backend, **match):
    """Calls so far (the current one included) whose role and kind match."""
    return sum(all(call[key] == value for key, value in match.items()) for call in backend.calls)


def record_during(kwargs):
    """The task's rework record the dashboard reads in the middle of a model call."""
    state_json = Path(kwargs["run_path"])
    return observe.run_detail(state_json.parents[2], state_json.parent.name)["summary"]["rework"]["tasks"]["greet"]


def outcomes(record):
    return [(row["attempt"], row["outcome"]) for row in record["attempts"]]


class ReviewRoundLifecycleTests(RepoCase):
    def test_three_round_run_counts_the_blocking_finding_new_to_the_second_attempt(self):
        reviews = []

        def rounds(backend, kwargs, packet, result):
            if kwargs["role"] == "reviewer" and kwargs["kind"] == "review":
                reviews.append(packet)
                if len(reviews) == 1:
                    set_review(result, [finding("OLD-001"), {**finding("NOTE-9"), "severity": "advisory"}])
                elif len(reviews) == 2:
                    # The first attempt's issue is resolved while a new blocking one appears.
                    self.assertEqual([row["label"] for row in packet["required_findings"]], ["OLD-001"])
                    set_review(result, [finding("NEW-002")])
        backend = ScriptedBackend(rounds)
        engine = self.engine(backend)
        result = engine.start("Implement greet", read_json(ROOT / "examples" / "plan.json"))
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(reviews), 3)
        history = result["review_history"]["greet"]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(["--repo", str(self.repo), "status", result["id"]]), 0)
        printed = json.loads(output.getvalue())
        record = printed["rework"]["tasks"]["greet"]
        rows = record["attempts"]
        self.assertEqual([(row["attempt"], row["new_blocking"], row["new_by_basis"], row["resolved"]) for row in rows],
                         [(1, 1, {"candidate": 1}, 0), (2, 1, {"candidate": 1}, 1), (3, 0, {}, 1)])
        reviewer_ids = [d["id"] for d in result["dispatches"] if d["role"] == "reviewer" and d["kind"] == "review"]
        self.assertEqual([item["review_dispatch_id"] for row in rows for item in row["reviews"]],
                         [record["review_source"]["dispatch_id"] for record in history])
        self.assertEqual([item["review_dispatch_id"] for row in rows for item in row["reviews"]], reviewer_ids)
        self.assertEqual([row["snapshot_digest"] for row in rows], [record["snapshot_digest"] for record in history])
        # Each blocking finding is an identity of the review that raised it; the advisory one is listed apart.
        self.assertEqual([(row["label"], row["review_dispatch_id"], row["raised_attempt"], row["status"]) for row in record["findings"]],
                         [("OLD-001", reviewer_ids[0], 1, "resolved"), ("NEW-002", reviewer_ids[1], 2, "resolved")])
        self.assertEqual([(row["label"], row["review_dispatch_id"]) for row in record["advisory"]], [("NOTE-9", reviewer_ids[0])])
        # The record is the same through the dashboard's read-only observation layer.
        detail = observe.run_detail(self.repo / ".harness", result["id"])
        self.assertEqual(detail["summary"]["rework"], printed["rework"])
        # Reading the record made no model call.
        count = len(backend.calls)
        status_summary(read_json(engine.directory / "state.json"))
        self.assertEqual(len(backend.calls), count)

    def test_the_sixth_attempt_after_five_rejections_is_read_in_its_stages(self):
        self.config.data["runtime"]["max_attempts"] = 6
        seen = {}

        def script(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                path = Path(kwargs["cwd"]) / "hello.py"
                path.write_text(path.read_text(encoding="utf-8") + f"# attempt {calls(backend, role='worker')}\n",
                                encoding="utf-8")
            elif kwargs["kind"] == "review" and calls(backend, kind="review") <= 5:
                set_review(result, [finding("ds1-write-gate")])

        def during(backend, kwargs, packet):
            if calls(backend, role="worker") == 6 and kwargs["role"] == "worker":
                seen["sixth worker"] = record_during(kwargs)
            if calls(backend, kind="review") == 6 and kwargs["kind"] == "review":
                seen["sixth review"] = record_during(kwargs)

        backend = ScriptedBackend(script)
        backend.before_result = during
        result = self.engine(backend).start("Implement greet", read_json(ROOT / "examples" / "plan.json"))
        self.assertEqual(result["status"], "completed")
        rejected = [(n, "rejected") for n in range(1, 6)]
        self.assertEqual(outcomes(seen["sixth worker"]), rejected + [(6, "running")])
        self.assertEqual(outcomes(seen["sixth review"]), rejected + [(6, "reviewing")])
        workers = [d["id"] for d in result["dispatches"] if d["role"] == "worker"]
        self.assertEqual([row["worker_dispatch_id"] for row in seen["sixth review"]["attempts"]], workers)
        # The one label reported five times is five findings, each resolved by the next candidate.
        findings = seen["sixth review"]["findings"]
        self.assertEqual([(row["label"], row["raised_attempt"], row["status"]) for row in findings],
                         [("ds1-write-gate", n, "resolved" if n < 5 else "open") for n in range(1, 6)])
        # Every earlier finding is rechecked on each candidate: until its review returns, the sixth judged none of them.
        sixth = seen["sixth review"]["attempts"][-1]
        self.assertEqual((sixth["reviews"], sixth["resolved"], sixth["unobserved"]), ([], 0, 5))
        final = status_summary(result)["rework"]["tasks"]["greet"]
        self.assertEqual(outcomes(final), rejected + [(6, "approved")])
        self.assertEqual((final["attempts"][-1]["resolved"], final["attempts"][-1]["unobserved"]), (5, 0))

    def test_batches_conclude_an_attempt_only_at_its_last_batch(self):
        """63 historical findings make attempt 4 a review in two batches (60 and 3 rows)."""
        self.config.data["runtime"]["max_attempts"] = 5
        seen = {}

        def script(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                path = Path(kwargs["cwd"]) / "hello.py"
                path.write_text(path.read_text(encoding="utf-8") + f"# worker {calls(backend, role='worker')}\n",
                                encoding="utf-8")
                return
            if kwargs["kind"] != "review":
                return
            number = calls(backend, kind="review")
            new = [finding(f"r{number}-{index}") for index in range(20)] + [finding("dup")]
            if number in (1, 3):
                set_review(result, new)
            elif number == 2:
                result.update(findings=new)
            elif number == 5:
                # The second batch of attempt 4 reports nothing new: every old finding in it stays open.
                for row in result["finding_dispositions"].values():
                    row.update(status="open", evidence=["still wrong on this candidate"])
                set_review(result, [])

        def during(backend, kwargs, packet):
            if kwargs["kind"] == "review" and calls(backend, kind="review") in (4, 5):
                run = read_json(Path(kwargs["run_path"]))
                seen[f"review {calls(backend, kind='review')}"] = {
                    "rows": len(packet["required_findings"]), "pending": run["pending_task"]["attempt"],
                    "records": len(run["review_history"]["greet"]), "record": record_during(kwargs)}
            if kwargs["role"] == "worker" and calls(backend, role="worker") == 5:
                seen["worker 5"] = record_during(kwargs)

        backend = ScriptedBackend(script)
        backend.before_result = during
        result = self.engine(backend).start("Implement greet", read_json(ROOT / "examples" / "plan.json"))
        self.assertEqual(result["status"], "completed")
        history = result["review_history"]["greet"]
        self.assertEqual([(record["attempt"], review_approved(record["review"])) for record in history],
                         [(1, False), (2, False), (3, False), (4, True), (4, False), (5, True), (5, True)])
        sources = [record["review_source"]["dispatch_id"] for record in history]
        first, second = seen["review 4"], seen["review 5"]
        # The second batch runs after the first one's approval was registered, in the same reviewing stage.
        self.assertEqual((first["rows"], first["pending"], first["records"]), (60, 4, 3))
        self.assertEqual((second["rows"], second["pending"], second["records"]), (3, 4, 4))
        rejected = [(n, "rejected") for n in (1, 2, 3)]
        self.assertEqual(outcomes(first["record"]), rejected + [(4, "reviewing")])
        self.assertEqual(first["record"]["attempts"][-1]["reviews"], [])
        # The approving first batch concludes nothing: attempt 4 stays in review with it.
        self.assertEqual(outcomes(second["record"]), rejected + [(4, "reviewing")])
        self.assertEqual([(item["review_dispatch_id"], item["approved"]) for item in second["record"]["attempts"][-1]["reviews"]],
                         [(sources[3], True)])
        # The rejecting second batch concludes attempt 4, once, with both batches; attempt 5 is the next row.
        self.assertEqual(outcomes(seen["worker 5"]), rejected + [(4, "rejected"), (5, "running")])
        self.assertEqual([(item["batch"], item["review_dispatch_id"], item["approved"]) for item in seen["worker 5"]["attempts"][3]["reviews"]],
                         [(1, sources[3], True), (2, sources[4], False)])
        rows = status_summary(result)["rework"]["tasks"]["greet"]["attempts"]
        self.assertEqual([(row["attempt"], row["outcome"]) for row in rows], rejected + [(4, "rejected"), (5, "approved")])
        self.assertEqual([[item["approved"] for item in row["reviews"]] for row in rows[3:]], [[True, False], [True, True]])


if __name__ == "__main__":
    unittest.main()
