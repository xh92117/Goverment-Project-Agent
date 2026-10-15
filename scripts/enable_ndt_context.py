"""Generate a verified context configuration release without activating it."""

import argparse
from pathlib import Path

from config_release import main as release_main


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, help="New, private release directory; existing paths are refused")
    parser.add_argument("--budget-only", action="store_true", help="Preserve memory and compression switches")
    parser.add_argument("--in-place", action="store_true", help="Explicit legacy update after a verified release is saved")
    args = parser.parse_args(argv)
    command = ["build", "--config", str(args.config), "--operation", "budget-only" if args.budget_only else "context"]
    if args.output_dir:
        command.extend(["--output-dir", str(args.output_dir)])
    if args.in_place:
        command.append("--in-place")
    return release_main(command)


if __name__ == "__main__":
    raise SystemExit(main())
