"""Shared warehouse mirror borrowing (共享镜件借用).

A curatorial department runs one shared storeroom of movable mirror entities
(实体镜件).  Managed exhibition halls are *existing* construction sessions
(:class:`~museum_signs.session.Session`); each hall declares which warehouse
piece ids it may use.  The subsystem adds, on top of the unchanged single-cell
construction operations and their rule checks:

* entity / hall registration (纳管);
* integer, explicitly-advanced, non-rollback business clock;
* reservation orders (预约单) with an ordered list of requirement groups,
  each group accepting a set of piece ids;
* exact lexicographic canonical allocation with interval non-overlap and
  FIFO whole-order preservation under overdue scarcity (待补);
* whole-order pickup only inside the reservation window with every assigned
  piece physically in the warehouse;
* install gating inside the managed session operation path (checked out by
  this hall and before the return deadline);
* return confirmation only after every order piece has left the hall layout;
* idempotent request numbers for pickup / return / managed-session operations;
* atomic JSON snapshot persistence so the whole borrowing state (including
  restored managed sessions, receipts and the clock) survives restart.

Concurrency: every mutation goes through one reentrant service lock.  A managed
session's ``Session.lock`` is replaced by that same lock at onboarding, so
session confirmations and borrowing actions are serialized by a single total
order -- a return racing an install is linearizable.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .model import (
    Cell, Occ, cell_key, norm_orientation, occ_to_json, parse_cell,
)
from .session import DATA_DIR as DEFAULT_DATA_DIR
from .session import OperationRejected, Session, now_iso

# ---------------------------------------------------------------------------
# Status vocabulary
# ---------------------------------------------------------------------------

BOOKED = "booked"                # accepted, not picked, fully allocated
WAIT_SUPPLEMENT = "wait_supplement"  # accepted, not picked, cannot be fully equipped (待补)
PICKED_UP = "picked_up"          # whole order picked within window; pieces locked
OVERDUE = "overdue"              # picked past return deadline, not returned; pieces quarantined
RETURNED = "returned"            # all pieces returned to warehouse (terminal)
EXPIRED = "expired"              # unpicked order reached its deadline (terminal)
CANCELLED = "cancelled"          # unpicked order cancelled (terminal)

PENDING_STATUSES = (BOOKED, WAIT_SUPPLEMENT)
ACTIVE_LOAN_STATUSES = (PICKED_UP, OVERDUE)
TERMINAL_STATUSES = (RETURNED, EXPIRED, CANCELLED)

STATUS_LABELS = {
    BOOKED: "已受理·待领取（已配齐）",
    WAIT_SUPPLEMENT: "已受理·待补（当前未能整单配齐）",
    PICKED_UP: "已领取·借用中",
    OVERDUE: "逾期未还·实体冻结分配",
    RETURNED: "已归还",
    EXPIRED: "未领到期失效",
    CANCELLED: "已取消",
}

# Piece/location derived status.
LOCATION_IN_STOCK = "in_stock"
LOCATION_CHECKED_OUT = "checked_out"
LOCATION_OVERDUE = "overdue"

SNAPSHOT_VERSION = 1
MAX_SEARCH_NODES = 2_000_000


class BorrowingError(Exception):
    """A borrowing-domain rejection with an HTTP status."""

    def __init__(self, code: str, message: str, *, http_status: int = 409,
                 details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.details = details or {}


def _short_id() -> str:
    return uuid.uuid4().hex[:10]


def canonical_hash(body: Any) -> str:
    """Stable hash of a request body for idempotency content comparison."""
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


IDEM_KEY_BODY_FIELDS = (
    "request_id", "request_no", "req_id", "client_request_id",
    "idempotency_key", "idempotency-key", "idempotencyKey", "request_key",
)
IDEM_KEY_HEADERS = (
    "Idempotency-Key", "X-Idempotency-Key", "X-Request-Id",
    "X-Request-ID", "Request-Id", "X-Client-Request-Id",
)


def extract_idem_key(body: Any, headers: Optional[Any] = None) -> Optional[str]:
    """Extract a client request number from headers or the JSON body."""
    if headers is not None:
        for h in IDEM_KEY_HEADERS:
            try:
                val = headers.get(h)
            except Exception:  # pragma: no cover - header shim differences
                val = None
            if val:
                return str(val).strip()
    if isinstance(body, Mapping):
        for f in IDEM_KEY_BODY_FIELDS:
            val = body.get(f)
            if val is not None and str(val).strip():
                return str(val).strip()
    return None


def _first_mapping_value(body: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for k in keys:
        if k in body and body[k] is not None:
            return body[k]
    return None


def as_clock_int(value: Any, field: str) -> int:
    """Strict integer clock value (booleans are rejected)."""
    if isinstance(value, bool):
        raise BorrowingError("BAD_CLOCK", f"{field} must be an integer, got boolean",
                             http_status=400)
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        token = value.strip()
        if re_fullmatch_int(token):
            return int(token)
    raise BorrowingError("BAD_CLOCK", f"{field} must be an integer clock value, got {value!r}",
                         http_status=400)


def re_fullmatch_int(token: str) -> bool:
    if not token:
        return False
    if token[0] in "+-":
        return token[1:].isdigit()
    return token.isdigit()


def intervals_overlap(s1: int, e1: int, s2: int, e2: int) -> bool:
    """Half-open intervals ``[s, e)`` overlap iff ``s1 < e2 and s2 < e1``."""
    return s1 < e2 and s2 < e1


# ---------------------------------------------------------------------------
# Canonical allocation
# ---------------------------------------------------------------------------

def _enumerate_combos(acceptable: Sequence[Sequence[str]],
                      *, forbidden: frozenset, committed: Tuple[Tuple[str, int, int], ...],
                      start: int, end: int) -> List[Tuple[str, ...]]:
    """All valid distinct piece tuples for one order's requirements."""
    groups = [list(dict.fromkeys(a)) for a in acceptable]
    combos: List[Tuple[str, ...]] = []

    def rec(i: int, chosen: List[str]) -> None:
        if i == len(groups):
            combos.append(tuple(chosen))
            return
        for pid in groups[i]:
            if pid in forbidden:
                continue
            if pid in chosen:  # every item of one order uses a different entity
                continue
            clash = False
            for qpid, qs, qe in committed:
                if qpid == pid and intervals_overlap(start, end, qs, qe):
                    clash = True
                    break
            if clash:
                continue
            chosen.append(pid)
            rec(i + 1, chosen)
            chosen.pop()

    rec(0, [])
    combos.sort()  # deterministic candidate order (lexicographic)
    return combos


def canonical_allocation(
    orders: Sequence[Mapping[str, Any]],
    *,
    forbidden: Any = frozenset(),
    fixed_intervals: Optional[Mapping[str, Sequence[Tuple[int, int]]]] = None,
    node_budget: int = MAX_SEARCH_NODES,
) -> Tuple[List[Optional[Tuple[str, ...]]], bool]:
    """Compute the canonical FIFO-priority allocation.

    Optimization key for a complete outcome, in order:

    1. preservation bit-vector in acceptance order (1 = the whole order is
       equipped); lexicographically maximized -- earlier orders are preserved
       first (逐单优先保全整单), later ones become ``待补``;
    2. among outcomes with the same preservation vector, the flattened piece
       id sequence in ``(acceptance order, requirement order)`` is minimized
       lexicographically (字典序最小).

    Returns ``(assignments, exact)`` where ``assignments[i]`` is the combo
    tuple for order ``i`` or ``None`` when it is marked 待补.  ``exact`` is
    False only if the node budget forced the deterministic greedy fallback.
    """
    forbidden_set = frozenset(forbidden)
    seed: List[Tuple[str, int, int]] = []
    for pid, ivs in (fixed_intervals or {}).items():
        for s, e in ivs:
            seed.append((str(pid), int(s), int(e)))
    seed_t = tuple(sorted(seed))

    n = len(orders)
    nodes = 0
    truncated = False

    # Memoized suffix optimizer.  State is (order index, sorted committed
    # (pid, start, end) intervals from earlier decisions + fixed loans).
    @lru_cache(maxsize=None)
    def dfs(i: int, committed: Tuple[Tuple[str, int, int], ...]
            ) -> Tuple[Tuple[int, ...], Tuple[str, ...], Tuple[Optional[Tuple[str, ...]], ...]]:
        nonlocal nodes, truncated
        nodes += 1
        if nodes > node_budget:
            truncated = True
            return _greedy_suffix(i, committed)
        if i == n:
            return (), (), ()

        order = orders[i]
        start, end = int(order["start"]), int(order["end"])
        acceptable = [r["acceptable"] for r in order["requirements"]]
        combos = _enumerate_combos(acceptable, forbidden=forbidden_set,
                                   committed=committed, start=start, end=end)

        best: Optional[Tuple[Tuple[int, ...], Tuple[str, ...],
                             Tuple[Optional[Tuple[str, ...]], ...]]] = None

        def consider(combo: Optional[Tuple[str, ...]]) -> None:
            nonlocal best
            if combo is None:
                new_committed = committed
                bit = 0
                flat: Tuple[str, ...] = ()
            else:
                extra = tuple(sorted((pid, start, end) for pid in combo))
                new_committed = tuple(sorted(committed + extra))
                bit = 1
                flat = combo
            sub_presv, sub_flat, sub_assign = dfs(i + 1, new_committed)
            cand = ((bit,) + sub_presv, flat + sub_flat, (combo,) + sub_assign)
            if best is None or _outcome_better(cand, best):
                best = cand

        # Try a full assignment first (best early), then the skip (待补) option.
        for combo in combos:
            consider(combo)
        consider(None)
        assert best is not None
        return best

    def _greedy_suffix(i: int, committed: Tuple[Tuple[str, int, int], ...]
                       ) -> Tuple[Tuple[int, ...], Tuple[str, ...],
                                  Tuple[Optional[Tuple[str, ...]], ...]]:
        """Deterministic FIFO lex-min greedy used only if the budget trips."""
        presv: List[int] = []
        flat: List[str] = []
        assigns: List[Optional[Tuple[str, ...]]] = []
        cur = committed
        for j in range(i, n):
            order = orders[j]
            start, end = int(order["start"]), int(order["end"])
            acceptable = [r["acceptable"] for r in order["requirements"]]
            combos = _enumerate_combos(acceptable, forbidden=forbidden_set,
                                       committed=cur, start=start, end=end)
            if combos:
                combo = combos[0]
                cur = tuple(sorted(cur + tuple(sorted((pid, start, end) for pid in combo))))
                presv.append(1)
                flat.extend(combo)
                assigns.append(combo)
            else:
                presv.append(0)
                assigns.append(None)
        return tuple(presv), tuple(flat), tuple(assigns)

    _presv, _flat, assigns = dfs(0, seed_t)
    return list(assigns), not truncated


def _outcome_better(cand: Tuple[Tuple[int, ...], Tuple[str, ...], Any],
                    best: Tuple[Tuple[int, ...], Tuple[str, ...], Any]) -> bool:
    """FIFO preservation vector maximized first, then flat id sequence minimized."""
    cp, cf = cand[0], cand[1]
    bp, bf = best[0], best[1]
    for a, b in zip(cp, bp):
        if a != b:
            return a > b  # 1 (whole order preserved) beats 0 (待补)
    return cf < bf


def occ_from_json(value: Optional[Mapping[str, Any]]) -> Optional[Occ]:
    if not value:
        return None
    if value.get("kind") == "mirror":
        return ("M", value.get("piece_id"), norm_orientation(value.get("orientation") or "/"))
    return ("L", str(value.get("label_id")), None)


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class BorrowingService:
    """Thread-safe borrowing registry, allocator, clock and persistence."""

    def __init__(self, store: Any, data_dir: Optional[str] = None):
        self.store = store
        self.data_dir = data_dir or os.environ.get("MIRROR_SIGN_DATA") or DEFAULT_DATA_DIR
        self.state_path = os.path.join(self.data_dir, "borrowing_state.json")
        self.log_path = os.path.join(self.data_dir, "borrowing_events.jsonl")
        self.lock = threading.RLock()

        self.clock: int = 0
        self.seq_counter: int = 0
        self.pieces: Dict[str, Dict[str, Any]] = {}
        self.halls: Dict[str, Dict[str, Any]] = {}
        self.orders: Dict[str, Dict[str, Any]] = {}
        self.idem: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.events: List[Dict[str, Any]] = []
        self.last_adjudication: Optional[Dict[str, Any]] = None

        self._load()

    # -- persistence -------------------------------------------------------
    def _event(self, event_type: str, **fields: Any) -> Dict[str, Any]:
        event = {"event_id": "BE-" + _short_id(), "event": event_type,
                 "at": now_iso(), **fields}
        self.events.append(event)
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass
        return event

    def _session_snapshot(self, sess: Session) -> Dict[str, Any]:
        return {
            "sid": sess.sid,
            "created_at": sess.created_at,
            "raw": sess.raw,
            "state_map": {cell_key(c): occ_to_json(o) for c, o in sess.state_map.items()},
            "events": sess.events,
            "confirmed_count": sess.confirmed_count,
            "rejected_count": sess.rejected_count,
            "seal_count": sess.seal_count,
            "plan_version": sess.plan_version,
            "status": sess.status,
            "plan_outcome": sess.plan_outcome,
            "committed_goal": {cell_key(c): occ_to_json(o)
                               for c, o in (sess.committed_goal or {}).items()},
            "active_sequence": sess.active_sequence,
            "pinned_extra": [list(c) for c in sess.pinned_extra],
        }

    def _snapshot(self) -> Dict[str, Any]:
        managed = [self._session_snapshot(self.store.get(sid)) for sid in self.halls
                   if self._session_exists(sid)]
        return {
            "version": SNAPSHOT_VERSION,
            "saved_at": now_iso(),
            "clock": self.clock,
            "seq_counter": self.seq_counter,
            "pieces": list(self.pieces.values()),
            "halls": list(self.halls.values()),
            "orders": list(self.orders.values()),
            "idem": list(self.idem.values()),
            "events": self.events,
            "last_adjudication": self.last_adjudication,
            "managed_sessions": managed,
        }

    def persist(self) -> None:
        """Atomically write the snapshot. Caller may hold ``self.lock`` (RLock)."""
        with self.lock:
            os.makedirs(self.data_dir, exist_ok=True)
            tmp = self.state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._snapshot(), fh, ensure_ascii=False, indent=2, default=str)
            os.replace(tmp, self.state_path)

    def _load(self) -> None:
        if not os.path.exists(self.state_path):
            return
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                snap = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"cannot load borrowing state {self.state_path}: {exc}") from exc

        self.clock = int(snap.get("clock", 0))
        self.seq_counter = int(snap.get("seq_counter", 0))
        self.pieces = {p["id"]: p for p in snap.get("pieces", []) if isinstance(p, dict)}
        self.halls = {h["session_id"]: h for h in snap.get("halls", []) if isinstance(h, dict)}
        self.orders = {o["order_id"]: o for o in snap.get("orders", []) if isinstance(o, dict)}
        self.idem = {(r["scope"], r["key"]): r for r in snap.get("idem", [])
                     if isinstance(r, dict) and "scope" in r and "key" in r}
        self.events = list(snap.get("events", []))
        self.last_adjudication = snap.get("last_adjudication")

        for sd in snap.get("managed_sessions", []):
            self._restore_session(sd)

        # Re-wire gates/locks on restored registrations.
        for sid in self.halls:
            if self._session_exists(sid):
                sess = self.store.get(sid)
                sess.lock = self.lock
                sess.borrow_service = self
                sess.borrow_gate = self.install_gate
                sess.managed = True

        self._event("borrowing_state_restored", clock=self.clock,
                    pieces=len(self.pieces), halls=len(self.halls),
                    orders=len(self.orders))

    def _restore_session(self, sd: Mapping[str, Any]) -> None:
        from .model import normalize_puzzle

        sess = Session.__new__(Session)
        sess.sid = str(sd["sid"])
        sess.created_at = sd.get("created_at", now_iso())
        sess.raw = dict(sd.get("raw") or {})
        sess.puzzle = normalize_puzzle(sess.raw)
        sess.state_map: Dict[Cell, Occ] = {}
        for key, occ_json in (sd.get("state_map") or {}).items():
            occ = occ_from_json(occ_json)
            if occ is not None:
                sess.state_map[parse_cell(key, what="restored cell")] = occ
        sess.events = list(sd.get("events") or [])
        sess.confirmed_count = int(sd.get("confirmed_count", 0))
        sess.rejected_count = int(sd.get("rejected_count", 0))
        sess.seal_count = int(sd.get("seal_count", 0))
        sess.plan_version = int(sd.get("plan_version", 0))
        sess.status = sd.get("status", "planned")
        sess.plan_outcome = sd.get("plan_outcome")
        goal = sd.get("committed_goal") or {}
        sess.committed_goal = {parse_cell(k, what="restored goal"): occ_from_json(v)
                               for k, v in goal.items()}
        sess.committed_goal = {c: o for c, o in sess.committed_goal.items() if o is not None}
        sess.active_sequence = sd.get("active_sequence")
        sess.pinned_extra = {parse_cell(c, what="restored pin") for c in sd.get("pinned_extra", [])}
        sess.lock = self.lock
        sess.borrow_service = self
        sess.borrow_gate = self.install_gate
        sess.managed = True
        try:
            os.makedirs(os.path.join(self.data_dir, "history"), exist_ok=True)
            sess.audit_path = os.path.join(self.data_dir, "history", f"{sess.sid}.jsonl")
        except OSError:
            sess.audit_path = None
        if hasattr(self.store, "add_restored"):
            self.store.add_restored(sess)
        else:  # pragma: no cover - compatible with bare stores in unit tests
            self.store._sessions[sess.sid] = sess  # type: ignore[attr-defined]

    # -- small helpers ------------------------------------------------------
    def _session_exists(self, sid: str) -> bool:
        try:
            self.store.get(sid)
            return True
        except KeyError:
            return False

    def _get_session(self, sid: str) -> Session:
        try:
            return self.store.get(sid)
        except KeyError as exc:
            raise BorrowingError("SESSION_NOT_FOUND", f"no construction session {sid!r}",
                                 http_status=404) from exc

    def ordered_orders(self) -> List[Dict[str, Any]]:
        return sorted(self.orders.values(), key=lambda o: int(o["seq"]))

    def _holder_of(self, pid: str, *, exclude_order: Optional[str] = None
                   ) -> Optional[Dict[str, Any]]:
        """The non-returned order currently locking/holding ``pid``."""
        for o in self.ordered_orders():
            if o["order_id"] == exclude_order:
                continue
            if o["status"] in ACTIVE_LOAN_STATUSES and pid in (o.get("assignment") or []):
                return o
        return None

    def piece_public(self, pid: str) -> Dict[str, Any]:
        asset = self.pieces[pid]
        holder = self._holder_of(pid)
        if holder is None:
            location, status = LOCATION_IN_STOCK, LOCATION_IN_STOCK
        elif holder["status"] == OVERDUE:
            location, status = LOCATION_OVERDUE, OVERDUE
        else:
            location, status = LOCATION_CHECKED_OUT, PICKED_UP
        return {
            "id": pid,
            "note": asset.get("note", ""),
            "registered_at": asset.get("registered_at"),
            "registered_seq": asset.get("registered_seq"),
            "location": location,
            "status": status,
            "in_warehouse": holder is None,
            "holder_order_id": holder["order_id"] if holder else None,
            "hall_id": holder["hall_id"] if holder else None,
        }

    def hall_public(self, sid: str) -> Dict[str, Any]:
        hall = self.halls[sid]
        sess = None
        session_state = None
        installed: List[Dict[str, Any]] = []
        if self._session_exists(sid):
            sess = self.store.get(sid)
            with sess.lock:
                session_state = {
                    "session_id": sess.sid,
                    "status": sess.status,
                    "plan_version": sess.plan_version,
                    "confirmed_operation_count": sess.confirmed_count,
                    "rejected_attempt_count": sess.rejected_count,
                }
                allowed = set(hall["allowed_pieces"])
                for c, occ in sess.state_map.items():
                    if occ is not None and occ[0] == "M" and occ[1] in allowed:
                        installed.append({"piece_id": occ[1], "cell": list(c),
                                          "orientation": occ[2]})
        return {
            "hall_id": sid,
            "session_id": sid,
            "registered_at": hall.get("registered_at"),
            "allowed_pieces": list(hall["allowed_pieces"]),
            "session": session_state,
            "installed_borrowed_pieces": installed,
        }

    def window_state(self, o: Mapping[str, Any]) -> str:
        if self.clock < int(o["start"]):
            return "future"
        if self.clock >= int(o["end"]):
            return "closed"
        return "open"

    def order_public(self, o: Mapping[str, Any], *, timeline: bool = False) -> Dict[str, Any]:
        assignment = list(o.get("assignment") or [])
        reqs = o.get("requirements") or []
        while len(assignment) < len(reqs):
            assignment.append(None)
        out: Dict[str, Any] = {
            "order_id": o["order_id"],
            "seq": o["seq"],
            "hall_id": o["hall_id"],
            "session_id": o["hall_id"],
            "created_at": o.get("created_at"),
            "start": int(o["start"]),
            "end": int(o["end"]),
            "interval": {"start": int(o["start"]), "end": int(o["end"]),
                         "shape": "[start,end)"},
            "clock": self.clock,
            "window": self.window_state(o),
            "requirements": [{"index": r["index"], "acceptable": list(r["acceptable"])}
                             for r in reqs],
            "assignment": assignment,
            "assigned_pieces": [p for p in assignment if p],
            "fully_assigned": all(p is not None for p in assignment),
            "status": o["status"],
            "status_label": STATUS_LABELS.get(o["status"], o["status"]),
            "pickup": o.get("pickup"),
            "return": o.get("return"),
            "cancel": o.get("cancel"),
            "expired_at_clock": o.get("expired_at_clock"),
            "overdue_at_clock": o.get("overdue_at_clock"),
        }
        if timeline:
            out["events"] = [e for e in self.events
                             if e.get("order_id") == o["order_id"]]
        return out

    def dashboard(self) -> Dict[str, Any]:
        return {
            "ok": True,
            "clock": self.clock,
            "data_dir": self.data_dir,
            "piece_count": len(self.pieces),
            "hall_count": len(self.halls),
            "order_count": len(self.orders),
            "pieces": [self.piece_public(pid) for pid in sorted(self.pieces)],
            "halls": [self.hall_public(sid) for sid in sorted(self.halls)],
            "orders": [self.order_public(o) for o in self.ordered_orders()],
            "last_adjudication": self.last_adjudication,
        }

    # -- idempotency --------------------------------------------------------
    def _idem_resolve_locked(self, scope: str, key: Optional[str], body: Any
                             ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Return ('new', hash) or ('replay'/'conflict', record). Lock held."""
        if not key:
            return "none", None
        rec = self.idem.get((scope, key))
        h = canonical_hash(body)
        if rec is None:
            return "new", {"request_hash": h}
        if rec.get("request_hash") != h:
            raise BorrowingError(
                "IDEMPOTENCY_CONFLICT",
                f"request number {key!r} was already used at this operation entry "
                "with different content",
                http_status=409,
                details={"scope": scope, "request_id": key,
                         "original_event": rec.get("event")})
        return "replay", rec

    def _idem_store_locked(self, scope: str, key: Optional[str], body: Any,
                           http_status: int, response: Dict[str, Any],
                           event: str = "") -> None:
        if not key:
            return
        self.idem[(scope, key)] = {
            "scope": scope, "key": key,
            "request_hash": canonical_hash(body),
            "http_status": http_status, "response": response,
            "event": event, "stored_at": now_iso(),
        }

    def idem_check(self, scope: str, key: Optional[str], body: Any
                   ) -> Optional[Dict[str, Any]]:
        """For the HTTP operations entry: replay record or None (new).

        Raises BorrowingError on key reuse with different content.  Uses the
        reentrant lock so callers may hold it across execution.
        """
        with self.lock:
            kind, rec = self._idem_resolve_locked(scope, key, body)
            if kind == "replay":
                return rec
            return None

    def idem_store(self, scope: str, key: Optional[str], body: Any,
                   http_status: int, response: Dict[str, Any], event: str = "") -> None:
        with self.lock:
            self._idem_store_locked(scope, key, body, http_status, response, event)

    # -- adjudication --------------------------------------------------------
    def _constraints_locked(self) -> Tuple[frozenset, Dict[str, List[Tuple[int, int]]]]:
        forbidden: set[str] = set()
        fixed: Dict[str, List[Tuple[int, int]]] = {}
        for o in self.ordered_orders():
            if o["status"] == OVERDUE:
                # Overdue entities stay out of EVERY allocation until returned.
                for pid in o.get("assignment") or []:
                    if pid:
                        forbidden.add(pid)
            elif o["status"] == PICKED_UP:
                for pid in o.get("assignment") or []:
                    if pid:
                        fixed.setdefault(pid, []).append((int(o["start"]), int(o["end"])))
        return frozenset(forbidden), fixed

    def _adjudicate_locked(self, *, reason: str, extra: Optional[Dict[str, Any]] = None
                           ) -> Dict[str, Any]:
        """Apply clock transitions and recompute the canonical allocation of
        all still-valid unpicked orders.  Caller holds ``self.lock``."""
        expired: List[str] = []
        overdue: List[str] = []
        for o in self.ordered_orders():
            if o["status"] in PENDING_STATUSES and int(o["end"]) <= self.clock:
                o["status"] = EXPIRED
                o["expired_at_clock"] = self.clock
                expired.append(o["order_id"])
                self._event("order_expired", order_id=o["order_id"], hall_id=o["hall_id"],
                            clock=self.clock, start=o["start"], end=o["end"])
            elif o["status"] == PICKED_UP and int(o["end"]) <= self.clock:
                o["status"] = OVERDUE
                o["overdue_at_clock"] = self.clock
                overdue.append(o["order_id"])
                self._event("order_overdue", order_id=o["order_id"], hall_id=o["hall_id"],
                            clock=self.clock, deadline=o["end"],
                            pieces=list(o.get("assignment") or []))

        pending = [o for o in self.ordered_orders() if o["status"] in PENDING_STATUSES]
        forbidden, fixed = self._constraints_locked()
        assignments, exact = canonical_allocation(
            pending, forbidden=forbidden, fixed_intervals=fixed)

        reassigned: List[Dict[str, Any]] = []
        wait_supplement: List[str] = []
        allocated: List[str] = []
        for o, combo in zip(pending, assignments):
            new_assign = list(combo) if combo else [None] * len(o["requirements"])
            new_status = BOOKED if combo else WAIT_SUPPLEMENT
            old_assign = list(o.get("assignment") or [])
            if old_assign != new_assign:
                reassigned.append({"order_id": o["order_id"], "old": old_assign,
                                   "new": new_assign})
                self._event("order_reassigned", order_id=o["order_id"],
                            hall_id=o["hall_id"], old_assignment=old_assign,
                            new_assignment=new_assign, clock=self.clock, reason=reason)
            o["assignment"] = new_assign
            o["status"] = new_status
            if combo:
                allocated.append(o["order_id"])
            else:
                wait_supplement.append(o["order_id"])

        summary = {
            "clock": self.clock,
            "reason": reason,
            "exact_allocation": exact,
            "expired_orders": expired,
            "overdue_orders": overdue,
            "reassigned": reassigned,
            "allocated_orders": allocated,
            "wait_supplement_orders": wait_supplement,
            "quarantined_pieces": sorted(forbidden),
        }
        if extra:
            summary.update(extra)
        self.last_adjudication = summary
        self._event("adjudication", **summary)
        return summary

    def adjudicate(self, *, reason: str = "manual") -> Dict[str, Any]:
        with self.lock:
            summary = self._adjudicate_locked(reason=reason)
            self.persist()
            return summary

    # -- registration -------------------------------------------------------
    def register_pieces(self, body: Mapping[str, Any], key: Optional[str] = None
                        ) -> Tuple[int, Dict[str, Any]]:
        with self.lock:
            scope = "pieces:register"
            kind, rec = self._idem_resolve_locked(scope, key, body)
            if kind == "replay":
                return int(rec["http_status"]), rec["response"]

            raw_items = body.get("pieces") or body.get("piece_ids") or body.get("ids") \
                or body.get("mirror_pieces") or body.get("items")
            if raw_items is None and body.get("id") is not None:
                raw_items = [body]
            items: List[Tuple[str, str]] = []
            if raw_items is None:
                raise BorrowingError("BAD_REQUEST",
                                     "body must contain 'pieces': [id, ...] or [{id, note}]",
                                     http_status=400)
            for item in raw_items if isinstance(raw_items, list) else [raw_items]:
                if isinstance(item, Mapping):
                    pid = item.get("id") or item.get("piece_id") or item.get("编号")
                    note = str(item.get("note") or item.get("description") or "")
                else:
                    pid, note = item, ""
                if pid is None or not str(pid).strip():
                    raise BorrowingError("BAD_PIECE_ID", "every registered piece needs a non-empty id",
                                         http_status=400)
                pid = str(pid).strip()
                if len(pid) > 64:
                    raise BorrowingError("BAD_PIECE_ID", f"piece id too long: {pid!r}",
                                         http_status=400)
                items.append((pid, note))
            if not items:
                raise BorrowingError("BAD_REQUEST", "at least one piece id is required",
                                     http_status=400)
            seen_batch: set[str] = set()
            for pid, _note in items:
                if pid in seen_batch:
                    raise BorrowingError("DUPLICATE_PIECE",
                                         f"piece {pid!r} appears twice in the same registration",
                                         details={"piece_id": pid})
                seen_batch.add(pid)
                if pid in self.pieces:
                    raise BorrowingError("DUPLICATE_PIECE",
                                         f"warehouse piece {pid!r} is already registered",
                                         details={"piece_id": pid,
                                                  "registered_at": self.pieces[pid].get("registered_at")})

            registered: List[str] = []
            for pid, note in items:
                asset = {"id": pid, "note": note, "registered_at": now_iso(),
                         "registered_seq": len(self.pieces) + 1}
                self.pieces[pid] = asset
                registered.append(pid)
            self._event("pieces_registered", pieces=registered)
            summary = self._adjudicate_locked(reason="pieces_registered")
            payload = {"ok": True, "registered": registered,
                       "pieces": [self.piece_public(pid) for pid in sorted(self.pieces)],
                       "adjudication": summary}
            self._idem_store_locked(scope, key, body, 201, payload, "pieces_registered")
            self.persist()
            return 201, payload

    def register_hall(self, body: Mapping[str, Any], key: Optional[str] = None
                     ) -> Tuple[int, Dict[str, Any]]:
        with self.lock:
            scope = "halls:register"
            kind, rec = self._idem_resolve_locked(scope, key, body)
            if kind == "replay":
                return int(rec["http_status"]), rec["response"]

            sid = body.get("session_id") or body.get("hall_id") or body.get("session") \
                or body.get("sid") or body.get("hall")
            if sid is None or not str(sid).strip():
                raise BorrowingError("BAD_REQUEST",
                                     "body must contain 'session_id' (an existing construction session)",
                                     http_status=400)
            sid = str(sid).strip()
            sess = self._get_session(sid)

            allowed_raw = body.get("piece_ids") or body.get("pieces") or body.get("allowed_pieces") \
                or body.get("usable_pieces") or body.get("mirror_ids") or body.get("warehouse_pieces")
            if allowed_raw is None:
                raise BorrowingError("BAD_REQUEST",
                                     "hall registration must declare 'piece_ids': the warehouse "
                                     "mirror numbers this session may use", http_status=400)
            allowed: List[str] = []
            for v in (allowed_raw if isinstance(allowed_raw, list) else [allowed_raw]):
                pid = str(v).strip()
                if not pid:
                    raise BorrowingError("BAD_PIECE_ID", "declared piece ids must be non-empty",
                                         http_status=400)
                if pid not in allowed:
                    allowed.append(pid)
            if not allowed:
                raise BorrowingError("BAD_REQUEST", "a managed hall must declare at least one piece",
                                     http_status=400)
            unknown = [p for p in allowed if p not in self.pieces]
            if unknown:
                raise BorrowingError("UNKNOWN_WAREHOUSE_PIECE",
                                     f"undeclared warehouse piece ids: {unknown}; register them first",
                                     http_status=400, details={"unknown": unknown})
            if sid in self.halls:
                raise BorrowingError("HALL_ALREADY_MANAGED",
                                     f"session {sid} is already a managed borrowing hall",
                                     details={"hall": self.hall_public(sid)})
            # Invariant at onboarding: every declared entity is physically in
            # the warehouse (纳管时这些镜件都在库房).
            not_in_stock = []
            for pid in allowed:
                holder = self._holder_of(pid)
                if holder is not None:
                    not_in_stock.append({"piece_id": pid, "holder_order_id": holder["order_id"],
                                         "status": holder["status"]})
            if not_in_stock:
                raise BorrowingError("PIECE_NOT_IN_WAREHOUSE_AT_ONBOARD",
                                     "at onboarding every declared piece must be in the warehouse",
                                     details={"not_in_stock": not_in_stock})

            hall = {"session_id": sid, "allowed_pieces": allowed, "registered_at": now_iso()}
            self.halls[sid] = hall
            # Share the single coordination lock with the session and attach
            # the install gate.  Session operations on this hall now serialize
            # with every borrowing action.
            sess.lock = self.lock
            sess.borrow_service = self
            sess.borrow_gate = self.install_gate
            sess.managed = True
            self._event("hall_managed", session_id=sid, allowed_pieces=allowed)
            payload = {"ok": True, "hall": self.hall_public(sid),
                       "session_id": sid, "allowed_pieces": allowed}
            self._idem_store_locked(scope, key, body, 201, payload, "hall_managed")
            self.persist()
            return 201, payload

    # -- clock --------------------------------------------------------------
    def advance_clock(self, body: Mapping[str, Any], key: Optional[str] = None
                      ) -> Tuple[int, Dict[str, Any]]:
        with self.lock:
            scope = "clock:advance"
            kind, rec = self._idem_resolve_locked(scope, key, body)
            if kind == "replay":
                return int(rec["http_status"]), rec["response"]

            previous = self.clock
            target: Optional[int] = None
            for f in ("to", "clock", "now", "at", "target_clock", "current_clock"):
                if body.get(f) is not None:
                    target = as_clock_int(body[f], f)
                    break
            if target is None:
                for f in ("advance", "delta", "step", "increment"):
                    if body.get(f) is not None:
                        delta = as_clock_int(body[f], f)
                        if delta < 0:
                            raise BorrowingError("BAD_CLOCK", "advance delta must be >= 0",
                                                 http_status=400)
                        target = previous + delta
                        break
            if target is None:
                raise BorrowingError("BAD_REQUEST",
                                     "clock advance requires {'to': <integer>} or {'advance': <n>}",
                                     http_status=400)
            if target < previous:
                raise BorrowingError("CLOCK_ROLLBACK_FORBIDDEN",
                                     f"business clock is monotonic: cannot move from {previous} to {target}",
                                     details={"clock": previous, "requested": target})
            self.clock = target
            self._event("clock_advanced", previous=previous, clock=target)
            summary = self._adjudicate_locked(reason="clock_advance",
                                              extra={"previous_clock": previous})
            payload = {"ok": True, "clock": self.clock, "previous_clock": previous,
                       "advanced": target != previous, "adjudication": summary}
            self._idem_store_locked(scope, key, body, 200, payload, "clock_advanced")
            self.persist()
            return 200, payload

    def get_clock(self) -> Dict[str, Any]:
        with self.lock:
            return {"ok": True, "clock": self.clock}

    # -- orders -------------------------------------------------------------
    def _parse_order_request(self, body: Mapping[str, Any]) -> Dict[str, Any]:
        hall_id = body.get("hall_id") or body.get("session_id") or body.get("hall") \
            or body.get("session") or body.get("sid")
        if hall_id is None or not str(hall_id).strip():
            raise BorrowingError("BAD_REQUEST",
                                 "order must name one managed hall: 'hall_id' (the construction "
                                 "session id)", http_status=400)
        hall_id = str(hall_id).strip()
        if hall_id not in self.halls:
            raise BorrowingError("HALL_NOT_MANAGED",
                                 f"hall/session {hall_id!r} is not registered for borrowing; "
                                 "call POST /api/borrowing/halls first", http_status=409)
        allowed = list(self.halls[hall_id]["allowed_pieces"])

        interval = body.get("interval") or body.get("window") or body.get("period")
        start = end = None
        if isinstance(interval, Mapping):
            start = _first_mapping_value(interval, ("start", "start_at", "begin", "from"))
            end = _first_mapping_value(interval, ("end", "end_at", "deadline",
                                                 "return_deadline", "until"))
        elif isinstance(interval, (list, tuple)) and len(interval) == 2:
            start, end = interval[0], interval[1]
        if start is None:
            start = _first_mapping_value(body, ("start", "start_at", "begin", "from"))
        if end is None:
            end = _first_mapping_value(body, ("end", "end_at", "deadline",
                                               "return_deadline", "until"))
        if start is None or end is None:
            raise BorrowingError("BAD_INTERVAL",
                                 "order requires a half-open borrowing interval [start, end) via "
                                 "'start' and 'end' (or 'interval': [s, e])", http_status=400)
        start_i = as_clock_int(start, "start")
        end_i = as_clock_int(end, "end")
        if end_i <= start_i:
            raise BorrowingError("BAD_INTERVAL",
                                 f"interval must satisfy end > start (got [{start_i}, {end_i}))",
                                 http_status=400)
        if end_i <= self.clock:
            raise BorrowingError("INTERVAL_IN_PAST",
                                 f"interval end {end_i} is not after current clock {self.clock}; "
                                 "book a current or future interval", http_status=400)

        raw_reqs = body.get("requirements") or body.get("items") or body.get("demands") \
            or body.get("needs") or body.get("requests")
        if raw_reqs is None:
            raise BorrowingError("BAD_REQUIREMENTS",
                                 "order requires an ordered 'requirements' list, each item with an "
                                 "'acceptable' list of piece ids", http_status=400)
        if not isinstance(raw_reqs, list) or not raw_reqs:
            raise BorrowingError("BAD_REQUIREMENTS", "requirements must be a non-empty ordered list",
                                 http_status=400)

        requirements: List[Dict[str, Any]] = []
        for i, item in enumerate(raw_reqs):
            if isinstance(item, Mapping):
                acc = item.get("acceptable") or item.get("pieces") or item.get("piece_ids") \
                    or item.get("options") or item.get("candidates") or item.get("ids")
            elif isinstance(item, (list, tuple)):
                acc = list(item)
            elif isinstance(item, str):
                acc = [item]
            else:
                raise BorrowingError("BAD_REQUIREMENTS",
                                     f"requirement #{i} must be an object with 'acceptable' or a list",
                                     http_status=400)
            if acc is None or not isinstance(acc, (list, tuple)) or not acc:
                raise BorrowingError("BAD_REQUIREMENTS",
                                     f"requirement #{i} has no acceptable piece set", http_status=400)
            acceptable: List[str] = []
            for pid in acc:
                pid_s = str(pid).strip()
                if not pid_s:
                    raise BorrowingError("BAD_PIECE_ID",
                                         f"requirement #{i} contains an empty piece id", http_status=400)
                if pid_s not in self.pieces:
                    raise BorrowingError("UNKNOWN_WAREHOUSE_PIECE",
                                         f"requirement #{i} references unregistered piece {pid_s!r}",
                                         http_status=400, details={"piece_id": pid_s})
                if pid_s not in allowed:
                    raise BorrowingError("PIECE_NOT_DECLARED_FOR_HALL",
                                         f"piece {pid_s!r} is not declared usable by hall {hall_id!r} "
                                         f"(allowed={allowed})", http_status=400,
                                         details={"piece_id": pid_s, "hall_id": hall_id,
                                                  "allowed_pieces": allowed})
                if pid_s not in acceptable:
                    acceptable.append(pid_s)
            requirements.append({"index": i, "acceptable": acceptable})

        return {"hall_id": hall_id, "start": start_i, "end": end_i,
                "requirements": requirements}

    def create_order(self, body: Mapping[str, Any], key: Optional[str] = None
                     ) -> Tuple[int, Dict[str, Any]]:
        with self.lock:
            scope = "orders:create"
            kind, rec = self._idem_resolve_locked(scope, key, body)
            if kind == "replay":
                return int(rec["http_status"]), rec["response"]

            parsed = self._parse_order_request(body)

            # Prospective set: every still-valid unpicked order plus the new one.
            existing_pending = [o for o in self.ordered_orders()
                                if o["status"] in PENDING_STATUSES]
            new_seq = self.seq_counter + 1
            new_oid = f"BO-{new_seq:04d}"
            stub = {"order_id": new_oid, "seq": new_seq, **parsed}
            prospective = existing_pending + [stub]

            forbidden, fixed = self._constraints_locked()
            assignments, exact = canonical_allocation(
                prospective, forbidden=forbidden, fixed_intervals=fixed)
            if any(a is None for a in assignments):
                missing = [prospective[i]["order_id"] for i, a in enumerate(assignments)
                           if a is None]
                raise BorrowingError(
                    "RESERVATION_NOT_FEASIBLE",
                    "new order cannot be fully equipped together with all still-valid "
                    "unpicked orders; existing commitments are unchanged",
                    http_status=409,
                    details={"infeasible_orders": missing, "exact_allocation": exact,
                             "clock": self.clock,
                             "quarantined_pieces": sorted(forbidden)})

            # Accept: commit the new order and the canonical allocation for all.
            self.seq_counter = new_seq
            order = {
                "order_id": new_oid,
                "seq": new_seq,
                "created_at": now_iso(),
                **parsed,
                "assignment": list(assignments[-1]),
                "status": BOOKED,
                "pickup": None, "return": None, "cancel": None,
                "expired_at_clock": None, "overdue_at_clock": None,
            }
            self.orders[new_oid] = order

            reassigned: List[Dict[str, Any]] = []
            for o, combo in zip(existing_pending, assignments[:-1]):
                new_assign = list(combo)  # type: ignore[arg-type]
                old_assign = list(o.get("assignment") or [])
                if old_assign != new_assign:
                    reassigned.append({"order_id": o["order_id"], "old": old_assign,
                                       "new": new_assign})
                    self._event("order_reassigned", order_id=o["order_id"],
                                hall_id=o["hall_id"], old_assignment=old_assign,
                                new_assignment=new_assign, clock=self.clock,
                                reason="new_order_accepted")
                o["assignment"] = new_assign
                o["status"] = BOOKED

            canonical_flat = [pid for combo in assignments for pid in (combo or [])]
            self._event("order_created", order_id=new_oid, hall_id=parsed["hall_id"],
                        interval=[parsed["start"], parsed["end"]],
                        requirements=parsed["requirements"],
                        assignment=list(assignments[-1]), clock=self.clock,
                        canonical_sequence=canonical_flat, reassigned=reassigned)
            self.last_adjudication = {
                "clock": self.clock, "reason": "order_created",
                "exact_allocation": exact, "reassigned": reassigned,
                "canonical_sequence": canonical_flat,
                "allocated_orders": [o["order_id"] for o in prospective],
                "wait_supplement_orders": [],
                "quarantined_pieces": sorted(forbidden),
            }
            payload = {"ok": True, "order": self.order_public(order),
                       "allocation": {"canonical_sequence": canonical_flat,
                                     "assignments": {o["order_id"]: list(a or [])
                                                    for o, a in zip(prospective, assignments)}},
                       "reassigned": reassigned, "clock": self.clock}
            self._idem_store_locked(scope, key, body, 201, payload, "order_created")
            self.persist()
            return 201, payload

    def get_order(self, oid: str, *, timeline: bool = False) -> Dict[str, Any]:
        with self.lock:
            o = self.orders.get(oid)
            if o is None:
                raise BorrowingError("ORDER_NOT_FOUND", f"no reservation order {oid!r}",
                                     http_status=404)
            return {"ok": True, "order": self.order_public(o, timeline=timeline),
                    "clock": self.clock}

    def list_orders(self, *, hall_id: Optional[str] = None,
                    status: Optional[str] = None) -> Dict[str, Any]:
        with self.lock:
            orders = self.ordered_orders()
            if hall_id:
                orders = [o for o in orders if o["hall_id"] == hall_id]
            if status:
                orders = [o for o in orders if o["status"] == status]
            return {"ok": True, "clock": self.clock,
                    "orders": [self.order_public(o) for o in orders]}

    def cancel_order(self, oid: str, body: Optional[Mapping[str, Any]] = None,
                     key: Optional[str] = None) -> Tuple[int, Dict[str, Any]]:
        body = body or {}
        with self.lock:
            scope = f"cancel:{oid}"
            kind, rec = self._idem_resolve_locked(scope, key, body)
            if kind == "replay":
                return int(rec["http_status"]), rec["response"]

            o = self.orders.get(oid)
            if o is None:
                raise BorrowingError("ORDER_NOT_FOUND", f"no reservation order {oid!r}",
                                     http_status=404)
            if o["status"] not in PENDING_STATUSES:
                raise BorrowingError("ORDER_NOT_CANCELLABLE",
                                     f"only unpicked orders can be cancelled; {oid} is {o['status']}",
                                     http_status=409,
                                     details={"status": o["status"]})
            o["status"] = CANCELLED
            o["cancel"] = {"clock": self.clock, "at": now_iso(), "request_id": key,
                           "reason": body.get("reason")}
            self._event("order_cancelled", order_id=oid, hall_id=o["hall_id"],
                        clock=self.clock, reason=body.get("reason"))
            summary = self._adjudicate_locked(reason="cancel", extra={"cancelled": oid})
            payload = {"ok": True, "order": self.order_public(o), "adjudication": summary,
                       "clock": self.clock}
            self._idem_store_locked(scope, key, body, 200, payload, "order_cancelled")
            self.persist()
            return 200, payload

    # -- pickup / return ----------------------------------------------------
    def pickup_order(self, oid: str, body: Optional[Mapping[str, Any]] = None,
                     key: Optional[str] = None) -> Tuple[int, Dict[str, Any]]:
        body = body or {}
        with self.lock:
            scope = f"pickup:{oid}"
            kind, rec = self._idem_resolve_locked(scope, key, body)
            if kind == "replay":
                return int(rec["http_status"]), rec["response"]

            o = self.orders.get(oid)
            if o is None:
                raise BorrowingError("ORDER_NOT_FOUND", f"no reservation order {oid!r}",
                                     http_status=404)
            if o["status"] == CANCELLED:
                raise BorrowingError("ORDER_CANCELLED", f"order {oid} was cancelled",
                                     details={"order_id": oid})
            if o["status"] == EXPIRED:
                raise BorrowingError("ORDER_EXPIRED",
                                     f"order {oid} expired at deadline {o['end']} (clock {self.clock})",
                                     details={"order_id": oid, "deadline": o["end"],
                                              "clock": self.clock})
            if o["status"] == RETURNED:
                raise BorrowingError("ORDER_RETURNED", f"order {oid} has already been returned",
                                     details={"order_id": oid})
            if o["status"] in ACTIVE_LOAN_STATUSES:
                raise BorrowingError("ORDER_ALREADY_PICKED_UP",
                                     f"order {oid} is already picked up ({o['status']})",
                                     details={"order_id": oid, "status": o["status"],
                                              "pickup": o.get("pickup")})
            if o["status"] == WAIT_SUPPLEMENT:
                raise BorrowingError("ORDER_WAIT_SUPPLEMENT",
                                     f"order {oid} is marked 待补 and has no complete assignment",
                                     details={"order_id": oid,
                                              "assignment": o.get("assignment")})
            # BOOKED
            if not (int(o["start"]) <= self.clock < int(o["end"])):
                raise BorrowingError("OUTSIDE_RESERVATION_WINDOW",
                                     f"pickup only inside [{o['start']}, {o['end']}); "
                                     f"current clock is {self.clock}",
                                     details={"order_id": oid, "clock": self.clock,
                                              "start": o["start"], "end": o["end"],
                                              "window": self.window_state(o)})
            assignment = list(o.get("assignment") or [])
            if len(assignment) != len(o["requirements"]) or any(p is None for p in assignment):
                raise BorrowingError("ORDER_NOT_FULLY_ALLOCATED",
                                     f"order {oid} has no complete assignment",
                                     details={"assignment": assignment})
            # Every assigned entity must actually be in the warehouse.
            not_in_stock: List[Dict[str, Any]] = []
            for pid in assignment:
                holder = self._holder_of(pid, exclude_order=oid)
                if holder is not None:
                    not_in_stock.append({"piece_id": pid, "holder_order_id": holder["order_id"],
                                         "status": holder["status"]})
            if not_in_stock:
                raise BorrowingError("PIECE_NOT_IN_WAREHOUSE",
                                     "one or more assigned pieces are not physically in the warehouse",
                                     details={"not_in_stock": not_in_stock})

            receipt = {
                "receipt_id": f"BPR-{oid}",
                "type": "borrowing_pickup_receipt",
                "status": "confirmed",
                "order_id": oid,
                "hall_id": o["hall_id"],
                "clock": self.clock,
                "applied_at": now_iso(),
                "interval": {"start": int(o["start"]), "end": int(o["end"]),
                             "shape": "[start,end)"},
                "pieces": list(assignment),
                "request_id": key,
            }
            o["status"] = PICKED_UP
            o["pickup"] = receipt
            self._event("order_picked_up", order_id=oid, hall_id=o["hall_id"],
                        clock=self.clock, pieces=list(assignment), receipt_id=receipt["receipt_id"],
                        request_id=key)
            payload = {"ok": True, "pickup_receipt": receipt,
                       "receipt": receipt,
                       "order": self.order_public(o), "clock": self.clock}
            self._idem_store_locked(scope, key, body, 200, payload, "order_picked_up")
            self.persist()
            return 200, payload

    def _pieces_present_in_hall(self, sid: str, pids: Sequence[str]) -> List[Dict[str, Any]]:
        sess = self._get_session(sid)
        wanted = set(pids)
        present: List[Dict[str, Any]] = []
        with sess.lock:  # managed sessions share self.lock (RLock -> reentrant)
            for c, occ in sess.state_map.items():
                if occ is not None and occ[0] == "M" and occ[1] in wanted:
                    present.append({"piece_id": occ[1], "cell": list(c),
                                    "orientation": occ[2]})
        return sorted(present, key=lambda d: d["piece_id"])

    def return_order(self, oid: str, body: Optional[Mapping[str, Any]] = None,
                      key: Optional[str] = None) -> Tuple[int, Dict[str, Any]]:
        body = body or {}
        with self.lock:
            scope = f"return:{oid}"
            kind, rec = self._idem_resolve_locked(scope, key, body)
            if kind == "replay":
                return int(rec["http_status"]), rec["response"]

            o = self.orders.get(oid)
            if o is None:
                raise BorrowingError("ORDER_NOT_FOUND", f"no reservation order {oid!r}",
                                     http_status=404)
            if o["status"] == RETURNED:
                raise BorrowingError("ORDER_ALREADY_RETURNED", f"order {oid} is already returned",
                                     details={"order_id": oid, "return": o.get("return")})
            if o["status"] in PENDING_STATUSES:
                raise BorrowingError("ORDER_NOT_PICKED_UP",
                                     f"order {oid} has not been picked up; nothing to return",
                                     details={"order_id": oid, "status": o["status"]})
            if o["status"] in (CANCELLED, EXPIRED):
                raise BorrowingError(f"ORDER_{o['status'].upper()}",
                                     f"order {oid} is {o['status']} and cannot be returned",
                                     details={"order_id": oid, "status": o["status"]})
            # PICKED_UP or OVERDUE: warehouse may confirm only once every order
            # piece is no longer present in the hall construction layout.
            present = self._pieces_present_in_hall(o["hall_id"], o.get("assignment") or [])
            if present:
                raise BorrowingError("PIECE_STILL_IN_HALL",
                                     "return cannot be confirmed until every order mirror has been "
                                     "removed from the hall session layout",
                                     details={"order_id": oid, "present": present,
                                              "remaining": [p for p in o["assignment"]
                                                            if p in {x["piece_id"] for x in present}]})

            receipt = {
                "receipt_id": f"BRR-{oid}",
                "type": "borrowing_return_receipt",
                "status": "confirmed",
                "order_id": oid,
                "hall_id": o["hall_id"],
                "clock": self.clock,
                "applied_at": now_iso(),
                "pieces": list(o.get("assignment") or []),
                "overdue": o["status"] == OVERDUE,
                "request_id": key,
            }
            o["status"] = RETURNED
            o["return"] = receipt
            self._event("order_returned", order_id=oid, hall_id=o["hall_id"],
                        clock=self.clock, pieces=list(o.get("assignment") or []),
                        overdue=receipt["overdue"], receipt_id=receipt["receipt_id"],
                        request_id=key)
            # Return releases quarantine/committed capacity -> re-adjudicate.
            summary = self._adjudicate_locked(reason="return",
                                              extra={"returned": oid})
            payload = {"ok": True, "return_receipt": receipt, "receipt": receipt,
                       "order": self.order_public(o), "adjudication": summary,
                       "clock": self.clock}
            self._idem_store_locked(scope, key, body, 200, payload, "order_returned")
            self.persist()
            return 200, payload

    # -- construction-session install gate ----------------------------------
    def install_gate(self, sid: str, pid: Optional[str]) -> bool:
        """Gate used by the managed session's single-cell install validation.

        Returns ``True`` when ``pid`` is a warehouse asset declared for this
        hall AND the install is currently lawful (the hall has picked the whole
        order containing it and the clock is still before the deadline).
        Returns ``False`` when ``pid`` is not a declared borrowed piece for the
        session, so the ordinary puzzle-catalog rules apply unchanged.
        Raises :class:`OperationRejected` (recorded by the session as a
        rejected construction attempt) when a declared borrowed piece cannot
        be installed now.
        """
        if pid is None:
            return False
        with self.lock:
            hall = self.halls.get(sid)
            if hall is None or pid not in hall.get("allowed_pieces", []):
                return False
            active = [o for o in self.ordered_orders()
                      if o["hall_id"] == sid and pid in (o.get("assignment") or [])
                      and o["status"] == PICKED_UP]
            overdue = [o for o in self.ordered_orders()
                       if o["hall_id"] == sid and pid in (o.get("assignment") or [])
                       and o["status"] == OVERDUE]
            if overdue and not active:
                o = overdue[0]
                raise OperationRejected(
                    "BORROW_DEADLINE_PASSED",
                    f"warehouse mirror {pid!r} belongs to order {o['order_id']} whose return "
                    f"deadline {o['end']} has passed (clock {self.clock}); overdue pieces cannot "
                    "be installed until returned and re-issued",
                    {"piece_id": pid, "order_id": o["order_id"], "deadline": o["end"],
                     "clock": self.clock, "hall_id": sid})
            if not active:
                raise OperationRejected(
                    "BORROW_NOT_CHECKED_OUT",
                    f"warehouse mirror {pid!r} has not been picked up by hall {sid}; "
                    "install is allowed only after the order containing it is picked within "
                    "its reservation window",
                    {"piece_id": pid, "hall_id": sid, "clock": self.clock})
            o = active[0]
            if not (int(o["start"]) <= self.clock < int(o["end"])):
                raise OperationRejected(
                    "BORROW_DEADLINE_PASSED",
                    f"warehouse mirror {pid!r} is outside its borrow interval "
                    f"[{o['start']}, {o['end']}) at clock {self.clock}",
                    {"piece_id": pid, "order_id": o["order_id"], "start": o["start"],
                     "end": o["end"], "clock": self.clock})
            return True

    # -- event query --------------------------------------------------------
    def events(self, *, event_type: Optional[str] = None,
                limit: Optional[int] = None) -> List[Dict[str, Any]]:
        with self.lock:
            evs = self.events
            if event_type:
                evs = [e for e in evs if e.get("event") == event_type]
            if limit:
                evs = evs[-limit:]
            return [json.loads(json.dumps(e, ensure_ascii=False, default=str)) for e in evs]
