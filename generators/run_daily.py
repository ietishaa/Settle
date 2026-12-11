"""CLI for the synthetic source systems.

    python -m generators.run_daily --backfill            # 2 years of history
    python -m generators.run_daily                       # next day after the latest partition
    python -m generators.run_daily --date 2026-12-01     # (re)emit one specific day
    python -m generators.run_daily --through 2026-12-10  # catch up to a date
"""
from __future__ import annotations

import argparse
import shutil
import sys
import time
from datetime import date, timedelta
from pathlib import Path

from generators import config as C
from generators.common import GROUND_TRUTH
from generators.simulation import generate

DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def latest_partition(data_dir: Path) -> date | None:
    """Most recent landing date present for every source system."""
    latest = []
    for system in C.SOURCE_SYSTEMS:
        parts = [p.name for p in (data_dir / "raw" / system).glob("????-??-??") if (p / "_manifest.json").exists()]
        if not parts:
            return None
        latest.append(date.fromisoformat(max(parts)))
    return min(latest)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--backfill", action="store_true", help=f"emit {C.BACKFILL_DAYS} days from {C.SIM_START}")
    mode.add_argument("--date", type=date.fromisoformat, help="emit exactly this landing date")
    mode.add_argument("--through", type=date.fromisoformat, help="emit every day after the latest partition through this date")
    ap.add_argument("--days", type=int, default=C.BACKFILL_DAYS, help="backfill length in days")
    ap.add_argument("--clean", action="store_true", help="delete existing raw + ground truth data first (backfill only)")
    ap.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    ap.add_argument("--seed", type=int, default=C.SEED)
    args = ap.parse_args(argv)

    data_dir: Path = args.data_dir
    if args.backfill:
        if args.clean:
            for sub in ("raw", GROUND_TRUTH):
                shutil.rmtree(data_dir / sub, ignore_errors=True)
        start, end = C.SIM_START, C.SIM_START + timedelta(days=args.days - 1)
    elif args.date:
        start = end = args.date
    else:
        last = latest_partition(data_dir)
        if last is None:
            print("No existing partitions; run with --backfill first.", file=sys.stderr)
            return 1
        start = last + timedelta(days=1)
        end = args.through or start
        if end < start:
            print(f"Already up to date through {last}.")
            return 0

    t0 = time.perf_counter()
    sim = generate(end, start, data_dir, args.seed)
    elapsed = time.perf_counter() - t0

    totals: dict[str, int] = {}
    for counts in sim.sink.written.values():
        for system, tables in counts.items():
            for table, n in tables.items():
                totals[f"{system}.{table}"] = totals.get(f"{system}.{table}", 0) + n
    print(f"Emitted {start} .. {end} ({len(sim.sink.written)} landing days) in {elapsed:.1f}s -> {data_dir}")
    for key in sorted(totals):
        print(f"  {key:<45} {totals[key]:>9,}")
    print(f"  late records still in flight after {end}: {sim.sink.pending_after(end):,}")
    print(f"  case stages: {sim.cases.stage_counts()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
