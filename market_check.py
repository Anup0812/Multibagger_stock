"""Market reaction check via Yahoo Finance.

For each signal stock, fetches daily price history from Yahoo Finance and classifies
the market's reaction into one of four buckets:

    fresh      — market hasn't moved; opportunity intact
    running    — some movement; partial reaction
    extended   — significant run-up or near 52w high; mostly priced in
    exhausted  — already multi-bagged; likely too late

Indian stocks on Yahoo use .NS (NSE) or .BO (BSE) suffix. Yahoo indexes:
  - NSE stocks: always by ticker symbol (RELIANCE.NS, TATAMOTORS.NS)
  - BSE stocks: usually by numeric scrip code (500325.BO); occasionally
                only by ticker symbol (PURPLEFIN.BO for Purple Finance,
                YURANUS.BO for Yuranus Infrastructure). Trendlyne's
                bse_code field holds only the numeric form, so a single
                deterministic ticker rule can't cover both cases.

Resolution strategy (see _yahoo_ticker_candidates below): generate a
small ordered list of candidate tickers per stock (max 4), batch-
download all unique candidates, and for each stock pick the first
candidate that returned valid price data. The winning ticker is
persisted in `market_checks.ticker_used` for audit.

For stocks Yahoo only has under a symbol (not the numeric BSE code),
add a manual override to `data/ticker_overrides.json`:

    {
      "INE0QN001015": "PURPLEFIN.BO",
      "INE476E01012": "YURANUS.BO"
    }

Overrides take priority over every automatic candidate. Unresolved
stocks are listed in the refresh log — use that output to populate
the overrides file.

An earlier version derived candidate symbols from the company name
(e.g. "Baid Finserv" → BAID, BAIDFIN, BAIDFINS, BAIDFINSE, BAIDFINSER).
That generated 8-10 junk candidates per stock across both exchanges,
which blew through Yahoo's rate limit almost immediately and produced
occasional false matches on Yahoo's fuzzy search. Name-derivation was
removed; manual overrides are now the only escape hatch for edge cases.

This is a separate step from signal computation because (a) yahoo may
be slow or temporarily unreachable, (b) market data changes far more
often than file data, and (c) we cache per-ISIN with a 6-hour TTL to
avoid hammering yahoo.

Usage:
    python market_check.py              # refresh all stocks with signals
    python market_check.py --force       # ignore cache
    python market_check.py --isin INE451A01017   # single stock

Or call refresh_market_checks() from Flask.
"""
from __future__ import annotations
import json
import os
import time
import logging
import datetime as dt
from typing import Optional

from db import get_conn

log = logging.getLogger("market_check")
logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")


# ─── ticker resolution ────────────────────────────────────────────────────

OVERRIDE_FILE = os.path.join(os.path.dirname(__file__), "data", "ticker_overrides.json")


def _load_ticker_overrides() -> dict:
    """Load optional ISIN->ticker map from data/ticker_overrides.json.

    Missing or malformed file = empty dict. Values must be non-empty
    strings; anything else is discarded.
    """
    try:
        with open(OVERRIDE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v.strip() for k, v in data.items()
            if isinstance(v, str) and v.strip()}


def _clean_code(code: str | None) -> str:
    """Strip pandas-induced trailing '.0' from numeric-looking exchange codes.

    Protects against already-ingested rows where BSE scrip codes came
    through Excel as float (500008.0 instead of 500008), which would
    otherwise produce '500008.0.BO' — a ticker Yahoo rejects. Non-
    numeric codes (e.g. NSE symbols like 'RELIANCE') pass through
    untouched.
    """
    if not code:
        return ""
    c = str(code).strip()
    if c.endswith(".0") and c[:-2].isdigit():
        return c[:-2]
    return c


def _yahoo_ticker_candidates(
    nse_code: str | None,
    bse_code: str | None,
    stock_name: str | None = None,
    override: str | None = None,
) -> list[str]:
    """Ordered Yahoo Finance ticker candidates. First one with data wins.

    Priority (NSE wins, if present — BSE is NOT tried when NSE exists,
    to minimise load on Yahoo Finance):
      1. Manual override from ticker_overrides.json (sole escape hatch)
      2. <NSE_CODE>.NS — authoritative; if NSE code exists, this is the
                         only automatic candidate tried
      3. <BSE_CODE>.BO — tried only when no NSE code is available
      4. <BSE_CODE>.NS — fallback if bse_code looks like a symbol
                         (non-numeric); tried only when no NSE code

    Typical per-stock candidate count: 1 when override or NSE is present;
    1-2 when only BSE is present. Much smaller than the previous
    2-10 which was triggering Yahoo rate limits.

    stock_name is unused but kept in the signature so callers don't
    need changes.
    """
    out: list[str] = []
    seen: set[str] = set()

    def add(t: Optional[str]):
        if not t:
            return
        t = t.strip()
        if t and t not in seen:
            out.append(t)
            seen.add(t)

    # 1. Manual override always wins
    add(override)

    ncode = _clean_code(nse_code)
    bcode = _clean_code(bse_code)

    # 2. If NSE is known, that's the only automatic candidate we try.
    #    Dual-listed stocks answer on .NS reliably; adding .BO for them
    #    just doubles the Yahoo call count for zero added coverage.
    if ncode:
        add(f"{ncode}.NS")
        return out

    # 3. No NSE code → fall back to BSE. Numeric scrip code first (this
    #    is what Trendlyne gives us), then symbol form as a secondary try.
    if bcode:
        add(f"{bcode}.BO")
        if not bcode.isdigit():
            add(f"{bcode}.NS")

    return out


# ─── missing-stock log ────────────────────────────────────────────────────

MISSING_LOG_FILE = os.path.join(os.path.dirname(__file__), "missing_stock.log")


def _log_missing_stocks(unresolved: list[tuple[str, str, list[str]]]) -> None:
    """Append unresolved ISIN -> stock name mappings to missing_stock.log.

    Keeps a persistent, human-readable record of every stock Yahoo
    couldn't find. Used to bootstrap ticker_overrides.json — a quick
    `tail -n 50 missing_stock.log` shows the candidates we already
    tried so you can pick the right symbol to override.

    Append-only by design (no de-duplication across runs) so the file
    doubles as a historical audit of coverage regressions.
    """
    if not unresolved:
        return
    try:
        stamp = dt.datetime.now().isoformat(timespec="seconds")
        with open(MISSING_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"\n# Refresh at {stamp} — {len(unresolved)} unresolved\n")
            for name, isin, cands in unresolved:
                f.write(f"{isin}\t{name}\ttried: {', '.join(cands)}\n")
    except OSError as e:
        log.warning("Could not write missing_stock.log: %s", e)


# ─── single-stock refresh (for stock detail page button) ──────────────────

def refresh_single_stock(isin: str) -> dict:
    """Force-refresh market data for one ISIN, with retry-on-rate-limit.

    This was originally a wrapper around refresh_market_checks([isin]),
    but that routed through the bulk-download path — which silently
    buckets rate-limit failures as "ticker not found" because it only
    checks whether the frame has valid data, not WHY the frame is empty.
    That's fine in bulk (a mix of real misses and transient errors
    both land in the unresolved list), but for a user-clicked per-stock
    refresh it's misleading: the user sees "no matching Yahoo ticker"
    for Vinati Organics, spends 20 minutes checking ticker_overrides,
    then discovers the ticker was fine all along and Yahoo just 429'd.

    This implementation:
      1. Resolves candidate tickers the usual way (override → NSE → BSE).
      2. Tries each candidate with up to 3 retries + exponential backoff
         on rate-limit errors specifically.
      3. Distinguishes three terminal states in the return dict:
            - fetched:       a candidate returned valid data, DB updated
            - rate_limited:  candidates exist but Yahoo keeps 429'ing us
            - unresolved:    candidates exist but Yahoo has no data for
                             any of them (real ticker mismatch)
    Only `unresolved` gets appended to missing_stock.log; rate-limited
    stocks are a transient problem, not an override candidate.
    """
    try:
        import yfinance as yf
    except ImportError:
        return {"error": "yfinance not installed — run `pip install yfinance`"}

    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""SELECT s.nse_code, s.bse_code, s.stock_name,
                          (SELECT q.result_date FROM qtr_results q
                           WHERE q.isin = s.isin
                           ORDER BY q.result_date DESC LIMIT 1) AS result_date
                   FROM stocks s WHERE s.isin = ?""", (isin,))
    r = cur.fetchone()
    if not r:
        conn.close()
        return {"error": f"ISIN {isin} not found in stocks table"}

    overrides = _load_ticker_overrides()
    candidates = _yahoo_ticker_candidates(
        r["nse_code"], r["bse_code"], r["stock_name"],
        override=overrides.get(isin),
    )
    if not candidates:
        conn.close()
        return {"fetched": 0, "unresolved": 1, "rate_limited": 0,
                "error": "No Yahoo ticker candidates could be generated "
                         "— check NSE/BSE codes and ticker_overrides.json"}

    # Per-candidate retry loop. Three attempts with exponential backoff
    # (1s, 2s, 4s) — enough to ride out Yahoo's short rate-limit windows
    # without hanging the UI for minutes.
    #
    # Important failure-mode distinction: yfinance has THREE outcomes for
    # a single ticker, and we used to conflate two of them:
    #   (a) Download succeeds with real data   → `chosen`, done
    #   (b) Download succeeds but returns an empty/all-NaN frame
    #       → used to mean "ticker doesn't exist", BUT this also happens
    #         when Yahoo rate-limits without raising a 429. With one
    #         ticker at a time, rate-limits silently return empty.
    #   (c) Download raises an exception (rarer than you'd think)
    #
    # So the single-stock refresh button was reporting "no matching
    # Yahoo ticker" for correct tickers whenever Yahoo happened to be
    # throttling. We now RETRY on empty-after-success too (treating it
    # as a soft throttle) and only give up after all retries are empty.
    chosen = None
    rate_limited = False
    soft_throttled = False
    for ticker in candidates:
        for attempt in range(3):
            try:
                hist = yf.download(
                    ticker, period="2y", interval="1d",
                    progress=False, auto_adjust=True, threads=False,
                )
                if _hist_is_valid(hist):
                    chosen = (ticker, hist)
                    break
                # Empty frame: could be rate limit, could be truly missing.
                # Retry once to disambiguate — if the stock is genuinely
                # unknown to Yahoo, the second call will also be empty
                # quickly; if Yahoo was throttling, the backoff helps.
                if attempt < 2:
                    backoff = 1 << attempt
                    log.info(
                        "Yahoo returned empty for %s (attempt %d/3) — "
                        "possibly throttled, backing off %ds",
                        ticker, attempt + 1, backoff,
                    )
                    time.sleep(backoff)
                    soft_throttled = True
                    continue
                # Three consecutive empty responses → treat as true miss.
                break
            except Exception as e:
                msg = str(e).lower()
                is_rate_limit = (
                    "rate" in msg or "429" in msg or
                    "too many" in msg or "throttl" in msg
                )
                if is_rate_limit and attempt < 2:
                    backoff = 1 << attempt   # 1s, 2s, then abort
                    log.info(
                        "Yahoo rate-limited on %s (attempt %d/3) — "
                        "backing off %ds", ticker, attempt + 1, backoff,
                    )
                    time.sleep(backoff)
                    continue
                if is_rate_limit:
                    rate_limited = True
                log.warning("Yahoo request for %s failed: %s", ticker, e)
                break
        if chosen:
            break

    if not chosen:
        if rate_limited:
            conn.close()
            return {"fetched": 0, "unresolved": 0, "rate_limited": 1,
                    "error": "Yahoo Finance rate-limited after 3 retries — "
                             "try again in a minute or two."}
        # soft_throttled = we got empty results but never saw an explicit
        # 429. Most likely cause is silent throttling. Don't pollute
        # missing_stock.log with these — correct symbols end up there and
        # the log becomes noise. Surface a clearer error to the user.
        if soft_throttled:
            conn.close()
            return {"fetched": 0, "unresolved": 0, "rate_limited": 1,
                    "error": "Yahoo Finance returned empty data after retries "
                             "— usually means silent throttling. Try again in "
                             "1-2 minutes, or use the nav-level ↻ Market button "
                             "which batches requests more efficiently."}
        # True "not found" — append to missing_stock.log so the user can
        # fix it via ticker_overrides.
        _log_missing_stocks([(r["stock_name"], isin, candidates)])
        conn.close()
        return {"fetched": 0, "unresolved": 1, "rate_limited": 0,
                "error": f"Yahoo Finance has no data for any of: "
                         f"{', '.join(candidates)}"}

    ticker, hist = chosen
    cls = classify(hist, r["result_date"])
    if not cls:
        conn.close()
        return {"fetched": 0, "unresolved": 1, "rate_limited": 0,
                "error": "Downloaded data but could not classify — "
                         "possibly too few price points."}

    now = dt.datetime.now().isoformat(timespec="seconds")
    cur.execute(
        """INSERT OR REPLACE INTO market_checks
           (isin, as_of, current_price, week_change_pct, month_change_pct,
            three_month_change_pct, six_month_change_pct, year_change_pct,
            pct_from_52w_high, pct_from_52w_low, since_result_pct,
            classification, reaction_score, reasons, ticker_used)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (isin, now,
         cls["current_price"], cls["week_change_pct"], cls["month_change_pct"],
         cls["three_month_change_pct"], cls["six_month_change_pct"], cls["year_change_pct"],
         cls["pct_from_52w_high"], cls["pct_from_52w_low"], cls["since_result_pct"],
         cls["classification"], cls["reaction_score"],
         json.dumps(cls["reasons"]), ticker),
    )
    # Backfill strategy-tracking entry price the same way refresh_market_checks does.
    cur.execute(
        """UPDATE signal_tracking SET entry_price = ?, entry_price_as_of = ?
           WHERE isin = ? AND entry_price IS NULL""",
        (cls["current_price"], now, isin),
    )
    conn.commit()
    conn.close()
    return {"fetched": 1, "unresolved": 0, "rate_limited": 0,
            "ticker_used": ticker}


def _yahoo_ticker(nse_code: str | None, bse_code: str | None) -> Optional[str]:
    """Legacy single-ticker resolver, kept for backwards compatibility.
    New code should use _yahoo_ticker_candidates()."""
    cands = _yahoo_ticker_candidates(nse_code, bse_code, None)
    return cands[0] if cands else None


# ─── classification ───────────────────────────────────────────────────────

def classify(hist_df, result_date=None) -> Optional[dict]:
    """Given a Yahoo Finance price history dataframe, classify market reaction.

    Thresholds are tuned so that a stock which just did its multibagger run
    lands in 'exhausted', while one that is still languishing lands in 'fresh'.
    """
    import pandas as pd

    if hist_df is None or hist_df.empty:
        return None
    closes = hist_df["Close"].dropna()
    if len(closes) < 2:
        return None
    current = float(closes.iloc[-1])

    def pct_change(trading_days: int):
        if len(closes) <= trading_days:
            return None
        past = float(closes.iloc[-1 - trading_days])
        if past == 0:
            return None
        return (current - past) / past * 100

    wk = pct_change(5)
    mo = pct_change(22)
    q  = pct_change(66)
    sx = pct_change(132)
    yr = pct_change(252) if len(closes) >= 252 else None

    window_252 = closes.iloc[-252:] if len(closes) >= 252 else closes
    high_52w = float(window_252.max())
    low_52w  = float(window_252.min())
    from_high = (current - high_52w) / high_52w * 100 if high_52w else None
    from_low  = (current - low_52w)  / low_52w  * 100 if low_52w else None

    since_result = None
    if result_date:
        try:
            rd = pd.to_datetime(result_date)
            idx = closes.index
            if hasattr(idx, "tz") and idx.tz is not None:
                rd = rd.tz_localize(idx.tz) if rd.tz is None else rd.tz_convert(idx.tz)
            post = closes[closes.index >= rd]
            if len(post) >= 2:
                start = float(post.iloc[0])
                if start > 0:
                    since_result = (current - start) / start * 100
        except Exception:
            pass

    reasons = []

    if (q is not None and q > 100) or (yr is not None and yr > 300):
        cls = "exhausted"
        score = 20
        if q is not None and q > 100:
            reasons.append(f"Up {q:.0f}% in 3 months — move likely over")
        if yr is not None and yr > 300:
            reasons.append(f"Up {yr:.0f}% in 1 year — likely priced in")
    elif (q is not None and q > 40) or (from_high is not None and from_high > -5):
        cls = "extended"
        score = 45
        if q is not None and q > 40:
            reasons.append(f"Up {q:.0f}% in 3 months — partially priced in")
        if from_high is not None and from_high > -5:
            reasons.append(f"Within {abs(from_high):.0f}% of 52w high")
    elif (mo is not None and mo > 15) or (q is not None and q > 20):
        cls = "running"
        score = 65
        if mo is not None and mo > 15:
            reasons.append(f"Up {mo:.0f}% in 1 month — market noticing")
        if q is not None and q > 20:
            reasons.append(f"Up {q:.0f}% in 3 months")
    else:
        cls = "fresh"
        score = 90
        reasons.append("Price action muted — market hasn't reacted to signal yet")
        if from_low is not None and from_low < 30:
            reasons.append(f"Only {from_low:.0f}% off 52w low")

    if since_result is not None and since_result > 20:
        if cls == "fresh":
            cls = "running"
        elif cls == "running":
            cls = "extended"
        reasons.append(f"Up {since_result:.0f}% since result — market already reacting")
        score = max(0, score - 15)

    return {
        "current_price": current,
        "week_change_pct": wk,
        "month_change_pct": mo,
        "three_month_change_pct": q,
        "six_month_change_pct": sx,
        "year_change_pct": yr,
        "pct_from_52w_high": from_high,
        "pct_from_52w_low": from_low,
        "since_result_pct": since_result,
        "classification": cls,
        "reaction_score": score,
        "reasons": reasons,
    }


# ─── fetch orchestrator ───────────────────────────────────────────────────

def _hist_is_valid(hist) -> bool:
    """A yfinance per-ticker frame counts as valid only if >=5 real Close points.

    Yahoo returns an empty or all-NaN frame for tickers it doesn't recognise,
    so this check is what distinguishes a working candidate from a miss.
    """
    if hist is None:
        return False
    try:
        if hasattr(hist, "empty") and hist.empty:
            return False
        if "Close" not in hist.columns:
            return False
        closes = hist["Close"].dropna()
        return len(closes) >= 5
    except Exception:
        return False


def refresh_market_checks(isins: list | None = None, force: bool = False,
                          max_age_hours: int = 6, batch_size: int = 40) -> dict:
    """Fetch Yahoo Finance data for signal stocks, populate market_checks.

    Resolution flow:
      1. Build ordered ticker candidate list per stock (multi-try).
      2. Deduplicate candidates into one flat set; batch-download all.
      3. For each stock, walk its candidate list in priority order and
         pick the first ticker that returned valid price data.
      4. Classify + persist, recording the winning ticker in ticker_used.
    """
    try:
        import yfinance as yf
    except ImportError:
        return {"error": "yfinance not installed — run `pip install yfinance`"}

    overrides = _load_ticker_overrides()
    if overrides:
        log.info("Loaded %d manual ticker override(s) from %s",
                 len(overrides), OVERRIDE_FILE)

    conn = get_conn()
    cur = conn.cursor()

    if isins is None:
        cur.execute("SELECT DISTINCT isin FROM signals")
        isins = [r["isin"] for r in cur.fetchall()]

    if not isins:
        conn.close()
        return {"fetched": 0, "errors": 0, "eligible": 0, "skipped_cached": 0,
                "note": "No signals to check — run ingest first"}

    to_fetch = []
    skipped = 0
    for isin in isins:
        if not force:
            cur.execute("SELECT as_of FROM market_checks WHERE isin = ?", (isin,))
            existing = cur.fetchone()
            if existing and existing["as_of"]:
                try:
                    age = (dt.datetime.now()
                           - dt.datetime.fromisoformat(existing["as_of"])).total_seconds() / 3600
                    if age < max_age_hours:
                        skipped += 1
                        continue
                except Exception:
                    pass
        cur.execute("""SELECT s.nse_code, s.bse_code, s.stock_name,
                              (SELECT q.result_date FROM qtr_results q
                               WHERE q.isin = s.isin
                               ORDER BY q.result_date DESC LIMIT 1) AS result_date
                       FROM stocks s WHERE s.isin = ?""", (isin,))
        r = cur.fetchone()
        if not r:
            continue
        candidates = _yahoo_ticker_candidates(
            r["nse_code"], r["bse_code"], r["stock_name"],
            override=overrides.get(isin),
        )
        if candidates:
            to_fetch.append({
                "isin": isin, "candidates": candidates,
                "stock_name": r["stock_name"],
                "result_date": r["result_date"],
            })

    if not to_fetch:
        conn.close()
        return {"fetched": 0, "errors": 0, "eligible": 0, "skipped_cached": skipped,
                "note": f"Everything cached fresh (<{max_age_hours}h old). Use force to refresh."}

    all_tickers = sorted({t for s in to_fetch for t in s["candidates"]})
    avg_cands = len(all_tickers) / len(to_fetch)
    log.info(
        "Fetching %d stocks via %d unique candidate tickers "
        "(~%.1f candidates/stock; batches of %d); %d cached and skipped",
        len(to_fetch), len(all_tickers), avg_cands, batch_size, skipped,
    )

    ticker_data: dict[str, object] = {}
    for bi in range(0, len(all_tickers), batch_size):
        batch = all_tickers[bi:bi + batch_size]
        try:
            data = yf.download(
                batch, period="2y", interval="1d",
                group_by="ticker", threads=True, progress=False,
                auto_adjust=True,
            )
        except Exception as e:
            log.warning("Yahoo batch %d download failed: %s", bi // batch_size + 1, e)
            continue

        for t in batch:
            try:
                if len(batch) == 1:
                    hist = data
                elif hasattr(data, "columns") and t in data.columns.get_level_values(0):
                    hist = data[t]
                else:
                    continue
                if _hist_is_valid(hist):
                    ticker_data[t] = hist
            except Exception:
                pass
        time.sleep(0.8)

    fetched = 0
    errors = 0
    unresolved = []
    for s in to_fetch:
        chosen = None
        for t in s["candidates"]:
            if t in ticker_data:
                chosen = (t, ticker_data[t])
                break
        if not chosen:
            errors += 1
            unresolved.append((s["stock_name"], s["isin"], s["candidates"]))
            continue

        ticker, hist = chosen
        try:
            cls = classify(hist, s["result_date"])
            if not cls:
                errors += 1
                continue
            cur.execute(
                """INSERT OR REPLACE INTO market_checks
                   (isin, as_of, current_price, week_change_pct, month_change_pct,
                    three_month_change_pct, six_month_change_pct, year_change_pct,
                    pct_from_52w_high, pct_from_52w_low, since_result_pct,
                    classification, reaction_score, reasons, ticker_used)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (s["isin"],
                 dt.datetime.now().isoformat(timespec="seconds"),
                 cls["current_price"], cls["week_change_pct"], cls["month_change_pct"],
                 cls["three_month_change_pct"], cls["six_month_change_pct"], cls["year_change_pct"],
                 cls["pct_from_52w_high"], cls["pct_from_52w_low"], cls["since_result_pct"],
                 cls["classification"], cls["reaction_score"],
                 json.dumps(cls["reasons"]), ticker),
            )
            # Backfill the strategy-tracking entry price on this stock's
            # FIRST successful market check. Uses UPDATE with a guard
            # against overwriting an existing price so the "never change
            # the entry" semantics from ingest are preserved. The entry
            # price is recorded AS OF the moment we successfully fetch
            # a live price — which is the semantic the user asked for
            # ("pick initial stock price when user click on market data
            # button"), since this is where both the nav-level ↻ Market
            # and the per-stock ↻ Refresh button end up.
            cur.execute(
                """UPDATE signal_tracking
                   SET entry_price = ?, entry_price_as_of = ?
                   WHERE isin = ? AND entry_price IS NULL""",
                (cls["current_price"],
                 dt.datetime.now().isoformat(timespec="seconds"),
                 s["isin"]),
            )
            fetched += 1
        except Exception as e:
            log.warning("Failed to process %s: %s", ticker, e)
            errors += 1
    conn.commit()
    conn.close()

    if unresolved:
        _log_missing_stocks(unresolved)
        log.info(
            "%d stock(s) had no matching Yahoo ticker — full list appended to %s. "
            "First 10 shown below:",
            len(unresolved), MISSING_LOG_FILE,
        )
        for name, isin, cands in unresolved[:10]:
            log.info("  %s (isin=%s) tried: %s", name, isin, ", ".join(cands))

    return {"fetched": fetched, "errors": errors,
            "eligible": len(to_fetch), "skipped_cached": skipped,
            "unresolved": len(unresolved)}


if __name__ == "__main__":
    import sys
    force = "--force" in sys.argv
    isins = None
    if "--isin" in sys.argv:
        idx = sys.argv.index("--isin")
        if idx + 1 < len(sys.argv):
            isins = [sys.argv[idx + 1]]
    result = refresh_market_checks(isins=isins, force=force)
    print(json.dumps(result, indent=2, default=str))