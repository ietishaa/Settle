"""Audit trail: every pipeline run and every check result is written to the ``audit`` schema.

Tables:
    audit.run_log         one row per pipeline run
    audit.check_results   one row per check per run (run_id, check_name, status, failed_rows, ts)
    audit.check_failures  failing record ids per check per run (for drill-down and evaluation)
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import duckdb

PASS, WARN, FAIL, ERROR = "pass", "warn", "fail", "error"


@dataclass
class CheckResult:
    check_name: str
    category: str
    status: str
    failed_rows: int
    total_rows: int | None = None
    details: str = ""
    failures: list[tuple[str, str]] = field(default_factory=list)  # (record_id, reason)


def ensure_audit_schema(con: duckdb.DuckDBPyConnection) -> None:
    con.execute("CREATE SCHEMA IF NOT EXISTS audit")
    con.execute("""
        CREATE TABLE IF NOT EXISTS audit.run_log (
            run_id VARCHAR PRIMARY KEY, pipeline VARCHAR, as_of_date DATE,
            started_at TIMESTAMPTZ, finished_at TIMESTAMPTZ, status VARCHAR,
            params VARCHAR, error VARCHAR)
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS audit.check_results (
            run_id VARCHAR, check_name VARCHAR, category VARCHAR, status VARCHAR,
            failed_rows BIGINT, total_rows BIGINT, details VARCHAR, ts TIMESTAMPTZ)
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS audit.check_failures (
            run_id VARCHAR, check_name VARCHAR, record_id VARCHAR, reason VARCHAR)
    """)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def start_run(con: duckdb.DuckDBPyConnection, pipeline: str, as_of: Any = None,
              params: dict[str, Any] | None = None) -> str:
    """Open a run and return its run_id."""
    ensure_audit_schema(con)
    run_id = f"{pipeline}-{_now():%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:6]}"
    con.execute("INSERT INTO audit.run_log VALUES (?, ?, ?, ?, NULL, 'running', ?, NULL)",
                [run_id, pipeline, as_of, _now(), json.dumps(params or {}, default=str)])
    return run_id


def finish_run(con: duckdb.DuckDBPyConnection, run_id: str, status: str, error: str | None = None) -> None:
    con.execute("UPDATE audit.run_log SET finished_at = ?, status = ?, error = ? WHERE run_id = ?",
                [_now(), status, error, run_id])


def record_check(con: duckdb.DuckDBPyConnection, run_id: str, result: CheckResult) -> CheckResult:
    """Persist one check result and its failing records."""
    ensure_audit_schema(con)
    con.execute("INSERT INTO audit.check_results VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [run_id, result.check_name, result.category, result.status, result.failed_rows,
                 result.total_rows, result.details, _now()])
    if result.failures:
        con.executemany("INSERT INTO audit.check_failures VALUES (?, ?, ?, ?)",
                        [(run_id, result.check_name, rid, reason) for rid, reason in result.failures])
    return result
