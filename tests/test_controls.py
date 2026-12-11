"""Phase 3 controls: audit log, validations, reconciliation, and catch rate vs ground truth."""
from __future__ import annotations

import duckdb
import pytest

from controls.audit_log import FAIL, PASS, finish_run, start_run
from controls.evaluate import catch_rates, check_precision
from controls.run_controls import latest_as_of, run_controls
from controls.validations import SQL_CHECKS, sql_check
from pipelines.ingest import connect


@pytest.fixture(scope="module")
def controls_run(warehouse, backfill, tmp_path_factory):
    db, _ = warehouse
    data_dir, _ = backfill
    con = connect(db)
    as_of = latest_as_of(con)
    run_id = start_run(con, "controls_test", as_of)
    report = run_controls(con, run_id, as_of, data_dir, tmp_path_factory.mktemp("reports"))
    finish_run(con, run_id, "success")
    return con, report


def test_run_log_and_check_results_written(controls_run):
    con, report = controls_run
    status = con.execute("SELECT status FROM audit.run_log WHERE run_id = ?", [report.run_id]).fetchall()
    assert status == [("success",)]
    n = con.execute("SELECT count(*) FROM audit.check_results WHERE run_id = ?", [report.run_id]).fetchall()[0][0]
    assert n == len(report.checks) >= 15
    cols = {c for (c,) in con.execute("SELECT column_name FROM information_schema.columns "
                                     "WHERE table_schema = 'audit' AND table_name = 'check_results'").fetchall()}
    assert {"run_id", "check_name", "status", "failed_rows", "ts"} <= cols


def test_critical_checks_pass_on_clean_double_entry(controls_run):
    _, report = controls_run
    assert report.critical_failures == []
    by_name = {c.check_name: c for c in report.checks}
    for name in ("gl_debits_equal_credits", "gl_trial_balance_zero", "completeness_vs_manifest",
                 "freshness_source_systems"):
        assert by_name[name].status == PASS


def test_every_injected_anomaly_type_is_caught(controls_run):
    con, report = controls_run
    any_control = {r.anomaly_type: r.recall for r in catch_rates(con, report.run_id) if r.check_name == "ANY CONTROL"}
    assert len(any_control) == 6
    assert all(recall >= 0.95 for recall in any_control.values()), any_control


@pytest.mark.parametrize("check, anomaly", [
    ("duplicate_vendor_payment", "duplicate_vendor_payment"),
    ("required_case_id_on_case_costs", "missing_case_id"),
    ("account_coding_matches_vendor", "miscoded_account"),
    ("late_arriving_records", "late_arriving_record"),
    ("manual_je_policy", "unusual_journal_entry"),
    ("recon_bank_to_gl", "unmatched_bank_deposit"),
])
def test_dedicated_check_recall(controls_run, check, anomaly):
    con, report = controls_run
    rates = {(r.check_name, r.anomaly_type): r.recall for r in catch_rates(con, report.run_id)}
    assert rates[(check, anomaly)] >= 0.95


def test_dedicated_checks_are_precise(controls_run):
    con, report = controls_run
    precision = {c: p for c, _, _, p in check_precision(con, report.run_id)}
    for check in ("duplicate_vendor_payment", "required_case_id_on_case_costs", "account_coding_matches_vendor",
                  "late_arriving_records", "recon_bank_to_gl"):
        assert precision[check] >= 0.9, check


def test_bank_reconciliation_matches_almost_everything(controls_run):
    con, report = controls_run
    bank = next(c for c in report.checks if c.check_name == "recon_bank_to_gl")
    assert bank.failed_rows / bank.total_rows < 0.01
    stored = con.execute("SELECT count(*) FROM audit.recon_exceptions WHERE run_id = ?", [report.run_id]).fetchall()
    assert stored[0][0] == len(report.exceptions)


def test_exception_report_exported(controls_run, tmp_path_factory):
    _, report = controls_run
    reports = list(tmp_path_factory.getbasetemp().rglob(f"recon_exceptions_{report.as_of}.csv"))
    assert reports and reports[0].read_text().count("\n") == len(report.exceptions) + 1


def test_unbalanced_entry_fails_critical_check():
    con = duckdb.connect()
    con.execute("CREATE SCHEMA staging")
    con.execute("CREATE TABLE staging.stg_accounting_ledger__journal_lines AS SELECT * FROM (VALUES "
                "('JE-1', 100.00, 0.00), ('JE-1', 0.00, 100.00), ('JE-2', 50.00, 0.00), ('JE-2', 0.00, 49.99)) "
                "t(journal_id, debit, credit)")
    name, cat, critical, failures_sql, total_sql = next(c for c in SQL_CHECKS if c[0] == "gl_debits_equal_credits")
    result = sql_check(con, name, cat, failures_sql, total_sql, critical=critical)
    assert result.status == FAIL and [r for r, _ in result.failures] == ["JE-2"] and result.total_rows == 2
