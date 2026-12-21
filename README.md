# MIZAN: Financial Operations Platform

## About (English)

**The problem:** Businesses track cash, settlements, processing fees and transaction risk in separate spreadsheets.

**What I built:** A local app that imports transaction files, records them in a double-entry ledger, matches settlements with fees, flags risky transactions with six clear rules plus an optional anomaly model, and forecasts cash for 90 days.

**Tools:** Python, SQLite, scikit-learn, JavaScript

**Result:** 2,881 demo transactions with a balanced ledger (net zero), a hash-chained audit log and 11 screens. 109 automated tests pass.

**How to run:** See "Quick start" below.

> Built with the help of AI tools. I reviewed the code, ran the tests and checked the numbers myself.

**Portfolio:** https://majidfintech.github.io

---

## Details

### MIZAN — FinTech Intelligence Platform

A local, reproducible payment-intelligence and financial-operations research prototype. Built for a FinTech portfolio, not a licensed payment service or a production fraud engine.

## Quick start (Windows / macOS / Linux)

Python 3.11+ is required. The core uses only Python's standard library. The optional Isolation Forest feature requires scikit-learn.

```powershell
python -m pip install -r requirements-ml.txt
python app.py serve --demo
```

Open `http://127.0.0.1:8765` if the browser does not open automatically. `Ctrl+C` stops the server. On Windows, `START_MIZAN.bat` launches the demo using the Python launcher when available. On systems where `python` is unavailable, use `python3`. To use a separate dataset/database, start `python app.py --db data/custom.sqlite3 serve` without `--demo`.

## What works

- Transaction CSV ingestion: exact minor units (halalas), validation, strict or explicitly partial import, immutable IDs, idempotency, atomic batch rollback.
- SQLite double-entry gross movement journal, balanced legs, integrity checks and local hash-chained audit events.
- Daily/monthly cash movement, gross sales category, finalized payment rates, grouped analysis, recurring-payment heuristics and concentration metrics.
- Prior-only account-specific risk features and six interpretable rules, case state transitions and version checks.
- Optional Isolation Forest with chronological split and held-out anomaly percentiles; independent synthetic-label benchmark.
- Weekly seasonal median versus moving mean forecasting, rolling model selection, later-period backtest, seeded residual bootstrap, 1–90 day cash projections, shocks and simulated negative balance frequency.
- Net settlement plus fee reconciliation, mismatch and age exceptions.
- Hypothetical payment tariff comparison, fee sensitivity and observed matched processor fees.
- Monthly budgets, CSV exports, CLI reports, and 11 browser workspace views.

## Architecture

```text
CSV / fictional generator
        |
   validation (core.py)
        |
   SQLite repository (storage.py) ---- journal / audit / cases
        |
   service.py
        +-- analytics.py  (cash movements, reconciliation, budgets)
        +-- risk.py       (rules, feature engineering, anomaly ranks)
        +-- forecast.py   (rolling evaluation and residual simulation)
        +-- economics.py  (fees and sensitivity)
        |
   server.py / app.py CLI
        |
   HTML + CSS + vanilla JavaScript local dashboard
```

Python source count: **3,041 physical lines**, including 2,082 application lines and 959 test/helper lines, measured before packaging. HTML/CSS/JS and documentation are not included in that count. Count includes normal whitespace and comments; it is not a count of executable statements.

## CSV data contracts

`/samples/transactions.csv` contains fictional records, and `/samples/settlements.csv` contains fictional processor settlements. Both can be uploaded from the dashboard. Example transaction:

```csv
transaction_id,timestamp,account_id,direction,amount,currency,merchant,category,channel,status
T-001,2026-01-01T10:00:00+03:00,SHOP-1,IN,150.25,SAR,Demo Shop,sales,POS,SETTLED
```

- Timezone offset is mandatory; UTC calendar days are used for grouping.
- Amount is positive, two decimal places at most, with direction `IN` or `OUT`; SAR only.
- Status: `SETTLED`, `FAILED`, `PENDING`, `REFUNDED`. Only `SETTLED` affects gross cash movements. `REFUNDED` records are excluded; to record actual reversal cash, supply a distinct settled `OUT` refund transaction. IDs cannot be mutated, including pending-to-settled transitions; normalize upstream records first.
- Channels: `POS`, `ECOM`, `TRANSFER`, `ATM`, `OTHER`. Categories are defined in `mizan/core.py`.
- Imports are limited to 8 MiB and 50,000 transactions in the database; dates 1900–2100, up to ten years per daily report. Strict mode rejects an entire batch if any row fails validation; conflicting IDs always roll back. The browser displays up to 100 rejection details.
- Settlement record: `reference,transaction_id,net_amount,fee,settlement_day`. One record per settled incoming transaction; matching analytics include POS and ECOM only. Split settlements and chargebacks are outside scope.
- The demo uses a fixed date range ending 2026-12-01 and fixed IDs. Reimporting the same demo is safe; use a separate DB for other data.

## CLI examples

```bash
python app.py --db data/demo.sqlite3 demo
python app.py --db data/demo.sqlite3 report overview --account SHOP-JED
python app.py --db data/demo.sqlite3 report forecast --output forecast.json
python app.py --db data/demo.sqlite3 report benchmark
python app.py --db data/demo.sqlite3 report quality
python app.py --db data/custom.sqlite3 import samples/transactions.csv
python app.py --db data/custom.sqlite3 settlements samples/settlements.csv
python app.py --db data/demo.sqlite3 export cashflow cashflow.csv
python app.py samples generated_samples
python -m unittest discover -v
```

Optional browser smoke test (requires Playwright and Chromium):

```bash
python -m pip install playwright
python -m playwright install chromium
python -m tests.browser_smoke
```

The HTTP tests and 109 automated tests passed on Python 3.13.5 with scikit-learn 1.8.0. JavaScript syntax check passed. Browser smoke test could not complete in the authoring environment because Chromium blocked the local address (`ERR_BLOCKED_BY_ADMINISTRATOR`); visual layout and UI workflows are therefore not independently verified end-to-end. The smoke script is included for local execution.

## Financial definitions and limitations

- The ledger reflects *gross transaction movement*, not a full general ledger or an authoritative balance. Processor fees and net settlements are reconciled separately and are not posted automatically. Net movement is not profit. Forecast cash requires an accurate opening cash assumption and a complete movement dataset. No currency conversion.
- Settlement rate = settled count / (settled + failed + refunded). Pending records excluded. Refund status semantics are illustrative, not a banking message standard.
- Rule score is a research heuristic, not a fraud probability; flags do not block transactions. A high amount threshold is fictional and is not a SAMA requirement. ML percentile is relative anomaly rank, not probability of fraud. Synthetic evaluation is not proof of production performance; labels are injected pattern labels. The test split is chronological, and the percentile reference uses training scores.
- Daily gaps inside the observed period are treated as zero observed movement, not proof that all activity was captured. Forecast assumes historical residuals remain representative; percentile intervals are not calibrated. Negative-path share is conditional on assumptions and is not a default probability. No live financial advice.
- The comparison tariffs (default 120 vs 95 bps) are hypothetical. Fees, tax, reserves, settlement lags, and monthly billing conventions may differ by provider.
- Audit hash chain is not externally anchored. The database is not encrypted at rest. This is a local single-user prototype, not suitable for public deployment or live personal financial data without further security, access control, consent, key management, retention, independent testing and regulatory review.
- SAMA's Open Banking Framework inspired the domain selection; this software does not implement its APIs or claim regulatory compliance or certification. No payment initiation, bank login, or credentials.

## Research references

- SAMA Open Banking: https://openbanking.sama.gov.sa/index-en.html
- SAMA Payment Initiation Service framework release: https://sama.gov.sa/en-US/MediaCenter/News/Pages/news-1036.aspx
- FinRegLab cash-flow data and machine learning research: https://finreglab.org/research/advancing-the-credit-ecosystem-machine-learning-cash-flow-data-in-consumer-underwriting/
- scikit-learn Isolation Forest API: https://scikit-learn.org/stable/modules/generated/sklearn.ensemble.IsolationForest.html
- OWASP API Security Top 10 (2023): https://api-security.owasp.org/editions/2023/en/0x11-t10/

## GitHub publishing

Create a new repository, copy the extracted files, then commit. `.gitignore` excludes local DBs, environment files, caches, and private exports. Review any changes before committing. The included GitHub Actions workflow tests the app with the optional ML dependency. It has not been run remotely. No repository is created automatically.

```bash
git init
git add .
git commit -m "Initial MIZAN FinTech research platform"
```

Suggested repository description: Local payment analytics, settlement reconciliation, explainable transaction risk and cashflow forecasting in Python.
