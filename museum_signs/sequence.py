"""Shortest safe single-cell construction sequence.

A construction step is exactly one single-cell operation:

* ``install_mirror`` / ``install_label``  (place one furnishing)
* ``remove_mirror`` / ``remove_label``  (clear one cell; moving a piece is
  remove followed by install, hence two steps)
* ``rotate_mirror``                      (change orientation in place)

Rules honoured by the planner:

* pinned/fixed cells are never touched;
* a physical piece id is present on at most one cell at a time;
* every state reached AFTER an operation must satisfy the renovation-period
  rule set (the ``during`` groups);
* temporary pieces are simply catalog pieces installed mid-sequence and
  removed before the exact target layout is reached;
* among minimum-length sequences the winner is the lexicographically smallest
  sequence of stable catalog operation numbers (``OP-0001`` ...), where the
  catalog is ordered by cell coordinates then operation kind then piece/label
  number and orientation.

Search is a best-first search keyed by ``(operation count, op-id tuple)`` so
the returned path is optimal on both criteria.
"""

from __future__ import annotations

import heapq
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .engine import Evaluation, evaluate
from .model import (
    Cell, Group, Occ, Puzzle, State, cell_key, l_occ, m_occ, occ_to_json,
)
from .optimize import build_domains

KIND_INSTALL_M = "install_mirror"
KIND_REMOVE_M = "remove_mirror"
KIND_ROTATE_M = "rotate_mirror"
KIND_INSTALL_L = "install_label"
KIND_REMOVE_L = "remove_label"

# Fixed total order for the operation catalog (prose lists install/remove/rotate).
KIND_RANK = {KIND_INSTALL_M: 0, KIND_INSTALL_L: 0,
             KIND_REMOVE_M: 1, KIND_REMOVE_L: 1,
             KIND_ROTATE_M: 2}


@dataclass
class Op:
    kind: str
    cell: Cell
    piece_id: Optional[str] = None
    orientation: Optional[str] = None        # install target / rotate new orientation
    old_orientation: Optional[str] = None     # rotate old orientation / removed orientation
    label_id: Optional[str] = None
    op_id: str = ""

    def signature(self) -> Tuple[Any, ...]:
        if self.kind == KIND_INSTALL_M:
            return ("IM", self.cell, self.piece_id, self.orientation)
        if self.kind == KIND_REMOVE_M:
            return ("RM", self.cell, self.piece_id, self.old_orientation)
        if self.kind == KIND_ROTATE_M:
            return ("TM", self.cell, self.piece_id, self.old_orientation, self.orientation)
        if self.kind == KIND_INSTALL_L:
            return ("IL", self.cell, self.label_id)
        if self.kind == KIND_REMOVE_L:
            return ("RL", self.cell, self.label_id)
        raise ValueError(f"unknown op kind {self.kind}")

    def sort_key(self) -> Tuple[Any, ...]:
        ident = self.piece_id if self.piece_id is not None else (self.label_id or "")
        return (self.cell[0], self.cell[1], KIND_RANK[self.kind],
                ident or "", self.old_orientation or "", self.orientation or "")

    def code(self) -> str:
        c = cell_key(self.cell)
        if self.kind == KIND_INSTALL_M:
            return f"INSTALL_MIRROR@{c}:{self.piece_id or '-'}:{self.orientation}"
        if self.kind == KIND_REMOVE_M:
            return f"REMOVE_MIRROR@{c}:{self.piece_id or '-'}:{self.old_orientation}"
        if self.kind == KIND_ROTATE_M:
            return f"ROTATE_MIRROR@{c}:{self.piece_id or '-'}:{self.old_orientation}->{self.orientation}"
        if self.kind == KIND_INSTALL_L:
            return f"INSTALL_LABEL@{c}:{self.label_id}"
        return f"REMOVE_LABEL@{c}:{self.label_id}"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "op_id": self.op_id,
            "kind": self.kind,
            "code": self.code(),
            "cell": list(self.cell),
            "piece_id": self.piece_id,
            "orientation": self.orientation,
            "old_orientation": self.old_orientation,
            "label_id": self.label_id,
        }


@dataclass
class Step:
    index: int
    op: Op
    before: Optional[Occ]
    after: Optional[Occ]
    check: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "step": self.index,
            "op": self.op.to_dict(),
            "before": occ_to_json(self.before),
            "after": occ_to_json(self.after),
            "rule_check": self.check,
        }


@dataclass
class SequenceResult:
    found: bool
    steps: List[Step] = field(default_factory=list)
    operation_count: int = 0
    sequence_key: List[str] = field(default_factory=list)
    explored_states: int = 0
    reason: Optional[str] = None
    start_compliant: bool = True
    start_violations: List[Dict[str, Any]] = field(default_factory=list)
    truncated: bool = False
    elapsed_sec: float = 0.0

    def to_dict(self, *, with_checks: bool = True) -> Dict[str, Any]:
        return {
            "found": self.found,
            "operation_count": self.operation_count,
            "sequence_key": self.sequence_key,
            "operations": [s.to_dict() for s in self.steps] if with_checks
                           else [{"step": s.index, "op_id": s.op.op_id, "code": s.op.code()}
                                 for s in self.steps],
            "explored_states": self.explored_states,
            "reason": self.reason,
            "start_compliant": self.start_compliant,
            "start_violations": self.start_violations,
            "truncated": self.truncated,
            "elapsed_sec": round(self.elapsed_sec, 4),
        }


class SequencePlanner:
    def __init__(self, puzzle: Puzzle, during_groups: Sequence[Group],
                 max_states: Optional[int] = None, time_budget: Optional[float] = None):
        self.puzzle = puzzle
        self.cells: Tuple[Cell, ...] = puzzle.decision_cells
        self.during_groups = tuple(during_groups)
        self.max_states = max_states or int(puzzle.options.get("max_sequence_states", 300_000))
        self.time_budget = time_budget if time_budget is not None else float(
            puzzle.options.get("time_budget_sec", 30.0))
        self.domains = build_domains(puzzle)
        self.sig_to_id: Dict[Tuple[Any, ...], str] = {}
        self.catalog: List[Op] = []
        self._build_catalog()
        self._ok_cache: Dict[State, bool] = {}

    # -- catalog / numbering ----------------------------------------------
    def _build_catalog(self) -> None:
        raw_ops: List[Op] = []
        seen_sig: set[Tuple[Any, ...]] = set()

        def add(op: Op) -> None:
            sig = op.signature()
            if sig in seen_sig:
                return
            seen_sig.add(sig)
            raw_ops.append(op)

        for c in self.cells:
            if self.puzzle.is_pinned(c):
                continue
            for opt in self.domains.get(c, [None]):
                if opt is None:
                    continue
                kind, ident, ori = opt
                if kind == "M":
                    add(Op(KIND_INSTALL_M, c, piece_id=ident, orientation=ori))
                    add(Op(KIND_REMOVE_M, c, piece_id=ident, old_orientation=ori))
                    for o2 in self.puzzle.orientations_for(ident):
                        if o2 != ori:
                            add(Op(KIND_ROTATE_M, c, piece_id=ident,
                                   old_orientation=ori, orientation=o2))
                else:
                    add(Op(KIND_INSTALL_L, c, label_id=ident))
                    add(Op(KIND_REMOVE_L, c, label_id=ident))
            # removals of baseline occupants that may not be in target domains
            cur = self.puzzle.current.get(c)
            if cur is not None:
                kind, ident, ori = cur
                if kind == "M":
                    add(Op(KIND_REMOVE_M, c, piece_id=ident, old_orientation=ori))
                elif kind == "L":
                    add(Op(KIND_REMOVE_L, c, label_id=ident))

        raw_ops.sort(key=lambda o: o.sort_key())
        width = max(4, len(str(len(raw_ops))))
        for i, op in enumerate(raw_ops, start=1):
            op.op_id = f"OP-{i:0{width}d}"
            self.sig_to_id[op.signature()] = op.op_id
        self.catalog = raw_ops

    def op_id_for(self, op: Op) -> str:
        oid = self.sig_to_id.get(op.signature())
        if oid is None:  # defensive: number unknown descriptor by its code hash order
            oid = f"OP-X{abs(hash(op.signature())) % 100000:05d}"
            op.op_id = oid
        else:
            op.op_id = oid
        return oid

    # -- state helpers ------------------------------------------------------
    def state_from_map(self, m: Mapping[Cell, Optional[Occ]]) -> State:
        return tuple((c, m.get(c)) for c in self.cells)

    def map_from_state(self, st: State) -> Dict[Cell, Optional[Occ]]:
        return dict(st)

    def during_ok(self, st: State) -> bool:
        cached = self._ok_cache.get(st)
        if cached is not None:
            return cached
        ev = evaluate(self.puzzle, dict(st), self.during_groups)
        self._ok_cache[st] = ev.all_ok
        return ev.all_ok

    def during_evaluation(self, st: State) -> Evaluation:
        return evaluate(self.puzzle, dict(st), self.during_groups)

    # -- action generation -------------------------------------------------
    def actions(self, st: State) -> List[Op]:
        m = dict(st)
        used_pids = {o[1] for o in m.values()
                     if o is not None and o[0] == "M" and o[1]}
        ops: List[Op] = []
        for c in self.cells:
            if self.puzzle.is_pinned(c):
                continue
            cur = m.get(c)
            if cur is None:
                for opt in self.domains.get(c, [None]):
                    if opt is None:
                        continue
                    kind, ident, ori = opt
                    if kind == "M":
                        if self.puzzle.inventory_mode and ident is not None and ident in used_pids:
                            continue
                        ops.append(Op(KIND_INSTALL_M, c, piece_id=ident, orientation=ori))
                    else:
                        ops.append(Op(KIND_INSTALL_L, c, label_id=ident))
            elif cur[0] == "M":
                pid, ori = cur[1], cur[2]
                ops.append(Op(KIND_REMOVE_M, c, piece_id=pid, old_orientation=ori))
                for o2 in self.puzzle.orientations_for(pid):
                    if o2 != ori:
                        ops.append(Op(KIND_ROTATE_M, c, piece_id=pid,
                                      old_orientation=ori, orientation=o2))
            elif cur[0] == "L":
                ops.append(Op(KIND_REMOVE_L, c, label_id=cur[1]))
        # Deterministic expansion order (catalog number order).
        ops.sort(key=lambda o: o.sort_key())
        for op in ops:
            self.op_id_for(op)
        return ops

    def apply(self, st: State, op: Op) -> State:
        m = dict(st)
        if op.kind == KIND_INSTALL_M:
            m[op.cell] = m_occ(op.piece_id, op.orientation or self.puzzle.table_order[0])
        elif op.kind == KIND_INSTALL_L:
            m[op.cell] = l_occ(op.label_id or "")
        elif op.kind == KIND_REMOVE_M or op.kind == KIND_REMOVE_L:
            m[op.cell] = None
        elif op.kind == KIND_ROTATE_M:
            cur = m.get(op.cell)
            pid = cur[1] if cur is not None else op.piece_id
            m[op.cell] = m_occ(pid, op.orientation or "")
        return self.state_from_map(m)

    # -- search -------------------------------------------------------------
    def plan(self, goal_map: Mapping[Cell, Optional[Occ]], *,
             start_state: Optional[State] = None,
             check_start: bool = True) -> SequenceResult:
        t0 = time.monotonic()
        start = start_state or self.state_from_map(self.puzzle.current)
        goal = self.state_from_map(goal_map)

        start_eval = self.during_evaluation(start)
        start_compliant = start_eval.all_ok
        start_violations = [g.to_dict() for g in start_eval.groups if not g.ok]
        if check_start and not start_compliant:
            return SequenceResult(
                found=False, reason="START_STATE_VIOLATES_DURING_RULES",
                start_compliant=False, start_violations=start_violations,
                elapsed_sec=time.monotonic() - t0)

        if start == goal:
            return SequenceResult(found=True, steps=[], operation_count=0,
                                  sequence_key=[], explored_states=1,
                                  start_compliant=start_compliant,
                                  start_violations=start_violations,
                                  elapsed_sec=time.monotonic() - t0)

        # best[state] = (distance, path op-id tuple)
        best: Dict[State, Tuple[int, Tuple[str, ...]]] = {start: (0, ())}
        parent: Dict[State, Tuple[State, Op]] = {}
        heap: List[Tuple[int, Tuple[str, ...], State]] = [(0, (), start)]
        explored = 0
        truncated = False
        reason: Optional[str] = None
        goal_key: Optional[Tuple[int, Tuple[str, ...]]] = None

        while heap:
            d, path_ids, st = heapq.heappop(heap)
            if best.get(st) != (d, path_ids):
                continue
            explored += 1
            if explored > self.max_states:
                truncated = True
                reason = "STATE_BUDGET_EXCEEDED"
                break
            if time.monotonic() - t0 > self.time_budget:
                truncated = True
                reason = "TIME_BUDGET_EXCEEDED"
                break
            if st == goal:
                goal_key = (d, path_ids)
                break
            for op in self.actions(st):
                nst = self.apply(st, op)
                if not self.during_ok(nst):
                    continue
                nd = d + 1
                npath = path_ids + (op.op_id,)
                key = (nd, npath)
                old = best.get(nst)
                if old is None or key < old:
                    best[nst] = key
                    parent[nst] = (st, op)
                    heapq.heappush(heap, (nd, npath, nst))

        if goal_key is None:
            return SequenceResult(
                found=False, reason=reason or "NO_SAFE_SEQUENCE",
                explored_states=explored, truncated=truncated,
                start_compliant=start_compliant, start_violations=start_violations,
                elapsed_sec=time.monotonic() - t0)

        # Reconstruct.
        ops_rev: List[Op] = []
        states_rev: List[State] = []
        cur_st = goal
        while cur_st != start:
            prev, op = parent[cur_st]
            ops_rev.append(op)
            states_rev.append(cur_st)
            cur_st = prev
        ops = list(reversed(ops_rev))
        after_states = list(reversed(states_rev))

        steps: List[Step] = []
        cur_map = dict(start)
        for i, (op, after_st) in enumerate(zip(ops, after_states), start=1):
            before = cur_map.get(op.cell)
            after = dict(after_st).get(op.cell)
            ev = self.during_evaluation(after_st)
            check = {"ok": ev.all_ok,
                     "visible_texts": sorted(ev.visible_texts.keys()),
                     "groups": [{"group_id": g.group.id, "ok": g.ok,
                                 "missing": g.missing, "forbidden_hits": g.forbidden_hits}
                                for g in ev.groups]}
            steps.append(Step(index=i, op=op, before=before, after=after, check=check))
            cur_map = dict(after_st)
        return SequenceResult(found=True, steps=steps, operation_count=len(steps),
                               sequence_key=list(goal_key[1]), explored_states=explored,
                               start_compliant=start_compliant,
                               start_violations=start_violations,
                               elapsed_sec=time.monotonic() - t0)


def plan_for_candidate(puzzle: Puzzle, candidate_assignment: Sequence[Tuple[Cell, Occ]],
                       *, during_groups: Optional[Sequence[Group]] = None,
                       start_state: Optional[State] = None,
                       check_start: bool = False,
                       max_states: Optional[int] = None) -> SequenceResult:
    goal_map = dict(candidate_assignment)
    planner = SequencePlanner(puzzle, during_groups or puzzle.during_groups,
                             max_states=max_states)
    return planner.plan(goal_map, start_state=start_state, check_start=check_start)
