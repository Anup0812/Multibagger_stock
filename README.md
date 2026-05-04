# Multibagger Terminal

A local Flask tool that screens the Indian equity universe for three classic multibagger patterns,
cross-references them against fresh deal disclosures and governance signals, and lets you confirm
each candidate with a per-stock fundamental file from Screener.in.

The three scenarios:

1. **Promoter Accumulation** — promoters quietly buying their own stock (cleanest signal, direct from data).
2. **Loss → Profit Turnaround** — companies just back in the black after a long stretch of losses.
3. **Flat → Doubling Breakout** — boring, flat-profit companies whose latest quarter doubled or more on both top and bottom line.

Scenarios 2 and 3 are flagged at the universe level by heuristic and labelled **"unconfirmed — upload fundamental"**.
Drop the per-stock Screener xlsx into `data/fundamental/` (or use the upload page) to flip the badge to **"confirmed"**
once the 12-quarter pattern is verified against actual history.

---

## Setup

```bash
# 1. Install dependencies (Python 3.10+ recommended)
pip install -r requirements.txt

# 2. First-time ingest — populates the SQLite DB from /data
python ingest.py --reset

# 3. Run the app
python app.py
# Open http://localhost:5000
```

That's it. Hit **↻ Refresh** in the top nav any time you drop new files into `/data` —
unchanged files are skipped (sha256-tracked), new and modified files are re-ingested,
and signals are recomputed automatically.

---

## Data folder layout

```
data/
├── stock_data/
│   └── 2026_04/                            ← one folder per month (YYYY_MM)
│       ├── financial_price-volume_valution-ratio.xlsx
│       ├── shareholding_technical.xlsx
│       ├── forcast.xlsx
│       ├── CEO_salary.csv
│       └── Directors_salary.csv
├── block_deal/                             ← daily Trendlyne deal exports
│   ├── IND-YYYYMMDD-DailyDeals-Trendlyne.xlsx
│   └── YYYYMMDD-Daily-IND-Superstars-Trendlyne.xlsx
├── qtr_result/                             ← Trendlyne quarterly result dashboard exports
│   └── Stock_results_dashboard_*.xlsx
└── fundamental/                            ← per-stock Screener.in xlsx files
    ├── Force_Motors.xlsx
    ├── Tata_Steel.xlsx
    └── ...
```

Filenames in `fundamental/` should be the stock name with underscores —
the matcher strips suffixes like `Ltd.` and is case-insensitive,
so `Force_Motors.xlsx`, `Tata_Steel.xlsx`, `One97_Communications.xlsx` all work.

---

## Monthly workflow

1. At the start of the month, create a new folder `data/stock_data/YYYY_MM/` and
   drop the four Trendlyne universe exports + two salary CSVs into it.
2. Throughout the month, drop daily deal files into `data/block_deal/` and
   the latest quarterly result dashboard into `data/qtr_result/`.
3. When you want to dig deeper into a specific stock, download its Screener.in xlsx
   (Excel export from `screener.in/company/<TICKER>`) and drop it into `data/fundamental/`
   — or use the **Upload** page in the app.
4. Hit **↻ Refresh** and the app re-ingests only what changed.

---

## How the three signals work

### Scenario 1 — Promoter Accumulation
Direct from the universe `shareholding_technical.xlsx` columns:

* `Promoter holding change QoQ %` — primary trigger
* `Promoter holding change 4Qtr %` and `8Qtr %` — sustained accumulation bonus
* Pledge stable or decreasing → score boost; pledge rising → score penalty
* Cross-checked against any matching SAST / insider acquisition rows in the daily deals files

This is labelled **"direct data"** because the signal is computed from observed shareholding deltas, not heuristic.

### Scenario 2 — Loss → Profit Turnaround
**Only runs on stocks in `data/qtr_result/`** — i.e. companies that posted a fresh quarterly result
in the current window. Old results (e.g. previous quarter's) are already priced in, so there's no
point re-screening them.

Universe-level heuristic: latest quarter NP positive, annual NP still negative or near zero,
operating margin 4 quarters ago was negative.

When the per-stock fundamental file exists, the tool reads the 12-quarter `Net Profit` history and
verifies that **most prior quarters were actually losses** before flipping the badge to **"confirmed"**.
If verification fails (e.g. the company was never loss-making), the badge becomes **"fundamentals
checked — pattern weak"** with a note explaining why — the model does **not** falsely confirm a
pattern that doesn't fit.

### Scenario 3 — Flat → Doubling Breakout
**Also runs only on stocks in `data/qtr_result/`** — fresh results only.

Universe-level heuristic: revenue YoY ≥ 90%, NP YoY ≥ 90%, operating margin expanding.
Discounts cases where annual NP is still negative (those belong in scenario 2).

When the per-stock fundamental file exists, the tool checks that the prior 8+ quarters of NP
were **stable** (low spread around the mean) AND the latest quarter is **at least 1.7× the prior average**.
If prior quarters weren't actually flat, the badge becomes **"pattern weak"** with an explanation.

---

## Confidence badges

| State | Meaning |
|---|---|
| `✓ confirmed` | Fundamental file uploaded, 12-qtr pattern verified |
| `partial fundamental match` | Fundamental uploaded, pattern partially holds |
| `fundamentals checked — pattern weak` | Fundamental uploaded, pattern does NOT hold |
| `direct data` | Signal computed from observed data (no heuristic) — used for promoter buying |
| `unconfirmed — upload fundamental` | Heuristic fired, no fundamental file yet |

---

## Market reaction (Yahoo Finance)

Every signal stock can be classified by how much the market has **already reacted** to the
opportunity. A signal with `exhausted` reaction means the easy money is gone — the multibagger
run has already happened. Click the **↻ Market** button in the top nav to fetch Yahoo Finance
price history for all signal stocks (takes ~30s). Cached for 6 hours per stock.

| State | Meaning | Thresholds |
|---|---|---|
| `fresh` | Market hasn't reacted | 1M &lt; 15% AND 3M &lt; 20% |
| `running` | Some movement, but still early | 1M ≥ 15% OR 3M ≥ 20% |
| `extended` | Mostly priced in | 3M ≥ 40% OR within 5% of 52w high |
| `exhausted` | Move likely over | 3M ≥ 100% OR 1Y ≥ 300% |

If the stock price surged ≥ 20% **since its last quarterly result was posted**, the classification
is automatically downgraded one level — the market is already reacting to that specific catalyst.

**Use this for sizing, not for exclusion**: a signal that's "fresh" suggests the opportunity is
intact and you have time. An "exhausted" signal suggests you missed it and should pass rather than
chase. "Running" and "extended" are judgment calls depending on how strong the underlying
fundamental story is.

---

---

## Risk scoring (per signal)

Every signal carries a 0–100 risk score derived from:

* Promoter pledge level and direction
* Piotroski F-score
* Cash from operations vs reported net profit (earnings-quality check)
* Top executive remuneration as % of net profit
* Day volume vs monthly average (unusual activity flag)
* Micro-caps (< ₹500 Cr) up > 300% in 1 year (pump risk)

Risk and conviction are independent — a signal can score 95 conviction with 5 risk (clean) or
95 conviction with 60 risk (interesting but watch the red flags).

---

## Project layout

```
multibagger/
├── app.py               ← Flask routes
├── db.py                ← SQLite schema + helpers
├── ingest.py            ← File ingestion orchestrator + per-format parsers
├── fundamental.py       ← Screener.in xlsx Data Sheet parser
├── signals.py           ← Three scenario detectors + risk scoring
├── matching.py          ← Stock name normalisation + ISIN lookup
├── templates/           ← Jinja2 templates
├── static/style.css     ← Single stylesheet
└── data/                ← Drop your files here
```

---

## What this tool does NOT do

* Detect equity dilution, auditor qualifications, or related-party transactions (not in the data)
* Track price action intraday (one snapshot per month)
* Provide investment advice — every signal is a starting point for your own due diligence
* Replace reading the annual report

---

## Database

All ingested data lives in `multibagger.db` (SQLite, WAL mode). Safe to delete and rebuild any time
with `python ingest.py --reset`. The `file_registry` table tracks sha256 of every ingested file so
the refresh button only reprocesses what's actually changed.

---

**Not investment advice.**
