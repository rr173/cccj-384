#!/usr/bin/env python3
"""Command-line interface for the mirror-sign planner.

Examples
--------
    python3 cli.py validate examples/sample_museum.json
    python3 cli.py solve   examples/sample_museum.json --out /tmp/answer.json
    python3 cli.py selftest
    python3 cli.py serve --port 8080
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict

from museum_signs.api import run as run_server
from museum_signs.model import PuzzleError, normalize_puzzle, validate_finite_grid
from museum_signs.selftest import run_selftest
from museum_signs.solver import solve_raw


def _load(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _print_json(obj: Any) -> None:
    json.dump(obj, sys.stdout, ensure_ascii=False, indent=2, default=str)
    sys.stdout.write("\n")


def cmd_validate(args: argparse.Namespace) -> int:
    raw = _load(args.file)
    try:
        puzzle = normalize_puzzle(raw)
    except PuzzleError as exc:
        _print_json({"ok": False, "error": exc.code, "message": exc.message,
                     "details": exc.details})
        return 2
    report = {"ok": True, "checks": validate_finite_grid(puzzle),
              "warnings": list(puzzle.warnings),
              "normalized": None if args.brief else _norm(puzzle)}
    _print_json(report)
    return 0


def _norm(puzzle):
    from museum_signs.model import puzzle_to_public_dict
    return puzzle_to_public_dict(puzzle)


def cmd_solve(args: argparse.Namespace) -> int:
    raw = _load(args.file)
    outcome = solve_raw(raw)
    data = outcome.to_dict()
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2, default=str)
        print(f"wrote {args.out} (ok={outcome.ok})", file=sys.stderr)
    if not args.quiet:
        _print_json(data)
    return 0 if outcome.ok else 1


def cmd_selftest(_args: argparse.Namespace) -> int:
    report = run_selftest()
    _print_json(report)
    return 0 if report.get("ok") else 1


def cmd_serve(args: argparse.Namespace) -> int:
    run_server(host=args.host, port=args.port)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="mirror-sign-planner",
                                    description="Integer-grid mirror guided-label planner")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_val = sub.add_parser("validate", help="validate a puzzle JSON file")
    p_val.add_argument("file")
    p_val.add_argument("--brief", action="store_true")
    p_val.set_defaults(func=cmd_validate)

    p_solve = sub.add_parser("solve", help="solve a puzzle JSON file")
    p_solve.add_argument("file")
    p_solve.add_argument("--out", help="write full JSON answer to this file")
    p_solve.add_argument("--quiet", action="store_true", help="do not print answer to stdout")
    p_solve.set_defaults(func=cmd_solve)

    p_test = sub.add_parser("selftest", help="run built-in finite-grid verification")
    p_test.set_defaults(func=cmd_selftest)

    p_serve = sub.add_parser("serve", help="start the local HTTP service")
    p_serve.add_argument("--host", default="0.0.0.0")
    p_serve.add_argument("--port", type=int, default=8080)
    p_serve.set_defaults(func=cmd_serve)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
