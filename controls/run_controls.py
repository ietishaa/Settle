"""Run validations + reconciliations as one audited run and score them against ground truth.

    python -m controls.run_controls [--as-of YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import duckdb

from controls.audit_log import FAIL, CheckResult, finish_run, start_run
from controls.evaluate import CatchRate, catch_rates, check_precision, format_catch_rates
from controls.reconciliation import Exception_, run_reconciliations
from controls.validations import run_validations
from pipelines.ingest import DEFAULT_DATA_DIR, DEFAULT_DB, connect

REPORT_DIR = DEFAULT_DATA_DIR / "reports"


@dataclass
class ControlsReport:
    run_id: str
    as_of: date
    checks: list[CheckResult]
    exceptions: list[Exception_]

    @property
    def critical_failures(self) -> list[CheckResult]:
        return [c for c in self.checks if c.status == FAIL]


def latest_as_of(con: duckdb.DuckDBPyConnection) -> date:
    return con.execute("SELECT min(d) FROM (SELECT max(landing_date) AS d FROM raw._ingest_log "
                       "WHERE system <> 'ground_truth' GROUP BY system)").fetchone()[0]


def run_controls(con: duckdb.DuckDBPyConnection, run_id: str, as_of: date,
                 data_dir: Path = DEFAULT_DATA_DIR, report_dir: Path | None = REPORT_DIR) -> ControlsReport:
    """Validations then reconciliations, all recorded under ``run_id``."""
    checks = run_validations(con, run_id, as_of, data_dir)
    recon_checks, exceptions = run_reconciliations(con, run_id, as_of, report_dir)
    return ControlsReport(run_id, as_of, checks + recon_checks, exceptions)


def write_catch_rate_report(rates: list[CatchRate], precision: list[tuple[str, int, int, float]],
                            path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["| anomaly type | check | caught | injected | recall |", "|---|---|---:|---:|---:|"]
    lines += [f"| {r.anomaly_type} | {r.check_name} | {r.caught} | {r.injected} | {r.recall:.1%} |" for r in rates]
    lines += ["", "| check | flagged | injected among flagged | precision |", "|---|---:|---:|---:|"]
    lines += [f"| {c} | {n} | {k} | {p:.1%} |" for c, n, k, p in precision]
    path.write_text("\n".join(lines) + "\n")
    return path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--as-of", type=date.fromisoformat)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    args = ap.parse_args(argv)
    con = connect(args.db)
    as_of = args.as_of or latest_as_of(con)
    run_id = start_run(con, "controls", as_of)
    try:
        report = run_controls(con, run_id, as_of, args.data_dir, args.data_dir / "reports")
        finish_run(con, run_id, "failed" if report.critical_failures else "success")
    except Exception as exc:
        finish_run(con, run_id, "error", repr(exc))
        raise
    print(f"Controls run {run_id} as of {as_of}")
    for c in report.checks:
        print(f"  [{c.status.upper():<4}] {c.check_name:<34} failed={c.failed_rows:>6}  {c.details}")
    rates = catch_rates(con, run_id)
    print("\nShare of injected dirty data caught:\n" + format_catch_rates(rates))
    out = write_catch_rate_report(rates, check_precision(con, run_id),
                                  args.data_dir / "reports" / f"control_catch_rates_{as_of}.md")
    print(f"\nReports: {out.parent}")
    return 1 if report.critical_failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
