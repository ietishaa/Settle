"""Explicit Arrow schemas for every raw table.

Money is DECIMAL(18,2), timestamps are UTC. Every raw table also gets a
``_landing_date`` column naming the partition it was delivered in.
"""
from __future__ import annotations

import pyarrow as pa

MONEY = pa.decimal128(18, 2)
_TYPES = {
    "str": pa.string(),
    "int": pa.int64(),
    "float": pa.float64(),
    "bool": pa.bool_(),
    "date": pa.date32(),
    "ts": pa.timestamp("us", tz="UTC"),
    "money": MONEY,
}

COLUMNS: dict[tuple[str, str], list[tuple[str, str]]] = {
    # ---------------- case_management ----------------
    ("case_management", "torts"): [
        ("tort_id", "str"), ("tort_name", "str"), ("default_fee_pct", "float"),
        ("avg_settlement", "money"), ("status", "str"),
    ],
    ("case_management", "claimants"): [
        ("claimant_id", "str"), ("first_name", "str"), ("last_name", "str"),
        ("date_of_birth", "date"), ("state", "str"), ("created_at", "ts"),
    ],
    ("case_management", "cases"): [
        ("case_id", "str"), ("claimant_id", "str"), ("tort_id", "str"),
        ("intake_date", "date"), ("lead_vendor_id", "str"), ("injury_severity", "int"),
        ("fee_pct", "float"), ("co_counsel", "str"), ("referral_pct", "float"),
        ("created_at", "ts"),
    ],
    ("case_management", "case_stage_events"): [
        ("event_id", "str"), ("case_id", "str"), ("from_stage", "str"), ("to_stage", "str"),
        ("event_date", "date"), ("recorded_at", "ts"),
    ],
    ("case_management", "settlements"): [  # CDC feed: one row per status change
        ("settlement_id", "str"), ("case_id", "str"), ("tort_id", "str"), ("status", "str"),
        ("payer", "str"), ("gross_amount", "money"), ("fee_pct", "float"),
        ("fee_amount", "money"), ("case_costs_reimbursed", "money"),
        ("referral_fee_amount", "money"), ("net_to_client", "money"),
        ("agreed_date", "date"), ("finalized_date", "date"), ("funded_date", "date"),
        ("updated_at", "ts"),
    ],
    # ---------------- accounting_ledger ----------------
    ("accounting_ledger", "chart_of_accounts"): [
        ("account_id", "str"), ("account_name", "str"), ("account_type", "str"),
        ("normal_balance", "str"),
    ],
    ("accounting_ledger", "vendors"): [
        ("vendor_id", "str"), ("vendor_name", "str"), ("category", "str"),
        ("payment_method", "str"), ("payment_terms_days", "int"), ("default_account_id", "str"),
    ],
    ("accounting_ledger", "ap_invoices"): [
        ("invoice_id", "str"), ("vendor_id", "str"), ("vendor_invoice_number", "str"),
        ("invoice_date", "date"), ("due_date", "date"), ("amount", "money"),
        ("account_id", "str"), ("case_id", "str"), ("tort_id", "str"),
        ("description", "str"), ("journal_id", "str"), ("created_at", "ts"),
    ],
    ("accounting_ledger", "ap_payments"): [
        ("payment_id", "str"), ("invoice_id", "str"), ("vendor_id", "str"),
        ("payment_date", "date"), ("amount", "money"), ("payment_method", "str"),
        ("check_number", "str"), ("journal_id", "str"), ("created_at", "ts"),
    ],
    ("accounting_ledger", "gl_journal_entries"): [
        ("journal_id", "str"), ("entry_date", "date"), ("period", "str"),
        ("posted_at", "ts"), ("source", "str"), ("reference_id", "str"),
        ("description", "str"), ("created_by", "str"),
    ],
    ("accounting_ledger", "gl_journal_lines"): [
        ("journal_id", "str"), ("line_no", "int"), ("account_id", "str"),
        ("debit", "money"), ("credit", "money"), ("case_id", "str"),
        ("tort_id", "str"), ("vendor_id", "str"), ("memo", "str"),
    ],
    # ---------------- litigation_funding ----------------
    ("litigation_funding", "credit_facilities"): [
        ("facility_id", "str"), ("funder_name", "str"), ("commitment_amount", "money"),
        ("annual_rate", "float"), ("origination_date", "date"), ("maturity_date", "date"),
    ],
    ("litigation_funding", "facility_transactions"): [
        ("txn_id", "str"), ("facility_id", "str"), ("txn_type", "str"), ("txn_date", "date"),
        ("amount", "money"), ("principal_balance_after", "money"), ("period", "str"),
        ("memo", "str"), ("created_at", "ts"),
    ],
    # ---------------- bank_feed ----------------
    ("bank_feed", "bank_accounts"): [
        ("bank_account_id", "str"), ("account_name", "str"), ("account_type", "str"),
        ("bank_name", "str"), ("account_last4", "str"), ("gl_account_id", "str"),
        ("opening_balance", "money"), ("opening_date", "date"),
    ],
    ("bank_feed", "bank_transactions"): [
        ("bank_txn_id", "str"), ("bank_account_id", "str"), ("posted_date", "date"),
        ("amount", "money"), ("txn_type", "str"), ("description", "str"),
        ("counterparty", "str"), ("reference", "str"),
    ],
    # ---------------- hidden evaluation table (not a source system) ----------------
    ("ground_truth", "ground_truth_anomalies"): [
        ("anomaly_id", "str"), ("anomaly_type", "str"), ("source_system", "str"),
        ("table_name", "str"), ("record_id", "str"), ("related_record_id", "str"),
        ("event_date", "date"), ("amount", "money"), ("details", "str"),
    ],
}

MONEY_COLUMNS = {
    key: frozenset(c for c, t in cols if t == "money") for key, cols in COLUMNS.items()
}


def arrow_schema(system: str, table: str) -> pa.Schema:
    """Arrow schema for a raw table, including the ``_landing_date`` column."""
    cols = COLUMNS[(system, table)]
    fields = [pa.field(name, _TYPES[t]) for name, t in cols]
    fields.append(pa.field("_landing_date", pa.date32(), nullable=False))
    return pa.schema(fields)
