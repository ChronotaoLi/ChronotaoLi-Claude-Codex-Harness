import copy
from pathlib import Path
from unittest.mock import patch

from harness import stops
from harness.util import EvidenceError, HarnessError, read_json, write_json
import harness.worker_receipts as worker_receipts_module
from test_harness import assert_stop, ROOT, RepoCase, approve_first_plan, crash_after_save, decide_bound
from test_runtime_changes import ScriptedBackend, decided, trigger_kind


class CommanderReceiptTests(RepoCase):
    def plan(self, multiple=False):
        plan = read_json(ROOT / "examples" / "plan.json")
        if multiple:
            plan["tasks"].append({**copy.deepcopy(plan["tasks"][0]), "id": "other"})
        return plan

    @staticmethod
    def block_worker(backend, kwargs, packet, result):
        if kwargs["role"] == "worker":
            result.update(status="blocked", blocker_kind="task", blockers=["Plan a prerequisite"])

    def interrupt_result(self, engine, kind, plan=None, **start_kwargs):
        interrupted = False

        def interrupt(path, value):
            nonlocal interrupted
            write_json(path, value)
            if (not interrupted and Path(path).name == "returned-result.json"
                    and engine.run["dispatches"][-1]["kind"] == kind):
                interrupted = True
                raise KeyboardInterrupt()

        with patch("harness.dispatch.write_json", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", plan, **start_kwargs)
        self.assertTrue(interrupted)
        return read_json(engine.directory / "state.json")

    def interrupt_bound(self, engine, plan=None, **start_kwargs):
        """The controller dies right after the returned decide original is bound by digest."""
        crash, state = crash_after_save(engine, decide_bound)
        with crash, self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", plan, **start_kwargs)
        self.assertTrue(state["fired"])
        saved = read_json(engine.directory / "state.json")
        self.assertIn("artifact_digest", saved["commander_receipts"]["commander:decide:run"])
        return saved

    def test_plan_atomic_result_write_recovers_original_plan_with_no_budget_left(self):
        self.config.data["runtime"]["max_agent_dispatches"] = 1
        backend = ScriptedBackend()
        engine = self.engine(backend)
        saved = self.interrupt_result(engine, "decide", pause_after_plan=True)
        receipt = saved["commander_receipts"]["commander:decide:run"]
        self.assertNotIn("artifact_digest", receipt)
        calls = copy.deepcopy(backend.calls)
        result = self.engine(backend).resume(saved["id"])
        self.assertEqual(result["status"], "awaiting_approval")
        self.assertEqual(result["agent_dispatches"], 1)
        self.assertEqual(backend.calls, calls)
        self.assertEqual(result["tasks"], [])
        self.assertEqual(result["commander_receipts"]["commander:decide:run"]["dispatch_id"], receipt["dispatch_id"])
        result = approve_first_plan(self.engine(backend), result["id"], no_dispatch=True)
        self.assertEqual(result["commander_receipts"], {})
        self.assertEqual(result["tasks"], read_json(Path(receipt["artifact"]))["new_tasks"])

    def test_ask_atomic_result_write_and_repeated_resume_never_reroll(self):
        backend = ScriptedBackend(self.block_worker)
        engine = self.engine(backend)
        saved = self.interrupt_result(engine, "decide", self.plan())
        calls = copy.deepcopy(backend.calls)
        for _ in range(2):
            resumed = self.engine(backend)
            with self.assertRaises(HarnessError) as caught:
                resumed.resume(saved["id"])
            assert_stop(self, caught.exception, "operator_decision", "answer_required",
                        data={"request_kind": "commander"},
                        source={"request_id": resumed.run["decision_requests"][0]["id"], "task_id": "greet"})
            self.assertEqual(backend.calls, calls)
            self.assertEqual(len(resumed.run["decision_requests"]), 1)
            self.assertEqual(sum(resumed.run["attempts"].values()), 1)
        self.assertEqual(resumed.run["commander_receipts"], {})

    def test_bound_plan_recovery_keeps_original_result(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        saved = self.interrupt_bound(engine, pause_after_plan=True)
        receipt = saved["commander_receipts"]["commander:decide:run"]
        original = Path(receipt["artifact"]).read_bytes()
        result = self.engine(backend).resume(saved["id"])
        self.assertEqual(len(backend.calls), 1)
        self.assertEqual(result["status"], "awaiting_approval")
        self.assertEqual(result["tasks"], [])
        self.assertEqual(result["commander_receipts"]["commander:decide:run"]["dispatch_id"], receipt["dispatch_id"])
        result = approve_first_plan(self.engine(backend), result["id"], no_dispatch=True)
        self.assertEqual(result["commander_receipts"], {})
        self.assertEqual(result["tasks"], read_json(Path(receipt["artifact"]))["new_tasks"])
        self.assertEqual(Path(receipt["artifact"]).read_bytes(), original)

    def test_bound_ask_recovers_question_before_explicit_fresh_request(self):
        backend = ScriptedBackend(self.block_worker)
        engine = self.engine(backend)
        saved = self.interrupt_bound(engine, self.plan())
        receipt = saved["commander_receipts"]["commander:decide:run"]
        original = Path(receipt["artifact"]).read_bytes()
        calls = copy.deepcopy(backend.calls)
        resumed = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            resumed.resume(saved["id"])
        assert_stop(self, caught.exception, "operator_decision", "answer_required",
                    data={"request_kind": "commander"},
                    source={"request_id": resumed.run["decision_requests"][0]["id"], "task_id": "greet"})
        self.assertEqual(backend.calls, calls)
        asked = read_json(engine.directory / "state.json")
        self.assertEqual(asked["agent_dispatches"], resumed.run["agent_dispatches"])
        self.assertEqual(len(asked["decision_requests"]), 1)
        answer = self.repo / "continue-decision.json"
        write_json(answer, {"schema_version": 1, "request_id": asked["decision_requests"][0]["id"],
                            "task_id": "greet", "decision": "continue", "summary": "Decide again with this answer"})
        # The demo commander asks again about the same blocker: a fresh request, not a replay.
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(saved["id"], operator_decision=answer)
        final = read_json(engine.directory / "state.json")
        assert_stop(self, caught.exception, "operator_decision", "answer_required",
                    data={"request_kind": "commander"},
                    source={"request_id": final["decision_requests"][-1]["id"], "task_id": "greet"})
        decisions = [d for d in final["dispatches"] if d["kind"] == "decide"]
        self.assertEqual(len(decisions), 2)
        self.assertEqual(len({d["id"] for d in decisions}), 2)
        self.assertEqual(len(final["decision_requests"]), 2)
        self.assertEqual(Path(receipt["artifact"]).read_bytes(), original)

    def test_selection_result_recovers_and_persists_until_worker_invocation(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        saved = self.interrupt_result(engine, "decide", self.plan(multiple=True))
        resumed = self.engine(backend)
        original = worker_receipts_module.write_json

        def deny_worker(path, value):
            # Worker input publication fails: local preparation, before any budget.
            if path.name == "packet.json":
                raise OSError(28, "No space left on device")
            return original(path, value)

        with patch.object(worker_receipts_module, "write_json", deny_worker):
            with self.assertRaises(HarnessError) as caught:
                resumed.resume(saved["id"])
            assert_stop(self, caught.exception, "runtime_failure", "io",
                        data={"error_type": "OSError"})
        self.assertEqual(resumed.run["commander_receipts"], {})
        self.assertIn("pending_directive", resumed.run)
        self.assertEqual(resumed.run["attempts"], {})
        result = self.engine(backend).resume(saved["id"], step=True)
        self.assertEqual(result["status"], "paused")
        self.assertEqual(sum(c["kind"] == "decide" for c in backend.calls), 1)
        self.assertNotIn("pending_directive", result)

    def test_returned_identity_error_is_judged_invalid_and_redone_once(self):
        def invalid(backend, kwargs, packet, result):
            if trigger_kind(kwargs, packet) == "plan":
                result["dispatch_id"] = "unrelated-dispatch"

        backend = ScriptedBackend(invalid)
        engine = self.engine(backend)
        saved = self.interrupt_result(engine, "decide")
        calls = len(backend.calls)
        resumed = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            resumed.resume(saved["id"])
        assert_stop(self, caught.exception, "invalid_output", "redo_exhausted",
                    data={"role": "commander"},
                    source={"task_id": "run", "dispatch_id": resumed.run["dispatches"][-1]["id"]})
        # The returned original is judged without a new call; only its redo is new.
        self.assertEqual(len(backend.calls), calls + 1)
        first, second = [d for d in resumed.run["dispatches"] if d.get("kind") == "decide"]
        self.assertEqual((first["status"], second["status"]), ("invalid", "invalid"))
        self.assertEqual(second["retry_of"], first["id"])
        self.assertIn("dispatch_id", first["error"])
        self.assertEqual(resumed.run["tasks"], [])

    def test_digest_bound_result_cannot_be_modified_or_deleted_for_new_plan(self):
        for mode in ("changed", "missing"):
            with self.subTest(mode=mode):
                backend = ScriptedBackend()
                engine = self.engine(backend)
                saved = self.interrupt_bound(engine, pause_after_plan=True)
                receipt = saved["commander_receipts"]["commander:decide:run"]
                artifact = Path(receipt["artifact"])
                if mode == "missing":
                    artifact.unlink()
                else:
                    value = read_json(artifact)
                    value["new_tasks"][0]["description"] = "A different plan"
                    write_json(artifact, value)
                retained = None if mode == "missing" else artifact.read_bytes()
                calls = copy.deepcopy(backend.calls)
                with self.assertRaises(HarnessError) as caught:
                    self.engine(backend).resume(saved["id"])
                self.assertIsInstance(caught.exception, EvidenceError)
                stop = stops.of(caught.exception)
                self.assertEqual((stop["kind"], stop["reason"]), ("evidence", "runtime_integrity"))
                self.assertEqual(stop["source"], {key: receipt[key] for key in
                                                  ("artifact", "artifact_digest", "dispatch_id")})
                if mode == "missing":
                    self.assertFalse(artifact.exists())
                else:
                    self.assertEqual(artifact.read_bytes(), retained)
                self.assertEqual(read_json(engine.directory / "state.json")["commander_receipts"],
                                 saved["commander_receipts"])
                self.assertEqual(backend.calls, calls)

    def test_second_invalid_selection_stops_and_resume_is_a_new_request(self):
        def malformed(backend, kwargs, packet, result):
            if kwargs["role"] == "commander":
                result["instruction"] = " "

        backend = ScriptedBackend(malformed)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan(multiple=True))
        assert_stop(self, caught.exception, "invalid_output", "redo_exhausted",
                    data={"role": "commander"},
                    source={"task_id": "run", "dispatch_id": engine.run["dispatches"][-1]["id"]})
        self.assertEqual(len(backend.calls), 2)
        resumed = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            resumed.resume(engine.run["id"])
        assert_stop(self, caught.exception, "invalid_output", "redo_exhausted",
                    data={"role": "commander"},
                    source={"task_id": "run", "dispatch_id": resumed.run["dispatches"][-1]["id"]})
        selections = [d for d in resumed.run["dispatches"] if d.get("kind") == "decide"]
        self.assertEqual([d["status"] for d in selections], ["invalid"] * 4)
        self.assertEqual([d.get("retry_of") for d in selections],
                         [None, selections[0]["id"], None, selections[2]["id"]])
        self.assertEqual(resumed.run["attempts"], {})

    def test_malformed_task_blocker_reaches_the_commander_with_error_evidence(self):
        def malformed(backend, kwargs, packet, result):
            self.block_worker(backend, kwargs, packet, result)
            if kwargs["role"] == "worker":
                result["summary"] = " "
            if trigger_kind(kwargs, packet) == "task" and "output_error" in (packet["trigger"]["feedback"] or {}):
                decided(result, "ask", reason="The blocker could not be read; how should greet proceed?")

        self.config.data["runtime"]["max_attempts"] = 1
        backend = ScriptedBackend(malformed)
        engine = self.engine(backend)
        # An invalid task blocker spends its attempt; the exhausted budget stops before any decide.
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "budget", "task_attempts",
                    data={"used": 1, "limit": 1},
                    source={"task_id": "greet"})
        feedback = engine.run["feedback"]
        self.assertIn("output_error", feedback)
        self.assertTrue(Path(feedback["worker_artifact"]).is_file())
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"])
        assert_stop(self, caught.exception, "budget", "task_attempts",
                    data={"used": 1, "limit": 1},
                    source={"task_id": "greet"})
        self.assertEqual([c["kind"] for c in backend.calls], ["implement"])
        resumed = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            resumed.resume(engine.run["id"], **self.raise_resume_limits({"task_attempts.greet": 2}))
        assert_stop(self, caught.exception, "operator_decision", "answer_required",
                    data={"request_kind": "commander"},
                    source={"request_id": resumed.run["decision_requests"][-1]["id"], "task_id": "greet"})
        self.assertEqual([c["kind"] for c in backend.calls], ["implement", "decide"])
        seen = backend.calls[-1]["packet"]["trigger"]["feedback"]
        self.assertEqual((seen["worker_artifact"], seen["output_error"]), (feedback["worker_artifact"], feedback["output_error"]))
        self.assertEqual(sum(resumed.run["attempts"].values()), 1)

    def test_semantically_invalid_worker_is_not_routed_as_task_blocker(self):
        def invalid(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                result.update(status="completed", blocker_kind="task", blockers=["Inconsistent status"], summary=" ")

        engine = self.engine(ScriptedBackend(invalid))
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "budget", "task_attempts",
                    data={"used": self.config.data["runtime"]["max_attempts"], "limit": self.config.data["runtime"]["max_attempts"]},
                    source={"task_id": "greet"})
        workers = [d for d in engine.run["dispatches"] if d["role"] == "worker"]
        self.assertEqual({(d["status"], d["worker_receipt_consumed"]) for d in workers}, {("invalid", "result_rejected")})
        self.assertFalse(any("worker_outcome" in d for d in workers))
        self.assertEqual(engine.run["decision_requests"], [])

    def test_unreturned_plan_retry_uses_fresh_dispatch_and_cumulative_budget(self):
        def unavailable_once(backend, kwargs, packet, result):
            if len(backend.calls) == 1:
                raise HarnessError("commander service unavailable")

        self.config.data["runtime"]["max_agent_dispatches"] = 1
        backend = ScriptedBackend(unavailable_once)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", pause_after_plan=True)
        assert_stop(self, caught.exception, "provider_failure", "unknown",
                    data={"role": "commander", "provider": "codex"},
                    source={"dispatch_id": engine.run["dispatches"][-1]["id"], "task_id": "run"})
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"])
        assert_stop(self, caught.exception, "budget", "agent_dispatches",
                    data={"limit_key": "max_agent_dispatches", "used": 1, "limit": 1})
        self.assertEqual(len(backend.calls), 1)
        result = self.engine(backend).resume(engine.run["id"],
            **self.raise_resume_limits({"max_agent_dispatches": 2}))
        self.assertEqual(result["status"], "awaiting_approval")
        self.assertEqual(len(backend.calls), 2)
        self.assertEqual(result["agent_dispatches"], 2)
        identities = [entry["id"] for entry in result["dispatches"]]
        self.assertEqual(len(identities), len(set(identities)))

    def test_bound_request_cannot_change_schema_before_replay(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        saved = self.interrupt_bound(engine, pause_after_plan=True)
        receipt = saved["commander_receipts"]["commander:decide:run"]
        receipt["request"]["schema"]["additionalProperties"] = True
        write_json(engine.directory / "state.json", saved)
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(saved["id"])
        assert_stop(self, caught.exception, "evidence", "runtime_integrity",
                    source={"dispatch_id": receipt["dispatch_id"]})
        self.assertEqual(len(backend.calls), 1)

    def test_reverify_cannot_discard_returned_commander_question(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        verify = engine.services.verification.verify

        def failed_final(*args, **kwargs):
            if kwargs.get("whole_run"):
                return [{"command": {"cwd": ".", "argv": ["integration-check"]}, "exit_code": 1, "stdout": "",
                         "stderr": "Integration failed", "log": "integration.log", "timed_out": False}]
            return verify(*args, **kwargs)

        # The controller dies after the final-stage decide original is bound.
        crash, state = crash_after_save(engine, decide_bound)
        with patch.object(engine.services.verification, "verify", side_effect=failed_final), crash:
            with self.assertRaises(KeyboardInterrupt):
                engine.start("Implement greet", self.plan())
        self.assertTrue(state["fired"])
        calls = copy.deepcopy(backend.calls)
        before = (engine.directory / "state.json").read_bytes()
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"], reverify=True)
        assert_stop(self, caught.exception, "invalid_input", "run_state",
                    data={"status": "running"})
        self.assertEqual((engine.directory / "state.json").read_bytes(), before)
        resumed = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            resumed.resume(engine.run["id"])
        assert_stop(self, caught.exception, "operator_decision", "answer_required",
                    data={"request_kind": "commander", "reverify_available": True},
                    source={"request_id": resumed.run["decision_requests"][-1]["id"], "task_id": "final"})
        self.assertEqual(backend.calls, calls)
        self.assertEqual(resumed.run["decision_requests"][-1]["kind"], "commander")

    def test_resumed_invalid_review_records_its_error_and_is_redone(self):
        def invalid(backend, kwargs, packet, result):
            if kwargs["kind"] == "review":
                result["dispatch_id"] = "unrelated-dispatch"

        backend = ScriptedBackend(invalid)
        engine = self.engine(backend)
        saved = self.interrupt_result(engine, "review", self.plan())
        resumed = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            resumed.resume(saved["id"])
        assert_stop(self, caught.exception, "invalid_output", "redo_exhausted",
                    data={"role": "reviewer"},
                    source={"task_id": "greet", "dispatch_id": resumed.run["dispatches"][-1]["id"]})
        first, second = [d for d in resumed.run["dispatches"] if d.get("kind") == "review"]
        self.assertEqual((first["status"], second["status"]), ("invalid", "invalid"))
        self.assertEqual(second["retry_of"], first["id"])
        for entry in (first, second):
            self.assertIn("dispatch_id", entry["error"])

    def test_ask_request_file_interruption_registers_one_request_without_new_decide(self):
        backend = ScriptedBackend(self.block_worker)
        engine = self.engine(backend)
        stopped = False

        def interrupt_request_file(path, value):
            nonlocal stopped
            write_json(path, value)
            if not stopped and Path(path).parent.name == "decisions":
                stopped = True
                raise KeyboardInterrupt()

        with patch("harness.decisions.write_json", side_effect=interrupt_request_file):
            with self.assertRaises(KeyboardInterrupt):
                engine.start("Implement greet", self.plan())
        saved = read_json(engine.directory / "state.json")
        self.assertEqual(saved["decision_requests"], [])
        self.assertIn("commander:decide:run", saved["commander_receipts"])
        artifact = next((engine.directory / "decisions").glob("request_*.json"))
        written = artifact.read_bytes()
        calls = copy.deepcopy(backend.calls)
        resumed = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            resumed.resume(saved["id"])
        assert_stop(self, caught.exception, "operator_decision", "answer_required",
                    data={"request_kind": "commander"},
                    source={"request_id": read_json(artifact)["id"], "task_id": "greet"})
        self.assertEqual(backend.calls, calls)
        self.assertEqual(len(resumed.run["decision_requests"]), 1)
        self.assertEqual(resumed.run["decision_requests"][0]["artifact"], str(artifact))
        self.assertEqual(artifact.read_bytes(), written)
        self.assertEqual(resumed.run["commander_receipts"], {})
