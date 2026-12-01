"""Built-in finite-grid verification scenarios.

Runs hand-computed checks against the engine, optimizer, sequence planner and
session/seal machinery.  Invoked via ``python3 cli.py selftest`` or
``POST /api/selftest`` and also mirrored by the unittest suite.
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from typing import Any, Dict, List

from .model import Group, normalize_puzzle
from .engine import evaluate
from .solver import solve_puzzle, solve_raw
from .sequence import SequencePlanner
from .session import SessionStore, apply_seal, execute_operation

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAMPLE_PATH = os.path.join(_REPO_ROOT, "examples", "sample_museum.json")

TABLE = {
    "/": {"N": "E", "E": "N", "S": "W", "W": "S"},
    "\\": {"N": "W", "W": "N", "S": "E", "E": "S"},
}


def _check(checks: List[Dict[str, Any]], name: str, cond: bool, detail: str = "") -> None:
    checks.append({"check": name, "ok": bool(cond), "detail": detail})
    if not cond:
        raise AssertionError(f"{name} failed: {detail}")


def _puzzle(raw: Dict[str, Any]):
    return normalize_puzzle(raw)


def scenario_ray_semantics(checks: List[Dict[str, Any]]) -> None:
    raw = {
        "grid": {"width": 5, "height": 3},
        "reflection_table": TABLE,
        "observers": [{"id": "O", "cell": [0, 1], "directions": ["E", "N", "S", "W"]}],
        "mirror_slots": [[2, 1], [2, 0], [2, 2], [1, 1], [3, 1]],
        "labels": [
            {"id": "T_top", "text": "TOP", "cell": [2, 0], "direction": "N"},
            {"id": "T_bot", "text": "BOT", "cell": [2, 2], "direction": "S"},
            {"id": "T_right", "text": "RIGHT", "cell": [4, 1], "direction": "E"},
            {"id": "T_left", "text": "LEFT", "cell": [0, 0], "direction": "W"},
        ],
        "walls": [[4, 0]],
        "occupied": [[4, 2]],
        "groups": [{"id": "g", "must_see": [], "forbidden": []}],
    }
    p = _puzzle(raw)

    # Straight ray to RIGHT label.
    occ = {(4, 1): ("L", "T_right", None)}
    ev = evaluate(p, occ, p.groups)
    by_dir = {r.direction: r for r in ev.rays}
    _check(checks, "straight-hit-right",
           by_dir["E"].status == "visible" and by_dir["E"].text == "RIGHT",
           by_dir["E"].reason)

    # '/' at (2,1): E -> N -> TOP at (2,0) arrival N.
    occ = {(2, 1): ("M", None, "/"), (2, 0): ("L", "T_top", None)}
    ev = evaluate(p, occ, p.groups)
    r = next(r for r in ev.rays if r.direction == "E")
    _check(checks, "slash-reflect-E-to-N-hits-top",
           r.status == "visible" and r.text == "TOP", r.reason)
    mirror_step = next(s for s in r.path if s.kind == "mirror")
    _check(checks, "slash-outgoing-recorded", mirror_step.detail.get("outgoing") == "N",
           str(mirror_step.detail))

    # '\\' at (2,1): E -> S -> BOT at (2,2) arrival S.
    occ = {(2, 1): ("M", None, "\\"), (2, 2): ("L", "T_bot", None)}
    ev = evaluate(p, occ, p.groups)
    r = next(r for r in ev.rays if r.direction == "E")
    _check(checks, "backslash-reflect-E-to-S-hits-bot",
           r.status == "visible" and r.text == "BOT", r.reason)

    # Boundary: N ray from (0,1) with no furniture exits at y=-1.
    ev = evaluate(p, {}, p.groups)
    r = next(r for r in ev.rays if r.direction == "N")
    _check(checks, "boundary-miss", r.status == "boundary", r.reason)

    # Wall hit: E ray straight into wall at (4,0)? O at (0,1) row y=1; use a wall on row 1.
    p2 = _puzzle({**raw, "walls": [[3, 1]], "mirror_slots": []})
    ev = evaluate(p2, {}, p2.groups)
    r = next(r for r in ev.rays if r.direction == "E")
    _check(checks, "wall-hit", r.status == "wall" and r.repeat is None, r.reason)

    # Occupied cell hit.
    p3 = _puzzle({**raw, "occupied": [[3, 1]], "walls": [], "mirror_slots": []})
    ev = evaluate(p3, {}, p3.groups)
    r = next(r for r in ev.rays if r.direction == "E")
    _check(checks, "occupied-hit", r.status == "occupied", r.reason)

    # Loop: a consistent four-mirror rectangle whose state (cell, heading) repeats.
    # Observer at (1,1) E enters A=(2,1) '\' E->S; B=(2,3) '/' S->W;
    # C=(0,3) '\' W->N; D=(0,1) '/' N->E; the return to (2,1) is the same
    # entry state ((2,1), E) (and (1,1),E is revisited first).
    loop_raw = {
        "grid": {"width": 5, "height": 5},
        "reflection_table": TABLE,
        "observers": [{"id": "O", "cell": [1, 1], "directions": ["E"]}],
        "mirror_slots": [[2, 1], [2, 3], [0, 3], [0, 1]],
        "labels": [],
        "groups": [{"id": "g", "must_see": [], "forbidden": []}],
    }
    lp = _puzzle(loop_raw)
    cyc = {
        (2, 1): ("M", None, "\\"),   # E -> S
        (2, 3): ("M", None, "/"),     # S -> W
        (0, 3): ("M", None, "\\"),    # W -> N
        (0, 1): ("M", None, "/"),     # N -> E
    }
    ev = evaluate(lp, cyc, lp.groups)
    r = ev.rays[0]
    _check(checks, "loop-detected", r.status == "loop" and r.repeat is not None,
           f"status={r.status} repeat={r.repeat} reason={r.reason}")

    # Directional label wrong face -> unreadable terminal.
    occ = {(4, 1): ("L", "T_right", None)}
    pdir = _puzzle({**raw, "labels": [
        {"id": "T_right", "text": "RIGHT", "cell": [4, 1], "direction": "W"}]})
    ev = evaluate(pdir, occ, pdir.groups)
    r = next(r for r in ev.rays if r.direction == "E")
    _check(checks, "label-wrong-face-unreadable", r.status == "unreadable" and r.text is None,
           r.reason)


def scenario_tiny_optimum(checks: List[Dict[str, Any]]) -> None:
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
    outcome = solve_raw(raw)
    _check(checks, "tiny-solve-ok", outcome.ok, outcome.error_message or "")
    a = outcome.answer
    obj = a["objectives"]
    _check(checks, "tiny-objective-zero-subst", obj["substitute_labels"] == 0, str(obj))
    _check(checks, "tiny-objective-zero-changed", obj["changed_current_cells"] == 0, str(obj))
    m = a["selected_layout"]["mirrors"]
    _check(checks, "tiny-selected-slash", len(m) == 1 and m[0]["cell"] == [2, 1]
           and m[0]["orientation"] == "/", str(m))
    sq = a["safe_sequence"]
    _check(checks, "tiny-one-install-step", sq["operation_count"] == 1
           and sq["operations"][0]["op"]["kind"] == "install_mirror", str(sq.get("sequence_key")))
    _check(checks, "tiny-final-rules", a["final_evaluation"]["all_rules_satisfied"] is True,
           json.dumps(a["final_evaluation"]["groups"], ensure_ascii=False))


def scenario_sample(checks: List[Dict[str, Any]]) -> None:
    if not os.path.exists(SAMPLE_PATH):
        _check(checks, "sample-file-present", False, SAMPLE_PATH)
        return
    with open(SAMPLE_PATH, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    outcome = solve_raw(raw)
    _check(checks, "sample-solve-ok", outcome.ok,
           f"{outcome.error_code}: {outcome.error_message}")
    a = outcome.answer
    obj = a["objectives"]
    _check(checks, "sample-zero-substitutes", obj["substitute_labels"] == 0, str(obj))
    _check(checks, "sample-one-changed-cell", obj["changed_current_cells"] == 1, str(obj))
    ch = [tuple(c) for c in obj["changed_cells"]]
    _check(checks, "sample-changed-is-m1-cell", ch == [(2, 2)], str(ch))
    mirrors = {(tuple(m["cell"]), m["piece_id"], m["orientation"])
               for m in a["selected_layout"]["mirrors"]}
    _check(checks, "sample-m1-rotated-to-slash", ((2, 2), "m1", "/") in mirrors, str(mirrors))
    _check(checks, "sample-pinned-m0-untouched", ((6, 3), "m0", "\\") in mirrors, str(mirrors))
    sq = a["safe_sequence"]
    _check(checks, "sample-single-rotate-sequence", sq["operation_count"] == 1
           and sq["operations"][0]["op"]["kind"] == "rotate_mirror"
           and sq["operations"][0]["op"]["cell"] == [2, 2],
           str([s["op"]["code"] for s in sq["operations"]]))
    rays = {(r["observer_id"], r["direction"]): r for r in a["final_evaluation"]["rays"]}
    _check(checks, "sample-O1-sees-ding",
           rays[("O1", "E")]["status"] == "visible" and rays[("O1", "E")]["text"] == "青铜鼎",
           rays[("O1", "E")]["reason"])
    _check(checks, "sample-O1-no-ad",
           rays[("O1", "E")]["text"] != "广告屏", "forbidden text hit")
    _check(checks, "sample-O2-sees-jia",
           rays[("O2", "W")]["status"] == "visible" and rays[("O2", "W")]["text"] == "甲骨文",
           rays[("O2", "W")]["reason"])
    _check(checks, "sample-O2-no-fun",
           rays[("O2", "W")]["text"] != "娱乐展板", "forbidden hit")
    o3s = rays[("O3", "S")]
    _check(checks, "sample-O3-S-sees-map",
           o3s["status"] == "visible" and o3s["text"] == "导览图", o3s["reason"])
    o3e = rays[("O3", "E")]
    _check(checks, "sample-O3-E-terminates", o3e["status"] in ("boundary", "loop", "wall"),
           f"{o3e['status']} {o3e['reason']}")
    _check(checks, "sample-all-groups", a["final_evaluation"]["all_rules_satisfied"] is True,
           json.dumps(a["final_evaluation"]["groups"], ensure_ascii=False))

    # Session + seal flow on the sample: execute the rotate, then seal L_ad
    # (the 广告屏 sign) -> replan must yield a remove-label continuation.
    store = SessionStore()
    sess = store.create(raw)
    _check(checks, "sample-session-plan", sess.plan_outcome is not None and sess.plan_outcome.get("ok"),
           str(sess.plan_outcome and sess.plan_outcome.get("error")))
    receipt = execute_operation(sess, {"step": 1})
    _check(checks, "sample-session-rotate-receipt",
           receipt["status"] == "confirmed" and receipt["seq"] == 1
           and receipt["op"]["kind"] == "rotate_mirror", json.dumps(receipt["op"], ensure_ascii=False))
    _check(checks, "sample-session-completed", sess.status == "completed", sess.status)
    sealed = apply_seal(sess, {"seal_labels": ["L_ad"], "reason": "封屏：广告屏展位被封"})
    _check(checks, "sample-seal-replan-ok", sealed["replan"].get("ok") is True,
           json.dumps(sealed["replan"], ensure_ascii=False)[:400])
    cont = sess.active_sequence or {}
    ops = cont.get("operations", [])
    _check(checks, "sample-seal-continuation-removes-label",
           len(ops) == 1 and ops[0]["op"]["kind"] == "remove_label"
           and ops[0]["op"]["label_id"] == "L_ad",
           json.dumps(ops, ensure_ascii=False)[:400])
    receipt2 = execute_operation(sess, {"step": 1})
    _check(checks, "sample-seal-remove-receipt", receipt2["seq"] == 2
           and receipt2["op"]["kind"] == "remove_label", "")
    hist = sess.history()
    kinds = [e.get("event") for e in hist]
    _check(checks, "sample-history-has-seal-and-receipts",
           "seal" in kinds and kinds.count("operation_confirmed") == 2, str(kinds))
    recs = sess.receipts()
    _check(checks, "sample-receipts-query", len(recs) == 2 and all(r["receipt_id"] for r in recs), "")


def scenario_move_sequence(checks: List[Dict[str, Any]]) -> None:
    """Moving a unique piece = remove + install; with no during constraints the
    shortest sequence is exactly those two ops and the op-id lex order is fixed."""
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
    p = _puzzle(raw)
    goal = { (2, 0): ("M", "p1", "/") }
    planner = SequencePlanner(p, p.during_groups)
    res = planner.plan(goal)
    _check(checks, "move-two-ops", res.found and res.operation_count == 2, res.reason or "")
    kinds = [s.op.kind for s in res.steps]
    _check(checks, "move-order-remove-then-install",
           kinds == ["remove_mirror", "install_mirror"], str(kinds))
    # Every post-step state is physically valid and rule-checked.
    for s in res.steps:
        _check(checks, f"move-step{s.index}-check", s.check["ok"] is True, json.dumps(s.check))
    _check(checks, "move-sequence-key-length", len(res.sequence_key) == 2, str(res.sequence_key))


def run_selftest() -> Dict[str, Any]:
    scenarios = [
        ("ray_semantics", scenario_ray_semantics),
        ("tiny_optimum", scenario_tiny_optimum),
        ("sample_end_to_end", scenario_sample),
        ("move_sequence", scenario_move_sequence),
    ]
    all_checks: List[Dict[str, Any]] = []
    failures: List[Dict[str, str]] = []
    for name, fn in scenarios:
        before = len(all_checks)
        try:
            fn(all_checks)
        except Exception as exc:  # noqa: BLE001
            failures.append({"scenario": name, "error": f"{type(exc).__name__}: {exc}",
                             "traceback": traceback.format_exc(limit=3)})
        scenario_checks = all_checks[before:]
        all_checks.append({"scenario": name, "checks": scenario_checks,
                           "passed": all(c["ok"] for c in scenario_checks) if scenario_checks else False})
    total = sum(len(s["checks"]) for s in all_checks if isinstance(s, dict) and "checks" in s)
    passed = sum(1 for c in all_checks if isinstance(c, dict) and "checks" in c
                 for _ in c["checks"] if _["ok"])
    ok = not failures and passed == total and total > 0
    return {"ok": ok, "total_checks": total, "passed_checks": passed,
            "failures": failures, "scenarios": all_checks}


if __name__ == "__main__":  # pragma: no cover
    report = run_selftest()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    sys.exit(0 if report["ok"] else 1)
