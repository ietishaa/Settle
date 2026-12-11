"""13-week operating cash flow forecast (driver-based), with a time-based backtest.

Inflows are earned fees + reimbursed costs swept from the IOLTA trust account.
They are forecast from what is knowable at the forecast origin:

* receivables: settlements finalized but not yet swept, scheduled with the
  empirical finalized -> sweep lag distribution, conditioned on age;
* agreed settlements not yet finalized, with the agreed -> sweep lag;
* settlements not yet agreed: trailing weekly agreement value pushed through
  the agreed -> sweep lag.

Outflows: payroll on its known semi-monthly schedule at the latest run-rate;
facility interest on its monthly date; other categories at a trailing
13-week run-rate. Financing flows (draws, repayments, distributions) are
excluded: this is cash flow *before* financing decisions.

Backtest: lag distributions are fitted on data before ``TRAIN_END`` only;
every weekly origin in the test window uses only information dated before
the origin. Baseline: trailing 13-week mean.

    python -m ml.forecast_cash
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, timedelta

import numpy as np
import pandas as pd

from ml.common import connect, df, latest_data_date, save_metrics, write_table

TRAIN_END = date(2026, 1, 1)
HORIZON_WEEKS = 13
INFLOW_CATS = ("trust_transfer",)
OUTFLOW_CATS = ("payroll", "vendor_payment", "referral_fee", "funding_interest", "bank_fee")
MAX_LAG = 400


@dataclass
class CashData:
    cash: pd.DataFrame  # operating account transactions
    settlements: pd.DataFrame  # with sweep_date / sweep_amount
    avg_costs: float


def load(con) -> CashData:
    cash = df(con, """
        SELECT posted_date, amount, cash_category, running_balance, bank_txn_id
        FROM marts.fct_cash WHERE bank_account_type = 'operating' ORDER BY posted_date, bank_txn_id
    """)
    cash["posted_date"] = pd.to_datetime(cash.posted_date)
    cash["amount"] = cash.amount.astype(float)
    cash["running_balance"] = cash.running_balance.astype(float)
    s = df(con, """
        SELECT s.settlement_id, s.agreed_date, s.finalized_date, s.fee_amount, s.case_costs_reimbursed,
               t.posted_date AS sweep_date, t.amount AS sweep_amount
        FROM staging.stg_case_management__settlements s
        LEFT JOIN marts.fct_cash t ON t.reference = s.settlement_id AND t.cash_category = 'trust_transfer'
                                  AND t.bank_account_type = 'operating'
    """)
    for c in ("agreed_date", "finalized_date", "sweep_date"):
        s[c] = pd.to_datetime(s[c])
    for c in ("fee_amount", "case_costs_reimbursed", "sweep_amount"):
        s[c] = s[c].astype(float)
    train = s[s.sweep_date < pd.Timestamp(TRAIN_END)]
    return CashData(cash, s, float(train.case_costs_reimbursed.mean()))


def lag_pmf(days: pd.Series) -> np.ndarray:
    """Empirical probability mass over 0..MAX_LAG days."""
    counts = np.bincount(np.clip(days.dropna().astype(int), 0, MAX_LAG), minlength=MAX_LAG + 1).astype(float)
    return counts / counts.sum()


@dataclass
class LagModel:
    finalized_to_sweep: np.ndarray
    agreed_to_sweep: np.ndarray

    @classmethod
    def fit(cls, s: pd.DataFrame, before: date) -> "LagModel":
        tr = s[s.sweep_date < pd.Timestamp(before)]
        return cls(lag_pmf((tr.sweep_date - tr.finalized_date).dt.days),
                   lag_pmf((tr.sweep_date - tr.agreed_date).dt.days))


def _place(pmf: np.ndarray, age: int, amount: float, horizon_days: int) -> np.ndarray:
    """Spread ``amount`` over future days given the item is ``age`` days old and not yet swept."""
    out = np.zeros(horizon_days)
    tail = pmf[age + 1:] if age + 1 <= MAX_LAG else np.array([])
    if tail.sum() <= 0:
        out[0] = amount  # overdue: expect it now
        return out
    cond = tail / tail.sum()
    n = min(len(cond), horizon_days)
    out[:n] = amount * cond[:n]
    return out


def forecast(data: CashData, lags: LagModel, origin: date, weeks: int = HORIZON_WEEKS) -> pd.DataFrame:
    """Weekly inflow / outflow / net forecast for [origin, origin + 7*weeks) using info before ``origin``."""
    o = pd.Timestamp(origin)
    H = weeks * 7
    s, cash = data.settlements, data.cash
    hist = cash[cash.posted_date < o]
    daily_in = np.zeros(H)

    recv = s[(s.finalized_date < o) & ((s.sweep_date >= o) | s.sweep_date.isna())]
    for f, fee, costs in zip(recv.finalized_date, recv.fee_amount, recv.case_costs_reimbursed):
        daily_in += _place(lags.finalized_to_sweep, (o - f).days, fee + costs, H)
    agreed = s[(s.agreed_date < o) & ((s.finalized_date >= o) | s.finalized_date.isna())]
    for a, fee in zip(agreed.agreed_date, agreed.fee_amount):
        daily_in += _place(lags.agreed_to_sweep, (o - a).days, fee + data.avg_costs, H)
    recent = s[(s.agreed_date >= o - pd.Timedelta(days=84)) & (s.agreed_date < o)]
    per_day = (recent.fee_amount.sum() + len(recent) * data.avg_costs) / 84
    for d in range(H):  # settlements agreed on future day d
        n = H - d
        daily_in[d:] += per_day * lags.agreed_to_sweep[:n]

    out = np.zeros(H)
    payroll = hist[hist.cash_category == "payroll"]
    if len(payroll):
        last_run = payroll.groupby("posted_date").amount.sum().iloc[-1] * -1
        for d in range(H):
            if (o + pd.Timedelta(days=d)).date() in _payroll_days(o.date(), H):
                out[d] += last_run
    interest = hist[hist.cash_category == "funding_interest"]
    if len(interest):
        last_int = -interest.amount.iloc[-1]
        for d in range(H):
            day = (o + pd.Timedelta(days=d)).date()
            if day == _interest_day(day):
                out[d] += last_int
    window = hist[hist.posted_date >= o - pd.Timedelta(days=91)]
    other = -window[window.cash_category.isin(("vendor_payment", "referral_fee", "bank_fee"))].amount.sum() / 91
    out += other

    weeks_idx = np.arange(H) // 7
    res = pd.DataFrame({"week": weeks_idx, "inflow": daily_in, "outflow": out}).groupby("week").sum()
    res["net"] = res.inflow - res.outflow
    res.index = [origin + timedelta(days=7 * int(w)) for w in res.index]
    res.index.name = "week_start"
    return res


def baseline(data: CashData, origin: date, weeks: int = HORIZON_WEEKS) -> pd.DataFrame:
    o = pd.Timestamp(origin)
    window = data.cash[(data.cash.posted_date < o) & (data.cash.posted_date >= o - pd.Timedelta(days=91))]
    inflow = window[window.cash_category.isin(INFLOW_CATS)].amount.sum() / 13
    outflow = -window[window.cash_category.isin(OUTFLOW_CATS)].amount.sum() / 13
    idx = pd.Index([origin + timedelta(days=7 * w) for w in range(weeks)], name="week_start")
    return pd.DataFrame({"inflow": inflow, "outflow": outflow, "net": inflow - outflow}, index=idx)


def actuals(data: CashData, origin: date, weeks: int = HORIZON_WEEKS) -> pd.DataFrame:
    o = pd.Timestamp(origin)
    c = data.cash[(data.cash.posted_date >= o) & (data.cash.posted_date < o + pd.Timedelta(days=7 * weeks))].copy()
    c["week"] = (c.posted_date - o).dt.days // 7
    inflow = c[c.cash_category.isin(INFLOW_CATS)].groupby("week").amount.sum()
    outflow = -c[c.cash_category.isin(OUTFLOW_CATS)].groupby("week").amount.sum()
    res = pd.DataFrame({"inflow": inflow, "outflow": outflow}).reindex(range(weeks)).fillna(0.0)
    res["net"] = res.inflow - res.outflow
    res.index = pd.Index([origin + timedelta(days=7 * int(w)) for w in res.index], name="week_start")
    return res


def _payroll_days(start: date, days: int) -> set[date]:
    out: set[date] = set()
    d = start.replace(day=1)
    while d <= start + timedelta(days=days + 31):
        nxt = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
        for pay in (d.replace(day=15), nxt - timedelta(days=1)):
            while pay.weekday() >= 5:
                pay -= timedelta(days=1)
            out.add(pay)
        d = nxt
    return out


def _interest_day(day: date) -> date:
    pay = day.replace(day=10)
    while pay.weekday() >= 5:
        pay += timedelta(days=1)
    return pay


def mape(actual: np.ndarray, pred: np.ndarray) -> float:
    mask = np.abs(actual) > 1e-6
    return float(np.mean(np.abs((actual[mask] - pred[mask]) / actual[mask])))


def backtest(data: CashData, test_start: date = TRAIN_END, last_origin: date | None = None) -> dict:
    """Weekly origins in the test window; returns metrics for the driver model and the baseline."""
    lags = LagModel.fit(data.settlements, TRAIN_END)
    end = data.cash.posted_date.max().date()
    last_origin = last_origin or end - timedelta(days=7 * HORIZON_WEEKS)
    origin = test_start + timedelta(days=(7 - test_start.weekday()) % 7)
    rows = []
    while origin <= last_origin:
        a = actuals(data, origin)
        for name, f in (("driver", forecast(data, lags, origin)), ("baseline", baseline(data, origin))):
            for h, (wk, r) in enumerate(f.iterrows(), start=1):
                rows.append({"model": name, "origin": origin, "horizon": h, "week_start": wk,
                             "inflow": r.inflow, "outflow": r.outflow, "net": r.net,
                             "act_inflow": a.loc[wk, "inflow"], "act_outflow": a.loc[wk, "outflow"],
                             "act_net": a.loc[wk, "net"]})
        origin += timedelta(days=7)
    bt = pd.DataFrame(rows)
    metrics = {"test_window": f"{test_start} .. {last_origin + timedelta(days=7 * HORIZON_WEEKS)}",
               "train_end": str(TRAIN_END), "origins": int(bt.origin.nunique())}
    for name, g in bt.groupby("model"):
        cum = g.groupby("origin")[["net", "act_net", "inflow", "act_inflow"]].sum()
        metrics[name] = {
            "mape_weekly_inflow": mape(g.act_inflow.values, g.inflow.values),
            "mape_weekly_outflow": mape(g.act_outflow.values, g.outflow.values),
            "mape_13wk_inflow": mape(cum.act_inflow.values, cum.inflow.values),
            "mape_13wk_net_cash_flow": mape(cum.act_net.values, cum.net.values),
            "wape_weekly_net": float(np.abs(g.act_net - g.net).sum() / np.abs(g.act_net).sum()),
        }
    return {"metrics": metrics, "backtest": bt}


def production_forecast(con, data: CashData, origin: date, bt: pd.DataFrame | None = None) -> pd.DataFrame:
    """13-week forecast from ``origin`` with p10/p90 bands from backtest residuals and projected cash."""
    lags = LagModel.fit(data.settlements, origin)
    f = forecast(data, lags, origin).reset_index()
    f["horizon"] = range(1, len(f) + 1)
    if bt is not None and len(bt):
        res = bt[bt.model == "driver"].assign(err=lambda d: d.act_net - d.net).groupby("horizon").err
        f["net_p10"] = f.net + f.horizon.map(res.quantile(0.1))
        f["net_p90"] = f.net + f.horizon.map(res.quantile(0.9))
    start_cash = float(data.cash[data.cash.posted_date < pd.Timestamp(origin)].running_balance.iloc[-1])
    f["projected_operating_cash"] = start_cash + f.net.cumsum()
    if "net_p10" in f:
        f["projected_cash_p10"] = start_cash + f.net_p10.cumsum()
    f.insert(0, "as_of", origin)
    return f


def run(con, origin: date | None = None) -> dict:
    data = load(con)
    result = backtest(data)
    origin = origin or latest_data_date(con) + timedelta(days=1)
    fc = production_forecast(con, data, origin, result["backtest"])
    write_table(con, "cash_forecast", fc, replace_where=f"as_of = DATE '{origin}'")
    save_metrics("cash_forecast", result["metrics"])
    return {"metrics": result["metrics"], "forecast": fc}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--as-of", type=date.fromisoformat)
    args = ap.parse_args(argv)
    con = connect()
    out = run(con, args.as_of)
    m = out["metrics"]
    print(f"Backtest {m['test_window']} ({m['origins']} weekly origins, lags fit on data before {m['train_end']})")
    for model in ("driver", "baseline"):
        print(f"  {model:<9} " + "  ".join(f"{k}={v:.1%}" for k, v in m[model].items()))
    cols = ["week_start", "inflow", "outflow", "net", "projected_operating_cash"]
    print(out["forecast"][cols].round(0).to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
