#!/usr/bin/env python3
"""Root entry point for the local HTTP service.

Usage:
    python3 server.py [--host 0.0.0.0] [--port 8080]
    PORT=9000 python3 server.py
"""

from __future__ import annotations

import argparse

from museum_signs.api import run


def main() -> int:
    parser = argparse.ArgumentParser(description="Mirror-sign planner HTTP service")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=0,
                        help="listen port (default: $PORT or 8080)")
    args = parser.parse_args()
    port = args.port or 8080
    run(host=args.host, port=port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
