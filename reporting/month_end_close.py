"""Automated month-end close package (Excel) built from the marts and audit schema.

Sheets: Summary, Close Checklist, Income Statement, Balance Sheet, Cash Flow,
Trial Balance, KPIs, Close Adjustments, Variance Analysis, Reconciliations,
Data Quality.

For a period whose close entries are not yet posted (the normal state on
business day 1), the package *proposes* the recurring close adjustments from
source data: depreciation and insurance run-rate, facility interest from the
funder's statement, and bank fees from the bank feed. Once the accountants
post the close, the package compares proposed vs posted.

    python -m reporting.month_end_close --period 2026-10
"""
from __future__ import annotations

import argparse
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import duckdb
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from pipelines.ingest import DEFAULT_DATA_DIR, DEFAULT_DB, connect

CLOSE_DIR = DEFAULT_DATA_DIR / "reports" / "close"
MONEY_FMT = '#,##0.00;[Red](#,##0.00)'
PCT_FMT = '0.0%'
HEADER_FILL = PatternFill("solid", fgColor="1F3864")
HEADER_FONT = Font(bold=True, color="FFFFFF")
VARIANCE_THRESHOLD_PCT = 0.15
VARIANCE_THRESHOLD_ABS = 25_000


@dataclass
class Adjustment:
    name: str
    debit_account: str
    credit_account: str
    amount: Decimal
    basis: str
    posted_amount: Decimal | None = None

    @property
    def matches_posted(self) -> bool | None:
        return None if self.posted_amount is None else self.posted_amount == self.amount


@dataclass
class ClosePackage:
    period: str
    path: Path
    status: str  # 'preliminary' (close entries not yet posted) or 'final'
    adjustments: list[Adjustment]
    seconds: float
    business_days_after_month_end: int


# --------------------------------------------------------------------------- queries
def _rows(con: duckdb.DuckDBPyConnection, sql: str, params: list | None = None) -> tuple[list[str], list[tuple]]:
    cur = con.execute(sql, params or [])
    cols = [d[0] for d in cur.description]
    return cols, cur.fetchall()


def _scalar(con: duckdb.DuckDBPyConnection, sql: str, params: list | None = None):
    rows = con.execute(sql, params or []).fetchall()
    return rows[0][0] if rows else None


def _month_end(con: duckdb.DuckDBPyConnection, period: str) -> date:
    return _scalar(con, "SELECT max(date_day) FROM marts.dim_date WHERE period = ?", [period])


def _prior_period(con: duckdb.DuckDBPyConnection, period: str) -> str | None:
    return _scalar(con, "SELECT max(period) FROM marts.rpt_months WHERE period < ?", [period])


def is_closed(con: duckdb.DuckDBPyConnection, period: str) -> bool:
    return bool(_scalar(con, "SELECT count(*) FROM marts.fct_gl WHERE source = 'CLOSE' AND period = ?", [period]))


def propose_adjustments(con: duckdb.DuckDBPyConnection, period: str) -> list[Adjustment]:
    """Recurring close entries computed from source data, compared to posted entries when available."""
    prior = _prior_period(con, period)

    def posted(account: str, p: str | None) -> Decimal | None:
        if p is None:
            return None
        return _scalar(con, "SELECT sum(debit) FROM marts.fct_gl WHERE source = 'CLOSE' AND period = ? "
                            "AND account_id = ?", [p, account])

    dep = posted("6700", prior) or Decimal("0")
    ins = posted("6400", prior) or Decimal("0")
    interest = _scalar(con, "SELECT coalesce(sum(amount), 0) FROM staging.stg_litigation_funding__facility_transactions "
                            "WHERE txn_type = 'interest_charge' AND period = ?", [period])
    fees = dict(con.execute("SELECT gl_account_id, -sum(amount) FROM marts.fct_cash WHERE cash_category = 'bank_fee' "
                            "AND strftime(posted_date, '%Y-%m') = ? GROUP BY 1", [period]).fetchall())
    adjustments = [
        Adjustment("Monthly depreciation", "6700", "1510", dep, f"run-rate from {prior} close"),
        Adjustment("Insurance amortization", "6400", "1300", ins, f"run-rate from {prior} close"),
        Adjustment("Accrue facility interest", "7000", "2400", interest, "funder interest statement"),
        Adjustment("Bank fees - operating", "6800", "1000", fees.get("1000", Decimal("0")), "bank feed"),
        Adjustment("Bank fees - IOLTA trust", "6800", "1010", fees.get("1010", Decimal("0")), "bank feed"),
    ]
    if is_closed(con, period):
        for adj in adjustments:
            adj.posted_amount = _scalar(con, """
                SELECT coalesce(sum(credit), 0) FROM marts.fct_gl
                WHERE source = 'CLOSE' AND period = ? AND account_id = ?""", [period, adj.credit_account])
    return [a for a in adjustments if a.amount or a.posted_amount]


# --------------------------------------------------------------------------- sheets
def _write_table(ws: Worksheet, cols: list[str], rows: list[tuple], start_row: int = 1,
                 money_cols: set[str] | None = None, pct_cols: set[str] | None = None) -> int:
    money_cols, pct_cols = money_cols or set(), pct_cols or set()
    for j, c in enumerate(cols, start=1):
        cell = ws.cell(row=start_row, column=j, value=c.replace("_", " ").title())
        cell.fill, cell.font = HEADER_FILL, HEADER_FONT
        cell.alignment = Alignment(horizontal="center")
    for i, r in enumerate(rows, start=start_row + 1):
        for j, (c, v) in enumerate(zip(cols, r), start=1):
            if isinstance(v, Decimal):
                v = float(v)
            elif isinstance(v, datetime) and v.tzinfo is not None:
                v = v.astimezone(timezone.utc).replace(tzinfo=None)  # Excel has no timezones; values are UTC
            cell = ws.cell(row=i, column=j, value=v)
            if c in money_cols:
                cell.number_format = MONEY_FMT
            elif c in pct_cols:
                cell.number_format = PCT_FMT
    for j, c in enumerate(cols, start=1):
        width = max([len(c)] + [len(f"{r[j - 1]:,.2f}" if isinstance(r[j - 1], (Decimal, float)) else str(r[j - 1]))
                                for r in rows[:200]])
        ws.column_dimensions[get_column_letter(j)].width = min(max(width + 2, 10), 60)
    ws.freeze_panes = ws.cell(row=start_row + 1, column=1)
    return start_row + len(rows) + 1


def _bold_rows(ws: Worksheet, col: int, labels: set[str]) -> None:
    for row in ws.iter_rows(min_row=2):
        if row[col - 1].value in labels:
            for cell in row:
                cell.font = Font(bold=True)


def _income_statement(con, ws: Worksheet, period: str, prior: str | None) -> list[tuple]:
    cols, rows = _rows(con, """
        WITH cur AS (SELECT line_order, line_type, section, line_item, amount FROM marts.rpt_income_statement WHERE period = ?),
             pri AS (SELECT line_item, amount FROM marts.rpt_income_statement WHERE period = ?),
             ytd AS (SELECT line_item, sum(amount) AS amount FROM marts.rpt_income_statement
                     WHERE period BETWEEN substr(?, 1, 4) || '-01' AND ? GROUP BY 1)
        SELECT cur.section, cur.line_item, cur.amount AS current_month, pri.amount AS prior_month,
               cur.amount - coalesce(pri.amount, 0) AS variance,
               (cur.amount - pri.amount) / nullif(abs(pri.amount), 0) AS variance_pct,
               ytd.amount AS year_to_date
        FROM cur LEFT JOIN pri USING (line_item) LEFT JOIN ytd USING (line_item)
        WHERE cur.line_type = 'subtotal' OR cur.amount <> 0 OR coalesce(pri.amount, 0) <> 0
        ORDER BY cur.line_order
    """, [period, prior, period, period])
    _write_table(ws, cols, rows, money_cols={"current_month", "prior_month", "variance", "year_to_date"},
                 pct_cols={"variance_pct"})
    _bold_rows(ws, 1, {"Total"})
    return rows


def _balance_sheet(con, ws: Worksheet, period: str, prior: str | None) -> None:
    cols, rows = _rows(con, """
        SELECT c.section, c.subsection, c.line_item, c.amount AS current_month_end, p.amount AS prior_month_end,
               c.amount - coalesce(p.amount, 0) AS change
        FROM marts.rpt_balance_sheet c
        LEFT JOIN marts.rpt_balance_sheet p ON p.period = ? AND p.line_item = c.line_item
        WHERE c.period = ?
        ORDER BY CASE c.section WHEN 'Assets' THEN 1 WHEN 'Liabilities' THEN 2 WHEN 'Equity' THEN 3 ELSE 4 END,
                 c.account_id NULLS LAST, c.line_item
    """, [prior, period])
    _write_table(ws, cols, rows, money_cols={"current_month_end", "prior_month_end", "change"})
    _bold_rows(ws, 1, {"Total"})


def _simple(con, ws: Worksheet, sql: str, params: list, money: set[str], pct: set[str] | None = None) -> list[tuple]:
    cols, rows = _rows(con, sql, params)
    _write_table(ws, cols, rows, money_cols=money, pct_cols=pct)
    return rows


def _latest_run(con, check_like: str) -> str | None:
    return _scalar(con, "SELECT run_id FROM audit.check_results WHERE check_name LIKE ? ORDER BY ts DESC LIMIT 1",
                   [check_like])


def _has_audit(con) -> bool:
    return bool(_scalar(con, "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'audit' "
                             "AND table_name = 'check_results'"))


def variance_rows(con, period: str) -> list[dict]:
    """Income-statement lines whose month-over-month move exceeds both thresholds."""
    prior = _prior_period(con, period)
    cols, rows = _rows(con, """
        SELECT c.line_item, c.section, c.amount AS current_month, p.amount AS prior_month,
               c.amount - p.amount AS variance, (c.amount - p.amount) / nullif(abs(p.amount), 0) AS variance_pct
        FROM marts.rpt_income_statement c
        JOIN marts.rpt_income_statement p ON p.period = ? AND p.line_item = c.line_item
        WHERE c.period = ? AND abs(c.amount - p.amount) >= ?
          AND (p.amount = 0 OR abs((c.amount - p.amount) / p.amount) >= ?)
        ORDER BY abs(c.amount - p.amount) DESC
    """, [prior, period, VARIANCE_THRESHOLD_ABS, VARIANCE_THRESHOLD_PCT])
    return [dict(zip(cols, r)) for r in rows]


# --------------------------------------------------------------------------- package
def build_close_package(con: duckdb.DuckDBPyConnection, period: str, out_dir: Path = CLOSE_DIR,
                        run_id: str | None = None, generated_on: date | None = None,
                        commentary: str | None = None) -> ClosePackage:
    """Write ``close_package_<period>.xlsx`` and record it in ``audit.close_packages``."""
    t0 = time.perf_counter()
    con.execute("SET TimeZone = 'UTC'")
    prior = _prior_period(con, period)
    month_end = _month_end(con, period)
    closed = is_closed(con, period)
    status = "final" if closed else "preliminary"
    adjustments = propose_adjustments(con, period)
    generated_on = generated_on or datetime.now(timezone.utc).date()
    bdays = _scalar(con, "SELECT count(*) FROM marts.dim_date WHERE date_day > ? AND date_day <= ? AND is_business_day",
                    [month_end, generated_on]) or 0

    wb = Workbook()
    summary = wb.active
    summary.title = "Summary"
    checklist = wb.create_sheet("Close Checklist")
    is_rows = _income_statement(con, wb.create_sheet("Income Statement"), period, prior)
    _balance_sheet(con, wb.create_sheet("Balance Sheet"), period, prior)
    _simple(con, wb.create_sheet("Cash Flow"), """
        SELECT section, line_item, amount FROM marts.rpt_cash_flow WHERE period = ? ORDER BY line_order, line_item
    """, [period], {"amount"})
    tb = _simple(con, wb.create_sheet("Trial Balance"), """
        SELECT a.account_id, a.account_name, a.account_type,
               greatest(sum(g.net_debit), 0) AS debit_balance, greatest(-sum(g.net_debit), 0) AS credit_balance
        FROM marts.fct_gl g JOIN marts.dim_account a USING (account_id)
        WHERE g.entry_date <= ? GROUP BY 1, 2, 3 ORDER BY 1
    """, [month_end], {"debit_balance", "credit_balance"})
    _simple(con, wb.create_sheet("KPIs"), """
        SELECT kpi, dimension, value, unit FROM marts.rpt_kpis WHERE period = ?
        ORDER BY dimension <> 'firm', kpi, dimension
    """, [period], set())

    adj_ws = wb.create_sheet("Close Adjustments")
    adj_rows = [(a.name, a.debit_account, a.credit_account, a.amount, a.basis, a.posted_amount,
                 {None: "not yet posted", True: "matches", False: "differs"}[a.matches_posted]) for a in adjustments]
    _write_table(adj_ws, ["adjustment", "debit_account", "credit_account", "proposed_amount", "basis",
                          "posted_amount", "status"], adj_rows, money_cols={"proposed_amount", "posted_amount"})

    var = variance_rows(con, period)
    var_ws = wb.create_sheet("Variance Analysis")
    end = _write_table(var_ws, ["line_item", "section", "current_month", "prior_month", "variance", "variance_pct"],
                       [tuple(v.values()) for v in var], money_cols={"current_month", "prior_month", "variance"},
                       pct_cols={"variance_pct"})
    if commentary:
        var_ws.cell(row=end + 2, column=1, value="Commentary").font = Font(bold=True)
        for k, para in enumerate(commentary.strip().split("\n"), start=end + 3):
            var_ws.cell(row=k, column=1, value=para)

    audit_ok = _has_audit(con)
    recon_counts: dict[str, int] = {}
    if audit_ok and (recon_run := _latest_run(con, "recon_%")):
        _simple(con, wb.create_sheet("Reconciliations"), """
            SELECT recon_name, exception_type, severity, bank_txn_id, journal_id, reference, bank_account_id,
                   amount_bank, amount_gl, diff, txn_date, details
            FROM audit.recon_exceptions
            WHERE run_id = ? AND txn_date BETWEEN cast(? || '-01' AS date) AND ?
            ORDER BY severity, recon_name, txn_date
        """, [recon_run, period, month_end], {"amount_bank", "amount_gl", "diff"})
        recon_counts = dict(con.execute("""
            SELECT recon_name, count(*) FROM audit.recon_exceptions
            WHERE run_id = ? AND severity = 'exception' AND txn_date BETWEEN cast(? || '-01' AS date) AND ?
            GROUP BY 1""", [recon_run, period, month_end]).fetchall())
    dq_status: dict[str, str] = {}
    if audit_ok and (dq_run := _latest_run(con, "gl_debits_equal_credits")):
        rows = _simple(con, wb.create_sheet("Data Quality"), """
            SELECT check_name, category, status, failed_rows, total_rows, details, ts
            FROM audit.check_results WHERE run_id = ? ORDER BY category, check_name
        """, [dq_run], set())
        dq_status = {r[0]: r[2] for r in rows}

    tb_balanced = sum(r[3] for r in tb) == sum(r[4] for r in tb)
    checks = [
        ("Trial balance in balance", "done" if tb_balanced else "FAILED", f"{len(tb)} accounts"),
        ("Journal entries balance (debits = credits)", dq_status.get("gl_debits_equal_credits", "not run"), "control"),
        ("Source completeness vs manifests", dq_status.get("completeness_vs_manifest", "not run"), "control"),
        ("Bank to GL reconciliation", "done" if audit_ok else "not run",
         f"{recon_counts.get('bank_to_gl', 0)} exceptions in period"),
        ("Settlements to bank reconciliation", "done" if audit_ok else "not run",
         f"{recon_counts.get('settlement_to_bank', 0)} exceptions in period"),
        ("AP subledger to GL reconciliation", "done" if audit_ok else "not run",
         f"{recon_counts.get('ap_to_gl', 0)} exceptions in period"),
        ("Close adjustments", "posted" if closed else "proposed - awaiting posting", f"{len(adjustments)} entries"),
        ("Flux / variance review", "commentary attached" if commentary else "flagged lines listed",
         f"{len(var)} lines over thresholds"),
    ]
    _write_table(checklist, ["task", "status", "detail"], checks)

    net_income = next((r[2] for r in is_rows if r[1] == "Net income"), None)
    revenue = next((r[2] for r in is_rows if r[1] == "Total revenue"), None)
    summary_rows = [
        ("Period", period), ("Month end", month_end), ("Package status", status),
        ("Generated on", generated_on), ("Business days after month end", bdays),
        ("Pipeline run", run_id or "manual"), ("Total revenue", revenue), ("Net income", net_income),
        ("Trial balance in balance", tb_balanced), ("Close adjustments", len(adjustments)),
        ("Variance lines flagged", len(var)),
    ]
    summary.cell(row=1, column=1, value=f"Month-end close package - {period}").font = Font(bold=True, size=14)
    for i, (k, v) in enumerate(summary_rows, start=3):
        summary.cell(row=i, column=1, value=k).font = Font(bold=True)
        cell = summary.cell(row=i, column=2, value=float(v) if isinstance(v, Decimal) else v)
        if isinstance(v, Decimal):
            cell.number_format = MONEY_FMT
    summary.column_dimensions["A"].width = 34
    summary.column_dimensions["B"].width = 40

    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"close_package_{period}.xlsx"
    wb.save(path)
    seconds = time.perf_counter() - t0
    _record(con, period, status, path, run_id, bdays, seconds, adjustments)
    return ClosePackage(period, path, status, adjustments, seconds, bdays)


def _record(con, period, status, path, run_id, bdays, seconds, adjustments) -> None:
    con.execute("CREATE SCHEMA IF NOT EXISTS audit")
    con.execute("""
        CREATE TABLE IF NOT EXISTS audit.close_packages (
            period VARCHAR, status VARCHAR, path VARCHAR, run_id VARCHAR, generated_at TIMESTAMPTZ,
            business_days_after_month_end INTEGER, seconds_to_generate DOUBLE,
            adjustments_proposed INTEGER, adjustments_matching_posted INTEGER)
    """)
    con.execute("INSERT INTO audit.close_packages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [period, status, str(path), run_id, datetime.now(timezone.utc), bdays, seconds, len(adjustments),
                 sum(1 for a in adjustments if a.matches_posted)])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--period", help="YYYY-MM; default: latest fully elapsed month")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--out-dir", type=Path, default=CLOSE_DIR)
    args = ap.parse_args(argv)
    con = connect(args.db)
    period = args.period or _scalar(con, "SELECT max(period) FROM marts.rpt_months "
                                         "WHERE month_end < (SELECT max(entry_date) FROM marts.fct_gl)")
    pkg = build_close_package(con, period, args.out_dir)
    print(f"{pkg.status} close package for {pkg.period} -> {pkg.path} ({pkg.seconds:.1f}s, "
          f"{len(pkg.adjustments)} adjustments)")
    for a in pkg.adjustments:
        print(f"  {a.name:<28} Dr {a.debit_account} / Cr {a.credit_account} {a.amount:>14,.2f}  "
              f"posted={a.posted_amount}  ({a.basis})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
