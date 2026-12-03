"""Final veto accounting across receipt settlement and recovery."""
from harness import budgets
from harness.util import HarnessError
from test_final_attempt_switch import KEY, before_judgment, reject_first
from test_harness import RepoCase, crash_after_save
from test_review_batches import plan, state
from test_review_conflicts import blank_evidence, qualified_rejection, reject_file, scripted
from test_runtime_changes import ScriptedBackend


class FinalRejectionBudgetTests(RepoCase):
    def setUp(self):
        super().setUp()
        self.config.data["runtime"]["max_final_rejections"] = 1

    def test_replayed_final_receipt_registers_before_the_brake_and_a_saved_raise_survives_death(self):
        backend = ScriptedBackend(reject_first)
        engine = self.engine(backend)
        with before_judgment(backend, 1), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", plan())
        held = state(engine)
        receipt = held["review_receipts"][KEY]
        before = list(backend.calls)
        self.assertEqual(budgets.final_rejections_used(held), 0)

        with self.assertRaises(HarnessError):
            self.engine(backend).resume(held["id"], no_dispatch=True)
        rejected = state(engine)
        self.assertNotIn(KEY, rejected["review_receipts"])
        [record] = rejected["final_history"]
        self.assertEqual(record["review_source"]["dispatch_id"], receipt["dispatch_id"])
        self.assertEqual(rejected["stop"]["reason"], "final_rejections")
        self.assertEqual((budgets.final_rejections_used(rejected), backend.calls), (1, before))

        resumed = self.engine(backend)
        window, fired = crash_after_save(resumed, lambda run: bool(run["limit_raises"]))
        with window, self.assertRaises(KeyboardInterrupt):
            resumed.resume(held["id"], limit=["final_rejections=2"])
        self.assertTrue(fired["fired"])
        mid = state(engine)
        self.assertEqual(mid["final_history"], rejected["final_history"])
        self.assertEqual(mid["dispatches"], rejected["dispatches"])
        [raise_row] = mid["limit_raises"]
        self.assertEqual(raise_row["changes"], [{"key": "final_rejections", "old": 1, "new": 2}])
        self.assertEqual(backend.calls, before)

        result = self.engine(backend).resume(held["id"], limit=["final_rejections=2"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["limit_raises"], [raise_row])
        self.assertEqual(budgets.final_rejections_used(result), 1)
        self.assertEqual(sum(call["role"] == "commander" for call in backend.calls[len(before):]), 1)

    def test_left_rejection_counts_without_blocking_review_on_the_new_snapshot(self):
        backend = ScriptedBackend(reject_first)
        engine = self.engine(backend)
        with before_judgment(backend, 1), self.assertRaises(KeyboardInterrupt):
            engine.start("Implement greet", plan())
        held = state(engine)
        hello = engine.worktree / "hello.py"
        original_mode = hello.stat().st_mode & 0o777
        alternate_mode = original_mode ^ 0o020
        hello.chmod(alternate_mode)

        before = len(backend.calls)
        paused = self.engine(backend).resume(held["id"], no_dispatch=True)
        self.assertEqual(paused["status"], "paused")
        left = paused["final_history"][0]
        self.assertEqual(left["status"], "left_rejected")
        self.assertEqual(left["review_source"]["dispatch_id"], held["review_receipts"][KEY]["dispatch_id"])

        hello.chmod(original_mode)
        with self.assertRaises(HarnessError) as blocked:
            self.engine(backend).resume(held["id"])
        self.assertEqual((blocked.exception.stop["reason"], blocked.exception.stop["data"]["used"]),
                         ("final_rejections", 1))
        self.assertEqual(len(backend.calls), before)

        hello.chmod(alternate_mode)
        result = self.engine(backend).resume(held["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["final_history"][0], left)
        self.assertEqual(result["final_history"][-1]["status"], "approved")
        self.assertEqual(budgets.final_rejections_used(result), 1)
        self.assertEqual([call["kind"] for call in backend.calls[before:]], ["final_review"])

    def held_conflict_at_limit(self):
        backend = scripted(final=[qualified_rejection("first"), blank_evidence])
        engine = self.engine(backend)
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", plan())
        blocked = state(engine)
        self.assertEqual(blocked["stop"]["reason"], "final_rejections")
        hello = engine.worktree / "hello.py"
        hello.chmod((hello.stat().st_mode & 0o777) ^ 0o020)
        with self.assertRaises(HarnessError):
            self.engine(backend).resume(blocked["id"])
        held = state(engine)
        self.assertEqual(held["stop"]["reason"], "unresolved_veto")
        self.assertEqual([record["status"] for record in held["final_history"]], ["rejected", "approved"])
        self.assertEqual(budgets.final_rejections_used(held), 1)
        return engine, backend, held

    def test_owner_accepts_an_existing_approval_at_the_limit(self):
        _, backend, held = self.held_conflict_at_limit()
        before = list(backend.calls)
        result = self.engine(backend).resume(held["id"], accept_review=held["stop"]["source"]["request_id"])
        self.assertEqual((result["status"], backend.calls), ("completed", before))
        self.assertEqual(budgets.final_rejections_used(result), 1)

    def test_owner_returns_an_approval_at_the_limit_without_spending_another_rejection(self):
        engine, backend, held = self.held_conflict_at_limit()
        before = list(backend.calls)
        ledger = engine.directory / "state.json"
        unchanged = ledger.read_bytes()
        ident = held["stop"]["source"]["request_id"]
        stale_ident = ident[:-1] + ("1" if ident[-1] == "0" else "0")
        with self.assertRaises(HarnessError) as stale:
            self.engine(backend).resume(held["id"], reject_request=reject_file(self, stale_ident),
                                        limit=["final_rejections=2"])
        self.assertEqual(stale.exception.stop["reason"], "stale_request")
        self.assertEqual(ledger.read_bytes(), unchanged)

        choice = reject_file(self, ident)
        with self.assertRaises(HarnessError):
            self.engine(backend).resume(held["id"], reject_request=choice)
        result = state(engine)
        self.assertIn("review_conflict", result["final_history"][-1])
        self.assertEqual(budgets.final_rejections_used(result), 1)
        self.assertEqual((result["stop"]["reason"], result["stop"]["data"]["used"], backend.calls),
                         ("final_rejections", 1, before))
