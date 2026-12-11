"""Integration: ingest the 2-year backfill and run the whole dbt project (models + tests)."""
from __future__ import annotations

import pytest

from pipelines.ingest import connect, ingest
from pipelines.transform import run_dbt


@pytest.fixture(scope="session")
def warehouse(backfill, tmp_path_factory):
    data_dir, _ = backfill
    db = tmp_path_factory.mktemp("wh") / "warehouse.duckdb"
    ingest(data_dir, db)
    result = run_dbt(["build"], db)
    return db, result


def test_dbt_build_succeeds(warehouse):
    _, result = warehouse
    assert result.success
    statuses = {str(r.status) for r in result.result}
    assert "error" not in statuses and "fail" not in statuses


def test_balance_sheet_balances_every_month(warehouse):
    db, _ = warehouse
    con = connect(db)
    rows = con.execute("""
        SELECT period, sum(amount) FILTER (WHERE line_item = 'Total assets')
                     - sum(amount) FILTER (WHERE line_item = 'Total liabilities and equity')
        FROM marts.rpt_balance_sheet GROUP BY 1
    """).fetchall()
    assert len(rows) >= 24 and all(diff == 0 for _, diff in rows)


def test_kpis_cover_every_required_metric(warehouse):
    db, _ = warehouse
    con = connect(db)
    kpis = {k for (k,) in con.execute("SELECT DISTINCT kpi FROM marts.rpt_kpis").fetchall()}
    required = {"revenue", "gross_settlement_volume", "cost_per_signed_case", "client_acquisition_cost",
                "case_cost_recovery_rate_pct", "contribution_margin_pct", "avg_days_to_settlement",
                "pipeline_expected_value", "cash_runway_months", "facility_utilization_pct",
                "dso_settlements_days", "close_cycle_business_days", "pct_records_passing_validation"}
    assert required <= kpis


def test_marts_schema_contains_finance_and_reporting_models(warehouse):
    db, _ = warehouse
    con = connect(db)
    tables = {t for (t,) in con.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'marts'").fetchall()}
    assert {"fct_gl", "fct_cash", "fct_case_economics", "dim_case", "dim_account", "dim_date",
            "rpt_income_statement", "rpt_balance_sheet", "rpt_cash_flow", "rpt_kpis"} <= tables
