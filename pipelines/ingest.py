"""Load the raw parquet landing zone into DuckDB, idempotently by landing date.

Each ``<system>/<date>`` partition is fingerprinted (sha256 of its files). New or
changed partitions are replaced (delete that date, insert) inside one
transaction; unchanged ones are skipped; partitions that vanished from disk
are deleted. Re-running never duplicates rows.

    python -m pipelines.ingest                 # incremental
    python -m pipelines.ingest --full-refresh  # reload everything
"""
from __future__ import annotations

import argparse
import hashlib
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import duckdb
import pyarrow as pa

from generators.config import SOURCE_SYSTEMS
from generators.schemas import COLUMNS, arrow_schema

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = ROOT / "data"
DEFAULT_DB = ROOT / "data" / "warehouse.duckdb"
GROUND_TRUTH = "ground_truth"


@dataclass
class IngestResult:
    loaded: dict[str, list[date]] = field(default_factory=dict)
    deleted: dict[str, list[date]] = field(default_factory=dict)
    skipped: int = 0
    rows: int = 0

    @property
    def n_loaded(self) -> int:
        return sum(len(v) for v in self.loaded.values())


def connect(db_path: Path | str = DEFAULT_DB, read_only: bool = False) -> duckdb.DuckDBPyConnection:
    """Open the warehouse with the session pinned to UTC."""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(db_path), read_only=read_only)
    con.execute("SET TimeZone = 'UTC'")
    return con


def _sql_type(t: pa.DataType) -> str:
    if pa.types.is_decimal(t):
        return f"DECIMAL({t.precision},{t.scale})"
    if pa.types.is_timestamp(t):
        return "TIMESTAMPTZ" if t.tz else "TIMESTAMP"
    return {pa.string(): "VARCHAR", pa.int64(): "BIGINT", pa.float64(): "DOUBLE",
            pa.bool_(): "BOOLEAN", pa.date32(): "DATE"}[t]


def target_table(system: str, table: str) -> str:
    return f"{GROUND_TRUTH}.{table}" if system == GROUND_TRUTH else f"raw.{system}__{table}"


def ensure_schema(con: duckdb.DuckDBPyConnection) -> None:
    """Create raw/ground_truth schemas, one typed table per source table, and the ingest log."""
    con.execute("CREATE SCHEMA IF NOT EXISTS raw")
    con.execute(f"CREATE SCHEMA IF NOT EXISTS {GROUND_TRUTH}")
    for system, table in COLUMNS:
        cols = ", ".join(f'"{f.name}" {_sql_type(f.type)}' for f in arrow_schema(system, table))
        con.execute(f"CREATE TABLE IF NOT EXISTS {target_table(system, table)} "
                    f"({cols}, _ingested_at TIMESTAMPTZ DEFAULT current_timestamp)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS raw._ingest_log (
            system VARCHAR, landing_date DATE, fingerprint VARCHAR, row_count BIGINT,
            loaded_at TIMESTAMPTZ DEFAULT current_timestamp,
            PRIMARY KEY (system, landing_date))
    """)


def _fingerprint(part: Path) -> str:
    h = hashlib.sha256()
    for f in sorted(part.iterdir()):
        h.update(f.name.encode())
        h.update(f.read_bytes())
    return h.hexdigest()


def _partitions(data_dir: Path, system: str) -> dict[date, Path]:
    base = data_dir / GROUND_TRUTH if system == GROUND_TRUTH else data_dir / "raw" / system
    if not base.exists():
        return {}
    return {date.fromisoformat(p.name): p for p in base.glob("????-??-??") if p.is_dir()}


def _tables(system: str) -> list[str]:
    return [t for s, t in COLUMNS if s == system]


def _quote_list(items: list[str]) -> str:
    return "[" + ", ".join("'" + s.replace("'", "''") + "'" for s in items) + "]"


def _date_list(dates: list[date]) -> str:
    return ", ".join(f"DATE '{d.isoformat()}'" for d in dates)


def ingest(data_dir: Path = DEFAULT_DATA_DIR, db_path: Path = DEFAULT_DB, *,
           full_refresh: bool = False, con: duckdb.DuckDBPyConnection | None = None) -> IngestResult:
    """Sync the warehouse raw schema with the landing zone; returns what changed."""
    own = con is None
    con = con or connect(db_path)
    result = IngestResult()
    try:
        ensure_schema(con)
        for system in (*SOURCE_SYSTEMS, GROUND_TRUTH):
            _ingest_system(con, Path(data_dir), system, full_refresh, result)
    finally:
        if own:
            con.close()
    return result


def _ingest_system(con: duckdb.DuckDBPyConnection, data_dir: Path, system: str,
                   full_refresh: bool, result: IngestResult) -> None:
    on_disk = _partitions(data_dir, system)
    logged = dict(con.execute("SELECT landing_date, fingerprint FROM raw._ingest_log WHERE system = ?",
                              [system]).fetchall())
    prints = {d: _fingerprint(p) for d, p in on_disk.items()}
    changed = sorted(d for d in on_disk if full_refresh or logged.get(d) != prints[d])
    vanished = sorted(d for d in logged if d not in on_disk)
    result.skipped += len(on_disk) - len(changed)
    if not changed and not vanished:
        return

    con.execute("BEGIN TRANSACTION")
    try:
        stale = changed + vanished
        for table in _tables(system):
            con.execute(f"DELETE FROM {target_table(system, table)} WHERE _landing_date IN ({_date_list(stale)})")
            files = [str(on_disk[d] / f"{table}.parquet") for d in changed
                     if (on_disk[d] / f"{table}.parquet").exists()]
            if files:
                n = con.execute(f"INSERT INTO {target_table(system, table)} BY NAME "
                                f"SELECT * FROM read_parquet({_quote_list(files)})").fetchone()[0]
                result.rows += n
        con.execute(f"DELETE FROM raw._ingest_log WHERE system = ? AND landing_date IN ({_date_list(stale)})",
                    [system])
        if changed:
            counts = _row_counts(con, system, changed)
            con.executemany("INSERT INTO raw._ingest_log (system, landing_date, fingerprint, row_count) "
                            "VALUES (?, ?, ?, ?)",
                            [(system, d, prints[d], counts.get(d, 0)) for d in changed])
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    if changed:
        result.loaded[system] = changed
    if vanished:
        result.deleted[system] = vanished


def _row_counts(con: duckdb.DuckDBPyConnection, system: str, dates: list[date]) -> dict[date, int]:
    union = " UNION ALL ".join(
        f"SELECT _landing_date FROM {target_table(system, t)} WHERE _landing_date IN ({_date_list(dates)})"
        for t in _tables(system))
    return dict(con.execute(f"SELECT _landing_date, count(*) FROM ({union}) GROUP BY 1").fetchall())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--full-refresh", action="store_true")
    args = ap.parse_args(argv)
    t0 = time.perf_counter()
    r = ingest(args.data_dir, args.db, full_refresh=args.full_refresh)
    print(f"Ingested {r.n_loaded} partitions ({r.rows:,} rows), skipped {r.skipped} unchanged, "
          f"deleted {sum(len(v) for v in r.deleted.values())} vanished in {time.perf_counter() - t0:.1f}s -> {args.db}")
    for system, dates in r.loaded.items():
        print(f"  {system:<20} {len(dates):>4} partitions  {dates[0]} .. {dates[-1]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
