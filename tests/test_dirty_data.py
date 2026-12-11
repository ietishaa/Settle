"""Injected dirty data: every ground-truth row points at a real, actually-dirty record."""
from __future__ import annotations

from generators.accounting_ledger import UNUSUAL_USERS

ANOMALY_TYPES = {
    "late_arriving_record", "missing_case_id", "miscoded_account",
    "duplicate_vendor_payment", "unmatched_bank_deposit", "unusual_journal_entry",
}
ID_COLUMN = {
    "ap_invoices": ("accounting_ledger__ap_invoices", "invoice_id"),
    "ap_payments": ("accounting_ledger__ap_payments", "payment_id"),
    "gl_journal_entries": ("accounting_ledger__gl_journal_entries", "journal_id"),
    "case_stage_events": ("case_management__case_stage_events", "event_id"),
    "bank_transactions": ("bank_feed__bank_transactions", "bank_txn_id"),
}


def _rate(db, numerator_sql: str, denominator_sql: str) -> float:
    n, d = db.execute(f"SELECT ({numerator_sql}), ({denominator_sql})").fetchone()
    return n / d


def test_all_anomaly_types_present(db):
    types = {t for (t,) in db.execute("SELECT DISTINCT anomaly_type FROM ground_truth").fetchall()}
    assert types == ANOMALY_TYPES


def test_every_ground_truth_row_references_an_existing_record(db):
    for table, (view, col) in ID_COLUMN.items():
        missing = db.execute(f"""
            SELECT count(*) FROM ground_truth g
            WHERE g.table_name = '{table}' AND NOT EXISTS (SELECT 1 FROM {view} r WHERE r.{col} = g.record_id)
        """).fetchone()[0]
        assert missing == 0, table
    tables = {t for (t,) in db.execute("SELECT DISTINCT table_name FROM ground_truth").fetchall()}
    assert tables <= ID_COLUMN.keys()


def test_dirty_rates_are_roughly_one_to_three_percent(db):
    gt = "SELECT count(*) FROM ground_truth WHERE anomaly_type = "
    rates = {
        "duplicate_payment": _rate(db, gt + "'duplicate_vendor_payment'",
                                   "SELECT count(*) FROM accounting_ledger__ap_payments"),
        "missing_case_id": _rate(db, gt + "'missing_case_id'", """
            SELECT count(*) FROM accounting_ledger__ap_invoices i JOIN accounting_ledger__vendors v USING (vendor_id)
            WHERE v.default_account_id = '1200'"""),
        "miscoded": _rate(db, gt + "'miscoded_account'", "SELECT count(*) FROM accounting_ledger__ap_invoices"),
        "late_stage_events": _rate(db, gt + "'late_arriving_record' AND table_name = 'case_stage_events'",
                                   "SELECT count(*) FROM case_management__case_stage_events"),
    }
    for name, r in rates.items():
        assert 0.003 <= r <= 0.03, f"{name}: {r:.4f}"
    n_unusual = db.execute(gt + "'unusual_journal_entry'").fetchone()[0]
    assert 5 <= n_unusual <= 40


def test_duplicate_payments_pay_the_same_invoice_twice(db):
    rows = db.execute("""
        SELECT g.record_id, count(p2.payment_id) AS n_payments
        FROM ground_truth g
        JOIN accounting_ledger__ap_payments p ON p.payment_id = g.record_id
        JOIN accounting_ledger__ap_payments p2 ON p2.invoice_id = p.invoice_id
        WHERE g.anomaly_type = 'duplicate_vendor_payment'
        GROUP BY 1
    """).fetchall()
    assert rows and all(n >= 2 for _, n in rows)
    clean_dupes = db.execute("""
        SELECT count(*) FROM (
          SELECT invoice_id FROM accounting_ledger__ap_payments GROUP BY 1 HAVING count(*) > 1) d
        WHERE NOT EXISTS (
          SELECT 1 FROM ground_truth g JOIN accounting_ledger__ap_payments p ON p.payment_id = g.record_id
          WHERE p.invoice_id = d.invoice_id)
    """).fetchone()[0]
    assert clean_dupes == 0, "every double-paid invoice must be in ground truth"


def test_missing_case_id_invoices_have_null_case_id_on_invoice_and_gl(db):
    bad = db.execute("""
        SELECT count(*) FROM ground_truth g
        JOIN accounting_ledger__ap_invoices i ON i.invoice_id = g.record_id
        JOIN accounting_ledger__gl_journal_lines l ON l.journal_id = i.journal_id
        WHERE g.anomaly_type = 'missing_case_id' AND (i.case_id IS NOT NULL OR l.case_id IS NOT NULL)
    """).fetchone()[0]
    assert bad == 0
    unflagged = db.execute("""
        SELECT count(*) FROM accounting_ledger__ap_invoices i JOIN accounting_ledger__vendors v USING (vendor_id)
        WHERE v.default_account_id = '1200' AND i.case_id IS NULL
          AND i.invoice_id NOT IN (SELECT record_id FROM ground_truth WHERE anomaly_type = 'missing_case_id')
    """).fetchone()[0]
    assert unflagged == 0


def test_miscoded_invoices_differ_from_vendor_default_account(db):
    bad = db.execute("""
        SELECT count(*) FROM ground_truth g
        JOIN accounting_ledger__ap_invoices i ON i.invoice_id = g.record_id
        JOIN accounting_ledger__vendors v USING (vendor_id)
        WHERE g.anomaly_type = 'miscoded_account' AND i.account_id = v.default_account_id
    """).fetchone()[0]
    assert bad == 0
    unflagged = db.execute("""
        SELECT count(*) FROM accounting_ledger__ap_invoices i JOIN accounting_ledger__vendors v USING (vendor_id)
        WHERE i.account_id <> v.default_account_id
          AND i.invoice_id NOT IN (SELECT record_id FROM ground_truth WHERE anomaly_type = 'miscoded_account')
    """).fetchone()[0]
    assert unflagged == 0


def test_late_records_land_after_their_business_date(db):
    bad = db.execute("""
        SELECT count(*) FROM ground_truth g
        LEFT JOIN case_management__case_stage_events e ON e.event_id = g.record_id
        LEFT JOIN accounting_ledger__ap_invoices i ON i.invoice_id = g.record_id
        WHERE g.anomaly_type = 'late_arriving_record'
          AND coalesce(e._landing_date - e.event_date, i._landing_date - i.invoice_date) < 3
    """).fetchone()[0]
    assert bad == 0


def test_unusual_entries_are_large_manual_and_off_hours(db):
    rows = db.execute("""
        SELECT e.source, e.created_by, hour(e.posted_at), sum(l.debit)
        FROM ground_truth g
        JOIN accounting_ledger__gl_journal_entries e ON e.journal_id = g.record_id
        JOIN accounting_ledger__gl_journal_lines l USING (journal_id)
        WHERE g.anomaly_type = 'unusual_journal_entry'
        GROUP BY ALL
    """).fetchall()
    assert rows
    for source, user, hour, amount in rows:
        assert source == "MANUAL" and user in UNUSUAL_USERS
        assert 3 <= hour < 9  # UTC, i.e. late night US Eastern
        assert amount >= 50_000 and amount % 5_000 == 0


def test_unmatched_deposits_do_not_equal_their_settlement_gross(db):
    bad = db.execute("""
        SELECT count(*) FROM ground_truth g
        JOIN bank_feed__bank_transactions b ON b.bank_txn_id = g.record_id
        JOIN case_management__settlements s ON s.settlement_id = g.related_record_id AND s.status = 'agreed'
        WHERE g.anomaly_type = 'unmatched_bank_deposit' AND b.amount = s.gross_amount
    """).fetchone()[0]
    assert bad == 0
    no_settlement = db.execute("""
        SELECT count(*) FROM ground_truth
        WHERE anomaly_type = 'unmatched_bank_deposit' AND (related_record_id IS NULL OR related_record_id LIKE 'BTX-%')
    """).fetchone()[0]
    assert no_settlement > 0, "expect some deposits with no settlement at all"


def test_clean_settlement_deposits_match_gross_exactly(db):
    """Outside the injected anomalies, every settlement wire equals the agreed gross."""
    bad = db.execute("""
        SELECT count(*) FROM bank_feed__bank_transactions b
        JOIN case_management__settlements s ON s.settlement_id = b.reference AND s.status = 'agreed'
        WHERE b.txn_type = 'WIRE_IN' AND b.amount <> s.gross_amount
          AND b.bank_txn_id NOT IN (SELECT record_id FROM ground_truth)
    """).fetchone()[0]
    assert bad == 0
