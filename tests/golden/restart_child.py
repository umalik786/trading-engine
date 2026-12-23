"""The restart scenario in a process of its own (PC.4c), for the one test in
which a real process is really killed (tests/golden/test_restart.py).

    python restart_child.py --mode hedging --store S --venue-journal V \
        --out O [--stop-at NAME:BAR:OCCURRENCE] [--resume]

With --stop-at, the run prints "REACHED NAME:BAR:OCCURRENCE" when it gets
there and then waits; the test kills it from outside (TerminateProcess on
Windows), so nothing in this process gets to tidy up. With --resume it opens
the store and the venue's journal the killed process left, restarts, runs to
the end and writes `comparable_text` of the result to --out.

The venue survives the kill through its own journal (open case 2 in
docs/state.md), never through the engine's store.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from harness import Point
from restart_scenario import comparable_text, run


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", required=True, choices=["hedging", "netting"])
    parser.add_argument("--store", required=True, type=Path)
    parser.add_argument("--venue-journal", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--stop-at")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()

    stop_at = None
    if args.stop_at:
        name, bar_index, occurrence = args.stop_at.split(":")
        stop_at = Point(name, int(bar_index), int(occurrence))

    def at_point(point: Point) -> None:
        if point == stop_at:
            print(f"REACHED {args.stop_at}", flush=True)
            time.sleep(3600)  # killed from outside long before this ends

    result = run(
        args.mode,
        args.store,
        venue_journal=args.venue_journal,
        resume=args.resume,
        at_point=at_point,
    )
    args.out.write_text(comparable_text(result), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
