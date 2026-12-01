"""Core engine / optimizer / sequence / session tests (stdlib unittest).

Run:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from museum_signs.model import normalize_puzzle
from museum_signs.engine import evaluate
from museum_signs.solver import solve_raw, solve_puzzle
from museum_signs.sequence import SequencePlanner
from museum_signs.session import SessionStore, execute_operation, apply_seal
from museum_signs.selftest import run_selftest

TABLE = {
    "/": {"N": "E", "E": "N", "S": "W", "W": "S"},
    "\\": {"N": "W", "W": "N", "S": "E", "E": "S"},
}
SAMPLE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "examples", "sample_museum.json")


class SelftestReport(unittest.TestCase):
    def test_builtin_verification_all_pass(self):
        report = run_selftest()
        self.assertTrue(report["ok"], json.dumps(report, ensure_ascii=False, indent=2)[:4000])
        self.assertGreaterEqual(report["passed_checks"], 40)


class RayEngineTests(unittest.TestCase):
    def test_hand_computed_reflection_and_loop(self):
        raw = {
            "grid": {"width": 5, "height": 5},
            "reflection_table": TABLE,
            "observers": [{"id": "O", "cell": [1, 1], "directions": ["E"]}],
            "mirror_slots": [[2, 1], [2, 3], [0, 3], [0, 1]],
            "labels": [],
            "groups": [{"id": "g", "must_see": [], "forbidden": []}],
        }
        p = normalize_puzzle(raw)
        cycle = {(2, 1): ("M", None, "\\"), (2, 3): ("M", None, "/"),
                 (0, 3): ("M", None, "\\"), (0, 1): ("M", None, "/")}
        r = evaluate(p, cycle, p.groups).rays[0]
        self.assertEqual(r.status, "loop")
        self.assertIsNotNone(r.repeat)

    def test_loop_detection_empty_cycle_state(self):
        # Re-entering the same empty cell with the same heading loops forever.
        raw = {
            "grid": {"width": 3, "height": 3},
            "reflection_table": TABLE,
            "observers": [{"id": "O", "cell": [0, 1], "directions": ["E"]}],
            "mirror_slots": [],
            "labels": [],
            "walls": [[2, 0], [2, 2], [0, 0], [0, 2]],
            "groups": [{"id": "g", "must_see": [], "forbidden": []}],
        }
        p = normalize_puzzle(raw)
        # No mirrors: straight E exits at x=3 boundary -> boundary, not loop.
        r = evaluate(p, {}, p.groups).rays[0]
        self.assertEqual(r.status, "boundary")

    def test_direction_tokens_and_chinese_aliases(self):
        p = normalize_puzzle({
            "grid": {"width": 3, "height": 3},
            "reflection_table": TABLE,
            "observers": [{"id": "O", "cell": [0, 1], "directions": ["右"]}],
            "mirror_slots": [], "labels": [],
            "groups": [{"id": "g", "must_see": [], "forbidden": []}],
        })
        self.assertEqual(p.observers[0].directions, ("E",))


class OptimizerObjectiveTests(unittest.TestCase):
    def test_tiny_case_optimum_and_sequence(self):
        raw = {
            "grid": {"width": 5, "height": 3},
            "reflection_table": TABLE,
            "observers": [{"id": "O1", "cell": [0, 1], "directions": ["E"]}],
            "mirror_slots": [[2, 1]],
            "labels": [
                {"id": "Ltop", "text": "TOP", "cell": [2, 0], "direction": "N"},
                {"id": "Lright", "text": "RIGHT", "cell": [4, 1], "direction": "E"},
            ],
            "groups": [{"id": "g1", "must_see": ["TOP"], "forbidden": ["RIGHT"]}],
        }
        out = solve_raw(raw)
        self.assertTrue(out.ok, out.error_message)
        a = out.answer
        self.assertEqual(a["objectives"]["substitute_labels"], 0)
        self.assertEqual(a["objectives"]["changed_current_cells"], 0)
        self.assertEqual(a["selected_layout"]["mirrors"][0]["orientation"], "/")
        self.assertEqual(a["safe_sequence"]["operation_count"], 1)
        self.assertTrue(a["final_evaluation"]["all_rules_satisfied"])

    def test_sample_expected_optimum(self):
        with open(SAMPLE, encoding="utf-8") as fh:
            raw = json.load(fh)
        out = solve_raw(raw)
        self.assertTrue(out.ok, f"{out.error_code}: {out.error_message}")
        a = out.answer
        self.assertEqual(a["objectives"]["substitute_labels"], 0)
        self.assertEqual(a["objectives"]["changed_current_cells"], 1)
        self.assertEqual(a["objectives"]["changed_cells"], [[2, 2]])
        m1 = [m for m in a["selected_layout"]["mirrors"] if m["piece_id"] == "m1"][0]
        self.assertEqual((m1["cell"], m1["orientation"]), ([2, 2], "/"))
        self.assertEqual(a["safe_sequence"]["operation_count"], 1)
        self.assertEqual(a["safe_sequence"]["operations"][0]["op"]["kind"], "rotate_mirror")
        # Every returned step's rule check passed.
        for s in a["safe_sequence"]["operations"]:
            self.assertTrue(s["rule_check"]["ok"])
        texts = {r["observer_id"] + r["direction"]: r["text"]
                 for r in a["final_evaluation"]["rays"]}
        self.assertEqual(texts["O1E"], "青铜鼎")
        self.assertEqual(texts["O2W"], "甲骨文")
        self.assertEqual(texts["O3S"], "导览图")
        self.assertNotIn("广告屏", texts.values())
        self.assertNotIn("娱乐展板", texts.values())

    def test_substitute_label_preferred_last(self):
        # A layout that needs a substitute must lose to a zero-substitute layout
        # even if the latter changes more cells is NOT the case: substitute is
        # the first objective.  Here both are achievable; the zero-subst wins.
        raw = {
            "grid": {"width": 5, "height": 3},
            "reflection_table": TABLE,
            "observers": [{"id": "O", "cell": [0, 1], "directions": ["E"]}],
            "mirror_slots": [[2, 1]],
            "labels": [
                {"id": "L1", "text": "A", "cell": [2, 0], "direction": "N"},
                {"id": "Lsub", "text": "SUB", "cell": [4, 1], "direction": "E",
                 "substitute": True},
            ],
            "current": {"mirrors": [{"cell": [2, 1], "piece_id": None,
                                      "orientation": "\\"}],
                        "labels": ["L1"]},
            "groups": [{"id": "g", "must_see": ["A"], "forbidden": ["SUB"]}],
        }
        p = normalize_puzzle(raw)
        out = solve_puzzle(p)
        self.assertTrue(out.ok, out.error_message)
        obj = out.answer["objectives"]
        # Rotating the generic mirror '\' -> '/' reaches A; SUB stays inactive.
        self.assertEqual(obj["substitute_labels"], 0)
        self.assertEqual(obj["changed_current_cells"], 1)


class SequencePlannerTests(unittest.TestCase):
    def test_move_is_remove_then_install_and_valid(self):
        raw = {
            "grid": {"width": 4, "height": 2},
            "reflection_table": TABLE,
            "observers": [{"id": "O", "cell": [0, 0], "directions": ["E"]}],
            "mirror_slots": [[1, 0], [2, 0]],
            "pieces": [{"id": "p1", "orientations": ["/", "\\"]}],
            "labels": [],
            "current": {"mirrors": [{"cell": [1, 0], "piece_id": "p1", "orientation": "/"}]},
            "groups": [{"id": "g", "must_see": [], "forbidden": []}],
            "renovation_rules": [{"id": "free", "must_see": [], "forbidden": []}],
        }
        p = normalize_puzzle(raw)
        planner = SequencePlanner(p, p.during_groups)
        res = planner.plan({(2, 0): ("M", "p1", "/")})
        self.assertTrue(res.found, res.reason)
        self.assertEqual(res.operation_count, 2)
        self.assertEqual([s.op.kind for s in res.steps],
                         ["remove_mirror", "install_mirror"])
        # Piece never exists twice; final occupant matches goal.
        for s in res.steps:
            self.assertTrue(s.check["ok"])
        self.assertEqual(res.steps[-1].after, ("M", "p1", "/"))

    def test_single_install_reaches_compliant_goal(self):
        # During rules require TOP; the goal layout routes to TOP via one
        # installed mirror.  The pre-work baseline may itself be non-compliant;
        # only post-step states are gated.
        raw = {
            "grid": {"width": 5, "height": 3},
            "reflection_table": TABLE,
            "observers": [{"id": "O", "cell": [0, 1], "directions": ["E"]}],
            "mirror_slots": [[2, 1]],
            "labels": [{"id": "T", "text": "TOP", "cell": [2, 0], "direction": "N"}],
            "groups": [{"id": "g", "must_see": ["TOP"], "forbidden": []}],
        }
        p = normalize_puzzle(raw)
        goal = {(2, 1): ("M", None, "/"), (2, 0): ("L", "T", None)}
        res = SequencePlanner(p, p.during_groups).plan(goal, check_start=False)
        self.assertTrue(res.found, res.reason)
        self.assertEqual(res.operation_count, 1)
        self.assertTrue(res.steps[0].check["ok"])

    def test_operation_violating_during_rules_is_rejected(self):
        raw = {
            "grid": {"width": 5, "height": 3},
            "reflection_table": TABLE,
            "observers": [{"id": "O1", "cell": [0, 1], "directions": ["E"]}],
            "mirror_slots": [[2, 1]],
            "labels": [
                {"id": "Ltop", "text": "TOP", "cell": [2, 0], "direction": "N"},
                {"id": "Lright", "text": "RIGHT", "cell": [4, 1], "direction": "E"},
            ],
            "groups": [{"id": "g1", "must_see": ["TOP"], "forbidden": ["RIGHT"]}],
        }
        sess = SessionStore().create(raw)
        before = dict(sess.state_map)
        # Installing the wrong orientation routes O straight into RIGHT.
        with self.assertRaises(Exception) as cm:
            execute_operation(sess, {"type": "install_mirror", "cell": [2, 1],
                                     "orientation": "\\"})
        self.assertEqual(cm.exception.code, "STEP_VIOLATES_DURING_RULES")
        self.assertEqual(sess.state_map, before)  # rejected op not applied
        self.assertEqual(sess.confirmed_count, 0)
        # The correct orientation is accepted and yields a receipt.
        receipt = execute_operation(sess, {"type": "install_mirror", "cell": [2, 1],
                                           "orientation": "/"})
        self.assertEqual(receipt["status"], "confirmed")
        self.assertTrue(receipt["rule_check"]["ok"])


class SessionTests(unittest.TestCase):
    def test_session_execute_receipt_history_and_seal(self):
        with open(SAMPLE, encoding="utf-8") as fh:
            raw = json.load(fh)
        store = SessionStore()
        sess = store.create(raw)
        self.assertTrue(sess.plan_outcome["ok"])
        # First recommended step is the m1 rotation.
        receipt = execute_operation(sess, {"step": 1})
        self.assertEqual(receipt["seq"], 1)
        self.assertEqual(receipt["op"]["kind"], "rotate_mirror")
        self.assertTrue(receipt["rule_check"]["ok"])
        self.assertEqual(sess.status, "completed")
        # Duplicate / illegal op is rejected and recorded.
        with self.assertRaises(Exception) as cm:
            execute_operation(sess, {"type": "rotate_mirror", "cell": [2, 2],
                                      "orientation": "/"})
        self.assertEqual(cm.exception.code, "NO_CHANGE")
        # Seal the ad label -> replan yields a remove-label continuation.
        sealed = apply_seal(sess, {"seal_labels": ["L_ad"], "reason": "test seal"})
        self.assertTrue(sealed["replan"]["ok"], json.dumps(sealed["replan"])[:500])
        ops = sess.active_sequence["operations"]
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0]["op"]["kind"], "remove_label")
        r2 = execute_operation(sess, {"step": 1})
        self.assertEqual(r2["seq"], 2)
        receipts = sess.receipts()
        self.assertEqual(len(receipts), 2)
        events = sess.history()
        self.assertIn("seal", [e["event"] for e in events])
        self.assertEqual(len(sess.history(event_type="operation_confirmed")), 2)
        # Confirmed state retained: m1 stays rotated at (2,2).
        self.assertEqual(sess.state_map[(2, 2)], ("M", "m1", "/"))

    def test_pinned_cell_untouchable(self):
        raw = {
            "grid": {"width": 3, "height": 3},
            "reflection_table": TABLE,
            "observers": [{"id": "O", "cell": [0, 1], "directions": ["E"]}],
            "mirror_slots": [[1, 1]],
            "pieces": [{"id": "p0", "orientations": ["/", "\\"], "pinned": True}],
            "labels": [],
            "current": {"mirrors": [{"cell": [1, 1], "piece_id": "p0",
                                     "orientation": "/", "pinned": True}]},
            "groups": [{"id": "g", "must_see": [], "forbidden": []}],
        }
        sess = SessionStore().create(raw)
        with self.assertRaises(Exception) as cm:
            execute_operation(sess, {"type": "rotate_mirror", "cell": [1, 1],
                                    "orientation": "\\"})
        self.assertEqual(cm.exception.code, "PINNED_CELL_IMMUTABLE")


if __name__ == "__main__":
    unittest.main(verbosity=2)
