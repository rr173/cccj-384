"""Local HTTP service for the mirror-sign planner (stdlib ``http.server``).

Endpoints (JSON in / JSON out):

    GET  /health                              liveness
    GET  /                                    service + API catalogue
    GET  /api/docs                            same catalogue + schema notes
    GET  /api/example                         bundled finite-grid example input
    POST /api/validate                        finite-grid validation (+ normalization)
    POST /api/solve                           stateless solve: layout + safe sequence
    POST /api/selftest                        run built-in verification scenarios
    POST /api/sessions                        create a stateful construction session
    GET  /api/sessions                        list sessions
    GET  /api/sessions/{sid}                  live session state + current plan
    GET  /api/sessions/{sid}/history          append-only event/history query
    GET  /api/sessions/{sid}/receipts         confirmed operation receipts
    POST /api/sessions/{sid}/operations       apply one single-cell operation -> receipt
    POST /api/sessions/{sid}/seal             封屏 fact change + immediate recompute
    POST /api/sessions/{sid}/replan           full re-optimization from live state

The server is dependency-free and binds 0.0.0.0:8080 by default (override with
``--port`` or the ``PORT`` environment variable).
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

from . import __service__, __version__
from .borrowing import (
    BorrowingError, BorrowingService, extract_idem_key,
)
from .model import PuzzleError, normalize_puzzle, validate_finite_grid
from .selftest import run_selftest
from .session import OperationRejected, SessionStore, apply_seal, execute_operation, replan_session
from .solver import solve_raw

WORKSPACE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXAMPLE_PATH = os.path.join(WORKSPACE_ROOT, "examples", "sample_museum.json")

API_CATALOG = {
    "service": __service__,
    "version": __version__,
    "endpoints": [
        {"method": "GET", "path": "/health", "purpose": "liveness probe"},
        {"method": "GET", "path": "/api/docs", "purpose": "API catalogue and input schema"},
        {"method": "GET", "path": "/api/example", "purpose": "bundled finite-grid example puzzle"},
        {"method": "POST", "path": "/api/validate", "purpose": "validate input and finite grid"},
        {"method": "POST", "path": "/api/solve", "purpose": "solve layout + shortest safe sequence (stateless)"},
        {"method": "POST", "path": "/api/selftest", "purpose": "run built-in finite-grid verification"},
        {"method": "POST", "path": "/api/sessions", "purpose": "create stateful session from puzzle JSON"},
        {"method": "GET", "path": "/api/sessions", "purpose": "list sessions"},
        {"method": "GET", "path": "/api/sessions/{sid}", "purpose": "session state and current plan"},
        {"method": "GET", "path": "/api/sessions/{sid}/history", "purpose": "history query (?type=&limit=)"},
        {"method": "GET", "path": "/api/sessions/{sid}/receipts", "purpose": "operation receipts"},
        {"method": "POST", "path": "/api/sessions/{sid}/operations",
         "purpose": "apply one operation; body {'step':1} or explicit op object; "
                    "optional request_id/Idempotency-Key for replay-safe confirmation"},
        {"method": "POST", "path": "/api/sessions/{sid}/seal", "purpose": "seal event patch + replan"},
        {"method": "POST", "path": "/api/sessions/{sid}/replan", "purpose": "re-optimize from confirmed state"},
        {"method": "GET", "path": "/api/borrowing/state", "purpose": "shared-borrowing dashboard: clock, pieces, halls, orders"},
        {"method": "GET", "path": "/api/borrowing/clock", "purpose": "current integer business clock"},
        {"method": "POST", "path": "/api/borrowing/clock/advance",
         "purpose": "advance clock monotonically; {'to':N} or {'advance':n}; triggers re-adjudication"},
        {"method": "GET", "path": "/api/borrowing/pieces", "purpose": "registered warehouse mirror entities + derived location"},
        {"method": "POST", "path": "/api/borrowing/pieces",
         "purpose": "register entity mirror numbers; {'pieces':['K1',...]} (all start in warehouse)"},
        {"method": "GET", "path": "/api/borrowing/halls", "purpose": "managed exhibition halls (existing sessions) + declared pieces"},
        {"method": "POST", "path": "/api/borrowing/halls",
         "purpose": "onboard an existing session; {'session_id':'S-..','piece_ids':['K1',...]};"
                    " declared pieces must all be in warehouse"},
        {"method": "GET", "path": "/api/borrowing/orders", "purpose": "list reservation orders (?hall_id=&status=)"},
        {"method": "POST", "path": "/api/borrowing/orders",
         "purpose": "create reservation {'hall_id','start','end','requirements':[{'acceptable':[...]}]};"
                    " accepted only when all valid unpicked orders can be fully equipped"},
        {"method": "GET", "path": "/api/borrowing/orders/{oid}", "purpose": "order status + current assignment (?timeline=1)"},
        {"method": "POST", "path": "/api/borrowing/orders/{oid}/cancel", "purpose": "cancel an unpicked order"},
        {"method": "POST", "path": "/api/borrowing/orders/{oid}/pickup",
         "purpose": "whole-order pickup inside [start,end); assigned pieces must be in warehouse; "
                    "supports request_id/Idempotency-Key"},
        {"method": "POST", "path": "/api/borrowing/orders/{oid}/return",
         "purpose": "confirm warehouse return after every order piece left the hall layout; "
                    "supports request_id/Idempotency-Key"},
        {"method": "GET", "path": "/api/borrowing/events", "purpose": "borrowing event audit (?type=&limit=)"},
    ],
    "borrowing_aliases": {
        "/api/borrowing/reservations": "alias of /api/borrowing/orders",
        "/api/loans": "alias prefix of /api/borrowing",
    },
    "borrowing_statuses": {
        "booked": "accepted, unpicked, fully assigned (ready to pick inside window)",
        "wait_supplement": "accepted, unpicked, currently cannot be fully equipped (待补)",
        "picked_up": "whole order picked and pieces locked",
        "overdue": "picked past return deadline; entities quarantined from new allocation",
        "returned": "all pieces confirmed back in warehouse (terminal)",
        "expired": "unpicked order reached its deadline (terminal)",
        "cancelled": "unpicked order cancelled (terminal)",
    },
    "idempotency": "pickup/return and managed-session operation confirmations accept "
                   "'request_id' (body) or 'Idempotency-Key' (header); same key + same content "
                   "replays the original success; same key + different content -> 409 IDEMPOTENCY_CONFLICT",
    "operation_kinds": [
        "install_mirror {cell, piece_id, orientation}",
        "remove_mirror {cell}",
        "rotate_mirror {cell, orientation}",
        "install_label {label_id}",
        "remove_label {cell|label_id}",
    ],
    "objective_order": ["substitute_labels(min)", "changed_current_cells(min)",
                         "canonical signature by (x,y) then id string (lex min)"],
    "sequence_tie_break": ["operation count min", "lexicographic OP-id sequence min"],
}

VALIDATION_CODES = {
    "BAD_INPUT", "BAD_DIRECTION", "BAD_ORIENTATION", "BAD_CELL", "BAD_GRID",
    "OUT_OF_BOUNDS", "NO_REFLECTION_TABLE", "BAD_REFLECTION_TABLE",
    "INCOMPLETE_REFLECTION_TABLE", "BAD_OBSERVER", "DUPLICATE_ID", "BAD_PIECE",
    "UNKNOWN_ORIENTATION", "BAD_LABEL", "UNKNOWN_OBSERVER", "BAD_CURRENT",
    "CONFLICTING_CURRENT", "BAD_OPTION",
}

_IDEM_QUERY_FIELDS = ("request_id", "request_no", "req_id",
                      "idempotency_key", "idempotency-key", "request_key")


def _query_request_key(handler: "BaseHTTPRequestHandler") -> Optional[str]:
    qs = parse_qs(urlparse(handler.path).query)
    for f in _IDEM_QUERY_FIELDS:
        vals = qs.get(f)
        if vals and str(vals[0]).strip():
            return str(vals[0]).strip()
    return None


def _load_example() -> Optional[Dict[str, Any]]:
    try:
        with open(EXAMPLE_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None


def make_handler(store: SessionStore, borrow: Optional[BorrowingService] = None):
    if borrow is None:
        borrow = BorrowingService(store)

    class Handler(BaseHTTPRequestHandler):
        server_version = f"{__service__}/{__version__}"
        protocol_version = "HTTP/1.1"

        # quiet logs; errors still printed by the default hook
        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            if os.environ.get("MIRROR_SIGN_HTTP_LOG") == "1":
                sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

        # -- helpers --------------------------------------------------------
        def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
            self.send_header("Access-Control-Allow-Headers",
                             "Content-Type,Authorization,Idempotency-Key,X-Request-Id")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            if length > 8 * 1024 * 1024:
                raise ValueError("request body too large")
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ValueError(f"invalid JSON: {exc}") from exc
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object")
            return data

        def _error(self, status: int, code: str, message: str,
                   details: Optional[Dict[str, Any]] = None) -> None:
            self._send_json(status, {"ok": False, "error": code, "message": message,
                                     "details": details or {}})

        def _borrow_error(self, exc: BorrowingError) -> None:
            self._error(exc.http_status, exc.code, exc.message, exc.details)

        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
            self.send_header("Access-Control-Allow-Headers",
                             "Content-Type,Authorization,Idempotency-Key,X-Request-Id")
            self.send_header("Content-Length", "0")
            self.end_headers()

        # -- routing --------------------------------------------------------
        def do_GET(self) -> None:  # noqa: N802
            try:
                parsed = urlparse(self.path)
                path = parsed.path.rstrip("/") or "/"
                qs = parse_qs(parsed.query)
                if path == "/health":
                    self._send_json(200, {"ok": True, "service": __service__,
                                          "version": __version__,
                                          "sessions": len(store.list()),
                                          "borrowing": {"clock": borrow.clock,
                                                        "pieces": len(borrow.pieces),
                                                        "halls": len(borrow.halls),
                                                        "orders": len(borrow.orders)}})
                    return
                if path in ("/", "/api", "/api/docs"):
                    self._send_json(200, API_CATALOG)
                    return
                if path == "/api/example":
                    ex = _load_example()
                    if ex is None:
                        self._error(404, "EXAMPLE_MISSING", "bundled example not found")
                    else:
                        self._send_json(200, ex)
                    return
                if self._handle_borrowing_get(path, qs):
                    return
                if path == "/api/sessions":
                    self._send_json(200, {"ok": True, "sessions": store.list()})
                    return
                parts = [p for p in path.split("/") if p]
                # /api/sessions/{sid}[/history|/receipts]
                if len(parts) >= 3 and parts[0] == "api" and parts[1] == "sessions":
                    sid = parts[2]
                    try:
                        sess = store.get(sid)
                    except KeyError:
                        self._error(404, "SESSION_NOT_FOUND", f"no session {sid}")
                        return
                    if len(parts) == 3:
                        self._send_json(200, {"ok": True, "session": sess.public()})
                        return
                    sub = parts[3] if len(parts) > 3 else ""
                    if sub == "history":
                        etype = (qs.get("type") or [None])[0]
                        limit = None
                        if qs.get("limit"):
                            try:
                                limit = int(qs["limit"][0])
                            except (TypeError, ValueError):
                                self._error(400, "BAD_QUERY", "limit must be an integer")
                                return
                        self._send_json(200, {"ok": True, "session_id": sid,
                                              "events": sess.history(event_type=etype, limit=limit)})
                        return
                    if sub == "receipts":
                        self._send_json(200, {"ok": True, "session_id": sid,
                                              "receipts": sess.receipts()})
                        return
                    if sub == "plan":
                        self._send_json(200, {"ok": True, "session_id": sid,
                                              "plan": sess.plan_outcome})
                        return
                self._error(404, "NOT_FOUND", f"unknown route {self.path}")
            except Exception as exc:  # pragma: no cover - defensive
                traceback.print_exc()
                self._error(500, "INTERNAL", str(exc))

        def do_POST(self) -> None:  # noqa: N802
            try:
                parsed = urlparse(self.path)
                path = parsed.path.rstrip("/")
                try:
                    body = self._read_json()
                except ValueError as exc:
                    self._error(400, "BAD_JSON", str(exc))
                    return

                if path == "/api/validate":
                    self._handle_validate(body)
                    return
                if path == "/api/solve":
                    outcome = solve_raw(body)
                    status = 200 if outcome.ok or outcome.error_code not in VALIDATION_CODES else 400
                    self._send_json(status, outcome.to_dict())
                    return
                if path == "/api/selftest":
                    report = run_selftest()
                    self._send_json(200 if report.get("ok") else 500, report)
                    return
                if self._handle_borrowing_post(path, body):
                    return
                if path == "/api/sessions":
                    try:
                        sess = store.create(body)
                    except PuzzleError as exc:
                        self._error(400, exc.code, exc.message, exc.details)
                        return
                    self._send_json(201, {"ok": True, "session": sess.public(),
                                           "history": sess.history()})
                    return

                parts = [p for p in path.split("/") if p]
                if len(parts) >= 4 and parts[0] == "api" and parts[1] == "sessions":
                    sid, sub = parts[2], parts[3]
                    try:
                        sess = store.get(sid)
                    except KeyError:
                        self._error(404, "SESSION_NOT_FOUND", f"no session {sid}")
                        return
                    if sub == "operations":
                        self._handle_operation(sess, body)
                        return
                    if sub == "seal":
                        patch = body.get("patch") if isinstance(body.get("patch"), dict) else body
                        result = apply_seal(sess, patch, reason=body.get("reason"))
                        if getattr(sess, "borrow_gate", None) is not None:
                            borrow.persist()
                        self._send_json(200, {"ok": True, **result,
                                              "session": sess.public()})
                        return
                    if sub == "replan":
                        result = replan_session(sess)
                        if getattr(sess, "borrow_gate", None) is not None:
                            borrow.persist()
                        self._send_json(200, {"ok": result.get("ok", False), "replan": result,
                                              "session": sess.public()})
                        return
                self._error(404, "NOT_FOUND", f"unknown route {self.path}")
            except Exception as exc:  # pragma: no cover - defensive
                traceback.print_exc()
                self._error(500, "INTERNAL", f"{type(exc).__name__}: {exc}")

        def _operation_payload(self, sess: Session, receipt: Dict[str, Any]) -> Dict[str, Any]:
            return {
                "ok": True,
                "receipt": receipt,
                "session_id": sess.sid,
                "status": sess.status,
                "next_operation": (sess.active_sequence or {}).get("operations", [{}])[0].get("op")
                                   if sess.active_sequence and sess.active_sequence.get("operations")
                                   else None,
                "sequence": sess.active_sequence,
                "current_layout": receipt["state_layout"],
            }

        def _handle_operation(self, sess: Session, body: Dict[str, Any]) -> None:
            key = extract_idem_key(body, self.headers) or _query_request_key(self)
            scope = f"operations:{sess.sid}"
            # One lock covers idempotency lookup + confirmation + snapshot.
            # For managed sessions sess.lock IS borrow.lock (RLock), so the
            # install gate and the operation commit stay in the same total order.
            with borrow.lock:
                if key:
                    try:
                        replay = borrow.idem_check(scope, key, body)
                    except BorrowingError as exc:
                        self._borrow_error(exc)
                        return
                    if replay is not None:
                        self._send_json(int(replay.get("http_status", 200)),
                                        replay.get("response") or {})
                        return
                try:
                    receipt = execute_operation(sess, body)
                except OperationRejected as exc:
                    if getattr(sess, "borrow_gate", None) is not None:
                        borrow.persist()
                    self._send_json(409, {"ok": False, "error": exc.code,
                                           "message": exc.message, "details": exc.details,
                                           "session_id": sess.sid,
                                           "history_tail": sess.history(limit=5)})
                    return
                except PuzzleError as exc:
                    self._error(400, exc.code, exc.message, exc.details)
                    return
                payload = self._operation_payload(sess, receipt)
                if key:
                    borrow.idem_store(scope, key, body, 200, payload, "operation_confirmed")
                if getattr(sess, "borrow_gate", None) is not None:
                    borrow.persist()
            self._send_json(200, payload)

        # -- shared borrowing routes ----------------------------------------
        def _borrow_parts(self, path: str):
            """Normalize borrowing path aliases to canonical route parts.

            Canonical prefix ``/api/borrowing``; ``/api/loans`` and
            ``/api/borrowing/reservations`` (collection alias) are accepted.
            Returns the meaningful parts after the prefix.
            """
            parts = [p for p in path.split("/") if p]
            if len(parts) >= 2 and parts[0] == "api":
                if parts[1] == "borrowing":
                    tail = parts[2:]
                elif parts[1] == "loans":
                    tail = parts[2:]
                elif parts[1] == "reservations":
                    tail = ["orders"] + parts[2:]
                else:
                    return None
                if tail and tail[0] == "reservations":
                    tail[0] = "orders"
                return tail
            return None

        def _handle_borrowing_get(self, path: str, qs: Dict[str, list]) -> bool:
            tail = self._borrow_parts(path)
            if tail is None:
                return False
            try:
                if not tail:
                    self._send_json(200, borrow.dashboard())
                    return True
                root = tail[0]
                if root == "state":
                    self._send_json(200, borrow.dashboard())
                    return True
                if root == "clock" and len(tail) == 1:
                    self._send_json(200, borrow.get_clock())
                    return True
                if root == "pieces" and len(tail) == 1:
                    with borrow.lock:
                        self._send_json(200, {"ok": True, "clock": borrow.clock,
                                              "pieces": [borrow.piece_public(p)
                                                         for p in sorted(borrow.pieces)]})
                    return True
                if root == "halls" and len(tail) == 1:
                    with borrow.lock:
                        self._send_json(200, {"ok": True, "clock": borrow.clock,
                                              "halls": [borrow.hall_public(s)
                                                        for s in sorted(borrow.halls)]})
                    return True
                if root == "orders":
                    if len(tail) == 1:
                        hall_id = (qs.get("hall_id") or qs.get("hall") or [None])[0]
                        status = (qs.get("status") or [None])[0]
                        self._send_json(200, borrow.list_orders(hall_id=hall_id, status=status))
                        return True
                    oid = tail[1]
                    timeline = (qs.get("timeline") or [None])[0] in ("1", "true", "yes")
                    self._send_json(200, borrow.get_order(oid, timeline=timeline))
                    return True
                if root == "events" and len(tail) == 1:
                    etype = (qs.get("type") or qs.get("event") or [None])[0]
                    limit = None
                    if qs.get("limit"):
                        try:
                            limit = int(qs["limit"][0])
                        except (TypeError, ValueError):
                            self._error(400, "BAD_QUERY", "limit must be an integer")
                            return True
                    self._send_json(200, {"ok": True, "events": borrow.events(
                        event_type=etype, limit=limit)})
                    return True
                self._error(404, "NOT_FOUND", f"unknown borrowing route {self.path}")
            except BorrowingError as exc:
                self._borrow_error(exc)
            return True

        def _handle_borrowing_post(self, path: str, body: Dict[str, Any]) -> bool:
            tail = self._borrow_parts(path)
            if tail is None:
                return False
            key = extract_idem_key(body, self.headers) or _query_request_key(self)
            try:
                root = tail[0] if tail else ""
                if root == "pieces" and len(tail) == 1:
                    status, payload = borrow.register_pieces(body, key=key)
                    self._send_json(status, payload)
                    return True
                if root == "halls" and len(tail) == 1:
                    status, payload = borrow.register_hall(body, key=key)
                    self._send_json(status, payload)
                    return True
                if root == "clock" and len(tail) == 2 and tail[1] == "advance":
                    status, payload = borrow.advance_clock(body, key=key)
                    self._send_json(status, payload)
                    return True
                if root == "clock" and len(tail) == 1:
                    status, payload = borrow.advance_clock(body, key=key)
                    self._send_json(status, payload)
                    return True
                if root == "orders":
                    if len(tail) == 1:
                        status, payload = borrow.create_order(body, key=key)
                        self._send_json(status, payload)
                        return True
                    oid, action = tail[1], tail[2] if len(tail) > 2 else ""
                    if len(tail) == 3 and action == "cancel":
                        status, payload = borrow.cancel_order(oid, body, key=key)
                        self._send_json(status, payload)
                        return True
                    if len(tail) == 3 and action == "pickup":
                        status, payload = borrow.pickup_order(oid, body, key=key)
                        self._send_json(status, payload)
                        return True
                    if len(tail) == 3 and action == "return":
                        status, payload = borrow.return_order(oid, body, key=key)
                        self._send_json(status, payload)
                        return True
                self._error(404, "NOT_FOUND", f"unknown borrowing route {self.path}")
            except BorrowingError as exc:
                self._borrow_error(exc)
            return True

        # -- endpoint handlers ---------------------------------------------
        def _handle_validate(self, body: Dict[str, Any]) -> None:
            try:
                puzzle = normalize_puzzle(body)
            except PuzzleError as exc:
                self._error(400, exc.code, exc.message, exc.details)
                return
            checks = validate_finite_grid(puzzle)
            self._send_json(200, {
                "ok": True,
                "valid": True,
                "checks": checks,
                "warnings": list(puzzle.warnings),
                "normalized": _normalized_dict(puzzle),
            })

    return Handler


def _normalized_dict(puzzle: Puzzle) -> Dict[str, Any]:
    from .model import puzzle_to_public_dict
    return puzzle_to_public_dict(puzzle)


def build_server(host: str = "0.0.0.0", port: int = 8080,
                 store: Optional[SessionStore] = None,
                 borrow: Optional[BorrowingService] = None,
                 data_dir: Optional[str] = None) -> ThreadingHTTPServer:
    store = store or SessionStore()
    if borrow is None:
        borrow = BorrowingService(store, data_dir=data_dir)
    handler = make_handler(store, borrow)
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.store = store  # type: ignore[attr-defined]
    httpd.borrow = borrow  # type: ignore[attr-defined]
    return httpd


def run(host: str = "0.0.0.0", port: int = 8080) -> None:
    port = int(os.environ.get("PORT", port))
    store = SessionStore()
    borrow = BorrowingService(store)
    httpd = build_server(host, port, store=store, borrow=borrow)
    print(f"[{__service__}/{__version__}] HTTP listening on http://{host}:{port}", flush=True)
    print(f"  docs: http://127.0.0.1:{port}/api/docs", flush=True)
    print(f"  example: http://127.0.0.1:{port}/api/example", flush=True)
    print(f"  borrowing dashboard: http://127.0.0.1:{port}/api/borrowing/state "
          f"(data: {borrow.data_dir})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":  # pragma: no cover
    run()
