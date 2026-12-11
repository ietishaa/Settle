# Settle: finance intelligence for a mass-tort law firm

Settle simulates the finance function of a plaintiff mass-tort law firm. It replaces month-end spreadsheets and after-the-fact reporting with a daily, automated, AI-assisted platform:

- one warehouse that is the single source of truth for cases, the general ledger, bank activity and litigation funding
- controls and reconciliations that run every day
- a month-end close package that builds itself
- forecasts of cash and case outcomes
- anomaly detection measured against a hidden answer key
- a Claude-powered finance agent that answers questions over the marts and writes the variance commentary

All data is synthetic: a seeded, deterministic simulation of six mass torts over two years, with known dirty data injected on purpose.

## The problem

A firm with 20,000 claimants spread across six torts has finance data in four systems that do not talk to each other:

| System | Holds |
|---|---|
| Case management | Claimants, case stages, settlements |
| Accounting ledger | GL, AP, vendors |
| Litigation-funding facility | Draws, interest, repayments |
| Bank | Operating and IOLTA trust accounts |

Revenue is lumpy and depends on court calendars. Case costs are advanced years before any fee arrives, and the firm borrows against its docket. The result:

- Partners see a P&L 5–8 business days after month end.
- Reconciliations are manual.
- Nobody can say with confidence which tort portfolio deserves the next marketing dollar.

## Architecture

```mermaid
flowchart LR
    subgraph Sources["Source systems (synthetic, seeded)"]
        CM[Case management<br/>claimants · stages · settlements]
        GL[Accounting ledger<br/>GL · AP · vendors]
        LF[Litigation funding<br/>draws · interest · repayments]
        BK[Bank feed<br/>operating · IOLTA trust]
    end

    subgraph Lake["Landing zone"]
        RAW[(data/raw/&lt;system&gt;/&lt;date&gt;/*.parquet<br/>append-only, late arrivals)]
    end

    subgraph WH["DuckDB warehouse (UTC, DECIMAL 18,2)"]
        R[raw] --> S[staging<br/>15 dbt models] --> I[intermediate] --> M[marts<br/>fct_gl · fct_cash · fct_case_economics<br/>dim_case · dim_account · dim_date]
        M --> RP[reporting<br/>income statement · balance sheet<br/>cash flow · 19 KPIs]
        A[(audit<br/>run_log · check_results · recon_exceptions<br/>anomaly_scores · close_packages)]
        ML[(ml<br/>cash_forecast · case_scores<br/>capital_allocation)]
    end

    CM & GL & LF & BK --> RAW -->|idempotent ingest| R
    M --> CTRL[Controls + reconciliation<br/>bank ↔ GL ↔ settlements ↔ AP] --> A
    M --> AD[Anomaly detection<br/>learned rules + Isolation Forest] --> A
    M --> FC[Forecasts<br/>13-week cash · P settle · capital plan] --> ML
    RP --> CLOSE[Month-end close package<br/>Excel, 11 sheets]
    AG[Claude finance agent<br/>read-only text-to-SQL] -->|marts only, row-capped| M
    AG --> CC[Variance commentary] --> CLOSE
    RP & A & ML --> DASH[Streamlit executive dashboard]

    PF{{Prefect daily flow}} -.orchestrates.-> RAW & R & CTRL & AD & FC & CLOSE
```

Daily flow (`pipelines/daily_flow.py`): **generate → ingest → dbt run → dbt test → controls → reconciliation → anomalies → forecasts → reports**. Every step is idempotent, so re-running a day changes nothing. Every run and every check is written to `audit.*`.

## Job requirements and where each is implemented

| Requirement | Implementation |
|---|---|
| 1. A data lake unifying ERP/accounting, product and operational systems | 4 source systems → parquet landing zone → DuckDB `raw` → dbt `staging`/`intermediate`/`marts` (`generators/`, `pipelines/ingest.py`, `dbt_project/`) |
| 2. Daily data sync pipelines and integrations | Incremental generator (`generators/run_daily.py`), fingerprinted idempotent ingest, and a Prefect daily flow (`pipelines/daily_flow.py`) |
| 3. Data validation, governance and audit controls | 69 dbt tests (JE balance, balance sheet balances, cash flow ties out, income statement ties to GL); 15 Python controls; `audit.run_log`, `audit.check_results`, `audit.check_failures` (`controls/`) |
| 4. Automated accounting workflows, reconciliations and month-end close | 4-pass bank ↔ GL matching, settlements ↔ bank ↔ GL, AP subledger ↔ GL, an exceptions report, proposed close adjustments and an Excel close package (`controls/reconciliation.py`, `reporting/month_end_close.py`) |
| 5. Automated financial reporting | GAAP-style `rpt_income_statement`, `rpt_balance_sheet` and indirect-method `rpt_cash_flow`, with ASC 606 revenue at settlement finalization |
| 6. Executive dashboards and a KPI framework | `rpt_kpis` (19 KPIs by tort) and a Streamlit app with 7 tabs (`dashboard/app.py`) |
| 7. Predictive models for revenue, cash flow, case performance and capital allocation | 13-week cash forecast, P(settle) / time-to-settle / expected value per case, and a capital-allocation optimizer (`ml/`) |
| 8. AI-driven anomaly detection | Rules learned from history plus an Isolation Forest, scored against the ground truth (`ml/anomaly_detection.py`) |
| 9. AI agents for finance insight | A Claude tool-calling agent (`run_sql`, `get_kpi`, `explain_variance`) and automated close commentary (`agent/`) |

## Quickstart (3 commands)

Requires Python 3.11+. If only an older Python is installed, use `uv venv --python 3.11 .venv && uv pip install -r requirements.txt` for step 1.

```bash
python3.11 -m venv .venv && .venv/bin/pip install -r requirements.txt   # 1. install
.venv/bin/python -m generators.run_daily --backfill && .venv/bin/python -m pipelines.daily_flow   # 2. two years of history, then one daily run
.venv/bin/streamlit run dashboard/app.py                                  # 3. dashboard at http://localhost:8501
```

Each further `python -m pipelines.daily_flow` lands and processes the next day. Add `--no-prefect` to run the steps without the Prefect server.

**Hosted demo (Streamlit Community Cloud).** A fresh clone has no `data/`, so the dashboard falls back to `demo/warehouse.duckdb`. This committed 18 MB snapshot holds the marts, audit, reconciliation, anomaly and forecast tables. Deploy with main file `dashboard/app.py` and Python 3.11. Streamlit installs `dashboard/requirements.txt`, and no secrets are needed. After a pipeline run, `python -m dashboard.build_demo_warehouse` refreshes the snapshot.

Other entry points:

```bash
.venv/bin/python -m pytest                                   # 120 tests
.venv/bin/python -m ml.anomaly_detection                     # precision / recall / F1 per anomaly type
.venv/bin/python -m agent.finance_agent "Why did net income change last month?"
.venv/bin/python -m agent.finance_agent --sql "SELECT tort_id, count(*) FROM marts.dim_case GROUP BY 1"
.venv/bin/python -m agent.close_commentary --period 2026-10
```

**LLM setup.** Copy `.env.example` to `.env` and set `ANTHROPIC_API_KEY`. `.env` is gitignored. Without a key, the agent routes questions to the same tools by keyword, and the close commentary uses a deterministic template. The pipeline and tests never need the network.

## Results

All numbers below come from the committed code running on the default seed (data through 2026-12-08).

### Data volumes

| Table | Rows |
|---|---:|
| GL lines (`fct_gl`) | 183,164 |
| Journal entries | 82,779 |
| Bank transactions (`fct_cash`) | 48,459 |
| AP invoices | 32,759 |
| Cases (`dim_case`) | 20,936 |
| Injected anomalies (`ground_truth_anomalies`) | 2,585 |

The warehouse has 48 tables and views across `raw`, `staging`, `intermediate` and `marts`. `dbt build` reports 67 tests passing and 2 warn-level tests, which intentionally count the injected duplicates and missing case IDs.

### Controls: share of injected dirty data caught (Phase 3)

| Anomaly type | Injected | Caught by any control | Primary check (precision) |
|---|---:|---:|---|
| Late-arriving records | 1,502 | **100%** | `late_arriving_records` (100%) |
| Missing case ID on case costs | 409 | **100%** | `required_case_id_on_case_costs` (100%) |
| Mis-coded account | 351 | **100%** | `account_coding_matches_vendor` (100%) |
| Duplicate vendor payment | 150 | **100%** | `duplicate_vendor_payment`, AP ↔ GL recon (100%) |
| Bank deposit with no matching settlement | 147 | **100%** | `recon_bank_to_gl` (96.1%) |
| Unusual journal entry | 13 | **100%** | `manual_je_policy` (86.7%) |

The bank reconciliation auto-matches 48,393 of 48,459 bank transactions. Of the rest, 39 are timing items expected to clear, and the others go to the exceptions report.

### Anomaly detection against the ground truth (Phase 7)

Statistics and the forest were fit on data before 2026-01-01 and evaluated on 2026-01-01 to 2026-11-26. "Combined" means learned rules plus the Isolation Forest.

| Anomaly type | Precision | Recall | F1 | Actual |
|---|---:|---:|---:|---:|
| Duplicate vendor payment | 100.0% | 100.0% | 1.000 | 56 |
| Missing case ID | 100.0% | 100.0% | 1.000 | 146 |
| Mis-coded account | 100.0% | 100.0% | 1.000 | 124 |
| Late-arriving record | 100.0% | 100.0% | 1.000 | 592 |
| Unmatched bank deposit | 100.0% | 94.4% | 0.971 | 71 |
| Unusual journal entry | 7.1% | 100.0% | 0.133 | 3 |
| **Any anomaly (entity level)** | **96.2%** | **99.6%** | **0.979** | 985 |

- **Isolation Forest alone** (no labels): 24.7% precision and 20.3% recall against all injected journal-entry anomalies. The base rate is 1.6%, so that is roughly a 15× lift. It catches all 3 unusual manual entries in the test window, but it also flags 39 legitimate manual entries. That is a review queue of about 4 entries a month, not 4 alarms.
- **Caveat:** the rules are learned from history rather than hard-coded, for example "vendor billed to an account it uses less than 5% of the time" or "invoice already paid". However, they target failure patterns I designed into the generator, so the near-perfect rule scores are an upper bound. The forest numbers are the better guide to performance on unknown anomaly types.

### Forecasting and case models (Phase 6)

Every evaluation uses a time-based split: models are trained only on data before the test window.

| Model | Metric | Result | Baseline |
|---|---|---:|---:|
| 13-week cash forecast (settlement-pipeline driver model, 36 weekly origins in 2026) | MAPE, 13-week net cash flow | **6.6%** | 36.6% (trailing average) |
| | MAPE, 13-week inflows | **2.2%** | 16.5% |
| P(settle within 180 days), gradient boosting | Test AUC | **0.801** | 0.794 (logistic) |
| Time to settle | MAE | **41.7 days** | 44.7 days (median) |

- **AUC gap:** the settlement model's validation AUC is 0.894, but test AUC is 0.801. The model was trained on 2025 snapshots and tested on 2026, after several torts' settlement programs opened, so the gap reflects that distribution shift.
- **Portfolio value:** expected value across 4,904 open cases is **$96.8M**.
- **Capital allocation:** with a deployable budget of $24.7M (the 10th-percentile cash trough plus undrawn facility, minus a $1.5M floor), the optimizer funds **1,011 new cases** for **$9.85M expected NPV**.

### Month-end close: before and after

| | Manual (simulated firm) | Automated |
|---|---|---|
| Close cycle | **6.7 business days** on average (5–8 range, KPI `close_cycle_business_days`) | Preliminary package on **business day 1**; final package on the run after close entries post |
| Package build time | days of analyst work | **under 0.1 s** (11-sheet Excel workbook) |
| Reconciliations | monthly, by hand | daily; exceptions in `audit.recon_exceptions` and CSV |
| Close adjustments | prepared by hand | proposed automatically; **4 of 4** matched the entries actually posted for 2026-10 |
| Variance commentary | written by the controller | drafted by Claude from computed facts, or by a template offline |

## The finance agent

`agent/finance_agent.py` runs a manual tool-use loop on the Anthropic Messages API (model `claude-opus-5-5`):

- The system prompt and tool list stay fixed and the prompt is cached; it carries the `marts` catalog.
- If the model declines, the request falls back server-side.
- A turn limit stops runaway tool loops.
- The tools run locally against the warehouse, which is why this is a self-hosted loop rather than a hosted agent.

Read-only access is enforced in code, not by prompt:

- `run_sql` parses the statement with DuckDB's own parser (`json_serialize_sql`, which parses without binding or touching files).
- It accepts exactly one `SELECT` in which every table is `marts.*`.
- It rejects table functions (`read_parquet`, `read_csv`, …) and functions such as `getenv`.
- It caps results at 200 rows.
- Run standalone, it also opens the warehouse `read_only` with `enable_external_access=false`.

The close commentary computes its facts deterministically: material variances decomposed by tort, vendor and largest entries, plus key KPIs. The LLM only writes the prose and may use no figure it was not given. Commentary is stored in `audit.close_commentary` and attached to the close package's Variance Analysis sheet.

## Screenshots

These screenshots show the Streamlit dashboard (`streamlit run dashboard/app.py`) on the default seed, with data through 2026-12-08 and **October 2026**, the latest closed month, selected. The first screenshot includes the header shared by every tab: month and tort filters plus eight headline KPIs. The others are cropped to the tab content.

The month filter drives the Performance and Torts tabs and the pipeline-by-stage chart. Cash, data quality, reconciliation and anomalies always show the latest daily run, here 2026-12-08.

**Performance:** October 2026 shows fee revenue of $6.9M, up $1.1M on September, a 67.5% net margin and a 5-business-day manual close. Below that are fee revenue by tort, monthly net income, and the income statement against September.

![Performance tab](docs/screenshots/performance.png)

**Torts:** trailing-12-month contribution margin, acquisition cost per signed case, and days from intake to settlement.

![Torts tab](docs/screenshots/torts.png)

**Pipeline:** expected net fees in open cases by stage, how that value has moved over time, and the capital-allocation plan.

![Pipeline tab](docs/screenshots/pipeline.png)

**Cash & funding:** operating cash against the facility balance, cash runway, and the 13-week forecast with a 10th-percentile (p10) downside band.

![Cash & funding tab](docs/screenshots/cash.png)

**Data quality:** the latest run of every control, plus the share of records passing validation each month.

![Data quality tab](docs/screenshots/data_quality.png)

**Reconciliation:** open exceptions by reconciliation and type, timing items, and the exceptions report.

![Reconciliation tab](docs/screenshots/reconciliation.png)

**Anomalies:** flags from the latest anomaly run by type, and the review queue of outliers flagged only by the Isolation Forest.

![Anomalies tab](docs/screenshots/anomalies.png)

## Domain model

- **Six torts:** hernia mesh, talc, hair relaxer, earplugs, AFFF firefighting foam and herbicide. Each has its own intake volume, stage-transition probabilities, settlement size and time to resolution.
- **Case lifecycle:** intake → retained → records → filed → discovery → negotiation → settled, dismissed or dropped. Stages change daily.
- **Revenue (ASC 606):** contingency fees of 33–40% are recognized only when a settlement is final. Settlement funds go through IOLTA trust, then fees and costs are transferred to operating and the remainder disbursed to the client.
- **Case costs:** costs the firm advances are carried as a client cost receivable, recovered from settlements and written off on dismissal. Marketing is expensed as incurred. Referral fees are split with co-counsel.
- **Funding:** a $25M litigation-funding facility at 14%, with monthly interest and repayments from fee income.
- **Chart of accounts:** 32 accounts. Every journal entry balances, enforced at generation and tested in dbt.
- **Dirty data (~1–3%):** duplicate payments, late arrivals, missing case IDs, mis-coded accounts, unmatched deposits and unusual manual entries. Each is recorded in a hidden `ground_truth_anomalies` table.

## Repository layout

```
generators/    synthetic source systems; deterministic replay (backfill == incremental)
pipelines/     ingest.py (idempotent), transform.py (dbt), daily_flow.py (Prefect)
dbt_project/   staging → intermediate → marts/finance + marts/reporting, tests, macros
controls/      validations, reconciliation, audit log, catch-rate evaluation
reporting/     month_end_close.py (Excel close package)
ml/            forecast_cash, settlement_model, capital_allocation, anomaly_detection
agent/         tools (SQL guard), finance_agent, close_commentary, llm
dashboard/     Streamlit app + data access
tests/         120 tests: generators, GL balance, ingest, dbt, controls, recon, pipeline, dashboard, ML, agent
```
