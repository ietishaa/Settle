"""Settle executive finance dashboard.

    streamlit run dashboard/app.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from dashboard import data as D  # noqa: E402

st.set_page_config(page_title="Settle | Finance Intelligence", layout="wide")

STAGE_COLORS = dict(zip(D.STAGE_ORDER, ["#84b9f3", "#519ced", "#257de0", "#1b64be", "#0f4a96"]))  # ordinal blue ramp
STATUS_LABEL = {"pass": "✅ pass", "warn": "⚠️ warn", "fail": "❌ fail", "error": "❌ error"}
TEXT_SECONDARY = "#666666"


# --------------------------------------------------------------------------- helpers
def money(v: float | None, digits: int = 1) -> str:
    if v is None or pd.isna(v):
        return "–"
    sign, a = ("-" if v < 0 else ""), abs(v)  # leading minus so st.metric reads the delta as negative
    if a >= 1e6:
        return f"{sign}${a / 1e6:,.{digits}f}M"
    if a >= 1e3:
        return f"{sign}${a / 1e3:,.{digits}f}K"
    return f"{sign}${a:,.0f}"


def style(fig: go.Figure, height: int = 340, y_title: str | None = None) -> go.Figure:
    fig.update_layout(
        template="plotly_white", height=height, margin=dict(l=10, r=10, t=30, b=10),
        legend=dict(orientation="h", yanchor="bottom", y=1.02, x=0, title=None),
        hovermode="x unified", barcornerradius=4, bargap=0.25, font=dict(size=12),
    )
    fig.update_xaxes(showgrid=False, title=None)
    fig.update_yaxes(gridcolor="#eeeeee", zeroline=True, zerolinecolor="#cccccc", title=y_title)
    fig.update_traces(selector=dict(type="scatter"), line=dict(width=2))
    return fig


def signed_money(v: float | None) -> str:
    """Whole-dollar table format with the minus sign before the dollar sign."""
    if v is None or pd.isna(v):
        return "–"
    return f"-${abs(v):,.0f}" if v < 0 else f"${v:,.0f}"


def plain_dates(df: pd.DataFrame) -> pd.DataFrame:
    """Show midnight-only datetime columns as dates in tables."""
    df = df.copy()
    for c in df.columns:
        if pd.api.types.is_datetime64_any_dtype(df[c]) and (df[c].dropna().dt.normalize() == df[c].dropna()).all():
            df[c] = df[c].dt.date
    return df


def table(df: pd.DataFrame, label: str = "Data table") -> None:
    with st.expander(label):
        st.dataframe(df, width="stretch", hide_index=True)


@st.cache_data(ttl=300)
def load(name: str, *args):
    """Open a short-lived read-only connection per query so the daily pipeline can still take the write lock."""
    con = D.connect()
    try:
        return getattr(D, name)(con, *args)
    finally:
        con.close()


# --------------------------------------------------------------------------- page
try:
    periods = load("periods")
except Exception as exc:  # warehouse missing or locked by a running pipeline
    st.error(f"Cannot open the warehouse at {D.DEFAULT_DB}: {exc}\n\n"
             "Run the pipeline first (`python -m pipelines.daily_flow`), or retry once a running pipeline finishes.")
    st.stop()

kpis = load("firm_kpis")
complete = periods[periods.is_complete]

st.title("Settle — Finance Intelligence")
st.caption("Mass-tort firm finance: automated daily from case management, ledger, funding and bank feeds. "
           f"Data through {periods.data_through.max():%b %d, %Y}."
           + (" Demo snapshot of synthetic data." if D.DEFAULT_DB == D.DEMO_DB else ""))

f1, f2, _ = st.columns([1, 3, 2])
period_options = list(complete.period)[::-1]
closed = complete.set_index("period").is_closed
# default to the latest closed month; fall back to the latest complete month if none has closed yet
default_idx = next((i for i, p in enumerate(period_options) if closed[p]), 0)
period = f1.selectbox("Month", period_options, index=default_idx,
                      format_func=lambda p: p + ("" if closed[p] else " (pre-close)"))
torts = f2.multiselect("Torts", D.TORT_ORDER, default=D.TORT_ORDER)
prior = kpis.index[kpis.index.get_loc(period) - 1] if kpis.index.get_loc(period) > 0 else None


def kpi(name: str, p: str | None = period):
    if p is None or name not in kpis.columns:
        return None
    v = kpis.loc[p, name]
    return None if pd.isna(v) else float(v)


def delta(name: str, fmt=money) -> str | None:
    cur, pri = kpi(name), kpi(name, prior)
    if cur is None or pri is None or abs(cur - pri) < 1e-9:
        return None
    return f"{fmt(cur - pri)} vs prior"


t = st.columns(4)
t[0].metric("Fee revenue", money(kpi("revenue")), delta("revenue"))
t[1].metric("Net margin", f"{kpi('net_margin_pct') or 0:.1f}%",
            delta("net_margin_pct", lambda v: f"{v:+.1f} pts"))
t[2].metric("Gross settlement volume", money(kpi("gross_settlement_volume")), delta("gross_settlement_volume"))
t[3].metric("Pipeline expected value", money(kpi("pipeline_expected_value")), delta("pipeline_expected_value"))
t = st.columns(4)
t[0].metric("Cash runway", f"{kpi('cash_runway_months') or 0:.1f} months",
            delta("cash_runway_months", lambda v: f"{v:+.1f} mo"))
t[1].metric("Facility utilization", f"{kpi('facility_utilization_pct') or 0:.0f}%",
            delta("facility_utilization_pct", lambda v: f"{v:+.0f} pts"), delta_color="inverse")
cc = kpi("close_cycle_business_days")
t[2].metric("Close cycle (manual)", f"{cc:.0f} business days" if cc is not None else "not closed yet",
            help="Business days from month end until the last close entry was posted.")
t[3].metric("Records passing validation", f"{kpi('pct_records_passing_validation') or 0:.1f}%",
            delta("pct_records_passing_validation", lambda v: f"{v:+.1f} pts"))

tabs = st.tabs(["Performance", "Torts", "Pipeline", "Cash & funding", "Data quality", "Reconciliation", "Anomalies"])

# --------------------------------------------------------------------------- performance
with tabs[0]:
    rev = load("tort_kpi", "revenue")
    rev = rev[rev.tort_id.isin(torts) & (rev.period <= period)]
    c1, c2 = st.columns(2)
    with c1:
        st.subheader("Fee revenue by tort")
        fig = px.bar(rev, x="period", y="value", color="tort_id", color_discrete_map=D.TORT_COLORS,
                     category_orders={"tort_id": D.TORT_ORDER}, labels={"value": "Revenue", "tort_id": "Tort"})
        fig.update_traces(marker_line_color="white", marker_line_width=1, hovertemplate="%{y:$,.0f}")
        st.plotly_chart(style(fig, y_title="USD"), width="stretch")
        table(rev.pivot(index="period", columns="tort_id", values="value").reset_index())
    with c2:
        st.subheader("Net income")
        ni = kpis.loc[:period, ["net_income"]].reset_index()
        fig = px.bar(ni, x="period", y="net_income", labels={"net_income": "Net income"})
        fig.update_traces(marker_color="#257de0", hovertemplate="%{y:$,.0f}")
        st.plotly_chart(style(fig, y_title="USD"), width="stretch")
        table(ni)
    st.subheader(f"Income statement — {period}")
    inc = load("income_statement", period)
    st.dataframe(
        inc.drop(columns="line_type").style.format({c: signed_money for c in ["current_month", "prior_month", "change"]})
        .apply(lambda r: ["font-weight: bold" if inc.loc[r.name, "line_type"] == "subtotal" else ""] * len(r), axis=1),
        width="stretch", hide_index=True)

# --------------------------------------------------------------------------- torts
with tabs[1]:
    econ = load("tort_trailing", period, 12)
    econ = econ[econ.tort_id.isin(torts)].sort_values("contribution_margin_pct")
    st.caption("Trailing 12 months ending in the selected month (monthly settlements are lumpy).")
    c1, c2, c3 = st.columns(3)
    for col, metric, title, fmt in [
        (c1, "contribution_margin_pct", "Contribution margin by tort", "%{x:.1f}%"),
        (c2, "client_acquisition_cost", "Acquisition cost per signed case", "%{x:$,.0f}"),
        (c3, "avg_days_to_settlement", "Days from intake to settlement", "%{x:,.0f} days"),
    ]:
        with col:
            st.subheader(title)
            fig = px.bar(econ, x=metric, y="tort_id", orientation="h", color="tort_id",
                         color_discrete_map=D.TORT_COLORS, text=metric)
            fig.update_traces(texttemplate=fmt.replace("%{x", "%{text"), textposition="outside",
                              hovertemplate=fmt, cliponaxis=False)
            fig.update_layout(showlegend=False)
            fig.update_xaxes(range=[0, float(econ[metric].max()) * 1.25])  # room for outside labels
            st.plotly_chart(style(fig, 300), width="stretch")
    table(econ.round(1), "Tort economics table")

# --------------------------------------------------------------------------- pipeline
with tabs[2]:
    pipe = load("open_pipeline")
    pipe = pipe[pipe.tort_id.isin(torts)].assign(stage=lambda d: d.stage.str.replace("_", " "))
    c1, c2 = st.columns(2)
    with c1:
        st.subheader("Expected net fees in open cases, by stage")
        fig = px.bar(pipe, y="tort_id", x="expected_net_fee", color="stage", orientation="h",
                     color_discrete_map={k.replace("_", " "): v for k, v in STAGE_COLORS.items()},
                     category_orders={"stage": [s.replace("_", " ") for s in D.STAGE_ORDER], "tort_id": D.TORT_ORDER},
                     labels={"expected_net_fee": "Expected net fee", "tort_id": "Tort"})
        fig.update_traces(marker_line_color="white", marker_line_width=2, hovertemplate="%{x:$,.0f}")
        fig.update_layout(hovermode="y unified")
        st.plotly_chart(style(fig, y_title=None), width="stretch")
    with c2:
        st.subheader("Pipeline expected value over time")
        ev = load("tort_kpi", "pipeline_expected_value")
        ev = ev[ev.tort_id.isin(torts) & (ev.period <= period)]
        fig = px.line(ev, x="period", y="value", color="tort_id", color_discrete_map=D.TORT_COLORS,
                      category_orders={"tort_id": D.TORT_ORDER}, labels={"value": "Expected net fees"})
        fig.update_traces(hovertemplate="%{y:$,.0f}")
        st.plotly_chart(style(fig, y_title="USD"), width="stretch")
    st.caption("Expected value = empirical P(settle | tort, stage) × average net fee per settlement for the tort.")
    alloc = load("capital_allocation")
    if not alloc.empty:
        st.subheader("Capital allocation — next quarter's case acquisition")
        st.caption(f"Budget {money(float(alloc.budget.iloc[0]))} from the 13-week cash forecast downside plus facility "
                   "headroom, less the cash floor. Funded greedily by NPV per dollar (facility rate 14%).")
        st.dataframe(alloc.drop(columns="budget").style.format(
            {"capital": "${:,.0f}", "expected_npv": "${:,.0f}", "npv_per_case": "${:,.0f}", "cac": "${:,.0f}",
             "npv_per_dollar": "{:.2f}", "annualized_return": "{:.0%}", "p_settle": "{:.0%}",
             "years_to_cash": "{:.1f}", "quarterly_run_rate": "{:.0f}"}), width="stretch", hide_index=True)
    table(pipe.pivot_table(index="tort_id", columns="stage", values="open_cases", aggfunc="sum")
          .reindex(columns=[s.replace("_", " ") for s in D.STAGE_ORDER]).reset_index(), "Open cases by tort and stage")

# --------------------------------------------------------------------------- cash
with tabs[3]:
    cash = load("cash_daily")
    month_end = periods.set_index("period").month_end[period]
    cash = cash[cash.date_day <= pd.Timestamp(month_end)]
    c1, c2 = st.columns(2)
    with c1:
        st.subheader("Operating cash and facility balance")
        long = cash.melt(id_vars="date_day", value_vars=["operating_cash", "facility_outstanding"],
                         var_name="series", value_name="usd")
        long["series"] = long.series.map({"operating_cash": "Operating cash", "facility_outstanding": "Facility drawn"})
        fig = px.line(long, x="date_day", y="usd", color="series",
                      color_discrete_map={"Operating cash": "#257de0", "Facility drawn": "#f47230"})
        fig.update_traces(hovertemplate="%{y:$,.0f}")
        st.plotly_chart(style(fig, y_title="USD"), width="stretch")
    with c2:
        st.subheader("Cash runway (months)")
        rw = kpis.loc[:period, ["cash_runway_months"]].reset_index()
        fig = px.line(rw, x="period", y="cash_runway_months", markers=True)
        fig.update_traces(line_color="#257de0", marker=dict(size=8), hovertemplate="%{y:.1f} months")
        fig.update_yaxes(rangemode="tozero")
        st.plotly_chart(style(fig, y_title="months"), width="stretch")
    st.caption("Runway = (operating cash + undrawn facility) ÷ trailing-3-month average operating outflows.")
    fc = load("cash_forecast")
    if not fc.empty:
        st.subheader(f"13-week operating cash forecast (before financing), from {pd.Timestamp(fc.as_of.iloc[0]):%b %d, %Y}")
        fig = go.Figure()
        if "projected_cash_p10" in fc:
            fig.add_trace(go.Scatter(x=fc.week_start, y=fc.projected_cash_p10, name="p10 (downside)",
                                     line=dict(color="#84b9f3", width=2, dash="dot"), hovertemplate="%{y:$,.0f}"))
        fig.add_trace(go.Scatter(x=fc.week_start, y=fc.projected_operating_cash, name="Forecast",
                                 line=dict(color="#257de0", width=2), mode="lines+markers", marker=dict(size=8),
                                 hovertemplate="%{y:$,.0f}"))
        fig.update_yaxes(rangemode="tozero")
        st.plotly_chart(style(fig, 300, "USD"), width="stretch")
        st.caption("Driver-based: fee receivables and agreed settlements pushed through empirical settlement-to-cash "
                   "lags, payroll on schedule, other outflows at run-rate. Band = backtest residual p10.")
        table(fc.drop(columns=["as_of"]).round({c: 0 for c in fc.select_dtypes("number").columns}), "Forecast table")
    table(kpis.loc[:period, ["operating_cash", "facility_outstanding", "facility_utilization_pct",
                             "cash_runway_months", "dso_settlements_days"]].reset_index(), "Treasury KPIs")

# --------------------------------------------------------------------------- data quality
with tabs[4]:
    checks = load("check_results")
    if checks.empty:
        st.info("No control runs yet. Run `python -m pipelines.daily_flow`.")
    else:
        as_of = pd.Timestamp(checks.as_of_date.iloc[0]).date()
        n = checks.status.value_counts()
        c = st.columns(4)
        c[0].metric("Controls run", len(checks))
        c[1].metric("✅ Passing", int(n.get("pass", 0)))
        c[2].metric("⚠️ Warnings", int(n.get("warn", 0)))
        c[3].metric("❌ Failing", int(n.get("fail", 0) + n.get("error", 0)))
        st.caption(f"Latest control run as of {as_of}. Critical checks (double entry, completeness, freshness) "
                   "block the pipeline; others raise warnings for review.")
        shown = checks.assign(status=checks.status.map(STATUS_LABEL))[
            ["status", "check_name", "category", "failed_rows", "total_rows", "details"]]
        st.dataframe(shown, width="stretch", hide_index=True)
        st.subheader("% of records passing validation")
        dq = kpis.loc[:period, ["pct_records_passing_validation"]].reset_index()
        fig = px.line(dq, x="period", y="pct_records_passing_validation", markers=True)
        fig.update_traces(line_color="#257de0", marker=dict(size=8), hovertemplate="%{y:.2f}%")
        st.plotly_chart(style(fig, 280, "%"), width="stretch")

# --------------------------------------------------------------------------- reconciliation
with tabs[5]:
    exc = load("recon_exceptions")
    if exc.empty:
        st.info("No reconciliation runs yet.")
    else:
        real = exc[exc.severity == "exception"]
        c = st.columns(3)
        c[0].metric("Open exceptions", len(real))
        c[1].metric("Timing items (expected to clear)", int((exc.severity == "timing").sum()))
        c[2].metric("Net unexplained (bank − GL)", money(real["diff"].dropna().sum(), 2))
        st.subheader("Open exceptions by reconciliation and type")
        counts = real.groupby(["recon_name", "exception_type"]).size().reset_index(name="exceptions")
        counts["label"] = counts.recon_name.str.replace("_", " ") + " · " + counts.exception_type.str.replace("_", " ")
        fig = px.bar(counts.sort_values("exceptions"), x="exceptions", y="label", orientation="h", text="exceptions")
        fig.update_traces(marker_color="#257de0", textposition="outside", cliponaxis=False, width=0.6,
                          hovertemplate="%{x} exceptions")
        fig.update_xaxes(range=[0, counts.exceptions.max() * 1.15])
        fig.update_layout(hovermode="y unified")
        st.plotly_chart(style(fig, 60 + 34 * len(counts)), width="stretch")
        sev = st.radio("Show", ["exception", "timing"], horizontal=True)
        st.dataframe(plain_dates(exc[exc.severity == sev]), width="stretch", hide_index=True)

# --------------------------------------------------------------------------- anomalies
with tabs[6]:
    anomalies = load("anomaly_scores")
    if anomalies.empty:
        st.info("No anomaly-detection run yet.")
    else:
        st.caption("Entities flagged by the latest anomaly run — rules learned from history plus an Isolation Forest "
                   "over journal-entry features. Most recent first.")
        counts = load("anomaly_counts")
        counts = counts.assign(label=counts.anomaly_type.str.replace("_", " "))
        st.subheader("Flags in the latest run, by anomaly type")
        fig = px.bar(counts, x="n_flags", y="label", orientation="h", text="n_flags",
                     color_discrete_sequence=["#257de0"])
        fig.update_traces(textposition="outside", cliponaxis=False, hovertemplate="%{y}: %{x} flags<extra></extra>")
        fig.update_xaxes(range=[0, counts.n_flags.max() * 1.15], title=None)
        fig.update_yaxes(title=None)
        st.plotly_chart(style(fig, 60 + 34 * len(counts)), width="stretch")
        types = sorted(t for t in anomalies.predicted_types.str.split(", ").explode().unique()
                       if t != "statistical_outlier")
        pick = st.selectbox("Anomaly type", ["All"] + types)
        shown = anomalies if pick == "All" else anomalies[anomalies.predicted_types.str.contains(pick, regex=False)]
        st.dataframe(plain_dates(shown), width="stretch", hide_index=True)
