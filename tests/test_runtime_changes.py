import copy
import hashlib
import json
import re
import sqlite3
import sys
from pathlib import Path

from acceptance_support import accept_now, acceptance_checkout
from harness import git, stops
from harness.adapters import DemoBackend
from harness.contracts import (REVIEW, WORK, envelope, review_approved, review_schema, review_sources, validate_review,
                               validate_work_bounds, validate_work_core)
from harness.util import HarnessError, read_json, write_json
from harness.versions import RUN_SCHEMA_VERSION
from test_harness import RepoCase, ROOT, assert_stop, interrupt_started_agent, approve_first_plan


ACCEPT_MESSAGE = {"subject": "Accept reviewed change", "body": ""}


def finding(severity="blocking", **fields):
    """One review finding from the defaults the test modules share; fields replace them.

    Its basis is a claim of the candidate's hello.py, a changed file of these fixtures' candidates."""
    return {"id": "edge-case", "severity": severity,
            "location": "hello.py:1", "message": "Inspect the acceptance edge case",
            "evidence": ["test_hello.py requires the greeting"],
            "basis": {"kind": "candidate", "ref": "hello.py", "quote": ""}, "suggestion": "", **fields}


# A basis no source holds: a blocking finding with it is invalid output, an advisory one keeps only its shape checked.
UNHELD_BASIS = {"kind": "task", "ref": "no-such-task", "quote": "an obligation no task states"}


def frozen_review_input(task_id, rows, *, changed_files=("hello.py",)):
    """The input a hand-written review dispatch froze: the mapping it delivered and the sources its bases are
    checked against, with the default finding's candidate file among the changed files."""
    packet = {"required_findings": copy.deepcopy(list(rows)), "goal": "", "changed_files": list(changed_files),
              "base_commit": "0" * 40}
    if task_id == "final":
        packet["original_tasks"] = []
    else:
        packet["task"] = {"id": task_id, "title": "", "description": "", "acceptance": []}
    return {"kind": "final_review" if task_id == "final" else "review", "rules": "", "role_skill": "",
            "packet": packet}


def validated_review(result, schema=REVIEW, **sources):
    """contracts.validate_review under a hand-written task review request (frozen_review_input): no base reads."""
    return validate_review(result, schema, review_sources({"input": frozen_review_input("t", [], **sources)}, None))


def error_paths(error):
    """The field path of each violation a review judgment's error names: they are joined by "；", each led by its path."""
    return re.findall(r"(?:^|；)(response(?:\.\w+|\[\d+\])*)", str(error))


def set_review(result, findings=None, **fields):
    """Give a reviewer output these findings (None keeps its own) and fields. A review has no verdict field:
    the runtime derives approval (no blocking finding and every finding_dispositions row resolved)."""
    if findings is not None:
        fields["findings"] = list(findings)
    result.update(fields)


def review_output(findings=(), **fields):
    """A reviewer output of only these findings and fields."""
    result = {}
    set_review(result, findings, **fields)
    return result


def frozen_review_request(job, task_id, rows):
    """Freeze a hand-written review dispatch's request as the dispatcher does; returns the entry's review_request.

    Every judgment of the dispatch's original reads this contract and mapping (review_progress.frozen_judgment).
    """
    request = Path(job) / "request.json"
    write_json(request, {"schema": envelope(review_schema(rows), task_id, Path(job).name),
                         "input": frozen_review_input(task_id, rows)})
    return {"artifact": str(request), "artifact_digest": hashlib.sha256(request.read_bytes()).hexdigest()}


def finding_key(packet, label, index=None):
    """The runtime key a dispatch received for the required finding with this label."""
    rows = [row for row in packet["required_findings"]
            if row["label"] == label and (index is None or row["finding_index"] == index)]
    assert len(rows) == 1, rows
    return rows[0]["key"]


def invalid_rejection(result):
    """An attributable but semantically invalid rejection: a blocking finding without evidence."""
    set_review(result, [finding(evidence=[])])


def validate_work_contract(result, schema=WORK, state_root=Path("/harness-test-state/.harness")):
    """Check a worker result's core contract as WorkerReceipts._finish judges it."""
    validate_work_core(result, schema, state_root)
    validate_work_bounds(result, schema)
    return result


DECIDE_EMPTY = {"selected_task": "", "instruction": "", "reason": "", "new_tasks": [], "updates": []}


def trigger_kind(kwargs, packet):
    """'plan', 'task' or 'final' for the commander's decide call; None for other roles."""
    return packet["trigger"]["kind"] if kwargs["role"] == "commander" else None


def decided(result, action, **fields):
    """Replace a decide result with one action; fields the action does not use stay empty."""
    for field in ("action", *DECIDE_EMPTY):
        result.pop(field, None)
    result.update(DECIDE_EMPTY, action=action, **fields)
    return result


def revised(result, packet, reason, new_tasks=(), updates=(), selected=None, instruction="Continue with the revised plan"):
    """A revise result; by default it selects the first new task whose dependencies are accepted,
    else the current task, else the first ready task."""
    trigger = packet["trigger"]
    if selected is None:
        accepted = set(packet.get("accepted", {}))
        fresh = [t["id"] for t in new_tasks if set(t["depends_on"]) <= accepted]
        selected = fresh[0] if fresh else (trigger.get("current_task") or (trigger.get("ready") or [""])[0])
    return decided(result, "revise", reason=reason, new_tasks=list(new_tasks), updates=list(updates),
                   selected_task=selected, instruction=instruction)


# A read-only prerequisite the built-in git query covers: a revision appending it needs no worker grant.
READ_ONLY = {"cwd": ".", "argv": ["git", "rev-parse", "HEAD"]}


def update(task, *, deps=(), paths=(), commands=()):
    """One revision update row: every field present (the contract requires them), unused ones empty."""
    return {"id": task["id"], "add_depends_on": list(deps), "add_allowed_paths": list(paths),
            "add_required_commands": [copy.deepcopy(command) for command in commands]}


def current_tasks(packet):
    """Rebuild the current plan from a decide packet's compact plan context (RULES' delta reading)."""
    tasks = copy.deepcopy(packet[packet.get("tasks_ref", packet.get("tasks_base_ref"))])
    by_id = {task["id"]: task for task in tasks}
    for row in packet.get("tasks_delta", {}).get("updates", []):
        task = by_id[row["id"]]
        task["depends_on"].extend(row.get("add_depends_on", []))
        task["allowed_paths"].extend(row.get("add_allowed_paths", []))
        if row.get("add_required_commands"):
            task.setdefault("required_commands", []).extend(row["add_required_commands"])
    tasks.extend(copy.deepcopy(packet.get("tasks_delta", {}).get("new_tasks", [])))
    return tasks


class ScriptedBackend(DemoBackend):
    def __init__(self, change=None):
        self.change = change
        # Simulate failures/partial edits before any designated result exists.
        self.before_result = None
        self.calls = []

    def invoke(self, **kwargs):
        packet = json.loads(kwargs["prompt"].split("\n\nREFERENCE MEMORY")[0])["packet"]
        self.calls.append({"role": kwargs["role"], "kind": kwargs["kind"],
                           "packet": copy.deepcopy(packet), "task_id": kwargs["schema"]["properties"]["task_id"]["enum"][0]})
        if self.before_result:
            self.before_result(self, kwargs, packet)
        result = super().invoke(**kwargs)
        if self.change:
            self.change(self, kwargs, packet, result)
        return result


class RuntimeChangesTests(RepoCase):
    def plan(self):
        return read_json(ROOT / "examples" / "plan.json")

    def test_final_gate_reviews_original_goal_full_diff_and_runs_verification(self):
        backend = ScriptedBackend()
        engine = self.engine(backend)
        result = engine.start("Implement greet", self.plan())
        self.assertEqual(result["status"], "completed")
        self.assertFalse(any(call["role"] == "commander" for call in backend.calls))
        final = [call for call in backend.calls if call["kind"] == "final_review"]
        self.assertEqual(len(final), 1)
        packet = final[0]["packet"]
        self.assertEqual(packet["goal"], "Implement greet")
        self.assertEqual(packet["original_tasks"], self.plan()["tasks"])
        self.assertEqual(packet["base_commit"], git.head(self.repo))
        self.assertIn('+def greet(name):', Path(packet["diff_artifact"]).read_text())
        self.assertTrue(any(d["role"] == "verification" and d["task_id"] == "final" for d in result["dispatches"]))
        self.assertEqual(result["final_history"][-1]["status"], "approved")
        worker = next(call for call in backend.calls if call["role"] == "worker")
        self.assertEqual(worker["packet"]["goal"], "Implement greet")
        self.assertIn("readonly_commands", worker["packet"]["tool_constraints"])

    def test_final_rejection_cannot_reroll_same_snapshot_or_accept_dirty_fix(self):
        def reject_final(backend, kwargs, packet, result):
            if kwargs["kind"] == "final_review":
                set_review(result, [finding()])
        backend = ScriptedBackend(reject_final)
        engine = self.engine(backend)
        # The demo commander asks after a whole-run rejection; the rejection is never re-reviewed.
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "operator_decision", "answer_required", source={
            "task_id": "final", "request_id": engine.run["decision_requests"][-1]["id"]})
        self.assertEqual(len(engine.run["accepted"]), 1)
        count = len(engine.run["dispatches"])
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"])
        assert_stop(self, caught.exception, "operator_decision", "answer_required", source={
            "task_id": "final", "request_id": engine.run["decision_requests"][-1]["id"]})
        self.assertEqual(len(read_json(engine.directory / "state.json")["dispatches"]), count)
        self.assertEqual(sum(c["kind"] == "final_review" for c in backend.calls), 1)
        (engine.worktree / "hello.py").write_text('def greet(name):\n    return f"Hello, {name}!"\n# unreviewed\n')
        run = read_json(engine.directory / "state.json")
        request = run["decision_requests"][-1]
        answer = self.outside / "continue.json"
        answer.write_text(json.dumps({"schema_version": 1, "request_id": request["id"], "task_id": "final",
                                      "decision": "continue", "summary": "Proceed with the edited tree."}))
        backend_call_count = len(backend.calls)
        dirty_path = engine.worktree / "hello.py"
        dirty_contents = dirty_path.read_bytes()
        accepted_commit = run["accepted"]["greet"]["commit"]
        self.assertTrue(review_approved(run["review_history"]["greet"][-1]["review"]))
        rejected, = run["final_history"]
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["head"], accepted_commit)
        snapshot = Path(rejected["snapshot_artifact"])
        snapshot_contents = snapshot.read_bytes()

        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"], operator_decision=[str(answer)])

        after = read_json(engine.directory / "state.json")
        stop = stops.of(caught.exception)
        self.assertEqual(str(caught.exception), "'hello.py'")
        self.assertEqual(after["stop"], stop)
        self.assertEqual((stop["kind"], stop["reason"]), ("workspace_mismatch", "dirty_final_workspace"))
        self.assertEqual(stop["data"], {"detail": "'hello.py'"})
        self.assertEqual(stops.exit_code(caught.exception), 1)
        self.assertEqual(stops.project(stop)["title"], "整体验收要求干净的已接受提交")
        self.assertEqual(after["status"], "blocked")
        self.assertNotIn("result", after)
        self.assertEqual(after["expected_head"], accepted_commit)
        self.assertEqual(git.head(engine.worktree), accepted_commit)
        self.assertEqual(after["accepted"], run["accepted"])
        self.assertEqual(after["review_history"], run["review_history"])
        self.assertEqual(after["final_history"], run["final_history"])
        self.assertEqual(snapshot.read_bytes(), snapshot_contents)
        self.assertEqual(after["dispatches"], run["dispatches"])
        self.assertEqual(len(backend.calls), backend_call_count)
        self.assertEqual(dirty_path.read_bytes(), dirty_contents)

    def test_final_rejection_adds_corrective_task_without_weakening_original(self):
        def corrective(backend, kwargs, packet, result):
            if kwargs["kind"] == "final_review" and sum(c["kind"] == "final_review" for c in backend.calls) == 1:
                set_review(result, [finding()])
            if trigger_kind(kwargs, packet) == "final":
                task = copy.deepcopy(current_tasks(packet)[0])
                task.update(id="correct", title="Correct edge case", description="Correct the final finding", depends_on=["greet"])
                revised(result, packet, "Address final review finding", new_tasks=[task])
            if kwargs["role"] == "worker" and kwargs["task"]["id"] == "correct":
                with (kwargs["cwd"] / "hello.py").open("a") as file:
                    file.write("# correction independently reviewed\n")
        backend = ScriptedBackend(corrective)
        engine = self.engine(backend)
        result = engine.start("Implement greet", self.plan())
        self.assertEqual(result["status"], "completed")
        self.assertEqual(set(result["accepted"]), {"greet", "correct"})
        self.assertEqual(result["original_tasks"], self.plan()["tasks"])
        self.assertEqual(result["tasks"][0], self.plan()["tasks"][0])
        self.assertEqual(len(result["plan_history"]), 2)
        self.assertEqual([item["status"] for item in result["final_history"]], ["rejected", "approved"])
        self.assertEqual(sum(result["attempts"].values()), 2)
        self.assertNotEqual(result["final_history"][0]["head"], result["final_history"][1]["head"])

    def test_noop_corrective_task_does_not_get_fresh_final_verdict(self):
        def no_change(backend, kwargs, packet, result):
            if kwargs["kind"] == "final_review":
                set_review(result, [finding()])
            elif trigger_kind(kwargs, packet) == "final" and not packet["trigger"]["accepted_since"]:
                task = copy.deepcopy(current_tasks(packet)[0])
                task.update(id="correct", depends_on=["greet"])
                revised(result, packet, "Fix finding", new_tasks=[task])
            elif trigger_kind(kwargs, packet) == "final":
                decided(result, "ask", reason="The correction changed nothing; how should the finding be handled?")
        backend = ScriptedBackend(no_change)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "operator_decision", "answer_required", source={
            "task_id": "final", "request_id": engine.run["decision_requests"][-1]["id"]})
        self.assertEqual(len(engine.run["final_history"]), 1)
        self.assertEqual(len(engine.run["accepted"]), 2)
        self.assertEqual(sum(c["kind"] == "final_review" for c in backend.calls), 1)
        self.assertEqual(backend.calls[-1]["packet"]["trigger"]["accepted_since"], ["correct"])

    def test_final_readonly_mutation_never_completes(self):
        def mutate(backend, kwargs, packet, result):
            if kwargs["kind"] == "final_review":
                (kwargs["cwd"] / "oops.txt").write_text("changed")
        engine = self.engine(ScriptedBackend(mutate))
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "workspace_mismatch", "candidate_changed", source={"dispatch_id": engine.run["dispatches"][-1]["id"]})
        self.assertEqual(engine.run["status"], "blocked")

    def test_review_history_survives_later_verification_failure(self):
        def repair(backend, kwargs, packet, result):
            worker_count = sum(call["role"] == "worker" for call in backend.calls)
            if kwargs["kind"] == "review" and worker_count == 1:
                set_review(result, [finding()])
            if kwargs["role"] == "worker" and worker_count == 2:
                (kwargs["cwd"] / "hello.py").write_text('def greet(name):\n    return "wrong"\n')
        backend = ScriptedBackend(repair)
        engine = self.engine(backend)
        result = engine.start("Implement greet", self.plan())
        self.assertEqual(result["attempts"]["greet"], 3)
        review = [call for call in backend.calls if call["kind"] == "review"][-1]
        self.assertEqual(review["packet"]["latest_prior_review"]["review"]["findings"][0]["id"], "edge-case")
        artifact = review["packet"]["latest_prior_review"]["artifact"]
        self.assertTrue(Path(artifact).exists())
        self.assertEqual(len(result["review_history"]["greet"]), 2)

    def test_advisory_findings_can_approve_but_a_blocking_finding_still_blocks(self):
        def advisory(backend, kwargs, packet, result):
            if kwargs["role"] == "reviewer":
                result["findings"] = [finding("advisory", basis=UNHELD_BASIS)]
        result = self.engine(ScriptedBackend(advisory)).start("Implement greet", self.plan())
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["attempts"]["greet"], 1)
        def reject(backend, kwargs, packet, result):
            if kwargs["kind"] == "review":
                set_review(result, [finding("advisory", basis=UNHELD_BASIS, id="style"), finding()])
        self.config.data["runtime"]["max_attempts"] = 1
        engine = self.engine(ScriptedBackend(reject))
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        self.assertEqual((stops.of(caught.exception)["kind"], stops.of(caught.exception)["reason"]),
                         ("budget", "task_attempts"))
        self.assertEqual(engine.run["accepted"], {})
        self.assertEqual([record["review"]["findings"][1]["severity"] for record in engine.run["review_history"]["greet"]],
                         ["blocking"])

    def test_task_blocker_replans_and_archives_partial_edits_before_prerequisite(self):
        def prerequisite(backend, kwargs, packet, result):
            if kwargs["role"] == "worker" and kwargs["task"]["id"] == "greet" and sum(c["role"] == "worker" for c in backend.calls) == 1:
                (kwargs["cwd"] / "hello.py").write_text("partial blocked implementation\n")
                result.update(status="blocked", blocker_kind="task", blockers=["Need prerequisite"], summary="Missing prerequisite")
            elif trigger_kind(kwargs, packet) == "task" and packet["trigger"]["feedback"]:
                original = copy.deepcopy(current_tasks(packet)[0])
                prerequisite_task = copy.deepcopy(original)
                prerequisite_task.update(id="prepare", title="Prepare prerequisite")
                revised(result, packet, "Prepare prerequisite before original task", new_tasks=[prerequisite_task],
                        updates=[update(original, deps=["prepare"])])
            elif kwargs["role"] == "worker" and kwargs["task"]["id"] == "prepare":
                # DemoBackend already generated a valid file; inspect the archived original separately.
                with (kwargs["cwd"] / "hello.py").open("a") as file:
                    file.write("# prerequisite\n")
        engine = self.engine(ScriptedBackend(prerequisite))
        result = engine.start("Implement greet", self.plan())
        self.assertEqual(result["attempts"], {"greet": 2, "prepare": 1})
        self.assertEqual(sum(result["attempts"].values()), 3)
        archive = engine.directory / "recovery" / "revision-1"
        self.assertEqual((archive / "files" / "hello.py").read_text(), "partial blocked implementation\n")
        self.assertEqual(read_json(archive / "restored.json")["head"], result["base_commit"])
        self.assertEqual(git.head(self.repo), result["base_commit"])

    def test_environment_failure_and_scope_violation_do_not_trigger_replan(self):
        for mode in ("environment", "scope"):
            def blocked(backend, kwargs, packet, result):
                if kwargs["role"] == "worker":
                    result.update(status="blocked", blocker_kind="environment" if mode == "environment" else "task",
                                  blockers=["Permission or prerequisite unavailable"], summary="Blocked")
                    if mode == "scope":
                        (kwargs["cwd"] / "outside.txt").write_text("out of scope")
            backend = ScriptedBackend(blocked)
            engine = self.engine(backend)
            with self.subTest(mode=mode), self.assertRaises(HarnessError):
                engine.start("Implement greet", self.plan())
            self.assertEqual(len(engine.run["plan_history"]), 1)
            self.assertFalse(any(call["role"] == "commander" for call in backend.calls))

    def test_exhausted_attempt_and_dispatch_budgets_stop_before_replan(self):
        def blocked(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                result.update(status="blocked", blocker_kind="task", blockers=["Need prerequisite"], summary="Blocked")
        self.config.data["runtime"]["max_attempts"] = 1
        engine = self.engine(ScriptedBackend(blocked))
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "budget", "task_attempts",
                    data={"limit_key": "task_attempts.greet", "limit": 1, "used": 1},
                    source={"task_id": "greet"})
        self.assertEqual(len(engine.run["plan_history"]), 1)
        # The run-wide limit is the model dispatch budget; it still precedes replanning.
        self.config.data["runtime"]["max_attempts"] = 3
        self.config.data["runtime"]["max_agent_dispatches"] = 1
        backend = ScriptedBackend(blocked)
        engine = self.engine(backend)
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "budget", "agent_dispatches", data={"limit_key": "max_agent_dispatches", "limit": 1, "used": 1})
        self.assertEqual(sum(engine.run["attempts"].values()), 1)
        # The decision need is derived from the saved blocker, not from a pending flag.
        self.assertEqual(engine.run["feedback"]["worker"]["blocker_kind"], "task")
        self.assertNotIn("commander:decide:run", engine.run["commander_receipts"])
        self.assertFalse(any(call["role"] == "commander" for call in backend.calls))

    def test_resume_budget_increase_preserves_attempts_and_logs_change(self):
        def interrupt(backend, kwargs, packet):
            if kwargs["role"] == "worker":
                interrupt_started_agent(kwargs)
        backend = ScriptedBackend()
        backend.before_result = interrupt
        engine = self.engine(backend)
        with self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", self.plan())
        old_budget = engine.run["config_snapshot"]["runtime"]["context_chars"]
        limits = self.raise_resume_limits({"context_chars": old_budget + 100})
        self.assertEqual(engine.run["config_snapshot"]["runtime"]["context_chars"], old_budget)
        result = self.engine().resume(engine.run["id"], **limits)
        self.assertEqual(result["attempts"]["greet"], 2)
        self.assertEqual(sum(result["attempts"].values()), 2)
        events = [json.loads(line) for line in (engine.directory / "events.jsonl").read_text().splitlines()]
        change = next(event for event in events if event["event"] == "limits_raised")
        self.assertEqual(change["changes"], [{"key": "context_chars", "old": old_budget, "new": old_budget + 100}])
        self.assertEqual(result["config_snapshot"]["runtime"]["context_chars"], old_budget)

    def test_unknown_memory_approval_is_discarded_and_the_task_is_accepted(self):
        def invalid(backend, kwargs, packet, result):
            if kwargs["kind"] == "review":
                result["approved_memory_keys"] = ["invented.key"]
        engine = self.engine(ScriptedBackend(invalid))
        result = engine.start("Implement greet", self.plan())
        self.assertEqual(result["status"], "completed")
        self.assertIn("greet", result["accepted"])
        self.assertNotEqual(git.head(engine.worktree), result["base_commit"])
        self.assertNotIn("invented.key", [memory["key"] for memory in engine.memory.export()])
        events = [json.loads(line) for line in (engine.directory / "events.jsonl").read_text().splitlines()]
        self.assertIn(("greet", ["invented.key"]), [(e["task_id"], e.get("discarded_keys")) for e in events
                                                    if e["event"] == "memory_proposals_discarded"])

    def test_schema_v1_resume_refuses_without_dispatch(self):
        engine = self.engine()
        result = engine.start("Implement greet", self.plan(), pause_after_plan=True)
        engine.run.pop("schema_version")
        engine.context.save()
        with self.assertRaises(HarnessError) as caught:
            approve_first_plan(self.engine(), result["id"])
        assert_stop(self, caught.exception, "unsupported_ledger", "ledger_version", data={"supported": RUN_SCHEMA_VERSION})
        self.assertNotIn("schema_version", stops.of(caught.exception)["data"])
        self.assertEqual(engine.run["dispatches"], [])

    def test_task_artifacts_are_separate_from_final_artifacts_and_final_is_reserved(self):
        plan = self.plan()
        for reserved in ("final", "run"):
            plan["tasks"][0]["id"] = reserved
            with self.subTest(reserved=reserved):
                with self.assertRaises(HarnessError) as caught:
                    self.engine().start("Implement greet", plan)
                assert_stop(self, caught.exception, "invalid_input", "input_schema", data={"option": "--plan"})
        self.assertFalse((self.repo / ".harness" / "runs").exists() and any((self.repo / ".harness" / "runs").iterdir()))
        result = self.engine().start("Implement greet", self.plan())
        task_diff = Path(result["accepted"]["greet"]["verification"]).parent / "change.diff"
        final_diff = Path(result["final_history"][-1]["diff_artifact"])
        self.assertNotEqual(task_diff, final_diff)
        self.assertIn("tasks/greet/1", str(task_diff))
        self.assertTrue(task_diff.exists())
        self.assertTrue(final_diff.exists())

    def test_resume_continues_interrupted_decide_without_rerolling_final_review(self):
        def reject(backend, kwargs, packet, result):
            if kwargs["kind"] == "final_review":
                set_review(result, [finding()])
        def interrupt_decide(backend, kwargs, packet):
            if kwargs["role"] == "commander":
                interrupt_started_agent(kwargs)
        first = ScriptedBackend(reject)
        first.before_result = interrupt_decide
        engine = self.engine(first)
        with self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", self.plan())
        self.assertIn("commander:decide:run", engine.run["commander_receipts"])
        def continue_replan(backend, kwargs, packet, result):
            if trigger_kind(kwargs, packet) == "final":
                task = copy.deepcopy(current_tasks(packet)[0])
                task.update(id="correct", depends_on=["greet"])
                revised(result, packet, "Fix the recorded final finding", new_tasks=[task])
            elif kwargs["role"] == "worker":
                with (kwargs["cwd"] / "hello.py").open("a") as file:
                    file.write("# reviewed correction\n")
        backend = ScriptedBackend(continue_replan)
        resumed = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual((backend.calls[0]["kind"], backend.calls[0]["packet"]["trigger"]["kind"]), ("decide", "final"))
        self.assertEqual(len(resumed["final_history"]), 2)
        self.assertEqual(len(resumed["plan_history"]), 2)
        self.assertNotIn("pending_revision", resumed)

    def test_published_revision_checkpoint_moves_task_cursor_to_selection(self):
        def revise(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                result.update(status="blocked", blocker_kind="task", blockers=["Need preparation"], summary="Need preparation")
            elif trigger_kind(kwargs, packet) == "task":
                task = copy.deepcopy(current_tasks(packet)[0])
                prerequisite = copy.deepcopy(task)
                prerequisite["id"] = "prepare"
                revised(result, packet, "Add preparation", new_tasks=[prerequisite],
                        updates=[update(task, deps=["prepare"])])
        engine = self.engine(ScriptedBackend(revise))
        save = engine.context.save
        def interrupt_after_application(**kwargs):
            save(**kwargs)
            if len(engine.run["plan_history"]) == 2:
                raise KeyboardInterrupt()
        engine.context.save = interrupt_after_application
        with self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", self.plan())
        persisted = read_json(engine.directory / "state.json")
        # The published revision moved the cursor to the selected prerequisite.
        self.assertEqual(persisted["current_task"], "prepare")
        self.assertEqual(persisted["pending_directive"]["directive"]["selected_task"], "prepare")
        self.assertNotIn("pending_revision", persisted)
        result = self.engine().resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(set(result["accepted"]), {"prepare", "greet"})

    def test_approval_cannot_preapprove_plan_generated_after_interruption(self):
        def interrupt(backend, kwargs, packet, result):
            if trigger_kind(kwargs, packet) == "plan":
                interrupt_started_agent(kwargs)
        engine = self.engine(ScriptedBackend(interrupt))
        with self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", pause_after_plan=True)
        self.assertEqual(engine.run["tasks"], [])
        backend = ScriptedBackend()
        # The plan does not exist yet: the approval is refused before any write or model call.
        raw = (engine.directory / "state.json").read_bytes()
        with self.assertRaises(HarnessError) as caught:
            self.engine(backend).resume(engine.run["id"], approve_plan="proposal_" + "0" * 64)
        self.assertEqual((caught.exception.stop["reason"], (engine.directory / "state.json").read_bytes(), backend.calls),
                         ("plan_not_awaiting", raw, []))
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "awaiting_approval")
        self.assertFalse(result["plan_approvals"])
        self.assertEqual([call["kind"] for call in backend.calls], ["decide"])
        result = approve_first_plan(self.engine(), result["id"])
        self.assertEqual(result["status"], "completed")

    def test_hidden_staged_out_of_scope_content_never_reaches_acceptance(self):
        def hidden(backend, kwargs, packet, result):
            if kwargs["role"] == "worker":
                target = kwargs["cwd"] / "test_hello.py"
                original = target.read_text()
                target.write_text("# hidden unreviewed content\n")
                git.git(kwargs["cwd"], "add", "test_hello.py")
                target.write_text(original)
        engine = self.engine(ScriptedBackend(hidden))
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "scope_violation", "candidate_outside_scope",
                    data={"path": "test_hello.py"}, source={"task_id": "greet"})
        self.assertEqual(engine.run["accepted"], {})
        self.assertEqual(git.head(engine.worktree), engine.run["base_commit"])

    def test_reviewer_index_only_mutation_is_detected(self):
        def staged_only(backend, kwargs, packet, result):
            if kwargs["kind"] == "review":
                target = kwargs["cwd"] / "hello.py"
                original = target.read_text()
                target.write_text("# unreviewed staged file\n")
                git.git(kwargs["cwd"], "add", "hello.py")
                target.write_text(original)
        engine = self.engine(ScriptedBackend(staged_only))
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", self.plan())
        assert_stop(self, caught.exception, "workspace_mismatch", "candidate_changed", source={"dispatch_id": engine.run["dispatches"][-1]["id"]})
        self.assertEqual(engine.run["accepted"], {})

    def test_accept_rebuilds_index_from_reviewed_paths(self):
        worktree = self.outside / "acceptance"
        binding = acceptance_checkout(self.repo, worktree)
        original = (worktree / "test_hello.py").read_text()
        (worktree / "test_hello.py").write_text("# hidden staged change\n")
        git.git(worktree, "add", "test_hello.py")
        (worktree / "test_hello.py").write_text(original)
        (worktree / "hello.py").write_text("# allowed\n")
        commit = accept_now(worktree, ["hello.py"], "run_test", "test", ACCEPT_MESSAGE, binding=binding)
        self.assertEqual(git.git(worktree, "show", f"{commit}:test_hello.py"), original)
        self.assertEqual(git.git(worktree, "show", f"{commit}:hello.py"), "# allowed\n")

    def test_archive_refuses_symlink_ancestor_without_reset(self):
        (self.repo / "folder").mkdir()
        (self.repo / "folder" / "file.txt").write_text("tracked\n")
        git.git(self.repo, "add", "folder/file.txt")
        git.git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false", "commit", "-m", "directory fixture")
        engine = self.engine()
        engine.start("Implement greet", self.plan(), pause_after_plan=True)
        (engine.worktree / "folder" / "file.txt").unlink()
        (engine.worktree / "folder").rmdir()
        (engine.worktree / "folder").symlink_to(self.repo / "folder", target_is_directory=True)
        archive = engine.directory / "recovery" / "symlink-test"
        with self.assertRaisesRegex(HarnessError, "符号链接祖先"):
            git.archive_and_reset(engine.worktree, engine.run["expected_head"], archive, engine.state / "worktrees")
        self.assertFalse(archive.exists())
        self.assertTrue((engine.worktree / "folder").is_symlink())
        self.assertEqual((self.repo / "folder" / "file.txt").read_text(), "tracked\n")

    def test_post_accept_work_must_finish_on_resume_without_repeating_worker(self):
        backend = ScriptedBackend()

        failure = sqlite3.OperationalError("memory storage temporarily unavailable")

        def memory_unavailable(engine):
            def unavailable(**kwargs):
                raise failure
            engine.memory.remember = unavailable
        engine = self.engine(backend)
        memory_unavailable(engine)
        with self.assertRaises(sqlite3.OperationalError) as caught:
            engine.start("Implement greet", self.plan())
        self.assertIs(caught.exception, failure)
        accepted = engine.run["accepted"]["greet"]["commit"]
        self.assertIn("pending_post_accept", engine.run)
        resumed = self.engine(backend)
        memory_unavailable(resumed)
        with self.assertRaises(sqlite3.OperationalError) as caught:
            resumed.resume(engine.run["id"])
        self.assertIs(caught.exception, failure)
        self.assertEqual(resumed.run["status"], "blocked")
        self.assertEqual(resumed.run["accepted"]["greet"]["commit"], accepted)
        self.assertEqual(sum(call["role"] == "worker" for call in backend.calls), 1)
        self.assertFalse(any(call["kind"] == "final_review" for call in backend.calls))
        result = self.engine(backend).resume(engine.run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertNotIn("pending_post_accept", result)
        self.assertEqual(result["accepted"]["greet"]["commit"], accepted)
        self.assertEqual(sum(call["role"] == "worker" for call in backend.calls), 1)
