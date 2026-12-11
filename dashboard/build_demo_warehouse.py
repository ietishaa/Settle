"""Build the compact, committed demo warehouse the hosted dashboard reads (demo/warehouse.duckdb).

    python -m dashboard.build_demo_warehouse            # from data/warehouse.duckdb after a pipeline run

Copies every marts and ml table, the audit tables the dashboard shows, and materializes the one staging view it
reads. Raw, intermediate and ground-truth data are left out, and absolute local paths are made repo-relative.
"""
from __future__ import annotations

import argparse
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "data" / "warehouse.duckdb"
TARGET = ROOT / "demo" / "warehouse.duckdb"

FULL_SCHEMAS = ["marts", "ml"]
EXTRA_TABLES = [
    "audit.run_log", "audit.check_results", "audit.recon_exceptions", "audit.anomaly_scores",
    "staging.stg_litigation_funding__facility_transactions",
]


def tables_to_copy(con: duckdb.DuckDBPyConnection) -> list[str]:
    rows = con.execute(
        "SELECT schema_name || '.' || table_name FROM duckdb_tables() WHERE database_name = 'src' "
        f"AND schema_name IN ({', '.join('?' * len(FULL_SCHEMAS))}) ORDER BY 1", FULL_SCHEMAS).fetchall()
    return [r[0] for r in rows] + EXTRA_TABLES


def strip_local_paths(con: duckdb.DuckDBPyConnection, prefix: str) -> None:
    """Rewrite absolute paths under ``prefix`` to repo-relative ones in every text column."""
    cols = con.execute("SELECT schema_name, table_name, column_name FROM duckdb_columns() "
                       "WHERE database_name = current_database() AND data_type = 'VARCHAR'").fetchall()
    for schema, table, col in cols:
        con.execute(f'UPDATE {schema}.{table} SET "{col}" = replace("{col}", ?, \'\') WHERE contains("{col}", ?)',
                    [prefix, prefix])


def build(source: Path = SOURCE, target: Path = TARGET) -> Path:
    """Write a fresh demo warehouse at ``target`` from ``source``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp.duckdb")
    tmp.unlink(missing_ok=True)
    con = duckdb.connect(str(tmp))
    try:
        con.execute(f"ATTACH '{source}' AS src (READ_ONLY)")
        for name in tables_to_copy(con):
            schema, _ = name.split(".")
            con.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
            con.execute(f"CREATE TABLE {name} AS SELECT * FROM src.{name}")
        con.execute("DETACH src")
        strip_local_paths(con, str(ROOT) + "/")
        con.execute("CHECKPOINT")
    finally:
        con.close()
    tmp.replace(target)
    return target


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--source", type=Path, default=SOURCE)
    p.add_argument("--target", type=Path, default=TARGET)
    a = p.parse_args()
    out = build(a.source, a.target)
    print(f"wrote {out} ({out.stat().st_size / 1e6:.1f} MB)")
