"""Pure waiver-row and dispatch-binding checks shared by observation and load."""
from copy import deepcopy
import unittest
from uuid import uuid4

from harness import finding_waivers
from harness.continuation import _identity


def dispatch(role, kind, task_id, **fields):
    return {"id": str(uuid4()), "role": role, "kind": kind, "task_id": task_id, "invoked": True, **fields}


def row(run, **fields):
    value = {"run_id": run["id"], "sequence": len(run["finding_waivers"]) + 1,
             "dispatch_count": len(run["dispatches"]), **fields}
    ident = _identity(finding_waivers.CATEGORY, value)
    return {**value, "id": ident, "artifact": f"/run/finding-waivers/{ident}.json", "artifact_digest": "a" * 64}


def register(run, scope, source, index=0):
    record = row(run, scope=scope, reason="Accepted by owner",
                 findings=[{"review_dispatch_id": source["id"], "finding_index": index}])
    run["finding_waivers"].append(record)
    return record["id"]


def ledger():
    source, other, final = dispatch("reviewer", "review", "a"), dispatch("reviewer", "review", "b"), dispatch(
        "reviewer", "final_review", "final")
    return {"id": "run_test", "tasks": [{"id": "a"}, {"id": "b"}], "accepted": {"a": {}},
            "dispatches": [source, other, final], "finding_waivers": []}


class FindingWaiverRowsTests(unittest.TestCase):
    def test_applicability_orders_active_registrations_by_sequence(self):
        run = ledger()
        a, b, final = [register(run, scope, source)
                       for scope, source in zip(("a", "b", "final"), run["dispatches"])]
        withdrawn = register(run, "b", run["dispatches"][1], index=1)
        run["finding_waivers"].append(row(run, withdraws=withdrawn))
        for role, kind, task, expected in (
            ("worker", "implement", "a", [a, final]),
            ("reviewer", "review", "b", [b, final]),
            ("reviewer", "final_review", "final", [a, b, final]),
            ("commander", "decide", "run", [b, final]),
            ("verification", "verify", "a", []),
        ):
            with self.subTest(role=role, kind=kind):
                self.assertEqual([item["id"] for item in finding_waivers.applicable(run, role, kind, task)], expected)
        self.assertEqual(list(finding_waivers.validate_rows(run)), [])

    def test_newer_wrong_scope_withdrawn_and_uninvoked_bindings_are_damaged(self):
        run = ledger()
        first = register(run, "a", run["dispatches"][0])
        run["dispatches"].append(dispatch("reviewer", "review", "a", finding_waivers=[first]))
        later = register(run, "a", run["dispatches"][0], index=1)
        other = register(run, "b", run["dispatches"][1])
        run["finding_waivers"].append(row(run, withdraws=later))
        run["dispatches"].append(dispatch("reviewer", "review", "a", finding_waivers=[first]))
        self.assertEqual(list(finding_waivers.validate_rows(run)), [])
        for position, changes in (
            (3, {"finding_waivers": [later]}),
            (4, {"finding_waivers": [later]}),
            (4, {"finding_waivers": [other]}),
            (3, {"invoked": False}),
            (3, {"finding_waivers": []}),
            (3, {"finding_waivers": [first, first]}),
        ):
            with self.subTest(position=position, changes=changes):
                damaged = deepcopy(run)
                damaged["dispatches"][position].update(changes)
                damage, = finding_waivers.validate_rows(damaged)
                self.assertEqual((damage.scope, damage.field), ("a", f"dispatches[{position}].finding_waivers"))

    def test_classification_of_registration_withdrawal_and_sequence_damage(self):
        run = ledger()
        first = register(run, "b", run["dispatches"][1])
        run["finding_waivers"].append(row(run, withdraws=first))
        for position, changes, scope in (
            (0, {"reason": ""}, "b"),
            (1, {"artifact_digest": "x"}, "b"),
            (1, {"withdraws": "unknown"}, None),
            (0, {"sequence": True}, None),
        ):
            with self.subTest(position=position, changes=changes):
                damaged = deepcopy(run)
                damaged["finding_waivers"][position].update(changes)
                damage = next(finding_waivers.validate_rows(damaged))
                self.assertEqual(damage.scope, scope)
        del run["finding_waivers"]
        damage, = finding_waivers.validate_rows(run)
        self.assertIsNone(damage.scope)
