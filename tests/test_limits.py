"""Run-local limit preparation, ledger folding and load integrity."""
from copy import deepcopy
import unittest

from harness import ledger_shapes, limits, stops
from harness.config import DEFAULTS
from harness.util import HarnessError, write_json
from test_harness import RepoCase, published_and_paused


def ledger():
    return {
        "config_snapshot": {"runtime": {**deepcopy(DEFAULTS["runtime"]), "claude_max_turns_by_role": {"worker": 20}}},
        "tasks": [{"id": "Build_1"}],
        "accepted": {},
        "dispatches": [{}, {}],
        "limit_raises": [],
    }


def prepare(run, *arguments):
    return limits.prepare(run, limits.parse(arguments))


class LimitFoldTests(unittest.TestCase):
    def test_only_documented_decimal_values_and_exact_keys_are_accepted(self):
        arguments = (
            "max_agent_dispatches", "max_attempts=7", "Context_chars=3",
            "context_chars=0", "context_chars=+5", "context_chars=05",
            "context_chars=1000000000", "context_chars=8=2", "context_chars=8\n", "context_chars=８",
            "task_attempts.=9", "task_attempts._build=9", "task_attempts.a.b=9",
            "task_attempts." + "a" * 65 + "=9", "task_attempts.é=9",
            "claude_max_turns_by_role.fable=9", "claude_max_turns_by_role.Worker=9",
        )
        for argument in arguments:
            with self.subTest(argument=argument):
                with self.assertRaises(HarnessError) as error:
                    limits.parse([argument])
                stop = stops.of(error.exception)
                self.assertEqual((stop["kind"], stop["reason"], stop["data"]["option"]),
                                 ("invalid_input", "cli_arguments", "--limit"))
        task_id = "B" + "Z" * 61 + "_-"
        assignment = f"task_attempts.{task_id}=999999999"
        self.assertEqual(limits.parse([assignment, assignment]), {f"task_attempts.{task_id}": limits.VALUE_LIMIT})
        with self.assertRaises(HarnessError) as error:
            limits.parse(["context_chars=2", "context_chars=3"])
        self.assertEqual(stops.of(error.exception)["reason"], "cli_arguments")

    def test_batch_uses_preceding_values_and_preserves_initial_limits(self):
        run = ledger()
        arguments = (
            "task_attempts.Build_1=12", "claude_max_turns_by_role.reviewer=75", "claude_max_turns=100",
            "claude_max_turns_by_role.commander=100", "final_rejections=7", "context_chars=130000",
            "agent_timeout_seconds=4200", "verify_timeout_seconds=350", "max_agent_dispatches=300",
        )
        unchanged = deepcopy(run)
        row = prepare(run, *arguments)
        self.assertEqual(prepare(run, *reversed(arguments)), row)
        self.assertEqual(run, unchanged)
        self.assertEqual((row["sequence"], row["dispatch_count"]), (1, 2))
        changes = {change["key"]: (change["old"], change["new"]) for change in row["changes"]}
        self.assertEqual(changes["claude_max_turns_by_role.reviewer"], (50, 75))
        self.assertNotIn("claude_max_turns_by_role.commander", changes)
        run["limit_raises"].append(row)
        folded = limits.effective(run)
        self.assertEqual(folded.initial_task_attempts("Build_1"), 5)
        self.assertEqual(folded.task_attempts("Build_1"), 12)
        self.assertEqual(folded.task_attempts("AddedLater"), 5)
        self.assertEqual((folded.initial_value("final_rejections"), folded.value("final_rejections")), (3, 7))
        self.assertEqual((folded.initial_turns("reviewer"), folded.turns("reviewer")), (50, 75))
        self.assertEqual((folded.turns("commander"), folded.turns("worker")), (100, 20))
        self.assertEqual(folded.call_limits("reviewer", "claude"), {
            "agent_timeout_seconds": 4200, "verify_timeout_seconds": 350, "claude_max_turns": 75,
        })
        self.assertIsNone(folded.call_limits("commander", "codex")["claude_max_turns"])
        self.assertIsNone(prepare(run, *arguments))
        run["limit_raises"].append(prepare(run, "claude_max_turns=200", "task_attempts.Build_1=14"))
        folded = limits.effective(run)
        self.assertEqual((folded.turns("commander"), folded.turns("reviewer"), folded.task_attempts("Build_1")),
                         (200, 75, 14))

    def test_raising_default_can_preserve_inherited_turns_explicitly(self):
        run = ledger()
        arguments = ("claude_max_turns=100", "claude_max_turns_by_role.reviewer=50",
                     "claude_max_turns_by_role.worker=20")
        row = prepare(run, *arguments)
        self.assertEqual(prepare(run, *reversed(arguments)), row)
        self.assertEqual(row["changes"], [
            {"key": "claude_max_turns", "old": 50, "new": 100},
            {"key": "claude_max_turns_by_role.reviewer", "old": 50, "new": 50},
        ])
        run["limit_raises"].append(row)
        folded = limits.effective(run)
        self.assertEqual((folded.turns("commander"), folded.turns("reviewer"), folded.turns("worker")),
                         (100, 50, 20))
        self.assertIsNone(prepare(run, *arguments))

        run["limit_raises"].append(prepare(run, "claude_max_turns=150"))
        self.assertEqual(limits.effective(run).turns("reviewer"), 50)
        run["limit_raises"][1]["changes"].append(deepcopy(row["changes"][1]))
        with self.assertRaises(limits.InvalidLimits) as error:
            limits.effective(run)
        self.assertEqual(error.exception.field, "limit_raises[1].changes[1].new")

    def test_equal_role_rows_require_same_row_default_increase_and_prior_inheritance(self):
        run = ledger()
        self.assertIsNone(prepare(run, "claude_max_turns_by_role.reviewer=50"))
        default = prepare(run, "claude_max_turns=100")
        inherited = {"key": "claude_max_turns_by_role.reviewer", "old": 50, "new": 50}
        explicit = {"key": "claude_max_turns_by_role.worker", "old": 20, "new": 20}
        for changes, index in (([inherited], 0), (default["changes"] + [explicit], 1)):
            with self.subTest(changes=changes):
                run["limit_raises"] = [{**default, "changes": changes}]
                with self.assertRaises(limits.InvalidLimits) as error:
                    limits.effective(run)
                self.assertEqual(error.exception.field, f"limit_raises[0].changes[{index}].new")

    def test_batch_refuses_task_stage_and_downward_changes_without_mutation(self):
        run = ledger()
        cases = (
            ({**run, "tasks": []}, "task_attempts.Build_1=7", "plan_unpublished"),
            (run, "task_attempts.build_1=7", "unknown_task"),
            ({**run, "accepted": {"Build_1": {}}}, "task_attempts.Build_1=7", "task_accepted"),
            (run, "task_attempts.Build_1=4", "limit_below_current"),
            (run, "claude_max_turns=49", "limit_below_current"),
            (run, "claude_max_turns_by_role.commander=49", "limit_below_current"),
            (run, "claude_max_turns_by_role.worker=19", "limit_below_current"),
        )
        for saved, argument, stage in cases:
            before = deepcopy(saved)
            with self.subTest(argument=argument, stage=stage):
                with self.assertRaises(HarnessError) as error:
                    prepare(saved, argument, "context_chars=130000")
                stop = stops.of(error.exception)
                self.assertEqual((stop["kind"], stop["reason"], stop["data"]["stage"]),
                                 ("invalid_input", "run_state", stage))
                self.assertEqual(saved, before)
        self.assertEqual(prepare(run, "task_attempts.Build_1=7")["changes"][0]["new"], 7)

    def test_config_upper_bound_differs_from_raise_upper_bound(self):
        run = ledger()
        run["config_snapshot"]["runtime"]["context_chars"] = 10 ** 20
        self.assertEqual(limits.effective(run).value("context_chars"), 10 ** 20)
        with self.assertRaises(HarnessError) as error:
            prepare(run, "context_chars=999999999")
        self.assertEqual(stops.of(error.exception)["data"]["stage"], "limit_below_current")

    def test_corrupt_rows_fail_at_first_bad_field(self):
        run = ledger()
        run["limit_raises"].append(prepare(run, "task_attempts.Build_1=6", "max_agent_dispatches=300"))
        run["dispatches"].append({})
        run["limit_raises"].append(prepare(run, "task_attempts.Build_1=7"))
        mutations = (
            ("sequence", True, "sequence"), ("sequence", 3, "sequence"),
            ("dispatch_count", 1, "dispatch_count"), ("dispatch_count", True, "dispatch_count"),
            ("dispatch_count", 4, "dispatch_count"), ("changes", [], "changes"),
            ("changes", [{"key": "task_attempts.Missing", "old": 5, "new": 8}], ".key"),
            ("changes", [{"key": "task_attempts.?", "old": 5, "new": 8}], ".key"),
            ("changes", [{"key": [], "old": 5, "new": 8}], ".key"),
            ("changes", [{"key": "task_attempts.Build_1", "old": 5, "new": 8}], ".old"),
            ("changes", [{"key": "task_attempts.Build_1", "old": 6.0, "new": 8}], ".old"),
            ("changes", [{"key": "task_attempts.Build_1", "old": 6, "new": 6}], ".new"),
            ("changes", [{"key": "task_attempts.Build_1", "old": 6, "new": 5}], ".new"),
            ("changes", [{"key": "task_attempts.Build_1", "old": 6, "new": True}], ".new"),
            ("changes", [{"key": "task_attempts.Build_1", "old": 6, "new": limits.VALUE_LIMIT + 1}], ".new"),
        )
        for key, value, field in mutations:
            damaged = deepcopy(run)
            damaged["limit_raises"][1].update({key: value})
            with self.subTest(key=key, value=value):
                with self.assertRaises(limits.InvalidLimits) as error:
                    limits.effective(damaged)
                self.assertIn("limit_raises[1]", error.exception.field)
                self.assertTrue(error.exception.field.endswith(field))
        for changes in (list(reversed(run["limit_raises"][0]["changes"])), [run["limit_raises"][0]["changes"][0]] * 2):
            damaged = deepcopy(run)
            damaged["limit_raises"][0]["changes"] = changes
            with self.assertRaises(limits.InvalidLimits) as error:
                limits.effective(damaged)
            self.assertEqual(error.exception.field, "limit_raises[0].changes[1].key")

    def test_boolean_fields_cannot_equal_their_integer_counterparts(self):
        run = ledger()
        run["config_snapshot"]["runtime"]["max_attempts"] = 1
        run["dispatches"].pop()
        run["limit_raises"].append(prepare(run, "task_attempts.Build_1=2"))
        for field, suffix in (("sequence", ".sequence"), ("dispatch_count", ".dispatch_count"),
                              ("old", ".changes[0].old")):
            damaged = deepcopy(run)
            row = damaged["limit_raises"][0]
            target = row["changes"][0] if field == "old" else row
            self.assertEqual(target[field], 1)
            target[field] = True
            with self.subTest(field=field):
                with self.assertRaises(limits.InvalidLimits) as error:
                    limits.effective(damaged)
                self.assertEqual(error.exception.field, "limit_raises[0]" + suffix)

    def test_snapshot_limit_bools_and_missing_fields_cannot_be_repaired_by_raises(self):
        for key in ("max_attempts", *limits.RUN_KEYS.values(), "claude_max_turns_by_role"):
            for mode in ("missing", "bool"):
                run = ledger()
                runtime = run["config_snapshot"]["runtime"]
                if mode == "missing":
                    del runtime[key]
                else:
                    runtime[key] = True
                with self.subTest(key=key, mode=mode):
                    with self.assertRaises(limits.InvalidLimits) as error:
                        limits.effective(run)
                    self.assertEqual(error.exception.field, "config_snapshot.runtime." + key)
        run = ledger()
        run["config_snapshot"]["runtime"]["claude_max_turns_by_role"]["worker"] = True
        with self.assertRaises(limits.InvalidLimits) as error:
            limits.effective(run)
        self.assertEqual(error.exception.field, "config_snapshot.runtime.claude_max_turns_by_role.worker")


class LimitLoadTests(RepoCase):
    def test_load_run_recovers_initial_and_effective_limits_from_multiple_rows(self):
        self.config.data["runtime"]["claude_max_turns"] = 40
        self.config.data["runtime"]["claude_max_turns_by_role"] = {"worker": 30}
        engine = self.engine()
        published_and_paused(engine, "Implement greet")
        saved = deepcopy(engine.run)
        dispatch_count = len(saved["dispatches"])
        saved["limit_raises"] = [
            {"sequence": 1, "dispatch_count": dispatch_count, "changes": [
                {"key": "claude_max_turns", "old": 40, "new": 60},
                {"key": "claude_max_turns_by_role.reviewer", "old": 40, "new": 40},
                {"key": "final_rejections", "old": 3, "new": 5},
            ]},
            {"sequence": 2, "dispatch_count": dispatch_count, "changes": [
                {"key": "claude_max_turns", "old": 60, "new": 80},
                {"key": "final_rejections", "old": 5, "new": 7},
            ]},
        ]
        path = engine.directory / "state.json"
        write_json(path, saved)
        original = path.read_bytes()
        self.config.data["runtime"]["claude_max_turns"] = 200

        reloaded = self.engine()
        reloaded.load_run(saved["id"])
        folded = reloaded.context.limits()
        self.assertEqual(reloaded.run["limit_raises"], saved["limit_raises"])
        self.assertEqual((folded.initial_value("claude_max_turns"), folded.value("claude_max_turns")), (40, 80))
        self.assertEqual((folded.initial_value("final_rejections"), folded.value("final_rejections")), (3, 7))
        self.assertEqual((folded.initial_turns("reviewer"), folded.turns("reviewer")), (40, 40))
        self.assertEqual((folded.initial_turns("worker"), folded.turns("worker")), (30, 30))
        self.assertEqual((folded.initial_turns("commander"), folded.turns("commander")), (40, 80))
        self.assertEqual(path.read_bytes(), original)

    def test_bad_budget_rows_are_run_wide_and_resume_leaves_the_ledger_untouched(self):
        engine = self.engine()
        published_and_paused(engine, "Implement greet")
        self.assertEqual(engine.run["limit_raises"], [])
        self.assertEqual(engine.context.limits().value("final_rejections"), 3)
        saved = deepcopy(engine.run)
        saved["limit_raises"].append(prepare(saved, "context_chars=150000"))
        self.assertEqual(ledger_shapes.by_scope(saved), {})
        self.assertEqual(limits.effective(saved).value("context_chars"), 150000)
        path = engine.directory / "state.json"
        for mode in ("missing table", "wrong old", "bool old"):
            damaged = deepcopy(saved)
            if mode == "missing table":
                del damaged["limit_raises"]
            else:
                damaged["limit_raises"][0]["changes"][0]["old"] = 2 if mode == "wrong old" else True
            with self.subTest(mode=mode):
                write_json(path, damaged)
                original = path.read_bytes()
                self.assertEqual(set(ledger_shapes.by_scope(damaged)), {None})
                with self.assertRaises(HarnessError) as error:
                    self.engine().resume(saved["id"])
                stop = stops.of(error.exception)
                self.assertEqual((stop["kind"], stop["reason"]), ("evidence", "load_integrity"))
                self.assertIn("limit_raises", str(error.exception))
                self.assertEqual(path.read_bytes(), original)
