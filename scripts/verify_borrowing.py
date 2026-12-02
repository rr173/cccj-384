#!/usr/bin/env python3
"""Reproducible end-to-end verification for the shared mirror-borrowing feature.

Boots the real stdlib HTTP service in a background thread with an isolated
data directory (or targets --url), then walks the complete specification:

  1. register warehouse entities + onboard existing construction sessions
  2. book ordered requirements; exact lexicographic allocation, interval
     non-overlap, swap-to-free combinations, rejection leaves commitments
  3. explicit monotonic integer clock; window-gated whole-order pickup
  4. idempotent request numbers for pickup / return / construction confirm
  5. managed-session install gate (checked out + before deadline) and the
     unchanged single-cell remove / rule checks
  6. return only after every order piece left the hall layout
  7. unpicked-order expiry; overdue quarantine; FIFO whole-order priority
     with 待补; re-adjudication on return / cancel / clock
  8. concurrent install-vs-return races -> one complete total order
  9. restart: snapshot recovery of clock, orders, pieces, managed sessions,
     receipts and idempotency records; continue operating afterwards

Usage:
    python3 scripts/verify_borrowing.py                 # in-process, temp data
    python3 scripts/verify_borrowing.py --keep-data DIR  # keep/reuse data dir
    python3 scripts/verify_borrowing.py --url http://127.0.0.1:8080
    python3 scripts/verify_borrowing.py --rounds 12
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from museum_signs.api import build_server  # noqa: E402
from museum_signs.borrowing import BorrowingService  # noqa: E402
from museum_signs.session import SessionStore  # noqa: E402

TABLE = {
    "/": {"N": "E", "E": "N", "S": "W", "W": "S"},
    "\\": {"N": "W", "W": "N", "S": "E", "E": "S"},
}
HALL_PUZZLE = {
    "name": "借镜验证展厅",
    "grid": {"width": 8, "height": 8},
    "reflection_table": TABLE,
    "observers": [{"id": "O1", "cell": [0, 0], "directions": ["E"]}],
    "mirror_slots": [[r, r] for r in range(8)],
    "pieces": [{"id": "hall-own", "orientations": ["/", "\\"]}],
    "labels": [],
    "groups": [{"id": "g", "must_see": [], "forbidden": []}],
    "renovation_rules": [{"id": "dg", "must_see": [], "forbidden": []}],
}


class Client:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, payload=None, headers=None):
        data = None
        hdrs = {"Content-Type": "application/json"}
        if headers:
            hdrs.update(headers)
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                body = json.loads(raw)
            except json.JSONDecodeError:
                body = {"raw": raw}
            return exc.code, body


def section(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


class Verifier:
    def __init__(self, client: Client, prefix: str = ""):
        self.c = client
        self.prefix = prefix
        self.failures = []
        self.checks = 0

    def check(self, cond: bool, label: str, detail: str = "") -> None:
        self.checks += 1
        mark = "PASS" if cond else "FAIL"
        print(f"  [{mark}] {label}" + (f"  -- {detail}" if detail and not cond else ""))
        if not cond:
            self.failures.append(label)

    def pid(self, name: str) -> str:
        return f"{self.prefix}{name}" if self.prefix else name

    def post(self, path, payload=None, headers=None):
        return self.c.call("POST", path, payload or {}, headers)

    def get(self, path):
        return self.c.call("GET", path)

    def hall(self, name: str) -> str:
        st, body = self.post("/api/sessions", {**HALL_PUZZLE, "name": name})
        assert st == 201, (st, body)
        return body["session"]["session_id"]

    def register(self, names):
        ids = [self.pid(n) for n in names]
        st, body = self.post("/api/borrowing/pieces", {"pieces": ids})
        self.check(st == 201, f"register pieces {ids}", str(body)[:300])
        return ids

    def onboard(self, sid, names):
        ids = [self.pid(n) for n in names]
        st, body = self.post("/api/borrowing/halls", {"session_id": sid, "piece_ids": ids})
        self.check(st == 201, f"onboard hall {sid} with {ids}", str(body)[:300])
        return ids

    def order(self, hall, start, end, reqs, **extra):
        payload = {"hall_id": hall, "start": start, "end": end,
                   "requirements": [{"acceptable": [self.pid(a) for a in group]} for group in reqs]}
        payload.update(extra)
        return self.post("/api/borrowing/orders", payload)

    def get_order(self, oid):
        st, body = self.get(f"/api/borrowing/orders/{oid}")
        assert st == 200, (st, body)
        return body["order"]

    # -- the scenario -------------------------------------------------------
    def run_main_workflow(self, rounds: int) -> None:
        c = self.c

        section("1. health / docs / dashboard")
        st, h = self.get("/health")
        self.check(st == 200 and h.get("ok") and "borrowing" in h, "GET /health includes borrowing counters")
        st, docs = self.get("/api/docs")
        paths = {e["path"] for e in docs.get("endpoints", [])}
        self.check("/api/borrowing/orders" in paths and "/api/borrowing/orders/{oid}/pickup" in paths,
                   "API catalogue lists borrowing endpoints")
        st, state = self.get("/api/borrowing/state")
        self.check(st == 200 and state["clock"] == 0 and state["orders"] == [],
                   "fresh dashboard: clock=0, no orders")

        section("2. register warehouse entities and onboard existing sessions")
        K = self.register(["K1", "K2", "K3", "K4"])
        st, dup = self.post("/api/borrowing/pieces", {"pieces": [K[0]]})
        self.check(st == 409 and dup.get("error") == "DUPLICATE_PIECE", "duplicate entity registration -> 409")
        h1 = self.hall("验证展厅-甲")
        h2 = self.hall("验证展厅-乙")
        H1 = self.onboard(h1, ["K1", "K2", "K3"])
        H2 = self.onboard(h2, ["K2", "K3", "K4"])
        st, pieces = self.get("/api/borrowing/pieces")
        self.check(all(p["in_warehouse"] for p in pieces["pieces"]),
                   "at onboarding every registered entity is in the warehouse")
        st, bad = self.post("/api/borrowing/halls",
                            {"session_id": h1, "piece_ids": [self.pid("K9")]})
        self.check(st == 400 and bad.get("error") == "UNKNOWN_WAREHOUSE_PIECE",
                   "onboarding unknown piece -> 400")

        section("3. booking: ordered requirements, lex-min allocation, interval rules")
        st, o1 = self.order(h1, 0, 20, [["K1", "K2"], ["K2", "K3"]])
        self.check(st == 201 and o1["order"]["assignment"] == [H1[0], H1[1]],
                   "O1 lex-min assignment [K1,K2]", str(o1)[:300])
        O1 = o1["order"]["order_id"]
        st, o2 = self.order(h2, 0, 20, [["K2", "K3", "K4"]])
        self.check(st == 201 and o2["order"]["assignment"] == [H2[1]],
                   "O2 overlapping interval gets lex-min available K3", str(o2)[:300])
        O2 = o2["order"]["order_id"]
        st, o3 = self.order(h1, 20, 40, [["K1", "K3"]])
        self.check(st == 201 and o3["order"]["assignment"] == [H1[0]],
                   "O3 at touching boundary [20,40) reuses K1 (half-open)", str(o3)[:300])
        O3 = o3["order"]["order_id"]

        section("4. unpicked orders may swap to free a combination; rejection keeps commitments")
        st, o4 = self.order(h1, 0, 20, [["K1"]])
        self.check(st == 201 and o4["order"]["assignment"] == [H1[0]],
                   "O4 forces K1 in the overlapping cluster and is accepted")
        O4 = o4["order"]["order_id"]
        self.check(self.get_order(O1)["assignment"] == [H1[1], H1[2]],
                   "O1 swapped [K1,K2] -> [K2,K3] to make the combination",
                   str(self.get_order(O1)["assignment"]))
        self.check(self.get_order(O2)["assignment"] == [H2[2]],
                   "O2 swapped K3 -> K4", str(self.get_order(O2)["assignment"]))
        _, listing = self.get("/api/borrowing/orders")
        before = {o["order_id"]: list(o["assignment"]) for o in listing["orders"]}
        st, bad = self.order(h2, 0, 20, [["K3"]])
        self.check(st == 409 and bad.get("error") == "RESERVATION_NOT_FEASIBLE",
                   "impossible new order rejected with RESERVATION_NOT_FEASIBLE", str(bad)[:200])
        _, listing = self.get("/api/borrowing/orders")
        after = {o["order_id"]: list(o["assignment"]) for o in listing["orders"]}
        self.check(before == after, "rejected order leaves every existing commitment unchanged")

        section("5. monotonic integer clock and window-gated pickup")
        # O3 starts at 20 while the clock is still 0 -> outside its window.
        st, early = self.post(f"/api/borrowing/orders/{O3}/pickup", {})
        self.check(st == 409 and early.get("error") == "OUTSIDE_RESERVATION_WINDOW",
                   "pickup before the interval start -> 409")
        st, clk = self.post("/api/borrowing/clock/advance", {"to": 12})
        self.check(st == 200 and clk["clock"] == 12, "clock advanced to 12")
        st, roll = self.post("/api/borrowing/clock/advance", {"to": 3})
        self.check(st == 409 and roll.get("error") == "CLOCK_ROLLBACK_FORBIDDEN",
                   "clock cannot roll backwards")
        st, pk = self.post(f"/api/borrowing/orders/{O1}/pickup", {"request_id": f"{self.prefix}PK-O1"})
        self.check(st == 200 and pk["order"]["status"] == "picked_up"
                   and pk["pickup_receipt"]["pieces"] == [H1[1], H1[2]],
                   "O1 whole-order pickup locks its (swapped) pieces K2,K3", str(pk)[:300])
        st, replay = self.post(f"/api/borrowing/orders/{O1}/pickup", {"request_id": f"{self.prefix}PK-O1"})
        self.check(st == 200 and replay["pickup_receipt"]["receipt_id"] == pk["pickup_receipt"]["receipt_id"],
                   "same request number + same content replays the original pickup receipt")
        st, conflict = self.post(f"/api/borrowing/orders/{O1}/pickup",
                                {"request_id": f"{self.prefix}PK-O1", "tampered": True})
        self.check(st == 409 and conflict.get("error") == "IDEMPOTENCY_CONFLICT",
                   "same request number + different content -> IDEMPOTENCY_CONFLICT")

        section("6. managed-session install gate and unchanged construction rules")
        # O1 holds K2,K3; install them into hall h1 via the existing op entry.
        st, i1 = self.post(f"/api/sessions/{h1}/operations",
                           {"type": "install_mirror", "cell": [1, 1], "piece_id": H1[1],
                            "orientation": "/", "request_id": f"{self.prefix}OP-K2"})
        self.check(st == 200 and i1["receipt"]["op"]["kind"] == "install_mirror"
                   and i1["receipt"]["rule_check"]["ok"],
                   "install checked-out K2 into managed session (rule check passed)")
        st, i1r = self.post(f"/api/sessions/{h1}/operations",
                            {"type": "install_mirror", "cell": [1, 1], "piece_id": H1[1],
                             "orientation": "/", "request_id": f"{self.prefix}OP-K2"})
        self.check(st == 200 and i1r["receipt"]["receipt_id"] == i1["receipt"]["receipt_id"],
                   "construction confirmation idempotent replay returns the same receipt")
        # Reuse the K2 operation request number but with different content.
        st, ic = self.post(f"/api/sessions/{h1}/operations",
                           {"type": "install_mirror", "cell": [2, 2], "piece_id": H1[2],
                            "orientation": "/", "request_id": f"{self.prefix}OP-K2"})
        self.check(st == 409 and ic.get("error") == "IDEMPOTENCY_CONFLICT",
                   "operation request number reused with different content -> rejected")
        st, i2 = self.post(f"/api/sessions/{h1}/operations",
                           {"type": "install_mirror", "cell": [2, 2], "piece_id": H1[2],
                            "orientation": "\\"})
        self.check(st == 200 and i2["receipt"]["rule_check"]["ok"], "install checked-out K3")
        # K1 is declared for h1 but belongs to unpicked O4 -> gate denies.
        st, gated = self.post(f"/api/sessions/{h1}/operations",
                              {"type": "install_mirror", "cell": [3, 3], "piece_id": H1[0],
                               "orientation": "/"})
        self.check(st == 409 and gated.get("error") == "BORROW_NOT_CHECKED_OUT",
                   "install of a declared-but-not-checked-out piece -> BORROW_NOT_CHECKED_OUT")

        section("7. return gate: all pieces must leave the hall first")
        st, rb = self.post(f"/api/borrowing/orders/{O1}/return", {})
        self.check(st == 409 and rb.get("error") == "PIECE_STILL_IN_HALL",
                   "return while K2,K3 installed -> PIECE_STILL_IN_HALL", str(rb.get("details"))[:200])
        st, rm1 = self.post(f"/api/sessions/{h1}/operations",
                            {"type": "remove_mirror", "cell": [1, 1], "piece_id": H1[1]})
        self.check(st == 200 and rm1["receipt"]["rule_check"]["ok"], "remove K2 via original rule-confirmed op")
        st, rm2 = self.post(f"/api/sessions/{h1}/operations",
                            {"type": "remove_mirror", "cell": [2, 2], "piece_id": H1[2]})
        self.check(st == 200 and rm2["receipt"]["rule_check"]["ok"], "remove K3 via original rule-confirmed op")
        st, ret = self.post(f"/api/borrowing/orders/{O1}/return", {"request_id": f"{self.prefix}RET-O1"})
        self.check(st == 200 and ret["order"]["status"] == "returned",
                   "warehouse confirms O1 return after all pieces absent")
        st, retr = self.post(f"/api/borrowing/orders/{O1}/return", {"request_id": f"{self.prefix}RET-O1"})
        self.check(st == 200 and retr["return_receipt"]["receipt_id"] == ret["return_receipt"]["receipt_id"],
                   "return idempotent replay")
        st, pieces = self.get("/api/borrowing/pieces")
        loc = {p["id"]: p["in_warehouse"] for p in pieces["pieces"]}
        self.check(all(loc[k] for k in (H1[1], H1[2])), "returned K2,K3 are back in the warehouse")

        section("8. expiry, overdue quarantine and FIFO whole-order priority (待补)")
        A = self.register(["A", "B", "C"])
        h3 = self.hall("验证展厅-丙")
        HA = self.onboard(h3, ["A", "B", "C"])
        # Clock is 12 here; schedule the expiry case just ahead of it.
        st, e1 = self.order(h3, 12, 18, [["A"]])
        E1 = e1["order"]["order_id"]
        st, adv = self.post("/api/borrowing/clock/advance", {"to": 18})
        self.check(adv["adjudication"]["expired_orders"] == [E1],
                   "unpicked order E1 expires at its deadline", str(adv["adjudication"].get("expired_orders")))
        st, pkexp = self.post(f"/api/borrowing/orders/{E1}/pickup", {})
        self.check(st == 409 and pkexp.get("error") == "ORDER_EXPIRED", "expired order cannot be picked")

        # FIFO scarcity scenario on a later timeline (clock now 18).
        _, ob = self.order(h3, 18, 118, [["A"]])
        Ob = ob["order"]["order_id"]
        _, oc = self.order(h3, 118, 218, [["A"]])
        Oc = oc["order"]["order_id"]
        _, od = self.order(h3, 118, 218, [["A", "B"]])
        Od = od["order"]["order_id"]
        self.check(self.get_order(Oc)["assignment"] == [HA[0]]
                   and self.get_order(Od)["assignment"] == [HA[1]],
                   "canonical disjoint-boundary allocation Oc=A, Od=B")
        st, pkob = self.post(f"/api/borrowing/orders/{Ob}/pickup", {})
        self.check(st == 200, "Ob picked at clock 18 inside [18,118)", str(pkob)[:200])
        st, insta = self.post(f"/api/sessions/{h3}/operations",
                              {"type": "install_mirror", "cell": [1, 1], "piece_id": HA[0], "orientation": "/"})
        self.check(st == 200, "A installed in hall 丙 via the gated single-cell op", str(insta)[:200])
        st, adv = self.post("/api/borrowing/clock/advance", {"to": 118})
        summ = adv["adjudication"]
        self.check(summ["overdue_orders"] == [Ob] and summ["wait_supplement_orders"] == [Oc],
                   "Ob overdue quarantines A; earlier-only-A Oc -> 待补; Od keeps B",
                   json.dumps(summ, ensure_ascii=False)[:300])
        self.check(self.get_order(Oc)["status"] == "wait_supplement", "Oc marked 待补 with no assignment")
        st, newb = self.order(h3, 118, 218, [["C"]])
        self.check(st == 409 and newb.get("error") == "RESERVATION_NOT_FEASIBLE",
                   "no new order while all valid unpicked cannot be fully equipped")
        st, blk = self.post(f"/api/borrowing/orders/{Ob}/return", {})
        self.check(st == 409 and blk.get("error") == "PIECE_STILL_IN_HALL",
                   "overdue return still requires A removed from the hall")
        st, rma = self.post(f"/api/sessions/{h3}/operations",
                            {"type": "remove_mirror", "cell": [1, 1], "piece_id": HA[0]})
        self.check(st == 200, "A removed via the original rule-confirmed op", str(rma)[:200])
        st, retob = self.post(f"/api/borrowing/orders/{Ob}/return", {})
        self.check(st == 200 and retob["adjudication"]["wait_supplement_orders"] == []
                   and self.get_order(Oc)["status"] == "booked"
                   and self.get_order(Oc)["assignment"] == [HA[0]],
                   "return lifts quarantine; re-adjudication restores Oc=A (FIFO保全)")

        section("9. cancel triggers re-adjudication")
        # Starts exactly at the [118,218) boundary -> half-open intervals may
        # share entity B without overlap.
        st, cn = self.order(h3, 218, 318, [["B"]])
        self.check(st == 201, "boundary order Cn [218,318) accepted", json.dumps(cn, ensure_ascii=False)[:200])
        Cn = cn["order"]["order_id"]
        st, cancel = self.post(f"/api/borrowing/orders/{Cn}/cancel", {"reason": "测试取消"})
        self.check(st == 200 and cancel["order"]["status"] == "cancelled", "unpicked order cancelled")
        st, cancel2 = self.post(f"/api/borrowing/orders/{Cn}/cancel", {})
        self.check(st == 409 and cancel2.get("error") == "ORDER_NOT_CANCELLABLE",
                   "cancelling twice is rejected")

        section(f"10. concurrency: {rounds} install-vs-return races")
        race_ids = self.register([f"RC{r}" for r in range(rounds)])
        hr = self.hall("验证展厅-竞争")
        self.onboard(hr, [f"RC{r}" for r in range(rounds)])
        mix = {"install_first": 0, "return_first": 0}
        for r in range(rounds):
            pid = race_ids[r]
            _, ro = self.order(hr, 0, 1000, [[f"RC{r}"]])
            rid = ro["order"]["order_id"]
            self.post(f"/api/borrowing/orders/{rid}/pickup", {"request_id": f"{self.prefix}PK-R{r}"})
            barrier = threading.Barrier(2)
            results = {}

            def install():
                barrier.wait()
                results["install"] = self.post(
                    f"/api/sessions/{hr}/operations",
                    {"type": "install_mirror", "cell": [r, r], "piece_id": pid,
                     "orientation": "/", "request_id": f"{self.prefix}OP-R{r}"})

            def ret():
                barrier.wait()
                results["return"] = self.post(
                    f"/api/borrowing/orders/{rid}/return",
                    {"request_id": f"{self.prefix}RET-R{r}"})

            t1 = threading.Thread(target=install)
            t2 = threading.Thread(target=ret)
            t1.start(); t2.start(); t1.join(30); t2.join(30)
            ist, ib = results["install"]
            rst, rb = results["return"]
            iok = ist == 200 and ib.get("ok")
            rok = rst == 200 and rb.get("ok")
            self.check(iok != rok, f"round {r}: exactly one of install/return wins "
                                   f"(install={ist},{ib.get('error','ok')}; return={rst},{rb.get('error','ok')})")
            if iok:
                mix["install_first"] += 1
                self.check(rst == 409 and rb.get("error") == "PIECE_STILL_IN_HALL",
                           f"round {r}: install-first total order -> return sees piece present")
            else:
                mix["return_first"] += 1
                self.check(ist == 409 and ib.get("error") in
                           ("BORROW_NOT_CHECKED_OUT", "BORROW_DEADLINE_PASSED"),
                           f"round {r}: return-first total order -> install gated")
        print(f"  race ordering mix: {mix}")
        st, state = self.get("/api/borrowing/state")
        holders = [p["holder_order_id"] for p in state["pieces"] if p["holder_order_id"]]
        self.check(len(holders) == len(set(holders)), "no entity is held by two orders")

        return h1, H1, O1


def start_inprocess(data_dir: str):
    store = SessionStore()
    borrow = BorrowingService(store, data_dir=data_dir)
    httpd = build_server("127.0.0.1", 0, store=store, borrow=borrow)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    time.sleep(0.15)
    return httpd, thread, Client(f"http://127.0.0.1:{port}"), borrow


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=None, help="target an already running service")
    ap.add_argument("--data-dir", default=None, help="persistent data dir (default: fresh temp)")
    ap.add_argument("--keep-data", action="store_true", help="do not delete the temp data dir")
    ap.add_argument("--rounds", type=int, default=8)
    args = ap.parse_args()

    if args.url:
        print(f"Targeting existing service {args.url} (no restart check in --url mode)")
        v = Verifier(Client(args.url), prefix=f"V{os.urandom(3).hex()}-")
        v.run_main_workflow(args.rounds)
        _print_summary(v)
        return 1 if v.failures else 0

    data_dir = args.data_dir or tempfile.mkdtemp(prefix="borrow-verify-")
    os.makedirs(data_dir, exist_ok=True)
    print(f"Using isolated data directory: {data_dir}")
    httpd, thread, client, borrow = start_inprocess(data_dir)
    v = Verifier(client)
    try:
        h1, H1, O1 = v.run_main_workflow(args.rounds)

        section("11. restart recovery: snapshot reload + continued operation")
        # Gracefully stop the first process-equivalent server.
        httpd.shutdown(); httpd.server_close(); thread.join(timeout=5)
        # A brand-new store + service over the SAME data directory is exactly
        # what a process restart performs (see BorrowingService._load).
        store2 = SessionStore()
        borrow2 = BorrowingService(store2, data_dir=data_dir)
        httpd2 = build_server("127.0.0.1", 0, store=store2, borrow=borrow2)
        port2 = httpd2.server_address[1]
        thread2 = threading.Thread(target=httpd2.serve_forever, daemon=True)
        thread2.start()
        time.sleep(0.15)
        c2 = Client(f"http://127.0.0.1:{port2}")
        try:
            st, state = c2.call("GET", "/api/borrowing/state")
            restored_clock = state["clock"]
            v.check(st == 200 and restored_clock >= 118,
                    f"restored clock {restored_clock} and dashboard", str(state)[:200])
            v.check(any(o["order_id"] == O1 and o["status"] == "returned"
                        for o in state["orders"]), "restored O1 terminal status")
            st, sess = c2.call("GET", f"/api/sessions/{h1}")
            v.check(st == 200 and sess["session"]["confirmed_operation_count"] >= 4,
                    "managed hall session confirmed placeholders/receipts restored",
                    str(sess)[:200])
            st, recs = c2.call("GET", f"/api/sessions/{h1}/receipts")
            v.check(st == 200 and len(recs["receipts"]) >= 4,
                    f"construction receipts queryable after restart ({len(recs.get('receipts', []))})")
            # Continue: advance the restored monotonic clock.
            st, clk = c2.call("POST", "/api/borrowing/clock/advance", {"advance": 1})
            v.check(st == 200 and clk["clock"] == restored_clock + 1,
                    f"clock advances after restart ({restored_clock} -> {clk.get('clock')})")
            st, pieces = c2.call("GET", "/api/borrowing/pieces")
            expected_pieces = 4 + 3 + args.rounds  # K1..K4, A/B/C, RC*
            v.check(st == 200 and len(pieces["pieces"]) == expected_pieces,
                    f"registered entities restored ({len(pieces.get('pieces', []))}/{expected_pieces})")
            # Idempotency record for O1 pickup survived (replay original).
            st, replay = c2.call("POST", f"/api/borrowing/orders/{O1}/pickup",
                                 {"request_id": "PK-O1"})
            # In in-process mode the workflow used the bare key "PK-O1".
            v.check(st == 200 and replay.get("pickup_receipt", {}).get("receipt_id") == f"BPR-{O1}",
                    "idempotency records survive restart and replay the original receipt",
                    str(replay)[:200])
        finally:
            httpd2.shutdown(); httpd2.server_close(); thread2.join(timeout=5)
    finally:
        if not args.data_dir and not args.keep_data:
            shutil.rmtree(data_dir, ignore_errors=True)
            print(f"Cleaned temp data directory {data_dir}")
        else:
            print(f"Data retained at {data_dir}")

    _print_summary(v)
    return 1 if v.failures else 0


def _print_summary(v: Verifier) -> None:
    section("SUMMARY")
    print(f"  checks run: {v.checks}")
    if v.failures:
        print(f"  VERIFY FAILED: {len(v.failures)} check(s):")
        for f in v.failures:
            print(f"    - {f}")
    else:
        print("  ALL BORROWING VERIFICATION CHECKS PASSED")


if __name__ == "__main__":
    raise SystemExit(main())
