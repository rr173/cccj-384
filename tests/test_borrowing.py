"""Shared warehouse mirror borrowing tests.

Two layers:

* pure allocation/solver semantics (lexicographic canonical assignment,
  interval non-overlap, FIFO whole-order preservation + 待补);
* real HTTP end-to-end tests on an ephemeral port with an isolated temp data
  directory: registration/onboarding, booking acceptance/rejection with
  reassignment, clock, pickup/install-gate/remove/return, expiry, cancel,
  idempotency, install-vs-return race linearizability, and restart recovery.

Run:  python3 -m unittest tests.test_borrowing -v
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from museum_signs.api import build_server
from museum_signs.borrowing import (
    BOOKED, CANCELLED, EXPIRED, OVERDUE, PICKED_UP, RETURNED, WAIT_SUPPLEMENT,
    BorrowingService, canonical_allocation,
)
from museum_signs.session import SessionStore

TABLE = {
    "/": {"N": "E", "E": "N", "S": "W", "W": "S"},
    "\\": {"N": "W", "W": "N", "S": "E", "E": "S"},
}

# Minimal hall puzzle: one observer, two mirror slots, empty rule sets so the
# single-cell rule check never blocks a lawful borrowed install.
HALL_PUZZLE = {
    "name": "借镜展厅-测试厅",
    "grid": {"width": 8, "height": 8},
    "reflection_table": TABLE,
    "observers": [{"id": "O1", "cell": [0, 0], "directions": ["E"]}],
    "mirror_slots": [[r, r] for r in range(8)],
    "pieces": [{"id": "hall-own", "orientations": ["/", "\\"]}],
    "labels": [],
    "groups": [{"id": "g", "must_see": [], "forbidden": []}],
    "renovation_rules": [{"id": "dg", "must_see": [], "forbidden": []}],
}


def request(method: str, url: str, payload=None, headers=None, expect_status=None):
    data = None
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, (json.loads(body) if body else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = {"raw": raw}
        if expect_status is not None:
            assert exc.code == expect_status, f"expected {expect_status}, got {exc.code}: {raw[:600]}"
        return exc.code, parsed


def order_dict(oid, seq, start, end, acceptable_per_req):
    return {"order_id": oid, "seq": seq, "start": start, "end": end,
            "requirements": [{"index": i, "acceptable": list(a)}
                             for i, a in enumerate(acceptable_per_req)]}


class AllocationSolverTests(unittest.TestCase):
    def test_lex_min_full_assignment_with_interval_conflict(self):
        # O1 (acceptance first) has two ordered requirements; O2 overlaps it
        # and can only take A.  A is forced to O2, so O1 gets B then C;
        # flattened lex sequence is [B, C, A].
        orders = [
            order_dict("O1", 1, 0, 10, [["A", "B"], ["B", "C"]]),
            order_dict("O2", 2, 0, 10, [["A"]]),
        ]
        assigns, exact = canonical_allocation(orders)
        self.assertTrue(exact)
        self.assertEqual(assigns, [("B", "C"), ("A",)])

    def test_same_piece_reused_at_touching_interval_boundary(self):
        orders = [
            order_dict("O1", 1, 0, 10, [["A"]]),
            order_dict("O2", 2, 10, 20, [["A", "B"]]),
        ]
        assigns, _ = canonical_allocation(orders)
        # Half-open [0,10) and [10,20) do not overlap -> lex picks A for O2.
        self.assertEqual(assigns, [("A",), ("A",)])

    def test_overlap_forces_distinct_entity(self):
        orders = [
            order_dict("O1", 1, 0, 10, [["A", "B"]]),
            order_dict("O2", 2, 0, 10, [["A", "B"]]),
        ]
        assigns, _ = canonical_allocation(orders)
        flat = [p for combo in assigns for p in combo]
        self.assertEqual(len(set(flat)), 2)
        self.assertEqual(assigns, [("A",), ("B",)])  # lex-min flattened

    def test_fifo_preservation_under_quarantine(self):
        # A quarantined (overdue).  Earlier Oc can only use A -> 待补;
        # later Od can use B -> preserved.  FIFO mask prefers preserving the
        # earliest order wherever physically possible; here Oc has no option.
        orders = [
            order_dict("Ob", 1, 0, 100, [["A"]]),   # already picked/overdue caller excludes it
            order_dict("Oc", 2, 100, 200, [["A"]]),
            order_dict("Od", 3, 100, 200, [["A", "B"]]),
        ]
        assigns, exact = canonical_allocation(orders[1:], forbidden=frozenset({"A"}))
        self.assertTrue(exact)
        self.assertEqual(assigns, [None, ("B",)])

    def test_fifo_priority_preserves_earlier_when_scarce(self):
        # One piece A, two overlapping orders both accept only A/B with A...
        # Construct true scarcity: only A available (B forbidden too).
        orders = [
            order_dict("O1", 1, 0, 10, [["A", "B"]]),
            order_dict("O2", 2, 0, 10, [["A"]]),
        ]
        assigns, _ = canonical_allocation(orders, forbidden=frozenset({"B"}))
        # O2 only A; FIFO optimizer maximizes preservation vector: both can
        # be preserved? O1 then needs... O1 req accepts A/B; B forbidden, A
        # taken by O2 overlapping -> O1 cannot -> mask (0,1)?  Comparator
        # maximizes p0 first: is there an outcome with O1 preserved? O1=A,
        # O2 has no option (A used, B forbidden) -> p=(1,0).  That beats
        # (0,1) because the FIRST bit dominates -> O1 preserved, O2 待补.
        self.assertEqual(assigns, [("A",), None])

    def test_intra_order_requirements_use_distinct_entities(self):
        orders = [order_dict("O1", 1, 0, 10, [["A", "B"], ["A", "B"]])]
        assigns, _ = canonical_allocation(orders)
        self.assertEqual(len(set(assigns[0])), 2)
        self.assertEqual(assigns[0], ("A", "B"))


class BorrowingHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="borrow-test-")
        self.store = SessionStore()
        self.borrow = BorrowingService(self.store, data_dir=self.tmp)
        self.server = build_server("127.0.0.1", 0, store=self.store, borrow=self.borrow)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers ------------------------------------------------------------
    def call(self, method, path, payload=None, headers=None, expect=None):
        return request(method, f"{self.base}{path}", payload, headers, expect)

    def make_hall(self, name="测试厅"):
        puzzle = dict(HALL_PUZZLE)
        puzzle["name"] = name
        st, body = self.call("POST", "/api/sessions", puzzle, expect=201)
        self.assertEqual(st, 201, body)
        return body["session"]["session_id"]

    def register(self, ids):
        st, body = self.call("POST", "/api/borrowing/pieces", {"pieces": ids}, expect=201)
        self.assertEqual(st, 201, body)
        return body

    def onboard(self, sid, ids):
        st, body = self.call("POST", "/api/borrowing/halls",
                             {"session_id": sid, "piece_ids": ids}, expect=201)
        self.assertEqual(st, 201, body)
        return body

    def create_order(self, hall, start, end, reqs, **extra):
        payload = {"hall_id": hall, "start": start, "end": end,
                   "requirements": [{"acceptable": a} for a in reqs]}
        payload.update(extra)
        return self.call("POST", "/api/borrowing/orders", payload)

    def order(self, oid):
        st, body = self.call("GET", f"/api/borrowing/orders/{oid}")
        self.assertEqual(st, 200, body)
        return body["order"]

    def op(self, sid, payload, headers=None, expect=None):
        return self.call("POST", f"/api/sessions/{sid}/operations", payload,
                         headers=headers, expect=expect)

    # -- registration / docs ------------------------------------------------
    def test_01_health_docs_and_registration_validation(self):
        st, h = self.call("GET", "/health")
        self.assertEqual(st, 200)
        self.assertIn("borrowing", h)
        st, docs = self.call("GET", "/api/docs")
        self.assertEqual(st, 200)
        self.assertTrue(any(e["path"] == "/api/borrowing/orders" for e in docs["endpoints"]))

        st, state = self.call("GET", "/api/borrowing/state")
        self.assertEqual(st, 200)
        self.assertEqual(state["clock"], 0)
        self.assertEqual(state["pieces"], [])

        self.register(["K1", "K2"])
        st, dup = self.call("POST", "/api/borrowing/pieces", {"pieces": ["K1"]}, expect=409)
        self.assertEqual(dup["error"], "DUPLICATE_PIECE")

        sid = self.make_hall()
        st, bad = self.call("POST", "/api/borrowing/halls",
                            {"session_id": sid, "piece_ids": ["NOPE"]}, expect=400)
        self.assertEqual(bad["error"], "UNKNOWN_WAREHOUSE_PIECE")
        self.onboard(sid, ["K1", "K2"])
        st, dup_hall = self.call("POST", "/api/borrowing/halls",
                                 {"session_id": sid, "piece_ids": ["K1"]}, expect=409)
        self.assertEqual(dup_hall["error"], "HALL_ALREADY_MANAGED")

        st, halls = self.call("GET", "/api/borrowing/halls")
        self.assertEqual(st, 200)
        self.assertEqual(halls["halls"][0]["allowed_pieces"], ["K1", "K2"])
        st, pieces = self.call("GET", "/api/borrowing/pieces")
        self.assertTrue(all(p["in_warehouse"] for p in pieces["pieces"]))

        # Unknown session cannot be onboarded.
        st, missing = self.call("POST", "/api/borrowing/halls",
                                {"session_id": "S-NOPE", "piece_ids": ["K1"]}, expect=404)
        self.assertEqual(missing["error"], "SESSION_NOT_FOUND")

    # -- booking canonical allocation + rejection leaves commitments -------
    def test_02_booking_lex_allocation_swaps_and_rejection_unchanged(self):
        self.register(["K1", "K2", "K3", "K4"])
        h1 = self.make_hall("甲厅")
        h2 = self.make_hall("乙厅")
        self.onboard(h1, ["K1", "K2", "K3"])
        self.onboard(h2, ["K2", "K3", "K4"])

        st, o1 = self.create_order(h1, 0, 10, [["K1", "K2"], ["K2", "K3"]])
        self.assertEqual(st, 201, o1)
        o1id = o1["order"]["order_id"]
        self.assertEqual(o1["order"]["assignment"], ["K1", "K2"])
        self.assertEqual(o1["allocation"]["canonical_sequence"], ["K1", "K2"])

        st, o2 = self.create_order(h2, 0, 10, [["K2", "K3", "K4"]])
        self.assertEqual(st, 201, o2)
        self.assertEqual(o2["order"]["assignment"], ["K3"])

        st, o3 = self.create_order(h1, 10, 20, [["K1", "K3"]])
        self.assertEqual(st, 201, o3)
        self.assertEqual(o3["order"]["assignment"], ["K1"])  # boundary reuse

        # New order forcing K1 in the overlapping cluster swaps the unpicked
        # orders to make a complete combination (allowed for unpicked orders).
        st, o4 = self.create_order(h1, 0, 10, [["K1"]])
        self.assertEqual(st, 201, o4)
        self.assertEqual(o4["order"]["assignment"], ["K1"])
        self.assertEqual(self.order(o1id)["assignment"], ["K2", "K3"])
        self.assertEqual(self.order(o2["order"]["order_id"])["assignment"], ["K4"])
        self.assertTrue(any(r["order_id"] == o1id for r in o4["reassigned"]))

        # A genuinely impossible new order (no declared piece can fit) is
        # rejected and every existing commitment stays exactly as-is.
        _, listing_before = self.call("GET", "/api/borrowing/orders")
        before = {o["order_id"]: o["assignment"] for o in listing_before["orders"]}
        st, bad = self.create_order(h2, 0, 10, [["K3"]])  # K3? h2 allows K3;
        # cluster [0,10) currently: O1 K2,K3 (h1), O2 K4 (h2), O4 K1 (h1).
        # K3 is held by O1 overlapping; h2 order only accepts K3 -> impossible
        # unless O1 swaps, but O1's sets [{K1,K2},{K2,K3}] after O4 forced K1:
        # O1 must be [K2,K3] (K1 taken by O4). So K3 cannot move.
        self.assertEqual(st, 409)
        self.assertEqual(bad["error"], "RESERVATION_NOT_FEASIBLE")
        _, listing_after = self.call("GET", "/api/borrowing/orders")
        after = {o["order_id"]: o["assignment"] for o in listing_after["orders"]}
        self.assertEqual(before, after)

    # -- full pickup / install gate / remove / return ---------------------
    def test_03_pickup_window_install_gate_remove_return_flow(self):
        self.register(["P1", "P2", "P3"])
        sid = self.make_hall()
        self.onboard(sid, ["P1", "P2", "P3"])

        st, created = self.create_order(sid, 10, 20, [["P1", "P2"], ["P2", "P3"]])
        self.assertEqual(st, 201, created)
        oid = created["order"]["order_id"]
        # Canonical lex: P1 then P2.
        self.assertEqual(created["order"]["assignment"], ["P1", "P2"])

        # Before the window: pickup rejected.
        st, early = self.call("POST", f"/api/borrowing/orders/{oid}/pickup", {})
        self.assertEqual(st, 409)
        self.assertEqual(early["error"], "OUTSIDE_RESERVATION_WINDOW")

        st, clk = self.call("POST", "/api/borrowing/clock/advance", {"to": 12})
        self.assertEqual(st, 200, clk)
        self.assertEqual(clk["clock"], 12)

        # Pickup with a request number -> receipt.
        st, pk = self.call("POST", f"/api/borrowing/orders/{oid}/pickup",
                           {"request_id": "PK-001"})
        self.assertEqual(st, 200, pk)
        self.assertEqual(pk["pickup_receipt"]["receipt_id"], f"BPR-{oid}")
        self.assertEqual(pk["order"]["status"], PICKED_UP)

        # Idempotent replay returns the original receipt.
        st, replay = self.call("POST", f"/api/borrowing/orders/{oid}/pickup",
                               {"request_id": "PK-001"})
        self.assertEqual(st, 200)
        self.assertEqual(replay["pickup_receipt"]["receipt_id"], pk["pickup_receipt"]["receipt_id"])
        # Same request number, different content -> rejected.
        st, conflict = self.call("POST", f"/api/borrowing/orders/{oid}/pickup",
                                 {"request_id": "PK-001", "note": "different"})
        self.assertEqual(st, 409)
        self.assertEqual(conflict["error"], "IDEMPOTENCY_CONFLICT")

        # Install P1 at (1,1) through the unchanged single-cell entry; the
        # borrowing gate allows it because the hall picked P1 before deadline.
        st, res = self.op(sid, {"type": "install_mirror", "cell": [1, 1],
                                "piece_id": "P1", "orientation": "/",
                                "request_id": "OP-INSTALL-P1"})
        self.assertEqual(st, 200, res)
        self.assertEqual(res["receipt"]["op"]["kind"], "install_mirror")
        self.assertTrue(res["receipt"]["rule_check"]["ok"])

        # Replay the construction confirmation with the same request number.
        st, res2 = self.op(sid, {"type": "install_mirror", "cell": [1, 1],
                                 "piece_id": "P1", "orientation": "/",
                                 "request_id": "OP-INSTALL-P1"})
        self.assertEqual(st, 200)
        self.assertEqual(res2["receipt"]["receipt_id"], res["receipt"]["receipt_id"])
        self.assertEqual(res2["receipt"]["seq"], res["receipt"]["seq"])
        # Reuse the operation request number with different content.
        st, op_conflict = self.op(sid, {"type": "install_mirror", "cell": [2, 2],
                                        "piece_id": "P2", "orientation": "/",
                                        "request_id": "OP-INSTALL-P1"}, expect=409)
        self.assertEqual(op_conflict["error"], "IDEMPOTENCY_CONFLICT")

        # Install P2 at (2,2).
        st, res_p2 = self.op(sid, {"type": "install_mirror", "cell": [2, 2],
                                   "piece_id": "P2", "orientation": "\\"})
        self.assertEqual(st, 200, res_p2)

        # P3 is declared for the hall but NOT part of this picked order ->
        # install must be gated even though the catalog lacks the id.
        st, gated = self.op(sid, {"type": "install_mirror", "cell": [3, 3],
                                  "piece_id": "P3", "orientation": "/"}, expect=409)
        self.assertEqual(gated["error"], "BORROW_NOT_CHECKED_OUT")

        # Return before all pieces leave the hall -> blocked.
        st, ret_block = self.call("POST", f"/api/borrowing/orders/{oid}/return", {})
        self.assertEqual(st, 409)
        self.assertEqual(ret_block["error"], "PIECE_STILL_IN_HALL")
        self.assertEqual({p["piece_id"] for p in ret_block["details"]["present"]},
                         {"P1", "P2"})

        # Remove both via the original single-cell construction rules.
        st, rm1 = self.op(sid, {"type": "remove_mirror", "cell": [1, 1], "piece_id": "P1"})
        self.assertEqual(st, 200, rm1)
        self.assertTrue(rm1["receipt"]["rule_check"]["ok"])
        st, rm2 = self.op(sid, {"type": "remove_mirror", "cell": [2, 2], "piece_id": "P2"})
        self.assertEqual(st, 200, rm2)

        # Now the warehouse confirms return.
        st, ret = self.call("POST", f"/api/borrowing/orders/{oid}/return",
                            {"request_id": "RET-001"})
        self.assertEqual(st, 200, ret)
        self.assertEqual(ret["return_receipt"]["receipt_id"], f"BRR-{oid}")
        self.assertEqual(ret["order"]["status"], RETURNED)

        # Return idempotent replay.
        st, ret2 = self.call("POST", f"/api/borrowing/orders/{oid}/return",
                             {"request_id": "RET-001"})
        self.assertEqual(st, 200)
        self.assertEqual(ret2["return_receipt"]["receipt_id"], ret["return_receipt"]["receipt_id"])

        # Pieces are back in the warehouse.
        st, pieces = self.call("GET", "/api/borrowing/pieces")
        by_id = {p["id"]: p for p in pieces["pieces"]}
        self.assertTrue(by_id["P1"]["in_warehouse"])
        self.assertTrue(by_id["P2"]["in_warehouse"])
        self.assertIsNone(by_id["P1"]["holder_order_id"])

        # Session receipts remain queryable (two installs + two removes).
        st, recs = self.call("GET", f"/api/sessions/{sid}/receipts")
        self.assertEqual(st, 200)
        self.assertEqual(len(recs["receipts"]), 4)

    # -- overdue quarantine + FIFO 待补 + recovery ------------------------
    def test_04_overdue_fifo_supplement_and_recovery(self):
        self.register(["A", "B", "C"])
        sid = self.make_hall("FIFO厅")
        self.onboard(sid, ["A", "B", "C"])

        _, ob = self.create_order(sid, 0, 100, [["A"]])
        Ob = ob["order"]["order_id"]
        _, oc = self.create_order(sid, 100, 200, [["A"]])
        Oc = oc["order"]["order_id"]
        _, od = self.create_order(sid, 100, 200, [["A", "B"]])
        Od = od["order"]["order_id"]
        self.assertEqual(self.order(Ob)["assignment"], ["A"])
        self.assertEqual(self.order(Oc)["assignment"], ["A"])
        self.assertEqual(self.order(Od)["assignment"], ["B"])

        # Pick Ob (holds A) at clock 0 and install A in the hall.
        st, pk = self.call("POST", f"/api/borrowing/orders/{Ob}/pickup", {})
        self.assertEqual(st, 200, pk)
        st, inst = self.op(sid, {"type": "install_mirror", "cell": [1, 1],
                                 "piece_id": "A", "orientation": "/"})
        self.assertEqual(st, 200, inst)

        # Advance exactly to the deadline: Ob becomes overdue and A is
        # quarantined.  Oc (only accepts A) becomes 待补; Od keeps B.
        st, adv = self.call("POST", "/api/borrowing/clock/advance", {"to": 100})
        self.assertEqual(st, 200, adv)
        summ = adv["adjudication"]
        self.assertEqual(summ["overdue_orders"], [Ob])
        self.assertEqual(summ["wait_supplement_orders"], [Oc])
        self.assertEqual(self.order(Ob)["status"], OVERDUE)
        self.assertEqual(self.order(Oc)["status"], WAIT_SUPPLEMENT)
        self.assertEqual(self.order(Oc)["assignment"], [None])
        self.assertEqual(self.order(Od)["status"], BOOKED)
        self.assertEqual(self.order(Od)["assignment"], ["B"])

        # While a 待补 order exists, a brand-new order cannot be accepted
        # because not ALL still-valid unpicked orders can be fully equipped.
        st, bad = self.create_order(sid, 100, 200, [["C"]])
        self.assertEqual(st, 409)
        self.assertEqual(bad["error"], "RESERVATION_NOT_FEASIBLE")

        # An overdue order cannot be returned while A is still installed.
        st, block = self.call("POST", f"/api/borrowing/orders/{Ob}/return", {})
        self.assertEqual(st, 409)
        self.assertEqual(block["error"], "PIECE_STILL_IN_HALL")

        # Remove A (original rules), then confirm the overdue return:
        # quarantine lifts and re-adjudication fully restores Oc=A, Od=B.
        st, rm = self.op(sid, {"type": "remove_mirror", "cell": [1, 1], "piece_id": "A"})
        self.assertEqual(st, 200, rm)
        st, ret = self.call("POST", f"/api/borrowing/orders/{Ob}/return", {})
        self.assertEqual(st, 200, ret)
        self.assertEqual(ret["order"]["status"], RETURNED)
        self.assertEqual(ret["adjudication"]["wait_supplement_orders"], [])
        oc_now = self.order(Oc)
        self.assertEqual(oc_now["status"], BOOKED)
        self.assertEqual(oc_now["assignment"], ["A"])
        self.assertEqual(self.order(Od)["assignment"], ["B"])

        # Clock cannot go backwards.
        st, roll = self.call("POST", "/api/borrowing/clock/advance", {"to": 99}, expect=409)
        self.assertEqual(roll["error"], "CLOCK_ROLLBACK_FORBIDDEN")
        # Delta advance works.
        st, d = self.call("POST", "/api/borrowing/clock/advance", {"advance": 5})
        self.assertEqual(st, 200)
        self.assertEqual(d["clock"], 105)

    # -- expiry of unpicked orders -----------------------------------------
    def test_05_unpicked_order_expires_and_releases_commitment(self):
        self.register(["E1", "E2"])
        sid = self.make_hall("过期厅")
        self.onboard(sid, ["E1", "E2"])
        _, o = self.create_order(sid, 0, 5, [["E1"]])
        oid = o["order"]["order_id"]
        self.assertEqual(self.order(oid)["status"], BOOKED)

        st, adv = self.call("POST", "/api/borrowing/clock/advance", {"to": 5})
        self.assertEqual(st, 200)
        self.assertEqual(adv["adjudication"]["expired_orders"], [oid])
        self.assertEqual(self.order(oid)["status"], EXPIRED)

        st, pk = self.call("POST", f"/api/borrowing/orders/{oid}/pickup", {}, expect=409)
        self.assertEqual(pk["error"], "ORDER_EXPIRED")

        # The expired commitment no longer blocks a later order on E1.
        _, o2 = self.create_order(sid, 5, 15, [["E1", "E2"]])
        self.assertEqual(o2["order"]["assignment"], ["E1"])

    # -- cancel + re-adjudication -------------------------------------------
    def test_06_cancel_unpicked_rejudicates_and_picked_cannot_cancel(self):
        self.register(["C1", "C2"])
        sid = self.make_hall("取消厅")
        self.onboard(sid, ["C1", "C2"])
        _, a = self.create_order(sid, 0, 10, [["C1", "C2"]])
        A = a["order"]["order_id"]
        _, b = self.create_order(sid, 0, 10, [["C1"]])
        B = b["order"]["order_id"]
        # Canonical: B forced C1; A gets C2.
        self.assertEqual(self.order(A)["assignment"], ["C2"])
        self.assertEqual(self.order(B)["assignment"], ["C1"])

        st, cancel = self.call("POST", f"/api/borrowing/orders/{A}/cancel",
                               {"reason": "展厅改期"})
        self.assertEqual(st, 200, cancel)
        self.assertEqual(cancel["order"]["status"], CANCELLED)
        # Cancelling A removes its demand; B keeps C1 (still canonical).
        self.assertEqual(self.order(B)["assignment"], ["C1"])

        # Cancel again -> conflict state.
        st, again = self.call("POST", f"/api/borrowing/orders/{A}/cancel", {}, expect=409)
        self.assertEqual(again["error"], "ORDER_NOT_CANCELLABLE")

        # A picked order cannot be cancelled.
        self.call("POST", "/api/borrowing/clock/advance", {"to": 1})
        st, pk = self.call("POST", f"/api/borrowing/orders/{B}/pickup", {})
        self.assertEqual(st, 200, pk)
        st, cancel_picked = self.call("POST", f"/api/borrowing/orders/{B}/cancel", {}, expect=409)
        self.assertEqual(cancel_picked["error"], "ORDER_NOT_CANCELLABLE")

        # Filtering list by hall/status works.
        st, lst = self.call("GET", f"/api/borrowing/orders?hall_id={sid}&status=cancelled")
        self.assertEqual(st, 200)
        self.assertEqual([o["order_id"] for o in lst["orders"]], [A])

    # -- concurrency: return vs install is one total order ------------------
    def test_07_concurrent_return_and_install_are_linearizable(self):
        rounds = 8
        self.register([f"R{r}" for r in range(rounds)])
        sid = self.make_hall("竞争厅")
        self.onboard(sid, [f"R{r}" for r in range(rounds)])
        self.call("POST", "/api/borrowing/clock/advance", {"to": 0})

        outcomes = []
        lock = threading.Lock()

        for r in range(rounds):
            pid = f"R{r}"
            _, created = self.create_order(sid, 0, 1000, [[pid]])
            oid = created["order"]["order_id"]
            st, pk = self.call("POST", f"/api/borrowing/orders/{oid}/pickup",
                               {"request_id": f"PK-R{r}"})
            self.assertEqual(st, 200, pk)

            barrier = threading.Barrier(2)
            results = {}

            def do_install():
                barrier.wait()
                st, body = self.op(sid, {"type": "install_mirror", "cell": [r, r],
                                         "piece_id": pid, "orientation": "/",
                                         "request_id": f"OP-R{r}"})
                results["install"] = (st, body)

            def do_return():
                barrier.wait()
                st, body = self.call("POST", f"/api/borrowing/orders/{oid}/return",
                                     {"request_id": f"RET-R{r}"})
                results["return"] = (st, body)

            t1 = threading.Thread(target=do_install)
            t2 = threading.Thread(target=do_return)
            t1.start(); t2.start(); t1.join(timeout=30); t2.join(timeout=30)
            self.assertFalse(t1.is_alive(), "install thread hung")
            self.assertFalse(t2.is_alive(), "return thread hung")
            self.assertIn("install", results)
            self.assertIn("return", results)

            ist, ibody = results["install"]
            rst, rbody = results["return"]
            install_ok = ist == 200 and ibody.get("ok")
            return_ok = rst == 200 and rbody.get("ok")
            # Exactly one complete ordering wins; never both succeed.
            self.assertNotEqual(install_ok, return_ok,
                                f"round {r}: both install and return succeeded")
            if install_ok:
                # Install committed first -> return must see the piece present.
                self.assertEqual(rst, 409)
                self.assertEqual(rbody["error"], "PIECE_STILL_IN_HALL")
                self.assertEqual(self.order(oid)["status"], PICKED_UP)
            else:
                # Return committed first -> install must be gated.
                self.assertEqual(ist, 409)
                self.assertIn(ibody["error"],
                              ("BORROW_NOT_CHECKED_OUT", "BORROW_DEADLINE_PASSED"))
                self.assertEqual(rst, 200)
                self.assertEqual(self.order(oid)["status"], RETURNED)
            with lock:
                outcomes.append((pid, install_ok, return_ok))

        # Dashboard is internally consistent: every piece has at most one holder
        # and the counts match the per-round linearized outcomes.
        st, state = self.call("GET", "/api/borrowing/state")
        self.assertEqual(st, 200)
        holders = [p["holder_order_id"] for p in state["pieces"] if p["holder_order_id"]]
        self.assertEqual(len(holders), len(set(holders)))
        picked = sum(1 for _, iok, _ in outcomes if iok)
        returned = sum(1 for _, _, rok in outcomes if rok)
        self.assertEqual(picked + returned, rounds)

    # -- restart persistence ------------------------------------------------
    def test_08_restart_restores_clock_orders_sessions_and_idempotency(self):
        self.register(["Z1"])
        sid = self.make_hall("重启厅")
        self.onboard(sid, ["Z1"])
        st, created = self.create_order(sid, 0, 10, [["Z1"]])
        oid = created["order"]["order_id"]
        self.call("POST", "/api/borrowing/clock/advance", {"to": 2})
        st, pk = self.call("POST", f"/api/borrowing/orders/{oid}/pickup",
                           {"request_id": "PK-RESTART"})
        self.assertEqual(st, 200, pk)
        st, inst = self.op(sid, {"type": "install_mirror", "cell": [4, 4],
                                 "piece_id": "Z1", "orientation": "/"})
        self.assertEqual(st, 200, inst)
        self.assertEqual(len(inst["receipt"]["receipt_id"]) > 0, True)
        original_pickup_receipt = pk["pickup_receipt"]["receipt_id"]

        # Stop the server but keep the data directory (simulate process restart).
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

        store2 = SessionStore()
        borrow2 = BorrowingService(store2, data_dir=self.tmp)
        server2 = build_server("127.0.0.1", 0, store=store2, borrow=borrow2)
        port2 = server2.server_address[1]
        base2 = f"http://127.0.0.1:{port2}"
        thread2 = threading.Thread(target=server2.serve_forever, daemon=True)
        thread2.start()
        try:
            def call2(method, path, payload=None):
                return request(method, base2 + path, payload)

            st, state = call2("GET", "/api/borrowing/state")
            self.assertEqual(st, 200, state)
            self.assertEqual(state["clock"], 2)
            self.assertEqual(state["orders"][0]["status"], PICKED_UP)
            self.assertEqual(state["orders"][0]["assignment"], ["Z1"])
            self.assertEqual(state["halls"][0]["session_id"], sid)

            # Managed session placeholder + receipts survive.
            st, sess = call2("GET", f"/api/sessions/{sid}")
            self.assertEqual(st, 200, sess)
            self.assertEqual(sess["session"]["current_layout"]["4,4"]["piece_id"], "Z1")
            st, recs = call2("GET", f"/api/sessions/{sid}/receipts")
            self.assertEqual(st, 200)
            self.assertEqual(len(recs["receipts"]), 1)

            # Idempotency record survives: same request number + content replays
            # the ORIGINAL pickup success instead of re-executing.
            st, replay = call2("POST", f"/api/borrowing/orders/{oid}/pickup",
                               {"request_id": "PK-RESTART"})
            self.assertEqual(st, 200, replay)
            self.assertEqual(replay["pickup_receipt"]["receipt_id"], original_pickup_receipt)

            # Continue operating after restart: remove the mirror, then return.
            st, rm = request("POST", f"{base2}/api/sessions/{sid}/operations",
                             {"type": "remove_mirror", "cell": [4, 4], "piece_id": "Z1"})
            self.assertEqual(st, 200, rm)
            st, ret = call2("POST", f"/api/borrowing/orders/{oid}/return", {})
            self.assertEqual(st, 200, ret)
            self.assertEqual(ret["order"]["status"], RETURNED)

            # Clock keeps advancing on the restored monotonic clock.
            st, clk = call2("POST", "/api/borrowing/clock/advance", {"to": 9})
            self.assertEqual(st, 200, clk)
            self.assertEqual(clk["clock"], 9)
        finally:
            server2.shutdown()
            server2.server_close()
            thread2.join(timeout=5)

    # -- unmanaged sessions keep working unchanged --------------------------
    def test_09_unmanaged_session_operation_still_works(self):
        # A session that was never onboarded must behave exactly as before.
        sample_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                   "examples", "sample_museum.json")
        with open(sample_path, encoding="utf-8") as fh:
            sample = json.load(fh)
        st, created = self.call("POST", "/api/sessions", sample, expect=201)
        sid = created["session"]["session_id"]
        st, res = self.op(sid, {"step": 1})
        self.assertEqual(st, 200, res)
        self.assertEqual(res["receipt"]["op"]["kind"], "rotate_mirror")
        self.assertEqual(res["status"], "completed")
        # Borrowing dashboard still empty of halls for this session.
        st, state = self.call("GET", "/api/borrowing/halls")
        self.assertEqual(st, 200)
        self.assertEqual([h["session_id"] for h in state["halls"]], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
