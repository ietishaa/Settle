"""Finance AI agent: answers questions about the firm by calling read-only tools over the marts.

Tools: ``run_sql`` (one SELECT, ``marts`` schema only, row-capped), ``get_kpi`` and ``explain_variance``.
Uses Claude through the Messages API with a manual tool-use loop; without ANTHROPIC_API_KEY it
falls back to keyword routing over the same tools.

    python -m agent.finance_agent "Why did net income change last month?"
    python -m agent.finance_agent --sql "SELECT tort_id, count(*) FROM marts.dim_case GROUP BY 1"
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from typing import Any

import duckdb

from agent import llm
from agent import tools as T

MAX_TURNS = 10
MAX_RESULT_CHARS = 20_000

TOOLS = [
    {
        "name": "run_sql",
        "description": (
            "Run one read-only DuckDB SELECT against the finance marts and get rows back as JSON. "
            "Every table must be schema-qualified as marts.<table>; other schemas, table functions, file "
            "access and DDL/DML are rejected. At most 200 rows are returned (truncated=true when more "
            "matched), so aggregate in SQL instead of pulling raw lines. Money is in USD; periods are 'YYYY-MM'."),
        "input_schema": {
            "type": "object",
            "properties": {"sql": {"type": "string", "description": "A single SELECT statement."},
                           "max_rows": {"type": "integer", "description": "Row cap, 1-200 (default 200)."}},
            "required": ["sql"],
        },
    },
    {
        "name": "get_kpi",
        "description": (
            "Look up one KPI from marts.rpt_kpis for a period plus its trailing months, for every dimension "
            "(firm-wide 'firm' and per tort) unless one is given. Use this before writing SQL for KPI questions. "
            "Returns available_kpis when the name is unknown."),
        "input_schema": {
            "type": "object",
            "properties": {"kpi": {"type": "string"},
                           "period": {"type": "string", "description": "YYYY-MM; default latest closed month."},
                           "dimension": {"type": "string", "description": "'firm' or a tort id."},
                           "months": {"type": "integer", "description": "Trailing months of history (default 6)."}},
            "required": ["kpi"],
        },
    },
    {
        "name": "explain_variance",
        "description": (
            "Month-over-month income-statement variance for a period versus the prior month. Without line_item "
            "it lists lines over the materiality thresholds; each account line is decomposed by tort, vendor "
            "and its largest journal entries. Use it for 'why did X change' questions."),
        "input_schema": {
            "type": "object",
            "properties": {"period": {"type": "string", "description": "YYYY-MM; default latest closed month."},
                           "line_item": {"type": "string", "description": "Exact income-statement line name."}},
            "required": [],
        },
    },
]

SYSTEM = """You are the finance analyst for a plaintiff mass-tort law firm, answering questions from the \
managing partners and the controller. You work from the firm's finance warehouse through read-only tools.

How the firm works: revenue is contingency fees (33-40% of gross settlements) recognized only when a settlement \
is final (ASC 606). Case costs the firm advances are an asset (client cost receivable) reimbursed from \
settlements and written off on dismissal. Marketing is expensed as incurred. A litigation-funding credit \
facility accrues interest monthly. Months are 'YYYY-MM'; a month is closed once is_closed is true in \
marts.rpt_income_statement.

Answer from tool results only. Every figure you state should come from a tool call in this conversation; if \
the data cannot answer the question, say what is missing. Lead with the answer, then the two or three numbers \
that support it, in plain prose a partner can read in under a minute. Format money like $1.24M or $86.5K.

Warehouse catalog:
{catalog}"""


@dataclass
class AgentResult:
    answer: str
    tool_calls: list[dict] = field(default_factory=list)
    used_llm: bool = False
    stop_reason: str | None = None


def call_tool(con: duckdb.DuckDBPyConnection, name: str, args: dict) -> tuple[str, bool]:
    """Run one tool; returns (JSON text, is_error)."""
    try:
        if name == "run_sql":
            result = T.run_sql(con, args["sql"], args.get("max_rows", T.MAX_ROWS))
        elif name == "get_kpi":
            result = T.get_kpi(con, args["kpi"], args.get("period"), args.get("dimension"), args.get("months", 6))
        elif name == "explain_variance":
            result = T.explain_variance(con, args.get("period"), args.get("line_item"))
        else:
            return json.dumps({"error": f"unknown tool {name}"}), True
    except T.SqlRejected as e:
        return json.dumps({"error": f"query rejected: {e}"}), True
    except (KeyError, TypeError) as e:
        return json.dumps({"error": f"bad arguments: {e}"}), True
    except duckdb.Error as e:
        return json.dumps({"error": f"query failed: {e}"}), True
    text = json.dumps(result, default=str)
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + '..." [truncated: narrow the query]'
    return text, False


def ask(con: duckdb.DuckDBPyConnection, question: str, client: Any | None = None,
        history: list[dict] | None = None) -> AgentResult:
    """Answer ``question``; ``client`` defaults to the configured Anthropic client (None means offline)."""
    client = client if client is not None else llm.get_client()
    if client is None:
        return answer_offline(con, question)
    system = [{"type": "text", "text": SYSTEM.format(catalog=T.schema_description(con)),
               "cache_control": {"type": "ephemeral"}}]  # stable prefix: tools + system are cached
    messages = list(history or []) + [{"role": "user", "content": question}]
    calls: list[dict] = []
    response = None
    for _ in range(MAX_TURNS):
        response = llm.create_message(client, system=system, tools=TOOLS, messages=messages)
        if response.stop_reason == "pause_turn":
            messages.append({"role": "assistant", "content": response.content})
            continue
        if response.stop_reason != "tool_use":
            break
        messages.append({"role": "assistant", "content": response.content})
        results = []
        for block in response.content:
            if block.type != "tool_use":
                continue
            text, is_error = call_tool(con, block.name, dict(block.input))
            calls.append({"name": block.name, "input": dict(block.input), "is_error": is_error})
            results.append({"type": "tool_result", "tool_use_id": block.id, "content": text, "is_error": is_error})
        messages.append({"role": "user", "content": results})  # all results of a turn in one message
    else:
        return AgentResult("Stopped after the tool-call limit without a final answer.", calls, True, "max_turns")
    if response.stop_reason == "refusal":
        return AgentResult("The model declined to answer this request.", calls, True, "refusal")
    answer = llm.text_of(response)
    if response.stop_reason == "max_tokens":
        answer += "\n[answer cut off at the output limit]"
    return AgentResult(answer, calls, True, response.stop_reason)


# --------------------------------------------------------------------------- offline fallback
def answer_offline(con: duckdb.DuckDBPyConnection, question: str) -> AgentResult:
    """No LLM: route the question to a tool by keywords and summarize the result deterministically."""
    q = question.lower()
    found = re.search(r"\b(20\d\d-\d\d)\b", q)
    period = found.group(1) if found else None
    kpis = [r[0] for r in con.execute("SELECT DISTINCT kpi FROM marts.rpt_kpis").fetchall()]
    words = set(re.findall(r"[a-z]+", q))
    match = max(kpis, key=lambda k: len(set(k.split("_")) & words))
    calls: list[dict] = []
    if re.search(r"\b(why|variance|change|changed|explain|drove|driver)\b", q):
        res = T.explain_variance(con, period)
        calls.append({"name": "explain_variance", "input": {"period": period}, "is_error": False})
        lines = [f"{r['line_item']}: {_m(r['current_month'])} vs {_m(r['prior_month'])} ({_m(r['variance'], True)})"
                 for r in res["lines"][:6]]
        body = "\n".join(lines) or "No line moved past the materiality thresholds."
        return AgentResult(f"Variances for {res['period']} vs {res['prior_period']} (offline mode, no LLM):\n{body}",
                           calls)
    if set(match.split("_")) & words:
        res = T.get_kpi(con, match, period, "firm", months=3)
        calls.append({"name": "get_kpi", "input": {"kpi": match, "period": period}, "is_error": False})
        vals = ", ".join(f"{v['period']}: {v['value']:,.2f}" for v in res["values"])
        return AgentResult(f"{match} ({res['unit']}, firm-wide) — {vals} (offline mode, no LLM)", calls)
    return AgentResult("Offline mode (no ANTHROPIC_API_KEY): ask about a KPI (" + ", ".join(sorted(kpis)[:6])
                       + ", ...) or a variance, or pass --sql with a SELECT over marts.*.", calls)


def _m(v: float, signed: bool = False) -> str:
    v = float(v or 0)
    s = f"${abs(v) / 1e6:.2f}M" if abs(v) >= 1e6 else f"${abs(v) / 1e3:.1f}K"
    return ("-" if v < 0 else "+" if signed else "") + s


def main(argv: list[str] | None = None) -> int:
    from pipelines.ingest import DEFAULT_DB

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("question", nargs="?")
    ap.add_argument("--sql", help="run one read-only query and print the rows")
    ap.add_argument("--db", default=str(DEFAULT_DB))
    args = ap.parse_args(argv)
    con = T.open_readonly(args.db)
    if args.sql:
        try:
            print(json.dumps(T.run_sql(con, args.sql), indent=2, default=str))
        except T.SqlRejected as e:
            print(f"rejected: {e}", file=sys.stderr)
            return 2
        return 0
    if not args.question:
        ap.error("give a question or --sql")
    result = ask(con, args.question)
    for c in result.tool_calls:
        print(f"  [tool] {c['name']} {json.dumps(c['input'])[:160]}{' (error)' if c['is_error'] else ''}",
              file=sys.stderr)
    print(result.answer)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
