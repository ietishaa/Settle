"""Read-only data access for the executive dashboard (marts + audit schemas only)."""
from __future__ import annotations

import os
from pathlib import Path

import duckdb
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
LOCAL_DB = ROOT / "data" / "warehouse.duckdb"   # built by the pipeline; gitignored
DEMO_DB = ROOT / "demo" / "warehouse.duckdb"    # committed snapshot for hosted deploys (dashboard/build_demo_warehouse.py)


def _default_db() -> Path:
    """SETTLE_WAREHOUSE if set, else the local pipeline warehouse, else the committed demo snapshot."""
    if env := os.environ.get("SETTLE_WAREHOUSE"):
        return Path(env)
    return LOCAL_DB if LOCAL_DB.exists() else DEMO_DB


DEFAULT_DB = _default_db()

TORT_ORDER = ["HMESH", "TALC", "HAIR", "EARPL", "AFFF", "HERB"]
# Reference categorical palette, slots 1-6 in fixed order (validated: adjacent CVD dE >= 11.8, normal >= 20.5).
TORT_COLORS = dict(zip(TORT_ORDER, ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17"]))
STAGE_ORDER = ["retained", "records_collection", "filed", "discovery", "settlement_negotiation"]


def connect(db_path: Path | str = DEFAULT_DB) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(str(db_path), read_only=True)
    con.execute("SET TimeZone = 'UTC'")
    return con


def _df(con: duckdb.DuckDBPyConnection, sql: str, params: list | None = None) -> pd.DataFrame:
    return con.execute(sql, params or []).df()


def has_table(con: duckdb.DuckDBPyConnection, schema: str, table: str) -> bool:
    return bool(con.execute("SELECT count(*) FROM information_schema.tables WHERE table_schema = ? AND table_name = ?",
                            [schema, table]).fetchall()[0][0])


def periods(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """Reporting months with whether the close has been posted and whether the month has fully elapsed."""
    return _df(con, """
        SELECT m.period, m.month_end,
               EXISTS (SELECT 1 FROM marts.fct_gl g WHERE g.source = 'CLOSE' AND g.period = m.period) AS is_closed,
               m.month_end < (SELECT max(entry_date) FROM marts.fct_gl) AS is_complete,
               (SELECT max(entry_date) FROM marts.fct_gl) AS data_through
        FROM marts.rpt_months m ORDER BY m.period
    """)


def firm_kpis(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """Firm-level KPIs, one row per period, one column per KPI."""
    df = _df(con, "SELECT period, kpi, value FROM marts.rpt_kpis WHERE dimension = 'firm'")
    return df.pivot(index="period", columns="kpi", values="value").sort_index()


def tort_kpi(con: duckdb.DuckDBPyConnection, kpi: str) -> pd.DataFrame:
    return _df(con, "SELECT period, dimension AS tort_id, value FROM marts.rpt_kpis "
                    "WHERE kpi = ? AND dimension <> 'firm' ORDER BY period, tort_id", [kpi])


def tort_trailing(con: duckdb.DuckDBPyConnection, period: str, months: int = 12) -> pd.DataFrame:
    """Trailing-N-month economics by tort ending at ``period`` (smooths lumpy monthly settlements)."""
    return _df(con, """
        WITH win AS (
            SELECT period FROM marts.rpt_months WHERE period <= ? ORDER BY period DESC LIMIT ?
        ),
        pl AS (
            SELECT g.tort_id,
                   sum(g.natural_amount) FILTER (WHERE g.account_id = '4000') AS revenue,
                   sum(g.natural_amount) FILTER (WHERE g.account_id = '5000') AS referral_fees,
                   sum(g.natural_amount) FILTER (WHERE g.account_id = '5100') AS write_offs,
                   sum(g.natural_amount) FILTER (WHERE g.account_id = '5200') AS marketing
            FROM marts.fct_gl g WHERE g.period IN (SELECT period FROM win) AND g.tort_id IS NOT NULL
            GROUP BY 1
        ),
        signed AS (
            SELECT c.tort_id, count(*) AS signed_cases
            FROM marts.dim_case c WHERE strftime(c.retained_date, '%Y-%m') IN (SELECT period FROM win) GROUP BY 1
        ),
        settled AS (
            SELECT tort_id, avg(days_to_settlement) AS avg_days_to_settlement, count(*) AS settlements
            FROM marts.dim_case WHERE strftime(settlement_agreed_date, '%Y-%m') IN (SELECT period FROM win) GROUP BY 1
        )
        SELECT t.tort_id, t.tort_name, pl.revenue, pl.referral_fees, pl.write_offs, pl.marketing,
               pl.revenue - coalesce(pl.referral_fees, 0) - coalesce(pl.write_offs, 0) - coalesce(pl.marketing, 0)
                   AS contribution,
               (pl.revenue - coalesce(pl.referral_fees, 0) - coalesce(pl.write_offs, 0) - coalesce(pl.marketing, 0))
                   / nullif(pl.revenue, 0) * 100 AS contribution_margin_pct,
               pl.marketing / nullif(s.signed_cases, 0) AS client_acquisition_cost,
               s.signed_cases, st.settlements, st.avg_days_to_settlement
        FROM (SELECT DISTINCT tort_id, tort_name FROM marts.dim_case) t
        LEFT JOIN pl USING (tort_id) LEFT JOIN signed s USING (tort_id) LEFT JOIN settled st USING (tort_id)
        ORDER BY t.tort_id
    """, [period, months])


def income_statement(con: duckdb.DuckDBPyConnection, period: str) -> pd.DataFrame:
    return _df(con, """
        SELECT c.line_item, c.line_type, c.amount AS current_month, p.amount AS prior_month,
               c.amount - p.amount AS change
        FROM marts.rpt_income_statement c
        LEFT JOIN marts.rpt_income_statement p
          ON p.line_item = c.line_item AND p.period = (SELECT max(period) FROM marts.rpt_months WHERE period < ?)
        WHERE c.period = ? AND (c.line_type = 'subtotal' OR c.amount <> 0 OR coalesce(p.amount, 0) <> 0)
        ORDER BY c.line_order
    """, [period, period])


def open_pipeline(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """Open cases and expected net fees by tort and current stage."""
    return _df(con, """
        SELECT tort_id, current_stage AS stage, count(*) AS open_cases, sum(expected_net_fee_open) AS expected_net_fee
        FROM marts.fct_case_economics WHERE is_open AND current_stage <> 'intake'
        GROUP BY 1, 2
    """)


def cash_daily(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """End-of-day operating cash, trust cash and facility balance."""
    return _df(con, """
        WITH days AS (SELECT date_day FROM marts.dim_date
                      WHERE date_day BETWEEN (SELECT min(posted_date) FROM marts.fct_cash)
                                         AND (SELECT max(posted_date) FROM marts.fct_cash)),
             eod AS (SELECT bank_account_type, posted_date, max_by(running_balance, bank_txn_id) AS bal
                     FROM marts.fct_cash GROUP BY 1, 2),
             fac AS (SELECT txn_date, max_by(principal_balance_after, txn_id) AS outstanding
                     FROM staging.stg_litigation_funding__facility_transactions GROUP BY 1)
        SELECT d.date_day,
               (SELECT bal FROM eod WHERE bank_account_type = 'operating' AND posted_date <= d.date_day
                ORDER BY posted_date DESC LIMIT 1) AS operating_cash,
               (SELECT bal FROM eod WHERE bank_account_type = 'iolta_trust' AND posted_date <= d.date_day
                ORDER BY posted_date DESC LIMIT 1) AS trust_cash,
               (SELECT outstanding FROM fac WHERE txn_date <= d.date_day ORDER BY txn_date DESC LIMIT 1)
                   AS facility_outstanding
        FROM days d ORDER BY d.date_day
    """)


def latest_run_id(con: duckdb.DuckDBPyConnection, check_like: str) -> str | None:
    if not has_table(con, "audit", "check_results"):
        return None
    rows = con.execute("SELECT run_id FROM audit.check_results WHERE check_name LIKE ? ORDER BY ts DESC LIMIT 1",
                       [check_like]).fetchall()
    return rows[0][0] if rows else None


def check_results(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    run_id = latest_run_id(con, "gl_debits_equal_credits")
    if run_id is None:
        return pd.DataFrame()
    return _df(con, """
        SELECT r.check_name, r.category, r.status, r.failed_rows, r.total_rows, r.details, r.ts, l.as_of_date
        FROM audit.check_results r LEFT JOIN audit.run_log l USING (run_id)
        WHERE r.run_id = ? ORDER BY CASE r.status WHEN 'fail' THEN 0 WHEN 'error' THEN 0 WHEN 'warn' THEN 1 ELSE 2 END,
                 r.category, r.check_name
    """, [run_id])


def recon_exceptions(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    run_id = latest_run_id(con, "recon_%")
    if run_id is None:
        return pd.DataFrame()
    return _df(con, """
        SELECT recon_name, exception_type, severity, txn_date, bank_account_id, bank_txn_id, journal_id, reference,
               amount_bank, amount_gl, diff, details
        FROM audit.recon_exceptions WHERE run_id = ? ORDER BY severity, txn_date DESC
    """, [run_id])


def anomaly_scores(con: duckdb.DuckDBPyConnection, limit: int = 500) -> pd.DataFrame:
    """Most recent flagged entities from the latest anomaly run (Phase 7), if present."""
    if not has_table(con, "marts", "anomaly_scores") and not has_table(con, "audit", "anomaly_scores"):
        return pd.DataFrame()
    return _df(con, f"""
        SELECT entry_date, predicted_types, entity_type, entity_id, amount, created_by, description, reasons,
               detectors, round(anomaly_score, 3) AS anomaly_score
        FROM audit.anomaly_scores
        WHERE run_id = (SELECT run_id FROM audit.anomaly_scores ORDER BY scored_at DESC LIMIT 1) AND is_flagged
        ORDER BY entry_date DESC NULLS LAST, anomaly_score DESC NULLS LAST LIMIT {int(limit)}
    """)


def anomaly_counts(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """Flag counts by anomaly type for the whole latest run; forest-only outliers count as the review queue."""
    if not has_table(con, "audit", "anomaly_scores"):
        return pd.DataFrame()
    return _df(con, """
        WITH latest AS (SELECT * FROM audit.anomaly_scores
                        WHERE run_id = (SELECT run_id FROM audit.anomaly_scores ORDER BY scored_at DESC LIMIT 1))
        SELECT CASE WHEN t = 'statistical_outlier' THEN 'review queue (forest outlier only)' ELSE t END AS anomaly_type,
               count(*) AS n_flags
        FROM (SELECT unnest(string_split(predicted_types, ', ')) AS t, is_flagged FROM latest)
        WHERE t <> 'statistical_outlier' OR NOT is_flagged
        GROUP BY 1 ORDER BY 2
    """)


def cash_forecast(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """Latest 13-week cash forecast (Phase 6), if present."""
    if not has_table(con, "ml", "cash_forecast"):
        return pd.DataFrame()
    return _df(con, "SELECT * FROM ml.cash_forecast WHERE as_of = (SELECT max(as_of) FROM ml.cash_forecast) "
                    "ORDER BY week_start")


def capital_allocation(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """Latest capital allocation recommendation by tort (Phase 6), if present."""
    if not has_table(con, "ml", "capital_allocation"):
        return pd.DataFrame()
    return _df(con, """
        SELECT tort_id, recommendation, funded_cases, quarterly_run_rate, capital, expected_npv, npv_per_case,
               npv_per_dollar, annualized_return, p_settle, cac, years_to_cash, budget
        FROM ml.capital_allocation WHERE as_of = (SELECT max(as_of) FROM ml.capital_allocation)
        ORDER BY npv_per_dollar DESC
    """)
