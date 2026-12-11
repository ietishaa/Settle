"""Ingest: idempotent by landing date, mirrors the landing zone exactly."""
from __future__ import annotations

import shutil
from datetime import timedelta

import pyarrow.parquet as pq
import pytest

from generators import config as C
from generators.simulation import generate
from pipelines.ingest import connect, ingest

END = C.SIM_START + timedelta(days=20)


@pytest.fixture()
def small(tmp_path):
    generate(END, C.SIM_START, tmp_path / "data")
    return tmp_path / "data", tmp_path / "wh.duckdb"


def _count(db, table: str) -> int:
    con = connect(db, read_only=True)
    try:
        return con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    finally:
        con.close()


def _parquet_rows(data_dir, system, table) -> int:
    return sum(pq.read_metadata(f).num_rows for f in (data_dir / "raw" / system).glob(f"*/{table}.parquet"))


def test_ingest_loads_every_row(small):
    data_dir, db = small
    r = ingest(data_dir, db)
    assert r.n_loaded == 21 * 4 + len(list((data_dir / "ground_truth").iterdir()))
    for system, table in [("accounting_ledger", "gl_journal_lines"), ("bank_feed", "bank_transactions"),
                          ("case_management", "cases")]:
        assert _count(db, f"raw.{system}__{table}") == _parquet_rows(data_dir, system, table)


def test_rerun_is_a_no_op(small):
    data_dir, db = small
    ingest(data_dir, db)
    before = _count(db, "raw.accounting_ledger__gl_journal_lines")
    r = ingest(data_dir, db)
    assert r.n_loaded == 0 and r.rows == 0
    assert _count(db, "raw.accounting_ledger__gl_journal_lines") == before


def test_full_refresh_does_not_duplicate(small):
    data_dir, db = small
    ingest(data_dir, db)
    before = _count(db, "raw.case_management__case_stage_events")
    ingest(data_dir, db, full_refresh=True)
    assert _count(db, "raw.case_management__case_stage_events") == before


def test_changed_partition_is_replaced_and_vanished_partition_removed(small):
    data_dir, db = small
    ingest(data_dir, db)
    before = _count(db, "raw.case_management__cases")
    last = data_dir / "raw" / "case_management" / END.isoformat()
    n_last = pq.read_metadata(last / "cases.parquet").num_rows
    shutil.rmtree(last)
    r = ingest(data_dir, db)
    assert r.deleted == {"case_management": [END]}
    assert _count(db, "raw.case_management__cases") == before - n_last
    generate(END, END, data_dir)  # re-land the day
    r = ingest(data_dir, db)
    assert r.loaded["case_management"] == [END]
    assert _count(db, "raw.case_management__cases") == before


def test_session_is_utc(small):
    _, db = small
    con = connect(db)
    assert con.execute("SELECT current_setting('TimeZone')").fetchone()[0] == "UTC"
