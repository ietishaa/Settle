"""Double-entry integrity: every GL journal entry balances, including injected bad ones."""
from __future__ import annotations

from datetime import date

import numpy as np
import pytest

from generators import config as C
from generators.accounting_ledger import Ledger, UnbalancedEntryError, cr, dr
from generators.bank_feed import BankFeed
from generators.common import Context, Sink


def test_every_journal_entry_balances(db):
    unbalanced = db.execute("""
        SELECT journal_id, sum(debit) AS dr, sum(credit) AS cr
        FROM accounting_ledger__gl_journal_lines
        GROUP BY journal_id
        HAVING sum(debit) <> sum(credit)
    """).fetchall()
    assert unbalanced == []


def test_injected_anomalous_entries_still_balance(db):
    """Unusual JEs and miscoded/duplicate postings are wrong, but never unbalanced."""
    flagged, unbalanced = db.execute("""
        WITH flagged AS (
            SELECT i.journal_id FROM ground_truth g
            JOIN accounting_ledger__ap_invoices i ON i.invoice_id = g.record_id
            UNION
            SELECT p.journal_id FROM ground_truth g
            JOIN accounting_ledger__ap_payments p ON p.payment_id = g.record_id
            UNION
            SELECT record_id FROM ground_truth WHERE anomaly_type = 'unusual_journal_entry'
        ), per_je AS (
            SELECT l.journal_id, sum(l.debit) - sum(l.credit) AS diff
            FROM accounting_ledger__gl_journal_lines l JOIN flagged USING (journal_id)
            GROUP BY 1
        )
        SELECT count(*), count(*) FILTER (WHERE diff <> 0) FROM per_je
    """).fetchone()
    assert flagged > 500
    assert unbalanced == 0


def test_trial_balance_nets_to_zero(db):
    dr_total, cr_total = db.execute(
        "SELECT sum(debit), sum(credit) FROM accounting_ledger__gl_journal_lines").fetchone()
    assert dr_total == cr_total
    assert dr_total > 0


def test_each_line_is_one_sided_and_non_negative(db):
    bad = db.execute("""
        SELECT count(*) FROM accounting_ledger__gl_journal_lines
        WHERE debit < 0 OR credit < 0 OR (debit > 0 AND credit > 0) OR (debit = 0 AND credit = 0)
    """).fetchone()[0]
    assert bad == 0


def test_every_entry_has_header_lines_and_valid_accounts(db):
    orphans = db.execute("""
        SELECT
          (SELECT count(*) FROM accounting_ledger__gl_journal_entries e
           WHERE NOT EXISTS (SELECT 1 FROM accounting_ledger__gl_journal_lines l WHERE l.journal_id = e.journal_id)),
          (SELECT count(*) FROM accounting_ledger__gl_journal_lines l
           WHERE NOT EXISTS (SELECT 1 FROM accounting_ledger__gl_journal_entries e WHERE e.journal_id = l.journal_id)),
          (SELECT count(*) FROM accounting_ledger__gl_journal_lines l
           WHERE l.account_id NOT IN (SELECT account_id FROM accounting_ledger__chart_of_accounts))
    """).fetchone()
    assert orphans == (0, 0, 0)


def test_chart_of_accounts_size(db):
    n = db.execute("SELECT count(*) FROM accounting_ledger__chart_of_accounts").fetchone()[0]
    assert 28 <= n <= 35


def test_opening_entry_balances_and_carries_case_costs(db):
    n_lines, dr_total, cr_total, case_lines = db.execute("""
        SELECT count(*), sum(debit), sum(credit), count(case_id)
        FROM accounting_ledger__gl_journal_lines l
        JOIN accounting_ledger__gl_journal_entries e USING (journal_id)
        WHERE e.source = 'OPENING'
    """).fetchone()
    assert dr_total == cr_total
    assert case_lines > 1000 and n_lines > case_lines


@pytest.fixture()
def ledger(tmp_path) -> Ledger:
    ctx = Context(1, date(2025, 1, 1), Sink(tmp_path / "raw", tmp_path / "gt", emit_from=None))
    return Ledger(ctx, BankFeed(ctx))


def test_post_je_rejects_unbalanced_entry(ledger):
    with pytest.raises(UnbalancedEntryError):
        ledger.post_je(date(2025, 1, 1), "MANUAL", "bad", [dr("6500", 10_000), cr("1000", 9_999)], created_by="x")


def test_post_je_rejects_unknown_account_and_two_sided_lines(ledger):
    with pytest.raises(UnbalancedEntryError):
        ledger.post_je(date(2025, 1, 1), "MANUAL", "bad", [dr("9999", 100), cr("1000", 100)], created_by="x")
    with pytest.raises(UnbalancedEntryError):
        from generators.accounting_ledger import Line
        ledger.post_je(date(2025, 1, 1), "MANUAL", "bad",
                       [Line("6500", debit=100, credit=100), cr("1000", 100), dr("6500", 100)], created_by="x")


def test_post_je_accepts_balanced_multi_line_entry(ledger):
    rng = np.random.default_rng(0)
    amounts = [int(a) for a in rng.integers(1, 10_000_000, size=25)]
    lines = [dr("6500", a) for a in amounts] + [cr("1000", sum(amounts))]
    assert ledger.post_je(date(2025, 1, 1), "MANUAL", "ok", lines, created_by="x").startswith("JE-")


def test_all_accounts_used_in_config_exist():
    used = {v[5] for v in C.VENDORS}
    assert used <= C.ACCOUNT_IDS
    assert {b[5] for b in C.BANK_ACCOUNTS} <= C.ACCOUNT_IDS
