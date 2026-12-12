# Settle

**AI-powered finance automation for a mass-tort law firm: daily books, reconciliations, forecasts and anomaly alerts, with no spreadsheets.**

**Live demo:** [settle-org.streamlit.app](https://settle-org.streamlit.app)

![Settle executive dashboard, Performance tab](docs/screenshots/performance.png)

## What it does

- **Brings scattered data together.** Case files, the accounting ledger, the bank and the firm's credit line feed one database that refreshes every day.
- **Checks the books automatically.** Every bank transaction is matched against the ledger, and errors such as duplicate payments or miscoded expenses are flagged the same day.
- **Closes the month on day one.** The monthly financial statements and close package build themselves, without days of manual analyst work.
- **Predicts what comes next.** Models forecast 13 weeks of cash, estimate which cases will settle and when, and recommend where to invest the next marketing dollar.
- **Answers questions in plain English.** An AI assistant built on Claude answers finance questions from the data and drafts the monthly variance commentary.

## Results

| What | Result |
|---|---|
| Bank transactions matched automatically | **99.9%** |
| Month-end close | **6.7 days → day 1** |
| 13-week cash forecast error (MAPE) | **6.6%** vs 36.6% baseline |
| Case settlement prediction | **0.80 AUC** |
| Anomaly detection | **96% precision, 99.6% recall** |

## Tech stack

Python · DuckDB · dbt · Prefect · scikit-learn · Streamlit + Plotly · Claude (Anthropic API) · pytest

## Architecture

```mermaid
flowchart LR
    SRC[Source systems<br/>cases · ledger · bank · funding] --> PIPE[Daily pipeline<br/>Prefect]
    PIPE --> WH[(Warehouse<br/>DuckDB + dbt)]
    WH --> CTRL[Controls &<br/>reconciliation]
    WH --> ML[Forecasts &<br/>anomaly detection]
    WH --> AI[Claude finance<br/>assistant]
    CTRL & ML & AI --> OUT[Dashboard &<br/>close package]
```

## Run it locally

Requires Python 3.11+.

```bash
python3.11 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m generators.run_daily --backfill && .venv/bin/python -m pipelines.daily_flow
.venv/bin/streamlit run dashboard/app.py
```

## Screenshots

| Cash & funding | Tort economics | Anomalies |
|---|---|---|
| ![Cash and funding tab](docs/screenshots/cash.png) | ![Torts tab](docs/screenshots/torts.png) | ![Anomalies tab](docs/screenshots/anomalies.png) |

All data is synthetic: a simulated firm with six mass torts over two years, with errors injected on purpose to test the controls.

**Full details** (architecture, metrics per anomaly type, dbt models, controls and design decisions): [docs/DETAILS.md](docs/DETAILS.md)
