"""Rejecting a judged first plan and rescheduling through the normal lifecycle."""
from pathlib import Path
from unittest.mock import patch

from harness import planning
from harness.planning import DECIDE_KEY
from harness.util import HarnessError, read_json, write_json
from test_harness import (RepoCase, crash_after_save, crash_point, refused_by_cli, run_cli,
                          scratch, walk_exit)
from test_runtime_changes import ScriptedBackend, decided, trigger_kind


class InitialPlanRejectionTests(RepoCase):
    def prepare(self, change=None):
        backend = ScriptedBackend(change)
        runtime = self.engine(backend)
        pending = runtime.start("Implement greet", pause_after_plan=True)
        return runtime, backend, pending

    def rejection(self, pending, reason):
        path = scratch(self) / "rejection.json"
        write_json(path, {"request_id": pending["stop"]["source"]["request_id"], "reason": reason})
        return path

    def test_three_model_plans_keep_reasons_in_order_until_publication(self):
        def model(backend, kwargs, packet, result):
            match trigger_kind(kwargs, packet):
                case "plan":
                    result["new_tasks"][0]["description"] = f"Greet implementation {len(backend.calls)}"
                    if len(backend.calls) == 3:
                        result["new_tasks"].append({
                            **result["new_tasks"][0], "id": "document", "title": "Document greet",
                            "description": "Explain greet in usage.txt", "allowed_paths": ["usage.txt"],
                        })
                case "task":
                    decided(result, "ask", reason="Which documentation example should I include?")

        runtime, backend, first = self.prepare(model)
        ident = first["id"]
        state_path = runtime.directory / "state.json"
        first_id = first["stop"]["source"]["request_id"]
        receipt = first["commander_receipts"][DECIDE_KEY]
        original = Path(receipt["artifact"]).read_bytes()

        constraint = scratch(self) / "constraint.json"
        write_json(constraint, {"task_id": "greet", "summary": "Keep the interface."})
        before = state_path.read_bytes()
        notice = refused_by_cli(self, backend, ["constrain", ident, str(constraint)],
                               ("invalid_input", "run_state"), 2)
        self.assertEqual((notice["data"]["stage"], notice["source"]["task_id"]), ("plan_unpublished", "greet"))
        self.assertEqual(state_path.read_bytes(), before)
        self.assertFalse((runtime.directory / "task-constraints").exists())

        candidate = runtime.worktree / "test_hello.py"
        unchanged = candidate.read_bytes()
        candidate.write_bytes(unchanged + b"\n# owner edit\n")
        rejected = self.rejection(first, "Keep the same API.")
        changed = refused_by_cli(self, backend, ["resume", ident, "--reject-request", str(rejected)],
                                 ("workspace_mismatch", "candidate_changed"), 1)
        self.assertEqual(changed["source"]["dispatch_id"], receipt["dispatch_id"])
        self.assertEqual((state_path.read_bytes(), len(backend.calls)), (before, 1))
        self.assertFalse((runtime.directory / "proposal-rejections").exists())
        candidate.write_bytes(unchanged)

        second = walk_exit(self, runtime.directory, ("plan_approval", "initial_plan"), backend=backend,
                           choose=2, fill={"FILE": rejected},
                           expect_status="awaiting_approval")
        self.assertEqual((len(backend.calls), second["agent_dispatches"]), (2, 2))
        self.assertEqual(Path(receipt["artifact"]).read_bytes(), original)
        self.assertNotEqual(second["stop"]["source"]["request_id"], first_id)
        before = state_path.read_bytes()
        stale = refused_by_cli(self, backend, ["resume", ident, "--approve-plan", first_id],
                               ("invalid_input", "stale_request"), 2)
        self.assertEqual(stale["source"]["request_id"], first_id)
        self.assertEqual(state_path.read_bytes(), before)

        second_receipt = second["commander_receipts"][DECIDE_KEY]
        second_reason = "Include a usage example."
        third = self.engine(backend).resume(ident, reject_request=self.rejection(second, second_reason))
        expected = []
        for pending, source, reason in ((first, receipt, "Keep the same API."), (second, second_receipt, second_reason)):
            dispatch = next(entry for entry in third["dispatches"] if entry["id"] == source["dispatch_id"])
            rejection = dispatch["proposal_rejection"]
            expected.append({
                "request_id": pending["stop"]["source"]["request_id"], "kind": "initial_plan",
                "dispatch_id": source["dispatch_id"], "artifact": source["artifact"],
                "artifact_digest": source["artifact_digest"], "reason": reason,
                "rejection_artifact": rejection["artifact"], "rejection_artifact_digest": rejection["artifact_digest"],
            })
        self.assertEqual(backend.calls[1]["packet"]["rejected_proposals"], expected[:1])
        self.assertEqual(backend.calls[2]["packet"]["rejected_proposals"], expected)
        self.assertEqual((len(backend.calls), third["agent_dispatches"]), (3, 3))
        self.assertEqual(third["status"], "awaiting_approval")

        new_id = third["stop"]["source"]["request_id"]
        published = self.engine(backend).resume(ident, approve_plan=new_id, no_dispatch=True)
        self.assertEqual((published["status"], published["agent_dispatches"], published["plan_approvals"]),
                         ("paused", 3, [new_id]))
        returned = read_json(Path(third["commander_receipts"][DECIDE_KEY]["artifact"]))
        self.assertEqual(published["original_tasks"], returned["new_tasks"])
        self.assertEqual(published["original_tasks"][0]["id"], "greet")
        self.assertEqual((published["task_constraints"], published["attempts"], published["limit_raises"]), ([], {}, []))
        code, detail = run_cli(self, backend, ["constrain", ident, str(constraint)])
        self.assertEqual(code, 0, detail)
        refused_by_cli(self, backend, ["resume", ident], ("operator_decision", "answer_required"), 3)
        next_decision = backend.calls[3]
        self.assertEqual(next_decision["packet"]["trigger"]["kind"], "task")
        self.assertNotIn("rejected_proposals", next_decision["packet"])

    def test_rejection_file_before_save_is_reused_on_retry(self):
        runtime, backend, first = self.prepare()
        ident = first["id"]
        state_path = runtime.directory / "state.json"
        reject = self.rejection(first, "Revise the implementation plan.")
        resumed = self.engine(backend)
        crash, die = crash_point(resumed)
        original_write = planning.write_json

        def write_then_die(path, value):
            original_write(path, value)
            if path.parent.name == "proposal-rejections":
                die()

        with crash, patch.object(planning, "write_json", side_effect=write_then_die), self.assertRaises(KeyboardInterrupt):
            resumed.resume(ident, reject_request=reject)
        files = list((runtime.directory / "proposal-rejections").iterdir())
        self.assertEqual(len(files), 1)
        self.assertEqual(read_json(state_path)["commander_receipts"], first["commander_receipts"])
        self.assertEqual(self.engine(backend).resume(ident)["stop"], first["stop"])
        self.assertEqual(len(backend.calls), 1)

        paused = self.engine(backend).resume(ident, reject_request=reject, no_dispatch=True)
        self.assertEqual((paused["status"], paused["commander_receipts"], paused["agent_dispatches"]), ("paused", {}, 1))
        self.assertNotIn("stop", paused)
        self.assertEqual(list((runtime.directory / "proposal-rejections").iterdir()), files)
        self.assertEqual(paused["dispatches"][0]["proposal_rejection"]["artifact"], str(files[0]))

        before = state_path.read_bytes()
        refused_by_cli(self, backend, ["resume", ident, "--reject-request", str(reject)],
                       ("invalid_input", "stale_request"), 2)
        self.assertEqual(state_path.read_bytes(), before)
        replanned = self.engine(backend).resume(ident)
        self.assertEqual((replanned["status"], replanned["agent_dispatches"]), ("awaiting_approval", 2))
        self.assertEqual(backend.calls[-1]["packet"]["rejected_proposals"][0]["reason"],
                         "Revise the implementation plan.")

    def test_rejection_committed_before_crash_never_restores_approval_stop(self):
        runtime, backend, first = self.prepare()
        ident = first["id"]
        resumed = self.engine(backend)
        crash, fired = crash_after_save(resumed, lambda run: "proposal_rejection" in run["dispatches"][0])
        with crash, self.assertRaises(KeyboardInterrupt):
            resumed.resume(ident, reject_request=self.rejection(first, "Choose a different plan."))
        self.assertTrue(fired["fired"])
        after = read_json(runtime.directory / "state.json")
        self.assertEqual((after["status"], after["commander_receipts"], after["plan_history"], len(backend.calls)),
                         ("planning", {}, [], 1))
        self.assertNotIn("stop", after)
        replanned = self.engine(backend).resume(ident)
        self.assertEqual((replanned["status"], replanned["agent_dispatches"]), ("awaiting_approval", 2))
        self.assertEqual(backend.calls[-1]["packet"]["rejected_proposals"][0]["request_id"],
                         first["stop"]["source"]["request_id"])

    def test_crash_after_archive_allows_replay_or_rejection_of_approved_draft(self):
        for retry in (False, True):
            with self.subTest(retry=retry):
                runtime, backend, first = self.prepare()
                ident = first["id"]
                request_id = first["stop"]["source"]["request_id"]
                reject = self.rejection(first, "Replace the approved draft.")
                resumed = self.engine(backend)
                crash, die = crash_point(resumed)
                original_write = resumed.services.planning.write_plan

                def prewrite_then_die(*args):
                    original_write(*args)
                    die()

                with crash, patch.object(resumed.services.planning, "write_plan", side_effect=prewrite_then_die):
                    with self.assertRaises(KeyboardInterrupt):
                        resumed.resume(ident, approve_plan=request_id, no_dispatch=True)

                plan = runtime.directory / "plans" / "revision-0.json"
                contents = plan.read_bytes()
                resumed = self.engine(backend)
                crash, die = crash_point(resumed)
                original_replace = planning.os.replace

                def archive_then_die(source, target):
                    original_replace(source, target)
                    if Path(target).parent.name == "rejected":
                        die()

                with crash, patch.object(planning.os, "replace", side_effect=archive_then_die):
                    with self.assertRaises(KeyboardInterrupt):
                        resumed.resume(ident, reject_request=reject)

                self.assertFalse(plan.exists())
                files = list((plan.parent / "rejected").iterdir())
                self.assertEqual([p.read_bytes() for p in files], [contents])
                saved = read_json(runtime.directory / "state.json")
                self.assertEqual((saved["plan_approvals"], saved["commander_receipts"], len(backend.calls)),
                                 ([request_id], first["commander_receipts"], 1))
                self.assertIsNone(saved["dispatches"][0].get("proposal_rejection"))

                if retry:
                    replanned = self.engine(backend).resume(ident, reject_request=reject)
                    self.assertEqual((replanned["status"], replanned["agent_dispatches"], replanned["plan_approvals"]),
                                     ("awaiting_approval", 2, [request_id]))
                    self.assertNotEqual(replanned["stop"]["source"]["request_id"], request_id)
                    self.assertEqual(backend.calls[-1]["packet"]["rejected_proposals"][0]["request_id"], request_id)
                    self.assertFalse(plan.exists())
                else:
                    published = self.engine(backend).resume(ident, no_dispatch=True)
                    self.assertEqual((published["status"], published["plan_approvals"], len(backend.calls)),
                                     ("paused", [request_id], 1))
                    self.assertEqual(plan.read_bytes(), contents)
                self.assertEqual(list((plan.parent / "rejected").iterdir()), files)
