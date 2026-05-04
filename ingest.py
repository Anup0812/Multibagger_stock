"""Ingestion pipeline for the multibagger tool.

Walks the /data folder, identifies new or changed files via sha256, and
populates SQLite. Each file format has a dedicated parser that maps raw
Trendlyne / Screener columns onto the canonical schema in db.py.
"""
from __future__ import annotations
import os
import re
import json
import hashlib
import datetime as dt
import logging
from typing import Optional

import pandas as pd
from openpyxl import load_workbook

from db import get_conn, init_db
from matching import normalize

log = logging.getLogger("ingest")
logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")

DATA_ROOT = os.path.join(os.path.dirname(__file__), "data")


# ─── helpers ──────────────────────────────────────────────────────────────

def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def to_float(v):
    if v is None or v == "" or (isinstance(v, str) and v.strip() in ("-", "NA", "Export NA", "nan")):
        return None
    try:
        return float(v)
    except (ValueError, TypeError):
        return None


def to_int(v):
    f = to_float(v)
    return int(f) if f is not None else None


def to_str(v):
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    # Strip pandas-induced trailing .0 on integer-valued floats.
    # Excel numeric cells (like BSE scrip code 500008) come through as
    # float64, and str(500008.0) == "500008.0", which breaks downstream
    # consumers that expect a clean integer string — most visibly
    # Yahoo Finance ticker resolution (`500008.0.BO` is rejected).
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    s = str(v).strip()
    return s if s else None


def is_new_or_changed(conn, filepath: str) -> tuple[bool, str]:
    """Return (needs_ingest, current_sha)."""
    sha = sha256(filepath)
    cur = conn.cursor()
    cur.execute("SELECT sha256 FROM file_registry WHERE filepath = ?", (filepath,))
    row = cur.fetchone()
    if row is None or row["sha256"] != sha:
        return True, sha
    return False, sha


def register_file(conn, filepath: str, sha: str, kind: str, rows: int):
    cur = conn.cursor()
    cur.execute(
        """INSERT OR REPLACE INTO file_registry
           (filepath, sha256, size_bytes, file_kind, ingested_at, rows_added)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (filepath, sha, os.path.getsize(filepath), kind,
         dt.datetime.now().isoformat(timespec="seconds"), rows),
    )
    conn.commit()


def detect_snapshot_month(path: str) -> str:
    """Get '2026_04' from a path like /data/stock_data/2026_04/file.xlsx."""
    parts = os.path.normpath(path).split(os.sep)
    for p in parts:
        if re.fullmatch(r"\d{4}_\d{2}", p):
            return p
    return dt.date.today().strftime("%Y_%m")


# ─── stock master upsert ──────────────────────────────────────────────────

def upsert_stock(cur, isin, nse, bse, name, sector, industry, snap_month):
    if not isin:
        return
    cur.execute(
        """INSERT INTO stocks (isin, nse_code, bse_code, stock_name, sector, industry, last_seen)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(isin) DO UPDATE SET
              nse_code=COALESCE(excluded.nse_code, stocks.nse_code),
              bse_code=COALESCE(excluded.bse_code, stocks.bse_code),
              stock_name=COALESCE(excluded.stock_name, stocks.stock_name),
              sector=COALESCE(excluded.sector, stocks.sector),
              industry=COALESCE(excluded.industry, stocks.industry),
              last_seen=excluded.last_seen""",
        (isin, nse, bse, name, sector, industry, snap_month),
    )


# ─── file parsers ─────────────────────────────────────────────────────────

# Trendlyne universe files have many duplicate columns ("Current Price.1",
# "Market Capitalization.1" etc). We use the *first* occurrence by name.

def _row_get(row, col):
    """Get value from a pandas row by column name; return None if missing."""
    if col not in row.index:
        return None
    v = row[col]
    if pd.isna(v):
        return None
    return v


def parse_financial(filepath: str, snap_month: str) -> int:
    """Parse financial_price-volume_valuation-ratio.xlsx -> partial monthly_snapshot row."""
    df = pd.read_excel(filepath)
    conn = get_conn()
    cur = conn.cursor()
    n = 0
    for _, row in df.iterrows():
        isin = to_str(_row_get(row, "ISIN"))
        if not isin:
            continue
        upsert_stock(
            cur, isin,
            to_str(_row_get(row, "NSE Code")),
            to_str(_row_get(row, "BSE Code")),
            to_str(_row_get(row, "Stock Name")),
            to_str(_row_get(row, "sector_name")),
            to_str(_row_get(row, "Industry Name")),
            snap_month,
        )
        cur.execute(
            """INSERT OR IGNORE INTO monthly_snapshot (snapshot_month, isin) VALUES (?, ?)""",
            (snap_month, isin),
        )
        cur.execute(
            """UPDATE monthly_snapshot SET
                current_price=?, market_cap=?,
                op_revenue_qtr=?, net_profit_qtr=?,
                revenue_qoq_growth_pct=?, revenue_yoy_growth_pct=?,
                net_profit_yoy_growth_pct=?, net_profit_qoq_growth_pct=?,
                op_margin_qtr_pct=?, op_margin_4qtr_ago_pct=?,
                op_revenue_ttm=?, net_profit_ttm=?,
                op_revenue_annual=?, net_profit_annual=?,
                revenue_annual_yoy_pct=?, net_profit_annual_yoy_pct=?,
                cash_op_annual=?, cash_inv_annual=?,
                cash_fin_annual=?, net_cash_flow_annual=?,
                pe_ttm=?, forward_pe=?, pe_3y_avg=?, pe_5y_avg=?,
                sector_pe=?, industry_pe=?, peg=?, pb=?,
                eps_ttm=?, eps_growth_pct=?,
                roe_pct=?, roa_pct=?, piotroski=?,
                one_yr_high=?, one_yr_low=?,
                day_change_pct=?, month_change_pct=?, qtr_change_pct=?,
                year_change_pct=?, two_yr_change_pct=?, three_yr_change_pct=?,
                five_yr_change_pct=?,
                day_volume=?, week_vol_avg=?, month_vol_avg=?
               WHERE snapshot_month=? AND isin=?""",
            (
                to_float(_row_get(row, "Current Price")),
                to_float(_row_get(row, "Market Capitalization")),
                to_float(_row_get(row, "Operating Revenue Qtr")),
                to_float(_row_get(row, "Net Profit Qtr")),
                to_float(_row_get(row, "Revenue QoQ Growth %")),
                to_float(_row_get(row, "Revenue Growth Qtr YoY %")),
                to_float(_row_get(row, "Net Profit Qtr Growth YoY %")),
                to_float(_row_get(row, "Net Profit QoQ Growth %")),
                to_float(_row_get(row, "Operating Profit Margin Qtr %")),
                to_float(_row_get(row, "Operating Profit Margin Qtr 4Qtr ago %")),
                to_float(_row_get(row, "Operating Revenue TTM")),
                to_float(_row_get(row, "Net profit TTM")),
                to_float(_row_get(row, "Operating Revenue Annual")),
                to_float(_row_get(row, "Net Profit Annual")),
                to_float(_row_get(row, "Revenue Growth Annual YoY %")),
                to_float(_row_get(row, "Net Profit Annual YoY Growth %")),
                to_float(_row_get(row, "Cash from Operating Activity Annual")),
                to_float(_row_get(row, "Cash from Investing Activity Annual")),
                to_float(_row_get(row, "Cash from Financing Annual Activity")),
                to_float(_row_get(row, "Net Cash Flow Annual")),
                to_float(_row_get(row, "PE TTM Price to Earnings")),
                to_float(_row_get(row, "Forecaster Estimates 1Y forward PE")),
                to_float(_row_get(row, "PE 3Yr Average")),
                to_float(_row_get(row, "PE 5Yr Average")),
                to_float(_row_get(row, "Sector PE TTM")),
                to_float(_row_get(row, "Industry PE TTM")),
                to_float(_row_get(row, "PEG TTM PE to Growth")),
                to_float(_row_get(row, "Price to Book Value Adjusted")),
                to_float(_row_get(row, "Basic EPS TTM")),
                to_float(_row_get(row, "EPS TTM Growth %")),
                to_float(_row_get(row, "ROE Annual %")),
                to_float(_row_get(row, "RoA Annual %")),
                to_int(_row_get(row, "Piotroski Score")),
                to_float(_row_get(row, "1Yr High")),
                to_float(_row_get(row, "1Yr Low")),
                to_float(_row_get(row, "Day change %")),
                to_float(_row_get(row, "Month Change %")),
                to_float(_row_get(row, "Qtr Change %")),
                to_float(_row_get(row, "1Yr change %")),
                to_float(_row_get(row, "2Yr price change %")),
                to_float(_row_get(row, "3Yr price change %")),
                to_float(_row_get(row, "5Yr price change %")),
                to_float(_row_get(row, "Day Volume")),
                to_float(_row_get(row, "Week Volume Avg")),
                to_float(_row_get(row, "Month Volume Avg")),
                snap_month, isin,
            ),
        )
        n += 1
    conn.commit()
    conn.close()
    return n


def parse_shareholding(filepath: str, snap_month: str) -> int:
    df = pd.read_excel(filepath)
    conn = get_conn()
    cur = conn.cursor()
    n = 0
    for _, row in df.iterrows():
        isin = to_str(_row_get(row, "ISIN"))
        if not isin:
            continue
        upsert_stock(
            cur, isin,
            to_str(_row_get(row, "NSE Code")),
            to_str(_row_get(row, "BSE Code")),
            to_str(_row_get(row, "Stock Name")),
            to_str(_row_get(row, "sector_name")),
            to_str(_row_get(row, "Industry Name")),
            snap_month,
        )
        cur.execute(
            """INSERT OR IGNORE INTO monthly_snapshot (snapshot_month, isin) VALUES (?, ?)""",
            (snap_month, isin),
        )
        cur.execute(
            """UPDATE monthly_snapshot SET
                promoter_pct=?, promoter_qoq_pct=?,
                promoter_4qtr_pct=?, promoter_8qtr_pct=?,
                pledge_pct=?, pledge_qoq_pct=?,
                mf_pct=?, mf_qoq_pct=?, mf_4qtr_pct=?,
                fii_pct=?, fii_qoq_pct=?, fii_4qtr_pct=?,
                inst_pct=?, inst_qoq_pct=?,
                momentum_score=?, day_rsi=?, day_mfi=?, day_macd=?,
                sma50=?, sma200=?
               WHERE snapshot_month=? AND isin=?""",
            (
                to_float(_row_get(row, "Promoter holding latest %")),
                to_float(_row_get(row, "Promoter holding change QoQ %")),
                to_float(_row_get(row, "Promoter holding change 4Qtr %")),
                to_float(_row_get(row, "Promoter holding change 8Qtr %")),
                to_float(_row_get(row, "Promoter holding pledge percentage % Qtr")),
                to_float(_row_get(row, "Promoter pledge change QoQ %")),
                to_float(_row_get(row, "MF holding current Qtr %")),
                to_float(_row_get(row, "MF holding change QoQ %")),
                to_float(_row_get(row, "MF holding change 4Qtr %")),
                to_float(_row_get(row, "FII holding current Qtr %")),
                to_float(_row_get(row, "FII holding change QoQ %")),
                to_float(_row_get(row, "FII holding change 4Qtr %")),
                to_float(_row_get(row, "Institutional holding current Qtr %")),
                to_float(_row_get(row, "Institutional holding change QoQ %")),
                to_float(_row_get(row, "Trendlyne Momentum Score")),
                to_float(_row_get(row, "Day RSI")),
                to_float(_row_get(row, "Day MFI")),
                to_float(_row_get(row, "Day MACD")),
                to_float(_row_get(row, "Day SMA50")),
                to_float(_row_get(row, "Day SMA200")),
                snap_month, isin,
            ),
        )
        n += 1
    conn.commit()
    conn.close()
    return n


def parse_forecast(filepath: str, snap_month: str) -> int:
    df = pd.read_excel(filepath)
    conn = get_conn()
    cur = conn.cursor()
    n = 0
    for _, row in df.iterrows():
        isin = to_str(_row_get(row, "ISIN"))
        if not isin:
            continue
        upsert_stock(
            cur, isin,
            to_str(_row_get(row, "NSE Code")),
            to_str(_row_get(row, "BSE Code")),
            to_str(_row_get(row, "Stock Name")),
            to_str(_row_get(row, "sector_name")),
            to_str(_row_get(row, "Industry Name")),
            snap_month,
        )
        cur.execute(
            """INSERT OR IGNORE INTO monthly_snapshot (snapshot_month, isin) VALUES (?, ?)""",
            (snap_month, isin),
        )
        cur.execute(
            """UPDATE monthly_snapshot SET
                target_price=?, upside_pct=?, forecaster_reco=?,
                bullish_count=?, bearish_count=?,
                fwd_revenue_qtr=?, fwd_revenue_yoy_qtr_pct=?,
                fwd_net_income_qtr=?, fwd_eps_qtr=?,
                fwd_revenue_annual=?, fwd_revenue_ann_growth_pct=?,
                fwd_net_income_annual=?, fwd_net_income_ann_growth_pct=?,
                fwd_eps_annual=?, fwd_dividend_yield=?,
                qtr_revenue_surprise_pct=?, qtr_net_income_surprise_pct=?,
                qtr_eps_surprise_pct=?, annual_revenue_surprise_pct=?,
                annual_net_income_surprise_pct=?, annual_eps_surprise_pct=?
               WHERE snapshot_month=? AND isin=?""",
            (
                to_float(_row_get(row, "Forecaster Estimates Target Price")),
                to_float(_row_get(row, "Forecaster Estimates 12Mth Upside %")),
                to_str(_row_get(row, "Forecaster Estimates Reco")),
                to_int(_row_get(row, "Forecaster Estimates No of bullish Estimates")),
                to_int(_row_get(row, "Forecaster Estimates No of bearish Estimates")),
                to_float(_row_get(row, "Forecaster Estimates 1Q forward Revenue Quarter")),
                to_float(_row_get(row, "Forecaster Estimates 1Y forward Qtr Revenue YoY Growth %")),
                to_float(_row_get(row, "Forecaster Estimates 1Q forward Net Income Quarter")),
                to_float(_row_get(row, "Forecaster Estimates 1Q forward EPS Quarter")),
                to_float(_row_get(row, "Forecaster Estimates 1Y forward Revenue Annual")),
                to_float(_row_get(row, "Forecaster Estimates 1Y forward Annual Revenue Growth %")),
                to_float(_row_get(row, "Forecaster Estimates 1Y forward Net Income Annual")),
                to_float(_row_get(row, "Forecaster estimates 1Y forward Net Income Annual Growth %")),
                to_float(_row_get(row, "Forecaster Estimates 1Y forward EPS Annual")),
                to_float(_row_get(row, "Forecaster Estimates 1Y forward Dividend Yield %")),
                to_float(_row_get(row, "Forecaster Estimates Quarter Revenue Surprise %")),
                to_float(_row_get(row, "Forecaster Estimates Quarter Net Income Surprise %")),
                to_float(_row_get(row, "Forecaster Estimates Quarter EPS Surprise %")),
                to_float(_row_get(row, "Forecaster Estimates Annual Revenue Surprise %")),
                to_float(_row_get(row, "Forecaster Estimates Annual Net Income Surprise %")),
                to_float(_row_get(row, "Forecaster Estimates Annual EPS Surprise %")),
                snap_month, isin,
            ),
        )
        n += 1
    conn.commit()
    conn.close()
    return n


def parse_salary(filepath: str, snap_month: str, role: str) -> int:
    df = pd.read_csv(filepath)
    name_col = "CEO Name" if role == "CEO" else "Director Name"
    conn = get_conn()
    cur = conn.cursor()
    n = 0
    for _, row in df.iterrows():
        company = to_str(_row_get(row, "Company"))
        person = to_str(_row_get(row, name_col))
        if not company or not person:
            continue
        cur.execute(
            """INSERT OR REPLACE INTO salary_snapshots
                (snapshot_month, role, person_name, company, designation, industry,
                 remuneration_lakhs, pct_revenue, pct_profit, reported_date)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                snap_month, role, person, company,
                to_str(_row_get(row, "Designation")),
                to_str(_row_get(row, "Industry")),
                to_float(_row_get(row, "Remuneration in ₹(Lakhs)")),
                to_float(_row_get(row, "Remuneration as % of Revenue")),
                to_float(_row_get(row, "Remuneration as % of Net Profit")),
                to_str(_row_get(row, "Reported Date")),
            ),
        )
        n += 1
    conn.commit()
    conn.close()
    return n


# Filename date fallback — used by superstar and daily-deals parsers when
# the row itself has no Date / Reported to Exchange column. Both Trendlyne
# feed filenames embed the data-as-of date as YYYYMMDD, so this is the
# authoritative source when row-level date is missing.
def _extract_date_from_filename(filepath: str) -> str | None:
    """Pull YYYY-MM-DD from Trendlyne filenames like
    'IND-20260423-DailyDeals-Trendlyne.xlsx' or
    '20260423-Daily-IND-Superstars-Trendlyne.xlsx'.

    Returns None if no 8-digit date token is present — caller should
    leave deal_date null rather than fabricate one.
    """
    name = os.path.basename(filepath)
    m = re.search(r"(\d{4})(\d{2})(\d{2})", name)
    if not m:
        return None
    try:
        return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        return None


def _track_new_stocks(conn, source: str, filepath: str,
                      started_on: str | None = None) -> int:
    """Record first-seen date for any ISIN that's new to signal_tracking.

    Called after a block_deal or qtr_result file finishes ingesting.
    This runs INLINE during ingest, so it must be FAST and MUST NOT
    call Yahoo Finance — an earlier version fetched entry prices here
    and a batch of 87 stocks was hanging ingest for minutes.

    Entry prices are now captured later by the market-check refresh
    (refresh_market_checks in market_check.py), which also serves the
    ↻ Market data button. That split keeps ingest snappy and puts the
    slow Yahoo work on a user-triggered path.

    Workflow:
      1. Find ISINs this file just surfaced (from daily_deals or
         qtr_results) that are NOT already in signal_tracking.
      2. INSERT OR IGNORE with entry_price=NULL, entry_price_as_of=NULL.
         The (isin) PK gives "never overwrite" — a stock that
         reappears in a later file keeps its original first-seen date.
      3. A subsequent market-check refresh (user clicks ↻ Market, or
         taps ↻ Refresh on the stock detail page) fills in the entry
         price against whatever the price is AT THAT MOMENT.

    Semantic note: this means "entry_price" = "price when the user
    first checked the market for this stock", NOT "price on the exact
    day the file was ingested". That's intentional — the user explicitly
    decides when to start tracking cost basis by clicking the button.

    `source` must be 'block_deal' or 'qtr_result'. `started_on`
    defaults to the file's filename date.

    Returns the number of new tracking rows inserted.
    """
    if source not in ("block_deal", "qtr_result"):
        log.warning("_track_new_stocks: unknown source %r, skipping", source)
        return 0

    if not started_on:
        started_on = _extract_date_from_filename(filepath) or dt.date.today().isoformat()

    cur = conn.cursor()
    src_file = os.path.basename(filepath)
    if source == "block_deal":
        cur.execute(
            """SELECT DISTINCT d.isin, d.stock_name
               FROM daily_deals d
               LEFT JOIN signal_tracking t ON t.isin = d.isin
               WHERE d.source_file = ?
                 AND d.isin IS NOT NULL
                 AND t.isin IS NULL""",
            (src_file,),
        )
    else:  # qtr_result
        cur.execute(
            """SELECT DISTINCT q.isin, q.stock_name
               FROM qtr_results q
               LEFT JOIN signal_tracking t ON t.isin = q.isin
               WHERE q.source_file = ?
                 AND q.isin IS NOT NULL
                 AND t.isin IS NULL""",
            (src_file,),
        )
    candidates = [(r["isin"], r["stock_name"]) for r in cur.fetchall()]
    if not candidates:
        return 0

    inserted = 0
    for isin, stock_name in candidates:
        cur.execute(
            """INSERT OR IGNORE INTO signal_tracking
                (isin, stock_name, tracking_started, source,
                 entry_price, entry_price_as_of, source_file)
               VALUES (?, ?, ?, ?, NULL, NULL, ?)""",
            (isin, stock_name, started_on, source, src_file),
        )
        if cur.rowcount:
            inserted += 1
    conn.commit()
    log.info(
        "_track_new_stocks: %d new %s stock(s) from %s now being tracked "
        "(entry prices will be captured on next market-data refresh)",
        inserted, source, src_file,
    )
    return inserted


def parse_daily_deals(filepath: str) -> int:
    """Parse IND-{date}-DailyDeals-Trendlyne.xlsx (3 sheets)."""
    sheets = {
        "Bulk Block Deals": ("bulk_block",
            ["Stock", "ISIN", "Client Name", None, "Action", "Date",
             "Average Price", "Quantity", "Traded %", None, "Deal Type"]),
        "Insider Disclosures": ("insider",
            ["Stock", "ISIN", "Client Name", "Client Category", "Action",
             "Reported to Exchange", "Avg. Price", "Quantity", "Traded %",
             "Post Transaction Holding", "Mode"]),
        "SAST-Significant Acquisitions": ("sast",
            ["Stock", "ISIN", "Client Name", "Client Category", "Action",
             "Reported By Exchange", None, "Quantity", "Traded %",
             "Post Transaction Holding", "Mode"]),
    }
    conn = get_conn()
    cur = conn.cursor()
    total = 0
    # Filename-date fallback for any row where the date column is missing
    # or NaN — less common here than in Superstars but still possible.
    fallback_date = _extract_date_from_filename(filepath)
    for sheet_name, (kind_default, _) in sheets.items():
        try:
            df = pd.read_excel(filepath, sheet_name=sheet_name)
        except Exception:
            continue
        for _, row in df.iterrows():
            stock = to_str(_row_get(row, "Stock"))
            if not stock:
                continue
            isin = to_str(_row_get(row, "ISIN"))
            # Bulk Block has a 'Deal Type' col (Bulk/Block); use it as kind
            kind = kind_default
            if "Deal Type" in df.columns:
                dt_val = to_str(_row_get(row, "Deal Type"))
                if dt_val:
                    kind = dt_val.lower()
            date_col = "Date" if "Date" in df.columns else (
                "Reported to Exchange" if "Reported to Exchange" in df.columns
                else "Reported By Exchange")
            price_col = "Average Price" if "Average Price" in df.columns else "Avg. Price"
            # deal_date: prefer the row's Date column (to_str cleans NaN
            # to None), fall back to the filename's date token. Prior
            # code used str(_row_get(...)) which produced the literal
            # strings "None" / "nan" for missing cells.
            row_date = to_str(_row_get(row, date_col)) if date_col in df.columns else None
            if not row_date:
                row_date = fallback_date
            try:
                cur.execute(
                    """INSERT OR IGNORE INTO daily_deals
                        (deal_date, isin, stock_name, deal_kind, client_name,
                         client_category, action, quantity, price, traded_pct,
                         post_holding, mode, source_file)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        row_date,
                        isin, stock, kind,
                        to_str(_row_get(row, "Client Name")),
                        to_str(_row_get(row, "Client Category")) if "Client Category" in df.columns else None,
                        to_str(_row_get(row, "Action")),
                        to_float(_row_get(row, "Quantity")),
                        to_float(_row_get(row, price_col)) if price_col in df.columns else None,
                        to_float(_row_get(row, "Traded %")),
                        to_float(_row_get(row, "Post Transaction Holding")) if "Post Transaction Holding" in df.columns else None,
                        to_str(_row_get(row, "Mode")) if "Mode" in df.columns else None,
                        os.path.basename(filepath),
                    ),
                )
                total += 1
            except Exception as e:
                log.warning(f"Skipping deal row: {e}")
    conn.commit()
    # Record any newly-seen stocks for strategy performance tracking.
    # Must run before conn.close() so we share the same connection.
    _track_new_stocks(conn, source="block_deal", filepath=filepath)
    conn.close()
    return total


def parse_superstars(filepath: str) -> int:
    """Parse Superstars file. Headers start at Excel row 7 (0-indexed row 6)."""
    conn = get_conn()
    cur = conn.cursor()
    total = 0
    # Compute the filename date once per file — used as the deal_date
    # fallback for Shareholding rows, which have no per-row date column.
    fallback_date = _extract_date_from_filename(filepath)
    sheets_specs = [
        ("Shareholding", "superstar"),
        ("Insider Trading and SAST", "insider"),
        ("Bulk Block Deals", "bulk_block"),
    ]
    for sheet_name, kind in sheets_specs:
        try:
            df = pd.read_excel(filepath, sheet_name=sheet_name, header=6)
        except Exception:
            continue
        df = df.dropna(how="all")
        for _, row in df.iterrows():
            stock = to_str(_row_get(row, "Stock"))
            if not stock:
                continue
            # Shareholding sheet has different shape (Holding = "Bought 0.01000")
            qty = None
            action = to_str(_row_get(row, "Action"))
            if "Holding" in df.columns:
                hv = to_str(_row_get(row, "Holding"))
                if hv:
                    parts = hv.split()
                    if len(parts) >= 2:
                        action = parts[0]
                        qty = to_float(parts[1])
            if qty is None:
                qty = to_float(_row_get(row, "Quantity"))
            # Resolve deal_date with this precedence:
            #   1. "Date" column (present on Insider/SAST + Bulk sheets)
            #   2. "Reported to Exchange" (fallback on same sheets)
            #   3. Filename date token (the ONLY source for the
            #      Shareholding sheet, which has no per-row date)
            # to_str handles pandas NaN/None cleanly so we don't end up
            # with the literal strings "None" or "nan" in the DB.
            row_date = None
            if "Date" in df.columns:
                row_date = to_str(_row_get(row, "Date"))
            if not row_date and "Reported to Exchange" in df.columns:
                row_date = to_str(_row_get(row, "Reported to Exchange"))
            if not row_date:
                row_date = fallback_date
            try:
                cur.execute(
                    """INSERT OR IGNORE INTO daily_deals
                        (deal_date, isin, stock_name, deal_kind, client_name,
                         client_category, action, quantity, price, traded_pct,
                         post_holding, mode, source_file)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        row_date,
                        to_str(_row_get(row, "ISIN")), stock, kind,
                        to_str(_row_get(row, "Client Name")),
                        to_str(_row_get(row, "Investor Type")) if "Investor Type" in df.columns else (
                            to_str(_row_get(row, "Client Category")) if "Client Category" in df.columns else None),
                        action, qty,
                        to_float(_row_get(row, "Average Price")) if "Average Price" in df.columns else None,
                        to_float(_row_get(row, "Traded %")) if "Traded %" in df.columns else (
                            to_float(_row_get(row, "Percent Holding")) if "Percent Holding" in df.columns else None),
                        to_float(_row_get(row, "Post Transaction Holding")) if "Post Transaction Holding" in df.columns else None,
                        to_str(_row_get(row, "Mode")) if "Mode" in df.columns else None,
                        os.path.basename(filepath),
                    ),
                )
                total += 1
            except Exception as e:
                log.warning(f"Skipping superstar row: {e}")
    conn.commit()
    _track_new_stocks(conn, source="block_deal", filepath=filepath)
    conn.close()
    return total


def parse_qtr_results(filepath: str) -> int:
    """Quarterly result dashboard: header row 1, data row 2+."""
    df = pd.read_excel(filepath, header=1).dropna(how="all", subset=["Stock"])
    conn = get_conn()
    cur = conn.cursor()
    n = 0
    for _, row in df.iterrows():
        stock = to_str(_row_get(row, "Stock"))
        if not stock:
            continue
        # Look up ISIN for this stock name
        cur.execute("SELECT isin FROM stocks WHERE stock_name = ? LIMIT 1", (stock,))
        r = cur.fetchone()
        isin = r["isin"] if r else None
        result_date = str(_row_get(row, "Last Result Updated"))[:10] if _row_get(row, "Last Result Updated") is not None else None
        try:
            cur.execute(
                """INSERT OR REPLACE INTO qtr_results
                    (isin, stock_name, result_date, market_cap, current_price,
                     op_revenue_qtr, revenue_yoy_pct, revenue_surprise_pct,
                     net_profit_qtr, net_profit_yoy_pct, net_profit_surprise_pct,
                     op_profit_qtr, op_profit_yoy_pct, ebitda_qtr, ebitda_yoy_pct,
                     op_margin_pct, op_margin_yoy_change, source_file)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    isin, stock, result_date,
                    to_float(_row_get(row, "Market Capitalization")),
                    to_float(_row_get(row, "Current Price")),
                    to_float(_row_get(row, "Operating Revenue Qtr")),
                    to_float(_row_get(row, "Revenue Growth Qtr YoY %")),
                    to_float(_row_get(row, "Revenue Surprise Qtr %")),
                    to_float(_row_get(row, "Net Profit Qtr")),
                    to_float(_row_get(row, "Net Profit Qtr Growth YoY %")),
                    to_float(_row_get(row, "Net Profit Surprise Qtr %")),
                    to_float(_row_get(row, "Operating Profit Qtr")),
                    to_float(_row_get(row, "Operating Profit Growth Qtr YoY %")),
                    to_float(_row_get(row, "EBITDA Qtr")),
                    to_float(_row_get(row, "EBITDA Qtr growth YoY %")),
                    to_float(_row_get(row, "Operating Profit Margin Qtr %")),
                    to_float(_row_get(row, "Operating Profit Qtr Margin% YoY Change")),
                    os.path.basename(filepath),
                ),
            )
            n += 1
        except Exception as e:
            log.warning(f"Skipping qtr result row {stock}: {e}")
    conn.commit()
    _track_new_stocks(conn, source="qtr_result", filepath=filepath)
    conn.close()
    return n


# ─── fundamental file (Screener.in xlsx) parser ──────────────────────────

def parse_fundamental(filepath: str, _snap_month: str | None = None) -> int:
    """Parse a Screener.in style xlsx (the per-stock fundamental file).

    Real numerical history lives in the 'Data Sheet' tab. The other tabs
    are formula-driven pivots that read from Data Sheet.

    Resolves the matching ISIN from the stocks table (matching by both the
    company name inside the file and the filename itself), and stamps every
    row so downstream queries can find the data by ISIN.
    """
    from fundamental import parse_screener_data_sheet
    from matching import normalize, find_isin, filename_to_query, add_alias
    rows = parse_screener_data_sheet(filepath)
    if not rows:
        return 0
    conn = get_conn()
    # Try to resolve ISIN: first via filename, then via the company name in the file
    company = rows[0].get("stock_name")
    isin = None
    canonical_name = None
    fname_q = filename_to_query(filepath)
    match = find_isin(conn, fname_q)
    if not match and company:
        match = find_isin(conn, normalize(company))
    if match:
        isin, canonical_name = match
        # Persist for future filename lookups
        add_alias(conn, fname_q, isin)
        if company:
            add_alias(conn, normalize(company), isin)
    cur = conn.cursor()
    n = 0
    for r in rows:
        try:
            cur.execute(
                """INSERT OR REPLACE INTO fundamentals_long
                    (isin, stock_name, statement, line_item, period, value, source_file)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (isin, canonical_name or r["stock_name"], r["statement"], r["line_item"],
                 r["period"], r["value"], os.path.basename(filepath)),
            )
            n += 1
        except Exception as e:
            log.warning(f"Skipping fund row: {e}")
    conn.commit()
    conn.close()
    return n


# ─── orchestrator ─────────────────────────────────────────────────────────

PARSERS = {
    "financial": parse_financial,
    "shareholding": parse_shareholding,
    "forecast": parse_forecast,
    "ceo_salary": lambda p, m: parse_salary(p, m, "CEO"),
    "director_salary": lambda p, m: parse_salary(p, m, "Director"),
    "daily_deals": lambda p, m: parse_daily_deals(p),
    "superstars": lambda p, m: parse_superstars(p),
    "qtr_results": lambda p, m: parse_qtr_results(p),
    "fundamental": lambda p, m: parse_fundamental(p),
}


def classify_file(filepath: str) -> Optional[str]:
    """Determine which parser handles this file based on path + filename."""
    base = os.path.basename(filepath).lower()
    parts = os.path.normpath(filepath).split(os.sep)
    if "fundamental" in parts:
        if base.endswith(".xlsx"):
            return "fundamental"
        return None
    if "qtr_result" in parts:
        return "qtr_results"
    if "block_deal" in parts:
        if "superstars" in base:
            return "superstars"
        if "dailydeals" in base or "daily-deals" in base or "deals" in base:
            return "daily_deals"
        return None
    if "stock_data" in parts:
        if "financial" in base or "price-volume" in base or "valution" in base or "valuation" in base:
            return "financial"
        if "shareholding" in base or "technical" in base:
            return "shareholding"
        if "forcast" in base or "forecast" in base:
            return "forecast"
        if "ceo" in base:
            return "ceo_salary"
        if "director" in base:
            return "director_salary"
    return None


def walk_data() -> list[str]:
    out = []
    for root, _, files in os.walk(DATA_ROOT):
        for f in files:
            if f.startswith("~") or f.startswith("."):
                continue
            out.append(os.path.join(root, f))
    return sorted(out)


def refresh(force: bool = False) -> dict:
    """Walk /data, ingest new/changed files in priority order, return summary report."""
    init_db()
    summary = {"processed": [], "skipped": [], "errors": []}
    files = walk_data()

    # Lower number = ingest earlier; universe data must populate stocks
    # table before fundamentals try to match by name.
    priority = {
        "financial": 0, "shareholding": 0, "forecast": 0,
        "ceo_salary": 1, "director_salary": 1,
        "qtr_results": 2, "daily_deals": 2, "superstars": 2,
        "fundamental": 3,
    }
    classified = []
    for filepath in files:
        kind = classify_file(filepath)
        if not kind:
            summary["skipped"].append({"file": os.path.basename(filepath), "reason": "unrecognised"})
            continue
        classified.append((priority.get(kind, 99), kind, filepath))
    classified.sort()

    for _, kind, filepath in classified:
        conn = get_conn()
        needs, sha = is_new_or_changed(conn, filepath)
        conn.close()
        if not needs and not force:
            summary["skipped"].append({"file": os.path.basename(filepath), "reason": "unchanged"})
            continue
        snap_month = detect_snapshot_month(filepath)
        try:
            log.info(f"Ingesting {kind}: {os.path.basename(filepath)} (snap={snap_month})")
            n = PARSERS[kind](filepath, snap_month)
            conn = get_conn()
            register_file(conn, filepath, sha, kind, n)
            conn.close()
            summary["processed"].append({"file": os.path.basename(filepath),
                                         "kind": kind, "rows": n})
        except Exception as e:
            log.exception(f"Failed to ingest {filepath}")
            summary["errors"].append({"file": os.path.basename(filepath),
                                      "kind": kind, "error": str(e)})

    # Recompute signals once all data is ingested
    if summary["processed"] or force:
        from signals import compute_all_signals
        try:
            n_sig = compute_all_signals()
            summary["signals_computed"] = n_sig
        except Exception as e:
            log.exception("Signal computation failed")
            summary["errors"].append({"file": "signals", "error": str(e)})

    return summary


if __name__ == "__main__":
    import sys
    force = "--force" in sys.argv
    if "--reset" in sys.argv:
        from db import reset_db
        reset_db()
        force = True
    s = refresh(force=force)
    print(json.dumps(s, indent=2, default=str))