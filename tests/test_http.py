"""End-to-end HTTP tests: boot the stdlib server on an ephemeral port and
exercise solve / validate / sessions / operations / receipts / history / seal."""

from __future__ import annotations

import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from museum_signs.api import build_server
from museum_signs.session import SessionStore

SAMPLE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "examples", "sample_museum.json")


def request(method: str, url: str, payload=None, expect_status=None):
    data = None
    headers = {"Content-Type": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = {"raw": body}
        if expect_status is not None:
            self_status = expect_status
            assert exc.code == self_status, f"expected {self_status}, got {exc.code}: {body[:500]}"
        return exc.code, parsed


class HttpApiTests(unittest.TestCase):
    server = None
    thread = None
    base = None

    @classmethod
    def setUpClass(cls):
        cls.store = SessionStore()
        cls.server = build_server("127.0.0.1", 0, cls.store)
        cls.port = cls.server.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        with open(SAMPLE, encoding="utf-8") as fh:
            cls.sample = json.load(fh)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def test_01_health_and_docs_and_example(self):
        st, body = request("GET", f"{self.base}/health")
        self.assertEqual(st, 200)
        self.assertTrue(body["ok"])
        st, docs = request("GET", f"{self.base}/api/docs")
        self.assertEqual(st, 200)
        self.assertIn("endpoints", docs)
        st, ex = request("GET", f"{self.base}/api/example")
        self.assertEqual(st, 200)
        self.assertIn("reflection_table", ex)

    def test_02_validate(self):
        st, body = request("POST", f"{self.base}/api/validate", self.sample)
        self.assertEqual(st, 200, body)
        self.assertTrue(body["valid"])
        self.assertTrue(any(c["check"] == "reflection_table_complete" and c["ok"]
                            for c in body["checks"]))

    def test_03_validate_bad_input_400(self):
        st, body = request("POST", f"{self.base}/api/validate",
                           {"grid": {"width": 2, "height": 2}}, expect_status=400)
        self.assertEqual(st, 400)
        self.assertEqual(body["error"], "NO_REFLECTION_TABLE")

    def test_04_solve_stateless(self):
        st, body = request("POST", f"{self.base}/api/solve", self.sample)
        self.assertEqual(st, 200, body)
        self.assertTrue(body["ok"], body.get("message"))
        self.assertEqual(body["objectives"]["substitute_labels"], 0)
        self.assertEqual(body["objectives"]["changed_current_cells"], 1)
        self.assertEqual(body["safe_sequence"]["operation_count"], 1)
        self.assertTrue(body["final_evaluation"]["all_rules_satisfied"])

    def test_05_solve_wrapped_input_alias(self):
        st, body = request("POST", f"{self.base}/api/solve", {"input": self.sample})
        self.assertEqual(st, 200, body)
        self.assertTrue(body["ok"])

    def test_06_selftest_endpoint(self):
        st, body = request("POST", f"{self.base}/api/selftest", {})
        self.assertEqual(st, 200, body)
        self.assertTrue(body["ok"], str(body)[:1000])

    def test_07_session_full_flow_receipts_history_seal(self):
        st, created = request("POST", f"{self.base}/api/sessions", self.sample)
        self.assertEqual(st, 201, created)
        sid = created["session"]["session_id"]
        self.assertTrue(sid.startswith("S-"))

        st, listing = request("GET", f"{self.base}/api/sessions")
        self.assertEqual(st, 200)
        self.assertTrue(any(s["session_id"] == sid for s in listing["sessions"]))

        # Execute the recommended first step (the m1 rotation).
        st, res = request("POST", f"{self.base}/api/sessions/{sid}/operations",
                         {"step": 1})
        self.assertEqual(st, 200, res)
        self.assertTrue(res["ok"])
        receipt = res["receipt"]
        self.assertEqual(receipt["seq"], 1)
        self.assertEqual(receipt["op"]["kind"], "rotate_mirror")
        self.assertTrue(receipt["rule_check"]["ok"])
        self.assertEqual(res["status"], "completed")

        # Receipts query.
        st, recs = request("GET", f"{self.base}/api/sessions/{sid}/receipts")
        self.assertEqual(st, 200)
        self.assertEqual(len(recs["receipts"]), 1)
        self.assertTrue(recs["receipts"][0]["receipt_id"].startswith("R-"))

        # Illegal op on pinned cell -> 409 and recorded rejection.
        st, bad = request("POST", f"{self.base}/api/sessions/{sid}/operations",
                          {"type": "rotate_mirror", "cell": [6, 3], "orientation": "/"},
                          expect_status=409)
        self.assertEqual(bad["error"], "PINNED_CELL_IMMUTABLE")

        # Seal event: seal the ad label -> immediate replan with remove step.
        st, sealed = request("POST", f"{self.base}/api/sessions/{sid}/seal",
                             {"reason": "现场封屏", "seal_labels": ["L_ad"]})
        self.assertEqual(st, 200, sealed)
        self.assertTrue(sealed["replan"]["ok"], str(sealed["replan"])[:800])
        ops = sealed["session"]["active_sequence"]["operations"]
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0]["op"]["kind"], "remove_label")

        # Execute the recomputed next step.
        st, res2 = request("POST", f"{self.base}/api/sessions/{sid}/operations",
                            {"step": 1})
        self.assertEqual(st, 200, res2)
        self.assertEqual(res2["receipt"]["seq"], 2)
        self.assertEqual(res2["receipt"]["op"]["kind"], "remove_label")

        # History query with type filter.
        st, hist = request("GET", f"{self.base}/api/sessions/{sid}/history?type=operation_confirmed")
        self.assertEqual(st, 200)
        self.assertEqual(len(hist["events"]), 2)
        st, allhist = request("GET", f"{self.base}/api/sessions/{sid}/history")
        kinds = [e["event"] for e in allhist["events"]]
        self.assertIn("seal", kinds)
        self.assertIn("operation_rejected", kinds)

        # Session state reflects confirmed facts (m1 still rotated, L_ad gone).
        st, state = request("GET", f"{self.base}/api/sessions/{sid}")
        self.assertEqual(st, 200)
        cur = state["session"]["current_layout"]
        self.assertEqual(cur["2,2"]["orientation"], "/")
        self.assertIsNone(cur.get("2,3"))

    def test_08_unknown_session_404(self):
        st, body = request("GET", f"{self.base}/api/sessions/S-NOPE", expect_status=404)
        self.assertEqual(st, 404)
        self.assertEqual(body["error"], "SESSION_NOT_FOUND")

    def test_09_unknown_route_404(self):
        st, body = request("GET", f"{self.base}/nonsense", expect_status=404)
        self.assertEqual(st, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
