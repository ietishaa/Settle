"""Shared fixtures: one full 2-year backfill per test session, queried with DuckDB."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import duckdb
import pytest

from generators import config as C
from generators.schemas import COLUMNS
from generators.simulation import Simulation, generate
from pipelines.ingest import ingest
from pipelines.transform import run_dbt

BACKFILL_END = C.SIM_START + timedelta(days=C.BACKFILL_DAYS - 1)


@pytest.fixture(scope="session")
def backfill(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Simulation]:
    data_dir = tmp_path_factory.mktemp("backfill")
    sim = generate(BACKFILL_END, C.SIM_START, data_dir)
    return data_dir, sim


@pytest.fixture(scope="session")
def db(backfill: tuple[Path, Simulation]) -> duckdb.DuckDBPyConnection:
    """DuckDB views over every raw table (``<system>__<table>``) plus ``ground_truth``."""
    data_dir, _ = backfill
    con = duckdb.connect()
    con.execute("SET TimeZone = 'UTC'")  # all timestamps are UTC; don't let the host TZ leak in
    for system, table in COLUMNS:
        base = data_dir / "ground_truth" if system == "ground_truth" else data_dir / "raw" / system
        name = "ground_truth" if system == "ground_truth" else f"{system}__{table}"
        con.execute(f"CREATE VIEW {name} AS SELECT * FROM read_parquet('{base}/*/{table}.parquet')")
    return con


@pytest.fixture(scope="session")
def warehouse(backfill, tmp_path_factory):
    """Backfill ingested and built with dbt; returns (db_path, dbt_result)."""
    data_dir, _ = backfill
    db = tmp_path_factory.mktemp("wh") / "warehouse.duckdb"
    ingest(data_dir, db)
    result = run_dbt(["build"], db)
    return db, result
