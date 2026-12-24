#!/usr/bin/env python3
"""Command line entry point. Kept for backwards compatibility: `python miner.py`."""

from pyminer.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
