PY ?= python3
PORT ?= 8080

.PHONY: help selftest test http-test borrow-test borrow-verify demo http-demo serve validate-sample solve-sample check clean

help:
	@echo "make selftest      - built-in finite-grid verification (42 checks)"
	@echo "make test          - unittest suite (core + live HTTP + borrowing on ephemeral ports)"
	@echo "make borrow-test   - shared mirror-borrowing unittest module only"
	@echo "make borrow-verify - end-to-end borrowing transcript (all spec rules + restart + race)"
	@echo "make demo          - end-to-end HTTP workflow transcript (in-process :8123)"
	@echo "make check         - selftest + unittest + both HTTP demos"
	@echo "make serve         - start HTTP service on $(PORT) (PORT=.... make serve)"
	@echo "make solve-sample  - solve examples/sample_museum.json and print answer"
	@echo "make validate-sample - validate the bundled sample"

selftest:
	$(PY) cli.py selftest

test:
	$(PY) -m unittest discover -s tests -v

borrow-test:
	$(PY) -m unittest tests.test_borrowing -v

borrow-verify:
	$(PY) scripts/verify_borrowing.py --rounds 8

http-test:
	$(PY) -m unittest tests.test_http -v

demo:
	$(PY) scripts/demo_http.py --port 8123

check:
	bash scripts/run_checks.sh

serve:
	$(PY) server.py --port $(PORT)

solve-sample:
	$(PY) cli.py solve examples/sample_museum.json

validate-sample:
	$(PY) cli.py validate examples/sample_museum.json

clean:
	rm -rf runtime_data/history/*.jsonl /tmp/sample_answer.json /tmp/selftest_report.json
