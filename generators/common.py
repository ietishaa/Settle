"""Shared simulation plumbing: clock, seeded RNG, scheduler, ids and the parquet sink."""
from __future__ import annotations

import calendar
import json
import shutil
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from generators.config import SOURCE_SYSTEMS
from generators.schemas import COLUMNS, MONEY_COLUMNS, arrow_schema

GROUND_TRUTH = "ground_truth"


# --- small helpers --------------------------------------------------------------
def cents(dollars: float) -> int:
    """Round a dollar amount to integer cents."""
    return int(round(dollars * 100))


def is_business_day(d: date) -> bool:
    return d.weekday() < 5


def add_business_days(d: date, n: int) -> date:
    """Move ``n`` business days forward (n >= 0); n == 0 rolls a weekend to Monday."""
    while not is_business_day(d):
        d += timedelta(days=1)
    for _ in range(n):
        d += timedelta(days=1)
        while not is_business_day(d):
            d += timedelta(days=1)
    return d


def month_end(d: date) -> date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def period(d: date) -> str:
    return d.strftime("%Y-%m")


def utc_ts(d: date, rng: np.random.Generator, hours: tuple[int, int] = (13, 22)) -> datetime:
    """Random UTC timestamp on ``d`` within ``hours`` (default ~9am-6pm US Eastern)."""
    secs = int(rng.integers(hours[0] * 3600, hours[1] * 3600))
    return datetime.combine(d, time(0), tzinfo=timezone.utc) + timedelta(seconds=secs)


# --- sink -------------------------------------------------------------------------
class Sink:
    """Buffers records by landing date and writes one partition per system per day.

    Layout: ``<raw_dir>/<system>/<YYYY-MM-DD>/<table>.parquet`` plus a
    ``_manifest.json``. Ground truth goes to ``<truth_dir>/<YYYY-MM-DD>/``.
    Writing a partition replaces it, so re-running a day is idempotent.
    """

    def __init__(self, raw_dir: Path, truth_dir: Path, emit_from: date | None) -> None:
        self.raw_dir = Path(raw_dir)
        self.truth_dir = Path(truth_dir)
        self.emit_from = emit_from
        self._pending: dict[date, dict[tuple[str, str], list[dict]]] = defaultdict(
            lambda: defaultdict(list)
        )
        self.written: dict[date, dict[str, dict[str, int]]] = {}

    def add(self, system: str, table: str, record: dict[str, Any], landing: date) -> None:
        if (system, table) not in COLUMNS:
            raise KeyError(f"unknown table {system}.{table}")
        record["_landing_date"] = landing
        self._pending[landing][(system, table)].append(record)

    def flush(self, d: date) -> None:
        """Write everything landing on ``d`` (if inside the emit window) and drop it."""
        batch = self._pending.pop(d, {})
        if self.emit_from is None or d < self.emit_from:
            return
        counts: dict[str, dict[str, int]] = {s: {} for s in (*SOURCE_SYSTEMS, GROUND_TRUTH)}
        for system in counts:
            base = self.truth_dir if system == GROUND_TRUTH else self.raw_dir / system
            part = base / d.isoformat()
            if part.exists():
                shutil.rmtree(part)
            tables = {t: rows for (s, t), rows in batch.items() if s == system and rows}
            if not tables and system == GROUND_TRUTH:
                continue
            part.mkdir(parents=True, exist_ok=True)
            for table, rows in sorted(tables.items()):
                _write_parquet(part / f"{table}.parquet", system, table, rows)
                counts[system][table] = len(rows)
            if system != GROUND_TRUTH:
                manifest = {"system": system, "landing_date": d.isoformat(), "row_counts": counts[system]}
                (part / "_manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True))
        self.written[d] = counts

    def pending_after(self, d: date) -> int:
        """Records still waiting to land after ``d`` (late arrivals not yet delivered)."""
        return sum(len(r) for k, tabs in self._pending.items() if k > d for r in tabs.values())


def _write_parquet(path: Path, system: str, table: str, rows: list[dict]) -> None:
    schema = arrow_schema(system, table)
    money = MONEY_COLUMNS[(system, table)]
    cols: dict[str, list] = {f.name: [] for f in schema}
    for r in rows:
        for name in cols:
            v = r.get(name)
            if name in money and v is not None:
                v = Decimal(int(v)).scaleb(-2)  # cents -> DECIMAL(18,2)
            cols[name].append(v)
    pq.write_table(pa.Table.from_pydict(cols, schema=schema), path)


# --- context ------------------------------------------------------------------
class Context:
    """Simulation clock, per-day RNG, task scheduler, id counters and output sink.

    The RNG for each day is derived from ``(seed, day_index)``, and the
    simulation always replays from the start date, so day D's output is a
    pure function of (seed, D): backfill and incremental runs agree exactly.
    """

    def __init__(self, seed: int, start: date, sink: Sink) -> None:
        self.seed = seed
        self.start = start
        self.sink = sink
        self.today = start
        self.day_index = 0
        self.rng = np.random.default_rng([seed, 0])
        self._tasks: dict[date, list[tuple[Callable[..., None], tuple]]] = defaultdict(list)
        self._counters: dict[str, int] = defaultdict(int)

    def begin_day(self, d: date) -> None:
        self.today = d
        self.day_index = (d - self.start).days
        self.rng = np.random.default_rng([self.seed, self.day_index])

    def next_id(self, prefix: str, width: int = 7) -> str:
        self._counters[prefix] += 1
        return f"{prefix}-{self._counters[prefix]:0{width}d}"

    def schedule(self, when: date, fn: Callable[..., None], *args: Any) -> None:
        """Run ``fn(*args)`` on ``when`` (today or later)."""
        if when < self.today:
            raise ValueError(f"cannot schedule in the past: {when} < {self.today}")
        self._tasks[when].append((fn, args))

    def run_tasks(self) -> None:
        queue = self._tasks.get(self.today, [])
        i = 0
        while i < len(queue):  # tasks may schedule more work for today
            fn, args = queue[i]
            fn(*args)
            i += 1
        self._tasks.pop(self.today, None)

    def emit(self, system: str, table: str, record: dict[str, Any], landing: date | None = None) -> None:
        self.sink.add(system, table, record, landing or self.today)

    def flag_anomaly(
        self,
        anomaly_type: str,
        system: str,
        table: str,
        record_id: str,
        *,
        related: str | None = None,
        event_date: date | None = None,
        amount_cents: int | None = None,
        details: str = "",
        landing: date | None = None,
    ) -> None:
        """Record an injected anomaly in the hidden ground-truth table."""
        self.emit(GROUND_TRUTH, "ground_truth_anomalies", {
            "anomaly_id": self.next_id("ANOM", 5),
            "anomaly_type": anomaly_type,
            "source_system": system,
            "table_name": table,
            "record_id": record_id,
            "related_record_id": related,
            "event_date": event_date or self.today,
            "amount": amount_cents,
            "details": details,
        }, landing)
