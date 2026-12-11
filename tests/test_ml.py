"""Phase 6: cash forecast, settlement model and capital allocation (time-based evaluation, no look-ahead)."""
from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from ml import capital_allocation, forecast_cash, settlement_model
from pipelines.ingest import connect


@pytest.fixture(scope="module")
def con(warehouse):
    db, _ = warehouse
    return connect(db)


@pytest.fixture(scope="module")
def cash_data(con):
    return forecast_cash.load(con)


def test_lag_distribution_is_a_pmf(cash_data):
    lags = forecast_cash.LagModel.fit(cash_data.settlements, forecast_cash.TRAIN_END)
    for pmf in (lags.finalized_to_sweep, lags.agreed_to_sweep):
        assert np.isclose(pmf.sum(), 1.0) and (pmf >= 0).all()


def test_forecast_uses_no_future_information(cash_data):
    """Truncating all data at the origin must not change the forecast."""
    origin = date(2026, 6, 1)
    lags = forecast_cash.LagModel.fit(cash_data.settlements, forecast_cash.TRAIN_END)
    full = forecast_cash.forecast(cash_data, lags, origin)
    o = pd.Timestamp(origin)
    s = cash_data.settlements.copy()
    for col in ("agreed_date", "finalized_date", "sweep_date"):  # hide anything dated on/after the origin
        s.loc[s[col] >= o, col] = pd.NaT
    s = s[s.agreed_date.notna()]
    truncated = forecast_cash.CashData(cash_data.cash[cash_data.cash.posted_date < o], s, cash_data.avg_costs)
    pd.testing.assert_frame_equal(full, forecast_cash.forecast(truncated, lags, origin))


def test_backtest_beats_baseline_on_13_week_cash_flow(cash_data):
    m = forecast_cash.backtest(cash_data)["metrics"]
    assert m["origins"] >= 20
    assert m["driver"]["mape_13wk_net_cash_flow"] < m["baseline"]["mape_13wk_net_cash_flow"]
    assert m["driver"]["mape_13wk_net_cash_flow"] < 0.2


def test_production_forecast_has_13_weeks_and_bands(con, cash_data):
    res = forecast_cash.backtest(cash_data)
    fc = forecast_cash.production_forecast(con, cash_data, date(2026, 12, 1), res["backtest"])
    assert len(fc) == 13 and fc.net_p10.le(fc.net_p90).all()


def test_settlement_split_has_no_label_overlap():
    last_train_label_end = settlement_model.TRAIN_SNAPSHOTS[-1] + timedelta(days=settlement_model.HORIZON_DAYS)
    assert last_train_label_end < settlement_model.TEST_SNAPSHOTS[0]


def test_settlement_features_are_point_in_time(con):
    snap = date(2025, 6, 30)
    f = settlement_model.snapshot_features(con, [snap])
    assert (f.days_in_stage >= 0).all() and (f.case_age_days >= 0).all()
    assert not f.stage.isin(["settled", "dismissed", "dropped", "intake"]).any()
    # cases already settled by the snapshot must not appear as open
    assert (f.settlement_agreed_date.isna() | (f.settlement_agreed_date > pd.Timestamp(snap))).all()


def test_settlement_model_auc(con):
    m = settlement_model.evaluate(con)
    assert m[m["selected_model"]]["auc"] > 0.7
    assert m["time_to_settle"]["mae_days"] < m["time_to_settle"]["baseline_median_mae_days"]


def _ue() -> pd.DataFrame:
    return pd.DataFrame({
        "tort_id": ["A", "B", "C"], "quarterly_run_rate": [10.0, 10.0, 10.0], "cac": [1000.0, 1000.0, 1000.0],
        "costs_per_case": [1000.0, 1000.0, 1000.0], "capital_per_case": [2000.0, 2000.0, 2000.0],
        "expected_payoff": [10000.0, 5000.0, 1000.0], "discount": [0.8, 0.8, 0.8],
        "npv_per_case": [6000.0, 2000.0, -1200.0],
    })


def test_allocation_respects_budget_and_skips_negative_npv():
    plan = capital_allocation.allocate(_ue(), 30_000)
    assert plan.capital.sum() <= 30_000
    assert plan.loc[plan.tort_id == "C", "funded_cases"].sum() == 0
    assert plan.loc[(plan.tort_id == "A") & (plan.tier == "run-rate"), "funded_cases"].item() == 10


def test_allocation_with_zero_budget_funds_nothing():
    assert capital_allocation.allocate(_ue(), 0).funded_cases.sum() == 0
