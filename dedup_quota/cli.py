#!/usr/bin/env python3
"""Run a scenario file (or a built-in demo) and print both space trajectories.

Usage::

    python -m dedup_quota.cli path/to/scenario.txt
    python -m dedup_quota.cli --demo

The scenario language is documented in :mod:`dedup_quota.scenariofmt`.
"""

from __future__ import annotations

import argparse
import sys

from . import scenariofmt
from .simulator import compare, run_workload
from .model import CLONE_COPY, CLONE_SHARE

DEMO = """\
# One account fills its physical quota, then the two accounts interleave
# truncation, cloning and ownership handovers of shared blocks.
account alice logical=65536 physical=16384
account bob   logical=49152 physical=12288
policy lexicographic

create   /a alice blocks=4        # alice fills its physical quota exactly
clone    /a /b account=bob        # share-first: bob's logical grows, no space
write    /b 1 lazy                # bob defers one copy (pending)
handover /b 0 -> bob              # bob takes ownership of one shared block
truncate /a blocks=2              # tail blocks migrate to bob; bob hits quota
flush    /b                       # deferred copy rejected at the quota edge
remove   /b                       # bob's own file goes away ...
                                  # ... but bob still owns a block alice uses
clone    /a /b account=bob        # recreate a sharer for bob
handover /b 1 -> bob              # explicit ownership transfer now succeeds
remove   /a                       # alice goes away; bob owns what remains
truncate /b blocks=0              # bob finally frees the space it owns
"""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("scenario", nargs="?", help="scenario file (.txt or .json)")
    ap.add_argument("--demo", action="store_true", help="run the built-in demo")
    ap.add_argument("--strategy", choices=[CLONE_COPY, CLONE_SHARE],
                    help="run only one strategy instead of comparing")
    ap.add_argument("--check", action="store_true",
                    help="verify invariants after every step (always on here)")
    args = ap.parse_args(argv)

    if args.demo:
        scenario = scenariofmt.parse(DEMO)
    elif args.scenario:
        scenario = scenariofmt.load(args.scenario)
    else:
        ap.print_help()
        return 2

    accounts = scenario["accounts"]
    ops = scenario["ops"]
    policy = scenario.get("owner_policy", "lexicographic")

    if args.strategy:
        _, trace = run_workload(accounts, ops, args.strategy, policy)
        print(scenariofmt.render(trace))
        return 0

    comparison = compare(accounts, ops, policy)
    print(scenariofmt.render_comparison(comparison))
    return 0


if __name__ == "__main__":
    sys.exit(main())
