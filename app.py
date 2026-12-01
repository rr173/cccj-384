#!/usr/bin/env python3
"""Alias entry point: ``python3 app.py`` starts the HTTP service."""

from server import main

if __name__ == "__main__":
    raise SystemExit(main())
