"""AI-driven anomaly detection on GL entries, bank transactions and case events.

Two detectors, combined:

* Rules learned from history (no hard-coded generator knowledge): rare
  vendor->account pairs, missing case_id for vendors that almost always tag
  one, repeat same-vendor same-amount payments, late postings, off-hours or
  unapproved manual entries, bank transactions with no matching GL cash line,
  and late-landing case events.
* Isolation Forest over engineered journal-entry features (amount, lines,
  posting hour/lag, round amounts, account-signature and user rarity, amount
  z-score within signature, vendor/account and case-tag rarity, repeats).

Statistics and the forest are fit on the training period (before
``TEST_START``) and evaluated on the test period against the hidden
``ground_truth_anomalies``: precision / recall / F1 per anomaly type.

    python -m ml.anomaly_detection
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest

from ml.common import connect, df, latest_data_date, save_metrics

TEST_START = date(2026, 1, 1)
CONTAMINATION = 0.01
LATE_DAYS = 2
RARE_VENDOR_ACCOUNT_SHARE = 0.05
CASE_TAG_VENDOR_RATE = 0.9
REPEAT_WINDOW_DAYS = 14
BANK_MATCH_WINDOW_DAYS = 10
TYPES = ("duplicate_vendor_payment", "missing_case_id", "miscoded_account", "late_arriving_record",
         "unusual_journal_entry", "unmatched_bank_deposit")
IF_FEATURES = ["log_amount", "n_lines", "posted_hour", "posted_weekend", "posting_lag_days", "is_round_amount",
               "signature_log_freq", "user_signature_log_freq", "amount_z_in_signature", "is_system_user",
               "vendor_account_share", "missing_case_score", "repeat_payments"]


# --------------------------------------------------------------------------- features
def journal_features(con) -> pd.DataFrame:
    je = df(con, """
        SELECT journal_id, any_value(entry_date) AS entry_date, any_value(posted_at) AS posted_at,
               any_value(posted_date) AS posted_date, any_value(source) AS source, any_value(created_by) AS created_by,
               any_value(description) AS description, sum(debit) AS amount, count(*) AS n_lines,
               array_to_string(list_sort(list_distinct(list(account_id) FILTER (WHERE debit > 0))), '+') AS dr_accounts,
               array_to_string(list_sort(list_distinct(list(account_id) FILTER (WHERE credit > 0))), '+') AS cr_accounts,
               max(vendor_id) AS vendor_id,
               max(account_id) FILTER (WHERE debit > 0) AS debit_account,
               count(case_id) FILTER (WHERE debit > 0) AS debit_case_lines
        FROM marts.fct_gl GROUP BY journal_id
    """)
    je["entry_date"] = pd.to_datetime(je.entry_date)
    je["posted_date"] = pd.to_datetime(je.posted_date)
    je["amount"] = je.amount.astype(float)
    je["signature"] = je.source + ":" + je.dr_accounts.fillna("") + "/" + je.cr_accounts.fillna("")
    je["posted_hour"] = pd.to_datetime(je.posted_at, utc=True).dt.hour
    je["posted_weekend"] = (je.posted_date.dt.day_of_week >= 5).astype(int)
    je["posting_lag_days"] = (je.posted_date - je.entry_date).dt.days
    je["log_amount"] = np.log1p(je.amount)
    je["is_round_amount"] = ((je.amount % 1000 == 0) & (je.amount >= 10_000)).astype(int)
    je["is_system_user"] = je.created_by.str.startswith("svc_").astype(int)
    je["is_ap_invoice"] = (je.source == "AP") & je.cr_accounts.eq("2000")
    je["is_ap_payment"] = (je.source == "AP") & je.dr_accounts.eq("2000") & je.cr_accounts.eq("1000")
    return je


@dataclass
class History:
    """Frequencies learned from the training period."""
    signature_freq: pd.Series
    user_signature_freq: pd.Series
    sig_amount_mean: pd.Series
    sig_amount_std: pd.Series
    vendor_account_share: pd.Series
    vendor_case_rate: pd.Series
    approved_manual_users: set[str]

    @classmethod
    def fit(cls, je: pd.DataFrame) -> "History":
        inv = je[je.is_ap_invoice]
        va = inv.groupby(["vendor_id", "debit_account"]).size()
        return cls(
            signature_freq=je.signature.value_counts(),
            user_signature_freq=(je.created_by + "|" + je.signature).value_counts(),
            sig_amount_mean=je.groupby("signature").log_amount.mean(),
            sig_amount_std=je.groupby("signature").log_amount.std().fillna(0) + 0.25,
            vendor_account_share=va / va.groupby(level=0).transform("sum"),
            vendor_case_rate=inv.assign(tagged=inv.debit_case_lines > 0).groupby("vendor_id").tagged.mean(),
            approved_manual_users=set(je.loc[je.source == "CLOSE", "created_by"]),
        )


def enrich(je: pd.DataFrame, h: History) -> pd.DataFrame:
    je = je.copy()
    je["signature_log_freq"] = np.log1p(je.signature.map(h.signature_freq).fillna(0))
    je["user_signature_log_freq"] = np.log1p((je.created_by + "|" + je.signature).map(h.user_signature_freq).fillna(0))
    mean = je.signature.map(h.sig_amount_mean).fillna(je.log_amount)
    std = je.signature.map(h.sig_amount_std).fillna(1.0)
    je["amount_z_in_signature"] = ((je.log_amount - mean) / std).abs()
    pair = pd.MultiIndex.from_arrays([je.vendor_id.fillna(""), je.debit_account.fillna("")])
    share = pd.Series(h.vendor_account_share.reindex(pair).values, index=je.index)
    je["vendor_account_share"] = np.where(je.is_ap_invoice, share.fillna(0.0), 1.0)
    rate = je.vendor_id.map(h.vendor_case_rate).fillna(0.0)
    je["missing_case_score"] = np.where(je.is_ap_invoice & (je.debit_case_lines == 0), rate, 0.0)
    pay = je[je.is_ap_payment].sort_values(["vendor_id", "amount", "entry_date", "journal_id"])
    prev = pay.groupby(["vendor_id", "amount"]).entry_date.shift()
    repeat = ((pay.entry_date - prev).dt.days <= REPEAT_WINDOW_DAYS).astype(int)
    je["repeat_payments"] = repeat.reindex(je.index).fillna(0).astype(int)
    return je


def repeat_invoice_payments(con) -> set[str]:
    """Journal ids of payments against an invoice that was already paid (AP three-way-match control)."""
    rows = df(con, """
        SELECT journal_id FROM (
            SELECT journal_id, row_number() OVER (PARTITION BY invoice_id ORDER BY payment_date, payment_id) AS n
            FROM staging.stg_accounting_ledger__ap_payments) WHERE n > 1
    """)
    return set(rows.journal_id)


# --------------------------------------------------------------------------- detectors
def rule_flags(je: pd.DataFrame, h: History, repaid: set[str]) -> pd.DataFrame:
    """(entity_type, entity_id, predicted_type, reason) for every rule hit on journal entries."""
    rules = [
        ("duplicate_vendor_payment", je.journal_id.isin(repaid), "invoice already paid by an earlier payment"),
        ("miscoded_account", je.is_ap_invoice & (je.vendor_account_share < RARE_VENDOR_ACCOUNT_SHARE),
         "vendor rarely billed to this account"),
        ("missing_case_id", je.missing_case_score >= CASE_TAG_VENDOR_RATE, "vendor almost always tagged to a case"),
        ("late_arriving_record", (je.posting_lag_days > LATE_DAYS) & ~je.source.isin(["CLOSE", "OPENING"]),
         "posted more than 2 days after entry date"),
        ("unusual_journal_entry", (je.is_system_user == 0) & je.source.ne("OPENING")
         & (~je.created_by.isin(h.approved_manual_users) | (je.posted_hour < 12) | (je.posted_weekend == 1)),
         "manual entry off-hours, on a weekend, or by an unapproved user"),
    ]
    out = [pd.DataFrame({"entity_type": "journal_entry", "entity_id": je.loc[m, "journal_id"],
                         "predicted_type": t, "reason": why}) for t, m, why in rules]
    return pd.concat(out, ignore_index=True)


def bank_flags(con, as_of: date) -> pd.DataFrame:
    """Bank transactions with no exactly matching GL cash line on the same account within the window."""
    return df(con, f"""
        WITH gl AS (
            SELECT CASE account_id WHEN '1000' THEN 'operating' ELSE 'iolta_trust' END AS acct, entry_date,
                   sum(net_debit) AS amount
            FROM marts.fct_gl WHERE account_id IN ('1000', '1010') AND source <> 'OPENING'
            GROUP BY journal_id, account_id, entry_date
        )
        SELECT 'bank_transaction' AS entity_type, b.bank_txn_id AS entity_id,
               'unmatched_bank_deposit' AS predicted_type, 'no GL cash entry for this amount' AS reason
        FROM marts.fct_cash b
        WHERE b.posted_date <= CAST(? AS DATE) - {BANK_MATCH_WINDOW_DAYS}
          AND NOT EXISTS (SELECT 1 FROM gl WHERE gl.acct = b.bank_account_type AND gl.amount = b.amount
                          AND abs(gl.entry_date - b.posted_date) <= {BANK_MATCH_WINDOW_DAYS})
    """, [as_of])


def event_flags(con) -> pd.DataFrame:
    return df(con, f"""
        SELECT 'case_event' AS entity_type, event_id AS entity_id, 'late_arriving_record' AS predicted_type,
               'stage event landed ' || landing_lag_days || ' days late' AS reason
        FROM staging.stg_case_management__case_stage_events
        WHERE landing_lag_days > {LATE_DAYS} AND landed_date > (SELECT min(landed_date) FROM
              staging.stg_case_management__case_stage_events)
    """)


def isolation_forest(train: pd.DataFrame, score: pd.DataFrame) -> pd.Series:
    """Fit on training entries; return anomaly scores (higher = more anomalous) and flags at the train threshold."""
    model = IsolationForest(n_estimators=300, contamination=CONTAMINATION, random_state=0)
    model.fit(train[IF_FEATURES])
    return pd.Series(-model.score_samples(score[IF_FEATURES]), index=score.index), \
        float(-model.offset_)


# --------------------------------------------------------------------------- evaluation
def ground_truth(con) -> pd.DataFrame:
    return df(con, """
        SELECT g.anomaly_type,
               CASE WHEN g.table_name = 'bank_transactions' THEN 'bank_transaction'
                    WHEN g.table_name = 'case_stage_events' THEN 'case_event' ELSE 'journal_entry' END AS entity_type,
               coalesce(i.journal_id, p.journal_id, g.record_id) AS entity_id
        FROM ground_truth.ground_truth_anomalies g
        LEFT JOIN staging.stg_accounting_ledger__ap_invoices i ON g.table_name = 'ap_invoices' AND i.invoice_id = g.record_id
        LEFT JOIN staging.stg_accounting_ledger__ap_payments p ON g.table_name = 'ap_payments' AND p.payment_id = g.record_id
    """).drop_duplicates()


def prf(pred: set, truth: set) -> dict[str, float]:
    tp = len(pred & truth)
    p = tp / len(pred) if pred else 0.0
    r = tp / len(truth) if truth else 0.0
    return {"precision": p, "recall": r, "f1": 2 * p * r / (p + r) if p + r else 0.0,
            "tp": tp, "predicted": len(pred), "actual": len(truth)}


def detect(con, as_of: date, fit_before: date) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Run both detectors over all data; statistics fit on entries dated before ``fit_before``."""
    je = journal_features(con)
    train_mask = je.entry_date < pd.Timestamp(fit_before)
    h = History.fit(je[train_mask])
    je = enrich(je, h)
    scores, threshold = isolation_forest(je[train_mask], je)
    je["anomaly_score"] = scores
    je["if_flag"] = je.anomaly_score > threshold
    rules = pd.concat([rule_flags(je, h, repeat_invoice_payments(con)), bank_flags(con, as_of), event_flags(con)], ignore_index=True)
    # the forest's outliers are labelled "unusual" only for human-posted entries; system-feed outliers
    # (large but routine settlements, facility draws) are kept as low-priority review items
    human = je.is_system_user == 0
    forest = pd.DataFrame({"entity_type": "journal_entry", "entity_id": je.loc[je.if_flag, "journal_id"],
                           "predicted_type": np.where(human[je.if_flag], "unusual_journal_entry", "statistical_outlier"),
                           "reason": "isolation forest outlier"})
    return je, pd.concat([rules.assign(detector="rules"), forest.assign(detector="isolation_forest")],
                         ignore_index=True)


def entity_dates(con, je: pd.DataFrame) -> pd.DataFrame:
    other = df(con, """
        SELECT 'bank_transaction' AS entity_type, bank_txn_id AS entity_id, posted_date AS entity_date FROM marts.fct_cash
        UNION ALL
        SELECT 'case_event', event_id, event_date FROM staging.stg_case_management__case_stage_events
    """)
    jd = pd.DataFrame({"entity_type": "journal_entry", "entity_id": je.journal_id, "entity_date": je.entry_date})
    out = pd.concat([jd, other], ignore_index=True)
    out["entity_date"] = pd.to_datetime(out.entity_date)
    return out


def evaluate(con, as_of: date | None = None) -> dict:
    as_of = as_of or latest_data_date(con)
    je, flags = detect(con, as_of, TEST_START)
    dates = entity_dates(con, je)
    in_test = dates[(dates.entity_date >= pd.Timestamp(TEST_START))
                    & (dates.entity_date <= pd.Timestamp(as_of - timedelta(days=BANK_MATCH_WINDOW_DAYS)))]
    test_keys = set(zip(in_test.entity_type, in_test.entity_id))
    gt = ground_truth(con)
    gt = gt[[k in test_keys for k in zip(gt.entity_type, gt.entity_id)]]
    flags = flags[[k in test_keys for k in zip(flags.entity_type, flags.entity_id)]]

    metrics: dict = {"test_window": f"{TEST_START} .. {as_of - timedelta(days=BANK_MATCH_WINDOW_DAYS)}",
                     "fit_before": str(TEST_START), "contamination": CONTAMINATION, "per_type": {}}
    for detector in ("rules", "isolation_forest", "combined"):
        f = flags if detector == "combined" else flags[flags.detector == detector]
        f = f[f.predicted_type != "statistical_outlier"]  # review-only, not an anomaly prediction
        per = {}
        for t in TYPES:
            truth = set(zip(*gt[gt.anomaly_type == t][["entity_type", "entity_id"]].values.T)) if (gt.anomaly_type == t).any() else set()
            pred = set(zip(*f[f.predicted_type == t][["entity_type", "entity_id"]].values.T)) if (f.predicted_type == t).any() else set()
            per[t] = prf(pred, truth)
        any_truth = set(zip(gt.entity_type, gt.entity_id))
        any_pred = set(zip(f.entity_type, f.entity_id))
        per["ANY (entity-level)"] = prf(any_pred, any_truth)
        metrics["per_type"][detector] = per
    # isolation forest alone, judged on whether it surfaces *any* injected anomaly among journal entries
    je_test = je[je.entry_date >= pd.Timestamp(TEST_START)]
    je_truth = set(gt.loc[gt.entity_type == "journal_entry", "entity_id"])
    metrics["isolation_forest_any_je"] = prf(set(je_test.loc[je_test.if_flag, "journal_id"]), je_truth)
    return metrics


# --------------------------------------------------------------------------- pipeline hook
def score_and_store(con, run_id: str, as_of: date) -> dict:
    """Production scoring for the daily flow: fit on all history up to ``as_of``; store flagged entities."""
    je, flags = detect(con, as_of, as_of + timedelta(days=1))
    scores = je.set_index("journal_id").anomaly_score
    meta = je.set_index("journal_id")[["amount", "source", "created_by", "description"]]
    dates = entity_dates(con, je).drop_duplicates(["entity_type", "entity_id"]).set_index(["entity_type", "entity_id"])
    agg = (flags.groupby(["entity_type", "entity_id"])
           .agg(predicted_types=("predicted_type", lambda s: ", ".join(sorted(set(s)))),
                reasons=("reason", lambda s: "; ".join(sorted(set(s)))),
                detectors=("detector", lambda s: ", ".join(sorted(set(s)))))
           .reset_index())
    agg["anomaly_score"] = agg.entity_id.map(scores).astype(float)
    agg = agg.join(meta, on="entity_id").join(dates, on=["entity_type", "entity_id"])
    agg = agg.rename(columns={"entity_date": "entry_date"})
    agg.insert(0, "run_id", run_id)
    agg.insert(1, "as_of", as_of)
    agg["scored_at"] = datetime.now(timezone.utc)
    agg["is_flagged"] = agg.predicted_types != "statistical_outlier"  # forest-only system outliers: review queue
    agg["entry_date"] = pd.to_datetime(agg.entry_date).dt.date
    con.execute("CREATE SCHEMA IF NOT EXISTS audit")
    con.register("_scores", agg)
    try:
        exists = con.execute("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'audit' "
                             "AND table_name = 'anomaly_scores'").fetchall()[0][0]
        if exists:
            con.execute("DELETE FROM audit.anomaly_scores WHERE as_of = ?", [as_of])  # idempotent per day
            con.execute("INSERT INTO audit.anomaly_scores BY NAME SELECT * FROM _scores")
        else:
            con.execute("CREATE TABLE audit.anomaly_scores AS SELECT * FROM _scores")
    finally:
        con.unregister("_scores")
    flagged = agg[agg.is_flagged]
    recent = flagged[pd.to_datetime(flagged.entry_date) >= pd.Timestamp(as_of - timedelta(days=7))]
    return {"flagged_total": len(flagged), "flagged_last_7_days": len(recent), "review_queue": int((~agg.is_flagged).sum()),
            "by_type": flagged.predicted_types.str.split(", ").explode().value_counts().to_dict()}


def format_metrics(m: dict) -> str:
    lines = [f"Test window {m['test_window']} (fit on data before {m['fit_before']})",
             f"{'detector':<17} {'anomaly type':<26} {'precision':>9} {'recall':>7} {'f1':>6}  tp/pred/actual"]
    for det, per in m["per_type"].items():
        for t, r in per.items():
            if r["actual"] or r["predicted"]:
                lines.append(f"{det:<17} {t:<26} {r['precision']:>9.1%} {r['recall']:>7.1%} {r['f1']:>6.3f}  "
                             f"{r['tp']}/{r['predicted']}/{r['actual']}")
    r = m["isolation_forest_any_je"]
    lines.append(f"isolation forest vs any injected JE anomaly: precision {r['precision']:.1%}, "
                 f"recall {r['recall']:.1%} ({r['tp']}/{r['predicted']} flagged)")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--as-of", type=date.fromisoformat)
    args = ap.parse_args(argv)
    con = connect()
    m = evaluate(con, args.as_of)
    save_metrics("anomaly_detection", m)
    print(format_metrics(m))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
