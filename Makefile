PY ?= python3
PORT ?= 8080

.PHONY: help selftest test http-test demo serve validate-sample solve-sample check clean

help:
	@echo "make selftest      - built-in finite-grid verification (42 checks)"
	@echo "make test          - unittest suite (core + live HTTP on ephemeral port)"
	@echo "make demo          - end-to-end HTTP workflow transcript (in-process :8123)"
	@echo "make check         - selftest + unittest + HTTP demo"
	@echo "make serve         - start HTTP service on $(PORT) (PORT=.... make serve)"
	@echo "make solve-sample  - solve examples/sample_museum.json and print answer"
	@echo "make validate-sample - validate the bundled sample"

selftest:
	$(PY) cli.py selftest

test:
	$(PY) -m unittest discover -s tests -v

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
