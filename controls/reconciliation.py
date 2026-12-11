"""Reconciliations: bank <-> GL cash, settlements <-> bank, settlements <-> GL, AP subledger <-> GL.

Exceptions are written to ``audit.recon_exceptions`` and exported as CSV; a
summary row per reconciliation goes to ``audit.check_results``.
"""
from __future__ import annotations

import csv
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import duckdb

from controls.audit_log import PASS, WARN, CheckResult, record_check

GL_TO_BANK = {"1000": "BA-OPER", "1010": "BA-IOLTA"}
DATE_WINDOW_DAYS = 10
TIMING_WINDOW_DAYS = 10


@dataclass
class Exception_:
    recon_name: str
    exception_type: str
    severity: str  # 'exception' needs follow-up; 'timing' is expected to clear
    bank_txn_id: str | None
    journal_id: str | None
    reference: str | None
    bank_account_id: str | None
    amount_bank: Decimal | None
    amount_gl: Decimal | None
    txn_date: date | None
    details: str
    record_id: str | None = None  # id used for drill-down/evaluation when not the bank txn or journal

    @property
    def key(self) -> str:
        return self.record_id or self.bank_txn_id or self.journal_id or self.reference or ""

    @property
    def diff(self) -> Decimal | None:
        if self.amount_bank is None or self.amount_gl is None:
            return None
        return self.amount_bank - self.amount_gl


@dataclass
class _Item:
    id: str
    account: str
    ref: str | None
    amount: Decimal
    day: date


# --------------------------------------------------------------------------- bank <-> GL cash
def _bank_items(con: duckdb.DuckDBPyConnection, as_of: date) -> list[_Item]:
    rows = con.execute("""
        SELECT bank_txn_id, bank_account_id, reference, amount, posted_date
        FROM staging.stg_bank_feed__transactions WHERE posted_date <= ? ORDER BY posted_date, bank_txn_id
    """, [as_of]).fetchall()
    return [_Item(*r) for r in rows]


def _gl_items(con: duckdb.DuckDBPyConnection, as_of: date) -> list[_Item]:
    rows = con.execute("""
        SELECT l.journal_id, l.account_id, coalesce(p.check_number, e.reference_id), sum(l.net_debit), e.entry_date
        FROM staging.stg_accounting_ledger__journal_lines l
        JOIN staging.stg_accounting_ledger__journal_entries e USING (journal_id)
        LEFT JOIN staging.stg_accounting_ledger__ap_payments p
               ON p.payment_id = e.reference_id AND p.payment_method = 'CHECK'
        WHERE l.account_id IN ('1000', '1010') AND e.source <> 'OPENING' AND e.entry_date <= ?
        GROUP BY 1, 2, 3, 5
        HAVING sum(l.net_debit) <> 0
        ORDER BY 5, 1
    """, [as_of]).fetchall()
    return [_Item(jid, GL_TO_BANK[acct], ref, amt, d) for jid, acct, ref, amt, d in rows]


def reconcile_bank_to_gl(con: duckdb.DuckDBPyConnection, as_of: date) -> tuple[list[Exception_], int, int]:
    """Three-pass one-to-one matching; returns (exceptions, matched_pairs, total_bank_items)."""
    bank, gl = _bank_items(con, as_of), _gl_items(con, as_of)
    open_bank = {b.id: b for b in bank}
    open_gl = {f"{g.id}|{g.account}": g for g in gl}
    exceptions: list[Exception_] = []
    matched = 0

    def take(b: _Item, g_key: str) -> None:
        nonlocal matched
        open_bank.pop(b.id)
        open_gl.pop(g_key)
        matched += 1

    # pass 1: same account + reference + amount
    by_ref_amt: dict[tuple, list[str]] = defaultdict(list)
    for k, g in open_gl.items():
        if g.ref:
            by_ref_amt[(g.account, g.ref, g.amount)].append(k)
    for b in list(open_bank.values()):
        keys = by_ref_amt.get((b.account, b.ref, b.amount)) if b.ref else None
        if keys:
            take(b, keys.pop(0))

    # pass 2: same account + reference, same direction, different amount -> amount mismatch
    by_ref: dict[tuple, list[str]] = defaultdict(list)
    for k, g in open_gl.items():
        if g.ref:
            by_ref[(g.account, g.ref, g.amount > 0)].append(k)
    for b in list(open_bank.values()):
        keys = by_ref.get((b.account, b.ref, b.amount > 0)) if b.ref else None
        if keys:
            k = keys.pop(0)
            g = open_gl[k]
            exceptions.append(Exception_("bank_to_gl", "amount_mismatch", "exception", b.id, g.id, b.ref, b.account,
                                         b.amount, g.amount, b.day,
                                         f"bank {b.amount} vs GL {g.amount} for reference {b.ref}"))
            take(b, k)

    # pass 3: same account + amount within a date window (wires without a usable reference)
    by_amt: dict[tuple, list[str]] = defaultdict(list)
    for k, g in open_gl.items():
        by_amt[(g.account, g.amount)].append(k)
    for b in list(open_bank.values()):
        keys = [k for k in by_amt.get((b.account, b.amount), []) if k in open_gl
                and abs((open_gl[k].day - b.day).days) <= DATE_WINDOW_DAYS]
        if keys:
            k = min(keys, key=lambda k: abs((open_gl[k].day - b.day).days))
            by_amt[(b.account, b.amount)].remove(k)
            take(b, k)

    # pass 4: leftovers on the same account and direction, close in date and within 15% -> amount mismatch
    for b in sorted(open_bank.values(), key=lambda b: b.day):
        near = [k for k, g in open_gl.items() if g.account == b.account and (g.amount > 0) == (b.amount > 0)
                and abs((g.day - b.day).days) <= DATE_WINDOW_DAYS and abs(g.amount - b.amount) <= abs(g.amount) * Decimal("0.15")]
        if near:
            k = min(near, key=lambda k: (abs(open_gl[k].amount - b.amount), abs((open_gl[k].day - b.day).days)))
            g = open_gl[k]
            exceptions.append(Exception_("bank_to_gl", "amount_mismatch", "exception", b.id, g.id, g.ref, b.account,
                                         b.amount, g.amount, b.day,
                                         f"unreferenced bank {b.amount} paired to GL {g.amount} ({g.ref})"))
            take(b, k)

    recent = as_of - timedelta(days=TIMING_WINDOW_DAYS)
    for b in open_bank.values():
        timing = b.day > recent
        exceptions.append(Exception_("bank_to_gl", "timing_bank_not_in_gl" if timing else "unmatched_bank",
                                     "timing" if timing else "exception", b.id, None, b.ref, b.account,
                                     b.amount, None, b.day, "bank transaction with no GL cash entry"))
    for g in open_gl.values():
        timing = g.day > recent
        exceptions.append(Exception_("bank_to_gl", "timing_gl_not_in_bank" if timing else "unmatched_gl",
                                     "timing" if timing else "exception", None, g.id, g.ref, g.account,
                                     None, g.amount, g.day, "GL cash entry with no bank transaction"))
    return exceptions, matched, len(bank)


# --------------------------------------------------------------------------- settlements <-> bank
def reconcile_settlements_to_bank(con: duckdb.DuckDBPyConnection, as_of: date) -> tuple[list[Exception_], int]:
    """Every funded settlement should have a trust deposit equal to its gross amount."""
    rows = con.execute("""
        WITH funded AS (
            SELECT settlement_id, payer, gross_amount, funded_date
            FROM staging.stg_case_management__settlements
            WHERE funded_date IS NOT NULL AND funded_date <= ?
        ),
        deposits AS (
            SELECT * FROM staging.stg_bank_feed__transactions
            WHERE bank_account_id = 'BA-IOLTA' AND txn_type = 'WIRE_IN' AND posted_date <= ?
        ),
        candidates AS (
            SELECT f.settlement_id, f.gross_amount, f.funded_date, d.bank_txn_id, d.amount,
                   row_number() OVER (PARTITION BY f.settlement_id
                                      ORDER BY (d.reference = f.settlement_id) DESC, abs(d.amount - f.gross_amount),
                                               d.bank_txn_id) AS rk
            FROM funded f
            LEFT JOIN deposits d
              ON d.reference = f.settlement_id
              OR (d.reference IS NULL AND d.counterparty = f.payer AND d.posted_date = f.funded_date
                  AND abs(d.amount - f.gross_amount) <= 0.15 * f.gross_amount)
        )
        SELECT settlement_id, gross_amount, funded_date, bank_txn_id, amount FROM candidates WHERE rk = 1
    """, [as_of, as_of]).fetchall()
    exceptions = []
    for sid, gross, funded, txn, amount in rows:
        if txn is None:
            exceptions.append(Exception_("settlement_to_bank", "no_deposit_found", "exception", None, None, sid,
                                         "BA-IOLTA", None, gross, funded, "funded settlement with no trust deposit"))
        elif amount != gross:
            exceptions.append(Exception_("settlement_to_bank", "deposit_amount_mismatch", "exception", txn, None, sid,
                                         "BA-IOLTA", amount, gross, funded,
                                         f"deposit {amount} vs settlement gross {gross}"))
    return exceptions, len(rows)


# --------------------------------------------------------------------------- settlements <-> GL
def reconcile_settlements_to_gl(con: duckdb.DuckDBPyConnection, as_of: date) -> tuple[list[Exception_], int]:
    """Fee revenue per settlement equals the fee on the settlement statement; no unsupported revenue."""
    rows = con.execute("""
        WITH fees AS (
            SELECT e.reference_id AS settlement_id, min(e.journal_id) AS journal_id, -sum(l.net_debit) AS gl_fee
            FROM staging.stg_accounting_ledger__journal_lines l
            JOIN staging.stg_accounting_ledger__journal_entries e USING (journal_id)
            WHERE l.account_id = '4000' AND e.source = 'SETTLEMENT' AND e.entry_date <= ?
            GROUP BY 1
        )
        SELECT s.settlement_id, f.journal_id, s.fee_amount, f.gl_fee, s.finalized_date
        FROM staging.stg_case_management__settlements s
        LEFT JOIN fees f USING (settlement_id)
        WHERE s.finalized_date IS NOT NULL AND s.finalized_date <= ?
          AND (f.gl_fee IS NULL OR f.gl_fee <> s.fee_amount)
    """, [as_of, as_of]).fetchall()
    exceptions = [Exception_("settlement_to_gl", "fee_not_recognized" if gl is None else "fee_amount_mismatch",
                             "exception", None, jid, sid, None, None, gl, d,
                             f"settlement fee {fee} vs GL revenue {gl}") for sid, jid, fee, gl, d in rows]
    unsupported = con.execute("""
        SELECT e.journal_id, e.entry_date, -sum(l.net_debit)
        FROM staging.stg_accounting_ledger__journal_lines l
        JOIN staging.stg_accounting_ledger__journal_entries e USING (journal_id)
        LEFT JOIN staging.stg_case_management__settlements s ON s.settlement_id = e.reference_id
        WHERE l.account_id IN ('4000', '4100') AND s.settlement_id IS NULL AND e.entry_date <= ?
        GROUP BY 1, 2 HAVING sum(l.net_debit) <> 0
    """, [as_of]).fetchall()
    exceptions += [Exception_("settlement_to_gl", "revenue_without_settlement", "exception", None, jid, None, None,
                              None, amt, d, "revenue posted with no supporting settlement")
                   for jid, d, amt in unsupported]
    total = con.execute("SELECT count(*) FROM staging.stg_case_management__settlements "
                        "WHERE finalized_date IS NOT NULL AND finalized_date <= ?", [as_of]).fetchone()[0]
    return exceptions, total


# --------------------------------------------------------------------------- AP subledger <-> GL
def reconcile_ap_to_gl(con: duckdb.DuckDBPyConnection, as_of: date) -> tuple[list[Exception_], int]:
    """Open AP per vendor (invoices - payments) ties to GL 2000; overpaid invoices are exceptions."""
    vendor_rows = con.execute("""
        WITH sub AS (
            SELECT vendor_id, sum(amount) AS amt FROM staging.stg_accounting_ledger__ap_invoices
            WHERE invoice_date <= ? GROUP BY 1
            UNION ALL
            SELECT vendor_id, -sum(amount) FROM staging.stg_accounting_ledger__ap_payments
            WHERE payment_date <= ? GROUP BY 1
        ),
        subledger AS (SELECT vendor_id, sum(amt) AS open_ap FROM sub GROUP BY 1),
        gl AS (
            SELECT l.vendor_id, -sum(l.net_debit) AS gl_ap
            FROM staging.stg_accounting_ledger__journal_lines l
            JOIN staging.stg_accounting_ledger__journal_entries e USING (journal_id)
            WHERE l.account_id = '2000' AND e.entry_date <= ? GROUP BY 1
        )
        SELECT coalesce(s.vendor_id, g.vendor_id), s.open_ap, g.gl_ap
        FROM subledger s FULL OUTER JOIN gl g USING (vendor_id)
    """, [as_of, as_of, as_of]).fetchall()
    exceptions = [Exception_("ap_to_gl", "vendor_balance_mismatch", "exception", None, None, v, None, sub, gl, as_of,
                             f"AP subledger {sub} vs GL {gl}")
                  for v, sub, gl in vendor_rows if (sub or 0) != (gl or 0)]
    overpaid = con.execute("""
        SELECT p.payment_id, p.journal_id, p.invoice_id, p.amount, p.payment_date FROM (
            SELECT *, row_number() OVER (PARTITION BY invoice_id ORDER BY payment_date, payment_id) AS n
            FROM staging.stg_accounting_ledger__ap_payments WHERE payment_date <= ?) p
        WHERE p.n > 1
    """, [as_of]).fetchall()
    exceptions += [Exception_("ap_to_gl", "invoice_overpaid", "exception", None, jid, inv, None, None, amt, d,
                              f"payment {pid} exceeds invoice {inv} balance", record_id=pid)
                   for pid, jid, inv, amt, d in overpaid]
    return exceptions, len(vendor_rows)


# --------------------------------------------------------------------------- orchestration
def ensure_recon_table(con: duckdb.DuckDBPyConnection) -> None:
    con.execute("CREATE SCHEMA IF NOT EXISTS audit")
    con.execute("""
        CREATE TABLE IF NOT EXISTS audit.recon_exceptions (
            run_id VARCHAR, recon_name VARCHAR, exception_type VARCHAR, severity VARCHAR,
            bank_txn_id VARCHAR, journal_id VARCHAR, reference VARCHAR, bank_account_id VARCHAR,
            amount_bank DECIMAL(18,2), amount_gl DECIMAL(18,2), diff DECIMAL(18,2),
            txn_date DATE, details VARCHAR)
    """)


def run_reconciliations(con: duckdb.DuckDBPyConnection, run_id: str, as_of: date,
                        report_dir: Path | None = None) -> tuple[list[CheckResult], list[Exception_]]:
    """Run all reconciliations, persist exceptions + summaries, optionally export a CSV report."""
    ensure_recon_table(con)
    results: list[CheckResult] = []
    all_exc: list[Exception_] = []
    bank_exc, matched, n_bank = reconcile_bank_to_gl(con, as_of)
    for name, (exc, total) in {
        "recon_bank_to_gl": (bank_exc, n_bank),
        "recon_settlements_to_bank": reconcile_settlements_to_bank(con, as_of),
        "recon_settlements_to_gl": reconcile_settlements_to_gl(con, as_of),
        "recon_ap_subledger_to_gl": reconcile_ap_to_gl(con, as_of),
    }.items():
        real = [e for e in exc if e.severity == "exception"]
        failures = [(e.key, e.exception_type) for e in real]
        details = f"{len(real)} exceptions, {len(exc) - len(real)} timing items"
        if name == "recon_bank_to_gl":
            details += f", {matched} matched of {total} bank txns"
        results.append(record_check(con, run_id, CheckResult(
            name, "reconciliation", WARN if real else PASS, len(real), total, details, failures)))
        all_exc += exc
    con.executemany(
        "INSERT INTO audit.recon_exceptions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(run_id, e.recon_name, e.exception_type, e.severity, e.bank_txn_id, e.journal_id, e.reference,
          e.bank_account_id, e.amount_bank, e.amount_gl, e.diff, e.txn_date, e.details) for e in all_exc])
    if report_dir is not None:
        export_exceptions(all_exc, Path(report_dir) / f"recon_exceptions_{as_of.isoformat()}.csv")
    return results, all_exc


def export_exceptions(exceptions: list[Exception_], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = [*Exception_.__dataclass_fields__.keys(), "diff"]  # record_id included
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for e in sorted(exceptions, key=lambda e: (e.severity != "exception", e.recon_name, str(e.txn_date))):
            w.writerow({**asdict(e), "diff": e.diff})
    return path
