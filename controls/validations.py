"""Data validation controls: freshness, completeness, double-entry, referential integrity and policy rules.

Each check returns a :class:`CheckResult` with the failing record ids, so
results can be audited and scored against the hidden ground truth.
Critical checks fail the run; the rest raise warnings for review.
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Callable

import duckdb

from controls.audit_log import FAIL, PASS, WARN, CheckResult, record_check
from generators.config import SOURCE_SYSTEMS

APPROVED_MANUAL_PREPARERS = ("mchen", "aokafor", "jlindqvist")
MANUAL_REVIEW_THRESHOLD = 250_000
MAX_LANDING_LAG_DAYS = 2
# Records delivered in the initial historical (migration) load are history, not late data.
INITIAL_LOAD = "(SELECT min(landing_date) FROM raw._ingest_log)"


def _status(n_failed: int, critical: bool) -> str:
    if n_failed == 0:
        return PASS
    return FAIL if critical else WARN


def sql_check(con: duckdb.DuckDBPyConnection, name: str, category: str, failures_sql: str,
              total_sql: str, *, critical: bool = False, details: str = "") -> CheckResult:
    """Run a check whose ``failures_sql`` returns (record_id, reason) rows."""
    failures = [(str(r), str(why)) for r, why in con.execute(failures_sql).fetchall()]
    total = con.execute(total_sql).fetchone()[0]
    return CheckResult(name, category, _status(len(failures), critical), len(failures), total, details, failures)


# --------------------------------------------------------------------------- freshness & completeness
def check_freshness(con: duckdb.DuckDBPyConnection, as_of: date) -> CheckResult:
    rows = con.execute("SELECT system, max(landing_date) FROM raw._ingest_log GROUP BY 1").fetchall()
    latest = dict(rows)
    failures = [(s, f"latest partition {latest.get(s)} < expected {as_of}")
                for s in SOURCE_SYSTEMS if latest.get(s) is None or latest[s] < as_of]
    return CheckResult("freshness_source_systems", "freshness", _status(len(failures), True), len(failures),
                       len(SOURCE_SYSTEMS), f"expected partitions through {as_of}", failures)


def check_completeness(con: duckdb.DuckDBPyConnection, data_dir: Path) -> CheckResult:
    """Row counts in the warehouse equal the counts each source declared in its manifest."""
    failures: list[tuple[str, str]] = []
    total = 0
    for system in SOURCE_SYSTEMS:
        loaded: dict[tuple[str, str], int] = {}
        for (table,) in con.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'raw' "
                                    "AND table_name LIKE ?", [f"{system}__%"]).fetchall():
            for d, n in con.execute(f"SELECT _landing_date, count(*) FROM raw.{table} GROUP BY 1").fetchall():
                loaded[(d.isoformat(), table.split("__", 1)[1])] = n
        for manifest in sorted((data_dir / "raw" / system).glob("*/_manifest.json")):
            m = json.loads(manifest.read_text())
            for table, expected in m["row_counts"].items():
                total += 1
                got = loaded.get((m["landing_date"], table), 0)
                if got != expected:
                    failures.append((f"{system}/{m['landing_date']}/{table}", f"manifest {expected} vs loaded {got}"))
    return CheckResult("completeness_vs_manifest", "completeness", _status(len(failures), True), len(failures),
                       total, "warehouse row counts match source manifests", failures)


# --------------------------------------------------------------------------- SQL checks
SQL_CHECKS: list[tuple[str, str, bool, str, str]] = [
    # (name, category, critical, failures_sql, total_sql)
    ("gl_debits_equal_credits", "double_entry", True, """
        SELECT journal_id, 'debits ' || sum(debit) || ' <> credits ' || sum(credit)
        FROM staging.stg_accounting_ledger__journal_lines GROUP BY 1 HAVING sum(debit) <> sum(credit)""",
     "SELECT count(DISTINCT journal_id) FROM staging.stg_accounting_ledger__journal_lines"),
    ("gl_trial_balance_zero", "double_entry", True, """
        SELECT 'trial_balance', 'net ' || sum(net_debit) FROM staging.stg_accounting_ledger__journal_lines
        HAVING sum(net_debit) <> 0""",
     "SELECT 1"),
    ("ri_gl_lines_have_header", "referential_integrity", True, """
        SELECT DISTINCT l.journal_id, 'line without journal header' FROM staging.stg_accounting_ledger__journal_lines l
        LEFT JOIN staging.stg_accounting_ledger__journal_entries e USING (journal_id) WHERE e.journal_id IS NULL""",
     "SELECT count(DISTINCT journal_id) FROM staging.stg_accounting_ledger__journal_lines"),
    ("ri_gl_case_exists", "referential_integrity", False, """
        SELECT DISTINCT l.journal_id, 'unknown case ' || l.case_id FROM staging.stg_accounting_ledger__journal_lines l
        LEFT JOIN staging.stg_case_management__cases c USING (case_id)
        WHERE l.case_id IS NOT NULL AND c.case_id IS NULL""",
     "SELECT count(*) FROM staging.stg_accounting_ledger__journal_lines WHERE case_id IS NOT NULL"),
    ("ri_payment_invoice_exists", "referential_integrity", False, """
        SELECT p.payment_id, 'unknown invoice ' || p.invoice_id FROM staging.stg_accounting_ledger__ap_payments p
        LEFT JOIN staging.stg_accounting_ledger__ap_invoices i USING (invoice_id) WHERE i.invoice_id IS NULL""",
     "SELECT count(*) FROM staging.stg_accounting_ledger__ap_payments"),
    ("ri_settlement_case_exists", "referential_integrity", False, """
        SELECT s.settlement_id, 'unknown case ' || s.case_id FROM staging.stg_case_management__settlements s
        LEFT JOIN staging.stg_case_management__cases c USING (case_id) WHERE c.case_id IS NULL""",
     "SELECT count(*) FROM staging.stg_case_management__settlements"),
    ("ri_stage_event_case_exists", "referential_integrity", False, """
        SELECT e.event_id, 'unknown case ' || e.case_id FROM staging.stg_case_management__case_stage_events e
        LEFT JOIN staging.stg_case_management__cases c USING (case_id) WHERE c.case_id IS NULL""",
     "SELECT count(*) FROM staging.stg_case_management__case_stage_events"),
    ("required_case_id_on_case_costs", "completeness", False, """
        SELECT i.invoice_id, 'case-cost vendor ' || v.vendor_name || ' invoice has no case_id'
        FROM staging.stg_accounting_ledger__ap_invoices i JOIN staging.stg_accounting_ledger__vendors v USING (vendor_id)
        WHERE v.default_account_id = '1200' AND i.case_id IS NULL""",
     """SELECT count(*) FROM staging.stg_accounting_ledger__ap_invoices i
        JOIN staging.stg_accounting_ledger__vendors v USING (vendor_id) WHERE v.default_account_id = '1200'"""),
    ("account_coding_matches_vendor", "coding", False, """
        SELECT i.invoice_id, 'coded ' || i.account_id || ', vendor default ' || v.default_account_id
        FROM staging.stg_accounting_ledger__ap_invoices i JOIN staging.stg_accounting_ledger__vendors v USING (vendor_id)
        WHERE i.account_id <> v.default_account_id""",
     "SELECT count(*) FROM staging.stg_accounting_ledger__ap_invoices"),
    ("duplicate_vendor_payment", "payments", False, """
        SELECT payment_id, 'invoice ' || invoice_id || ' already paid' FROM (
            SELECT *, row_number() OVER (PARTITION BY invoice_id ORDER BY payment_date, payment_id) AS n
            FROM staging.stg_accounting_ledger__ap_payments) WHERE n > 1""",
     "SELECT count(*) FROM staging.stg_accounting_ledger__ap_payments"),
    ("late_arriving_records", "freshness", False, f"""
        SELECT event_id, 'stage event landed ' || landing_lag_days || ' days late'
        FROM staging.stg_case_management__case_stage_events
        WHERE landing_lag_days > {MAX_LANDING_LAG_DAYS} AND landed_date > {INITIAL_LOAD}
        UNION ALL
        SELECT invoice_id, 'invoice landed ' || landing_lag_days || ' days late'
        FROM staging.stg_accounting_ledger__ap_invoices
        WHERE landing_lag_days > {MAX_LANDING_LAG_DAYS} AND landed_date > {INITIAL_LOAD}""",
     """SELECT (SELECT count(*) FROM staging.stg_case_management__case_stage_events)
             + (SELECT count(*) FROM staging.stg_accounting_ledger__ap_invoices)"""),
    ("manual_je_policy", "journal_entry_policy", False, f"""
        SELECT e.journal_id,
               concat_ws('; ',
                   CASE WHEN e.created_by NOT IN {APPROVED_MANUAL_PREPARERS} THEN 'unapproved preparer ' || e.created_by END,
                   CASE WHEN hour(e.posted_at) < 12 THEN 'posted off-hours' END,
                   CASE WHEN dayofweek(e.posted_at) IN (0, 6) THEN 'posted on weekend' END,
                   CASE WHEN t.amount >= {MANUAL_REVIEW_THRESHOLD} THEN 'over review threshold' END)
        FROM staging.stg_accounting_ledger__journal_entries e
        JOIN (SELECT journal_id, sum(debit) AS amount FROM staging.stg_accounting_ledger__journal_lines GROUP BY 1) t
          USING (journal_id)
        WHERE e.created_by NOT LIKE 'svc_%'
          AND (e.created_by NOT IN {APPROVED_MANUAL_PREPARERS} OR hour(e.posted_at) < 12
               OR dayofweek(e.posted_at) IN (0, 6) OR t.amount >= {MANUAL_REVIEW_THRESHOLD})""",
     "SELECT count(*) FROM staging.stg_accounting_ledger__journal_entries WHERE created_by NOT LIKE 'svc_%'"),
    ("negative_case_cost_balance", "subledger", False, """
        SELECT case_id, 'client cost receivable balance ' || sum(net_debit)
        FROM staging.stg_accounting_ledger__journal_lines
        WHERE account_id = '1200' AND case_id IS NOT NULL GROUP BY 1 HAVING sum(net_debit) < 0""",
     "SELECT count(DISTINCT case_id) FROM staging.stg_accounting_ledger__journal_lines WHERE account_id = '1200'"),
]


def run_validations(con: duckdb.DuckDBPyConnection, run_id: str, as_of: date,
                    data_dir: Path) -> list[CheckResult]:
    """Run every validation, write each to audit.check_results, return the results."""
    con.execute("SET TimeZone = 'UTC'")
    checks: list[Callable[[], CheckResult]] = [
        lambda: check_freshness(con, as_of),
        lambda: check_completeness(con, Path(data_dir)),
        *[(lambda c=c: sql_check(con, c[0], c[1], c[3], c[4], critical=c[2])) for c in SQL_CHECKS],
    ]
    return [record_check(con, run_id, check()) for check in checks]
