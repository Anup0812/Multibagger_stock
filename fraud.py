"""Fraud Detection Checklist — SOIC-inspired forensic checks.

Based on SOIC's "Fraud until proven innocent" framework. These are RED-FLAG
checks designed to catch accounting games, not reward good hygiene. A good
company passes them silently. A suspicious company lights up.

Philosophy: where the Quality Checklist asks "is this company well-run?",
this module asks "is this company lying to me?". Every check is binary
(red flag raised or not), with severity tiers: RED (serious), AMBER (warn),
CLEAN (no issue detected), or N/A (data missing or not applicable).

Checks that require the Annual Report (CARO report, contingent liabilities,
segmental revenue, auditor observations) are listed as "Manual" items so
the user knows to verify them externally — the tool cannot see them.
"""
from __future__ import annotations
import logging
from signals import _fund_series, _period_sort_key

log = logging.getLogger("fraud")


# ─── helpers ─────────────────────────────────────────────────────────────

def _latest(s): return s[-1][1] if s else None


def _values(s):
    """Return a list of values, oldest to newest."""
    return [v for _, v in s] if s else []


def _valid_series(*series_list, min_years=3):
    """Filter each series to non-None values, return them all trimmed to the
    shortest common length from the most recent end. Returns tuple of lists
    or None if any is too short."""
    trimmed = []
    for s in series_list:
        vs = [v for _, v in s if v is not None]
        trimmed.append(vs)
    if not trimmed:
        return None
    min_len = min(len(t) for t in trimmed)
    if min_len < min_years:
        return None
    # Align to most recent common years
    return tuple(t[-min_len:] for t in trimmed)


def _clean(name, value, note, severity_tier="clean", tip="", weight=5):
    return {"name": name, "status": "clean", "value": value, "note": note,
            "severity": "clean", "tip": tip, "weight": weight, "penalty": 0}


def _amber(name, value, note, tip="", weight=5):
    return {"name": name, "status": "amber", "value": value, "note": note,
            "severity": "amber", "tip": tip, "weight": weight,
            "penalty": round(weight * 0.4, 1)}


def _red(name, value, note, tip="", weight=5):
    return {"name": name, "status": "red", "value": value, "note": note,
            "severity": "red", "tip": tip, "weight": weight, "penalty": weight}


def _na(name, tip="", weight=5):
    return {"name": name, "status": "na", "value": "—",
            "note": "Not enough data to evaluate",
            "severity": "na", "tip": tip, "weight": weight, "penalty": 0}


def _manual(name, tip=""):
    return {"name": name, "status": "manual", "value": "—",
            "note": "Cannot be computed from Screener data — check Annual Report manually",
            "severity": "manual", "tip": tip, "weight": 0, "penalty": 0}


# ─── CFO accessor (handles both old and new statement naming) ────────────

def _cfo_series(cur, stock_name, isin=None):
    """Cash from Operating Activity — try cash_flow first, fall back to balance_sheet
    (for databases ingested before the CASH FLOW: colon bug fix)."""
    s = _fund_series(cur, stock_name, "cash_flow", "cash from operating", isin=isin)
    if not s:
        s = _fund_series(cur, stock_name, "balance_sheet", "cash from operating", isin=isin)
    return s


def _cfi_series(cur, stock_name, isin=None):
    s = _fund_series(cur, stock_name, "cash_flow", "cash from investing", isin=isin)
    if not s:
        s = _fund_series(cur, stock_name, "balance_sheet", "cash from investing", isin=isin)
    return s


def _cff_series(cur, stock_name, isin=None):
    s = _fund_series(cur, stock_name, "cash_flow", "cash from financing", isin=isin)
    if not s:
        s = _fund_series(cur, stock_name, "balance_sheet", "cash from financing", isin=isin)
    return s


# ─── 1. Cumulative CFO / PAT over 10 years ──────────────────────────────

def check_cum_cfo_pat(cur, stock_name, isin=None):
    cfo = _cfo_series(cur, stock_name, isin=isin)
    pat = _fund_series(cur, stock_name, "pl", "net profit", isin=isin)
    res = _valid_series(cfo, pat, min_years=3)
    if not res:
        return _na("Cumulative CFO / PAT (multi-year)", weight=10,
                   tip="Need CFO + Net Profit for at least 3 years.")

    cfo_v, pat_v = res
    cum_cfo, cum_pat = sum(cfo_v), sum(pat_v)
    years = len(cfo_v)

    if cum_pat <= 0:
        return _na("Cumulative CFO / PAT (multi-year)", weight=10,
                   tip="Cumulative PAT is negative or zero — ratio meaningless.")

    ratio = cum_cfo / cum_pat
    value = f"{ratio:.2f}x over {years} years (Σ CFO ₹{cum_cfo:.0f} Cr / Σ PAT ₹{cum_pat:.0f} Cr)"

    if ratio >= 0.8:
        return _clean("Cumulative CFO / PAT (multi-year)", value,
                      "Reported profits convert to real cash over the full period",
                      tip="SOIC's #1 fraud check. Over 10 years, genuine businesses should show "
                          "cumulative CFO ≥ 80% of cumulative PAT. Persistent gap = earnings on paper only.",
                      weight=10)
    if ratio >= 0.5:
        return _amber("Cumulative CFO / PAT (multi-year)", value,
                      "Cash conversion below comfort zone over full period",
                      tip="SOIC's #1 fraud check. 0.5–0.8x over 5+ years warrants investigation of "
                          "working-capital patterns and receivables quality.",
                      weight=10)
    return _red("Cumulative CFO / PAT (multi-year)", value,
                "Most reported profit never becomes cash — major red flag",
                tip="SOIC's #1 fraud check. Cumulative CFO < 50% of cumulative PAT over multiple "
                    "years is the strongest forensic accounting red flag. Investigate working "
                    "capital, bogus receivables, capitalised expenses.",
                weight=10)


# ─── 2. Depreciation rate volatility ────────────────────────────────────

def check_depreciation_volatility(cur, stock_name, isin=None):
    dep = _fund_series(cur, stock_name, "pl", "depreciation", isin=isin)
    sales = _fund_series(cur, stock_name, "pl", "sales", isin=isin)
    res = _valid_series(dep, sales, min_years=5)
    if not res:
        return _na("Depreciation rate volatility", weight=6,
                   tip="Need Depreciation + Sales for 5+ years.")

    dep_v, sales_v = res
    rates = [d / s for d, s in zip(dep_v, sales_v) if s > 0]
    if len(rates) < 5:
        return _na("Depreciation rate volatility", weight=6,
                   tip="Insufficient non-zero Sales history.")

    mean_rate = sum(rates) / len(rates)
    max_dev = max(abs(r - mean_rate) for r in rates)
    # Relative deviation — 50%+ swing from mean is the SOIC flag
    rel_dev = max_dev / mean_rate if mean_rate > 0 else 0
    value = f"Mean {mean_rate*100:.2f}% · max swing {max_dev*100:.2f}pp ({rel_dev*100:.0f}% relative)"

    if rel_dev <= 0.40:
        return _clean("Depreciation rate volatility", value,
                      "Stable depreciation as % of sales — asset life assumptions consistent",
                      tip="Sudden depreciation-rate changes signal the company extending asset "
                          "useful-life to boost current earnings (classic Kitex-style manipulation).",
                      weight=6)
    if rel_dev <= 0.80:
        return _amber("Depreciation rate volatility", value,
                      "Some variation — investigate if an asset-life change was disclosed",
                      tip="Moderate swings can be legitimate (new capex, divestments) but warrant a "
                          "read of the accounting policy notes.",
                      weight=6)
    return _red("Depreciation rate volatility", value,
                "Sharp swings in depreciation rate — asset-life manipulation suspected",
                tip="Very large swing in depreciation rate suggests management extended useful lives "
                    "to cut depreciation expense and inflate reported profit.",
                weight=6)


# ─── 3. Cash yield ──────────────────────────────────────────────────────

def check_cash_yield(cur, stock_name, isin=None):
    """(Other Income / Cash & Bank) — should be at least risk-free rate (~5%).
    If cash sits earning 0-1%, the cash may be fictitious or tied up."""
    cash = _fund_series(cur, stock_name, "balance_sheet", "cash & bank", isin=isin)
    other_inc = _fund_series(cur, stock_name, "pl", "other income", isin=isin)

    c, oi = _latest(cash), _latest(other_inc)
    if c is None or oi is None or c <= 0:
        return _na("Cash yield (Other Income / Cash)", weight=6,
                   tip="Need Cash & Bank + Other Income.")

    # Skip if cash is tiny — yield math becomes noisy
    if c < 1.0:  # < ₹1 Cr
        return _clean("Cash yield (Other Income / Cash)", f"Cash ₹{c:.2f} Cr — too small to yield-test",
                      "Cash balance too small to draw inferences", weight=6)

    yield_pct = oi / c * 100
    value = f"{yield_pct:.1f}% (Other Income ₹{oi:.1f} Cr / Cash ₹{c:.1f} Cr)"

    if yield_pct >= 5:
        return _clean("Cash yield (Other Income / Cash)", value,
                      "Cash is earning real returns — likely genuine",
                      tip="Genuine cash balances should earn at least the risk-free rate (~5-7% in India). "
                          "If cash is huge but generates no yield, it may not really exist (classic Satyam).",
                      weight=6)
    if yield_pct >= 2:
        return _amber("Cash yield (Other Income / Cash)", value,
                      "Cash yielding below risk-free — investigate",
                      tip="Genuine cash should earn the risk-free rate. A 2–5% yield might be explained "
                          "by non-interest-bearing balances, but verify.",
                      weight=6)
    return _red("Cash yield (Other Income / Cash)", value,
                "Cash apparently earns nothing — may not actually exist",
                tip="Classic Satyam-style red flag: large cash balances on the books that don't generate "
                    "proportionate interest income. The cash may be fictitious or encumbered.",
                weight=6)


# ─── 4. Self-sustainable growth rate ─────────────────────────────────────

def check_sustainable_growth(cur, stock_name, isin=None):
    """SSGR = ROE × (1 - Payout ratio). Sales growing much faster than SSGR
    means growth is funded by external capital (debt/equity), not retained earnings."""
    pat = _fund_series(cur, stock_name, "pl", "net profit", isin=isin)
    reserves = _fund_series(cur, stock_name, "balance_sheet", "reserves", isin=isin)
    equity = _fund_series(cur, stock_name, "balance_sheet", "equity share capital", isin=isin)
    sales = _fund_series(cur, stock_name, "pl", "sales", isin=isin)
    dividend = _fund_series(cur, stock_name, "pl", "dividend amount", isin=isin)

    res = _valid_series(pat, reserves, equity, sales, min_years=3)
    if not res:
        return _na("Growth funded by retained earnings?", weight=5,
                   tip="Need 3+ years of PAT + Reserves + Equity + Sales.")

    pat_v, res_v, eq_v, sales_v = res
    # Use penultimate year for opening equity
    opening_equity = (res_v[-2] or 0) + (eq_v[-2] or 0)
    if opening_equity <= 0:
        return _na("Growth funded by retained earnings?", weight=5)

    latest_pat = pat_v[-1]
    roe = latest_pat / opening_equity if opening_equity else 0

    div_latest = _latest(dividend) or 0
    payout = div_latest / latest_pat if latest_pat > 0 else 0
    ssgr = roe * (1 - payout)

    # Sales CAGR over period
    sales_old = sales_v[0]
    years = len(sales_v) - 1
    if sales_old <= 0 or years <= 0:
        return _na("Growth funded by retained earnings?", weight=5)
    sales_cagr = (sales_v[-1] / sales_old) ** (1/years) - 1

    value = f"Sales CAGR {sales_cagr*100:.1f}% vs SSGR {ssgr*100:.1f}%"

    gap = sales_cagr - ssgr
    if gap <= 0.05:  # within 5pp
        return _clean("Growth funded by retained earnings?", value,
                      "Sales growth aligns with self-sustainable growth rate",
                      tip="SSGR = ROE × (1-Payout). Sales growing faster than SSGR means growth is "
                          "funded externally (debt or equity), not organically. For small amounts, "
                          "healthy; for big persistent gaps, risk of forced dilution or over-leveraging.",
                      weight=5)
    if gap <= 0.15:
        return _amber("Growth funded by retained earnings?", value,
                      "Growth moderately outpaces SSGR — some external funding",
                      tip="Moderate gap is normal in a growth phase. Check whether debt/equity "
                          "issuance has been reasonable.",
                      weight=5)
    return _red("Growth funded by retained earnings?", value,
                "Sales growing much faster than SSGR — heavily reliant on external capital",
                tip="When growth dramatically exceeds SSGR, the company depends on continuous "
                    "debt/equity raises. First downturn can starve it of fuel.",
                weight=5)


# ─── 5. Dividend Payout trend ────────────────────────────────────────────

def check_dividend_payout_trend(cur, stock_name, isin=None):
    pat = _fund_series(cur, stock_name, "pl", "net profit", isin=isin)
    div = _fund_series(cur, stock_name, "pl", "dividend amount", isin=isin)
    if not pat or not div or len(pat) < 3:
        return _na("Dividend payout even in lean years", weight=4,
                   tip="Need PAT + Dividend Amount for 3+ years.")

    # Take last 10 years max
    pat_v = _values(pat)[-10:]
    div_v = _values(div)[-10:]
    # Pad div with 0s if length mismatched
    while len(div_v) < len(pat_v):
        div_v.insert(0, 0)
    while len(pat_v) < len(div_v):
        pat_v.insert(0, 0)

    paid_years = sum(1 for d in div_v if d and d > 0)
    total_years = len(div_v)
    # Find lean years (PAT below 50% of peak)
    peak = max(pat_v)
    lean_indices = [i for i, p in enumerate(pat_v) if peak > 0 and p < peak * 0.5]
    lean_paid = sum(1 for i in lean_indices if div_v[i] and div_v[i] > 0)

    value = f"{paid_years}/{total_years} years paid · {lean_paid}/{len(lean_indices)} lean years still paid"

    if not lean_indices:
        # No lean years — just check consistent payment
        if paid_years >= total_years * 0.7:
            return _clean("Dividend payout even in lean years", value,
                          "Consistent dividend payer, no severe lean years in record",
                          tip="Companies paying in bad years prove they have cash and care about "
                              "shareholders. Compare Balaji Amines vs Alkyl Amines — the one that "
                              "paid in the slowdown is the better business.",
                          weight=4)
        return _amber("Dividend payout even in lean years", value,
                      "Mixed dividend history", weight=4)

    pct_lean_paid = lean_paid / len(lean_indices)
    if pct_lean_paid >= 0.5:
        return _clean("Dividend payout even in lean years", value,
                      "Continued paying dividends even during weak years — real cash, real commitment",
                      tip="Paying dividends in lean years is the strongest proof of cash genuineness.",
                      weight=4)
    if pct_lean_paid >= 0.25:
        return _amber("Dividend payout even in lean years", value,
                      "Stopped dividends in some lean years — understandable but check why",
                      weight=4)
    return _red("Dividend payout even in lean years", value,
                "Cut dividends whenever profits dipped — possibly cash-constrained",
                tip="A company that stops dividends at the first sign of trouble may not really "
                    "have the 'cash buffer' implied by its balance sheet.",
                weight=4)


# ─── 6. Equity share dilution ────────────────────────────────────────────

def check_equity_dilution(cur, stock_name, isin=None):
    shares = _fund_series(cur, stock_name, "balance_sheet", "no. of equity shares", isin=isin)
    if not shares:
        shares = _fund_series(cur, stock_name, "balance_sheet", "adjusted equity shares", isin=isin)
    if not shares or len(shares) < 3:
        return _na("Equity dilution (share-count growth)", weight=5,
                   tip="Need share count history.")

    vals = [v for v in _values(shares) if v]
    if len(vals) < 3:
        return _na("Equity dilution (share-count growth)", weight=5)

    oldest, latest = vals[0], vals[-1]
    if oldest <= 0:
        return _na("Equity dilution (share-count growth)", weight=5)

    growth = (latest / oldest - 1) * 100
    years = len(vals) - 1
    cagr = ((latest / oldest) ** (1/years) - 1) * 100 if years else 0
    value = f"Shares went from {oldest/1e7:.2f} Cr to {latest/1e7:.2f} Cr ({growth:+.1f}% · CAGR {cagr:.2f}%)"

    if abs(growth) < 5:  # within 5% over the whole period
        return _clean("Equity dilution (share-count growth)", value,
                      "No meaningful dilution — shareholders fully retain upside",
                      tip="Frequent share issues (rights, QIP, ESOP) water down existing shareholders. "
                          "SOIC's rule: if dilutions are frequent, avoid. A bonus issue is neutral; "
                          "anything else reduces your stake.",
                      weight=5)
    if cagr <= 3:  # ≤3% annualised
        return _amber("Equity dilution (share-count growth)", value,
                      "Some dilution over the period — check if it was bonus or fresh issue",
                      tip="Bonus issues don't dilute economic ownership — fresh issues (QIP, rights, "
                          "ESOP) do. Verify from annual report.",
                      weight=5)
    return _red("Equity dilution (share-count growth)", value,
                "Heavy equity dilution — existing shareholders significantly diluted",
                tip="Frequent share issues signal either desperate capital needs or aggressive ESOP "
                    "farming. Either way, your % ownership shrinks.",
                weight=5)


# ─── 7. Free Cash Flow to Equity (FCFE) consistency ──────────────────────

def check_fcfe(cur, stock_name, isin=None):
    """FCF = CFO - |CFI|. SOIC wants to see consistent positive FCF."""
    cfo = _cfo_series(cur, stock_name, isin=isin)
    cfi = _cfi_series(cur, stock_name, isin=isin)
    res = _valid_series(cfo, cfi, min_years=5)
    if not res:
        return _na("Free cash flow generation", weight=7,
                   tip="Need CFO + CFI for 5+ years.")

    cfo_v, cfi_v = res
    # FCF = CFO + CFI (CFI is negative when investing, so addition nets to FCF)
    fcf_series = [o + i for o, i in zip(cfo_v, cfi_v)]
    positive_years = sum(1 for f in fcf_series if f > 0)
    total_years = len(fcf_series)
    pct_positive = positive_years / total_years

    cum_fcf = sum(fcf_series)
    value = f"{positive_years}/{total_years} years positive FCF · cumulative ₹{cum_fcf:.0f} Cr"

    if pct_positive >= 0.7 and cum_fcf > 0:
        return _clean("Free cash flow generation", value,
                      "Generates free cash consistently — quality of business",
                      tip="FCF = CFO - Capex. A company that can't generate free cash after capex "
                          "isn't really self-funding; it's a capital-hungry perpetual borrower.",
                      weight=7)
    if pct_positive >= 0.4 and cum_fcf > 0:
        return _amber("Free cash flow generation", value,
                      "FCF lumpy but positive cumulatively — investigate capex cycles",
                      tip="Lumpy FCF is normal for companies with large capex cycles. Check "
                          "management's justification for each big capex year.",
                      weight=7)
    return _red("Free cash flow generation", value,
                "Rarely generates free cash — capital-destructive business",
                tip="If FCF is persistently negative or barely breakeven over 5+ years, capex is "
                    "eating all the operating cash. The business needs constant external capital.",
                weight=7)


# ─── 8. Misc / Other Expenses trend ──────────────────────────────────────

def check_misc_expenses(cur, stock_name, isin=None):
    other_exp = _fund_series(cur, stock_name, "pl", "other expenses", isin=isin)
    sales = _fund_series(cur, stock_name, "pl", "sales", isin=isin)
    res = _valid_series(other_exp, sales, min_years=3)
    if not res:
        return _na("Miscellaneous expense trend", weight=4,
                   tip="Need Other Expenses + Sales for 3+ years.")

    other_v, sales_v = res
    rates = [o / s * 100 for o, s in zip(other_v, sales_v) if s > 0]
    if not rates:
        return _na("Miscellaneous expense trend", weight=4)

    latest, mean_historical = rates[-1], sum(rates[:-1]) / max(len(rates) - 1, 1)
    value = f"Latest {latest:.1f}% of sales · prior avg {mean_historical:.1f}%"

    # Red if latest is 5pp higher than historical mean OR absolutely > 15%
    abs_flag = latest > 15
    rel_flag = (latest - mean_historical) > 5
    if abs_flag or rel_flag:
        return _red("Miscellaneous expense trend", value,
                    "Other Expenses unusually high — investigate line items",
                    tip="High or suddenly rising 'Other / Miscellaneous Expenses' can hide round-"
                        "tripping, bogus consultancy fees, or inflated vendor payments. Ask what's "
                        "in that line.",
                    weight=4)
    if latest > 10 or (latest - mean_historical) > 2:
        return _amber("Miscellaneous expense trend", value,
                      "Slight elevation vs history — worth a glance",
                      weight=4)
    return _clean("Miscellaneous expense trend", value,
                  "Other Expenses proportion stable and reasonable",
                  tip="Stable ratio of 'other expenses' to sales is a sign of clean books.",
                  weight=4)


# ─── 9. CWIP / Net Block ─────────────────────────────────────────────────

def check_cwip_to_netblock(cur, stock_name, isin=None):
    """High CWIP persistent over years = unfinished capex that never completes = suspected
    fictitious asset."""
    cwip = _fund_series(cur, stock_name, "balance_sheet", "capital work in progress", isin=isin)
    netblock = _fund_series(cur, stock_name, "balance_sheet", "net block", isin=isin)
    c, n = _latest(cwip), _latest(netblock)
    if c is None or n is None or n <= 0:
        return _na("CWIP vs Net Block", weight=4,
                   tip="Need CWIP + Net Block from Balance Sheet.")

    ratio = c / n
    value = f"CWIP ₹{c:.0f} Cr / Net Block ₹{n:.0f} Cr = {ratio:.2f}x"

    # Also check persistence — if CWIP is high for 3+ years, it's a bigger flag
    cwip_vals = _values(cwip)[-5:] if cwip else []
    nb_vals = _values(netblock)[-5:] if netblock else []
    persistently_high = False
    if len(cwip_vals) >= 3 and len(nb_vals) >= 3:
        ratios = [c/n for c, n in zip(cwip_vals, nb_vals) if n > 0]
        persistently_high = sum(1 for r in ratios if r > 0.3) >= 3

    if ratio < 0.2:
        return _clean("CWIP vs Net Block", value,
                      "CWIP is modest relative to productive assets",
                      tip="Capital Work in Progress that never converts to Net Block (i.e. capex never "
                          "completes) is a classic red flag for fictitious/overstated assets.",
                      weight=4)
    if ratio < 0.5 and not persistently_high:
        return _amber("CWIP vs Net Block", value,
                      "Elevated CWIP — normal during an expansion cycle",
                      weight=4)
    if persistently_high:
        return _red("CWIP vs Net Block", value,
                    "CWIP persistently high over multiple years — capex not completing",
                    tip="When CWIP stays > 30% of Net Block for 3+ years, the 'asset under "
                        "construction' may be fictitious. Classic red flag highlighted by SOIC.",
                    weight=4)
    return _amber("CWIP vs Net Block", value,
                  "High CWIP — monitor whether it converts to Net Block",
                  weight=4)


# ─── 10. Employee cost as % of sales ─────────────────────────────────────

def check_employee_cost(cur, stock_name, isin=None):
    emp = _fund_series(cur, stock_name, "pl", "employee cost", isin=isin)
    sales = _fund_series(cur, stock_name, "pl", "sales", isin=isin)
    s, e = _latest(sales), _latest(emp)
    if s is None or e is None or s <= 0:
        return _na("Employee cost trend", weight=3,
                   tip="Need Employee Cost + Sales.")

    latest_pct = e / s * 100
    # Compute 5yr average
    res = _valid_series(emp, sales, min_years=3)
    if res:
        emp_v, sales_v = res
        rates = [a/b*100 for a, b in zip(emp_v, sales_v) if b > 0]
        avg = sum(rates[:-1]) / max(len(rates) - 1, 1) if len(rates) > 1 else latest_pct
    else:
        avg = latest_pct

    value = f"Latest {latest_pct:.1f}% of sales · prior avg {avg:.1f}%"

    # Red flag: sudden spike >5pp (unusual salary hike)
    if latest_pct > avg + 5:
        return _red("Employee cost trend", value,
                    "Employee cost spiked sharply — possible siphoning via salary",
                    tip="Sudden jump in employee cost as % of sales can indicate promoter family "
                        "drawing outsized compensation (siphoning). Verify top exec remuneration "
                        "against industry peers.",
                    weight=3)
    if latest_pct > avg + 2:
        return _amber("Employee cost trend", value,
                      "Employee cost rising faster than sales — monitor",
                      weight=3)
    return _clean("Employee cost trend", value,
                  "Employee cost proportion stable",
                  tip="Sharp rises in employee cost without revenue growth often signal "
                      "promoter-family salary bloat.",
                  weight=3)


# ─── Manual items (external data needed) ─────────────────────────────────

MANUAL_CHECKS = [
    ("Contingent liabilities as % of networth",
     "Off-balance-sheet items. Read Annual Report 'Contingent Liabilities' note. >10% of networth is a red flag."),
    ("CARO / Auditor's report review",
     "Read the Auditor's Report and CARO annexure A/B. Any qualifications, adverse opinions, or lack of internal controls = major red flag."),
    ("Segmental revenue breakdown",
     "From Annual Report segmental note. Kwality-style fraud hides low-margin trading as 'sales'. Check the margin mix."),
    ("Sales to subsidiaries / related parties",
     "Read 'Related Party Transactions' note. RPT > 10% of sales warrants investigation (Kitex, Bharat Rasayan patterns)."),
    ("Management track record vs past claims",
     "Pull up past interviews/concalls from 3-5 years ago. Has management delivered on what they promised?"),
    ("Google / Moneylife / SEBI fraud search",
     "Google '[company name] fraud', '[promoter name] SEBI', '[company name] legal'. Read everything."),
    ("Glassdoor / LinkedIn employee signal",
     "High exec turnover or anonymous complaints on Glassdoor are leading indicators of trouble."),
    ("Industry / channel checks",
     "Call 2-3 customers or competitors. Ask about their experience. Vakrangee and Manapuram got caught this way."),
]


# ─── Orchestrator ────────────────────────────────────────────────────────

def evaluate_fraud(cur, stock_name, isin: str | None = None):
    """Run all fraud checks. Returns categorized results + summary.

    FIX 3: isin is threaded through each check so lookups hit fundamentals_long
    by ISIN first, name second. Protects against the silent-no_data failure
    mode when Trendlyne's stock_name differs from Screener's spelling.
    """
    income_checks = [
        check_cum_cfo_pat(cur, stock_name, isin=isin),
        check_depreciation_volatility(cur, stock_name, isin=isin),
        check_cash_yield(cur, stock_name, isin=isin),
        check_misc_expenses(cur, stock_name, isin=isin),
        check_employee_cost(cur, stock_name, isin=isin),
        check_dividend_payout_trend(cur, stock_name, isin=isin),
    ]
    bs_checks = [
        check_cwip_to_netblock(cur, stock_name, isin=isin),
        check_equity_dilution(cur, stock_name, isin=isin),
    ]
    cf_checks = [
        check_fcfe(cur, stock_name, isin=isin),
        check_sustainable_growth(cur, stock_name, isin=isin),
    ]

    sections = [
        ("Income statement forensics", income_checks),
        ("Balance sheet forensics", bs_checks),
        ("Cash flow & capital structure", cf_checks),
    ]

    all_checks = [c for _, checks in sections for c in checks]
    scored = [c for c in all_checks if c["status"] not in ("na",)]

    total_penalty = sum(c["penalty"] for c in all_checks)
    max_penalty = sum(c["weight"] for c in scored)
    fraud_score = 100 - round(total_penalty / max_penalty * 100) if max_penalty else 100

    red_count = sum(1 for c in all_checks if c["status"] == "red")
    amber_count = sum(1 for c in all_checks if c["status"] == "amber")
    clean_count = sum(1 for c in all_checks if c["status"] == "clean")
    na_count = sum(1 for c in all_checks if c["status"] == "na")

    # Verdict
    if red_count >= 3 or fraud_score < 40:
        verdict = "high_risk"
        verdict_label = "Multiple red flags"
    elif red_count >= 1 or fraud_score < 70:
        verdict = "elevated"
        verdict_label = "Some red flags raised"
    elif amber_count >= 3:
        verdict = "watch"
        verdict_label = "Worth closer look"
    else:
        verdict = "clean"
        verdict_label = "No fraud patterns detected"

    summary = {
        "red_count": red_count,
        "amber_count": amber_count,
        "clean_count": clean_count,
        "na_count": na_count,
        "total": len(all_checks),
        "fraud_score": fraud_score,   # 100 = clean, 0 = everything red
        "verdict": verdict,
        "verdict_label": verdict_label,
    }

    return {
        "sections": sections,
        "manual_checks": MANUAL_CHECKS,
        "summary": summary,
    }