"""Generator behaviour: determinism, incremental == backfill, idempotency, schemas, domain rules."""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from generators import config as C
from generators.run_daily import latest_partition, main
from generators.schemas import COLUMNS, arrow_schema
from generators.simulation import generate

from tests.conftest import BACKFILL_END


def _partition(data_dir: Path, system: str, d: date) -> dict[str, pa.Table]:
    base = data_dir / ("ground_truth" if system == "ground_truth" else f"raw/{system}") / d.isoformat()
    return {p.stem: pq.read_table(p) for p in sorted(base.glob("*.parquet"))}


def _first_late_landing(db) -> date:
    return db.execute("""
        SELECT min(_landing_date) FROM ground_truth WHERE anomaly_type = 'late_arriving_record'
    """).fetchone()[0]


# ---------------------------------------------------------------- layout & schema
def test_backfill_writes_two_years_of_partitions(backfill):
    data_dir, _ = backfill
    for system in C.SOURCE_SYSTEMS:
        parts = sorted((data_dir / "raw" / system).iterdir())
        assert len(parts) == C.BACKFILL_DAYS
        assert parts[0].name == C.SIM_START.isoformat()
        assert parts[-1].name == BACKFILL_END.isoformat()
        assert all((p / "_manifest.json").exists() for p in parts)
    assert latest_partition(data_dir) == BACKFILL_END


def test_ground_truth_is_kept_out_of_the_raw_landing_zone(backfill):
    data_dir, _ = backfill
    assert not list((data_dir / "raw").rglob("ground_truth*"))
    assert list((data_dir / "ground_truth").rglob("ground_truth_anomalies.parquet"))


def test_parquet_files_match_declared_schemas(backfill):
    data_dir, _ = backfill
    for system, table in COLUMNS:
        root = data_dir / "ground_truth" if system == "ground_truth" else data_dir / "raw" / system
        f = next(root.glob(f"*/{table}.parquet"))
        assert pq.read_schema(f).remove_metadata() == arrow_schema(system, table), f"{system}.{table}"


def test_money_is_decimal_18_2_and_timestamps_utc():
    for (system, table), cols in COLUMNS.items():
        schema = arrow_schema(system, table)
        for name, kind in cols:
            if kind == "money":
                assert schema.field(name).type == pa.decimal128(18, 2)
            if kind == "ts":
                assert schema.field(name).type.tz == "UTC"


def test_primary_keys_are_unique(db):
    keys = {
        "case_management__claimants": "claimant_id",
        "case_management__cases": "case_id",
        "case_management__case_stage_events": "event_id",
        "case_management__settlements": "settlement_id, status",
        "accounting_ledger__ap_invoices": "invoice_id",
        "accounting_ledger__ap_payments": "payment_id",
        "accounting_ledger__gl_journal_entries": "journal_id",
        "accounting_ledger__gl_journal_lines": "journal_id, line_no",
        "litigation_funding__facility_transactions": "txn_id",
        "bank_feed__bank_transactions": "bank_txn_id",
        "ground_truth": "anomaly_id",
    }
    for view, key in keys.items():
        dupes = db.execute(f"SELECT count(*) FROM (SELECT {key} FROM {view} GROUP BY ALL HAVING count(*) > 1)").fetchone()[0]
        assert dupes == 0, view


# ---------------------------------------------------------------- determinism & idempotency
def test_same_seed_is_reproducible(tmp_path):
    d = C.SIM_START + timedelta(days=40)
    generate(d, d, tmp_path / "a")
    generate(d, d, tmp_path / "b")
    for system in C.SOURCE_SYSTEMS:
        a, b = _partition(tmp_path / "a", system, d), _partition(tmp_path / "b", system, d)
        assert a.keys() == b.keys() and all(a[t].equals(b[t]) for t in a)


def test_different_seed_changes_data(tmp_path):
    d = C.SIM_START + timedelta(days=10)
    generate(d, d, tmp_path / "a", seed=1)
    generate(d, d, tmp_path / "b", seed=2)
    a = _partition(tmp_path / "a", "case_management", d)["cases"]
    b = _partition(tmp_path / "b", "case_management", d)["cases"]
    assert not a.equals(b)


def test_incremental_day_matches_backfill_including_late_arrivals(backfill, db, tmp_path):
    """A daily run for D must produce exactly the backfill's D partition, late records included."""
    data_dir, _ = backfill
    d = _first_late_landing(db)
    generate(d, d, tmp_path)
    for system in (*C.SOURCE_SYSTEMS, "ground_truth"):
        inc, full = _partition(tmp_path, system, d), _partition(data_dir, system, d)
        assert inc.keys() == full.keys(), system
        for t in inc:
            assert inc[t].equals(full[t]), f"{system}.{t} differs on {d}"
    late = db.execute(f"""
        SELECT count(*) FROM case_management__case_stage_events
        WHERE _landing_date = DATE '{d}' AND event_date < _landing_date
        UNION ALL
        SELECT count(*) FROM accounting_ledger__ap_invoices
        WHERE _landing_date = DATE '{d}' AND invoice_date < _landing_date
    """).fetchall()
    assert sum(n for (n,) in late) >= 1


def test_rerunning_a_day_is_idempotent(tmp_path):
    d = C.SIM_START + timedelta(days=30)
    generate(d, d, tmp_path)
    first = {s: _partition(tmp_path, s, d) for s in C.SOURCE_SYSTEMS}
    generate(d, d, tmp_path)
    second = {s: _partition(tmp_path, s, d) for s in C.SOURCE_SYSTEMS}
    for s in C.SOURCE_SYSTEMS:
        assert first[s].keys() == second[s].keys()
        assert all(first[s][t].equals(second[s][t]) for t in first[s])
    assert sorted(p.name for p in (tmp_path / "raw/accounting_ledger").iterdir()) == [d.isoformat()]


def test_cli_daily_mode_appends_the_next_day(tmp_path):
    end = C.SIM_START + timedelta(days=4)
    assert main(["--backfill", "--days", "5", "--data-dir", str(tmp_path)]) == 0
    assert latest_partition(tmp_path) == end
    assert main(["--data-dir", str(tmp_path)]) == 0
    assert latest_partition(tmp_path) == end + timedelta(days=1)
    assert main(["--through", str(end + timedelta(days=3)), "--data-dir", str(tmp_path)]) == 0
    assert latest_partition(tmp_path) == end + timedelta(days=3)


def test_cli_daily_mode_without_backfill_fails(tmp_path):
    assert main(["--data-dir", str(tmp_path)]) == 1


# ---------------------------------------------------------------- domain realism
def test_six_torts_with_distinct_economics(db):
    rows = db.execute("""
        SELECT c.tort_id, count(*) AS n, avg(s.gross_amount) AS avg_gross,
               avg(s.agreed_date - c.intake_date) AS days_to_settle
        FROM case_management__settlements s JOIN case_management__cases c USING (case_id)
        WHERE s.status = 'agreed' GROUP BY 1
    """).fetchall()
    assert len(rows) == 6
    assert len({round(float(r[2]), -3) for r in rows}) == 6
    assert max(r[3] for r in rows) > 1.5 * min(r[3] for r in rows)


def test_case_lifecycle_uses_only_known_stages(db):
    stages = {r[0] for r in db.execute("SELECT DISTINCT to_stage FROM case_management__case_stage_events").fetchall()}
    assert stages == set(C.STAGES)
    no_intake = db.execute("""
        SELECT count(*) FROM case_management__cases c WHERE NOT EXISTS (
          SELECT 1 FROM case_management__case_stage_events e WHERE e.case_id = c.case_id AND e.to_stage = 'intake')
    """).fetchone()[0]
    assert no_intake == 0


def test_fee_percentages_within_contingency_range(db):
    lo, hi = db.execute("SELECT min(fee_pct), max(fee_pct) FROM case_management__cases").fetchone()
    assert 0.33 <= lo <= hi <= 0.40


def test_settlement_waterfall_adds_up(db):
    bad = db.execute("""
        SELECT count(*) FROM case_management__settlements
        WHERE status IN ('finalized', 'funded')
          AND gross_amount <> fee_amount + case_costs_reimbursed + net_to_client
    """).fetchone()[0]
    assert bad == 0


def test_revenue_recognized_only_on_finalization(db):
    """ASC 606: fee revenue is posted only by settlement finalization (ignoring injected manual JEs)."""
    sources = db.execute("""
        SELECT DISTINCT e.source FROM accounting_ledger__gl_journal_lines l
        JOIN accounting_ledger__gl_journal_entries e USING (journal_id)
        WHERE l.account_id = '4000' AND l.credit > 0
    """).fetchall()
    assert {s for (s,) in sources} <= {"SETTLEMENT", "MANUAL"}
    mismatched = db.execute("""
        SELECT count(*) FROM accounting_ledger__gl_journal_entries e
        JOIN case_management__settlements s ON s.settlement_id = e.reference_id AND s.status = 'finalized'
        WHERE e.source = 'SETTLEMENT' AND e.entry_date <> s.finalized_date
    """).fetchone()[0]
    assert mismatched == 0


def test_trust_cash_equals_trust_liability_excluding_injected_entries(db):
    cash, liability = db.execute("""
        SELECT sum(debit - credit) FILTER (WHERE account_id = '1010' AND e.source = 'TRUST'),
               sum(credit - debit) FILTER (WHERE account_id = '2200' AND e.source = 'TRUST')
        FROM accounting_ledger__gl_journal_lines l JOIN accounting_ledger__gl_journal_entries e USING (journal_id)
    """).fetchone()
    assert cash == liability


def test_facility_is_used_and_never_exceeds_limit(db):
    peak, draws = db.execute("""
        SELECT max(principal_balance_after), count(*) FILTER (WHERE txn_type = 'draw')
        FROM litigation_funding__facility_transactions
    """).fetchone()
    assert draws > 0 and 0 < peak <= C.FACILITY_LIMIT


@pytest.mark.parametrize("year", [2025, 2026])
def test_firm_has_revenue_and_expenses_each_year(db, year):
    rev, exp = db.execute(f"""
        SELECT sum(credit - debit) FILTER (WHERE account_id LIKE '4%'),
               sum(debit - credit) FILTER (WHERE account_id >= '5000')
        FROM accounting_ledger__gl_journal_lines l JOIN accounting_ledger__gl_journal_entries e USING (journal_id)
        WHERE year(e.entry_date) = {year}
    """).fetchone()
    assert rev > 10_000_000 and exp > 10_000_000
