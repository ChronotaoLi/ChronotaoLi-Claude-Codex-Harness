"""Role packets and final preflight account for the same authenticated waiver projection."""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from harness import finding_waivers, review_progress, stops
from harness.context import capacity_report, prompt_json
from harness.contracts import basis_error, review_sources
from harness.recovery import run_files
from harness.util import HarnessError, read_json
import test_harness as fixtures
import test_review_batches as batches
from test_runtime_changes import ScriptedBackend, finding, revised, set_review, trigger_kind


class FindingWaiverPacketTests(fixtures.RepoCase):
    def test_dispatch_clips_only_text_indexes_complete_rows_and_charges_the_final_estimate(self):
        self.config.data["runtime"]["max_attempts"] = 1
        quote = "g" * 300
        long_failure = finding(location="l" * 300, message="m" * 500,
                               basis={"kind": "goal", "ref": "", "quote": quote})
        rejected = [{**long_failure, "id": f"long-{index}"} for index in range(18)]
        rejected.extend([finding(id="short"), finding(id="requires-worker")])
        observed = []

        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                batches.touch(kwargs, backend)
            if kwargs["kind"] == "review" and len(batches.calls(backend, kind="review")) == 1:
                set_review(result, rejected)
            if kwargs["kind"] == "final_review":
                def capture(required, projected, budget):
                    observed.append((required, projected))
                    return capacity_report(required, projected, budget)

                with patch("harness.packets.capacity_report", side_effect=capture):
                    observed.append(engine.services.packets.final_context_capacity())

        backend = ScriptedBackend(change)
        initial = self.engine(backend)
        with self.assertRaises(HarnessError) as blocked:
            initial.start(quote, batches.plan())
        self.assertEqual(stops.of(blocked.exception)["reason"], "task_attempts")
        self.assertTrue(all("finding_waivers" not in call["packet"] for call in backend.calls))
        run_id = initial.run["id"]
        source, = initial.run["review_history"]["greet"]
        engine = self.engine(backend)

        def register(indexes, reason):
            return engine.waive(run_id, {"scope": "greet", "reason": reason, "findings": [
                {"review_dispatch_id": source["dispatch_id"], "finding_index": index} for index in indexes
            ]})["waiver"]

        reason = "允" * 4000
        registrations = [register(range(18), reason), register([18], "short")]
        result = engine.resume(run_id, **self.raise_resume_limits({"task_attempts.greet": 2}))
        self.assertEqual(result["status"], "completed")
        delivered = [call for call in backend.calls if "finding_waivers" in call["packet"]]
        self.assertEqual([call["kind"] for call in delivered], ["decide", "implement", "review", "final_review"])
        packet = delivered[-1]["packet"]
        inline = packet["finding_waivers"]
        index = packet["finding_waivers_index"]
        ref = packet["input_evidence_indexes"][index["input_index"]]
        raw = Path(ref["artifact"]).read_bytes()
        self.assertEqual(sha256(raw).hexdigest(), index["input_index"])
        self.assertEqual((index["count"], ref["count"]), (2, 2))
        full = read_json(Path(ref["artifact"]))["records"]
        for view, complete, registration in zip(inline, full, registrations):
            self.assertEqual(view["id"], registration["id"])
            self.assertEqual(complete["id"], registration["id"])
            self.assertEqual(view["scope"], "greet")
            self.assertEqual({key: complete[key] for key in finding_waivers.REFERENCES},
                             {key: registration[key] for key in finding_waivers.REFERENCES})
            for item, original in zip(view["findings"], complete["findings"]):
                statement = rejected[original["finding_index"]]
                self.assertEqual(original, {"review_dispatch_id": source["dispatch_id"],
                                            "finding_index": original["finding_index"],
                                            "label": statement["id"], **{
                                                key: statement[key] for key in ("location", "message", "basis")}})
                for key in ("review_dispatch_id", "finding_index", "label"):
                    self.assertEqual(item[key], original[key])
                self.assertEqual({key: item["basis"][key] for key in ("kind", "ref")},
                                 {key: original["basis"][key] for key in ("kind", "ref")})
        self.assertEqual(full[0]["reason"], reason)
        self.assertIs(inline[0]["details_truncated"], True)
        self.assertEqual(inline[1], {key: value for key, value in full[1].items() if key not in finding_waivers.REFERENCES})
        findings = inline[0]["findings"]
        share = len(inline[0]["reason"])
        self.assertEqual(inline[0]["reason"], reason[:share])
        for item in findings:
            self.assertEqual((item["location"], item["message"], item["basis"]["quote"]),
                             (long_failure["location"][:share], long_failure["message"][:share], quote[:share]))

        def total(rows):
            return sum(len(row["reason"]) + sum(len(item["location"]) + len(item["message"])
                       + len(item["basis"]["quote"]) for item in row["findings"]) for row in rows)

        self.assertLessEqual(total(inline), finding_waivers.WAIVER_CONTEXT_CHARS)
        self.assertGreater(total(inline) + 1 + 3 * len(findings), finding_waivers.WAIVER_CONTEXT_CHARS)
        for call in delivered:
            with self.subTest(kind=call["kind"]):
                self.assertEqual(call["packet"]["finding_waivers"], inline)
                self.assertEqual(call["packet"]["finding_waivers_index"], index)
        final_dispatch = next(row for row in result["dispatches"] if row.get("kind") == "final_review")
        self.assertIn(ref, final_dispatch["input_evidence"])
        frozen = review_progress.frozen_request(result, final_dispatch["id"], files=run_files(engine.context))
        self.assertEqual(frozen["input"]["packet"]["finding_waivers"], inline)
        self.assertIsNotNone(basis_error({"kind": "operator", "ref": inline[0]["id"],
                                         "quote": inline[0]["reason"]}, review_sources(frozen, None)))

        (required, projected), report = observed
        self.assertNotIn("finding_waivers", required["packet"])
        self.assertNotIn("finding_waivers_index", required["packet"])
        self.assertEqual(required["packet"].get("input_evidence_indexes", {}), {
            digest: value for digest, value in projected["packet"]["input_evidence_indexes"].items()
            if digest != index["input_index"]
        })
        for key in ("finding_waivers", "finding_waivers_index", "input_evidence_indexes"):
            self.assertEqual(projected["packet"][key], packet[key])
        self.assertEqual(report["required_chars"], len(prompt_json(required)))
        self.assertEqual(report["projected_chars"], len(prompt_json(projected)))
        report_path = engine.directory / "dispatches" / final_dispatch["id"] / "context-report.json"
        field_sizes = {tuple(row["path"]): row["chars"] for row in read_json(report_path)["field_sizes"]}
        self.assertEqual(field_sizes["packet", "finding_waivers"], len(prompt_json(inline)))

    def test_role_packets_filter_task_scope_and_keep_final_scope_visible(self):
        self.config.data["runtime"]["max_attempts"] = 1
        same = finding(id="shared-failure")
        rejected = [same, finding(id="still-required")]

        def change(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                batches.touch(kwargs, backend)
            elif kwargs["kind"] in ("review", "final_review"):
                calls = batches.calls(backend, kind=kwargs["kind"], task_id=result["task_id"])
                if len(calls) == 1:
                    set_review(result, rejected)
            elif trigger_kind(kwargs, packet) == "final":
                task = deepcopy(packet["original_tasks"][0])
                task.update(id="Final", title="Correct overall finding", depends_on=["greet"])
                revised(result, packet, "Correct the remaining overall finding", new_tasks=[task])

        backend = ScriptedBackend(change)
        initial = self.engine(backend)
        with self.assertRaises(HarnessError) as blocked:
            initial.start("Implement greet", batches.plan())
        self.assertEqual(stops.of(blocked.exception)["reason"], "task_attempts")
        run_id = initial.run["id"]

        def waive(scope, source):
            engine = self.engine(backend)
            return engine.waive(run_id, {"scope": scope, "reason": f"Allow one failure in {scope}", "findings": [
                {"review_dispatch_id": source["review_source"]["dispatch_id"], "finding_index": 0}
            ]})["waiver"]

        greet = waive("greet", initial.run["review_history"]["greet"][0])
        first_final = self.engine(backend)
        crash, reached = fixtures.crash_after_save(
            first_final, lambda run: (run.get("final_history") or [{}])[-1].get("status") == "rejected")
        with crash, self.assertRaises(KeyboardInterrupt):
            first_final.resume(run_id, **self.raise_resume_limits({"task_attempts.greet": 2}))
        self.assertTrue(reached["fired"])
        final = waive("final", first_final.run["final_history"][0])
        correction = self.engine(backend)
        with self.assertRaises(HarnessError) as blocked:
            correction.resume(run_id)
        self.assertEqual(stops.of(blocked.exception)["reason"], "task_attempts")
        final_task_source = correction.run["review_history"]["Final"][0]
        packets = correction.services.packets
        # Visibility of the final waiver leaves the identical task statement required.
        before = packets.runtime_packet({}, role="worker", kind="implement", task_id="Final")
        self.assertEqual([row["id"] for row in before["finding_waivers"]], [final["id"]])
        self.assertEqual([item["label"] for item in before["required_findings"]], ["shared-failure", "still-required"])
        self.assertEqual({item["review_dispatch_id"] for item in before["required_findings"]},
                         {final_task_source["dispatch_id"]})

        final_task = waive("Final", final_task_source)
        correction.load_run(run_id)

        for role, kind, task, expected in (
            ("commander", "decide", "run", [final_task, final]),
            ("worker", "implement", "greet", [greet, final]),
            ("worker", "implement", "Final", [final_task, final]),
            ("reviewer", "review", "Final", [final_task, final]),
            ("reviewer", "final_review", "final", [greet, final_task, final]),
        ):
            with self.subTest(role=role, kind=kind, task=task):
                packet = packets.runtime_packet({}, role=role, kind=kind, task_id=task)
                self.assertEqual([(row["id"], row["scope"]) for row in packet["finding_waivers"]],
                                 [(row["id"], row["scope"]) for row in expected])
                self.assertNotIn("finding_waivers_index", packet)

        repair = review_progress.repair_findings(correction.run, "Final", files=run_files(correction.context))
        self.assertEqual([item["label"] for item in repair], ["still-required"])
        finished = self.engine(backend).resume(
            run_id, **self.raise_resume_limits({"task_attempts.Final": 2}))
        final_calls = batches.calls(backend, kind="final_review")
        self.assertEqual(finished["status"], "completed")
        self.assertEqual([row["id"] for row in final_calls[-1]["packet"]["finding_waivers"]],
                         [greet["id"], final_task["id"], final["id"]])
        self.assertEqual([row["id"] for row in finished["finding_waivers"]], [greet["id"], final["id"], final_task["id"]])
