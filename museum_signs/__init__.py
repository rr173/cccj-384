"""镜面导向展签布置系统 (Mirror-guided label layout planner).

A stdlib-only reference implementation for the integer-grid museum
mirror / directional-sign puzzle described in the task specification.

Public modules:
    model      - input normalization, finite-grid validation, domain types
    engine     - deterministic ray tracing and rule evaluation
    optimize   - exact lexicographic layout search
    sequence   - shortest safe single-cell construction sequence (BFS)
    solver     - end-to-end orchestration (layout choice + safe sequence)
    session    - stateful sessions, receipts, history, seal/replan
    api        - local HTTP service
    selftest   - built-in finite-grid verification scenarios
"""

__version__ = "1.0.0"
__service__ = "mirror-sign-planner"
