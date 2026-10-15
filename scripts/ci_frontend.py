#!/usr/bin/env python3
"""Run the offline frontend CI checks; add --build for a production build."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path


COMMANDS = [
    ["pnpm", "lint"],
    ["pnpm", "typecheck"],
    ["pnpm", "test"],
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--build", action="store_true", help="also run the production build"
    )
    args = parser.parse_args()

    project_root = Path(__file__).resolve().parents[1]
    frontend_dir = project_root / "frontend"
    env = os.environ.copy()
    env.setdefault("SKIP_ENV_VALIDATION", "1")
    env.setdefault("NEXT_TELEMETRY_DISABLED", "1")
    pnpm = shutil.which("pnpm")
    if pnpm is None:
        print(
            "pnpm is required; install the version in frontend/package.json.",
            file=sys.stderr,
        )
        return 2

    commands = COMMANDS + ([["pnpm", "build"]] if args.build else [])
    for command in commands:
        print("Running frontend check: " + " ".join(command), flush=True)
        status = subprocess.call([pnpm, *command[1:]], cwd=frontend_dir, env=env)
        if status != 0:
            return status
    return 0


if __name__ == "__main__":
    sys.exit(main())
