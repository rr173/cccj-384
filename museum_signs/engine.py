"""Deterministic light-ray tracing and audience-rule evaluation.

Trace semantics (the authoritative interpretation of the task statement):

* Rays move one integer grid step at a time along N/E/S/W.
* At each entered cell, in precedence order:
    1. outside the finite rectangle            -> ``boundary`` (no sign)
    2. wall / impassable occupied cell        -> ``wall``/``occupied`` (no sign)
    3. active directional label endpoint      -> read its text iff the arrival
       heading matches the label direction under ``label_direction_mode``;
       otherwise ``unreadable`` (the endpoint still stops the ray)
    4. mirror piece                           -> heading = reflection table
       ``table[orientation][heading]``
    5. ordinary empty cell                    -> heading unchanged
* Re-entering the same ``(cell, arrival_heading)`` state repeats a deterministic
  cycle                                      -> ``loop`` (no sign).
* Every terminal miss is reported with the full step path so results are
  independently auditable.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .model import (
    DIR_VECTORS, OPPOSITE, Cell, Group, Occ, Puzzle, State,
    l_occ, move, norm_direction, occ_to_json,
)

STATUS_VISIBLE = "visible"
MISS_STATUSES = ("boundary", "wall", "occupied", "loop", "unreadable", "exhausted")


@dataclass
class Step:
    cell: Cell
    heading: str
    kind: str                       # empty | mirror | label | blocked | origin
    detail: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {"cell": list(self.cell), "heading": self.heading,
                "kind": self.kind, **self.detail}


@dataclass
class RayResult:
    observer_id: str
    cell: Cell
    direction: str                 # original requested observation direction (fixed)
    status: str
    reason: str
    text: Optional[str] = None
    label_id: Optional[str] = None
    label_cell: Optional[Cell] = None
    path: List[Step] = field(default_factory=list)
    repeat: Optional[Tuple[Cell, str]] = None
    final_heading: Optional[str] = None   # travel heading at termination

    @property
    def visible(self) -> bool:
        return self.status == STATUS_VISIBLE

    def to_dict(self, *, path: bool = True) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "observer_id": self.observer_id,
            "observer_cell": list(self.cell),
            "direction": self.direction,
            "final_heading": self.final_heading,
            "status": self.status,
            "visible": self.visible,
            "reason": self.reason,
            "text": self.text,
            "label_id": self.label_id,
            "label_cell": list(self.label_cell) if self.label_cell else None,
        }
        if self.repeat is not None:
            d["repeat"] = [list(self.repeat[0]), self.repeat[1]]
        if path:
            d["path"] = [s.to_dict() for s in self.path]
        return d


def label_is_readable(puzzle: Puzzle, label_direction: Optional[str], heading: str) -> bool:
    """Whether a ray arriving with ``heading`` reads a directional label."""
    if label_direction is None:
        return True
    mode = puzzle.options.get("label_direction_mode", "arrival")
    ld = norm_direction(label_direction)
    if mode == "facing":
        return heading == OPPOSITE[ld]
    return heading == ld  # arrival mode: label faces along the travel heading


def trace_ray(puzzle: Puzzle, occ_map: Mapping[Cell, Optional[Occ]],
              observer_id: str, origin: Cell, direction: str) -> RayResult:
    """Trace one observer-direction ray through ``occ_map``."""
    start_dir = norm_direction(direction)
    walk = start_dir  # mutable travel heading (changes at mirrors)
    path: List[Step] = [Step(cell=origin, heading=start_dir, kind="origin",
                             detail={"note": "observation point"})]
    visited: set[Tuple[Cell, str]] = set()
    cur = origin
    max_steps = puzzle.cell_count() * 4 + 16
    steps = 0

    def finish(status: str, reason: str, **kw: Any) -> RayResult:
        kw.setdefault("final_heading", walk)
        return RayResult(observer_id, origin, start_dir, status, reason,
                         path=path, **kw)

    while True:
        steps += 1
        if steps > max_steps:
            return finish("exhausted", "step guard exceeded (treated as loop)")
        nxt = move(cur, walk)

        if not puzzle.in_bounds(nxt):
            path.append(Step(cell=nxt, heading=walk, kind="blocked",
                             detail={"blocked_by": "boundary"}))
            return finish("boundary",
                          f"ray leaves finite grid at {nxt} while heading {walk}")

        if nxt in puzzle.walls:
            path.append(Step(cell=nxt, heading=walk, kind="blocked",
                             detail={"blocked_by": "wall"}))
            return finish("wall", f"ray hits wall at {nxt}")
        if nxt in puzzle.blocked:
            path.append(Step(cell=nxt, heading=walk, kind="blocked",
                             detail={"blocked_by": "occupied"}))
            return finish("occupied", f"ray hits impassable occupied cell at {nxt}")

        occ = occ_map.get(nxt)
        if occ is not None and occ[0] == "L":
            lab = puzzle.label_at(nxt)
            # occ carries the label id; prefer the catalog entry matching it.
            if lab is None or (occ[1] is not None and lab.id != occ[1]):
                lab = next((l for l in puzzle.labels if l.id == occ[1]), lab)
            if lab is None:
                path.append(Step(cell=nxt, heading=walk, kind="label",
                                 detail={"label_id": occ[1], "readable": False}))
                return finish("unreadable",
                              f"label {occ[1]} at {nxt} is not in the explicit catalog",
                              label_id=occ[1], label_cell=nxt)
            readable = label_is_readable(puzzle, lab.direction, walk)
            path.append(Step(cell=nxt, heading=walk, kind="label", detail={
                "label_id": lab.id, "text": lab.text,
                "label_direction": lab.direction, "readable": readable,
                "mode": puzzle.options.get("label_direction_mode", "arrival"),
            }))
            if readable:
                return finish(STATUS_VISIBLE,
                              f"ray reads label {lab.id} text {lab.text!r} at {nxt}",
                              text=lab.text, label_id=lab.id, label_cell=nxt)
            return finish("unreadable",
                          f"directional label {lab.id} at {nxt} not readable on arrival heading {walk}",
                          label_id=lab.id, label_cell=nxt)

        if occ is not None and occ[0] == "M":
            pid, ori = occ[1], occ[2]
            key = (nxt, walk)
            if key in visited:
                path.append(Step(cell=nxt, heading=walk, kind="mirror", detail={
                    "piece_id": pid, "orientation": ori, "repeat": True}))
                return finish("loop",
                              f"re-enter cell {nxt} with same direction {walk}; deterministic cycle",
                              repeat=key)
            visited.add(key)
            row = puzzle.table.get(ori)
            if row is None or walk not in row:
                return finish("exhausted",
                              f"no reflection mapping for orientation {ori!r} on {walk}")
            out = row[walk]
            path.append(Step(cell=nxt, heading=walk, kind="mirror", detail={
                "piece_id": pid, "orientation": ori, "outgoing": out}))
            cur = nxt
            walk = out
            continue

        # ordinary empty cell (or a cell whose furnishing is absent)
        key = (nxt, walk)
        if key in visited:
            path.append(Step(cell=nxt, heading=walk, kind="empty", detail={"repeat": True}))
            return finish("loop",
                           f"re-enter cell {nxt} with same direction {walk}; deterministic cycle",
                           repeat=key)
        visited.add(key)
        path.append(Step(cell=nxt, heading=walk, kind="empty"))
        cur = nxt


@dataclass
class GroupResult:
    group: Group
    ok: bool
    must_ok: bool
    missing: List[str]
    forbidden_hits: List[str]
    visible_texts: List[str]
    ray_refs: List[Dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "group_id": self.group.id,
            "group_name": self.group.name,
            "ok": self.ok,
            "must_see": list(self.group.must_see),
            "forbidden": list(self.group.forbidden),
            "must_satisfied": self.must_ok,
            "missing_texts": self.missing,
            "forbidden_hits": self.forbidden_hits,
            "visible_texts": self.visible_texts,
            "ray_refs": self.ray_refs,
        }


@dataclass
class Evaluation:
    rays: List[RayResult]
    groups: List[GroupResult]
    all_ok: bool
    visible_texts: Dict[str, List[str]] = field(default_factory=dict)

    def ray_dicts(self) -> List[Dict[str, Any]]:
        return [r.to_dict() for r in self.rays]

    def group_dicts(self) -> List[Dict[str, Any]]:
        return [g.to_dict() for g in self.groups]

    def summary(self) -> Dict[str, Any]:
        return {
            "all_ok": self.all_ok,
            "visible_texts": sorted(self.visible_texts.keys()),
            "rays": [{"observer_id": r.observer_id, "direction": r.direction,
                      "status": r.status, "text": r.text, "reason": r.reason}
                     for r in self.rays],
            "groups": self.group_dicts(),
        }


def occ_map_from_state(state: State) -> Dict[Cell, Optional[Occ]]:
    return {c: o for c, o in state}


def state_from_occ_map(occ_map: Mapping[Cell, Optional[Occ]], cells: Sequence[Cell]) -> State:
    return tuple((c, occ_map.get(c)) for c in sorted(cells))


def evaluate(puzzle: Puzzle, occ_map: Mapping[Cell, Optional[Occ]],
             groups: Sequence[Group]) -> Evaluation:
    """Trace every observer direction and evaluate every audience group."""
    rays: List[RayResult] = []
    for obs in puzzle.observers:
        for d in obs.directions:
            rays.append(trace_ray(puzzle, occ_map, obs.id, obs.cell, d))

    # Global text -> ray references (for diagnostics).
    visible_texts: Dict[str, List[str]] = {}
    for r in rays:
        if r.visible and r.text is not None:
            visible_texts.setdefault(r.text, []).append(f"{r.observer_id}:{r.direction}")

    group_results: List[GroupResult] = []
    for g in groups:
        scope_obs = set(g.observers) if g.observers else {o.id for o in puzzle.observers}
        scope_dirs = set(g.directions) if g.directions else None
        scoped = [r for r in rays
                   if r.observer_id in scope_obs
                   and (scope_dirs is None or r.direction in scope_dirs)]
        texts: List[str] = []
        refs: List[Dict[str, str]] = []
        for r in scoped:
            if r.visible and r.text is not None:
                if r.text not in texts:
                    texts.append(r.text)
                refs.append({"observer_id": r.observer_id, "direction": r.direction,
                             "label_id": r.label_id or "", "label_cell":
                                 ",".join(map(str, r.label_cell)) if r.label_cell else ""})
        text_set = set(texts)
        missing = [t for t in g.must_see if t not in text_set]
        forbidden_hits = [t for t in g.forbidden if t in text_set]
        must_ok = not missing
        ok = must_ok and not forbidden_hits
        group_results.append(GroupResult(group=g, ok=ok, must_ok=must_ok, missing=missing,
                                         forbidden_hits=forbidden_hits, visible_texts=texts,
                                         ray_refs=refs))
    return Evaluation(rays=rays, groups=group_results,
                      all_ok=(all(gr.ok for gr in group_results)
                              if group_results else True),
                      visible_texts=visible_texts)


def evaluate_state(puzzle: Puzzle, state: State, groups: Sequence[Group]) -> Evaluation:
    return evaluate(puzzle, occ_map_from_state(state), groups)
