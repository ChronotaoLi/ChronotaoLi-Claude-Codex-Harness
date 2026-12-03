import copy
import json
import subprocess
import sys
from unittest.mock import patch

from harness import stops
from harness.adapters import CLIBackend, provider_usage
from harness.util import HarnessError, read_json
from test_harness import RepoCase, ROOT, assert_stop
from test_runtime_changes import set_review


# Exercise the actual synchronous adapter and engine with local subprocesses.
# These are representative CLI envelopes, not proof of a live model call.
FIXTURE_PROCESS = r'''
import json
import sys
from pathlib import Path

role, provider, directory, encoded, response = sys.argv[1:]
options, result = json.loads(encoded), json.loads(response)
sys.stdin.read()
job = Path(directory)
if role == "worker":
    Path("hello.py").write_text('def greet(name):\n    return f"Hello, {name}!"\n')
if options.get("invalid_result"):
    result.pop("status", None)
if provider == "claude":
    envelope = {"type": "result", "subtype": "success", "is_error": False,
                "structured_output": result,
                "total_cost_usd": 0.25, "num_turns": 3,
                "usage": {"input_tokens": 20, "output_tokens": 5,
                          "cache_creation_input_tokens": 10, "cache_read_input_tokens": 40}}
    envelope.update(options.get("envelope", {}))
    if options.get("missing_usage"):
        for field in ("total_cost_usd", "num_turns", "usage"):
            envelope.pop(field)
        # Model-generated text must never be interpreted as provider accounting.
        result["summary"] = json.dumps({"total_cost_usd": 999, "num_turns": 999,
                                      "usage": {"input_tokens": 999}})
    print("{truncated" if options.get("malformed") else json.dumps(envelope))
else:
    (job / "response.json").write_text(json.dumps(result))
    events = options.get("events", [
        {"type": "turn.started"},
        {"type": "item.completed", "usage": {"input_tokens": 999999}},
        {"type": "turn.completed", "usage": {
            "input_tokens": 100, "cached_input_tokens": 60, "output_tokens": 20}}])
    for event in events:
        print(json.dumps(event))
sys.exit(options.get("exit_code", 0))
'''


class FixtureCLIBackend(CLIBackend):
    def __init__(self, config, state, options=None):
        super().__init__(config, state)
        self.options = options or {}
        self.calls = []

    def command(self, role, model, cwd, job, schema, run_path):
        self.calls.append({"role": role, "model": copy.deepcopy(model), "dispatch_id": job.name})
        result = {key: schema["properties"][key]["enum"][0] for key in ("task_id", "dispatch_id")}
        if role == "worker":
            result.update(status="completed", summary="Implemented greet", evidence=["hello.py"],
                          blockers=[], blocker_kind="none", proposed_memories=[],
                          commit_message={"subject": "Implement greet", "body": ""})
        else:
            set_review(result, [], summary="Checked greeting", approved_memory_keys=[])
        return [sys.executable, "-c", FIXTURE_PROCESS, role, model["cli"], str(job),
                json.dumps(self.options.get(role, {})), json.dumps(result)]


class ProviderUsageTests(RepoCase):
    def plan(self):
        return read_json(ROOT / "examples" / "plan.json")

    def backend(self, options=None):
        return FixtureCLIBackend(self.config, self.repo / ".harness", options)

    def events(self, engine):
        return [event for line in (engine.directory / "events.jsonl").read_text().splitlines()
                if (event := json.loads(line))["event"] == "dispatch_finished"]

    def test_completed_dispatches_keep_provider_usage_and_completed_resume_does_not_duplicate(self):
        backend = self.backend()
        engine = self.engine(backend)
        result = engine.start("Implement greet", self.plan())
        self.assertEqual(result["status"], "completed")
        worker = next(entry for entry in result["dispatches"] if entry["role"] == "worker")
        self.assertEqual(worker["provider_usage"], {
            "provider": "claude", "reported_cost_usd": 0.25,
            "num_turns": 3, "tokens": {"input_tokens": 20, "output_tokens": 5,
                                      "cache_creation_input_tokens": 10, "cache_read_input_tokens": 40}})
        reviews = [entry for entry in result["dispatches"] if entry["role"] == "reviewer"]
        self.assertEqual(len(reviews), 2)
        for entry in reviews:
            self.assertEqual(entry["provider_usage"], {
                "provider": "codex", "completed_turns": 1,
                "tokens": {"input_tokens": 100, "cached_input_tokens": 60, "output_tokens": 20}})
        events = self.events(engine)
        self.assertEqual(len(events), 3)
        by_id = {entry["id"]: entry for entry in result["dispatches"]}
        for event in events:
            self.assertEqual(event["provider_usage"], by_id[event["dispatch_id"]]["provider_usage"])
        calls = copy.deepcopy(backend.calls)
        resumed = self.engine(backend).resume(result["id"])
        self.assertEqual(resumed["dispatches"], result["dispatches"])
        self.assertEqual(self.events(engine), events)
        self.assertEqual(backend.calls, calls)
        self.assertEqual([call["model"] for call in calls], [self.config.role(call["role"]) for call in calls])
        self.assertEqual(len({call["dispatch_id"] for call in calls}), len(calls))

    def test_claude_invocation_has_one_output_mode_and_no_version_probe(self):
        from test_worker_return_recovery import stub_provider_clis
        from harness.quota import CLAUDE_ARGV
        clis = stub_provider_clis(self)
        original, probes = subprocess.run, []

        def recording(argv, *args, **kwargs):
            if isinstance(argv, (list, tuple)) and list(argv[1:2]) == ["--version"]:
                probes.append(list(argv))
            return original(argv, *args, **kwargs)
        with patch.object(subprocess, "run", recording):
            result = self.engine(self.backend()).start("Implement greet", self.plan())
        self.assertEqual(result["status"], "completed")
        self.assertEqual(probes, [])
        # The only claude processes by PATH are quota probes (no model call, no --version).
        self.assertEqual([call for call in clis.all() if call.get("version")], [])
        self.assertEqual({tuple(call["argv"]) for call in clis.probes("claude")}, {CLAUDE_ARGV[1:]})
        worker = next(entry for entry in result["dispatches"] if entry["role"] == "worker")
        self.assertNotIn("source", worker["provider_usage"])
        job = self.repo / ".harness" / "runs" / result["id"] / "dispatches" / worker["id"]
        self.assertTrue((job / "process.stdout").is_file())
        self.assertEqual([path.name for path in job.iterdir()
                          if path.name == "capture-manifest.json" or path.name.startswith("stream-")], [])

    def test_success_terminal_with_nonzero_exit_is_never_accepted(self):
        """The adapter refuses a non-zero exit; the immediate judgment then finds an unsealed result."""
        from test_worker_return_recovery import stub_provider_clis
        stub_provider_clis(self)
        backend = self.backend({"worker": {"exit_code": 9}})
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "evidence", "unsealed_return",
                    source={"task_id": "greet", "dispatch_id": engine.run["dispatches"][-1]["id"]})
        worker = engine.run["dispatches"][-1]
        self.assertEqual((engine.run["stop"]["kind"], engine.run["stop"]["reason"]), ("evidence", "unsealed_return"))
        self.assertIn("worker CLI exit=9", worker["error"])  # the call's own failure stays on its entry
        job = engine.directory / "dispatches" / worker["id"]
        self.assertEqual(read_json(job / "process.stdout")["subtype"], "success")
        self.assertFalse((job / "response.json").exists())
        self.assertEqual((engine.run["accepted"], engine.run["attempts"]), ({}, {"greet": 1}))
        self.assertEqual([call["role"] for call in backend.calls], ["worker"])
        for _ in range(2):
            with self.assertRaises(HarnessError) as caught:
                self.engine(backend).resume(engine.run["id"])
            assert_stop(self, caught.exception, "evidence", "unsealed_return",
                        source={"task_id": "greet", "dispatch_id": worker["id"]})
        saved = read_json(engine.directory / "state.json")
        evidence = saved["dispatches"][-1]["worker_return_evidence"]
        self.assertEqual((evidence["state"], evidence["reason"]), ("returned", "non-error or ambiguous direct JSON output"))
        self.assertEqual((saved["accepted"], saved["attempts"]), ({}, {"greet": 1}))
        self.assertEqual(len(backend.calls), 1)

    def test_cli_failure_keeps_reported_usage_and_original_error(self):
        backend = self.backend({"worker": {"exit_code": 7, "envelope": {
            "is_error": True, "subtype": "error_max_turns"}}})
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "budget", "agent_turns",
                    data={"limit_key": "claude_max_turns_by_role.worker", "attempt_charged": True})
        saved = read_json(engine.directory / "state.json")
        entry = saved["dispatches"][-1]
        self.assertEqual(entry["status"], "failed")
        job = engine.directory / "dispatches" / entry["id"]
        self.assertEqual(read_json(job / "process.outcome.json")["exit_code"], 7)
        self.assertEqual(entry["provider_usage"]["reported_cost_usd"], 0.25)
        self.assertEqual(sum(saved["attempts"].values()), 1)
        self.assertEqual(saved["agent_dispatches"], 1)
        self.assertEqual(saved["accepted"], {})
        self.assertEqual(self.events(engine)[-1]["provider_usage"], entry["provider_usage"])

    def test_protocol_failure_still_records_usage_and_blocks_acceptance(self):
        # The fixture has no commander results: one attempt, so no selection is needed.
        self.config.data["runtime"]["max_attempts"] = 1
        engine = self.engine(self.backend({"worker": {"invalid_result": True}}))
        # An invalid result spends its attempt; the run stops at the limit.
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "budget", "task_attempts",
                    data={"limit": 1, "used": 1},
                    source={"task_id": "greet"})
        self.assertEqual(engine.run["accepted"], {})
        workers = [entry for entry in engine.run["dispatches"] if entry["role"] == "worker"]
        self.assertEqual(len(workers), 1)
        for worker in workers:
            self.assertEqual(worker["status"], "invalid")
            self.assertEqual(worker["provider_usage"]["num_turns"], 3)
        statuses = [event["status"] for event in self.events(engine) if event["role"] == "worker"]
        self.assertEqual(statuses, ["invalid"] * len(workers))

    def test_turn_limit_reason_survives_nonzero_exit_and_does_not_accept_candidate(self):
        backend = self.backend({"worker": {"exit_code": 1, "envelope": {
            "is_error": True, "subtype": "error_max_turns", "num_turns": 101,
            "errors": ["Reached maximum number of turns (100)"], "result": "MODEL_PRIVATE_BODY"}}})
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "budget", "agent_turns",
                    data={"limit_key": "claude_max_turns_by_role.worker", "limit_basis": "suggested",
                          "attempt_charged": True})
        self.assertIn("Reached maximum number of turns (100)", str(caught.exception))
        self.assertNotIn("MODEL_PRIVATE_BODY", str(caught.exception))
        worker = next(entry for entry in engine.run["dispatches"] if entry["role"] == "worker")
        self.assertEqual(worker["error"], str(caught.exception))
        job = engine.directory / "dispatches" / worker["id"]
        self.assertEqual(read_json(job / "process.outcome.json")["exit_code"], 1)
        self.assertEqual(engine.run["stop"], stops.of(caught.exception))
        self.assertEqual(engine.run["accepted"], {})
        self.assertEqual(engine.run["attempts"], {"greet": 1})
        self.assertEqual(len(backend.calls), 1)

    def test_reported_turn_count_does_not_override_success(self):
        self.config.data['runtime']['claude_max_turns'] = 100
        engine = self.engine(self.backend({"worker": {"envelope": {"num_turns": 256}}}))
        result = engine.start("Implement greet", self.plan())
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['attempts'], {'greet': 1})

    def test_large_cli_error_is_bounded_and_preserves_raw_evidence(self):
        for subtype in ('error_test', {'malformed': 'x' * 10000}):
            with self.subTest(subtype_type=type(subtype).__name__):
                backend = self.backend({"worker": {"exit_code": 9, "envelope": {
                    "is_error": True, "subtype": subtype, "errors": ['error\n' + 'x' * 3000] * 10}}})
                engine = self.engine(backend)
                with self.assertRaises(HarnessError) as caught:
                    engine.start("Implement greet", self.plan())
                assert_stop(self, caught.exception, "provider_failure", "invocation_failed",
                            data={"provider": "claude", "role": "worker", "exit_confirmed": True, "attempt_charged": True})
                self.assertLess(len(str(caught.exception)), 1500)
                job = engine.directory / 'dispatches' / engine.run['dispatches'][-1]['id']
                self.assertEqual(read_json(job / "process.outcome.json")["exit_code"], 9)
                self.assertEqual(len(read_json(job / 'process.stdout')['errors']), 10)
                self.assertEqual(engine.run['accepted'], {})

    def test_missing_and_invalid_metrics_remain_unknown_without_blocking_acceptance(self):
        # Strict JSON has no NaN: a non-finite cost would make the terminal undecodable.
        options = {"worker": {"envelope": {
            "total_cost_usd": "0.25", "num_turns": True,
            "usage": {"input_tokens": -1, "output_tokens": 0,
                      "cache_creation_input_tokens": "20", "cache_read_input_tokens": 2**64}}}}
        engine = self.engine(self.backend(options))
        result = engine.start("Implement greet", self.plan())
        worker = next(entry for entry in result["dispatches"] if entry["role"] == "worker")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(worker["provider_usage"], {
            "provider": "claude", "tokens": {"output_tokens": 0}})
        options["worker"] = {"missing_usage": True}
        engine = self.engine(self.backend(options))
        result = engine.start("Implement greet", self.plan())
        worker = next(entry for entry in result["dispatches"] if entry["role"] == "worker")
        self.assertEqual(result["status"], "completed")
        self.assertNotIn("provider_usage", worker)
        event = next(event for event in self.events(engine) if event["role"] == "worker")
        self.assertIsNone(event["provider_usage"])

    def test_receipt_resume_keeps_one_observation_for_the_existing_dispatch(self):
        backend = self.backend()
        engine = self.engine(backend)
        save = engine.context.save
        failed = []
        injected = OSError("ledger store unavailable")

        def fail_judged_review_save(*args, **kwargs):
            # The ledger commit that would record the judged review fails; the
            # bound receipt stays, and the dispatch still records its usage.
            entry = engine.run["dispatches"][-1] if engine.run["dispatches"] else {}
            if (not failed and entry.get("role") == "reviewer" and entry.get("status") == "completed"
                    and "artifact_digest" in engine.run["review_receipts"].get("reviewer:review:greet", {})):
                failed.append(True)
                raise injected
            return save(*args, **kwargs)

        with patch.object(engine.context, "save", side_effect=fail_judged_review_save):
            with self.assertRaises(OSError) as caught:
                engine.start("Implement greet", self.plan())
        self.assertIs(caught.exception, injected)
        self.assertTrue(failed)
        prior = copy.deepcopy(engine.run["dispatches"][-1])
        self.assertEqual(prior["role"], "reviewer")
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        entry = next(entry for entry in result["dispatches"] if entry["id"] == prior["id"])
        self.assertEqual(entry["provider_usage"], prior["provider_usage"])
        self.assertEqual(len(backend.calls), 3)
        self.assertEqual(len([event for event in self.events(engine) if event["dispatch_id"] == prior["id"]]), 1)

    def test_telemetry_errors_do_not_mask_cli_error_or_gate_acceptance(self):
        from test_worker_return_recovery import stub_provider_clis
        stub_provider_clis(self)
        # Exit 7 with truncated output is an invalid delivery, judged at once; one attempt allowed.
        self.config.data["runtime"]["max_attempts"] = 1
        engine = self.engine(self.backend({"worker": {"malformed": True, "exit_code": 7}}))
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "budget", "task_attempts",
                    data={"limit": 1, "used": 1},
                    source={"task_id": "greet"})
        worker = engine.run["dispatches"][-1]
        self.assertEqual((worker["worker_receipt_consumed"], worker["status"]), ("result_rejected", "invalid"))
        self.assertNotIn("provider_usage", worker)
        self.config.data["runtime"]["max_attempts"] = 5
        backend = self.backend()
        engine = self.engine(backend)
        original = engine.context.event

        def unavailable_event(event, **fields):
            if event == "dispatch_finished":
                raise OSError("telemetry event unavailable")
            return original(event, **fields)

        with patch("harness.dispatch.provider_usage", side_effect=OSError("telemetry read unavailable")), \
                patch.object(engine.context, "event", side_effect=unavailable_event):
            result = engine.start("Implement greet", self.plan())
        self.assertEqual(result["status"], "completed")
        self.assertEqual(sum(result["attempts"].values()), 1)

    def test_codex_totals_do_not_assume_missing_usage_fields_are_zero(self):
        options = {"reviewer": {"events": [
            {"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 20}},
            {"type": "turn.completed", "usage": {"input_tokens": 50, "cached_input_tokens": 40}},
            {"type": "turn.failed", "usage": {"input_tokens": 999999}}]}}
        engine = self.engine(self.backend(options))
        result = engine.start("Implement greet", self.plan())
        reviews = [entry for entry in result["dispatches"] if entry["role"] == "reviewer"]
        for entry in reviews:
            self.assertEqual(entry["provider_usage"], {
                "provider": "codex", "completed_turns": 2,
                "tokens": {"input_tokens": 150}})
            with patch("harness.adapters._USAGE_MAX_BYTES", 10):
                self.assertIsNone(provider_usage(engine.directory / "dispatches" / entry["id"], "codex"))
