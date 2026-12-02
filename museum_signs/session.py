"""Stateful construction sessions: confirmed operations, receipts, history and
on-site screen-sealing (封屏) fact changes with mandatory recomputation.

Invariants
----------
* The authoritative layout only changes through confirmed single-cell
  operations; every confirmed operation gets an immutable receipt and an
  append-only history event.  Confirmed operations are never rolled back.
* A seal event immediately mutates the effective facts and triggers a full
  re-solve starting from the confirmed live state; unfinished steps are
  recomputed.  A confirmation of one operation never guarantees the next
  recommended operation is still applicable.
* Every applied operation is accepted only when its successor state satisfies
  the renovation-period rules; rejected attempts are recorded in history too.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .engine import evaluate
from .model import (
    Cell, Occ, Puzzle, PuzzleError, State, cell_key, deep_merge_patch,
    l_occ, m_occ, normalize_puzzle, occ_to_json, parse_cell, state_to_json,
)
from .sequence import (
    KIND_INSTALL_L, KIND_INSTALL_M, KIND_REMOVE_L, KIND_REMOVE_M,
    KIND_ROTATE_M, Op, SequencePlanner,
)
from .solver import SolveOutcome, solve_puzzle

DATA_DIR = os.environ.get("MIRROR_SIGN_DATA", "/workspace/runtime_data")


class OperationRejected(Exception):
    def __init__(self, code: str, message: str, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _short_id() -> str:
    return uuid.uuid4().hex[:10]


def goal_map_from_layout(layout: Mapping[str, Any]) -> Dict[Cell, Occ]:
    """Reconstruct an occ map from a ``selected_layout`` public dictionary."""
    goal: Dict[Cell, Occ] = {}
    for m in layout.get("mirrors", []):
        c = parse_cell(m["cell"], what="target mirror")
        goal[c] = m_occ(m.get("piece_id"), m.get("orientation"))
    for l in layout.get("labels", []):
        c = parse_cell(l["cell"], what="target label")
        goal[c] = l_occ(str(l["label_id"]))
    return goal


def op_from_dict(d: Mapping[str, Any]) -> Op:
    return Op(
        kind=str(d["kind"]),
        cell=parse_cell(d["cell"], what="op cell"),
        piece_id=d.get("piece_id"),
        orientation=d.get("orientation"),
        old_orientation=d.get("old_orientation"),
        label_id=d.get("label_id"),
        op_id=str(d.get("op_id", "")),
    )


def invoke_borrow_gate(session: "Session", pid: Optional[str]) -> bool:
    """Apply the shared-warehouse install gate for a managed session.

    Returns ``True`` when ``pid`` is a warehouse asset declared for this hall
    and the install is currently lawful (the hall picked the containing order
    and the clock is before the return deadline).  Returns ``False`` when the
    id is outside the borrowing overlay, so the legacy puzzle-catalog rules
    apply unchanged.  The gate raises :class:`OperationRejected` for a declared
    borrowed piece that cannot be installed at the current clock.
    """
    gate = getattr(session, "borrow_gate", None)
    if gate is None or pid is None:
        return False
    return bool(gate(session.sid, pid))


# Request field aliases -> canonical operation kind.
_KIND_ALIASES = {
    "install_mirror": KIND_INSTALL_M, "install-mirror": KIND_INSTALL_M,
    "install": KIND_INSTALL_M, "place": KIND_INSTALL_M, "mount": KIND_INSTALL_M,
    "remove_mirror": KIND_REMOVE_M, "remove-mirror": KIND_REMOVE_M,
    "remove": KIND_REMOVE_M, "demolish": KIND_REMOVE_M, "uninstall": KIND_REMOVE_M,
    "rotate_mirror": KIND_ROTATE_M, "rotate-mirror": KIND_ROTATE_M,
    "rotate": KIND_ROTATE_M, "turn": KIND_ROTATE_M, "spin": KIND_ROTATE_M,
    "install_label": KIND_INSTALL_L, "install-label": KIND_INSTALL_L,
    "install_sign": KIND_INSTALL_L, "install_sign_label": KIND_INSTALL_L,
    "add_label": KIND_INSTALL_L,
    "remove_label": KIND_REMOVE_L, "remove-label": KIND_REMOVE_L,
    "remove_sign": KIND_REMOVE_L, "delete_label": KIND_REMOVE_L,
}


class Session:
    def __init__(self, raw: Mapping[str, Any], puzzle: Puzzle, outcome: SolveOutcome):
        self.sid = "S-" + _short_id()
        self.created_at = now_iso()
        self.raw: Dict[str, Any] = dict(raw)
        self.puzzle = puzzle
        self.state_map: Dict[Cell, Occ] = dict(puzzle.current)
        self.events: List[Dict[str, Any]] = []
        self.confirmed_count = 0
        self.rejected_count = 0
        self.seal_count = 0
        self.plan_version = 0
        self.plan_outcome: Optional[Dict[str, Any]] = outcome.to_dict()
        self.committed_goal: Optional[Dict[Cell, Occ]] = None
        self.active_sequence: Optional[Dict[str, Any]] = None
        self.status = "planned" if outcome.ok else "blocked"
        self.pinned_extra: set[Cell] = set()
        self.lock = threading.RLock()
        self.audit_path: Optional[str] = None
        try:
            os.makedirs(os.path.join(DATA_DIR, "history"), exist_ok=True)
            self.audit_path = os.path.join(DATA_DIR, "history", f"{self.sid}.jsonl")
        except OSError:
            self.audit_path = None
        self._record({
            "event": "session_created", "at": self.created_at,
            "solve_ok": outcome.ok,
            "error": outcome.error_code if not outcome.ok else None,
        })
        if outcome.ok and outcome.answer:
            self._adopt_plan(outcome.answer, bump_version=False)

    # -- event / audit -----------------------------------------------------
    def _record(self, event: Dict[str, Any]) -> Dict[str, Any]:
        event.setdefault("event_id", "E-" + _short_id())
        event.setdefault("at", now_iso())
        self.events.append(event)
        if self.audit_path:
            try:
                with open(self.audit_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
            except OSError:
                pass
        return event

    def history(self, *, event_type: Optional[str] = None,
                limit: Optional[int] = None) -> List[Dict[str, Any]]:
        evs = self.events
        if event_type:
            evs = [e for e in evs if e.get("event") == event_type
                   or e.get("type") == event_type]
        if limit:
            evs = evs[-limit:]
        return [json.loads(json.dumps(e, ensure_ascii=False, default=str)) for e in evs]

    def receipts(self) -> List[Dict[str, Any]]:
        return [e["receipt"] for e in self.events if e.get("event") == "operation_confirmed"]

    # -- plan adoption -----------------------------------------------------
    def _adopt_plan(self, answer: Mapping[str, Any], *, bump_version: bool = True) -> None:
        layout = answer.get("selected_layout")
        if layout:
            self.committed_goal = goal_map_from_layout(layout)
        seq = answer.get("safe_sequence")
        if isinstance(seq, Mapping) and seq.get("found"):
            self.active_sequence = dict(seq)
        else:
            self.active_sequence = None
        if bump_version:
            self.plan_version += 1
        if self.status != "completed":
            self.status = "planned"

    def state_tuple(self) -> State:
        return tuple((c, self.state_map.get(c)) for c in self.puzzle.decision_cells)

    def public(self, *, include_history: bool = False) -> Dict[str, Any]:
        next_op = None
        if self.active_sequence and self.active_sequence.get("operations"):
            next_op = self.active_sequence["operations"][0]["op"]
        current = state_to_json(self.state_tuple())
        out = {
            "session_id": self.sid,
            "created_at": self.created_at,
            "status": self.status,
            "plan_version": self.plan_version,
            "seal_count": self.seal_count,
            "confirmed_operation_count": self.confirmed_count,
            "rejected_attempt_count": self.rejected_count,
            "current_layout": current,
            "next_operation": next_op,
            "active_sequence": self.active_sequence,
            "plan": self.plan_outcome,
            "pinned_cells": [list(c) for c in sorted(self.puzzle.pinned_cells | self.pinned_extra)],
            "warnings": list(self.puzzle.warnings),
        }
        if include_history:
            out["history"] = self.history()
        return out


class SessionStore:
    def __init__(self) -> None:
        self._sessions: Dict[str, Session] = {}
        self._lock = threading.RLock()

    def create(self, raw: Mapping[str, Any]) -> Session:
        puzzle = normalize_puzzle(raw)
        outcome = solve_puzzle(puzzle)
        with self._lock:
            s = Session(raw=puzzle.raw, puzzle=puzzle, outcome=outcome)
            self._sessions[s.sid] = s
            return s

    def get(self, sid: str) -> Session:
        with self._lock:
            s = self._sessions.get(sid)
        if s is None:
            raise KeyError(sid)
        return s

    def add_restored(self, s: Session) -> None:
        """Register a session reconstructed from a persistence snapshot."""
        with self._lock:
            self._sessions[s.sid] = s

    def list(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [{
                "session_id": s.sid, "created_at": s.created_at, "status": s.status,
                "plan_version": s.plan_version, "seal_count": s.seal_count,
                "confirmed_operation_count": s.confirmed_count,
                "scenario": s.puzzle.name,
            } for s in self._sessions.values()]


# ---------------------------------------------------------------------------
# operation construction / validation / application
# ---------------------------------------------------------------------------

def _resolve_request_op(session: Session, req: Mapping[str, Any]) -> Op:
    """Turn an HTTP operation request into a concrete Op validated against facts."""
    # 1) Execute the n-th step of the current recommended sequence.
    if "step" in req and req["step"] is not None and "op" not in req:
        try:
            n = int(req["step"])
        except (TypeError, ValueError) as exc:
            raise OperationRejected("BAD_REQUEST", f"step must be an integer: {req['step']!r}") from exc
        if not session.active_sequence or not session.active_sequence.get("operations"):
            raise OperationRejected("NO_ACTIVE_SEQUENCE",
                                    "no recommended sequence; call replan or submit an explicit op")
        ops = session.active_sequence["operations"]
        if n < 1 or n > len(ops):
            raise OperationRejected("STEP_OUT_OF_RANGE", f"step {n} outside 1..{len(ops)}")
        return op_from_dict(ops[n - 1]["op"])

    body = req.get("op") if isinstance(req.get("op"), Mapping) else req
    if not isinstance(body, Mapping):
        raise OperationRejected("BAD_REQUEST", "operation body must be an object")

    kind_raw = body.get("type") or body.get("action") or body.get("kind") or body.get("op")
    if kind_raw is None:
        # Infer from presence of fields.
        if "label_id" in body and body.get("cell") is None:
            kind_raw = KIND_INSTALL_L
        elif "orientation" in body and body.get("piece_id") is not None:
            kind_raw = KIND_INSTALL_M
        else:
            raise OperationRejected("BAD_REQUEST",
                                    "missing operation type/action (install_mirror/remove_mirror/"
                                    "rotate_mirror/install_label/remove_label)")
    kind = _KIND_ALIASES.get(str(kind_raw).strip().lower())
    if kind is None:
        raise OperationRejected("UNKNOWN_OP_KIND", f"unknown operation kind {kind_raw!r}")

    puzzle = session.puzzle

    if kind in (KIND_INSTALL_L, KIND_REMOVE_L) and body.get("label_id") is not None and body.get("cell") is None:
        lab = next((l for l in puzzle.labels if l.id == str(body["label_id"])), None)
        if lab is None:
            raise OperationRejected("UNKNOWN_LABEL", f"label {body['label_id']!r} is not in the current catalog")
        cell = lab.cell
    else:
        if body.get("cell") is None and kind in (KIND_INSTALL_L, KIND_REMOVE_L):
            raise OperationRejected("BAD_REQUEST", "label operation requires cell or label_id")
        cell = parse_cell(body.get("cell"), what="operation cell")
        if not puzzle.in_bounds(cell):
            raise OperationRejected("OUT_OF_BOUNDS", f"operation cell {cell} outside grid")

    if puzzle.is_pinned(cell) or cell in session.pinned_extra:
        raise OperationRejected("PINNED_CELL_IMMUTABLE",
                                f"cell {cell} holds a nailed-down piece; operations on it are forbidden")

    cur = session.state_map.get(cell)

    if kind == KIND_INSTALL_M:
        pid = body.get("piece_id")
        pid = str(pid) if pid is not None else None
        ori = body.get("orientation") or body.get("to") or body.get("orient")
        if ori is None:
            raise OperationRejected("BAD_REQUEST", "install_mirror requires orientation")
        from .model import norm_orientation
        ori = norm_orientation(ori)
        if ori not in puzzle.table:
            raise OperationRejected("UNKNOWN_ORIENTATION", f"orientation {ori!r} not in reflection table")
        # Shared-warehouse borrowed pieces are gated by the borrowing service
        # (checked out by this hall and before the return deadline) and are not
        # required to exist in the puzzle's own piece catalog.
        borrowed = invoke_borrow_gate(session, pid)
        if not borrowed and puzzle.inventory_mode:
            piece = puzzle.piece(pid)
            if piece is None:
                raise OperationRejected("UNKNOWN_PIECE", f"piece {pid!r} not in catalog")
            if ori not in piece.orientations:
                raise OperationRejected("ORIENTATION_NOT_ALLOWED",
                                       f"piece {pid} cannot take orientation {ori!r}")
        if puzzle.inventory_mode or borrowed:
            for c, o in session.state_map.items():
                if o is not None and o[0] == "M" and o[1] == pid and c != cell:
                    raise OperationRejected("PIECE_ALREADY_PLACED",
                                            f"piece {pid} is already at {list(c)}; move it via remove+install")
        if cell in puzzle.walls or cell in puzzle.blocked:
            raise OperationRejected("CELL_IMPASSABLE", f"cell {cell} is a wall/blocked cell")
        if cell not in puzzle.slots:
            raise OperationRejected("CELL_NOT_A_SLOT", f"cell {cell} is not a mirror installable slot")
        if cur is not None:
            raise OperationRejected("CELL_OCCUPIED",
                                    f"cell {cell} already occupied by {occ_to_json(cur)}")
        return Op(kind, cell=cell, piece_id=pid, orientation=ori)

    if kind == KIND_REMOVE_M:
        if cur is None or cur[0] != "M":
            raise OperationRejected("NOT_A_MIRROR_CELL", f"cell {cell} has no mirror to remove")
        pid = body.get("piece_id")
        if pid is not None and str(pid) != (cur[1] or ""):
            raise OperationRejected("PIECE_MISMATCH",
                                    f"cell {cell} holds piece {cur[1]!r}, request names {pid!r}")
        return Op(kind, cell=cell, piece_id=cur[1], old_orientation=cur[2])

    if kind == KIND_ROTATE_M:
        new_ori = body.get("orientation") or body.get("to") or body.get("new_orientation")
        if new_ori is None:
            raise OperationRejected("BAD_REQUEST", "rotate_mirror requires target orientation")
        from .model import norm_orientation
        new_ori = norm_orientation(new_ori)
        if cur is None or cur[0] != "M":
            raise OperationRejected("NOT_A_MIRROR_CELL", f"cell {cell} has no mirror to rotate")
        if new_ori == cur[2]:
            raise OperationRejected("NO_CHANGE", f"mirror at {cell} already oriented {new_ori!r}")
        allowed = puzzle.orientations_for(cur[1])
        if new_ori not in allowed:
            raise OperationRejected("ORIENTATION_NOT_ALLOWED",
                                    f"piece {cur[1]} cannot rotate to {new_ori!r}; allowed={list(allowed)}")
        return Op(kind, cell=cell, piece_id=cur[1], old_orientation=cur[2], orientation=new_ori)

    if kind == KIND_INSTALL_L:
        lid = str(body.get("label_id"))
        lab = next((l for l in puzzle.labels if l.id == lid), None)
        if lab is None:
            raise OperationRejected("UNKNOWN_LABEL", f"label {lid!r} not in catalog")
        if lab.cell != cell:
            raise OperationRejected("LABEL_CELL_MISMATCH",
                                    f"label {lid} belongs at {list(lab.cell)}, not {list(cell)}")
        if cell in puzzle.walls or cell in puzzle.blocked:
            raise OperationRejected("CELL_IMPASSABLE", f"cell {cell} is a wall/blocked cell")
        if cur is not None:
            raise OperationRejected("CELL_OCCUPIED", f"cell {cell} already occupied by {occ_to_json(cur)}")
        return Op(kind, cell=cell, label_id=lid)

    if kind == KIND_REMOVE_L:
        lid = body.get("label_id")
        if cur is None or cur[0] != "L":
            raise OperationRejected("NOT_A_LABEL_CELL", f"cell {cell} has no active label")
        if lid is not None and str(lid) != cur[1]:
            raise OperationRejected("LABEL_MISMATCH",
                                    f"cell {cell} holds label {cur[1]!r}, request names {lid!r}")
        return Op(kind, cell=cell, label_id=cur[1])

    raise OperationRejected("UNKNOWN_OP_KIND", f"unhandled operation kind {kind!r}")


def validate_concrete_op(session: Session, op: Op) -> None:
    """Generic legality backstop applied to every committed operation, including
    ops resolved from a previously recommended step (a confirmation never
    guarantees the next step is still applicable after facts/state drift)."""
    puzzle = session.puzzle
    c = op.cell
    if not puzzle.in_bounds(c):
        raise OperationRejected("OUT_OF_BOUNDS", f"operation cell {c} outside grid")
    if puzzle.is_pinned(c) or c in session.pinned_extra:
        raise OperationRejected("PINNED_CELL_IMMUTABLE",
                                f"cell {c} holds a nailed-down piece; operations on it are forbidden")
    cur = session.state_map.get(c)
    from .model import norm_orientation
    if op.kind == KIND_INSTALL_M:
        ori = norm_orientation(op.orientation or "")
        if ori not in puzzle.table:
            raise OperationRejected("UNKNOWN_ORIENTATION", f"orientation {ori!r} not in table")
        if c in puzzle.walls or c in puzzle.blocked:
            raise OperationRejected("CELL_IMPASSABLE", f"cell {c} is wall/blocked")
        if c not in puzzle.slots:
            raise OperationRejected("CELL_NOT_A_SLOT", f"cell {c} is not a mirror slot")
        if cur is not None:
            raise OperationRejected("CELL_OCCUPIED", f"cell {c} occupied by {occ_to_json(cur)}")
        pid = op.piece_id
        borrowed = invoke_borrow_gate(session, pid)
        if not borrowed and puzzle.inventory_mode:
            if pid is None or puzzle.piece(pid) is None:
                raise OperationRejected("UNKNOWN_PIECE", f"piece {pid!r} not in catalog")
            if ori not in puzzle.piece(pid).orientations:
                raise OperationRejected("ORIENTATION_NOT_ALLOWED",
                                       f"piece {pid} cannot use {ori!r}")
        if puzzle.inventory_mode or borrowed:
            for cc, o in session.state_map.items():
                if o is not None and o[0] == "M" and o[1] == pid and cc != c:
                    raise OperationRejected("PIECE_ALREADY_PLACED",
                                            f"piece {pid} already at {list(cc)}")
    elif op.kind == KIND_REMOVE_M:
        if cur is None or cur[0] != "M":
            raise OperationRejected("NOT_A_MIRROR_CELL", f"cell {c} has no mirror")
        if op.piece_id and cur[1] != op.piece_id:
            raise OperationRejected("PIECE_MISMATCH", f"cell {c} holds {cur[1]!r}")
    elif op.kind == KIND_ROTATE_M:
        if cur is None or cur[0] != "M":
            raise OperationRejected("NOT_A_MIRROR_CELL", f"cell {c} has no mirror")
        new_ori = norm_orientation(op.orientation or "")
        if new_ori == cur[2]:
            raise OperationRejected("NO_CHANGE", f"mirror at {c} already {new_ori!r}")
        if new_ori not in puzzle.orientations_for(cur[1]):
            raise OperationRejected("ORIENTATION_NOT_ALLOWED",
                                    f"piece {cur[1]} cannot rotate to {new_ori!r}")
    elif op.kind == KIND_INSTALL_L:
        lab = next((l for l in puzzle.labels if l.id == op.label_id), None)
        if lab is None:
            raise OperationRejected("UNKNOWN_LABEL", f"label {op.label_id!r} not in catalog")
        if lab.cell != c:
            raise OperationRejected("LABEL_CELL_MISMATCH",
                                    f"label {lab.id} belongs at {list(lab.cell)}")
        if c in puzzle.walls or c in puzzle.blocked:
            raise OperationRejected("CELL_IMPASSABLE", f"cell {c} is wall/blocked")
        if cur is not None:
            raise OperationRejected("CELL_OCCUPIED", f"cell {c} occupied by {occ_to_json(cur)}")
    elif op.kind == KIND_REMOVE_L:
        if cur is None or cur[0] != "L":
            raise OperationRejected("NOT_A_LABEL_CELL", f"cell {c} has no active label")
        if op.label_id and cur[1] != op.label_id:
            raise OperationRejected("LABEL_MISMATCH", f"cell {c} holds {cur[1]!r}")


def _apply_op_map(state_map: Dict[Cell, Occ], op: Op) -> Dict[Cell, Occ]:
    m = dict(state_map)
    if op.kind == KIND_INSTALL_M:
        m[op.cell] = m_occ(op.piece_id, op.orientation or "")
    elif op.kind == KIND_INSTALL_L:
        m[op.cell] = l_occ(op.label_id or "")
    elif op.kind in (KIND_REMOVE_M, KIND_REMOVE_L):
        m.pop(op.cell, None)
    elif op.kind == KIND_ROTATE_M:
        cur = m.get(op.cell)
        pid = cur[1] if cur is not None else op.piece_id
        m[op.cell] = m_occ(pid, op.orientation or "")
    return m


def _rule_check(puzzle: Puzzle, state_map: Mapping[Cell, Occ]) -> Dict[str, Any]:
    st = tuple((c, state_map.get(c)) for c in puzzle.decision_cells)
    ev = evaluate(puzzle, dict(st), puzzle.during_groups)
    return {
        "ok": ev.all_ok,
        "visible_texts": sorted(ev.visible_texts.keys()),
        "groups": [{"group_id": g.group.id, "ok": g.ok, "must_ok": g.must_ok,
                    "missing_texts": g.missing, "forbidden_hits": g.forbidden_hits}
                   for g in ev.groups],
    }


def execute_operation(session: Session, req: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate and apply one operation; return the receipt. Raises OperationRejected."""
    with session.lock:
        try:
            op = _resolve_request_op(session, req)
            validate_concrete_op(session, op)
        except OperationRejected as exc:
            session.rejected_count += 1
            session._record({"event": "operation_rejected", "request": _json_safe(req),
                             "code": exc.code, "message": exc.message,
                             "details": exc.details})
            raise

        before = session.state_map.get(op.cell)
        candidate_map = _apply_op_map(session.state_map, op)
        check = _rule_check(session.puzzle, candidate_map)
        if not check["ok"]:
            session.rejected_count += 1
            session._record({
                "event": "operation_rejected",
                "request": _json_safe(req), "op": op.to_dict(),
                "code": "STEP_VIOLATES_DURING_RULES",
                "message": "successor state fails renovation-period guidance/forbidden rules",
                "rule_check": check,
            })
            raise OperationRejected("STEP_VIOLATES_DURING_RULES",
                                   "operation would break during-construction requirements",
                                   {"rule_check": check})

        # Commit the confirmed operation (never rolled back).
        session.state_map = candidate_map
        session.confirmed_count += 1
        seq_no = session.confirmed_count
        after = session.state_map.get(op.cell)
        receipt = {
            "receipt_id": f"R-{session.sid[-6:]}-{seq_no:04d}",
            "session_id": session.sid,
            "seq": seq_no,
            "type": "operation_receipt",
            "status": "confirmed",
            "applied_at": now_iso(),
            "op": op.to_dict(),
            "before_occupant": occ_to_json(before),
            "after_occupant": occ_to_json(after),
            "rule_check": check,
            "state_layout": state_to_json(
                tuple((c, session.state_map.get(c)) for c in session.puzzle.decision_cells)),
        }
        session._record({"event": "operation_confirmed", "seq": seq_no, "receipt": receipt})

        # Progress / completion / continuation recomputation.
        completed = False
        if session.committed_goal is not None:
            goal_state = tuple((c, session.committed_goal.get(c))
                               for c in session.puzzle.decision_cells)
            live_state = session.state_tuple()
            if live_state == goal_state:
                completed = True
                session.status = "completed"
                final_ev = evaluate(session.puzzle, dict(live_state), session.puzzle.groups)
                session._record({"event": "layout_completed", "at": now_iso(),
                                "final_all_rules_satisfied": final_ev.all_ok,
                                "final_groups": [g.to_dict() for g in final_ev.groups]})
                session.active_sequence = {"found": True, "operation_count": 0,
                                            "sequence_key": [], "operations": []}
                receipt["completion"] = {"completed": True,
                                         "final_all_rules_satisfied": final_ev.all_ok}
            else:
                planner = SequencePlanner(session.puzzle, session.puzzle.during_groups)
                res = planner.plan(session.committed_goal, start_state=live_state,
                                   check_start=False)
                session.active_sequence = res.to_dict(with_checks=True)
                session.status = "executing"
        else:
            session.status = "executing"

        receipt["completion"] = receipt.get("completion", {"completed": completed})
        return receipt


# ---------------------------------------------------------------------------
# seal / fact changes and replanning
# ---------------------------------------------------------------------------

_SEAL_LIST_KEYS = {
    "block_cells": "walls", "seal_cells": "walls", "blocked_cells": "walls",
    "add_walls": "walls", "wall_cells": "walls",
    "add_occupied": "occupied", "add_blocked": "occupied",
    "occupied_cells": "occupied", "obstacles": "occupied",
    "seal_slots": "mirror_slots", "remove_slots": "mirror_slots",
    "seal_labels": "remove_label_ids", "remove_labels": "remove_label_ids",
    "seal_label_ids": "remove_label_ids",
}


def apply_seal(session: Session, patch: Mapping[str, Any], reason: Optional[str] = None) -> Dict[str, Any]:
    """Apply an on-site sealing event and recompute the formal plan."""
    with session.lock:
        session.seal_count += 1
        merged = json.loads(json.dumps(dict(session.raw), ensure_ascii=False))

        # Coordinate-list convenience fields.
        for src, dst in _SEAL_LIST_KEYS.items():
            if src in patch and patch[src] is not None:
                values = patch[src] if isinstance(patch[src], list) else [patch[src]]
                if dst == "remove_label_ids":
                    merged.setdefault("_seal_remove_label_ids", [])
                    for v in values:
                        merged["_seal_remove_label_ids"].append(str(v))
                else:
                    merged.setdefault(dst, [])
                    for v in values:
                        if isinstance(v, (list, tuple)) and len(v) == 2:
                            item = [int(v[0]), int(v[1])]
                        elif isinstance(v, Mapping):
                            item = [int(v.get("x", v.get("col"))), int(v.get("y", v.get("row")))]
                        else:
                            item = v
                        if item not in merged[dst]:
                            merged[dst].append(item)

        if "pin_cells" in patch and patch["pin_cells"]:
            for v in patch["pin_cells"]:
                c = parse_cell(v, what="pin_cell")
                session.pinned_extra.add(c)
            merged["_pin_cells"] = [list(c) for c in session.pinned_extra]

        for key in ("rules", "groups"):
            if key in patch:
                merged["groups"] = patch[key]
        for key in ("renovation_rules", "during_rules", "construction_rules"):
            if key in patch:
                merged["renovation_rules"] = patch[key]
        if "reflection_table" in patch:
            rt = merged.get("reflection_table")
            if isinstance(rt, Mapping) and isinstance(patch["reflection_table"], Mapping):
                rt.update(patch["reflection_table"])
            else:
                merged["reflection_table"] = patch["reflection_table"]
        for k, v in patch.items():
            if k in _SEAL_LIST_KEYS or k in ("pin_cells", "rules", "groups",
                                              "renovation_rules", "during_rules",
                                              "construction_rules", "reflection_table",
                                              "reason"):
                continue
            merged[k] = v

        # Remove sealed label catalog entries.
        removed_label_ids = set(merged.pop("_seal_remove_label_ids", []))
        if removed_label_ids:
            merged["labels"] = [l for l in merged.get("labels", [])
                                if not (isinstance(l, Mapping) and str(l.get("id")) in removed_label_ids)
                                and not (isinstance(l, str) and l in removed_label_ids)]

        session.raw = merged
        try:
            puzzle = normalize_puzzle(merged,
                                      baseline_state=session.state_tuple(),
                                      pinned_extra=session.pinned_extra)
        except PuzzleError as exc:
            event = session._record({
                "event": "seal", "reason": reason or patch.get("reason"),
                "patch": _json_safe(patch), "applied_at": now_iso(),
                "replan_ok": False, "error": exc.code, "message": exc.message,
            })
            session.status = "blocked"
            return {"seal_event": event, "replan": {"ok": False, "error": exc.code,
                                                     "message": exc.message}}

        session.puzzle = puzzle
        outcome = solve_puzzle(puzzle, check_start_compliant=False)
        session.plan_outcome = outcome.to_dict()
        session.plan_version += 1
        if outcome.ok and outcome.answer:
            session._adopt_plan(outcome.answer, bump_version=False)
            session.status = "planned"
        else:
            session.status = "blocked"
        event = session._record({
            "event": "seal", "reason": reason or patch.get("reason"),
            "patch": _json_safe(patch), "applied_at": now_iso(),
            "replan_ok": outcome.ok,
            "replan_error": outcome.error_code,
            "plan_version": session.plan_version,
            "selected_objective": (outcome.answer or {}).get("objectives") if outcome.ok else None,
        })
        return {"seal_event": event, "replan": outcome.to_dict()}


def replan_session(session: Session) -> Dict[str, Any]:
    """Full re-optimization from the confirmed live state under current facts."""
    with session.lock:
        try:
            puzzle = normalize_puzzle(session.raw,
                                       baseline_state=session.state_tuple(),
                                       pinned_extra=session.pinned_extra)
        except PuzzleError as exc:
            return {"ok": False, "error": exc.code, "message": exc.message}
        session.puzzle = puzzle
        outcome = solve_puzzle(puzzle, check_start_compliant=False)
        session.plan_outcome = outcome.to_dict()
        session.plan_version += 1
        if outcome.ok and outcome.answer:
            session._adopt_plan(outcome.answer, bump_version=False)
            session.status = "planned"
        else:
            session.status = "blocked"
        session._record({"event": "replan", "at": now_iso(), "replan_ok": outcome.ok,
                         "error": outcome.error_code, "plan_version": session.plan_version})
        return outcome.to_dict()


def _json_safe(obj: Any) -> Any:
    try:
        json.dumps(obj, ensure_ascii=False)
        return obj
    except (TypeError, ValueError):
        return json.loads(json.dumps(obj, ensure_ascii=False, default=str))
