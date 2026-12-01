"""End-to-end orchestration: choose the formal layout and its safe sequence.

Selection rule (faithful to the specification)::

    rank every rule-satisfying layout by
        (substitute labels, changed current cells, canonical signature)
    and, in that order, compute the shortest safe construction sequence from
    the current confirmed state.  The first layout that *has* a safe sequence
    is the formal answer.  Layout objectives are compared only among schemes
    with a valid safe sequence; a reachable-but-bad intermediate graph can
    never substitute for the formal layout.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from .engine import evaluate
from .model import Puzzle, PuzzleError, normalize_puzzle, puzzle_to_public_dict, validate_finite_grid
from .optimize import Candidate, ranked_candidates
from .sequence import SequenceResult, plan_for_candidate


@dataclass
class SolveOutcome:
    ok: bool
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    answer: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        if self.ok:
            return {"ok": True, **(self.answer or {})}
        return {"ok": False, "error": self.error_code, "message": self.error_message,
                "answer": self.answer}


def _candidate_brief(puzzle: Puzzle, cand: Candidate,
                      seq: Optional[SequenceResult]) -> Dict[str, Any]:
    d = cand.layout_public(puzzle)
    return {
        "rank": cand.rank,
        "objective": d["objective"],
        "safe_sequence": None if seq is None else {
            "found": seq.found,
            "operation_count": seq.operation_count if seq.found else None,
            "reason": seq.reason,
            "sequence_key": seq.sequence_key if seq.found else [],
        },
    }


def solve_puzzle(puzzle: Puzzle, *, check_start_compliant: bool = False,
                 sequence_candidate_limit: Optional[int] = None,
                 include_alternatives: int = 10,
                 trace_paths: bool = True) -> SolveOutcome:
    # NOTE: the specification constrains every state *after* an operation; the
    # pre-renovation baseline may itself be non-compliant (it is the thing being
    # fixed).  The sequence BFS therefore filters successors but does not gate
    # on the start state; start compliance is reported as a diagnostic.
    t0 = time.monotonic()
    limit = sequence_candidate_limit or int(puzzle.options.get("max_sequence_candidates", 80))
    cand_iter, stats = ranked_candidates(puzzle, max_candidates=max(limit, include_alternatives))

    checked: List[Dict[str, Any]] = []
    chosen: Optional[Candidate] = None
    chosen_seq: Optional[SequenceResult] = None
    exhausted = True

    for cand in cand_iter:
        exhausted = False
        if len(checked) >= limit:
            break
        seq = plan_for_candidate(puzzle, cand.assignment,
                                  check_start=check_start_compliant)
        checked.append(_candidate_brief(puzzle, cand, seq))
        if seq.found and chosen is None:
            chosen, chosen_seq = cand, seq
            # First safe candidate in objective order is the formal answer.
            break
    # Finalize lazy tier stats (records the tier we stopped in).
    close = getattr(cand_iter, "close", None)
    if callable(close):
        close()

    if chosen is None or chosen_seq is None:
        if stats.feasible == 0 and not stats.truncated:
            return SolveOutcome(ok=False, error_code="NO_FEASIBLE_LAYOUT",
                                error_message=("no layout satisfies the full final requirements "
                                              "within the search budget"),
                                answer={
                                    "search_stats": stats.to_dict(),
                                    "warnings": list(puzzle.warnings),
                                    "rules": [{"id": g.id, "must_see": list(g.must_see),
                                                "forbidden": list(g.forbidden)}
                                               for g in puzzle.groups],
                                    "normalized": puzzle_to_public_dict(puzzle),
                                })
        return SolveOutcome(ok=False, error_code="NO_SAFE_SEQUENCE",
                            error_message=("no ranked feasible layout within the candidate budget "
                                          "has a construction sequence whose post-step states "
                                          "satisfy the renovation rules"),
                            answer={
                                "search_stats": stats.to_dict(),
                                "candidates_checked": checked,
                                "warnings": list(puzzle.warnings),
                                "normalized": puzzle_to_public_dict(puzzle),
                            })

    final_eval = evaluate(puzzle, chosen.occ_map, puzzle.groups)
    during_eval = evaluate(puzzle, chosen.occ_map, puzzle.during_groups)

    answer = {
        "scenario": puzzle.name,
        "selected_rank": chosen.rank,
        "selected_layout": chosen.layout_public(puzzle),
        "objectives": chosen.layout_public(puzzle)["objective"],
        "safe_sequence": chosen_seq.to_dict(with_checks=True),
        "final_evaluation": {
            "all_rules_satisfied": final_eval.all_ok,
            "visible_texts": sorted(final_eval.visible_texts.keys()),
            "rays": final_eval.ray_dicts() if trace_paths else
                    [r.to_dict(path=False) for r in final_eval.rays],
            "groups": final_eval.group_dicts(),
        },
        "during_evaluation_at_target": {
            "all_rules_satisfied": during_eval.all_ok,
            "groups": during_eval.group_dicts(),
        },
        "candidates_checked": checked,
        "search_stats": stats.to_dict(),
        "validation_checks": validate_finite_grid(puzzle),
        "warnings": list(puzzle.warnings),
        "normalized": puzzle_to_public_dict(puzzle),
        "elapsed_sec": round(time.monotonic() - t0, 4),
    }
    return SolveOutcome(ok=True, answer=answer)


def solve_raw(raw: Any, **kwargs: Any) -> SolveOutcome:
    """Normalize a raw JSON input and solve it; maps validation errors."""
    try:
        puzzle = normalize_puzzle(raw)
    except PuzzleError as exc:
        return SolveOutcome(ok=False, error_code=exc.code,
                            error_message=exc.message,
                            answer={"details": exc.details})
    return solve_puzzle(puzzle, **kwargs)
