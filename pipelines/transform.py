"""Run dbt against the warehouse (absolute path, UTC session).

    python -m pipelines.transform                 # dbt build (run + test)
    python -m pipelines.transform run -s staging  # any dbt args pass through
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from dbt.cli.main import dbtRunner, dbtRunnerResult

ROOT = Path(__file__).resolve().parent.parent
DBT_DIR = ROOT / "dbt_project"
DEFAULT_DB = ROOT / "data" / "warehouse.duckdb"


def run_dbt(args: list[str] | None = None, db_path: Path = DEFAULT_DB) -> dbtRunnerResult:
    """Invoke dbt in-process; defaults to ``dbt build``."""
    os.environ["SETTLE_WAREHOUSE"] = str(Path(db_path).resolve())
    args = list(args or ["build"])
    return dbtRunner().invoke([*args, "--project-dir", str(DBT_DIR), "--profiles-dir", str(DBT_DIR)])


def main(argv: list[str] | None = None) -> int:
    result = run_dbt(argv if argv is not None else sys.argv[1:] or None)
    return 0 if result.success else 1


if __name__ == "__main__":
    raise SystemExit(main())
