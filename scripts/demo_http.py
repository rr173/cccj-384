#!/usr/bin/env python3
"""End-to-end HTTP demonstration / verification transcript.

Starts the local HTTP service in a background thread (or targets --url),
loads examples/sample_museum.json, and walks the complete required workflow:

  1. GET  /health, /api/docs, /api/example
  2. POST /api/validate
  3. POST /api/solve                 (stateless optimal layout + safe sequence)
  4. POST /api/sessions              (stateful session + plan + receipts)
  5. POST .../operations {"step":1} (execute the planned rotation -> receipt)
  6. POST .../operations (illegal pinned op -> 409 rejection recorded)
  7. POST .../seal                   (封屏 L_ad -> immediate recompute)
  8. POST .../operations {"step":1}  (execute recomputed label removal)
  9. GET  .../receipts and .../history

Usage:
    python3 scripts/demo_http.py                 # in-process server on :8099
    python3 scripts/demo_http.py --url http://127.0.0.1:8080
    python3 scripts/demo_http.py --port 8123
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from museum_signs.api import build_server  # noqa: E402
from museum_signs.session import SessionStore  # noqa: E402

SAMPLE = os.path.join(ROOT, "examples", "sample_museum.json")


class Client:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, payload=None, allow_error: bool = False):
        url = self.base + path
        data = None
        headers = {"Content-Type": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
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
            if allow_error:
                return exc.code, body
            raise RuntimeError(f"{method} {path} -> HTTP {exc.code}: {raw[:800]}")


def section(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=None)
    ap.add_argument("--port", type=int, default=8099)
    args = ap.parse_args()

    server = None
    thread = None
    if args.url:
        base = args.url
        print(f"Targeting existing server {base}")
    else:
        store = SessionStore()
        server = build_server("127.0.0.1", args.port, store)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        print(f"Started in-process HTTP service at {base}")
        time.sleep(0.2)

    cli = Client(base)
    failures = []

    def expect(cond: bool, label: str, detail: str = "") -> None:
        mark = "PASS" if cond else "FAIL"
        print(f"  [{mark}] {label}" + (f"  -- {detail}" if detail and not cond else ""))
        if not cond:
            failures.append(label)

    try:
        with open(SAMPLE, encoding="utf-8") as fh:
            sample = json.load(fh)

        section("1. health / docs / example")
        st, h = cli.call("GET", "/health")
        expect(st == 200 and h["ok"], "GET /health", str(h))
        st, docs = cli.call("GET", "/api/docs")
        expect(st == 200 and len(docs["endpoints"]) >= 12, "GET /api/docs lists endpoints")
        st, ex = cli.call("GET", "/api/example")
        expect(st == 200 and ex["name"] == sample["name"], "GET /api/example")

        section("2. finite-grid validation")
        st, v = cli.call("POST", "/api/validate", sample)
        expect(st == 200 and v["valid"], "POST /api/validate valid", str(v.get("warnings")))
        for c in v["checks"]:
            print(f"    - {c['check']}: {'ok' if c['ok'] else 'BAD'} {c.get('detail','')}")

        section("3. stateless solve (layout objective + safe sequence)")
        t0 = time.monotonic()
        st, ans = cli.call("POST", "/api/solve", sample)
        dt = time.monotonic() - t0
        expect(st == 200 and ans["ok"], "solve ok", str(ans.get("message")))
        obj = ans["objectives"]
        print(f"  elapsed {dt:.3f}s  objectives={json.dumps(obj, ensure_ascii=False)}")
        expect(obj["substitute_labels"] == 0, "priority 1: zero substitute labels")
        expect(obj["changed_current_cells"] == 1 and obj["changed_cells"] == [[2, 2]],
               "priority 2: exactly one current cell changed ((2,2) m1)")
        expect(ans["safe_sequence"]["operation_count"] == 1
               and ans["safe_sequence"]["operations"][0]["op"]["kind"] == "rotate_mirror",
               "safe sequence = one rotate step")
        expect(ans["final_evaluation"]["all_rules_satisfied"], "full final rules satisfied")
        for r in ans["final_evaluation"]["rays"]:
            print(f"    ray {r['observer_id']} {r['direction']:>1} -> {r['status']:<10} "
                  f"text={r['text']!r}  ({r['reason']})")
        print("  sequence key:", ans["safe_sequence"]["sequence_key"])

        section("4. create stateful session")
        st, created = cli.call("POST", "/api/sessions", sample)
        expect(st == 201 and created["ok"], "session created", str(st))
        sid = created["session"]["session_id"]
        print(f"  session_id={sid}")
        st, lst = cli.call("GET", "/api/sessions")
        expect(any(s["session_id"] == sid for s in lst["sessions"]), "session listed")

        section("5. execute planned step 1 (rotate m1) -> receipt")
        st, res = cli.call("POST", f"/api/sessions/{sid}/operations", {"step": 1})
        expect(st == 200 and res["ok"], "operation accepted", str(res)[:500])
        rcpt = res["receipt"]
        print("  receipt:", json.dumps({k: rcpt[k] for k in
              ("receipt_id", "seq", "status", "applied_at")}, ensure_ascii=False))
        print("  op:", rcpt["op"]["code"])
        expect(rcpt["seq"] == 1 and rcpt["op"]["kind"] == "rotate_mirror", "receipt seq=1 rotate")
        expect(rcpt["rule_check"]["ok"], "post-step during rules satisfied")
        expect(res["status"] == "completed", "target reached -> completed")

        section("6. illegal pinned operation -> 409 + rejection history")
        st, bad = cli.call("POST", f"/api/sessions/{sid}/operations",
                           {"type": "rotate_mirror", "cell": [6, 3], "orientation": "/"},
                           allow_error=True)
        print("  status", st, "error", bad.get("error"), "-", bad.get("message"))
        expect(st == 409 and bad["error"] == "PINNED_CELL_IMMUTABLE",
               "pinned piece cannot be operated")

        section("7. on-site seal (封屏 L_ad) -> facts change, immediate recompute")
        st, sealed = cli.call("POST", f"/api/sessions/{sid}/seal",
                              {"reason": "现场封屏：广告屏展位封控", "seal_labels": ["L_ad"]})
        expect(st == 200 and sealed["ok"], "seal applied")
        rp = sealed["replan"]
        expect(rp.get("ok") is True, "replan found a new formal layout", str(rp)[:500])
        ops = sealed["session"]["active_sequence"]["operations"]
        print("  new objective:", json.dumps(rp["objectives"], ensure_ascii=False))
        print("  recomputed sequence:", [o["op"]["code"] for o in ops])
        expect(len(ops) == 1 and ops[0]["op"]["kind"] == "remove_label",
               "recomputed continuation removes sealed label L_ad")

        section("8. execute recomputed step -> second receipt")
        st, res2 = cli.call("POST", f"/api/sessions/{sid}/operations", {"step": 1})
        expect(st == 200 and res2["ok"], "recomputed operation accepted", str(res2)[:500])
        expect(res2["receipt"]["seq"] == 2 and res2["receipt"]["op"]["kind"] == "remove_label",
               "receipt seq=2 remove_label")

        section("9. receipts and history query")
        st, recs = cli.call("GET", f"/api/sessions/{sid}/receipts")
        expect(st == 200 and len(recs["receipts"]) == 2, "two receipts returned")
        for r in recs["receipts"]:
            print(f"  {r['receipt_id']} seq={r['seq']} {r['op']['code']}")
        st, hist = cli.call("GET", f"/api/sessions/{sid}/history")
        kinds = [e["event"] for e in hist["events"]]
        print("  history event kinds:", kinds)
        expect("seal" in kinds and kinds.count("operation_confirmed") == 2
               and "operation_rejected" in kinds, "history contains seal/2 confirms/rejection")
        st, filt = cli.call("GET", f"/api/sessions/{sid}/history?type=operation_confirmed")
        expect(len(filt["events"]) == 2, "history type filter works")
        st, state = cli.call("GET", f"/api/sessions/{sid}")
        cur = state["session"]["current_layout"]
        expect(cur["2,2"]["orientation"] == "/" and cur.get("2,3") is None,
               "confirmed facts retained (m1 rotated, L_ad removed)")

        section("SUMMARY")
        if failures:
            print(f"DEMO FAILED: {len(failures)} check(s): {failures}")
            return 1
        print("All HTTP workflow checks passed.")
        print(f"Service is available at {base} (Ctrl-C to stop if in-process).")
        return 0
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
