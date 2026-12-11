"""Read-only finance tools shared by the agent and the close commentary.

``run_sql`` is the only free-form entry point. It accepts one SELECT statement whose every
table reference is in the ``marts`` schema, checked on DuckDB's own parse tree
(``json_serialize_sql``, which parses without binding or touching files), and it caps the
rows it returns.
"""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from typing import Any

import duckdb

MAX_ROWS = 200
ALLOWED_SCHEMA = "marts"
DENIED_FUNCTION_PREFIXES = ("read_", "glob", "getenv", "current_setting", "pragma", "duckdb_", "sqlite_",
                            "postgres_", "mysql_", "query", "parquet_", "iceberg_", "delta_", "http", "load", "install")


class SqlRejected(ValueError):
    """The statement is not a read-only query over the marts schema."""


# --------------------------------------------------------------------------- SQL guard
def _walk(node: Any, ctes: set[str], problems: list[str]) -> None:
    if isinstance(node, dict):
        cte_map = node.get("cte_map", {}).get("map", []) if isinstance(node.get("cte_map"), dict) else []
        ctes = ctes | {c["key"].lower() for c in cte_map}
        kind = node.get("type")
        if kind == "TABLE_FUNCTION":
            problems.append("table functions are not allowed")
        elif kind == "BASE_TABLE":
            schema, table = node.get("schema_name", "").lower(), node.get("table_name", "").lower()
            catalog = node.get("catalog_name", "").lower()
            if not ((schema == ALLOWED_SCHEMA and catalog in ("", "warehouse", "main"))
                    or (not schema and not catalog and table in ctes)):
                problems.append(f"table {'.'.join(p for p in (catalog, schema, table) if p)} is outside "
                                f"the {ALLOWED_SCHEMA} schema (qualify tables as {ALLOWED_SCHEMA}.<table>)")
        if node.get("class") == "FUNCTION":
            name = node.get("function_name", "").lower()
            if name.startswith(DENIED_FUNCTION_PREFIXES):
                problems.append(f"function {name}() is not allowed")
        for value in node.values():
            _walk(value, ctes, problems)
    elif isinstance(node, list):
        for value in node:
            _walk(value, ctes, problems)


def validate_sql(sql: str) -> str:
    """Return the statement stripped of a trailing semicolon, or raise ``SqlRejected``."""
    sql = sql.strip().rstrip(";").strip()
    if not sql:
        raise SqlRejected("empty statement")
    parser = duckdb.connect()  # parse-only connection: no warehouse attached
    try:
        tree = json.loads(parser.execute("SELECT json_serialize_sql(?)", [sql]).fetchall()[0][0])
    finally:
        parser.close()
    if tree.get("error"):
        raise SqlRejected(f"only a single SELECT is allowed ({tree.get('error_message', 'parse error')})")
    if len(tree["statements"]) != 1:
        raise SqlRejected("exactly one statement is allowed")
    problems: list[str] = []
    _walk(tree["statements"][0], set(), problems)
    if problems:
        raise SqlRejected("; ".join(sorted(set(problems))))
    return sql


def _jsonable(v: Any) -> Any:
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, date):
        return v.isoformat()
    return v


def run_sql(con: duckdb.DuckDBPyConnection, sql: str, max_rows: int = MAX_ROWS) -> dict:
    """Execute a validated query with a row cap; returns columns, rows and a truncation flag."""
    sql = validate_sql(sql)
    max_rows = max(1, min(int(max_rows), MAX_ROWS))
    cur = con.execute(f"SELECT * FROM ({sql}) AS agent_query LIMIT {max_rows + 1}")
    cols = [d[0] for d in cur.description]
    rows = cur.fetchall()
    return {"columns": cols, "rows": [[_jsonable(v) for v in r] for r in rows[:max_rows]],
            "row_count": min(len(rows), max_rows), "truncated": len(rows) > max_rows}


def open_readonly(db_path: str) -> duckdb.DuckDBPyConnection:
    """Separate connection for standalone use: read-only file, no external (file/network) access."""
    con = duckdb.connect(db_path, read_only=True, config={"enable_external_access": False})
    con.execute("SET TimeZone = 'UTC'")
    return con


# --------------------------------------------------------------------------- curated tools
def latest_closed_period(con: duckdb.DuckDBPyConnection) -> str:
    rows = con.execute("SELECT max(period) FROM marts.rpt_income_statement WHERE is_closed").fetchall()
    return rows[0][0]


def get_kpi(con: duckdb.DuckDBPyConnection, kpi: str, period: str | None = None,
            dimension: str | None = None, months: int = 6) -> dict:
    """A KPI for one period (default latest closed) plus its trailing history, by dimension."""
    known = [r[0] for r in con.execute("SELECT DISTINCT kpi FROM marts.rpt_kpis ORDER BY 1").fetchall()]
    if kpi not in known:
        return {"error": f"unknown kpi {kpi!r}", "available_kpis": known}
    period = period or latest_closed_period(con)
    rows = con.execute("""
        SELECT period, dimension, value, unit FROM marts.rpt_kpis
        WHERE kpi = ? AND period <= ? AND (? IS NULL OR dimension = ?)
          AND period >= strftime(CAST(? || '-01' AS DATE) - to_months(CAST(? AS INTEGER) - 1), '%Y-%m')
        ORDER BY dimension, period
    """, [kpi, period, dimension, dimension, period, months]).fetchall()
    return {"kpi": kpi, "period": period, "unit": rows[0][3] if rows else None,
            "values": [{"period": p, "dimension": d, "value": _jsonable(v)} for p, d, v, _ in rows]}


def _prior(period: str) -> str:
    y, m = map(int, period.split("-"))
    return f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"


def explain_variance(con: duckdb.DuckDBPyConnection, period: str | None = None, line_item: str | None = None,
                     top_n: int = 5) -> dict:
    """Month-over-month variance by income-statement line, decomposed by tort, vendor and largest entries."""
    from reporting.month_end_close import variance_rows

    period = period or latest_closed_period(con)
    prior = _prior(period)
    lines = variance_rows(con, period)
    if line_item:
        lines = [r for r in lines if r["line_item"].lower() == line_item.lower()] or [
            r for r in _all_lines(con, period, prior) if r["line_item"].lower() == line_item.lower()]
    out = []
    for r in lines:
        acct = con.execute("SELECT account_id FROM marts.rpt_income_statement WHERE period = ? AND line_item = ?",
                           [period, r["line_item"]]).fetchall()
        item = {k: _jsonable(v) for k, v in r.items()}
        if acct and acct[0][0]:
            item["drivers"] = _drivers(con, acct[0][0], period, prior, top_n)
        out.append(item)
    return {"period": period, "prior_period": prior, "lines": out,
            "note": "Only lines over the materiality thresholds are listed unless a line_item is requested."}


def _all_lines(con, period: str, prior: str) -> list[dict]:
    cur = con.execute("""
        SELECT c.line_item, c.section, c.amount AS current_month, p.amount AS prior_month,
               c.amount - p.amount AS variance, (c.amount - p.amount) / nullif(abs(p.amount), 0) AS variance_pct
        FROM marts.rpt_income_statement c JOIN marts.rpt_income_statement p ON p.period = ? AND p.line_item = c.line_item
        WHERE c.period = ?
    """, [prior, period])
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def _drivers(con, account_id: str, period: str, prior: str, top_n: int) -> dict:
    def breakdown(dim: str) -> list[dict]:
        cur = con.execute(f"""
            SELECT coalesce({dim}, '(none)') AS key,
                   sum(natural_amount) FILTER (WHERE period = ?) AS current_month,
                   sum(natural_amount) FILTER (WHERE period = ?) AS prior_month
            FROM marts.fct_gl WHERE account_id = ? AND period IN (?, ?)
            GROUP BY 1
        """, [period, prior, account_id, period, prior])
        rows = [{"key": k, "current_month": float(c or 0), "prior_month": float(p or 0),
                 "change": float((c or 0) - (p or 0))} for k, c, p in cur.fetchall()]
        return sorted(rows, key=lambda r: -abs(r["change"]))[:top_n]

    cur = con.execute("""
        SELECT journal_id, entry_date, source, created_by, description, sum(natural_amount) AS amount
        FROM marts.fct_gl WHERE account_id = ? AND period = ?
        GROUP BY ALL ORDER BY abs(sum(natural_amount)) DESC LIMIT ?
    """, [account_id, period, top_n])
    cols = [d[0] for d in cur.description]
    largest = [{k: _jsonable(v) for k, v in zip(cols, r)} for r in cur.fetchall()]
    counts = con.execute("""
        SELECT count(DISTINCT journal_id) FILTER (WHERE period = ?), count(DISTINCT journal_id) FILTER (WHERE period = ?)
        FROM marts.fct_gl WHERE account_id = ? AND period IN (?, ?)
    """, [period, prior, account_id, period, prior]).fetchall()[0]
    out = {"account_id": account_id, "entries_current": counts[0], "entries_prior": counts[1],
           "largest_entries": largest}
    for name, dim in (("by_tort", "tort_id"), ("by_vendor", "vendor_id")):
        rows = breakdown(dim)
        if any(r["key"] != "(none)" for r in rows):
            out[name] = rows
    return out


def schema_description(con: duckdb.DuckDBPyConnection) -> str:
    """Compact ``marts`` catalog (tables, columns, KPI names) for the system prompt."""
    cols = con.execute("""
        SELECT table_name, string_agg(column_name || ' ' || data_type, ', ' ORDER BY ordinal_position)
        FROM information_schema.columns WHERE table_schema = 'marts' GROUP BY 1 ORDER BY 1
    """).fetchall()
    kpis = con.execute("SELECT kpi, any_value(unit), string_agg(DISTINCT dimension, ', ') FROM marts.rpt_kpis "
                       "GROUP BY 1 ORDER BY 1").fetchall()
    torts = con.execute("SELECT DISTINCT tort_id FROM marts.dim_case ORDER BY 1").fetchall()
    lines = [f"marts.{t}({c})" for t, c in cols]
    lines.append("\nrpt_kpis is long format (period 'YYYY-MM', kpi, dimension, value, unit). KPIs:")
    lines += [f"- {k} [{u}] dimensions: {d}" for k, u, d in kpis]
    lines.append("Tort ids: " + ", ".join(t for (t,) in torts))
    return "\n".join(lines)
