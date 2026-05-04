"""Quality Checklist — independent stock-level checks that run against an
uploaded fundamental file.

These are NOT signals; they don't fire for scenarios, and they don't change
main signal scores. They give you a second lens on a stock: leverage,
earnings quality, accounting honesty, cash generation.

Philosophy: each check returns pass/warn/fail/no_data with a specific
value, a one-line verdict, and a thresholds explanation. The overall score
is a weighted sum — higher is better — so you can compare two candidates
side-by-side. If "no_data", the check is skipped for scoring purposes
(doesn't count against total).
"""
from __future__ import annotations
import logging
from signals import _fund_series, _period_sort_key

log = logging.getLogger("quality")


# ─── generic helpers ─────────────────────────────────────────────────────

def _latest(series):
    return series[-1][1] if series else None


def _prior(series, n=1):
    """Return value from n positions before the latest (prior[1] = Q-1)."""
    if not series or len(series) <= n:
        return None
    return series[-(n + 1)][1]


def _all_values(series):
    return [v for _, v in series]


# ─── individual checks ───────────────────────────────────────────────────

def check_debt_to_equity(cur, stock_name, isin=None):
    borrowings = _fund_series(cur, stock_name, "balance_sheet", "borrowings", isin=isin)
    reserves = _fund_series(cur, stock_name, "balance_sheet", "reserves", isin=isin)
    equity = _fund_series(cur, stock_name, "balance_sheet", "equity share capital", isin=isin)

    b, r, e = _latest(borrowings), _latest(reserves), _latest(equity)
    # Treat missing Borrowings as zero IF the company clearly has other BS data
    # (i.e. reserves + equity are present). This handles genuinely debt-free companies
    # like Reliance Industrial Infra where Screener leaves the Borrowings row blank.
    if b is None and (r is not None or e is not None):
        b = 0
    if None in (b, r, e) or (r + e) == 0:
        return _no_data("Debt to Equity ratio", weight=10,
                        tip="Need Borrowings + Reserves + Equity Share Capital from Balance Sheet.")

    ratio = b / (r + e)
    value = f"{ratio:.2f}x" + (" (debt-free)" if b == 0 else "")
    if ratio < 0.3:
        return _pass("Debt to Equity ratio", value, "Fortress balance sheet — very low leverage",
                     thresholds="<0.3x pass · 0.3–1.0x warn · >1.0x fail", weight=10,
                     tip="High D/E in turnaround/early-stage stocks = interest burden even in loss years. "
                         "At D/E > 2x, a single bad quarter can trigger default.")
    if ratio <= 1.0:
        return _warn("Debt to Equity ratio", value, "Manageable leverage",
                     thresholds="<0.3x pass · 0.3–1.0x warn · >1.0x fail", weight=10,
                     tip="High D/E in turnaround/early-stage stocks = interest burden even in loss years. "
                         "At D/E > 2x, a single bad quarter can trigger default.")
    return _fail("Debt to Equity ratio", value, "High leverage — risky in downturn",
                 thresholds="<0.3x pass · 0.3–1.0x warn · >1.0x fail", weight=10,
                 tip="High D/E in turnaround/early-stage stocks = interest burden even in loss years. "
                     "At D/E > 2x, a single bad quarter can trigger default.")


def check_interest_coverage(cur, stock_name, isin=None):
    pbt = _fund_series(cur, stock_name, "pl", "profit before tax", isin=isin)
    interest = _fund_series(cur, stock_name, "pl", "interest", isin=isin)
    # If Interest line is missing but P&L is otherwise populated, treat as zero
    # (debt-free or fully-hedged company — Screener leaves the row blank).
    p, i = _latest(pbt), _latest(interest)
    if i is None and p is not None:
        i = 0

    if p is None or i is None:
        return _no_data("Interest coverage ratio", weight=6,
                        tip="Need Profit Before Tax + Interest from P&L.")
    if i <= 0:
        # No interest burden at all — that's a full pass
        return _pass("Interest coverage ratio", "No interest burden",
                     "Debt-free or near-zero interest — ideal",
                     thresholds=">5x pass · 3–5x warn · <2x fail", weight=6,
                     tip="Interest Coverage = EBIT / Interest. Below 2x means one bad quarter could "
                         "trigger default. Critical for turnaround stocks emerging from losses.")

    ebit = p + i
    ratio = ebit / i
    value = f"{ratio:.1f}x"
    if ratio > 5:
        return _pass("Interest coverage ratio", value, "Very safe — strong ability to service debt",
                     thresholds=">5x pass · 3–5x warn · <2x fail", weight=6,
                     tip="Interest Coverage = EBIT / Interest. Below 2x means one bad quarter could "
                         "trigger default.")
    if ratio >= 3:
        return _warn("Interest coverage ratio", value, "Adequate but not comfortable",
                     thresholds=">5x pass · 3–5x warn · <2x fail", weight=6,
                     tip="Interest Coverage = EBIT / Interest. Below 2x means one bad quarter could "
                         "trigger default.")
    return _fail("Interest coverage ratio", value, "Danger zone — one bad quarter from trouble",
                 thresholds=">5x pass · 3–5x warn · <2x fail", weight=6,
                 tip="Interest Coverage = EBIT / Interest. Below 2x means one bad quarter could "
                     "trigger default.")


def check_cash_vs_debt(cur, stock_name, isin=None):
    cash = _fund_series(cur, stock_name, "balance_sheet", "cash & bank", isin=isin)
    borrowings = _fund_series(cur, stock_name, "balance_sheet", "borrowings", isin=isin)

    c, b = _latest(cash), _latest(borrowings)
    # Missing Borrowings with cash present = debt-free
    if b is None and c is not None:
        b = 0
    if c is None or b is None:
        return _no_data("Cash vs borrowings buffer", weight=5,
                        tip="Need Cash & Bank + Borrowings from Balance Sheet.")
    if b <= 0:
        return _pass("Cash vs borrowings buffer", f"Cash ₹{c:.1f} Cr · Debt-free",
                     "Debt-free — no repayment risk",
                     thresholds=">0.5x pass · 0.2–0.5x warn · <0.2x fail", weight=5,
                     tip="Cash/Borrowings shows how much debt can be repaid immediately.")

    ratio = c / b
    value = f"Cash ₹{c:.0f} Cr vs Debt ₹{b:.0f} Cr ({ratio:.2f}x)"
    if ratio > 0.5:
        return _pass("Cash vs borrowings buffer", value, "Strong liquidity position",
                     thresholds=">0.5x pass · 0.2–0.5x warn · <0.2x fail", weight=5,
                     tip="Cash/Borrowings shows how much debt can be repaid immediately.")
    if ratio >= 0.2:
        return _warn("Cash vs borrowings buffer", value, "Manageable but watch closely",
                     thresholds=">0.5x pass · 0.2–0.5x warn · <0.2x fail", weight=5,
                     tip="Cash/Borrowings shows how much debt can be repaid immediately.")
    return _fail("Cash vs borrowings buffer", value, "Fragile liquidity — vulnerable to credit stress",
                 thresholds=">0.5x pass · 0.2–0.5x warn · <0.2x fail", weight=5,
                 tip="Cash/Borrowings shows how much debt can be repaid immediately.")


def check_ev_sales(cur, stock_name, snap, isin=None):
    """EV/Sales = (market_cap + borrowings - cash) / sales"""
    mcap = snap.get("market_cap") if snap else None
    sales = _fund_series(cur, stock_name, "pl", "sales", isin=isin)
    borrowings = _fund_series(cur, stock_name, "balance_sheet", "borrowings", isin=isin)
    cash = _fund_series(cur, stock_name, "balance_sheet", "cash & bank", isin=isin)

    s = _latest(sales)
    if mcap is None or not s or s <= 0:
        return _no_data("Valuation — EV/Sales", weight=5,
                        tip="Need Market Cap + latest annual Sales.")
    b = _latest(borrowings) or 0
    c = _latest(cash) or 0
    ev = mcap + b - c
    ratio = ev / s
    value = f"{ratio:.2f}x"
    if ratio < 1.5:
        return _pass("Valuation — EV/Sales", value, "Cheap on revenue basis",
                     thresholds="<1.5x pass · 1.5–3.0x warn · >3.0x fail", weight=5,
                     tip="EV/Sales > 3x means you're paying a huge premium for revenue that may not "
                         "convert to profit. Value traps often have great stories but expensive prices.")
    if ratio <= 3.0:
        return _warn("Valuation — EV/Sales", value, "Reasonable if margins are expanding",
                     thresholds="<1.5x pass · 1.5–3.0x warn · >3.0x fail", weight=5,
                     tip="EV/Sales > 3x means you're paying a huge premium for revenue that may not "
                         "convert to profit.")
    return _fail("Valuation — EV/Sales", value, "Expensive — hope-trade territory",
                 thresholds="<1.5x pass · 1.5–3.0x warn · >3.0x fail", weight=5,
                 tip="EV/Sales > 3x means you're paying a huge premium for revenue that may not "
                     "convert to profit.")


def check_other_income_share(cur, stock_name, isin=None):
    """Other Income as % of Sales. Latest year. >30% is major fraud flag."""
    sales = _fund_series(cur, stock_name, "pl", "sales", isin=isin)
    other_income = _fund_series(cur, stock_name, "pl", "other income", isin=isin)

    s, oi = _latest(sales), _latest(other_income)
    if s is None or oi is None or s <= 0:
        return _no_data("Other income share of sales", weight=8,
                        tip="Need Sales + Other Income from P&L.")

    pct = oi / s * 100
    value = f"{pct:.1f}% of sales"
    if pct < 15:
        return _pass("Other income share of sales", value,
                     "Profit driven by core business",
                     thresholds="<15% pass · 15–30% warn · >30% fail", weight=8,
                     tip="Other Income % is the #1 fraud detector for turnarounds. Many companies show "
                         "'turnaround' by selling an asset or booking a one-time gain — core business "
                         "still sick. Treasury-heavy holding companies also fail this badly.")
    if pct <= 30:
        return _warn("Other income share of sales", value,
                     "Significant — investigate what it is",
                     thresholds="<15% pass · 15–30% warn · >30% fail", weight=8,
                     tip="Other Income % is the #1 fraud detector for turnarounds.")
    return _fail("Other income share of sales", value,
                 "Profit NOT from the business — investigate",
                 thresholds="<15% pass · 15–30% warn · >30% fail", weight=8,
                 tip="Other Income % is the #1 fraud detector for turnarounds. "
                     "Treasury-heavy holding companies also fail this badly.")


def check_ocf_latest(cur, stock_name, isin=None):
    """Latest year Cash from Operating Activity. Also count positive years."""
    cfo = _fund_series(cur, stock_name, "cash_flow", "cash from operating", isin=isin)
    # Fallback: old parser (before colon fix) put it in balance_sheet
    if not cfo:
        cfo = _fund_series(cur, stock_name, "balance_sheet", "cash from operating", isin=isin)

    if not cfo:
        return _no_data("Operating cash flow", weight=10,
                        tip="Need Cash from Operating Activity from Cash Flow section.")

    values = _all_values(cfo)
    latest = values[-1]
    positive_years = sum(1 for v in values if v > 0)
    total_years = len(values)

    value = f"₹{latest:.2f} Cr latest · {positive_years}/{total_years} years positive"
    if latest > 0 and positive_years >= total_years * 0.6:
        return _pass("Operating cash flow (latest year)", value,
                     "Profits backed by real cash generation",
                     thresholds="Positive latest + majority of years pass · "
                                "latest positive only warn · negative latest fail", weight=10,
                     tip="CFO is the most honest number in financial statements. Profits can be "
                         "manipulated through accounting; cash flow is much harder to fake. "
                         "'Earnings can lie, cash flow cannot.'")
    if latest > 0:
        return _warn("Operating cash flow (latest year)", value,
                     "Latest positive but historically mixed",
                     thresholds="Positive latest + majority of years pass · "
                                "latest positive only warn · negative latest fail", weight=10,
                     tip="CFO is the most honest number in financial statements.")
    return _fail("Operating cash flow (latest year)", value,
                 "PROFITS NOT BACKED BY CASH — serious red flag",
                 thresholds="Positive latest + majority of years pass · "
                            "latest positive only warn · negative latest fail", weight=10,
                 tip="CFO is the most honest number. Negative latest-year CFO while reporting "
                     "profits suggests earnings exist only on paper.")


def check_cash_conversion(cur, stock_name, isin=None):
    """CFO / Net Profit ratio — latest year."""
    cfo = _fund_series(cur, stock_name, "cash_flow", "cash from operating", isin=isin)
    if not cfo:
        cfo = _fund_series(cur, stock_name, "balance_sheet", "cash from operating", isin=isin)
    np_pl = _fund_series(cur, stock_name, "pl", "net profit", isin=isin)

    c, n = _latest(cfo), _latest(np_pl)
    if c is None or n is None or n == 0:
        return _no_data("Cash conversion (CFO / Net Profit)", weight=6,
                        tip="Need CFO + Net Profit from latest year.")

    ratio = c / n
    value = f"{ratio:.2f}x"
    if ratio > 1.0:
        return _pass("Cash conversion (CFO / Net Profit)", value,
                     "Cash exceeds reported profit — highest-quality earnings",
                     thresholds=">1.0x pass · 0.5–1.0x warn · <0.5x fail", weight=6,
                     tip="CFO/NP > 1 means the company generates more cash than reported profit. "
                         "< 0.5 means most reported profit never converts to cash.")
    if ratio >= 0.5:
        return _warn("Cash conversion (CFO / Net Profit)", value,
                     "Reasonable conversion",
                     thresholds=">1.0x pass · 0.5–1.0x warn · <0.5x fail", weight=6,
                     tip="CFO/NP < 0.5 means most reported profit never becomes cash.")
    return _fail("Cash conversion (CFO / Net Profit)", value,
                 "Weak — most profit never converts to cash",
                 thresholds=">1.0x pass · 0.5–1.0x warn · <0.5x fail", weight=6,
                 tip="CFO/NP < 0.5 means most reported profit never becomes cash.")


def check_debtor_days(cur, stock_name, isin=None):
    sales = _fund_series(cur, stock_name, "pl", "sales", isin=isin)
    receivables = _fund_series(cur, stock_name, "balance_sheet", "receivables", isin=isin)

    s, r = _latest(sales), _latest(receivables)
    if s is None or r is None or s <= 0:
        return _no_data("Debtor days", weight=6,
                        tip="Need Sales + Receivables from latest year.")

    days = r / s * 365
    value = f"{days:.0f} days"
    if days < 60:
        return _pass("Debtor days", value, "Fast cash collection",
                     thresholds="<60 days pass · 60–120 days warn · >120 days fail", weight=6,
                     tip="Debtor Days measures how long customers take to pay. High values signal "
                         "collection problems or fictitious receivables.")
    if days <= 120:
        return _warn("Debtor days", value, "Moderate — normal for B2B / project businesses",
                     thresholds="<60 days pass · 60–120 days warn · >120 days fail", weight=6,
                     tip="Debtor Days measures how long customers take to pay.")
    return _fail("Debtor days", value, "Slow collection — check for bad debt or fake sales",
                 thresholds="<60 days pass · 60–120 days warn · >120 days fail", weight=6,
                 tip="Debtor Days > 120 suggests collection problems or possibly fake invoicing.")


def check_receivables_vs_sales(cur, stock_name, isin=None):
    """If receivables grew much faster than sales → channel stuffing risk."""
    sales = _fund_series(cur, stock_name, "pl", "sales", isin=isin)
    receivables = _fund_series(cur, stock_name, "balance_sheet", "receivables", isin=isin)

    if len(sales) < 2 or len(receivables) < 2:
        return _no_data("Receivables growth vs sales growth", weight=4,
                        tip="Need 2+ years of Sales + Receivables.")

    s_latest, s_prior = sales[-1][1], sales[-2][1]
    r_latest, r_prior = receivables[-1][1], receivables[-2][1]
    if not s_prior or not r_prior or s_prior == 0 or r_prior == 0:
        return _no_data("Receivables growth vs sales growth", weight=4,
                        tip="Prior-year sales or receivables is zero.")

    s_growth = (s_latest - s_prior) / abs(s_prior) * 100
    r_growth = (r_latest - r_prior) / abs(r_prior) * 100
    gap = r_growth - s_growth
    value = f"Receivables: {r_growth:+.1f}% vs Sales: {s_growth:+.1f}%"

    if gap <= 0:
        return _pass("Receivables growth vs sales growth", value,
                     "Collection pace tracking with revenue — healthy",
                     thresholds="≤0 gap pass · 0–15pp warn · >15pp fail", weight=4,
                     tip="If receivables grow much faster than sales, revenue is being booked but "
                         "not collected. A classic early warning of fictitious sales.")
    if gap <= 15:
        return _warn("Receivables growth vs sales growth", value,
                     "Receivables growing a bit faster than sales",
                     thresholds="≤0 gap pass · 0–15pp warn · >15pp fail", weight=4,
                     tip="Gap of 0–15pp is tolerable but monitor for trend.")
    return _fail("Receivables growth vs sales growth", value,
                 "Channel-stuffing risk — revenue booked but uncollected",
                 thresholds="≤0 gap pass · 0–15pp warn · >15pp fail", weight=4,
                 tip="Receivables growing 15pp+ faster than sales is a classic red flag for "
                     "channel stuffing or fictitious sales.")


def check_tax_rate(cur, stock_name, isin=None):
    """Effective tax rate — 15–30% is normal for Indian corporates."""
    pbt = _fund_series(cur, stock_name, "pl", "profit before tax", isin=isin)
    tax = _fund_series(cur, stock_name, "pl", "tax", isin=isin)

    p, t = _latest(pbt), _latest(tax)
    if p is None or t is None or p <= 0:
        return _no_data("Effective tax rate", weight=3,
                        tip="Need positive Profit Before Tax + Tax from latest year.")

    rate = t / p * 100
    value = f"{rate:.1f}%"
    if 15 <= rate <= 30:
        return _pass("Effective tax rate", value, "Normal corporate tax range",
                     thresholds="15–30% pass · 10–15 or 30–40 warn · <5 or >50 fail", weight=3,
                     tip="Tax rate anomalies signal profit manipulation. <5% when profitable "
                         "suggests deferred tax abuse; >50% is mathematically suspicious.")
    if 10 <= rate < 15 or 30 < rate <= 40:
        return _warn("Effective tax rate", value, "Slightly off normal — explainable",
                     thresholds="15–30% pass · 10–15 or 30–40 warn · <5 or >50 fail", weight=3,
                     tip="Possibly old tax regime vs new, or timing differences.")
    return _fail("Effective tax rate", value, "Unusual tax rate — investigate deeply",
                 thresholds="15–30% pass · 10–15 or 30–40 warn · <5 or >50 fail", weight=3,
                 tip="Tax rate < 5% or > 50% suggests profit manipulation or accounting games.")


def check_dividend_history(cur, stock_name, isin=None):
    """Count years with Dividend Amount > 0."""
    div = _fund_series(cur, stock_name, "pl", "dividend amount", isin=isin)

    if not div:
        return _no_data("Dividend history", weight=3,
                        tip="Need Dividend Amount from P&L.")

    values = _all_values(div)
    paid = sum(1 for v in values if v and v > 0)
    total = len(values)
    value = f"{paid}/{total} years paid dividends"

    if paid >= 3:
        return _pass("Dividend history", value, "Proven cash generator — distributes to shareholders",
                     thresholds="3+ years pass · 1–2 years warn · 0 years fail", weight=3,
                     tip="Dividend payment proves (a) the company actually has cash, "
                         "(b) management shares with shareholders. Even 1–2 years of dividend "
                         "history shows the company CAN generate distributable cash.")
    if paid >= 1:
        return _warn("Dividend history", value, "Some history",
                     thresholds="3+ years pass · 1–2 years warn · 0 years fail", weight=3,
                     tip="Some dividend history is better than none.")
    return _fail("Dividend history", value, "Never paid — no proof of cash distribution",
                 thresholds="3+ years pass · 1–2 years warn · 0 years fail", weight=3,
                 tip="Companies that never pay dividends even in profitable years often have "
                     "capital that isn't really there, or management that hoards it.")


# ─── result constructors ─────────────────────────────────────────────────

def _pass(name, value, verdict, thresholds="", weight=5, tip=""):
    return {"name": name, "status": "pass", "value": value, "verdict": verdict,
            "thresholds": thresholds, "weight": weight, "earned": weight, "tip": tip}


def _warn(name, value, verdict, thresholds="", weight=5, tip=""):
    return {"name": name, "status": "warn", "value": value, "verdict": verdict,
            "thresholds": thresholds, "weight": weight, "earned": round(weight * 0.4, 1), "tip": tip}


def _fail(name, value, verdict, thresholds="", weight=5, tip=""):
    return {"name": name, "status": "fail", "value": value, "verdict": verdict,
            "thresholds": thresholds, "weight": weight, "earned": 0, "tip": tip}


def _no_data(name, weight=5, tip=""):
    return {"name": name, "status": "no_data", "value": "—", "verdict": "Not enough data to evaluate",
            "thresholds": "", "weight": weight, "earned": 0, "tip": tip}


# ─── orchestrator ────────────────────────────────────────────────────────

def evaluate_quality(cur, stock_name: str, snap: dict | None = None,
                     isin: str | None = None):
    """Run all quality checks against a stock's fundamental data.
    `snap` is the monthly_snapshot row (needed for market_cap in EV/Sales).
    `isin` (FIX 3): passed through to _fund_series lookups so that quality
    checks work even when Trendlyne and Screener spell the company name
    differently — previously such stocks silently scored 'no_data' across
    the whole checklist.
    Returns a dict with sections, checks, summary, and overall score."""
    sections = [
        ("Financial health", [
            check_debt_to_equity(cur, stock_name, isin=isin),
            check_interest_coverage(cur, stock_name, isin=isin),
            check_cash_vs_debt(cur, stock_name, isin=isin),
            check_ev_sales(cur, stock_name, snap, isin=isin),
        ]),
        ("Earnings quality", [
            check_other_income_share(cur, stock_name, isin=isin),
            check_ocf_latest(cur, stock_name, isin=isin),
            check_cash_conversion(cur, stock_name, isin=isin),
            check_debtor_days(cur, stock_name, isin=isin),
            check_receivables_vs_sales(cur, stock_name, isin=isin),
        ]),
        ("Historical quality", [
            check_tax_rate(cur, stock_name, isin=isin),
            check_dividend_history(cur, stock_name, isin=isin),
        ]),
    ]

    # Aggregate
    all_checks = [c for _, checks in sections for c in checks]
    scored = [c for c in all_checks if c["status"] != "no_data"]
    total_earned = sum(c["earned"] for c in all_checks)
    max_possible = sum(c["weight"] for c in scored)
    overall_pct = round(total_earned / max_possible * 100) if max_possible else 0

    summary = {
        "passed": sum(1 for c in all_checks if c["status"] == "pass"),
        "warnings": sum(1 for c in all_checks if c["status"] == "warn"),
        "failed": sum(1 for c in all_checks if c["status"] == "fail"),
        "no_data": sum(1 for c in all_checks if c["status"] == "no_data"),
        "total": len(all_checks),
        "score_earned": total_earned,
        "score_max": max_possible,
        "score_pct": overall_pct,
    }

    # Verdict label
    if summary["failed"] >= 3 or overall_pct < 40:
        summary["verdict"] = "poor"
        summary["verdict_label"] = "Quality concerns"
    elif summary["failed"] >= 1 or overall_pct < 65:
        summary["verdict"] = "mixed"
        summary["verdict_label"] = "Mixed quality"
    elif overall_pct < 85:
        summary["verdict"] = "good"
        summary["verdict_label"] = "Good quality"
    else:
        summary["verdict"] = "excellent"
        summary["verdict_label"] = "High quality"

    return {"sections": sections, "summary": summary}
