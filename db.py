"""SQLite database schema and connection helpers for the multibagger tool."""
from __future__ import annotations
import sqlite3
import os
from contextlib import contextmanager

DB_PATH = os.environ.get("MULTIBAGGER_DB", os.path.join(os.path.dirname(__file__), "multibagger.db"))


SCHEMA = """
CREATE TABLE IF NOT EXISTS stocks (
    isin TEXT PRIMARY KEY,
    nse_code TEXT,
    bse_code TEXT,
    stock_name TEXT,
    sector TEXT,
    industry TEXT,
    last_seen TEXT
);
CREATE INDEX IF NOT EXISTS idx_stocks_nse ON stocks(nse_code);
CREATE INDEX IF NOT EXISTS idx_stocks_name ON stocks(stock_name);

CREATE TABLE IF NOT EXISTS monthly_snapshot (
    snapshot_month TEXT,
    isin TEXT,
    current_price REAL, market_cap REAL,
    op_revenue_qtr REAL, net_profit_qtr REAL,
    revenue_qoq_growth_pct REAL, revenue_yoy_growth_pct REAL,
    net_profit_yoy_growth_pct REAL, net_profit_qoq_growth_pct REAL,
    op_margin_qtr_pct REAL, op_margin_4qtr_ago_pct REAL,
    op_revenue_ttm REAL, net_profit_ttm REAL,
    op_revenue_annual REAL, net_profit_annual REAL,
    revenue_annual_yoy_pct REAL, net_profit_annual_yoy_pct REAL,
    cash_op_annual REAL, cash_inv_annual REAL,
    cash_fin_annual REAL, net_cash_flow_annual REAL,
    pe_ttm REAL, forward_pe REAL, pe_3y_avg REAL, pe_5y_avg REAL,
    sector_pe REAL, industry_pe REAL,
    peg REAL, pb REAL,
    eps_ttm REAL, eps_growth_pct REAL,
    roe_pct REAL, roa_pct REAL,
    piotroski INTEGER,
    promoter_pct REAL, promoter_qoq_pct REAL,
    promoter_4qtr_pct REAL, promoter_8qtr_pct REAL,
    pledge_pct REAL, pledge_qoq_pct REAL,
    mf_pct REAL, mf_qoq_pct REAL, mf_4qtr_pct REAL,
    fii_pct REAL, fii_qoq_pct REAL, fii_4qtr_pct REAL,
    inst_pct REAL, inst_qoq_pct REAL,
    momentum_score REAL, day_rsi REAL, day_mfi REAL, day_macd REAL,
    sma50 REAL, sma200 REAL,
    one_yr_high REAL, one_yr_low REAL,
    day_change_pct REAL, month_change_pct REAL,
    qtr_change_pct REAL, year_change_pct REAL,
    two_yr_change_pct REAL, three_yr_change_pct REAL,
    five_yr_change_pct REAL,
    day_volume REAL, week_vol_avg REAL, month_vol_avg REAL,
    target_price REAL, upside_pct REAL,
    forecaster_reco TEXT,
    bullish_count INTEGER, bearish_count INTEGER,
    fwd_revenue_qtr REAL, fwd_revenue_yoy_qtr_pct REAL,
    fwd_net_income_qtr REAL, fwd_eps_qtr REAL,
    fwd_revenue_annual REAL, fwd_revenue_ann_growth_pct REAL,
    fwd_net_income_annual REAL, fwd_net_income_ann_growth_pct REAL,
    fwd_eps_annual REAL, fwd_dividend_yield REAL,
    qtr_revenue_surprise_pct REAL,
    qtr_net_income_surprise_pct REAL,
    qtr_eps_surprise_pct REAL,
    annual_revenue_surprise_pct REAL,
    annual_net_income_surprise_pct REAL,
    annual_eps_surprise_pct REAL,
    PRIMARY KEY (snapshot_month, isin)
);
CREATE INDEX IF NOT EXISTS idx_snap_isin ON monthly_snapshot(isin);

CREATE TABLE IF NOT EXISTS daily_deals (
    deal_id INTEGER PRIMARY KEY AUTOINCREMENT,
    deal_date TEXT,
    isin TEXT,
    stock_name TEXT,
    deal_kind TEXT,
    client_name TEXT,
    client_category TEXT,
    action TEXT,
    quantity REAL,
    price REAL,
    traded_pct REAL,
    post_holding REAL,
    mode TEXT,
    source_file TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_deal ON daily_deals(deal_date, isin, client_name, action, quantity, deal_kind);
CREATE INDEX IF NOT EXISTS idx_deal_isin ON daily_deals(isin);
CREATE INDEX IF NOT EXISTS idx_deal_date ON daily_deals(deal_date);

CREATE TABLE IF NOT EXISTS qtr_results (
    isin TEXT,
    stock_name TEXT,
    result_date TEXT,
    market_cap REAL, current_price REAL,
    op_revenue_qtr REAL, revenue_yoy_pct REAL, revenue_surprise_pct REAL,
    net_profit_qtr REAL, net_profit_yoy_pct REAL, net_profit_surprise_pct REAL,
    op_profit_qtr REAL, op_profit_yoy_pct REAL,
    ebitda_qtr REAL, ebitda_yoy_pct REAL,
    op_margin_pct REAL, op_margin_yoy_change REAL,
    source_file TEXT,
    PRIMARY KEY (isin, result_date)
);

CREATE TABLE IF NOT EXISTS salary_snapshots (
    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_month TEXT,
    role TEXT,
    person_name TEXT,
    company TEXT,
    designation TEXT,
    industry TEXT,
    remuneration_lakhs REAL,
    pct_revenue REAL,
    pct_profit REAL,
    reported_date TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_salary ON salary_snapshots(snapshot_month, role, person_name, company);
CREATE INDEX IF NOT EXISTS idx_salary_company ON salary_snapshots(company);

CREATE TABLE IF NOT EXISTS fundamentals_long (
    isin TEXT,
    stock_name TEXT,
    statement TEXT,
    line_item TEXT,
    period TEXT,
    value REAL,
    source_file TEXT,
    PRIMARY KEY (stock_name, statement, line_item, period)
);
CREATE INDEX IF NOT EXISTS idx_fund_name ON fundamentals_long(stock_name);
CREATE INDEX IF NOT EXISTS idx_fund_isin ON fundamentals_long(isin);

CREATE TABLE IF NOT EXISTS file_registry (
    filepath TEXT PRIMARY KEY,
    sha256 TEXT,
    size_bytes INTEGER,
    file_kind TEXT,
    ingested_at TEXT,
    rows_added INTEGER
);

CREATE TABLE IF NOT EXISTS signals (
    signal_id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_month TEXT,
    isin TEXT,
    scenario TEXT,
    score REAL,
    confidence TEXT,
    reasons TEXT,
    risk_score REAL,
    risk_reasons TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_signal ON signals(snapshot_month, isin, scenario);
CREATE INDEX IF NOT EXISTS idx_signal_scenario ON signals(scenario, score);

CREATE TABLE IF NOT EXISTS aliases (
    alias TEXT PRIMARY KEY,
    isin TEXT
);

CREATE TABLE IF NOT EXISTS market_checks (
    isin TEXT PRIMARY KEY,
    as_of TEXT,
    current_price REAL,
    week_change_pct REAL,
    month_change_pct REAL,
    three_month_change_pct REAL,
    six_month_change_pct REAL,
    year_change_pct REAL,
    pct_from_52w_high REAL,
    pct_from_52w_low REAL,
    since_result_pct REAL,
    classification TEXT,
    reaction_score REAL,
    reasons TEXT,
    ticker_used TEXT
);
CREATE INDEX IF NOT EXISTS idx_market_cls ON market_checks(classification);

-- Strategy performance tracking. Populated when a stock FIRST appears
-- in either the block_deal or qtr_result ingest stream. The entry price
-- is the Yahoo close on the tracking_started date (or the current price
-- at ingest if we can't reach Yahoo). Never overwritten — a stock that
-- reappears in later deal files keeps its original entry — so the
-- percentage-growth metric always measures "time since first signal".
--
-- `source` distinguishes which signal stream started tracking:
--   'block_deal'  — first appearance in a SAST/Superstars/Bulk file
--   'qtr_result'  — first appearance in a quarterly results upload
-- If a stock appears in both streams, the earlier one wins (INSERT OR
-- IGNORE on the (isin) PK).
CREATE TABLE IF NOT EXISTS signal_tracking (
    isin TEXT PRIMARY KEY,
    stock_name TEXT,
    tracking_started TEXT,      -- YYYY-MM-DD, the date we first saw this stock
    source TEXT,                -- 'block_deal' | 'qtr_result'
    entry_price REAL,           -- price on tracking_started (Yahoo close)
    entry_price_as_of TEXT,     -- ISO datetime when entry_price was captured
    source_file TEXT            -- the file that first surfaced this stock
);
CREATE INDEX IF NOT EXISTS idx_tracking_source ON signal_tracking(source);
CREATE INDEX IF NOT EXISTS idx_tracking_started ON signal_tracking(tracking_started);
"""


def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def cursor():
    conn = get_conn()
    try:
        cur = conn.cursor()
        yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    """Create tables if they don't exist."""
    with cursor() as cur:
        cur.executescript(SCHEMA)


def reset_db():
    """Drop everything and recreate. Use carefully."""
    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)
    init_db()


def query(sql: str, params=()):
    """Run a SELECT and return list of Row dicts."""
    with cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


if __name__ == "__main__":
    init_db()
    print(f"DB initialised at {DB_PATH}")
