"""Case settlement model: P(settle within 180 days), time to settlement, and expected value per case.

Training data are monthly snapshots of open (retained, non-terminal) cases.
Features use only information dated on or before the snapshot. Time-based
split with non-overlapping label windows:

    train snapshots  2024-12 .. 2025-06  (labels observed through 2025-12)
    test snapshots   2026-01 .. 2026-05  (labels observed through 2026-11)

Models: logistic regression baseline vs histogram gradient boosting.
Expected value per open case = P(eventual settlement | tort, stage)
x E[net fee] discounted at the facility rate over the expected time to cash.

    python -m ml.settlement_model
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, timedelta

import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingClassifier, HistGradientBoostingRegressor
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, brier_score_loss, mean_absolute_error, roc_auc_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, OrdinalEncoder, StandardScaler

from ml.common import DISCOUNT_RATE, connect, df, latest_data_date, save_metrics, write_table

HORIZON_DAYS = 180
TRAIN_SNAPSHOTS = pd.date_range("2024-12-31", "2025-06-30", freq="ME").date.tolist()
TEST_SNAPSHOTS = pd.date_range("2026-01-31", "2026-05-31", freq="ME").date.tolist()
CATEGORICAL = ["tort_id", "stage"]
NUMERIC = ["days_in_stage", "case_age_days", "injury_severity", "fee_pct", "referral_pct", "has_co_counsel",
           "costs_to_date", "n_events", "tort_settle_rate_90d"]
FEATURES = CATEGORICAL + NUMERIC


def snapshot_features(con, snapshots: list[date]) -> pd.DataFrame:
    """One row per (snapshot, open case) with point-in-time features and the eventual settlement date."""
    frame = df(con, """
        WITH snaps AS (SELECT unnest(?::DATE[]) AS s),
        open AS (
            SELECT sn.s, sp.case_id, sp.stage, sp.stage_start
            FROM snaps sn JOIN intermediate.int_case_stage_spells sp
              ON sp.stage_start <= sn.s AND (sp.stage_end IS NULL OR sp.stage_end > sn.s)
            WHERE NOT sp.is_terminal AND sp.stage <> 'intake'
        ),
        events AS (
            SELECT o.s, o.case_id, count(*) AS n_events
            FROM open o JOIN intermediate.int_case_stage_spells sp ON sp.case_id = o.case_id AND sp.stage_start <= o.s
            GROUP BY 1, 2
        ),
        costs AS (
            SELECT o.s, o.case_id, sum(g.debit) AS costs_to_date
            FROM open o JOIN marts.fct_gl g
              ON g.case_id = o.case_id AND g.account_id = '1200' AND g.source IN ('AP', 'OPENING') AND g.entry_date <= o.s
            GROUP BY 1, 2
        ),
        tort_open AS (
            SELECT o.s, c.tort_id, count(*) AS n_open FROM open o JOIN marts.dim_case c USING (case_id) GROUP BY 1, 2
        ),
        tort_settled AS (
            SELECT sn.s, st.tort_id, count(*) AS n_settled
            FROM snaps sn JOIN staging.stg_case_management__settlements st
              ON st.agreed_date > sn.s - 90 AND st.agreed_date <= sn.s
            GROUP BY 1, 2
        )
        SELECT o.s AS snapshot, o.case_id, c.tort_id, o.stage,
               o.s - o.stage_start AS days_in_stage, o.s - c.intake_date AS case_age_days,
               c.injury_severity, c.fee_pct, c.referral_pct, CAST(c.has_co_counsel AS INTEGER) AS has_co_counsel,
               coalesce(cs.costs_to_date, 0) AS costs_to_date, e.n_events,
               coalesce(ts.n_settled, 0) / t.n_open AS tort_settle_rate_90d,
               c.settlement_agreed_date, c.gross_settlement, c.outcome
        FROM open o
        JOIN marts.dim_case c USING (case_id)
        JOIN events e ON e.s = o.s AND e.case_id = o.case_id
        LEFT JOIN costs cs ON cs.s = o.s AND cs.case_id = o.case_id
        JOIN tort_open t ON t.s = o.s AND t.tort_id = c.tort_id
        LEFT JOIN tort_settled ts ON ts.s = o.s AND ts.tort_id = c.tort_id
    """, [snapshots])
    frame["snapshot"] = pd.to_datetime(frame.snapshot)
    frame["settlement_agreed_date"] = pd.to_datetime(frame.settlement_agreed_date)
    frame["days_to_settle"] = (frame.settlement_agreed_date - frame.snapshot).dt.days
    frame["settles_in_horizon"] = frame.days_to_settle.between(1, HORIZON_DAYS).astype(int)
    for c in ("costs_to_date", "fee_pct", "referral_pct", "tort_settle_rate_90d"):
        frame[c] = frame[c].astype(float)
    return frame


def gbm_classifier() -> Pipeline:
    pre = ColumnTransformer([("cat", OrdinalEncoder(handle_unknown="use_encoded_value", unknown_value=-1), CATEGORICAL)],
                            remainder="passthrough")
    model = HistGradientBoostingClassifier(max_iter=200, learning_rate=0.05, max_leaf_nodes=15, min_samples_leaf=200,
                                           l2_regularization=1.0, categorical_features=[0, 1], random_state=0)
    return Pipeline([("pre", pre), ("model", model)])


def logistic_classifier() -> Pipeline:
    pre = ColumnTransformer([("cat", OneHotEncoder(handle_unknown="ignore"), CATEGORICAL),
                             ("num", StandardScaler(), NUMERIC)])
    return Pipeline([("pre", pre), ("model", LogisticRegression(max_iter=2000))])


def time_regressor() -> Pipeline:
    pre = ColumnTransformer([("cat", OrdinalEncoder(handle_unknown="use_encoded_value", unknown_value=-1), CATEGORICAL)],
                            remainder="passthrough")
    model = HistGradientBoostingRegressor(max_iter=300, learning_rate=0.05, categorical_features=[0, 1],
                                          loss="absolute_error", random_state=0)
    return Pipeline([("pre", pre), ("model", model)])


CANDIDATES = {"gradient_boosting": lambda: gbm_classifier(), "logistic_baseline": lambda: logistic_classifier()}
VALIDATION_FROM = date(2025, 5, 1)


@dataclass
class SettlementModels:
    classifier: Pipeline
    timer: Pipeline
    p_eventual: pd.DataFrame  # tort, stage -> P(eventual settlement) among resolved cases
    remaining_days: pd.DataFrame  # tort, stage -> median days from snapshot to settlement
    gross_by_tort_severity: pd.DataFrame


def evaluate(con) -> dict:
    """Fit on train snapshots, score test snapshots; returns metrics."""
    train = snapshot_features(con, TRAIN_SNAPSHOTS)
    test = snapshot_features(con, TEST_SNAPSHOTS)
    y_tr, y_te = train.settles_in_horizon, test.settles_in_horizon
    metrics: dict = {"train_snapshots": f"{TRAIN_SNAPSHOTS[0]} .. {TRAIN_SNAPSHOTS[-1]}",
                     "test_snapshots": f"{TEST_SNAPSHOTS[0]} .. {TEST_SNAPSHOTS[-1]}",
                     "horizon_days": HORIZON_DAYS, "train_rows": len(train), "test_rows": len(test),
                     "train_positive_rate": float(y_tr.mean()), "test_positive_rate": float(y_te.mean())}
    # model selection on a validation slice *inside* the training period (never on test)
    val_mask = train.snapshot >= pd.Timestamp(VALIDATION_FROM)
    for name, factory in CANDIDATES.items():
        m = factory().fit(train.loc[~val_mask, FEATURES], y_tr[~val_mask])
        metrics.setdefault("validation_auc", {})[name] = float(
            roc_auc_score(y_tr[val_mask], m.predict_proba(train.loc[val_mask, FEATURES])[:, 1]))
        model = factory().fit(train[FEATURES], y_tr)
        p = model.predict_proba(test[FEATURES])[:, 1]
        metrics[name] = {"auc": float(roc_auc_score(y_te, p)),
                         "average_precision": float(average_precision_score(y_te, p)),
                         "brier": float(brier_score_loss(y_te, p))}
    metrics["selected_model"] = max(metrics["validation_auc"], key=metrics["validation_auc"].get)
    pos_tr = train[train.settles_in_horizon == 1]
    pos_te = test[test.settles_in_horizon == 1]
    timer = time_regressor().fit(pos_tr[FEATURES], pos_tr.days_to_settle)
    pred = timer.predict(pos_te[FEATURES])
    naive = np.full(len(pos_te), pos_tr.days_to_settle.median())
    metrics["time_to_settle"] = {"mae_days": float(mean_absolute_error(pos_te.days_to_settle, pred)),
                                 "baseline_median_mae_days": float(mean_absolute_error(pos_te.days_to_settle, naive)),
                                 "test_cases": len(pos_te)}
    return metrics


def fit_production(con, as_of: date, model_name: str = "gradient_boosting") -> SettlementModels:
    """Refit the selected model on every snapshot whose label window has fully elapsed by ``as_of``."""
    last = as_of - timedelta(days=HORIZON_DAYS)
    snaps = pd.date_range("2024-12-31", last, freq="ME").date.tolist()
    data = snapshot_features(con, snaps)
    clf = CANDIDATES[model_name]().fit(data[FEATURES], data.settles_in_horizon)
    pos = data[data.settles_in_horizon == 1]
    timer = time_regressor().fit(pos[FEATURES], pos.days_to_settle)
    resolved = data[data.outcome.notna()]
    p_eventual = (resolved.assign(settled=(resolved.outcome == "settled").astype(float))
                  .groupby(["tort_id", "stage"]).settled.mean().rename("p_eventual").reset_index())
    remaining = (data[data.days_to_settle > 0].groupby(["tort_id", "stage"]).days_to_settle.median()
                 .rename("median_remaining_days").reset_index())
    gross = df(con, """
        SELECT tort_id, injury_severity, avg(gross_settlement) AS expected_gross
        FROM marts.dim_case WHERE gross_settlement IS NOT NULL GROUP BY 1, 2
    """)
    return SettlementModels(clf, timer, p_eventual, remaining, gross)


def score_open_cases(con, models: SettlementModels, as_of: date) -> pd.DataFrame:
    cur = snapshot_features(con, [as_of])
    cur["p_settle_180d"] = models.classifier.predict_proba(cur[FEATURES])[:, 1]
    cur["days_if_settles_180d"] = models.timer.predict(cur[FEATURES]).clip(1, HORIZON_DAYS)
    cur = (cur.merge(models.p_eventual, on=["tort_id", "stage"], how="left")
              .merge(models.remaining_days, on=["tort_id", "stage"], how="left")
              .merge(models.gross_by_tort_severity, on=["tort_id", "injury_severity"], how="left"))
    cur["p_eventual"] = cur[["p_eventual", "p_settle_180d"]].max(axis=1).fillna(cur.p_settle_180d)
    later = cur.median_remaining_days.fillna(cur.median_remaining_days.median()).clip(lower=HORIZON_DAYS)
    cur["expected_days_to_settle"] = cur.p_settle_180d * cur.days_if_settles_180d + (1 - cur.p_settle_180d) * later
    cur["expected_net_fee"] = cur.expected_gross.astype(float) * cur.fee_pct * (1 - cur.referral_pct)
    discount = (1 + DISCOUNT_RATE) ** (-(cur.expected_days_to_settle + 45) / 365)  # + ~45 days to funding
    cur["expected_value"] = cur.p_eventual * cur.expected_net_fee * discount
    cols = ["case_id", "tort_id", "stage", "injury_severity", "p_settle_180d", "p_eventual",
            "expected_days_to_settle", "expected_net_fee", "expected_value", "costs_to_date"]
    out = cur[cols].copy()
    out.insert(0, "as_of", as_of)
    return out


def run(con, as_of: date | None = None) -> dict:
    metrics = evaluate(con)
    as_of = as_of or latest_data_date(con)
    scores = score_open_cases(con, fit_production(con, as_of, metrics["selected_model"]), as_of)
    write_table(con, "case_scores", scores, replace_where=f"as_of = DATE '{as_of}'")
    metrics["scored_open_cases"] = len(scores)
    metrics["portfolio_expected_value"] = float(scores.expected_value.sum())
    save_metrics("settlement_model", metrics)
    return {"metrics": metrics, "scores": scores}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--as-of", type=date.fromisoformat)
    args = ap.parse_args(argv)
    con = connect()
    out = run(con, args.as_of)
    m = out["metrics"]
    print(f"P(settle within {m['horizon_days']}d): train {m['train_snapshots']} ({m['train_rows']:,} rows), "
          f"test {m['test_snapshots']} ({m['test_rows']:,} rows, {m['test_positive_rate']:.1%} positive)")
    print(f"  validation AUC (inside training period): {m['validation_auc']} -> selected {m['selected_model']}")
    for name in ("gradient_boosting", "logistic_baseline"):
        print(f"  {name:<18} test AUC={m[name]['auc']:.3f}  AP={m[name]['average_precision']:.3f}  "
              f"Brier={m[name]['brier']:.3f}")
    t = m["time_to_settle"]
    print(f"Time to settle (cases settling within horizon): MAE {t['mae_days']:.1f} days "
          f"vs {t['baseline_median_mae_days']:.1f} for median baseline ({t['test_cases']} cases)")
    s = out["scores"]
    print(f"Scored {len(s):,} open cases; portfolio EV ${s.expected_value.sum():,.0f}")
    print(s.groupby("tort_id")[["p_settle_180d", "expected_value"]].agg({"p_settle_180d": "mean",
                                                                          "expected_value": "sum"}).round(3))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
