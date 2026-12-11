"""Phase 7: anomaly detection evaluated against the hidden ground truth (time-based: fit pre-2026, test 2026)."""
from __future__ import annotations

from datetime import date

import pytest

from ml import anomaly_detection as A
from pipelines.ingest import connect

AS_OF = date(2026, 11, 30)


@pytest.fixture(scope="module")
def con(warehouse):
    db, _ = warehouse
    return connect(db)


@pytest.fixture(scope="module")
def metrics(con):
    return A.evaluate(con, AS_OF)


def test_prf_math():
    r = A.prf({1, 2, 3, 4}, {3, 4, 5})
    assert r["tp"] == 2 and r["precision"] == 0.5 and r["recall"] == pytest.approx(2 / 3)
    assert A.prf(set(), {1})["f1"] == 0.0


@pytest.mark.parametrize("anomaly_type", A.TYPES)
def test_combined_detector_recall_and_precision(metrics, anomaly_type):
    r = metrics["per_type"]["combined"][anomaly_type]
    assert r["actual"] > 0, "test window should contain injected anomalies of every type"
    assert r["recall"] >= 0.9
    if anomaly_type != "unusual_journal_entry":  # forest outliers among manual entries are a review queue
        assert r["precision"] >= 0.9


def test_isolation_forest_surfaces_unusual_entries(metrics):
    r = metrics["per_type"]["isolation_forest"]["unusual_journal_entry"]
    assert r["recall"] == 1.0
    base_rate = metrics["isolation_forest_any_je"]["actual"] / 80_000
    assert metrics["isolation_forest_any_je"]["precision"] > 10 * base_rate  # far better than random sampling


def test_overall_entity_level(metrics):
    r = metrics["per_type"]["combined"]["ANY (entity-level)"]
    assert r["recall"] >= 0.95 and r["precision"] >= 0.6


def test_history_fit_excludes_test_period(con):
    je = A.journal_features(con)
    h = A.History.fit(je[je.entry_date < "2026-01-01"])
    assert h.signature_freq.sum() == (je.entry_date < "2026-01-01").sum()


def test_score_and_store_is_idempotent_per_day(con):
    first = A.score_and_store(con, "test-run-1", AS_OF)
    A.score_and_store(con, "test-run-2", AS_OF)
    rows = con.execute("SELECT count(*), count(DISTINCT run_id) FROM audit.anomaly_scores WHERE as_of = ?",
                       [AS_OF]).fetchall()[0]
    assert rows[1] == 1
    assert first["flagged_total"] > 0
    cols = {c[0] for c in con.execute("DESCRIBE audit.anomaly_scores").fetchall()}
    assert {"run_id", "scored_at", "is_flagged", "anomaly_score", "predicted_types", "reasons"} <= cols
