"""Phase 5: dashboard data layer and a headless render of every tab."""
from __future__ import annotations

import shutil

import pytest
from streamlit.testing.v1 import AppTest

from controls.audit_log import finish_run, start_run
from controls.run_controls import latest_as_of, run_controls
from dashboard import data as D
from pipelines.ingest import connect


@pytest.fixture(scope="module")
def dash_db(warehouse, backfill, tmp_path_factory):
    """A checkpointed copy of the test warehouse with one controls run, opened read-only like the app."""
    db, _ = warehouse
    data_dir, _ = backfill
    con = connect(db)
    run_id = start_run(con, "controls", latest_as_of(con))
    run_controls(con, run_id, latest_as_of(con), data_dir, None)
    finish_run(con, run_id, "success")
    con.execute("CHECKPOINT")
    copy = tmp_path_factory.mktemp("dash") / "warehouse.duckdb"
    shutil.copy(db, copy)
    return copy


def test_data_layer_returns_expected_shapes(dash_db):
    con = D.connect(dash_db)
    periods = D.periods(con)
    assert len(periods) >= 24 and periods.is_complete.sum() >= 23
    kpis = D.firm_kpis(con)
    assert {"revenue", "cash_runway_months", "pipeline_expected_value"} <= set(kpis.columns)
    last = periods[periods.is_complete].period.iloc[-1]
    torts = D.tort_trailing(con, last)
    assert sorted(torts.tort_id) == sorted(D.TORT_ORDER)
    assert (torts.contribution_margin_pct.between(-100, 100)).all()
    assert not D.open_pipeline(con).empty and not D.cash_daily(con).empty
    assert set(D.check_results(con).status) <= {"pass", "warn", "fail", "error"}
    assert not D.recon_exceptions(con).empty


def test_tort_colors_are_fixed_and_distinct():
    assert list(D.TORT_COLORS) == D.TORT_ORDER
    assert len(set(D.TORT_COLORS.values())) == len(D.TORT_ORDER)


def test_app_renders_every_tab_without_errors(dash_db, monkeypatch):
    monkeypatch.setattr(D, "DEFAULT_DB", dash_db)
    at = AppTest.from_file("../dashboard/app.py", default_timeout=120)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert not at.error, [e.value for e in at.error]
    labels = [m.label for m in at.metric]
    assert {"Fee revenue", "Net margin", "Cash runway", "Pipeline expected value",
            "Records passing validation"} <= set(labels)
    assert [t.label for t in at.tabs] == ["Performance", "Torts", "Pipeline", "Cash & funding", "Data quality",
                                          "Reconciliation", "Anomalies"]
    month = next(s for s in at.selectbox if s.label == "Month")
    con = D.connect(dash_db)
    try:
        latest_closed = con.execute("SELECT max(period) FROM marts.rpt_income_statement WHERE is_closed").fetchall()[0][0]
    finally:
        con.close()
    assert month.value == latest_closed  # defaults to the latest closed month, not the pre-close one
