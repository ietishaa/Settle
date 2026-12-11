"""Shared helpers for the ML modules: warehouse access, ml schema writes, metrics file."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd

from pipelines.ingest import DEFAULT_DATA_DIR, DEFAULT_DB, connect  # noqa: F401  (re-exported)

METRICS_PATH = DEFAULT_DATA_DIR / "reports" / "ml_metrics.json"
DISCOUNT_RATE = 0.14  # cost of capital = litigation funding facility rate


def df(con: duckdb.DuckDBPyConnection, sql: str, params: list | None = None) -> pd.DataFrame:
    return con.execute(sql, params or []).df()


def write_table(con: duckdb.DuckDBPyConnection, name: str, frame: pd.DataFrame, replace_where: str | None = None) -> None:
    """Write ``frame`` to ``ml.<name>``; create on first write, else delete ``replace_where`` rows and append."""
    con.execute("CREATE SCHEMA IF NOT EXISTS ml")
    con.register("_frame", frame)
    try:
        exists = con.execute("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'ml' "
                             "AND table_name = ?", [name]).fetchall()[0][0]
        if not exists:
            con.execute(f"CREATE TABLE ml.{name} AS SELECT * FROM _frame")
        else:
            if replace_where:
                con.execute(f"DELETE FROM ml.{name} WHERE {replace_where}")
            con.execute(f"INSERT INTO ml.{name} BY NAME SELECT * FROM _frame")
    finally:
        con.unregister("_frame")


def save_metrics(section: str, metrics: dict[str, Any], path: Path = METRICS_PATH) -> Path:
    """Merge ``metrics`` under ``section`` in the shared metrics JSON (used by the README)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(path.read_text()) if path.exists() else {}
    data[section] = {**metrics, "computed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    path.write_text(json.dumps(data, indent=2, default=str))
    return path


def latest_data_date(con: duckdb.DuckDBPyConnection) -> date:
    return con.execute("SELECT max(posted_date) FROM marts.fct_cash").fetchall()[0][0]
