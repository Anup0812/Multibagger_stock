"""Flask app for the Multibagger detection tool.

Routes:
    /                       -> dashboard with three scenario sections
    /scenario/<name>        -> full sortable list for one scenario
    /stock/<isin>           -> deep-dive page for a single stock
    /case-study             -> Force Motors walkthrough
    /refresh                -> POST: re-walk /data and re-ingest changed files
    /upload-fundamental     -> POST: receive a Screener xlsx for a stock
    /api/search?q=...       -> JSON stock search
"""
from __future__ import annotations
import os
import json
import datetime as dt
from flask import (
    Flask, render_template, request, redirect, url_for, jsonify, flash, abort
)
from werkzeug.utils import secure_filename

from db import init_db, get_conn
from ingest import refresh as ingest_refresh, parse_fundamental, register_file, sha256
from matching import normalize, find_isin, filename_to_query, add_alias
from superstar_followed import get_superstar_purchases, load_followed_names

app = Flask(__name__)
app.config["SECRET_KEY"] = "multibagger-dev-key"
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024  # 25 MB upload cap

DATA_ROOT = os.path.join(os.path.dirname(__file__), "data")
FUNDAMENTAL_DIR = os.path.join(DATA_ROOT, "fundamental")

SCENARIO_LABELS = {
    "promoter_buying": "Promoter Accumulation",
    "superstar": "Superstar Accumulation",
    "turnaround": "Loss → Profit Turnaround",
    "breakout": "Flat → Doubling Breakout",
    "quiet_accumulation": "Quiet Accumulation ⚡",
}
SCENARIO_TAGLINES = {
    "promoter_buying": "Stocks where promoters filed SAST / Insider disclosures showing actual acquisitions with SEBI. Only shows stocks present in deal files — shareholding deltas alone are not enough. Score rewards acquisitions, penalises disposals. Now includes deal recency bonus/penalty and multi-quarter holding trend.",
    "superstar": "Stocks where smart money is accumulating, per the Superstars shareholding feed. Tracks FII, DII, MF, HNI (big-shark individuals like Jhunjhunwala / Kacholia / Kedia) and Promoters — all from the same feed. Buys drive the score up, sells pull it down, same formula shape as promoter. Includes deal recency and multi-quarter FII/MF trend overlays.",
    "turnaround": "Companies with fresh quarterly results showing loss-to-profit swing. Real score is computed ONLY when the per-stock fundamental file is uploaded — 8 strict rules across 5 quarters + 2 annual years. Without it you just see 'Upload fundamental to score'.",
    "breakout": "Companies with fresh quarterly results showing strong growth. Real score is computed ONLY when the per-stock fundamental file is uploaded — 9 strict rules including PAT beating 5-year average earnings and OPM expansion. Without it you just see 'Upload fundamental to score'.",
    "quiet_accumulation": "Early-warning signal — fires BEFORE price moves. Detects stocks where promoters, FIIs, or mutual funds have been quietly building stakes over 4–8 quarters while volume rises but price stays flat. No deal filing required. Confidence is always pattern_weak or partial — treat as a watchlist filter, not a confirmed event. Cross-check against promoter_buying or superstar before acting.",
}


# ─── filters & helpers ────────────────────────────────────────────────────

@app.template_filter("inr")
def inr_filter(v):
    if v is None:
        return "—"
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "—"
    if abs(v) >= 100000:
        return f"₹{v/100000:.2f} L Cr"
    if abs(v) >= 1000:
        return f"₹{v/1000:.2f} K Cr"
    return f"₹{v:,.1f} Cr"


@app.template_filter("pct")
def pct_filter(v, decimals=1):
    if v is None:
        return "—"
    try:
        return f"{float(v):+.{decimals}f}%"
    except (TypeError, ValueError):
        return "—"


@app.template_filter("num")
def num_filter(v, decimals=2):
    if v is None:
        return "—"
    try:
        return f"{float(v):,.{decimals}f}"
    except (TypeError, ValueError):
        return "—"


@app.template_filter("loadjson")
def loadjson_filter(v):
    if not v:
        return []
    try:
        return json.loads(v)
    except (json.JSONDecodeError, TypeError):
        return []


# ─── routes ───────────────────────────────────────────────────────────────

@app.route("/")
def dashboard():
    conn = get_conn()
    cur = conn.cursor()

    cur.execute("SELECT MAX(snapshot_month) AS m FROM monthly_snapshot")
    snap_month = (cur.fetchone() or {})["m"]

    # ── Dashboard filters ──
    # Three soft gates (liquidity, pledge, trend) applied at display time.
    # Applied here — not in signal scoring — so the DB still carries every
    # signal for research / auditability, while the default dashboard view
    # shows only tradeable, low-risk, trend-aligned opportunities.
    #
    # `show_illiquid` is a user toggle (?illiquid=1 query param). Off by
    # default because illiquid smallcaps are the biggest gap between
    # paper returns and live returns for Indian retail. Even a single
    # lakh of real buying in an ₹8L/day stock moves the price 4-5%.
    show_illiquid = request.args.get("illiquid") == "1"
    LIQ_THRESHOLD_INR = 2_00_00_000      # ₹2 crore median daily traded value
    PLEDGE_HIGH       = 25.0              # >25% pledge = structural risk
    PLEDGE_CRITICAL   = 50.0              # >50% pledge = cap score hard
    TREND_MARGIN      = 0.90              # price must be ≥ 90% of 200DMA

    def apply_filters(row: dict) -> dict:
        """Annotate a signal row with filter badges + effective score.

        Rather than dropping rows, we tag them. Liquidity drop is the only
        hard exclusion (and only when show_illiquid=False); the rest add
        warnings and score adjustments so the user can see WHY a score was
        penalised rather than just missing information.
        """
        badges: list[str] = []

        # Liquidity: median daily traded value in INR. Prefer month_vol_avg
        # because it's more stable than week_vol_avg (which can spike on a
        # single deal announcement day). Multiply by price to get ₹ value.
        mvol = row.get("month_vol_avg") or 0
        px   = row.get("current_price") or 0
        daily_value_inr = mvol * px
        row["daily_value_inr"] = daily_value_inr
        if daily_value_inr and daily_value_inr < LIQ_THRESHOLD_INR:
            badges.append("illiquid")

        # Pledge: above 25% is a material risk flag, above 50% caps score.
        pledge = row.get("pledge_pct") or 0
        if pledge >= PLEDGE_CRITICAL:
            badges.append("pledge_critical")
            row["score"] = min(row.get("score") or 0, 30)
        elif pledge >= PLEDGE_HIGH:
            badges.append("pledge_high")
            # Soft: cap at 50 for the dashboard-level score; DB value intact.
            row["score"] = min(row.get("score") or 0, 50)

        # 200-DMA trend: stocks well below the 200DMA are usually falling-
        # knife situations where smart money is averaging down — a genuine
        # accumulation stock should at least be within 10% of the 200DMA.
        sma200 = row.get("sma200")
        price  = row.get("current_price")
        if sma200 and price and sma200 > 0:
            ratio = price / sma200
            if ratio < TREND_MARGIN:
                badges.append("below_200dma")
                # Soft adjust: subtract up to 15 points the further below
                # (linear between 0.90 and 0.60).
                penalty = min(15, max(0, (TREND_MARGIN - ratio) * 100))
                row["score"] = max(0, (row.get("score") or 0) - penalty)

        row["dashboard_badges"] = badges
        return row

    # Pull snapshot columns we need for the filters along with signal rows.
    # The extra LEFT JOIN fields (pledge_pct, sma200, month_vol_avg) are
    # all already in monthly_snapshot — no schema changes.
    SECTION_QUERY = """
        SELECT sg.*, s.stock_name, s.sector, ms.market_cap, ms.current_price,
               ms.year_change_pct, ms.pe_ttm, ms.piotroski,
               ms.pledge_pct, ms.sma200, ms.month_vol_avg,
               mc.classification AS market_reaction,
               mc.reaction_score AS market_score,
               mc.three_month_change_pct AS mc_3m,
               mc.since_result_pct AS mc_since_result,
               mc.pct_from_52w_high AS mc_from_high
        FROM signals sg
        JOIN stocks s ON s.isin = sg.isin
        LEFT JOIN monthly_snapshot ms ON ms.isin = sg.isin
                                     AND ms.snapshot_month = sg.snapshot_month
        LEFT JOIN market_checks mc ON mc.isin = sg.isin
        WHERE sg.scenario = ? AND sg.snapshot_month = ?
        ORDER BY sg.score DESC, sg.risk_score ASC
    """
    # We pull more than 8 per scenario because the filters may drop some —
    # we want the final display to still have ~8 rows where possible.
    FETCH_LIMIT_PER_SCENARIO = 40

    sections = {}
    for scenario in SCENARIO_LABELS:
        cur.execute(SECTION_QUERY + " LIMIT ?",
                    (scenario, snap_month, FETCH_LIMIT_PER_SCENARIO))
        rows = [apply_filters(dict(r)) for r in cur.fetchall()]
        if not show_illiquid:
            rows = [r for r in rows if "illiquid" not in r["dashboard_badges"]]
        # Re-sort by (now-adjusted) score — the filter pass may have
        # pushed a lower-original-score row above a penalised higher one.
        rows.sort(key=lambda r: (-(r.get("score") or 0), r.get("risk_score") or 0))
        sections[scenario] = rows[:8]

    # ── Corroborated signals (multi-scenario convergence) ──
    # Stocks with 2+ scenario hits at the same snapshot tend to have
    # markedly higher follow-through than any single scenario alone. We
    # surface them in a dedicated top section ordered by combined score,
    # with each contributing scenario clearly listed so the user sees
    # the basis for convergence at a glance.
    cur.execute(
        """SELECT sg.isin, s.stock_name, s.sector,
                  COUNT(*) AS n_scenarios,
                  SUM(sg.score) AS combined_score,
                  AVG(sg.risk_score) AS avg_risk,
                  GROUP_CONCAT(sg.scenario || ':' || CAST(sg.score AS INTEGER), '|') AS breakdown,
                  ms.market_cap, ms.current_price, ms.year_change_pct, ms.pe_ttm,
                  ms.pledge_pct, ms.sma200, ms.month_vol_avg,
                  mc.classification AS market_reaction,
                  mc.three_month_change_pct AS mc_3m
           FROM signals sg
           JOIN stocks s ON s.isin = sg.isin
           LEFT JOIN monthly_snapshot ms ON ms.isin = sg.isin
                                        AND ms.snapshot_month = sg.snapshot_month
           LEFT JOIN market_checks mc ON mc.isin = sg.isin
           WHERE sg.snapshot_month = ?
             AND sg.scenario IN ('promoter_buying','superstar','turnaround','breakout')
           GROUP BY sg.isin
           HAVING n_scenarios >= 2 AND combined_score >= 150
           ORDER BY n_scenarios DESC, combined_score DESC
           LIMIT 40""",
        (snap_month,),
    )
    corroborated_raw = [dict(r) for r in cur.fetchall()]
    corroborated = []
    for r in corroborated_raw:
        # Parse the GROUP_CONCAT payload into a structured list for the
        # template — keeps Jinja simple and lets us style each scenario tag
        # separately without string-splitting in the view layer.
        r["scenarios"] = []
        for pair in (r.get("breakdown") or "").split("|"):
            if ":" in pair:
                name, score = pair.split(":", 1)
                try:
                    r["scenarios"].append((name, int(score)))
                except ValueError:
                    pass
        # Apply the same filter pass so an illiquid multi-signal stock
        # still gets hidden under the default view. Note we don't want to
        # mangle combined_score via the pledge cap (it's already a sum),
        # so we just carry the badges for display and skip the score edits.
        r["dashboard_badges"] = []
        mvol = r.get("month_vol_avg") or 0
        px = r.get("current_price") or 0
        r["daily_value_inr"] = mvol * px
        if r["daily_value_inr"] and r["daily_value_inr"] < LIQ_THRESHOLD_INR:
            r["dashboard_badges"].append("illiquid")
        pl = r.get("pledge_pct") or 0
        if pl >= PLEDGE_CRITICAL:
            r["dashboard_badges"].append("pledge_critical")
        elif pl >= PLEDGE_HIGH:
            r["dashboard_badges"].append("pledge_high")
        sma = r.get("sma200")
        pr  = r.get("current_price")
        if sma and pr and sma > 0 and pr / sma < TREND_MARGIN:
            r["dashboard_badges"].append("below_200dma")
        corroborated.append(r)
    if not show_illiquid:
        corroborated = [r for r in corroborated
                        if "illiquid" not in r["dashboard_badges"]]
    corroborated = corroborated[:10]

    # Counts for badges (unchanged)
    cur.execute(
        """SELECT scenario, confidence, COUNT(*) AS n FROM signals
           WHERE snapshot_month = ? GROUP BY scenario, confidence""",
        (snap_month,),
    )
    counts = {}
    for r in cur.fetchall():
        counts.setdefault(r["scenario"], {"confirmed": 0, "unconfirmed": 0, "total": 0})
        if r["confidence"] == "confirmed":
            counts[r["scenario"]]["confirmed"] += r["n"]
        else:
            counts[r["scenario"]]["unconfirmed"] += r["n"]
        counts[r["scenario"]]["total"] += r["n"]

    # File registry summary (unchanged)
    cur.execute(
        """SELECT file_kind, COUNT(*) AS n, SUM(rows_added) AS rows, MAX(ingested_at) AS last
           FROM file_registry GROUP BY file_kind ORDER BY file_kind"""
    )
    files_summary = [dict(r) for r in cur.fetchall()]

    # Fundamental file count (unchanged)
    cur.execute("SELECT COUNT(DISTINCT stock_name) AS n FROM fundamentals_long")
    n_fundamentals = (cur.fetchone() or {})["n"] or 0

    # Followed Superstars — copycat investing section. The dashboard shows
    # a compact summary (total followed names + total purchases found);
    # the dedicated /superstar-followed page renders the full breakdown
    # per investor. Loading is lazy: we only count, not query, on the
    # main dashboard so we don't slow it down for users who don't follow
    # any names. The full-page route does the heavy lifting.
    followed_names = load_followed_names()
    followed_summary = None
    if followed_names:
        # One quick aggregate query rather than calling get_superstar_purchases —
        # we just need counts here, not the per-row detail.
        followed_summary = {
            "n_names": len(followed_names),
            "names_preview": followed_names[:5],
        }

    conn.close()
    return render_template(
        "dashboard.html",
        snap_month=snap_month,
        sections=sections,
        corroborated=corroborated,
        show_illiquid=show_illiquid,
        labels=SCENARIO_LABELS,
        taglines=SCENARIO_TAGLINES,
        counts=counts,
        files_summary=files_summary,
        n_fundamentals=n_fundamentals,
        followed_summary=followed_summary,
    )


@app.route("/superstar-followed")
def superstar_followed_route():
    """Copycat investing dashboard — one section per followed superstar.

    Reads `data/superstar_followed.txt` line-by-line, fuzzy-matches each
    name against historical client_name strings in daily_deals, and
    renders a section per investor with their recent buys. Adding /
    removing a line from the txt file changes the page on next refresh —
    no restart, no DB migration.
    """
    conn = get_conn()
    sections = get_superstar_purchases(conn, max_per_star=50, days_lookback=365)
    # If file is missing / empty, get_superstar_purchases returns []. We
    # still render the page (with a helpful empty state) rather than 404
    # so the user can see the instructions for setting it up.
    file_exists = bool(load_followed_names())
    conn.close()
    return render_template(
        "superstar_followed.html",
        sections=sections,
        file_exists=file_exists,
    )


@app.route("/scenario/<name>")
def scenario(name):
    if name not in SCENARIO_LABELS:
        abort(404)
    sort = request.args.get("sort", "score")
    risk_filter = request.args.get("risk", "all")  # all | low | high
    conf_filter = request.args.get("conf", "all")  # all | confirmed | unconfirmed
    sector_filter = request.args.get("sector")
    market_filter = request.args.get("market", "all")  # all | fresh | running | extended | exhausted | unchecked

    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT MAX(snapshot_month) AS m FROM signals WHERE scenario = ?", (name,))
    snap_month = (cur.fetchone() or {})["m"]

    sql = """SELECT sg.*, s.stock_name, s.sector, s.industry, ms.market_cap,
                    ms.current_price, ms.year_change_pct, ms.pe_ttm, ms.piotroski,
                    ms.promoter_pct, ms.pledge_pct,
                    mc.classification AS market_reaction,
                    mc.reaction_score AS market_score,
                    mc.three_month_change_pct AS mc_3m,
                    mc.since_result_pct AS mc_since_result,
                    mc.pct_from_52w_high AS mc_from_high
             FROM signals sg
             JOIN stocks s ON s.isin = sg.isin
             LEFT JOIN monthly_snapshot ms ON ms.isin = sg.isin AND ms.snapshot_month = sg.snapshot_month
             LEFT JOIN market_checks mc ON mc.isin = sg.isin
             WHERE sg.scenario = ? AND sg.snapshot_month = ?"""
    params = [name, snap_month]
    if risk_filter == "low":
        sql += " AND sg.risk_score < 25"
    elif risk_filter == "high":
        sql += " AND sg.risk_score >= 50"
    if conf_filter != "all":
        sql += " AND sg.confidence = ?"
        params.append(conf_filter)
    if sector_filter:
        sql += " AND s.sector = ?"
        params.append(sector_filter)
    if market_filter == "unchecked":
        sql += " AND mc.classification IS NULL"
    elif market_filter != "all":
        sql += " AND mc.classification = ?"
        params.append(market_filter)

    sort_map = {
        "score": "sg.score DESC",
        "risk": "sg.risk_score ASC",
        "mcap": "ms.market_cap DESC",
        "year": "ms.year_change_pct DESC",
        "market": "mc.reaction_score DESC NULLS LAST",
    }
    sql += " ORDER BY " + sort_map.get(sort, "sg.score DESC")
    sql += " LIMIT 200"

    cur.execute(sql, params)
    rows = [dict(r) for r in cur.fetchall()]

    cur.execute(
        """SELECT DISTINCT s.sector FROM signals sg JOIN stocks s ON s.isin = sg.isin
           WHERE sg.scenario = ? AND sg.snapshot_month = ? AND s.sector IS NOT NULL
           ORDER BY s.sector""",
        (name, snap_month),
    )
    sectors = [r["sector"] for r in cur.fetchall()]
    conn.close()
    return render_template(
        "scenario.html",
        name=name,
        label=SCENARIO_LABELS[name],
        tagline=SCENARIO_TAGLINES[name],
        rows=rows,
        sectors=sectors,
        sort=sort,
        risk_filter=risk_filter,
        conf_filter=conf_filter,
        sector_filter=sector_filter,
        market_filter=market_filter,
        snap_month=snap_month,
    )


@app.route("/stock/<isin>")
def stock(isin):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT * FROM stocks WHERE isin = ?", (isin,))
    s = cur.fetchone()
    if not s:
        abort(404)
    s = dict(s)

    cur.execute(
        """SELECT * FROM monthly_snapshot WHERE isin = ?
           ORDER BY snapshot_month DESC""",
        (isin,),
    )
    snaps = [dict(r) for r in cur.fetchall()]
    latest = snaps[0] if snaps else None

    cur.execute(
        """SELECT * FROM signals WHERE isin = ? ORDER BY score DESC""",
        (isin,),
    )
    sigs = [dict(r) for r in cur.fetchall()]

    cur.execute(
        """SELECT * FROM daily_deals WHERE isin = ? ORDER BY deal_date DESC LIMIT 50""",
        (isin,),
    )
    deals = [dict(r) for r in cur.fetchall()]

    cur.execute(
        """SELECT * FROM qtr_results WHERE isin = ? ORDER BY result_date DESC LIMIT 5""",
        (isin,),
    )
    qresults = [dict(r) for r in cur.fetchall()]

    cur.execute(
        """SELECT * FROM salary_snapshots WHERE company = ? ORDER BY remuneration_lakhs DESC LIMIT 10""",
        (s["stock_name"],),
    )
    salaries = [dict(r) for r in cur.fetchall()]

    # Fundamental data (if available)
    cur.execute(
        """SELECT statement, line_item, period, value, source_file FROM fundamentals_long
           WHERE stock_name = ? OR isin = ?""",
        (s["stock_name"], isin),
    )
    fund_rows = [dict(r) for r in cur.fetchall()]
    fund_pivot = _pivot_fundamentals(fund_rows)
    has_fundamental = len(fund_rows) > 0

    # Provenance: which file did this come from? + sheet stats
    fund_source = None
    if has_fundamental:
        from signals import _period_sort_key as _psk
        source_files = sorted({r["source_file"] for r in fund_rows if r.get("source_file")})
        # Periods & line items per statement
        stmt_stats = {}
        for stmt in ("quarterly", "pl", "balance_sheet", "cash_flow"):
            periods = sorted({r["period"] for r in fund_rows if r["statement"] == stmt and r["period"]},
                             key=lambda p: _psk(p))
            items = len({r["line_item"] for r in fund_rows if r["statement"] == stmt})
            if periods:
                stmt_stats[stmt] = {
                    "periods": periods,
                    "first": periods[0],
                    "last": periods[-1],
                    "count": len(periods),
                    "items": items,
                }

        # File registry metadata (ingested_at, rows_added)
        file_meta = []
        for fname in source_files:
            cur.execute(
                """SELECT filepath, ingested_at, rows_added, size_bytes FROM file_registry
                   WHERE filepath LIKE ? AND file_kind = 'fundamental'
                   ORDER BY ingested_at DESC LIMIT 1""",
                (f"%{fname}",),
            )
            fm = cur.fetchone()
            if fm:
                file_meta.append(dict(fm))
            else:
                file_meta.append({"filepath": fname, "ingested_at": None,
                                  "rows_added": None, "size_bytes": None})

        fund_source = {
            "files": source_files,
            "file_meta": file_meta,
            "stmt_stats": stmt_stats,
        }

    # Quality checklist (only runs when fundamental data is available)
    quality_result = None
    fraud_result = None
    if has_fundamental:
        from quality import evaluate_quality
        from fraud import evaluate_fraud
        # Need the stock_name that appears in fundamentals_long (may differ slightly from stocks.stock_name)
        fund_stock_name = source_files[0] if False else None
        cur.execute("SELECT DISTINCT stock_name FROM fundamentals_long WHERE isin = ? LIMIT 1", (isin,))
        fr = cur.fetchone()
        fund_stock_name = fr["stock_name"] if fr else s["stock_name"]
        quality_result = evaluate_quality(cur, fund_stock_name, latest, isin=isin)
        fraud_result = evaluate_fraud(cur, fund_stock_name, isin=isin)

    # Market reaction (Yahoo Finance)
    cur.execute("SELECT * FROM market_checks WHERE isin = ?", (isin,))
    mc = cur.fetchone()
    market = dict(mc) if mc else None

    # Strategy-tracking entry price (set by ingest when this stock first
    # appeared in block_deal or qtr_result). Growth since entry is computed
    # against the most recent market_check price so it stays consistent
    # with what the Market section shows. When either price is missing we
    # fall through and the template shows '—'.
    cur.execute("SELECT * FROM signal_tracking WHERE isin = ?", (isin,))
    tr = cur.fetchone()
    tracking = dict(tr) if tr else None
    if tracking and market and tracking.get("entry_price") and market.get("current_price"):
        entry = float(tracking["entry_price"])
        curr = float(market["current_price"])
        if entry > 0:
            tracking["growth_pct"] = (curr - entry) / entry * 100.0

    conn.close()
    return render_template(
        "stock.html",
        s=s, latest=latest, snaps=snaps, sigs=sigs, deals=deals,
        qresults=qresults, salaries=salaries,
        has_fundamental=has_fundamental,
        fund_pivot=fund_pivot,
        fund_source=fund_source,
        quality=quality_result,
        fraud=fraud_result,
        market=market,
        tracking=tracking,
        scenario_labels=SCENARIO_LABELS,
    )


def _pivot_fundamentals(rows):
    """Group fundamentals_long rows into {statement: {line_item: {period: value}}}."""
    from signals import _period_sort_key
    out = {}
    for r in rows:
        out.setdefault(r["statement"], {}).setdefault(r["line_item"], {})[r["period"]] = r["value"]
    # Order periods chronologically per statement
    ordered = {}
    for stmt, items in out.items():
        all_periods = set()
        for li, periods in items.items():
            all_periods.update(periods.keys())
        sorted_periods = sorted(all_periods, key=_period_sort_key)
        ordered[stmt] = {"periods": sorted_periods, "items": items}
    return ordered


@app.route("/refresh", methods=["POST"])
def refresh_route():
    force = request.form.get("force") == "1"
    summary = ingest_refresh(force=force)
    flash(f"Refresh complete. Processed {len(summary['processed'])} files, "
          f"skipped {len(summary['skipped'])}, errors: {len(summary['errors'])}. "
          f"Signals computed: {summary.get('signals_computed', 'n/a')}",
          "success" if not summary["errors"] else "error")
    return redirect(url_for("dashboard"))


@app.route("/stock/<isin>/refresh-market", methods=["POST"])
def refresh_stock_market(isin):
    """Force-refresh Yahoo Finance market data for a single stock.

    Wired to the ↻ button on the stock detail page. Ignores the
    6-hour cache via force=True so the user sees "click -> fresh data"
    semantics. Any failures surface through the existing flash()
    channel so the user knows why (no Yahoo ticker match, rate
    limit, etc).
    """
    from market_check import refresh_single_stock
    # Validate the ISIN exists so a typo'd URL 404s instead of silently
    # making a bogus Yahoo call.
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM stocks WHERE isin = ?", (isin,))
    if not cur.fetchone():
        conn.close()
        abort(404)
    conn.close()

    result = refresh_single_stock(isin)
    if result.get("fetched"):
        flash(
            f"Market data refreshed from Yahoo Finance "
            f"(ticker: {result.get('ticker_used', '?')}).",
            "success",
        )
    elif result.get("rate_limited"):
        flash(
            "Yahoo Finance rate-limited this request. This is a Yahoo-side "
            "throttle, not a missing ticker — try again in a minute or two.",
            "error",
        )
    elif result.get("unresolved"):
        flash(
            "Yahoo Finance has no matching ticker for this stock. "
            "Add an override to data/ticker_overrides.json. "
            f"Details: {result.get('error', '')}",
            "error",
        )
    elif result.get("error"):
        flash(f"Market refresh failed: {result['error']}", "error")
    else:
        flash("Market refresh failed — see server logs.", "error")
    return redirect(url_for("stock", isin=isin))


@app.route("/refresh-market", methods=["POST"])
def refresh_market_route():
    """Fetch/refresh Yahoo Finance price reaction data for all signal stocks."""
    from market_check import refresh_market_checks
    force = request.form.get("force") == "1"
    try:
        result = refresh_market_checks(force=force)
    except Exception as e:
        flash(f"Market check failed: {e}", "error")
        return redirect(url_for("dashboard"))
    if "error" in result:
        flash(result["error"], "error")
    elif "note" in result:
        flash(result["note"], "success")
    else:
        flash(f"Market check done: fetched {result['fetched']}, "
              f"errors {result['errors']}, skipped (cached) {result['skipped_cached']}",
              "success" if result["errors"] == 0 else "error")
    return redirect(url_for("dashboard"))


@app.route("/upload-fundamental", methods=["GET", "POST"])
def upload_fundamental():
    if request.method == "GET":
        # Show a list of stocks needing fundamental files
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT MAX(snapshot_month) AS m FROM signals")
        snap_month = (cur.fetchone() or {})["m"]
        cur.execute(
            """SELECT s.isin, s.stock_name, COUNT(DISTINCT sg.scenario) AS n_scen,
                      MAX(sg.score) AS max_score
               FROM signals sg JOIN stocks s ON s.isin = sg.isin
               WHERE sg.snapshot_month = ? AND sg.confidence = 'unconfirmed'
                 AND s.isin NOT IN (SELECT DISTINCT isin FROM fundamentals_long WHERE isin IS NOT NULL)
                 AND s.stock_name NOT IN (SELECT DISTINCT stock_name FROM fundamentals_long)
               GROUP BY s.isin, s.stock_name
               ORDER BY max_score DESC LIMIT 50""",
            (snap_month,),
        )
        unconfirmed = [dict(r) for r in cur.fetchall()]
        conn.close()
        return render_template("upload.html", unconfirmed=unconfirmed)

    # POST: handle file upload
    f = request.files.get("file")
    if not f or not f.filename.lower().endswith(".xlsx"):
        flash("Please choose a .xlsx Screener file.", "error")
        return redirect(url_for("upload_fundamental"))
    fname = secure_filename(f.filename)
    dst = os.path.join(FUNDAMENTAL_DIR, fname)
    os.makedirs(FUNDAMENTAL_DIR, exist_ok=True)
    f.save(dst)

    # Try to match name -> ISIN, persist alias for future filename lookups
    conn = get_conn()
    qname = filename_to_query(dst)
    match = find_isin(conn, qname)
    if match:
        add_alias(conn, qname, match[0])
        msg_match = f"Matched to {match[1]} (ISIN {match[0]})."
    else:
        msg_match = "(No automatic stock match — fundamentals saved but not linked to a stock yet.)"

    rows = parse_fundamental(dst)
    register_file(conn, dst, sha256(dst), "fundamental", rows)
    conn.close()

    # Re-run signals so confidence flips from unconfirmed -> confirmed where applicable
    from signals import compute_all_signals
    compute_all_signals()

    flash(f"Uploaded {fname} — {rows} fundamental rows ingested. {msg_match} Signals recomputed.",
          "success")
    return redirect(url_for("upload_fundamental"))


@app.route("/api/search")
def api_search():
    q = (request.args.get("q") or "").strip().lower()
    if len(q) < 2:
        return jsonify([])
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """SELECT isin, stock_name, sector FROM stocks
           WHERE LOWER(stock_name) LIKE ? OR LOWER(nse_code) LIKE ?
           ORDER BY stock_name LIMIT 20""",
        (f"%{q}%", f"%{q}%"),
    )
    out = [dict(r) for r in cur.fetchall()]
    conn.close()
    return jsonify(out)


@app.route("/about")
def about():
    return render_template("about.html")


@app.errorhandler(404)
def e404(e):
    return render_template("404.html"), 404


if __name__ == "__main__":
    init_db()
    app.run(debug=True, port=5000)