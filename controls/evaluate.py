"""Score controls against the hidden ground truth: which share of each injected anomaly type each check catches."""
from __future__ import annotations

from dataclasses import dataclass

import duckdb


@dataclass
class CatchRate:
    check_name: str
    anomaly_type: str
    injected: int
    caught: int

    @property
    def recall(self) -> float:
        return self.caught / self.injected if self.injected else 0.0


def catch_rates(con: duckdb.DuckDBPyConnection, run_id: str) -> list[CatchRate]:
    """Recall of every (check, anomaly type) pair with at least one hit, plus 'ANY CONTROL' per type."""
    rows = con.execute("""
        WITH gt AS (SELECT DISTINCT anomaly_type, record_id FROM ground_truth.ground_truth_anomalies),
             injected AS (SELECT anomaly_type, count(*) AS n FROM gt GROUP BY 1),
             flagged AS (SELECT DISTINCT check_name, record_id FROM audit.check_failures WHERE run_id = ?),
             hits AS (
                 SELECT f.check_name, g.anomaly_type, count(DISTINCT g.record_id) AS caught
                 FROM flagged f JOIN gt g USING (record_id) GROUP BY 1, 2
                 UNION ALL
                 SELECT 'ANY CONTROL', g.anomaly_type, count(DISTINCT g.record_id)
                 FROM gt g WHERE g.record_id IN (SELECT record_id FROM flagged) GROUP BY 2
             )
        SELECT h.check_name, i.anomaly_type, i.n, coalesce(h.caught, 0)
        FROM injected i LEFT JOIN hits h USING (anomaly_type)
        ORDER BY i.anomaly_type, h.check_name = 'ANY CONTROL', coalesce(h.caught, 0) DESC
    """, [run_id]).fetchall()
    return [CatchRate(c or "ANY CONTROL", t, n, k) for c, t, n, k in rows]


def check_precision(con: duckdb.DuckDBPyConnection, run_id: str) -> list[tuple[str, int, int, float]]:
    """(check_name, flagged, flagged_that_are_injected, precision) for checks that flagged anything."""
    rows = con.execute("""
        WITH gt AS (SELECT DISTINCT record_id FROM ground_truth.ground_truth_anomalies),
             flagged AS (SELECT DISTINCT check_name, record_id FROM audit.check_failures WHERE run_id = ?)
        SELECT check_name, count(*), count(*) FILTER (WHERE record_id IN (SELECT record_id FROM gt))
        FROM flagged GROUP BY 1 ORDER BY 1
    """, [run_id]).fetchall()
    return [(c, n, k, k / n) for c, n, k in rows]


def format_catch_rates(rates: list[CatchRate]) -> str:
    lines = [f"{'anomaly_type':<26} {'check':<34} {'caught':>7} / {'injected':<8} {'recall':>7}"]
    for r in rates:
        lines.append(f"{r.anomaly_type:<26} {r.check_name:<34} {r.caught:>7} / {r.injected:<8} {r.recall:>7.1%}")
    return "\n".join(lines)
