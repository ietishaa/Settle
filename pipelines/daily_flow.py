"""Daily finance pipeline (Prefect):

    generate -> ingest -> dbt run -> dbt test -> controls -> recon -> anomalies -> forecasts -> reports

Every step is a plain function so the same pipeline runs under Prefect
(``python -m pipelines.daily_flow``) or directly (``--no-prefect``, and in
tests). Each run is recorded in ``audit.run_log``; each check in
``audit.check_results``.
"""
from __future__ import annotations

import argparse
import os
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable

from controls.audit_log import FAIL, PASS, WARN, CheckResult, finish_run, record_check, start_run
from controls.reconciliation import run_reconciliations
from controls.validations import run_validations
from generators import config as C
from generators.run_daily import latest_partition
from generators.simulation import generate
from pipelines.ingest import DEFAULT_DATA_DIR, DEFAULT_DB, connect, ingest
from pipelines.transform import run_dbt

ROOT = Path(__file__).resolve().parent.parent


class PipelineError(RuntimeError):
    pass


@dataclass
class PipelineConfig:
    data_dir: Path = DEFAULT_DATA_DIR
    db_path: Path = DEFAULT_DB
    as_of: date | None = None  # landing date to process through; default: the next day

    @property
    def report_dir(self) -> Path:
        return self.data_dir / "reports"


@dataclass
class PipelineResult:
    run_id: str
    as_of: date
    status: str
    steps: dict[str, Any] = field(default_factory=dict)
    timings: dict[str, float] = field(default_factory=dict)


# --------------------------------------------------------------------------- steps
def step_generate(cfg: PipelineConfig) -> tuple[date, date]:
    """Land every missing day through ``as_of`` (backfills if the landing zone is empty)."""
    last = latest_partition(cfg.data_dir)
    start = C.SIM_START if last is None else last + timedelta(days=1)
    end = cfg.as_of or start
    if end >= start:
        generate(end, start, cfg.data_dir)
    return start, end


def step_ingest(cfg: PipelineConfig, con) -> dict[str, int]:
    r = ingest(cfg.data_dir, cfg.db_path, con=con)
    return {"partitions_loaded": r.n_loaded, "rows": r.rows, "skipped": r.skipped}


def _dbt(cfg: PipelineConfig, args: list[str]) -> dict[str, int]:
    result = run_dbt(args, cfg.db_path)
    counts: dict[str, int] = {}
    for r in (result.result or []):
        counts[str(r.status)] = counts.get(str(r.status), 0) + 1
    if not result.success:
        raise PipelineError(f"dbt {' '.join(args)} failed: {counts or result.exception}")
    return counts


def step_dbt_run(cfg: PipelineConfig) -> dict[str, int]:
    return _dbt(cfg, ["run"])


def step_dbt_test(cfg: PipelineConfig, con, run_id: str) -> dict[str, int]:
    try:
        counts = _dbt(cfg, ["test"])
    except PipelineError as exc:
        record_check(con, run_id, CheckResult("dbt_tests", "dbt", FAIL, 1, None, str(exc)))
        raise
    failed = counts.get("warn", 0)
    record_check(con, run_id, CheckResult("dbt_tests", "dbt", WARN if failed else PASS, failed,
                                          sum(counts.values()), f"dbt test results: {counts}"))
    return counts


def step_controls(cfg: PipelineConfig, con, run_id: str, as_of: date) -> dict[str, Any]:
    results = run_validations(con, run_id, as_of, cfg.data_dir)
    critical = [r.check_name for r in results if r.status == FAIL]
    if critical:
        raise PipelineError(f"critical controls failed: {critical}")
    return {"checks": len(results), "warnings": sum(r.status == WARN for r in results)}


def step_recon(cfg: PipelineConfig, con, run_id: str, as_of: date) -> dict[str, int]:
    checks, exceptions = run_reconciliations(con, run_id, as_of, cfg.report_dir)
    return {c.check_name: c.failed_rows for c in checks} | {"timing_items": sum(e.severity == "timing" for e in exceptions)}


def step_anomalies(cfg: PipelineConfig, con, run_id: str, as_of: date) -> dict[str, Any]:
    """Score GL entries for anomalies (Phase 7 module); skipped if not installed."""
    try:
        from ml.anomaly_detection import score_and_store
    except ImportError:
        return {"skipped": "ml.anomaly_detection not available"}
    return score_and_store(con, run_id, as_of)


def step_forecasts(cfg: PipelineConfig, con, run_id: str, as_of: date) -> dict[str, Any]:
    """Refresh the 13-week cash forecast and capital plan daily; retrain the settlement model on Mondays."""
    from ml import capital_allocation, forecast_cash, settlement_model

    out: dict[str, Any] = {}
    fc = forecast_cash.run(con, as_of + timedelta(days=1))
    out["cash_13wk_mape"] = round(fc["metrics"]["driver"]["mape_13wk_net_cash_flow"], 4)
    has_scores = con.execute("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'ml' "
                             "AND table_name = 'case_scores'").fetchall()[0][0]
    if as_of.weekday() == 0 or not has_scores:
        sm = settlement_model.run(con, as_of)
        out["settlement_auc"] = round(sm["metrics"][sm["metrics"]["selected_model"]]["auc"], 4)
    out["capital_plan_npv"] = round(capital_allocation.run(con, as_of)["summary"]["expected_npv"], 2)
    return out


def step_reports(cfg: PipelineConfig, con, run_id: str, as_of: date) -> list[str]:
    """Close package for the latest elapsed month: preliminary on day 1, final once close entries post."""
    from agent.close_commentary import commentary_for_package
    from reporting.month_end_close import build_close_package, is_closed

    rows = con.execute("SELECT period FROM marts.rpt_months WHERE month_end < ? ORDER BY period DESC LIMIT 2",
                       [as_of]).fetchall()
    con.execute("CREATE SCHEMA IF NOT EXISTS audit")
    con.execute("CREATE TABLE IF NOT EXISTS audit.close_packages (period VARCHAR, status VARCHAR, path VARCHAR, "
                "run_id VARCHAR, generated_at TIMESTAMPTZ, business_days_after_month_end INTEGER, "
                "seconds_to_generate DOUBLE, adjustments_proposed INTEGER, adjustments_matching_posted INTEGER)")
    built = []
    for (period,) in rows:
        status = "final" if is_closed(con, period) else "preliminary"
        exists = con.execute("SELECT count(*) FROM audit.close_packages WHERE period = ? AND status = ?",
                             [period, status]).fetchall()[0][0]
        if not exists:
            commentary = commentary_for_package(con, period, status)  # Claude if a key is set, else template
            pkg = build_close_package(con, period, cfg.report_dir / "close", run_id, generated_on=as_of,
                                      commentary=commentary)
            built.append(f"{pkg.period}:{pkg.status}")
    return built


# --------------------------------------------------------------------------- orchestration
Step = Callable[..., Any]


def run_pipeline(cfg: PipelineConfig, wrap: Callable[[Step, str], Step] = lambda fn, name: fn) -> PipelineResult:
    """Run every step in order; ``wrap`` turns steps into Prefect tasks when running under Prefect."""
    timings: dict[str, float] = {}

    def call(name: str, fn: Step, *args: Any) -> Any:
        t0 = time.perf_counter()
        out = wrap(fn, name)(*args)
        timings[name] = round(time.perf_counter() - t0, 2)
        return out

    start, as_of = call("generate", step_generate, cfg)
    con = connect(cfg.db_path)
    run_id = start_run(con, "daily_flow", as_of, {"generated_from": start, "data_dir": cfg.data_dir})
    result = PipelineResult(run_id, as_of, "running", timings=timings)
    try:
        result.steps["generate"] = {"from": start, "to": as_of}
        result.steps["ingest"] = call("ingest", step_ingest, cfg, con)
        result.steps["dbt_run"] = call("dbt_run", step_dbt_run, cfg)
        result.steps["dbt_test"] = call("dbt_test", step_dbt_test, cfg, con, run_id)
        result.steps["controls"] = call("controls", step_controls, cfg, con, run_id, as_of)
        result.steps["recon"] = call("recon", step_recon, cfg, con, run_id, as_of)
        result.steps["anomalies"] = call("anomalies", step_anomalies, cfg, con, run_id, as_of)
        result.steps["forecasts"] = call("forecasts", step_forecasts, cfg, con, run_id, as_of)
        result.steps["reports"] = call("reports", step_reports, cfg, con, run_id, as_of)
        result.status = "success"
    except Exception as exc:
        result.status = "failed"
        finish_run(con, run_id, "failed", repr(exc))
        raise
    finally:
        if result.status == "success":
            finish_run(con, run_id, "success")
        con.close()
    return result


def prefect_flow():
    """Build the Prefect flow lazily (keeps Prefect state in the project's .prefect/)."""
    os.environ.setdefault("PREFECT_HOME", str(ROOT / ".prefect"))
    os.environ.setdefault("PREFECT_LOGGING_TO_API_WHEN_MISSING_FLOW", "ignore")
    from prefect import flow, task
    from prefect.cache_policies import NO_CACHE  # steps take live connections and must always re-run

    @flow(name="settle-daily-finance", log_prints=True)
    def daily_finance_flow(as_of: date | None = None, data_dir: str = str(DEFAULT_DATA_DIR),
                           db_path: str = str(DEFAULT_DB)) -> dict:
        cfg = PipelineConfig(Path(data_dir), Path(db_path), as_of)
        res = run_pipeline(cfg, wrap=lambda fn, name: task(fn, name=name, cache_policy=NO_CACHE))
        print(f"run {res.run_id} {res.status} as of {res.as_of}: {res.steps}")
        return {"run_id": res.run_id, "as_of": str(res.as_of), "status": res.status, "timings": res.timings}

    return daily_finance_flow


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--as-of", type=date.fromisoformat, help="process through this landing date (default: next day)")
    ap.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--no-prefect", action="store_true", help="run the steps directly, without Prefect")
    args = ap.parse_args(argv)
    if args.no_prefect:
        res = run_pipeline(PipelineConfig(args.data_dir, args.db, args.as_of))
        print(f"run {res.run_id} {res.status} as of {res.as_of}")
        for name, out in res.steps.items():
            print(f"  {name:<10} {res.timings.get(name, 0):>6.1f}s  {out}")
    else:
        out = prefect_flow()(as_of=args.as_of, data_dir=str(args.data_dir), db_path=str(args.db))
        print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
