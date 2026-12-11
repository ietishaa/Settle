"""Phase 4: daily pipeline end to end, and the automated month-end close package."""
from __future__ import annotations

import shutil
from datetime import timedelta

import pytest
from openpyxl import load_workbook

from pipelines.daily_flow import PipelineConfig, run_pipeline
from pipelines.ingest import connect
from reporting.month_end_close import build_close_package, propose_adjustments
from tests.conftest import BACKFILL_END

NEXT_DAY = BACKFILL_END + timedelta(days=1)


@pytest.fixture(scope="module")
def pipeline_run(backfill, tmp_path_factory):
    src, _ = backfill
    data_dir = tmp_path_factory.mktemp("pipe") / "data"
    shutil.copytree(src / "raw", data_dir / "raw")
    shutil.copytree(src / "ground_truth", data_dir / "ground_truth")
    cfg = PipelineConfig(data_dir, data_dir / "warehouse.duckdb", NEXT_DAY)
    return cfg, run_pipeline(cfg)


def test_pipeline_runs_every_step_and_succeeds(pipeline_run):
    cfg, res = pipeline_run
    assert res.status == "success" and res.as_of == NEXT_DAY
    assert list(res.steps) == ["generate", "ingest", "dbt_run", "dbt_test", "controls", "recon", "anomalies",
                                 "forecasts", "reports"]
    assert (cfg.data_dir / "raw" / "bank_feed" / NEXT_DAY.isoformat()).exists()


def test_run_is_audited(pipeline_run):
    cfg, res = pipeline_run
    con = connect(cfg.db_path)
    try:
        assert con.execute("SELECT status FROM audit.run_log WHERE run_id = ?", [res.run_id]).fetchall() == [("success",)]
        checks = {c for (c,) in con.execute("SELECT check_name FROM audit.check_results WHERE run_id = ?",
                                            [res.run_id]).fetchall()}
        assert {"dbt_tests", "gl_debits_equal_credits", "recon_bank_to_gl"} <= checks
    finally:
        con.close()


def test_close_packages_built_for_elapsed_months(pipeline_run):
    cfg, res = pipeline_run
    built = res.steps["reports"]
    assert f"{BACKFILL_END:%Y-%m}:preliminary" in built
    wb = load_workbook(cfg.report_dir / "close" / f"close_package_{BACKFILL_END:%Y-%m}.xlsx")
    assert {"Summary", "Close Checklist", "Income Statement", "Balance Sheet", "Cash Flow", "Trial Balance",
            "KPIs", "Close Adjustments", "Variance Analysis", "Reconciliations", "Data Quality"} <= set(wb.sheetnames)
    tb = list(wb["Trial Balance"].iter_rows(min_row=2, values_only=True))
    assert round(sum(r[3] for r in tb), 2) == round(sum(r[4] for r in tb), 2)
    con = connect(cfg.db_path)
    try:  # the preliminary package lands on the first business day after month end
        bdays = con.execute("SELECT business_days_after_month_end FROM audit.close_packages WHERE period = ?",
                            [f"{BACKFILL_END:%Y-%m}"]).fetchall()
    finally:
        con.close()
    assert bdays == [(1,)]
    cells = " ".join(str(v) for row in wb["Variance Analysis"].iter_rows(values_only=True) for v in row if v)
    assert "versus" in cells  # variance commentary (template offline) is attached


def test_rerunning_same_day_is_a_no_op_for_data(pipeline_run):
    cfg, _ = pipeline_run
    con = connect(cfg.db_path)
    before = con.execute("SELECT count(*) FROM raw.accounting_ledger__gl_journal_lines").fetchall()[0][0]
    con.close()
    res = run_pipeline(cfg)
    assert res.status == "success" and res.steps["ingest"]["partitions_loaded"] == 0
    con = connect(cfg.db_path)
    try:
        assert con.execute("SELECT count(*) FROM raw.accounting_ledger__gl_journal_lines").fetchall()[0][0] == before
    finally:
        con.close()


def test_proposed_close_adjustments_match_posted_entries(warehouse):
    """Automation check: proposals from source data equal what accountants actually posted."""
    db, _ = warehouse
    con = connect(db)
    periods = [p for (p,) in con.execute(
        "SELECT DISTINCT period FROM marts.fct_gl WHERE source = 'CLOSE' ORDER BY 1").fetchall()][1:]
    compared = matched = 0
    for p in periods:
        for adj in propose_adjustments(con, p):
            compared += 1
            matched += bool(adj.matches_posted)
    assert compared > 50 and matched / compared >= 0.95


def test_close_package_records_audit_row(warehouse, tmp_path):
    db, _ = warehouse
    con = connect(db)
    pkg = build_close_package(con, "2026-06", tmp_path)
    assert pkg.status == "final" and pkg.path.exists()
    row = con.execute("SELECT status, adjustments_proposed FROM audit.close_packages WHERE period = '2026-06' "
                      "ORDER BY generated_at DESC LIMIT 1").fetchall()
    assert row == [("final", len(pkg.adjustments))]
