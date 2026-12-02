#!/usr/bin/env bash
# Run all built-in verification: selftest scenarios + unittest suite + HTTP demos.
set -euo pipefail
cd "$(dirname "$0")/.."

echo "########## 1/4 built-in finite-grid selftest ##########"
python3 cli.py selftest > /tmp/selftest_report.json
python3 - <<'PY'
import json
r = json.load(open("/tmp/selftest_report.json"))
print(f"selftest ok={r['ok']} checks={r['passed_checks']}/{r['total_checks']}")
for f in r["failures"]:
    print("FAILURE", f["scenario"], f["error"])
raise SystemExit(0 if r["ok"] else 1)
PY

echo "########## 2/4 unittest suite (core + HTTP + borrowing) ##########"
python3 -m unittest discover -s tests -v

echo "########## 3/4 end-to-end HTTP demo (mirror-sign planner) ##########"
python3 scripts/demo_http.py --port 8123

echo "########## 4/4 shared mirror-borrowing verification ##########"
python3 scripts/verify_borrowing.py --rounds 8

echo "ALL CHECKS PASSED"
