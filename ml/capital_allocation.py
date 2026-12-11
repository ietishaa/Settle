"""Capital allocation: which tort portfolios to fund next quarter, given cash constraints.

Unit economics per newly signed case, by tort (from history):
    capital  = client acquisition cost + case costs advanced
    payoff   = P(eventual settlement) x (net fee + reimbursed costs)
    NPV      = payoff discounted at the facility rate over time-to-cash - capital

Deployable budget = worst projected operating cash over the next 13 weeks
(p10 path of the cash forecast) + a share of undrawn facility - the cash floor.
Each tort's lead supply caps volume: up to its recent quarterly run-rate at
base CAC, then up to +50% more at 30% higher CAC (diminishing returns).
Tranches are funded greedily by NPV per dollar until the budget runs out.

    python -m ml.capital_allocation [--budget 3000000]
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date

import pandas as pd

from generators.config import CASH_FLOOR
from ml.common import DISCOUNT_RATE, connect, df, latest_data_date, save_metrics, write_table

FACILITY_SHARE = 0.5  # share of undrawn facility we are willing to commit to growth
EXTRA_VOLUME = 0.5
EXTRA_CAC_MULTIPLIER = 1.3
FUNDING_LAG_DAYS = 80  # agreement -> finalized -> funded -> swept


def unit_economics(con, as_of: date) -> pd.DataFrame:
    """Per-tort economics of one newly signed case, from the trailing 12 months (CAC, volume) and history."""
    ue = df(con, """
        WITH win AS (SELECT CAST(? AS DATE) - 365 AS start_d, CAST(? AS DATE) AS end_d),
        mkt AS (
            SELECT tort_id, sum(natural_amount) AS marketing FROM marts.fct_gl, win
            WHERE account_id = '5200' AND tort_id IS NOT NULL AND entry_date > start_d AND entry_date <= end_d GROUP BY 1
        ),
        signed AS (
            SELECT tort_id, count(*) AS signed_12m FROM marts.dim_case, win
            WHERE retained_date > start_d AND retained_date <= end_d GROUP BY 1
        ),
        settled AS (
            SELECT e.tort_id, avg(e.fee_revenue - e.referral_fee_expense) AS net_fee,
                   avg(e.costs_reimbursed) AS costs_recovered, avg(d.days_to_settlement) AS days_to_settle
            FROM marts.fct_case_economics e JOIN marts.dim_case d USING (case_id)
            WHERE e.outcome = 'settled' AND e.fee_revenue > 0 GROUP BY 1
        ),
        costs AS (
            SELECT tort_id, avg(costs_advanced) AS costs_per_case
            FROM marts.fct_case_economics WHERE was_retained AND outcome IS NOT NULL GROUP BY 1
        ),
        p AS (SELECT tort_id, p_settle FROM intermediate.int_stage_settlement_rates WHERE stage = 'retained')
        SELECT t.tort_id, t.tort_name, m.marketing / s.signed_12m AS cac, s.signed_12m / 4.0 AS quarterly_run_rate,
               c.costs_per_case, p.p_settle, st.net_fee, st.costs_recovered, st.days_to_settle
        FROM (SELECT DISTINCT tort_id, tort_name FROM marts.dim_case) t
        JOIN mkt m USING (tort_id) JOIN signed s USING (tort_id) JOIN settled st USING (tort_id)
        JOIN costs c USING (tort_id) JOIN p USING (tort_id)
    """, [as_of, as_of])
    for c in ue.columns.drop(["tort_id", "tort_name"]):
        ue[c] = ue[c].astype(float)
    ue["years_to_cash"] = (ue.days_to_settle + FUNDING_LAG_DAYS) / 365
    ue["discount"] = (1 + DISCOUNT_RATE) ** (-ue.years_to_cash)
    ue["capital_per_case"] = ue.cac + ue.costs_per_case
    ue["expected_payoff"] = ue.p_settle * (ue.net_fee + ue.costs_recovered)
    ue["npv_per_case"] = ue.expected_payoff * ue.discount - ue.capital_per_case
    ue["npv_per_dollar"] = ue.npv_per_case / ue.capital_per_case
    ue["annualized_return"] = (ue.expected_payoff / ue.capital_per_case) ** (1 / ue.years_to_cash) - 1
    return ue.sort_values("npv_per_dollar", ascending=False).reset_index(drop=True)


def deployable_budget(con, as_of: date) -> dict[str, float]:
    """Cash available for new case acquisition next quarter without breaching the cash floor."""
    fc = df(con, "SELECT * FROM ml.cash_forecast WHERE as_of = (SELECT max(as_of) FROM ml.cash_forecast)")
    col = "projected_cash_p10" if "projected_cash_p10" in fc and fc.projected_cash_p10.notna().all() \
        else "projected_operating_cash"
    trough = float(fc[col].min())
    fac = con.execute("""
        SELECT f.commitment_amount, t.principal_balance_after
        FROM staging.stg_litigation_funding__facilities f,
             (SELECT principal_balance_after FROM staging.stg_litigation_funding__facility_transactions
              WHERE txn_date <= ? ORDER BY txn_date DESC, txn_id DESC LIMIT 1) t
    """, [as_of]).fetchall()[0]
    undrawn = float(fac[0] - fac[1])
    budget = max(0.0, trough + FACILITY_SHARE * undrawn - CASH_FLOOR)
    return {"cash_trough_13wk": trough, "cash_trough_basis": col, "undrawn_facility": undrawn,
            "cash_floor": float(CASH_FLOOR), "deployable_budget": budget}


@dataclass
class Tranche:
    tort_id: str
    tier: str
    cases: int
    capital_per_case: float
    npv_per_case: float


def allocate(ue: pd.DataFrame, budget: float) -> pd.DataFrame:
    """Greedy fractional knapsack over (tort, tier) tranches ranked by NPV per dollar."""
    tranches = []
    for r in ue.itertuples():
        base = int(round(r.quarterly_run_rate))
        extra = int(round(r.quarterly_run_rate * EXTRA_VOLUME))
        cap2 = r.cac * EXTRA_CAC_MULTIPLIER + r.costs_per_case
        npv2 = r.expected_payoff * r.discount - cap2
        tranches += [Tranche(r.tort_id, "run-rate", base, r.capital_per_case, r.npv_per_case),
                     Tranche(r.tort_id, "expansion", extra, cap2, npv2)]
    tranches.sort(key=lambda t: t.npv_per_case / t.capital_per_case, reverse=True)
    rows, left = [], budget
    for t in tranches:
        funded = 0
        if t.npv_per_case > 0 and left > 0:
            funded = min(t.cases, int(left // t.capital_per_case))
            left -= funded * t.capital_per_case
        rows.append({"tort_id": t.tort_id, "tier": t.tier, "available_cases": t.cases, "funded_cases": funded,
                     "capital_per_case": t.capital_per_case, "npv_per_case": t.npv_per_case,
                     "capital": funded * t.capital_per_case, "expected_npv": funded * t.npv_per_case})
    return pd.DataFrame(rows)


def run(con, as_of: date | None = None, budget: float | None = None) -> dict:
    as_of = as_of or latest_data_date(con)
    ue = unit_economics(con, as_of)
    constraint = deployable_budget(con, as_of)
    budget = constraint["deployable_budget"] if budget is None else budget
    plan = allocate(ue, budget)
    by_tort = (plan.groupby("tort_id")[["funded_cases", "capital", "expected_npv"]].sum()
               .reindex(ue.tort_id).reset_index())
    rec = ue.merge(by_tort, on="tort_id")
    rec["recommendation"] = rec.apply(
        lambda r: "expand" if r.funded_cases > round(r.quarterly_run_rate) else
        ("maintain" if r.funded_cases >= round(r.quarterly_run_rate) * 0.95 else
         ("reduce" if r.funded_cases > 0 else "pause")), axis=1)
    rec.insert(0, "as_of", as_of)
    rec["budget"] = budget
    write_table(con, "capital_allocation", rec, replace_where=f"as_of = DATE '{as_of}'")
    summary = {**constraint, "budget_used": float(plan.capital.sum()), "expected_npv": float(plan.expected_npv.sum()),
               "funded_cases": int(plan.funded_cases.sum()),
               "recommendations": dict(zip(rec.tort_id, rec.recommendation))}
    save_metrics("capital_allocation", summary)
    return {"unit_economics": ue, "plan": plan, "recommendation": rec, "summary": summary}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--as-of", type=date.fromisoformat)
    ap.add_argument("--budget", type=float, help="override the cash-derived budget")
    args = ap.parse_args(argv)
    out = run(connect(), args.as_of, args.budget)
    s = out["summary"]
    print(f"Deployable budget ${s['deployable_budget']:,.0f} (13-wk cash trough ${s['cash_trough_13wk']:,.0f} "
          f"[{s['cash_trough_basis']}] + {FACILITY_SHARE:.0%} of undrawn ${s['undrawn_facility']:,.0f} "
          f"- floor ${s['cash_floor']:,.0f})")
    cols = ["tort_id", "cac", "capital_per_case", "p_settle", "net_fee", "years_to_cash", "npv_per_case",
            "npv_per_dollar", "annualized_return", "quarterly_run_rate", "funded_cases", "capital", "recommendation"]
    print(out["recommendation"][cols].round(2).to_string(index=False))
    print(f"Funded {s['funded_cases']:,} cases, ${s['budget_used']:,.0f} capital, expected NPV ${s['expected_npv']:,.0f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
