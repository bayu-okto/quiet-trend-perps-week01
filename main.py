#!/usr/bin/env python3
"""Sandbox entrypoint for the predicted-perps-week-01 make.fun bounty.

The make.fun grading sandbox is offline and secret-free: all it needs from
this repository is the bind receipt. This script copies PREDICTED.json from
the repository root (mounted at /bot in the sandbox) into /output, creating
the output directory first. Run locally it falls back to the PREDICTED.json
sitting next to this file and a ./output directory, so the copy behaviour
can be smoke-tested before submission.

The live trading bot is bot.py; it runs on the entrant's own machine and is
never executed by the sandbox.
"""

import os
import shutil
import sys
from pathlib import Path


def locate_source() -> Path:
    """Prefer the sandbox mount, then the file beside this script."""
    sandbox_copy = Path("/bot/PREDICTED.json")
    if sandbox_copy.is_file():
        return sandbox_copy
    return Path(__file__).resolve().parent / "PREDICTED.json"


def locate_output_dir(source: Path) -> Path:
    """Use /output in the sandbox; ./output next to the script locally."""
    if str(source).startswith("/bot/") or Path("/output").is_dir():
        return Path("/output")
    return Path(__file__).resolve().parent / "output"


def main() -> int:
    source = locate_source()
    if not source.is_file():
        print(f"PREDICTED.json not found (looked at {source})", file=sys.stderr)
        return 1
    output_dir = locate_output_dir(source)
    output_dir.mkdir(parents=True, exist_ok=True)
    destination = output_dir / "PREDICTED.json"
    # copyfile is byte-exact and deterministic, which the grader relies on
    # when it runs the entrypoint twice and compares outputs.
    shutil.copyfile(source, destination)
    print(f"copied {source} -> {destination} ({destination.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
