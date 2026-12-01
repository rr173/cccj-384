"""Exact layout ranking by the task's lexicographic objective order.

Objective hierarchy (lower is better)::

    1. number of active substitute labels (替代签)
    2. number of currently-occupied cells whose furnishing identity/orientation
       differs (each such cell counts once)
    3. canonical layout signature compared by cell coordinates (x then y) and
       piece/label numbering as strings (字典序)

Search strategy
---------------
A flat enumeration is too large (every slot may take any piece/orientation).
Instead we iterate objective *tiers* ``(substitute_count, changed_count)`` in
the exact priority order.  Within a tier a lexicographically ordered DFS over
cells (coordinate order) and sorted option codes yields feasible layouts in
objective-3 order.  Tight monotone bounds (exact tier counts, remaining
capacity) prune the search; the enumerator is lazy so the solver sequence-checks
candidates in ranking order and stops at the first one with a safe sequence.

The search is exact whenever the node/time budgets are not hit; truncation is
reported in the stats rather than silently returning a heuristic answer.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from .engine import Evaluation, evaluate
from .model import (
    Cell, Occ, Puzzle, occ_code,
)


@dataclass
class Candidate:
    assignment: Tuple[Tuple[Cell, Occ], ...]
    occ_map: Dict[Cell, Occ]
    subst: int
    changed: int
    changed_cells: List[Cell]
    substitute_label_ids: List[str]
    signature: Tuple[Tuple[int, str, str], ...]
    evaluation: Evaluation
    rank: int = 0

    def layout_public(self, puzzle: Puzzle) -> Dict[str, Any]:
        mirrors = []
        labels = []
        for c, occ in self.assignment:
            if occ is None:
                continue
            if occ[0] == "M":
                mirrors.append({"cell": list(c), "piece_id": occ[1],
                                "orientation": occ[2]})
            else:
                lab = next((l for l in puzzle.labels if l.id == occ[1]), None)
                labels.append({"cell": list(c), "label_id": occ[1],
                               "text": lab.text if lab else None,
                               "direction": lab.direction if lab else None,
                               "substitute": lab.substitute if lab else False})
        return {
            "mirrors": mirrors,
            "labels": labels,
            "objective": {
                "substitute_labels": self.subst,
                "changed_current_cells": self.changed,
                "changed_cells": [list(c) for c in self.changed_cells],
                "substitute_label_ids": self.substitute_label_ids,
                "signature": [list(code) for code in self.signature],
            },
        }


@dataclass
class SearchStats:
    nodes: int = 0
    leaves: int = 0
    feasible: int = 0
    tiers_explored: List[Tuple[int, int, int]] = field(default_factory=list)
    truncated: bool = False
    elapsed_sec: float = 0.0
    limit_reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {"nodes": self.nodes, "leaves": self.leaves,
                "feasible_layouts": self.feasible, "truncated": self.truncated,
                "limit_reason": self.limit_reason,
                "tiers_explored": [{"substitute": s, "changed": c, "candidates": n}
                                    for s, c, n in self.tiers_explored],
                "elapsed_sec": round(self.elapsed_sec, 4)}


@dataclass
class LayoutSearchResult:
    candidates: List[Candidate]
    stats: SearchStats
    domains: Dict[Cell, List[Occ]] = field(default_factory=dict)


def cell_changed(puzzle: Puzzle, cur: Optional[Occ], tgt: Optional[Occ]) -> bool:
    """Whether a currently occupied cell counts as modified (identity/orientation)."""
    if cur == tgt:
        return False
    if cur is None or tgt is None:
        return True
    if cur[0] != tgt[0]:
        return True
    if cur[0] == "M":
        if cur[2] != tgt[2]:
            return True
        if puzzle.inventory_mode and cur[1] != tgt[1]:
            return True
        return False
    # labels: identity is the sign itself (text + directed orientation)
    return cur[1] != tgt[1]


def build_domains(puzzle: Puzzle) -> Dict[Cell, List[Occ]]:
    """Per-cell candidate furnishing options, sorted by canonical code."""
    domains: Dict[Cell, List[Occ]] = {}
    label_by_cell: Dict[Cell, List[Any]] = {}
    for lab in puzzle.labels:
        label_by_cell.setdefault(lab.cell, []).append(lab)

    for c in puzzle.decision_cells:
        # Pinned / fixed cell: exactly the baseline occupant.
        if puzzle.is_pinned(c):
            cur = puzzle.current.get(c)
            domains[c] = [cur] if cur is not None else [None]
            continue

        options: List[Occ] = [None]
        impassable = c in puzzle.walls or c in puzzle.blocked
        if c in puzzle.slots and not impassable:
            if puzzle.inventory_mode:
                for p in puzzle.pieces:
                    for ori in p.orientations:
                        options.append(("M", p.id, ori))
            else:
                for ori in puzzle.table_order:
                    options.append(("M", None, ori))
        if not impassable:
            for lab in sorted(label_by_cell.get(c, []), key=lambda l: l.id):
                options.append(("L", lab.id, None))
        uniq = list(dict.fromkeys(options))
        uniq.sort(key=occ_code)
        domains[c] = uniq
    return domains


def _option_subst_delta(puzzle: Puzzle, opt: Optional[Occ]) -> int:
    if opt is not None and opt[0] == "L":
        lab = next((l for l in puzzle.labels if l.id == opt[1]), None)
        if lab is not None and lab.substitute:
            return 1
    return 0


class _Budget(Exception):
    pass


def ranked_candidates(puzzle: Puzzle, *,
                      max_candidates: Optional[int] = None
                      ) -> Tuple[Iterator[Candidate], SearchStats]:
    """Return a lazy iterator of feasible layouts in full objective order and stats.

    The iterator yields :class:`Candidate` ranked by
    ``(subst, changed, signature)``.  Consumption stops early by the caller
    (the solver stops at the first candidate with a safe sequence).
    """
    max_candidates = max_candidates or int(puzzle.options.get("max_layout_solutions", 4000))
    max_nodes = int(puzzle.options.get("max_nodes", 5_000_000))
    time_budget = float(puzzle.options.get("time_budget_sec", 30.0))

    stats = SearchStats()
    t0 = time.monotonic()
    domains = build_domains(puzzle)
    label_by_id = {l.id: l for l in puzzle.labels}
    cells = list(puzzle.decision_cells)
    n_cells = len(cells)

    # Per-cell metadata for tier lower-bound pruning.
    cur_occupied = [puzzle.current.get(c) is not None for c in cells]
    rem_cur_cap: List[int] = [0] * (n_cells + 1)
    for i in range(n_cells - 1, -1, -1):
        rem_cur_cap[i] = rem_cur_cap[i + 1] + (1 if cur_occupied[i] else 0)

    subst_cap_cell = [0] * n_cells
    for i, c in enumerate(cells):
        if any(_option_subst_delta(puzzle, o) == 1 for o in domains[c]):
            subst_cap_cell[i] = 1
    rem_sub_cap: List[int] = [0] * (n_cells + 1)
    for i in range(n_cells - 1, -1, -1):
        rem_sub_cap[i] = rem_sub_cap[i + 1] + subst_cap_cell[i]

    max_subst_tier = sum(1 for l in puzzle.labels if l.substitute)
    max_changed_tier = sum(1 for v in puzzle.current.values() if v is not None)

    yielded = 0
    rank_counter = 0

    def make_candidate(assign_list: List[Tuple[Cell, Occ]]) -> Optional[Candidate]:
        nonlocal rank_counter
        stats.leaves += 1
        occ_map = dict(assign_list)
        ev = evaluate(puzzle, occ_map, puzzle.groups)
        if not ev.all_ok:
            return None
        stats.feasible += 1
        subst = changed = 0
        changed_cells: List[Cell] = []
        subst_ids: List[str] = []
        signature: List[Tuple[int, str, str]] = []
        for c, occ in assign_list:
            signature.append(occ_code(occ))
            cur = puzzle.current.get(c)
            if cur is not None and cell_changed(puzzle, cur, occ):
                changed += 1
                changed_cells.append(c)
            if occ is not None and occ[0] == "L":
                lab = label_by_id.get(occ[1])
                if lab is not None and lab.substitute:
                    subst += 1
                    subst_ids.append(lab.id)
        cand = Candidate(
            assignment=tuple(assign_list), occ_map=dict(occ_map),
            subst=subst, changed=changed, changed_cells=changed_cells,
            substitute_label_ids=subst_ids, signature=tuple(signature),
            evaluation=ev, rank=rank_counter)
        rank_counter += 1
        return cand

    def tier_iter(target_s: int, target_c: int) -> Iterator[Candidate]:
        nonlocal yielded
        assign: List[Tuple[Cell, Occ]] = []
        occ_map: Dict[Cell, Occ] = {}
        used_pids: set[str] = set()
        tier_count = 0

        def dfs(idx: int, s_so_far: int, c_so_far: int) -> Iterator[Candidate]:
            nonlocal yielded, tier_count
            stats.nodes += 1
            if stats.nodes % 4096 == 0:
                if stats.nodes > max_nodes:
                    stats.truncated = True
                    stats.limit_reason = "node_budget"
                    raise _Budget()
                if time.monotonic() - t0 > time_budget:
                    stats.truncated = True
                    stats.limit_reason = "time_budget"
                    raise _Budget()

            # Exact-tier lower-bound pruning.
            if c_so_far + rem_cur_cap[idx] < target_c:
                return
            if s_so_far + rem_sub_cap[idx] < target_s:
                return

            if idx == n_cells:
                if s_so_far != target_s or c_so_far != target_c:
                    return
                cand = make_candidate(assign)
                if cand is not None:
                    tier_count += 1
                    yielded += 1
                    cand.rank = rank_counter - 1
                    yield cand
                return

            c = cells[idx]
            for opt in domains[c]:
                ds = _option_subst_delta(puzzle, opt)
                cur = puzzle.current.get(c)
                dc = 1 if (cur is not None and cell_changed(puzzle, cur, opt)) else 0
                ns, nc = s_so_far + ds, c_so_far + dc
                if ns > target_s or nc > target_c:
                    continue
                # Piece uniqueness (inventory mode).
                if opt is not None and opt[0] == "M" and puzzle.inventory_mode and opt[1]:
                    pid = opt[1]
                    if pid in used_pids:
                        continue
                    used_pids.add(pid)
                assign.append((c, opt))
                if opt is None:
                    occ_map.pop(c, None)
                else:
                    occ_map[c] = opt
                try:
                    yield from dfs(idx + 1, ns, nc)
                finally:
                    assign.pop()
                    occ_map.pop(c, None)
                    if opt is not None and opt[0] == "M" and puzzle.inventory_mode and opt[1]:
                        used_pids.discard(opt[1])
                if yielded >= max_candidates:
                    return

        try:
            yield from dfs(0, 0, 0)
        except _Budget:
            return
        finally:
            stats.tiers_explored.append((target_s, target_c, tier_count))

    def generator() -> Iterator[Candidate]:
        nonlocal yielded
        try:
            for target_s in range(0, max_subst_tier + 1):
                for target_c in range(0, max_changed_tier + 1):
                    if yielded >= max_candidates or stats.truncated:
                        return
                    for cand in tier_iter(target_s, target_c):
                        yield cand
                        if yielded >= max_candidates:
                            return
        finally:
            stats.elapsed_sec = time.monotonic() - t0

    return generator(), stats


def search_layouts(puzzle: Puzzle, *, max_solutions: Optional[int] = None) -> LayoutSearchResult:
    """Drain the ranked iterator into a :class:`LayoutSearchResult` (compat/debug)."""
    it, stats = ranked_candidates(puzzle, max_candidates=max_solutions)
    cands = list(it)
    return LayoutSearchResult(candidates=cands, stats=stats, domains=build_domains(puzzle))
