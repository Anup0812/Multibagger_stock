# Multibagger Terminal — refactor changelog

Two things happened in this cut:

1. **Scenario 2 renamed `fii_dii` → `superstar` and broadened.**
2. **Four latent bugs fixed** (three from the earlier code review, plus one
   I found while tracing the `/scenario/...` route).

No database migration is required — the orchestrator already does
`DELETE FROM signals WHERE snapshot_month = ?` on each refresh, so
any lingering `scenario='fii_dii'` rows get swept on the next `↻ Files` run.

---

## 1. The `superstar` scenario

**What it does now.** Watches the Superstars shareholding feed for buys
and sells by anyone Trendlyne labels as smart money:

| Family     | Accepted `client_category` values                               |
|------------|-----------------------------------------------------------------|
| Foreign    | `FII`, `FPI`, `Foreign`, `Foreign Portfolio Investor`           |
| Domestic   | `DII`, `Institutional`, `Insurance`, `Bank`                     |
| Mutual fnd | `MF`, `Mutual Fund`, `Mutual Funds`                             |
| Big shark  | `HNI`, `Individual`, `Public`                                   |
| Promoter   | `Promoter`, `Promoters`, `Promoter Group`, `Promoter & Director`|

Match is case-insensitive and trimmed, so `"FII "` and `"fii"` both land.
The allowlist lives in `signals.py` as `SUPERSTAR_CATEGORIES` — add a
variant there if a new one shows up in the feed.

**Scoring.** Same formula shape as before:

```
score = 30 + buy_count × 10 + total_buy_delta_% × 25
         − (sell_count × 14 + total_sell_delta_% × 25)    # if any sells
         + recency bonus/penalty (−20 … +15)
         + multi-quarter FII/MF trend overlay
```

**Disqualification.** Unchanged — if `total_sell_delta ≥ 50% of total_buy_delta`
(floor 0.10pp), the signal drops to 0.

**Reasons shown to the user** now bucket by investor type, e.g.:

> • 3 FII accumulation(s), +0.412pp total
> • 2 DII accumulation(s), +0.180pp total
> • 1 Promoter accumulation(s), +2.100pp total
> • Names: Jhunjhunwala, SBI Mutual Fund, Kacholia ...

**Backwards compatibility.** `signal_fii_dii = signal_superstar` is kept
as a module-level alias so external scripts or a REPL session don't
break. Remove once confirmed nothing downstream calls the old name.

---

## 2. Bugs fixed

### BUG 1 — recency anchored to wall-clock, not snapshot
`_deal_recency_factor` already accepted `reference_date`, but neither
caller passed it — so every recency calculation used `dt.date.today()`.
This made historical replay wrong: a buy that was fresh at signal
time looked stale on replay.

**Fix:** new helper `_snap_month_to_date(snap_month)` converts the
stored `YYYY-MM` to a month-end date; both `signal_promoter_buying`
and `signal_superstar` now pass this as `reference_date`.

### BUG 2 — quiet_accumulation used `dt.date.today()` directly
Same class of bug. The "recent deal filing" sub-score in
`signal_quiet_accumulation` computed `days_ago = (today() − last)`,
breaking backtest consistency.

**Fix:** uses `_snap_month_to_date(snap_month)`, falls back to
`today()` only if snap_month is unparseable.

### BUG 3 — `_fund_series` ISIN-lookup fix never reached quality/fraud
`signals._fund_series` was updated to prefer ISIN lookup (name
mismatch between Trendlyne and Screener was causing silent `no_data`
responses), but `quality.py` and `fraud.py` still called it with
only `stock_name`. Every quality check and fraud check therefore
returned `no_data` for stocks where the spelling differed.

**Fix:**
- All ~40 `_fund_series(cur, stock_name, …)` call sites in
  `quality.py` and `fraud.py` now pass `isin=isin`
- Every `check_*(cur, stock_name)` signature now accepts
  `isin=None` and threads it through
- `evaluate_quality(…)` and `evaluate_fraud(…)` accept `isin=None`
- `app.py` call sites pass `isin=isin`

### BUG 4 — `/scenario/<name>` route was broken
`@app.route("/scenario/<n>")` with `def scenario(name):` — Flask
would raise `TypeError: scenario() got an unexpected keyword
argument 'n'` on every scenario page request. Independent of the
refactor, but found while tracing this work.

**Fix:** URL placeholder changed to `<name>` so it matches the
function argument.

### Minor: f-string SQL in the staging swap
`cur.executescript(f"DELETE FROM signals WHERE snapshot_month = '{snap_month}'; …")`
replaced with three parameterised statements. `snap_month` is
trusted (comes from `SELECT MAX`), so this wasn't exploitable —
but it's a bad habit that would bite if the source ever changed.

---

## 3. Files touched

| File              | Change                                                      |
|-------------------|-------------------------------------------------------------|
| `signals.py`      | Superstar rename + expansion, BUG 1, BUG 2, SQL fix         |
| `quality.py`      | BUG 3 — isin threaded through                               |
| `fraud.py`        | BUG 3 — isin threaded through                               |
| `app.py`          | Scenario label/tagline, BUG 4 (route), isin to evaluators   |
| `base.html`       | Nav link updated                                            |
| `about.html`      | Playbook section headers updated                            |

No changes to: `db.py`, `ingest.py`, `fundamental.py`, `market_check.py`,
`matching.py`, `dashboard.html`, `scenario.html`, `stock.html`,
`upload.html`, `404.html`.

---

## 4. Verification

All changed Python files pass `ast.parse` cleanly:

```bash
for f in signals.py quality.py fraud.py app.py; do
    python3 -c "import ast; ast.parse(open('$f').read())" && echo "$f OK"
done
```

Integration test suggested once deployed:

1. Drop the two Trendlyne sample files into `/data` and hit `↻ Files`.
2. Visit `/scenario/superstar` — should render (was 500 before BUG 4 fix).
3. Visit `/scenario/promoter_buying` — same.
4. Pick any stock with a `Screener xlsx` and an ISIN whose Trendlyne
   name differs slightly from the Screener name. Before: the quality
   sidebar showed "Not enough data" on every check. After: it shows
   the real scores.
5. Logs on refresh should say
   `Scenario eligibility: promoter=N, superstar=M, fresh_qtr=K, …`

## 5. Things intentionally not changed

- The 30% promoter-buying disqualification threshold (tighter than
  your original 50% spec) — the code comment says *"User wants
  stricter"*. Flag if that was not you.
- The graded scoring on "strict" rules (95 for 8/8, 70 for 7/8 etc.)
  rather than pure pass/fail. Also a deliberate product decision.
- `quantity` vs `traded_pct` schema double-meaning for promoter
  vs superstar deals — would be worth cleaning up in a later cut
  but requires a DB migration, out of scope for this change.


---

## 6. Production-readiness addenda (added after directory audit)

After the initial refactor, I walked the `/data/...` pipeline end to end to
verify nothing downstream was affected. Two things got tightened:

### Addendum A — legacy `fii_dii` rows in older snapshots
The orchestrator's existing `DELETE FROM signals WHERE snapshot_month = ?`
only clears the *current* snapshot. Older snapshots' legacy `fii_dii`
rows would remain in the DB as dead data. Added a one-line idempotent
sweep at the top of `compute_all_signals`:

```python
cur.execute("DELETE FROM signals WHERE scenario = 'fii_dii'")
```

Costs effectively nothing after the first refresh (empty DELETE).

### Addendum B — defensive scenario-label lookup on stock page
`stock.html:36` used `{{ scenario_labels[sig.scenario] }}` (dict
subscript). If a legacy `fii_dii` row survived in the DB *and* a user
hit the stock page *before* running the first refresh, Jinja would
raise `KeyError`. Replaced with `scenario_labels.get(sig.scenario,
sig.scenario)` — falls back to the raw key instead of 500-ing.

### Audit of all `/data/...` file routing

All expected paths still classify correctly:

| Path                                                    | Parser kind     |
|---------------------------------------------------------|-----------------|
| `/data/block_deal/IND-…-DailyDeals-Trendlyne.xlsx`      | `daily_deals`   |
| `/data/block_deal/…-Daily-IND-Superstars-Trendlyne.xlsx`| `superstars`    |
| `/data/fundamental/<stock>.xlsx`                        | `fundamental`   |
| `/data/qtr_result/<file>.xlsx`                          | `qtr_results`   |
| `/data/stock_data/YYYY_MM/financial-dashboard.xlsx`     | `financial`     |
| `/data/stock_data/YYYY_MM/shareholding.xlsx`            | `shareholding`  |
| `/data/stock_data/YYYY_MM/price-volume.xlsx`            | `financial`     |
| `/data/stock_data/YYYY_MM/forecast.xlsx`                | `forecast`      |
| `/data/stock_data/YYYY_MM/ceo-salary.xlsx`              | `ceo_salary`    |
| `/data/stock_data/YYYY_MM/director-salary.xlsx`         | `director_salary`|

`ingest.py`, `db.py`, `matching.py`, `fundamental.py`, and
`market_check.py` are completely untouched by this refactor, so the
ingest pipeline continues to work exactly as before. Only the signal-
computation layer and the presentation layer changed.


---

## 7. Post-deploy findings (from live refresh logs)

First successful end-to-end run exposed two more bugs — one latent
pre-existing, one due to unexpected Trendlyne action strings.

### BUG 5 (Critical, pre-existing) — signals / signals_staging schema mismatch
**Symptom:** `sqlite3.OperationalError: table signals has 9 columns but
8 values were supplied` on `INSERT INTO signals SELECT * FROM signals_staging`.

**Root cause:** The `signals` table has `signal_id INTEGER PRIMARY KEY
AUTOINCREMENT` as its first column (9 columns total). `signals_staging`
in `signals.py` has only 8 columns (no signal_id). `SELECT *` produces
8 values, SQLite rejects the shape mismatch.

This bug existed in the original code too — it was hidden because the
original used `cur.executescript(...)` which swallows some errors
silently. My refactor replaced `executescript` with `cur.execute` (to
fix the f-string SQL injection), which surfaced the error. The old
code was never actually inserting — every refresh silently failed at
this step.

**Fix:** enumerate columns explicitly so the AUTOINCREMENT PK works:

```python
INSERT INTO signals
    (snapshot_month, isin, scenario, score, confidence,
     reasons, risk_score, risk_reasons)
    SELECT snapshot_month, isin, scenario, score, confidence,
           reasons, risk_score, risk_reasons
    FROM signals_staging
```

Verified with a smoke test against both schemas: old shape fails with
your exact error, new shape succeeds and signal_id auto-increments.

### BUG 6 — missing action strings in real Trendlyne output
Log showed these warnings on your real data:

| Action string              | Count | Correct classification |
|----------------------------|-------|------------------------|
| `Sale`                     | 14    | **SELL** (was ignored) |
| `Pledge Invoke`            | 1     | **SELL** (forced sale) |
| `Others`                   | 6     | IGNORE (catch-all)     |
| `Non disposal undertaking` | 1     | IGNORE (encumbrance)   |

The first two are the material bugs — `'Sale'` rows were being
silently dropped when they should have been penalising superstar
scores. `'Pledge Invoke'` is semantically identical to
`'Pledge Invocation'` (already in SELL_ACTIONS) — just Trendlyne's
shorter label.

**Fix:** extended both sets in `signals.py`:

```python
SELL_ACTIONS = {..., "sale", "pledge invoke"}
IGNORE_ACTIONS = {..., "others", "other",
                       "non disposal undertaking", "ndu"}
```

The classifier already lowercases + trims, so variants like `"SALE"`
or `"sale "` both land correctly.
