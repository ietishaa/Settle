"""Phase 8: SQL guard, finance tools, agent loop and close commentary (LLM mocked; no network)."""
from __future__ import annotations

import json
from types import SimpleNamespace as NS

import pytest

from agent import close_commentary as C
from agent import finance_agent as F
from agent import llm
from agent import tools as T
from pipelines.ingest import connect


@pytest.fixture(scope="module")
def con(warehouse):
    db, _ = warehouse
    return connect(db)


@pytest.fixture(autouse=True)
def no_api_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(llm, "load_env", lambda: None)


class FakeClient:
    """Stands in for anthropic.Anthropic: replays scripted responses and records each request."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        self.beta = NS(messages=NS(create=self._create))

    def _create(self, **kwargs):
        self.requests.append(json.loads(json.dumps(kwargs, default=lambda o: o.__dict__)))
        return self.responses.pop(0)


def text(t):
    return NS(type="text", text=t)


def tool_use(id_, name, input_):
    return NS(type="tool_use", id=id_, name=name, input=input_)


def msg(stop, *blocks):
    return NS(stop_reason=stop, content=list(blocks), model="claude-opus-5-5")


# --------------------------------------------------------------------------- guard
@pytest.mark.parametrize("sql", [
    "SELECT * FROM marts.rpt_kpis",
    "with x as (select * from marts.fct_gl) select count(*) from x",
    "SELECT tort_id, sum(natural_amount) FROM marts.fct_gl g JOIN marts.dim_account a USING (account_id) GROUP BY 1;",
])
def test_guard_allows_marts_selects(sql):
    assert T.validate_sql(sql)


@pytest.mark.parametrize("sql", [
    "DELETE FROM marts.fct_gl",
    "DROP TABLE marts.fct_gl",
    "INSERT INTO marts.fct_gl SELECT * FROM marts.fct_gl",
    "SELECT 1; DROP TABLE marts.fct_gl",
    "SELECT * FROM raw.accounting_ledger__journal_entries",
    "SELECT * FROM ground_truth.ground_truth_anomalies",
    "SELECT * FROM audit.run_log",
    "SELECT * FROM fct_gl",
    "SELECT * FROM read_parquet('data/raw/**/*.parquet')",
    "SELECT * FROM read_csv('/etc/passwd')",
    "SELECT getenv('ANTHROPIC_API_KEY')",
    "SELECT * FROM duckdb_settings()",
    "ATTACH 'other.duckdb'",
    "COPY (SELECT 1) TO 'out.csv'",
    "SELECT (SELECT count(*) FROM raw.bank_feed__bank_transactions)",
    "",
])
def test_guard_rejects_everything_else(sql):
    with pytest.raises(T.SqlRejected):
        T.validate_sql(sql)


def test_run_sql_caps_rows(con):
    r = T.run_sql(con, "SELECT * FROM marts.fct_gl", max_rows=5)
    assert r["row_count"] == 5 and r["truncated"] and len(r["rows"]) == 5
    r = T.run_sql(con, "SELECT * FROM marts.dim_account", max_rows=10_000)
    assert r["row_count"] <= T.MAX_ROWS


def test_get_kpi_and_unknown(con):
    r = T.get_kpi(con, "revenue", "2026-10", "firm", months=3)
    assert [v["period"] for v in r["values"]] == ["2026-08", "2026-09", "2026-10"]
    assert "available_kpis" in T.get_kpi(con, "nope")


def test_explain_variance_drivers_sum_to_line(con):
    r = T.explain_variance(con, "2026-10", "Contingency Fee Revenue", top_n=10)
    line = r["lines"][0]
    assert sum(t["change"] for t in line["drivers"]["by_tort"]) == pytest.approx(line["variance"], abs=0.01)


# --------------------------------------------------------------------------- agent loop
def test_agent_runs_tools_and_answers(con):
    client = FakeClient([
        msg("tool_use", text("Checking."), tool_use("t1", "get_kpi", {"kpi": "revenue", "period": "2026-10"}),
            tool_use("t2", "run_sql", {"sql": "SELECT count(*) AS n FROM marts.dim_case"})),
        msg("tool_use", tool_use("t3", "run_sql", {"sql": "SELECT * FROM raw.accounting_ledger__journal_entries"})),
        msg("end_turn", text("Revenue was $6.95M.")),
    ])
    result = F.ask(con, "What was revenue?", client=client)
    assert result.used_llm and result.answer == "Revenue was $6.95M."
    assert [c["name"] for c in result.tool_calls] == ["get_kpi", "run_sql", "run_sql"]
    assert [c["is_error"] for c in result.tool_calls] == [False, False, True]
    # parallel tool results go back in one user message, matched by id
    second = client.requests[1]["messages"][-1]
    assert second["role"] == "user" and [b["tool_use_id"] for b in second["content"]] == ["t1", "t2"]
    rejected = client.requests[2]["messages"][-1]["content"][0]
    assert rejected["is_error"] and "outside the marts schema" in rejected["content"]
    req = client.requests[0]
    assert req["model"] == llm.MODEL and {t["name"] for t in req["tools"]} == {"run_sql", "get_kpi", "explain_variance"}
    assert req["system"][0]["cache_control"] == {"type": "ephemeral"} and "marts.fct_gl" in req["system"][0]["text"]


def test_agent_stops_at_turn_limit(con):
    loop = [msg("tool_use", tool_use(f"t{i}", "get_kpi", {"kpi": "revenue"})) for i in range(F.MAX_TURNS)]
    result = F.ask(con, "loop forever", client=FakeClient(loop))
    assert result.stop_reason == "max_turns" and len(result.tool_calls) == F.MAX_TURNS


def test_agent_handles_refusal(con):
    result = F.ask(con, "x", client=FakeClient([msg("refusal")]))
    assert result.stop_reason == "refusal" and "declined" in result.answer


def test_agent_offline_without_key(con):
    assert llm.get_client() is None
    r = F.ask(con, "What was revenue in 2026-10?")
    assert not r.used_llm and r.tool_calls[0]["name"] == "get_kpi" and "6,948,797" in r.answer
    r = F.ask(con, "Why did net income change in 2026-10?")
    assert r.tool_calls[0]["name"] == "explain_variance" and "Net income" in r.answer


# --------------------------------------------------------------------------- commentary
def test_template_commentary_offline(con):
    text_, source = C.generate_commentary(con, "2026-10")
    assert source == "template" and "Contingency Fee Revenue" in text_ and "$6.95M" in text_


def test_llm_commentary_uses_facts_and_is_cached(con):
    client = FakeClient([msg("end_turn", text("Revenue rose $1.12M on hair relaxer settlements."))])
    con.execute("DROP TABLE IF EXISTS audit.close_commentary")
    first = C.commentary_for_package(con, "2026-10", "final", client=client)
    again = C.commentary_for_package(con, "2026-10", "final", client=FakeClient([]))
    assert first == again == "Revenue rose $1.12M on hair relaxer settlements."
    prompt = client.requests[0]["messages"][0]["content"]
    assert "2026-10" in prompt and "material_variances" in prompt
    assert con.execute("SELECT source FROM audit.close_commentary").fetchall() == [("claude-opus-5-5",)]
    con.execute("DROP TABLE audit.close_commentary")
