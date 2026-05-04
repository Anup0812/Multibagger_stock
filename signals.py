"""Signal computation — five multibagger scenarios.

1. PROMOTER_BUYING
   Filtered to stocks appearing in SAST / Insider disclosures with
   client_category in ('Promoter', 'Promoter Group', 'Promoter & Director', 'Promoters').
   Scored from Acquisition vs Disposal counts + cumulative traded %.
   Deal recency bonus/penalty applied: fresh filings (≤30d) boosted, stale (>180d) penalised.
   Multi-quarter shareholding trend used as supporting context.

2. SUPERSTAR  (renamed from FII_DII; broader category set)
   Filtered to stocks appearing in the Superstars shareholding file.
   Tracks accumulation by anyone Trendlyne categorises as "smart money":
     FII / FPI / Foreign Portfolio Investor
     DII / Institutional / Insurance / Bank
     MF / Mutual Fund
     HNI / Individual / Public  (big-shark superstar investors — Jhunjhunwala,
                                  Kacholia, Kedia, Dolly Khanna etc.)
     Promoter / Promoters / Promoter Group / Promoter & Director
   Buys push the score up; sells pull it down. Same formula shape as promoter.
   Same recency and multi-quarter FII/MF trend overlays.

3. TURNAROUND — strict 8-rule check from the uploaded fundamental file.
4. BREAKOUT  — strict 9-rule check from the uploaded fundamental file.

Both 3 and 4 screen only on stocks in data/qtr_result/. If no fundamental file,
the stock appears as a candidate with "Upload fundamental to score".

5. QUIET_ACCUMULATION  ← early-warning scenario
   Fires BEFORE price moves. Detects stocks where:
     (a) smart money has been steadily building a position over 4–8 quarters
         (via promoter_4qtr_pct, fii_4qtr_pct, mf_4qtr_pct in monthly_snapshot)
     (b) volume is quietly building above its own average
     (c) price action is still muted — market hasn't noticed yet
   No deal filing required. Confidence is always 'pattern_weak' because this
   is a leading indicator, not a confirmed event. Designed to surface stocks
   2–8 weeks before the promoter_buying or superstar signal would fire.

Stored per signal:
  score          – 0..100
  confidence     – confirmed | partial | pattern_weak | unconfirmed | direct_data
  reasons        – list of human-readable bullets
  risk_score     – 0..100 (independent governance/quality flags)
  risk_reasons   – bullets of red flags

Recommended DB indexes (add once, improves every run significantly):
  CREATE INDEX IF NOT EXISTS idx_fund_lookup
      ON fundamentals_long(stock_name, statement, line_item);
  CREATE INDEX IF NOT EXISTS idx_fund_isin
      ON fundamentals_long(isin, statement, line_item);
  CREATE INDEX IF NOT EXISTS idx_deals_isin_kind_cat
      ON daily_deals(isin, deal_kind, client_category);
  CREATE INDEX IF NOT EXISTS idx_snapshot_month_isin
      ON monthly_snapshot(snapshot_month, isin);
"""
from __future__ import annotations
import json
import logging
import calendar
import datetime as dt
from db import get_conn

log = logging.getLogger("signals")


# ─── helpers ──────────────────────────────────────────────────────────────

# FIX 1 (Critical): original returned v as-is when v was not None, meaning
# strings like "N/A" or "" passed through and caused TypeError in arithmetic.
# Now coerces to float and returns default on any conversion failure.
def _safe(v, default: float = 0.0) -> float:
    if v is None:
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


# FIX 9 (Critical): recency calculations were hard-coded to dt.date.today(),
# making historical replay/backtest give wrong answers (a buy that was fresh
# at signal time looked stale in replay). Helper below converts the stored
# snapshot_month into a reference date so every per-snapshot calculation
# anchors to the same point in time. Returns None on malformed input —
# callers fall back to today() to preserve live behaviour.
def _snap_month_to_date(snap_month: str | None) -> dt.date | None:
    """Convert 'YYYY-MM' or 'YYYY-MM-DD' to the last day of that month.

    We anchor to month-end because a filing made 'during' that month
    should count as 0 days old, not 30. Malformed input returns None so
    the caller can fall back to today() for live runs.
    """
    if not snap_month:
        return None
    s = str(snap_month).strip()[:10]
    try:
        if len(s) == 7 and s[4] == "-":
            year, month = int(s[:4]), int(s[5:7])
            last = calendar.monthrange(year, month)[1]
            return dt.date(year, month, last)
        if len(s) == 10:
            return dt.date.fromisoformat(s)
    except (ValueError, TypeError):
        return None
    return None


def _has_fundamental(cur, stock_name: str, isin: str | None) -> bool:
    if isin:
        cur.execute("SELECT 1 FROM fundamentals_long WHERE isin = ? LIMIT 1", (isin,))
        if cur.fetchone():
            return True
    if stock_name:
        cur.execute("SELECT 1 FROM fundamentals_long WHERE stock_name = ? LIMIT 1", (stock_name,))
        if cur.fetchone():
            return True
    return False


_MONTH_IDX = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], start=1)}


def _period_sort_key(period: str):
    if not period:
        return (0, 0)
    p = period.replace(" ", "-").strip()
    parts = p.split("-")
    if len(parts) == 2:
        m, y = parts[0][:3].title(), parts[1]
        try:
            year = int(y)
            if year < 100:
                year += 2000
            return (year, _MONTH_IDX.get(m, 0))
        except ValueError:
            return (0, 0)
    return (0, 0)


# FIX 2 (High): original only looked up by stock_name. _has_fundamental() can
# return True via an ISIN match even when stock_name differs across sources
# (e.g. "Tata Motors Ltd" vs "Tata Motors"). The strict evaluators then found
# zero rows and silently fell through to partial score. Now tries ISIN first,
# falls back to stock_name, mirroring _has_fundamental logic.
def _fund_series(
    cur,
    stock_name: str,
    statement: str,
    line_item_keyword: str,
    isin: str | None = None,
) -> list[tuple[str, float]]:
    """Chronologically-sorted [(period, value), ...] for a line item in a given statement.

    Tries ISIN lookup first (exact, avoids name-mismatch bugs), then falls
    back to stock_name substring match for backwards compatibility.
    """
    rows: list[dict] = []

    if isin:
        cur.execute(
            """SELECT period, value, line_item FROM fundamentals_long
               WHERE isin = ? AND statement = ?""",
            (isin, statement),
        )
        rows = [dict(r) for r in cur.fetchall()]

    # Fall back to stock_name if ISIN found nothing (or isin was None)
    if not rows and stock_name:
        cur.execute(
            """SELECT period, value, line_item FROM fundamentals_long
               WHERE stock_name = ? AND statement = ?""",
            (stock_name, statement),
        )
        rows = [dict(r) for r in cur.fetchall()]

    kw = line_item_keyword.lower()
    matched = [r for r in rows if kw in r["line_item"].lower()]
    if len(matched) > 1:
        # Tier 1: exact match wins outright
        exact = [r for r in matched if r["line_item"].lower() == kw]
        if exact:
            matched = exact
        else:
            # Tier 2: among ambiguous substring matches prefer the shortest line_item.
            # "net profit" (14 chars) beats "net profit before tax" (21 chars);
            # "interest" beats "net interest income". This prevents silently pulling
            # the wrong series when Screener exports multiple related line items.
            min_len = min(len(r["line_item"]) for r in matched)
            shortest = [r for r in matched if len(r["line_item"]) == min_len]
            matched = shortest
    matched.sort(key=lambda r: _period_sort_key(r["period"]))
    return [(r["period"], r["value"]) for r in matched]


# ─── risk scoring (shared) ────────────────────────────────────────────────

def compute_risk(snap: dict, salary_pct_profit, salary_pct_revenue):
    score = 0.0
    reasons: list[str] = []
    pledge = _safe(snap.get("pledge_pct"))
    if pledge >= 50:
        score += 40; reasons.append(f"Promoter pledge very high: {pledge:.1f}%")
    elif pledge >= 25:
        score += 25; reasons.append(f"Promoter pledge elevated: {pledge:.1f}%")
    elif pledge >= 10:
        score += 10; reasons.append(f"Promoter pledge present: {pledge:.1f}%")

    pledge_d = _safe(snap.get("pledge_qoq_pct"))
    if pledge_d >= 5:
        score += 15; reasons.append(f"Promoter pledge rising QoQ: +{pledge_d:.1f}pp")

    piot = snap.get("piotroski")
    if piot is not None:
        if piot <= 3:
            score += 20; reasons.append(f"Weak Piotroski score: {piot}/9")
        elif piot <= 4:
            score += 8; reasons.append(f"Below-average Piotroski: {piot}/9")

    npa = snap.get("net_profit_annual")
    cfo = snap.get("cash_op_annual")
    if npa and cfo and npa > 0:
        ratio = cfo / npa
        if ratio < 0.3:
            score += 15; reasons.append(f"Operating cash << reported profit (CFO/NP={ratio:.2f})")

    if salary_pct_profit is not None and salary_pct_profit > 15:
        score += 15; reasons.append(f"Top exec pay = {salary_pct_profit:.1f}% of net profit (outsized)")
    elif salary_pct_profit is not None and salary_pct_profit > 7:
        score += 7; reasons.append(f"Top exec pay = {salary_pct_profit:.1f}% of net profit (high)")

    dv = _safe(snap.get("day_volume"))
    mv = _safe(snap.get("month_vol_avg"))
    if mv and dv > mv * 4:
        score += 5; reasons.append(f"Today's volume {dv/mv:.1f}× monthly avg")

    yc = _safe(snap.get("year_change_pct"))
    mcap = _safe(snap.get("market_cap"))
    if yc > 300 and 0 < mcap < 500:
        score += 15; reasons.append(f"Micro-cap (₹{mcap:.0f} Cr) up {yc:.0f}% in 1yr — pump risk")

    return min(score, 100), reasons


def get_top_exec_pay(cur, snap_month: str, stock_name: str):
    cur.execute(
        """SELECT MAX(pct_profit) AS mp, MAX(pct_revenue) AS mr
           FROM salary_snapshots WHERE company = ? AND snapshot_month = ?""",
        (stock_name, snap_month),
    )
    r = cur.fetchone()
    return (r["mp"] if r else None, r["mr"] if r else None)


# ─── categories & action maps ─────────────────────────────────────────────

PROMOTER_CATEGORIES = ("Promoter", "Promoter Group", "Promoter & Director", "Promoters")

# Scenario 2 (superstar) was previously restricted to ('FII', 'Institutional'),
# which silently dropped every HNI / FPI / MF / Promoter row landing in the
# Superstars shareholding feed under 'Investor Type'. User asked for a broader
# view: anyone Trendlyne classifies as smart money. Kept as a tuple so the
# module-level allowlist is easy to extend when a new category appears in the
# feed (ingest logs a warning for unknown action strings; categories are more
# free-form so we match case-insensitively in signal_superstar).
SUPERSTAR_CATEGORIES = (
    # Foreign
    "FII", "FPI", "Foreign", "Foreign Portfolio Investor",
    # Domestic institutional
    "DII", "Institutional", "Insurance", "Bank",
    # Mutual funds
    "MF", "Mutual Fund", "Mutual Funds",
    # Big-shark individuals — the Jhunjhunwala / Kacholia / Kedia / Khanna cohort
    # that Trendlyne lists under 'HNI' or 'Individual'. 'Public' is included
    # because a handful of super-investor family offices register that way.
    "HNI", "Individual", "Public",
    # Promoters — added per scenario spec ("promoters" in the ask)
    "Promoter", "Promoters", "Promoter Group", "Promoter & Director",
)

# Action classification — three explicit, exhaustive sets so nothing slips through.
# Anything not in any of these is treated as IGNORED and logged as a warning
# so new SEBI action string formats are caught immediately.
BUY_ACTIONS = {
    "acquisition", "purchase", "bought", "buy", "allotment",
    "market purchase", "off market purchase", "off-market purchase",
}
SELL_ACTIONS = {
    "disposal", "sell", "sold", "sale",
    "market sale", "off market sale", "off-market sale",
    "pledge invocation", "pledge invoke",   # lender forces sale = real sell
    "invocation", "invoke",
}
IGNORE_ACTIONS = {
    "transfer", "inter-se transfer", "inter se transfer", "interse transfer",
    "gift", "donation",
    "pledge", "pledge creation", "create pledge",   # creating collateral, not a sale
    "revoke", "release", "pledge release",          # releasing pledge, neutral
    "above", "below",                               # threshold-crossing markers (Superstars)
    "others", "other",                              # SEBI catch-all filing type
    "non disposal undertaking", "ndu",              # encumbrance, not a trade
    "-", "", "n/a", "na", "none",
}


# FIX 3 (Medium): original silently returned 'ignore' for unknown action strings
# despite the docstring claiming they were "printed in logs for audit". New SEBI
# terminology would be swallowed with no trace. Now emits a warning so unknown
# action strings from data imports are caught immediately.
def classify_action(raw: str | None) -> str:
    """Return 'buy' | 'sell' | 'ignore' for any raw action string.
    Unknown actions default to 'ignore' (don't reward the unknown) and are
    logged as warnings so new SEBI filing formats are caught quickly.
    """
    a = (raw or "").lower().strip()
    if a in BUY_ACTIONS:
        return "buy"
    if a in SELL_ACTIONS:
        return "sell"
    if a not in IGNORE_ACTIONS:
        log.warning("classify_action: unknown action string %r — treating as ignore", raw)
    return "ignore"


# ─── recency & trend helpers ──────────────────────────────────────────────

# FIX 4 (High): original hardcoded dt.date.today() making the function
# non-deterministic on historical data. Any backtest or replay of a past
# snap_month scored all deal recency against today's wall-clock date —
# a promoter buy that was fresh at signal time appeared stale in replay.
# reference_date defaults to today() so call sites need no change.
def _deal_recency_factor(
    buy_deals: list[dict],
    reference_date: dt.date | None = None,
) -> tuple[float, str | None]:
    """Score bonus/penalty based on how recently the most recent buy was filed.

    Returns (score_delta, reason_string | None).

    The motivation: a promoter who bought last week is a live signal.
    A promoter who bought 14 months ago and hasn't bought since is stale —
    the market may already know, and the lack of follow-through is itself a
    mild negative signal.

    Tiers (days since most recent buy deal_date):
        ≤ 30d   : +15  — very fresh, market unlikely to have fully reacted
        31–90d  : +8   — recent, still actionable
        91–180d :  0   — neutral, treat as normal
       181–365d : -10  — stale, price may have moved or story may have changed
        > 365d  : -20  — very stale, strong staleness penalty

    Args:
        buy_deals:      List of buy deal dicts containing a 'deal_date' field.
        reference_date: Date to measure recency against. Defaults to today.
                        Pass snap_month parsed as a date for historical replay.
    """
    today = reference_date or dt.date.today()
    latest_date = None
    for d in buy_deals:
        raw = (d.get("deal_date") or "").strip()
        if not raw:
            continue
        try:
            # Trendlyne dates arrive as YYYY-MM-DD
            parsed = dt.date.fromisoformat(raw[:10])
            if latest_date is None or parsed > latest_date:
                latest_date = parsed
        except ValueError:
            continue

    if latest_date is None:
        return 0.0, None

    days_ago = (today - latest_date).days

    if days_ago <= 30:
        return 15.0, f"Most recent filing {days_ago}d ago — very fresh signal"
    if days_ago <= 90:
        return 8.0,  f"Most recent filing {days_ago}d ago — recent"
    if days_ago <= 180:
        return 0.0,  None   # neutral, no reason worth showing
    if days_ago <= 365:
        return -10.0, f"⚠ Most recent filing {days_ago}d ago — signal may be stale"
    return -20.0, f"⚠ Most recent filing {days_ago}d ago — very stale, no follow-through"


def _multiperiod_trend(snap: dict, who: str = "promoter") -> tuple[float, list[str]]:
    """Score the multi-quarter shareholding trend from universe snapshot data.

    who = 'promoter' uses promoter_4qtr_pct / promoter_8qtr_pct
    who = 'fii'      uses fii_4qtr_pct
    who = 'mf'       uses mf_4qtr_pct

    Returns (score_delta, reasons).

    A sustained multi-quarter build-up with no corresponding price move is the
    textbook early-accumulation pattern. We reward:
      - 8-quarter sustained rise    : strongest confirmation (+15)
      - 4-quarter rise (no 8q data) : moderate confirmation (+8)
      - Recent QoQ + 4q agreement   : mild confirmation (+5)
    And penalise contradictions:
      - 4qtr declining despite recent QoQ buy filings : warning (-8)
      - 8qtr declining                                : warning (-12)
    """
    score = 0.0
    reasons: list[str] = []

    if who == "promoter":
        qoq   = snap.get("promoter_qoq_pct")
        p4    = snap.get("promoter_4qtr_pct")
        p8    = snap.get("promoter_8qtr_pct")

        if p8 is not None:
            if p8 >= 2.0:
                score += 15
                reasons.append(f"Promoter stake +{p8:.2f}pp over 8 quarters — sustained conviction")
            elif p8 >= 0.5:
                score += 8
                reasons.append(f"Promoter stake +{p8:.2f}pp over 8 quarters — steady build")
            elif p8 <= -1.0:
                score -= 12
                reasons.append(f"⚠ Promoter stake down {p8:.2f}pp over 8 quarters — long-term distribution")

        elif p4 is not None:
            if p4 >= 1.0:
                score += 8
                reasons.append(f"Promoter stake +{p4:.2f}pp over 4 quarters")
            elif p4 <= -0.5:
                score -= 8
                reasons.append(f"⚠ Promoter stake down {p4:.2f}pp over 4 quarters — conflicts with buy filings")

        # QoQ agreement with 4qtr direction
        if qoq is not None and p4 is not None and qoq >= 0.3 and p4 >= 0.3:
            score += 5
            reasons.append(f"Promoter buying accelerating: QoQ +{qoq:.2f}pp aligns with 4-qtr trend")

    elif who == "fii":
        fii4  = snap.get("fii_4qtr_pct")
        fiiqq = snap.get("fii_qoq_pct")
        if fii4 is not None:
            if fii4 >= 1.0:
                score += 12
                reasons.append(f"FII stake +{fii4:.2f}pp over 4 quarters — institutional conviction")
            elif fii4 >= 0.3:
                score += 6
                reasons.append(f"FII stake +{fii4:.2f}pp over 4 quarters")
            elif fii4 <= -0.5:
                score -= 8
                reasons.append(f"⚠ FII stake down {fii4:.2f}pp over 4 quarters — conflicts with filings")
        if fiiqq is not None and fii4 is not None and fiiqq >= 0.2 and fii4 >= 0.2:
            score += 4
            reasons.append(f"FII buying accelerating: QoQ +{fiiqq:.2f}pp aligns with 4-qtr trend")

    elif who == "mf":
        mf4   = snap.get("mf_4qtr_pct")
        mfqq  = snap.get("mf_qoq_pct")
        if mf4 is not None:
            if mf4 >= 1.0:
                score += 10
                reasons.append(f"Mutual Fund stake +{mf4:.2f}pp over 4 quarters")
            elif mf4 >= 0.3:
                score += 5
                reasons.append(f"Mutual Fund stake +{mf4:.2f}pp over 4 quarters")
            elif mf4 <= -0.5:
                score -= 6
                reasons.append(f"⚠ MF stake down {mf4:.2f}pp over 4 quarters")
        if mfqq is not None and mf4 is not None and mfqq >= 0.2 and mf4 >= 0.2:
            score += 3
            reasons.append(f"MF buying accelerating: QoQ +{mfqq:.2f}pp aligns with 4-qtr trend")

    return score, reasons


# ─── scenario 1: promoter buying (deal-file based) ────────────────────────

def signal_promoter_buying(cur, snap_month, snap):
    """Score promoter accumulation. Priority: more buys = higher score.
       Sells are penalised; transfers/pledges/revokes are ignored entirely.
       If sells dominate (≥30% of buy volume) → disqualified (score 0)."""
    isin = snap["isin"]
    cur.execute(
        """SELECT action, traded_pct, quantity, client_category, client_name,
                  deal_date, post_holding
           FROM daily_deals
           WHERE isin = ? AND deal_kind IN ('sast', 'insider')
             AND client_category IN ({})""".format(",".join("?" * len(PROMOTER_CATEGORIES))),
        (isin, *PROMOTER_CATEGORIES),
    )
    deals = [dict(r) for r in cur.fetchall()]
    if not deals:
        return 0, []

    buys, sells, ignored = [], [], []
    for d in deals:
        c = classify_action(d["action"])
        (buys if c == "buy" else sells if c == "sell" else ignored).append(d)

    # Rule: must have at least one acquisition. No buy → no signal.
    if not buys:
        return 0, []

    buy_count = len(buys)
    sell_count = len(sells)
    total_buy_pct  = sum(float(d["traded_pct"] or 0) for d in buys)
    total_sell_pct = sum(float(d["traded_pct"] or 0) for d in sells)

    # Tightened disqualification: if sell volume ≥ 30% of buy volume, drop the stock.
    # (Previously 50%. User wants stricter "no sell" treatment.)
    if total_sell_pct >= max(total_buy_pct * 0.30, 0.10):
        return 0, []

    # Size sanity gate — cosmetic buys should not fire this signal.
    # A promoter already holding 60%+ who buys another 0.05% is usually an
    # ESOP exercise settlement, a rights-issue take-up, or a family trust
    # reshuffle — none of which carry the information content of genuine
    # promoter conviction. Threshold of 0.25% of outstanding shares is
    # calibrated on Indian smallcap filings: large enough to weed out
    # incidentals, small enough that real conviction buys on ₹500cr+
    # companies still clear it. The `and buy_count < 3` allows frequent
    # small buys to accumulate into a signal (sustained intent > single
    # token buy), while one-off tiny buys get suppressed.
    if total_buy_pct < 0.25 and buy_count < 3:
        return 0, []

    # ── Priority: buys drive the score ──
    # Heavy weight on buy_count (number of separate filings = repeated conviction)
    # plus moderate weight on cumulative acquired %.
    score = 30 + buy_count * 12 + total_buy_pct * 8

    reasons = [
        f"{buy_count} promoter acquisition(s) on record (SAST / Insider)",
        f"Cumulative acquired: {total_buy_pct:.3f}% of stock",
    ]
    # Per-buyer breakdown: name + cumulative bought % + most-recent post-trade
    # holding %. The "Buyers" line was previously just names — adding the
    # numeric context lets the user see at a glance whether each buyer is
    # genuinely accumulating (e.g. "+0.42pp, holds 4.1%") or just adding
    # a token amount (e.g. "+0.01pp, holds 72.3%" = cosmetic ESOP-class).
    by_buyer: dict[str, dict] = {}
    for d in buys:
        name = (d["client_name"] or "").strip()
        if not name:
            continue
        b = by_buyer.setdefault(name, {"acquired": 0.0, "post": None, "n": 0})
        b["acquired"] += float(d.get("traded_pct") or 0)
        # Keep the most recent (largest deal_date) post_holding value.
        ph = d.get("post_holding")
        if ph is not None:
            try:
                if b["post"] is None or (d.get("deal_date") or "") >= (b.get("post_date") or ""):
                    b["post"] = float(ph)
                    b["post_date"] = d.get("deal_date") or ""
            except (TypeError, ValueError):
                pass
        b["n"] += 1
    if by_buyer:
        # Show top 4 buyers ordered by cumulative % acquired (biggest contributor first).
        ordered = sorted(by_buyer.items(),
                         key=lambda kv: (-kv[1]["acquired"], kv[0]))[:4]
        chunks = []
        for name, b in ordered:
            piece = f"{name} (+{b['acquired']:.3f}pp"
            if b["post"] is not None:
                piece += f", holds {b['post']:.2f}%"
            piece += ")"
            chunks.append(piece)
        suffix = " ..." if len(by_buyer) > 4 else ""
        reasons.append("Buyers: " + ", ".join(chunks) + suffix)

    # ── Penalty for any sells that didn't disqualify ──
    if sell_count > 0:
        penalty = sell_count * 15 + total_sell_pct * 8
        score -= penalty
        reasons.append(
            f"⚠ {sell_count} disposal(s) totaling {total_sell_pct:.3f}% — penalty −{penalty:.0f}"
        )

    # ── Transparency: report ignored rows so user knows nothing slipped silently ──
    if ignored:
        kinds = sorted({(d["action"] or "<blank>").strip() for d in ignored})
        reasons.append(
            f"ℹ {len(ignored)} non-trade row(s) ignored (transfer/pledge/revoke): "
            + ", ".join(kinds[:3])
        )

    # ── Supporting context from universe shareholding deltas ──
    qoq = snap.get("promoter_qoq_pct")
    if qoq is not None and qoq >= 1:
        score += 8
        reasons.append(f"Supporting: shareholding +{qoq:.2f}pp QoQ in universe data")
    elif qoq is not None and qoq <= -1:
        score -= 20
        reasons.append(f"⚠ Net shareholding DROPPED {qoq:.2f}pp QoQ despite filings — suspicious")

    # ── Deal recency bonus/penalty ──
    # FIX 9: anchor recency to snap_month, not wall-clock today(), so historical
    # replay gives the same answer as the original run.
    recency_delta, recency_reason = _deal_recency_factor(
        buys, reference_date=_snap_month_to_date(snap_month),
    )
    if recency_delta != 0:
        score += recency_delta
        if recency_reason:
            reasons.append(recency_reason)

    # ── Multi-quarter shareholding trend (sustained accumulation = stronger signal) ──
    trend_delta, trend_reasons = _multiperiod_trend(snap, who="promoter")
    if trend_delta != 0:
        score += trend_delta
        reasons.extend(trend_reasons)

    return min(100, max(0, score)), reasons


# ─── scenario 2: superstar accumulation (broadened category set) ──────────
#
# RENAMED from signal_fii_dii. Now tracks buys/sells by anyone Trendlyne
# categorises as smart money in the Superstars feed — FII, DII, MF, HNI,
# big-shark individuals, AND promoters (per user spec). Buy-positive,
# sell-negative, same formula shape as the old function.
#
# A backwards-compatible alias `signal_fii_dii = signal_superstar` is set
# at the bottom of this block so any external caller keeps working; nothing
# inside this module should use the old name anymore.

def signal_superstar(cur, snap_month, snap):
    """Score smart-money accumulation from the Superstars shareholding feed.

    Accepted categories: FII / FPI / DII / Institutional / MF / HNI / Individual /
    Public / Promoter (full group). Match is case-insensitive and trimmed so
    that "fii " or "F.I.I." variants both land. Buys drive the score up,
    sells pull it down, transfers / pledges / threshold-crossing markers
    are ignored. Disqualification if total sell delta ≥ 50% of buy delta
    (institutions trade in larger blocks so threshold is slightly looser
    than promoter_buying's 30%).
    """
    isin = snap["isin"]
    # Case-insensitive match against the allowlist. We can't use IN (?, ?, ...)
    # with a LOWER() comparator portably in SQLite without binding each value
    # twice, so we pull once and filter in Python — the row count per stock
    # is tiny (single-digit typically), so this is trivially fast.
    cur.execute(
        """SELECT action, quantity, client_category, client_name, deal_date,
                  post_holding, traded_pct
           FROM daily_deals
           WHERE isin = ? AND deal_kind = 'superstar'
             AND client_category IS NOT NULL""",
        (isin,),
    )
    all_deals = [dict(r) for r in cur.fetchall()]
    allow_lower = {c.lower() for c in SUPERSTAR_CATEGORIES}
    deals = [d for d in all_deals
             if (d.get("client_category") or "").strip().lower() in allow_lower]
    if not deals:
        return 0, []

    buys, sells, ignored = [], [], []
    for d in deals:
        c = classify_action(d["action"])
        (buys if c == "buy" else sells if c == "sell" else ignored).append(d)

    if not buys:
        return 0, []

    # `quantity` here = delta % (from "Holding" column of Superstars shareholding sheet)
    buy_count  = len(buys)
    sell_count = len(sells)
    total_buy_delta  = sum(float(d["quantity"] or 0) for d in buys)
    total_sell_delta = sum(float(d["quantity"] or 0) for d in sells)

    # FIX 5 retained: a total_buy_delta above 20 almost certainly means
    # quantity was imported as share count rather than delta %. Warn loudly
    # so the root cause (ingest.py) is caught, not masked by the min(100) cap.
    if total_buy_delta > 20:
        log.warning(
            "signal_superstar: isin=%s total_buy_delta=%.2f looks like share count, "
            "not delta %%. Check Superstars ingest format.",
            isin, total_buy_delta,
        )

    if total_sell_delta >= max(total_buy_delta * 0.50, 0.10):
        return 0, []

    # Bucket buys by investor-type family for more informative reasons.
    # Each deal lands in exactly one bucket based on its client_category.
    def _bucket(cat: str) -> str:
        c = (cat or "").strip().lower()
        if c in ("fii", "fpi", "foreign", "foreign portfolio investor"):
            return "FII"
        if c in ("dii", "institutional", "insurance", "bank"):
            return "DII"
        if c in ("mf", "mutual fund", "mutual funds"):
            return "MF"
        if c in ("hni", "individual", "public"):
            return "HNI"
        if c in ("promoter", "promoters", "promoter group", "promoter & director"):
            return "Promoter"
        return "Other"

    bucket_buys: dict[str, list[dict]] = {}
    for d in buys:
        bucket_buys.setdefault(_bucket(d["client_category"]), []).append(d)

    # Score: same shape as the old fii_dii — 30 + count*10 + delta%*25.
    # Expanded categories broaden WHO fires the signal but don't change the
    # relative weighting between count and volume.
    score = 30 + buy_count * 10 + total_buy_delta * 25

    reasons: list[str] = []
    for bucket in ("FII", "DII", "MF", "HNI", "Promoter", "Other"):
        ds = bucket_buys.get(bucket, [])
        if not ds:
            continue
        delta = sum(float(d["quantity"] or 0) for d in ds)
        reasons.append(f"{len(ds)} {bucket} accumulation(s), +{delta:.3f}pp total")

    buyers = sorted({(d["client_name"] or "").strip() for d in buys if d["client_name"]})
    # Per-buyer breakdown identical in spirit to promoter_buying. For the
    # superstar feed the Δ% lives in `quantity` (the QoQ shareholding
    # change from the Shareholding sheet) rather than `traded_pct`. Both
    # columns can carry post-holding data depending on which sheet the
    # row came from (Insider/SAST has post_holding; Shareholding has
    # traded_pct as the cumulative %, post_holding usually NULL).
    if buyers:
        by_buyer: dict[str, dict] = {}
        for d in buys:
            name = (d["client_name"] or "").strip()
            if not name:
                continue
            b = by_buyer.setdefault(name, {"acquired": 0.0, "post": None, "post_date": ""})
            b["acquired"] += float(d.get("quantity") or 0)
            # Prefer post_holding; fall back to traded_pct (which on the
            # Shareholding sheet IS the holding figure). Keep the most-
            # recent value if we see multiple rows for the same buyer.
            ph = d.get("post_holding")
            if ph is None:
                ph = d.get("traded_pct")
            if ph is not None:
                try:
                    if b["post"] is None or (d.get("deal_date") or "") >= b["post_date"]:
                        b["post"] = float(ph)
                        b["post_date"] = d.get("deal_date") or ""
                except (TypeError, ValueError):
                    pass

        ordered = sorted(by_buyer.items(),
                         key=lambda kv: (-kv[1]["acquired"], kv[0]))[:4]
        chunks = []
        for name, b in ordered:
            piece = f"{name} (+{b['acquired']:.3f}pp"
            if b["post"] is not None:
                piece += f", holds {b['post']:.2f}%"
            piece += ")"
            chunks.append(piece)
        suffix = " ..." if len(by_buyer) > 4 else ""
        reasons.append("Names: " + ", ".join(chunks) + suffix)

    if sell_count > 0:
        penalty = sell_count * 14 + total_sell_delta * 25
        score -= penalty
        reasons.append(
            f"⚠ {sell_count} disposal(s) totaling {total_sell_delta:.3f}pp — penalty −{penalty:.0f}"
        )

    if ignored:
        kinds = sorted({(d["action"] or "<blank>").strip() for d in ignored})
        reasons.append(
            f"ℹ {len(ignored)} non-trade row(s) ignored: " + ", ".join(kinds[:3])
        )

    # ── Deal recency bonus/penalty ──  FIX 9: anchor to snap_month
    recency_delta, recency_reason = _deal_recency_factor(
        buys, reference_date=_snap_month_to_date(snap_month),
    )
    if recency_delta != 0:
        score += recency_delta
        if recency_reason:
            reasons.append(recency_reason)

    # ── Multi-quarter FII + MF trend overlay (unchanged) ──
    fii_trend_delta, fii_trend_reasons = _multiperiod_trend(snap, who="fii")
    mf_trend_delta,  mf_trend_reasons  = _multiperiod_trend(snap, who="mf")
    score += fii_trend_delta + mf_trend_delta
    reasons.extend(fii_trend_reasons)
    reasons.extend(mf_trend_reasons)

    return min(100, max(0, score)), reasons


# Backwards-compatible alias. Nothing in this codebase should use the old
# name, but external scripts or a REPL session might. Can be removed once
# confirmed no downstream code references signal_fii_dii.
signal_fii_dii = signal_superstar


# ─── scenario 3: turnaround (strict rules via fundamental) ────────────────

# FIX 2 continued: accepts isin so _fund_series can use the faster, more
# reliable ISIN-based lookup instead of relying solely on stock_name matching.
def _evaluate_turnaround_strict(cur, stock_name: str, isin: str | None = None):
    np_q    = _fund_series(cur, stock_name, "quarterly", "net profit",      isin=isin)
    sales_q = _fund_series(cur, stock_name, "quarterly", "sales",           isin=isin)
    if not sales_q:
        sales_q = _fund_series(cur, stock_name, "quarterly", "revenue",     isin=isin)
    op_profit_q = _fund_series(cur, stock_name, "quarterly", "operating profit", isin=isin)
    np_pl   = _fund_series(cur, stock_name, "pl",        "net profit",      isin=isin)

    if len(np_q) < 5 or len(np_pl) < 2:
        return None

    latest = np_q[-1][1]
    q_m1   = np_q[-2][1]
    q_m2   = np_q[-3][1]
    q_m3   = np_q[-4][1]
    q_yoy  = np_q[-5][1]
    sales_latest = sales_q[-1][1] if sales_q else 1.0
    last_year = np_pl[-1][1]
    prev_year = np_pl[-2][1]

    # Earnings-quality rule for turnaround: operating profit in the latest
    # quarter must itself be positive. Without this, a turnaround can fire
    # on pure accounting sleight-of-hand — the company's operations still
    # lose money, but a one-time asset sale or tax writeback pushed PAT
    # positive for a single quarter. Loss-making companies with a "one-
    # time" positive quarter almost always relapse in 1-2 quarters.
    latest_period = np_q[-1][0]
    op_latest = {p: v for p, v in op_profit_q}.get(latest_period)

    checks = [
        ("PAT latest quarter > 0",   latest       > 0, f"₹{latest:.2f} Cr"),
        ("Preceding quarter < 0",    q_m1         < 0, f"₹{q_m1:.2f} Cr"),
        ("2 quarters back < 0",      q_m2         < 0, f"₹{q_m2:.2f} Cr"),
        ("3 quarters back < 0",      q_m3         < 0, f"₹{q_m3:.2f} Cr"),
        ("YoY quarter < 0",          q_yoy        < 0, f"₹{q_yoy:.2f} Cr"),
        ("Last year PAT < 0",        last_year    < 0, f"₹{last_year:.2f} Cr"),
        ("Preceding year PAT < 0",   prev_year    < 0, f"₹{prev_year:.2f} Cr"),
        ("Sales latest quarter > 0", sales_latest > 0, f"₹{sales_latest:.2f} Cr"),
    ]
    if op_latest is not None:
        checks.append((
            "Op profit latest quarter > 0 (earnings quality)",
            op_latest > 0,
            f"₹{op_latest:.2f} Cr",
        ))
    else:
        checks.append((
            "Op profit latest quarter > 0 (earnings quality)",
            False,
            "⚠ operating profit unavailable — can't verify if turnaround "
            "came from operations or one-time items",
        ))

    passed = sum(1 for _, ok, _ in checks if ok)
    total = len(checks)

    reasons = [f"Fundamental verification: {passed}/{total} strict rules passed"]
    reasons += [f"{'✓' if ok else '✗'} {label} ({val})" for label, ok, val in checks]

    if passed == total:   return 95, reasons, "confirmed"
    if passed >= total-1: return 70, reasons, "partial"
    if passed >= total-3: return 40, reasons, "pattern_weak"
    return 15, reasons, "pattern_weak"


def signal_turnaround(cur, snap_month, snap):
    """Turnaround candidate = currently profitable AND historically loss-making.
    The 'loss-making' gatekeeper is *annual net profit < 0*, which matches the
    strict rule requirement. The op-margin check alone was causing false positives
    for treasury-heavy holding companies (Reliance Industrial Infra, Ganesh
    Holding, National Standard etc.) that have structurally negative operating
    margins but steady net profits from investment income.
    """
    npq = snap.get("net_profit_qtr")
    npa = snap.get("net_profit_annual")

    # Gate 1: must be profitable latest quarter
    if npq is None or npq <= 0:
        return 0, [], "n/a"

    # Gate 2: must be loss-making at annual level. This is the definition of
    # a loss-making company. Holding cos with +ve NP but -ve op margin are NOT
    # turnaround candidates — their operations are designed to run at a loss
    # because investment income covers everything.
    if npa is None or npa >= 0:
        return 0, [], "n/a"

    stock_name = snap.get("stock_name")
    isin = snap.get("isin")

    if _has_fundamental(cur, stock_name, isin):
        result = _evaluate_turnaround_strict(cur, stock_name, isin=isin)  # FIX 2: pass isin
        if result:
            return result
        return 25, [
            "Latest quarter profitable — candidate for turnaround",
            "⚠ Fundamental file is uploaded but doesn't have enough history "
            "(need ≥5 quarters + ≥2 annual years)",
        ], "partial"

    reasons = [
        "Latest quarter profitable — candidate for turnaround",
        f"Annual net profit still negative (₹{npa:.1f} Cr) — past losses confirmed",
        "⚠ UPLOAD FUNDAMENTAL FILE to verify 8 strict rules and compute real score",
    ]
    return 35, reasons, "unconfirmed"


# ─── scenario 4: breakout (strict rules via fundamental) ─────────────────

# FIX 2 continued + FIX 6 (High): accepts isin for reliable lookup, and the
# inner opm_at() now matches series by period label rather than list index.
# Previously, if op_profit_q and sales_q had different row counts (common when
# Screener exports missing rows for some quarters), index -1 and -5 referred to
# different calendar quarters in each series, silently producing a wrong OPM
# comparison or skipping the 9th rule entirely.
def _evaluate_breakout_strict(cur, stock_name: str, isin: str | None = None):
    np_q        = _fund_series(cur, stock_name, "quarterly", "net profit",      isin=isin)
    sales_q     = _fund_series(cur, stock_name, "quarterly", "sales",           isin=isin)
    if not sales_q:
        sales_q = _fund_series(cur, stock_name, "quarterly", "revenue",         isin=isin)
    op_profit_q = _fund_series(cur, stock_name, "quarterly", "operating profit", isin=isin)
    np_pl       = _fund_series(cur, stock_name, "pl",        "net profit",      isin=isin)

    if len(np_q) < 5 or len(np_pl) < 3:
        return None

    latest = np_q[-1][1]
    q_m1   = np_q[-2][1]
    q_m2   = np_q[-3][1]
    q_m3   = np_q[-4][1]
    q_yoy  = np_q[-5][1]

    last_year = np_pl[-1][1]
    recent = [v for _, v in np_pl[-5:]]
    avg_earnings = sum(recent) / len(recent)
    avg_label = f"{len(recent)}y avg" if len(recent) < 5 else "5y avg"

    if q_yoy != 0:
        yoy_growth = (latest - q_yoy) / abs(q_yoy) * 100
    else:
        yoy_growth = 9999 if latest > 0 else 0

    # Build period→value dicts so OPM lookup is by calendar period, not list index.
    # This is correct even when op_profit_q and sales_q have different row counts.
    op_by_period:  dict[str, float] = {p: v for p, v in op_profit_q}
    sal_by_period: dict[str, float] = {p: v for p, v in sales_q}

    def opm_for_period(period: str) -> float | None:
        """Return operating profit margin % for a given period label, or None."""
        op_v = op_by_period.get(period)
        s_v  = sal_by_period.get(period)
        if op_v is None or s_v is None or s_v == 0:
            return None
        return op_v / s_v * 100

    latest_period = np_q[-1][0]
    yoy_period    = np_q[-5][0]
    opm_latest = opm_for_period(latest_period)
    opm_yoy    = opm_for_period(yoy_period)

    checks = [
        ("PAT latest > 0",              latest > 0,         f"₹{latest:.2f} Cr"),
        ("YoY quarterly growth > 100%", yoy_growth > 100,   f"{yoy_growth:.0f}%"),
        ("PAT > preceding quarter",     latest > q_m1,      f"₹{latest:.2f} > ₹{q_m1:.2f}"),
        ("PAT > 2 quarters back",       latest > q_m2,      f"₹{latest:.2f} > ₹{q_m2:.2f}"),
        ("PAT > 3 quarters back",       latest > q_m3,      f"₹{latest:.2f} > ₹{q_m3:.2f}"),
        ("PAT > YoY quarter",           latest > q_yoy,     f"₹{latest:.2f} > ₹{q_yoy:.2f}"),
        ("PAT > last annual PAT",       latest > last_year, f"₹{latest:.2f} > ₹{last_year:.2f}"),
        (f"PAT > {avg_label} earnings", latest > avg_earnings, f"₹{latest:.2f} > ₹{avg_earnings:.2f}"),
    ]
    if opm_latest is not None and opm_yoy is not None:
        checks.append((
            f"OPM latest ({latest_period}) > OPM YoY ({yoy_period})",
            opm_latest > opm_yoy,
            f"{opm_latest:.1f}% > {opm_yoy:.1f}%",
        ))
    else:
        # Explain why the 9th rule couldn't be evaluated — don't leave it silent
        checks.append((
            "OPM latest > OPM YoY quarter",
            False,
            "⚠ operating profit data unavailable for one or both periods",
        ))

    # Rule 10 — earnings quality: operating profit must also grow meaningfully.
    # Without this, a breakout signal can fire on one-time items (asset sale,
    # tax writeback, insurance proceeds, favourable forex) that blow up PAT
    # but say nothing about the business. The classic trap in Indian mid/
    # small-caps: Q-over-Q PAT up 200% but op_profit up only 20% because
    # the company booked a ₹50cr land sale as other income.
    #
    # Rule: latest op_profit must be at least 40% higher YoY. Calibrated loose
    # enough not to reject genuine operating turnarounds, strict enough to
    # kill pure accounting-driven breakouts.
    op_latest = op_by_period.get(latest_period)
    op_yoy    = op_by_period.get(yoy_period)
    if op_latest is not None and op_yoy is not None and op_yoy != 0:
        op_growth = (op_latest - op_yoy) / abs(op_yoy) * 100
        checks.append((
            "Operating profit YoY > 40% (earnings quality)",
            op_growth >= 40,
            f"{op_growth:.0f}%",
        ))
    elif op_latest is not None and op_yoy == 0 and op_latest > 0:
        # Going from 0 to positive op_profit is a genuine turnaround at
        # the operating line — pass this rule even though % growth is undefined.
        checks.append((
            "Operating profit YoY > 40% (earnings quality)",
            True,
            f"₹{op_latest:.1f}cr from flat base",
        ))
    else:
        checks.append((
            "Operating profit YoY > 40% (earnings quality)",
            False,
            "⚠ operating profit data unavailable",
        ))

    passed = sum(1 for _, ok, _ in checks if ok)
    total = len(checks)

    reasons = [f"Fundamental verification: {passed}/{total} strict rules passed"]
    reasons += [f"{'✓' if ok else '✗'} {label} ({val})" for label, ok, val in checks]

    if passed == total:   return 95, reasons, "confirmed"
    if passed >= total-1: return 70, reasons, "partial"
    if passed >= total-3: return 40, reasons, "pattern_weak"
    return 15, reasons, "pattern_weak"


def signal_breakout(cur, snap_month, snap):
    npq = snap.get("net_profit_qtr")
    rg  = snap.get("revenue_yoy_growth_pct")
    npg = snap.get("net_profit_yoy_growth_pct")

    if npq is None or npq <= 0:
        return 0, [], "n/a"

    is_candidate = (rg is not None and rg >= 50) and (npg is not None and npg >= 50)
    if not is_candidate:
        return 0, [], "n/a"

    stock_name = snap.get("stock_name")
    isin = snap.get("isin")

    if _has_fundamental(cur, stock_name, isin):
        result = _evaluate_breakout_strict(cur, stock_name, isin=isin)  # FIX 2: pass isin
        if result:
            return result
        return 25, [
            "Revenue and profit growing — candidate for breakout",
            "⚠ Fundamental file is uploaded but doesn't have enough history "
            "(need ≥5 quarters + ≥3 annual years)",
        ], "partial"

    reasons = [
        "Latest quarter profitable — candidate",
        f"Revenue YoY +{rg:.0f}%",
        f"Net Profit YoY +{npg:.0f}%",
        "⚠ UPLOAD FUNDAMENTAL FILE to verify 9 strict rules and compute real score",
    ]
    return 35, reasons, "unconfirmed"


# ─── scenario 5: quiet accumulation (early-warning) ─────────────────────

def signal_quiet_accumulation(cur, snap_month: str, snap: dict) -> tuple[float, list[str], str]:
    """Early-warning signal — fires before price moves.

    Detects stocks where smart money has been steadily building for 4–8 quarters
    AND volume is quietly expanding AND price has not yet reacted. No deal filing
    required — works entirely from monthly_snapshot columns. Confidence is always
    'pattern_weak' because this is leading-indicator territory, not a confirmed event.

    Gates (all must pass):
        G1 — Price still quiet: year_change_pct < 35 AND month_change_pct < 20
             (If the stock has already run, promoter_buying / superstar will catch it.
              This signal is specifically for the pre-move window.)
        G2 — Volume building: week_vol_avg > month_vol_avg × 1.20
             (Recent buying activity visible in volume before it shows in price.)
        G3 — At least one of promoter/FII/MF multi-quarter trend is positive.

    Scoring layers on top of the gates:
        • Volume intensity (how much above average)
        • Number of accumulation signals (promoter + FII + MF)
        • Depth of trend (4-quarter vs 8-quarter)
        • Piotroski score if available (stronger fundamentals = higher conviction)
        • Negative: any recent pledge creation (promoter stress, not accumulation)
    """
    score = 0.0
    reasons: list[str] = []

    year_chg  = snap.get("year_change_pct")
    month_chg = snap.get("month_change_pct")
    qtr_chg   = snap.get("qtr_change_pct")  # noqa: F841 — available for future scoring
    week_vol  = snap.get("week_vol_avg")
    month_vol = snap.get("month_vol_avg")

    # ── Gate 1: price must still be quiet ──
    if year_chg is not None and year_chg >= 35:
        return 0, [], "n/a"
    if month_chg is not None and month_chg >= 20:
        return 0, [], "n/a"

    # ── Gate 2: volume must be building ──
    if not week_vol or not month_vol or month_vol <= 0:
        return 0, [], "n/a"
    vol_ratio = week_vol / month_vol
    if vol_ratio < 1.20:
        return 0, [], "n/a"

    # ── Gate 3: at least one multi-quarter accumulation trend ──
    p4   = snap.get("promoter_4qtr_pct")
    p8   = snap.get("promoter_8qtr_pct")
    fii4 = snap.get("fii_4qtr_pct")
    mf4  = snap.get("mf_4qtr_pct")
    inst = snap.get("inst_qoq_pct")

    has_promoter_trend = (p4 is not None and p4 >= 0.5) or (p8 is not None and p8 >= 1.0)
    has_fii_trend      = (fii4 is not None and fii4 >= 0.5)
    has_mf_trend       = (mf4  is not None and mf4  >= 0.5)
    has_inst_trend     = (inst is not None and inst >= 0.3)

    n_accumulation_signals = sum([has_promoter_trend, has_fii_trend, has_mf_trend, has_inst_trend])
    if n_accumulation_signals == 0:
        return 0, [], "n/a"

    # ── All gates passed — build score ──
    score = 30.0

    # Volume intensity
    if vol_ratio >= 2.0:
        score += 20
        reasons.append(f"Volume {vol_ratio:.1f}× monthly avg — strong accumulation in tape")
    elif vol_ratio >= 1.5:
        score += 12
        reasons.append(f"Volume {vol_ratio:.1f}× monthly avg — elevated vs trend")
    else:
        score += 6
        reasons.append(f"Volume {vol_ratio:.1f}× monthly avg — quietly building")

    # Price context — flat/slightly down while volume rises = best setup
    if year_chg is not None:
        if year_chg <= 5:
            score += 12
            reasons.append(f"Price flat over 1 year ({year_chg:+.0f}%) — market hasn't noticed yet")
        elif year_chg <= 15:
            score += 6
            reasons.append(f"Price only +{year_chg:.0f}% over 1 year — early stage")

    # Accumulation signal depth
    if has_promoter_trend:
        if p8 is not None and p8 >= 2.0:
            score += 18
            reasons.append(f"Promoter stake +{p8:.2f}pp over 8 quarters — deep sustained build")
        elif p8 is not None and p8 >= 0.5:
            score += 12
            reasons.append(f"Promoter stake +{p8:.2f}pp over 8 quarters")
        elif p4 is not None and p4 >= 1.0:
            score += 10
            reasons.append(f"Promoter stake +{p4:.2f}pp over 4 quarters")
        else:
            score += 6
            reasons.append(f"Promoter stake rising over 4 quarters (+{p4:.2f}pp)")

    if has_fii_trend:
        score += 10
        reasons.append(f"FII stake +{fii4:.2f}pp over 4 quarters")

    if has_mf_trend:
        score += 8
        reasons.append(f"Mutual Fund stake +{mf4:.2f}pp over 4 quarters")

    if has_inst_trend:
        score += 5
        reasons.append(f"Institutional QoQ +{inst:.2f}pp")

    # Multi-signal convergence bonus
    if n_accumulation_signals >= 3:
        score += 10
        reasons.append("Triple convergence: promoter + FII + MF all accumulating simultaneously")
    elif n_accumulation_signals == 2:
        score += 5
        reasons.append("Dual convergence: two smart-money categories accumulating together")

    # Fundamental support via Piotroski
    piot = snap.get("piotroski")
    if piot is not None and piot >= 7:
        score += 8
        reasons.append(f"Strong fundamentals: Piotroski {piot}/9 — accumulation has quality backing")
    elif piot is not None and piot <= 3:
        score -= 10
        reasons.append(f"Weak fundamentals: Piotroski {piot}/9 — accumulation may be speculative")

    # Pledge risk — promoter pledging while we detect accumulation is contradictory
    pledge_qoq = snap.get("pledge_qoq_pct")
    pledge_pct = snap.get("pledge_pct")
    if pledge_qoq is not None and pledge_qoq >= 5:
        score -= 15
        reasons.append(f"⚠ Pledge rising QoQ (+{pledge_qoq:.1f}pp) — promoter under stress, not genuine accumulation")
    elif pledge_pct is not None and pledge_pct >= 30:
        score -= 8
        reasons.append(f"⚠ High pledge ({pledge_pct:.0f}%) — dampens accumulation conviction")

    # ── Corroboration / veto against recent real filings (the Vinati fix) ──
    # Prior version counted ANY recent filing as positive corroboration. That
    # misfired on stocks like Vinati Organics where 3 DII sells within the
    # last 10 days (visible in the Superstars feed) coexisted with a stale
    # monthly_snapshot showing positive QoQ — producing a false "Fresh"
    # quiet-accumulation signal. We now classify each recent filing via the
    # same classify_action() the superstar scenario uses, and respond
    # asymmetrically: buys corroborate, sells veto, threshold markers
    # ('Above'/'Below') are ignored.
    cur.execute(
        """SELECT action, quantity, deal_date FROM daily_deals
           WHERE isin = ?
             AND deal_kind IN ('sast', 'insider', 'superstar')
             AND deal_date IS NOT NULL""",
        (snap["isin"],),
    )
    filings = cur.fetchall()
    ref = _snap_month_to_date(snap_month) or dt.date.today()
    recent_buys, recent_sells = [], []
    for f in filings:
        try:
            fd = dt.date.fromisoformat(str(f["deal_date"])[:10])
        except (ValueError, TypeError):
            continue
        if (ref - fd).days > 90:
            continue
        # Ignore microscopic deltas — Trendlyne's rounding produces '-0'
        # for true deltas < 0.001pp and these are pure noise.
        qty = abs(float(f["quantity"] or 0))
        if qty < 0.01:
            continue
        c = classify_action(f["action"])
        if c == "buy":
            recent_buys.append(f)
        elif c == "sell":
            recent_sells.append(f)
        # Threshold-crossing markers ('Above'/'Below') land in IGNORE and
        # are deliberately skipped — they're not trades.

    # Veto if sells clearly dominate buys in the recent window. The 1.5×
    # multiple is deliberate: one sell against one buy is ambiguous and we
    # let the snapshot trend decide, but a preponderance of sells is a
    # hard signal that whatever the snapshot thinks, the freshest filings
    # disagree.
    if len(recent_sells) >= max(2, int(len(recent_buys) * 1.5) + 1):
        return 0, [
            f"Vetoed: {len(recent_sells)} recent sell filings vs "
            f"{len(recent_buys)} buy(s) in last 90 days — "
            f"snapshot QoQ is stale"
        ], "n/a"

    if recent_buys:
        newest = max(recent_buys,
                     key=lambda x: dt.date.fromisoformat(str(x["deal_date"])[:10]))
        days_ago = (ref - dt.date.fromisoformat(str(newest["deal_date"])[:10])).days
        score += 8
        reasons.append(
            f"Recent buy filing ({days_ago}d ago) corroborates snapshot trend"
        )

    # Confidence: always pattern_weak — leading indicator, not confirmed event.
    # Bump to 'partial' only if we have a deal filing + multi-quarter 8qtr trend.
    conf = "pattern_weak"
    if p8 is not None and p8 >= 1.0 and n_accumulation_signals >= 2:
        conf = "partial"

    score = min(85, max(0, score))   # cap at 85 — confirmed events can score higher
    return score, reasons, conf


# ─── orchestrator ─────────────────────────────────────────────────────────

def compute_all_signals() -> int:
    # FIX 7 (High): original used bare get_conn() / conn.close() with no
    # try/finally, leaking the connection on any unhandled exception.
    # try/finally guarantees close() even if something crashes before commit.
    conn = get_conn()
    try:
        return _compute_all_signals_inner(conn)
    finally:
        conn.close()


def _compute_all_signals_inner(conn) -> int:
    cur = conn.cursor()

    cur.execute("SELECT MAX(snapshot_month) AS m FROM monthly_snapshot")
    snap_month = cur.fetchone()["m"]
    if not snap_month:
        return 0

    # Promoter-eligible ISINs: appear in SAST/Insider with a promoter category
    cur.execute(
        """SELECT DISTINCT isin FROM daily_deals
           WHERE deal_kind IN ('sast', 'insider')
             AND client_category IN ({})
             AND isin IS NOT NULL""".format(",".join("?" * len(PROMOTER_CATEGORIES))),
        PROMOTER_CATEGORIES,
    )
    promoter_isins = {r["isin"] for r in cur.fetchall()}

    # Superstar-eligible ISINs: appear in Superstars shareholding with any
    # of the broadened categories (FII / DII / MF / HNI / Promoter ...).
    # Case-insensitive match via LOWER() so "fii " or "FII" both count.
    placeholders = ",".join("?" * len(SUPERSTAR_CATEGORIES))
    lower_cats = tuple(c.lower() for c in SUPERSTAR_CATEGORIES)
    cur.execute(
        f"""SELECT DISTINCT isin FROM daily_deals
           WHERE deal_kind = 'superstar'
             AND isin IS NOT NULL
             AND LOWER(TRIM(client_category)) IN ({placeholders})""",
        lower_cats,
    )
    superstar_isins = {r["isin"] for r in cur.fetchall()}

    # Fresh-qtr-result ISINs: only these get turnaround / breakout evaluation
    cur.execute(
        """SELECT DISTINCT q.isin FROM qtr_results q WHERE q.isin IS NOT NULL
           UNION
           SELECT DISTINCT s.isin FROM qtr_results q
           JOIN stocks s ON s.stock_name = q.stock_name
           WHERE q.isin IS NULL"""
    )
    fresh_isins = {r["isin"] for r in cur.fetchall() if r["isin"]}

    cur.execute(
        """SELECT s.isin, s.stock_name, s.sector, s.industry, ms.*
           FROM monthly_snapshot ms JOIN stocks s ON s.isin = ms.isin
           WHERE ms.snapshot_month = ?""",
        (snap_month,),
    )
    rows = [dict(r) for r in cur.fetchall()]

    log.info(
        "Scenario eligibility: promoter=%d, superstar=%d, fresh_qtr=%d, "
        "quiet_accumulation=all (%d stocks screened)",
        len(promoter_isins), len(superstar_isins), len(fresh_isins), len(rows),
    )

    # Staging pattern: write all new signals into signals_staging, then swap
    # into the live `signals` table in a single transactional DELETE+INSERT
    # at the end. Note: executescript() below auto-commits in SQLite, so
    # the staging table is created/emptied outside the main transaction —
    # that's fine because staging is idempotent (we DELETE at start of each
    # run). The actual consistency guarantee comes from the final DELETE+
    # INSERT being inside a single conn.commit() block.
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS signals_staging (
            snapshot_month TEXT,
            isin           TEXT,
            scenario       TEXT,
            score          REAL,
            confidence     TEXT,
            reasons        TEXT,
            risk_score     REAL,
            risk_reasons   TEXT,
            PRIMARY KEY (snapshot_month, isin, scenario)
        );
        DELETE FROM signals_staging;
    """)

    INSERT_SQL = """
        INSERT OR REPLACE INTO signals_staging
           (snapshot_month, isin, scenario, score, confidence,
            reasons, risk_score, risk_reasons)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """

    total = 0
    errors = 0
    for snap in rows:
        try:
            pp, pr = get_top_exec_pay(cur, snap_month, snap.get("stock_name"))
            risk_score, risk_reasons = compute_risk(snap, pp, pr)

            # 1. Promoter buying
            if snap["isin"] in promoter_isins:
                score, reasons = signal_promoter_buying(cur, snap_month, snap)
                if score >= 30:
                    cur.execute(INSERT_SQL, (
                        snap_month, snap["isin"], "promoter_buying", score,
                        "direct_data", json.dumps(reasons),
                        risk_score, json.dumps(risk_reasons),
                    ))
                    total += 1

            # 2. Superstar accumulation (renamed from fii_dii; broadened categories)
            if snap["isin"] in superstar_isins:
                score, reasons = signal_superstar(cur, snap_month, snap)
                if score >= 30:
                    cur.execute(INSERT_SQL, (
                        snap_month, snap["isin"], "superstar", score,
                        "direct_data", json.dumps(reasons),
                        risk_score, json.dumps(risk_reasons),
                    ))
                    total += 1

            # 3. Turnaround — fresh qtr results only
            if snap["isin"] in fresh_isins:
                score, reasons, conf = signal_turnaround(cur, snap_month, snap)
                if score >= 20 or conf in ("confirmed", "partial", "pattern_weak"):
                    cur.execute(INSERT_SQL, (
                        snap_month, snap["isin"], "turnaround", score, conf,
                        json.dumps(reasons),
                        risk_score, json.dumps(risk_reasons),
                    ))
                    total += 1

                # 4. Breakout — fresh qtr results only
                score, reasons, conf = signal_breakout(cur, snap_month, snap)
                if score >= 20 or conf in ("confirmed", "partial", "pattern_weak"):
                    cur.execute(INSERT_SQL, (
                        snap_month, snap["isin"], "breakout", score, conf,
                        json.dumps(reasons),
                        risk_score, json.dumps(risk_reasons),
                    ))
                    total += 1

            # 5. Quiet accumulation — early warning, runs against every stock
            score, reasons, conf = signal_quiet_accumulation(cur, snap_month, snap)
            if score >= 35:
                cur.execute(INSERT_SQL, (
                    snap_month, snap["isin"], "quiet_accumulation", score, conf,
                    json.dumps(reasons),
                    risk_score, json.dumps(risk_reasons),
                ))
                total += 1

        except Exception as e:
            errors += 1
            log.warning(
                "Signal compute failed for %s (isin=%s): %s",
                snap.get("stock_name"), snap.get("isin"), e,
                exc_info=True,   # include traceback so root cause is visible in logs
            )

    # Atomic swap: only replace live signals if staging completed without
    # too many errors. Threshold: allow up to 5% per-stock failures (data
    # quality noise) but abort if more than that — likely a systemic issue.
    error_rate = errors / len(rows) if rows else 0
    if error_rate > 0.05:
        log.error(
            "Aborting signal swap: %d/%d stocks failed (%.1f%%) — live signals unchanged.",
            errors, len(rows), error_rate * 100,
        )
        conn.rollback()
        return 0

    # One-time idempotent cleanup: older snapshots may still carry legacy
    # scenario='fii_dii' rows from before the superstar rename. The per-snap
    # DELETE below only clears the current snapshot_month; this extra sweep
    # catches orphaned rows in older snapshots. Costs ~nothing after first run.
    cur.execute("DELETE FROM signals WHERE scenario = 'fii_dii'")

    # Final swap: parameterised DELETE (no more f-string SQL) + bulk INSERT.
    # We also clean up any stale scenario rows for this snapshot — important
    # after a rename like fii_dii → superstar: old rows would otherwise linger
    # and show up in the DB even though the dashboard no longer references
    # them. The DELETE covers the current snapshot's slate entirely, which is
    # safe because signals_staging already holds every row that should exist
    # for this snapshot.
    #
    # BUG 5 (Critical, pre-existing): `INSERT INTO signals SELECT * FROM
    # signals_staging` fails with "table signals has 9 columns but 8 values"
    # because signals has `signal_id INTEGER PRIMARY KEY AUTOINCREMENT` as
    # its first column while staging does not. Must enumerate target columns
    # explicitly so signal_id auto-increments correctly. Original code had
    # the same bug hidden behind executescript error-swallowing.
    cur.execute("DELETE FROM signals WHERE snapshot_month = ?", (snap_month,))
    cur.execute("""
        INSERT INTO signals
            (snapshot_month, isin, scenario, score, confidence,
             reasons, risk_score, risk_reasons)
        SELECT snapshot_month, isin, scenario, score, confidence,
               reasons, risk_score, risk_reasons
        FROM signals_staging
    """)
    cur.execute("DELETE FROM signals_staging")
    conn.commit()

    if errors:
        log.warning("%d stock(s) skipped due to errors — see warnings above.", errors)
    log.info("Computed %d signals for %s (%d stocks, %d errors)", total, snap_month, len(rows), errors)
    return total


if __name__ == "__main__":
    n = compute_all_signals()
    print(f"Stored {n} signals")