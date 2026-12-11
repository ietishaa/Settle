"""Month-end variance commentary for the close package.

Facts (material income-statement variances with tort / vendor / entry drivers, plus key KPIs) are
computed deterministically from the marts; Claude only writes the narrative, and is told to use
no figure that is not in the facts. Without an API key a template writes the same facts in plain
sentences. Commentary is stored in ``audit.close_commentary`` so each package is written once.

    python -m agent.close_commentary --period 2026-10
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from typing import Any

import duckdb

from agent import llm
from agent import tools as T

KEY_KPIS = ("revenue", "net_margin_pct", "gross_settlement_volume", "cash_runway_months", "facility_utilization_pct",
            "dso_settlements_days")
PROMPT = """Write the controller's month-end variance commentary for {period} (versus {prior}) for a \
plaintiff mass-tort law firm's close package. Readers are the managing partners.

Use only the figures in the facts below; do not compute new figures beyond simple differences already given. \
Cover the material account lines (skip subtotals that only repeat them), attribute each move to its drivers \
(torts, vendors, or specific entries), and flag anything that looks unusual for follow-up. Write 4-7 short \
paragraphs of plain prose, one per topic, separated by blank lines, with no headings, bullets or markdown. \
Format money like $1.24M or $86.5K.

Facts (JSON):
{facts}"""


def gather_facts(con: duckdb.DuckDBPyConnection, period: str) -> dict:
    variance = T.explain_variance(con, period, top_n=3)
    kpis = {}
    for k in KEY_KPIS:
        r = T.get_kpi(con, k, period, "firm", months=2)
        kpis[k] = {v["period"]: v["value"] for v in r.get("values", [])}
    return {"period": period, "prior_period": variance["prior_period"],
            "material_variances": variance["lines"], "kpis_firm": kpis}


def _money(v: float, signed: bool = False) -> str:
    v = float(v or 0)
    s = f"${abs(v) / 1e6:.2f}M" if abs(v) >= 1e6 else f"${abs(v) / 1e3:.1f}K"
    return ("-" if v < 0 else "+" if signed else "") + s


def template_commentary(facts: dict) -> str:
    """Deterministic commentary used when no LLM is configured."""
    paras = []
    for line in facts["material_variances"]:
        if "drivers" not in line:
            continue  # subtotals repeat their account lines
        pct = line.get("variance_pct")
        text = (f"{line['line_item']} was {_money(line['current_month'])} in {facts['period']}, "
                f"{_money(line['variance'], True)}{f' ({pct:+.1%})' if pct is not None else ''} versus "
                f"{facts['prior_period']}.")
        d = line["drivers"]
        tops = d.get("by_tort", [])[:2]
        if tops:
            text += " Largest moves by tort: " + ", ".join(
                f"{'not tort-specific' if r['key'] == '(none)' else r['key']} {_money(r['change'], True)}"
                for r in tops) + "."
        elif d.get("by_vendor"):
            r = d["by_vendor"][0]
            text += f" Largest vendor move: {r['key']} {_money(r['change'], True)}."
        text += f" {d['entries_current']} entries posted versus {d['entries_prior']} in the prior month."
        paras.append(text)
    if not paras:
        paras.append(f"No income-statement line moved past the materiality thresholds in {facts['period']}.")
    k = facts["kpis_firm"]
    cur = {name: vals.get(facts["period"]) for name, vals in k.items()}
    if cur.get("net_margin_pct") is not None and cur.get("cash_runway_months") is not None:
        paras.append(f"Net margin was {cur['net_margin_pct']:.1f}% and cash runway {cur['cash_runway_months']:.1f} "
                     f"months; facility utilization {cur.get('facility_utilization_pct') or 0:.1f}%.")
    return "\n\n".join(paras)


def generate_commentary(con: duckdb.DuckDBPyConnection, period: str, client: Any | None = None) -> tuple[str, str]:
    """Returns (commentary, source) where source is the model id or 'template'."""
    facts = gather_facts(con, period)
    client = client if client is not None else llm.get_client()
    if client is None:
        return template_commentary(facts), "template"
    msg = llm.create_message(client, max_tokens=8000, messages=[{"role": "user", "content": PROMPT.format(
        period=period, prior=facts["prior_period"], facts=json.dumps(facts, default=str))}])
    text = llm.text_of(msg)
    if msg.stop_reason == "refusal" or not text:
        return template_commentary(facts), "template"
    return text, getattr(msg, "model", llm.MODEL)


def commentary_for_package(con: duckdb.DuckDBPyConnection, period: str, status: str,
                           client: Any | None = None) -> str:
    """Cached per (period, status) in ``audit.close_commentary``; generated on first request."""
    con.execute("CREATE SCHEMA IF NOT EXISTS audit")
    con.execute("CREATE TABLE IF NOT EXISTS audit.close_commentary (period VARCHAR, status VARCHAR, source VARCHAR, "
                "generated_at TIMESTAMPTZ, commentary VARCHAR)")
    rows = con.execute("SELECT commentary FROM audit.close_commentary WHERE period = ? AND status = ? "
                       "ORDER BY generated_at DESC LIMIT 1", [period, status]).fetchall()
    if rows:
        return rows[0][0]
    text, source = generate_commentary(con, period, client)
    con.execute("INSERT INTO audit.close_commentary VALUES (?, ?, ?, ?, ?)",
                [period, status, source, datetime.now(timezone.utc), text])
    return text


def main(argv: list[str] | None = None) -> int:
    from pipelines.ingest import DEFAULT_DB

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--period", help="YYYY-MM (default: latest closed month)")
    ap.add_argument("--db", default=str(DEFAULT_DB))
    args = ap.parse_args(argv)
    con = T.open_readonly(args.db)
    period = args.period or T.latest_closed_period(con)
    text, source = generate_commentary(con, period)
    print(f"# Variance commentary {period} ({source})\n\n{text}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
