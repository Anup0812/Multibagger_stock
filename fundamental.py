"""Parser for the Screener.in standard Excel template (per-stock fundamental file).

The visible 'Profit & Loss', 'Quarters', 'Balance Sheet', 'Cash Flow' sheets are
formula-driven pivots; the actual numerical history lives only in 'Data Sheet'.

Data Sheet layout (Screener v2.x):
  - B1 = company name
  - There are 4 named sections inside Data Sheet:
       PROFIT & LOSS, QUARTERS, BALANCE SHEET, CASH FLOW
    each preceded by a header row containing dates (like 'Mar-24', 'Mar-25').
    Underneath, line items in column A and dated values in B onwards.
"""
from __future__ import annotations
import datetime as dt
from openpyxl import load_workbook


def _is_date_header(cell):
    if cell is None:
        return False
    if isinstance(cell, dt.datetime):
        return True
    s = str(cell).strip()
    # Examples: 'Mar 2024', 'Mar-24', 'Mar 2025', 'TTM', 'Best Case', 'Worst Case'
    if not s:
        return False
    months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    if any(s.startswith(m) for m in months):
        return True
    if s.upper() in ("TTM", "TRAILING", "BEST CASE", "WORST CASE"):
        return True
    return False


def _format_period(cell):
    if isinstance(cell, dt.datetime):
        return cell.strftime("%b-%Y")
    return str(cell).strip()


SECTION_KEYS = {
    "PROFIT & LOSS": "pl",
    "QUARTERS": "quarterly",
    "BALANCE SHEET": "balance_sheet",
    "CASH FLOW": "cash_flow",
}


def parse_screener_data_sheet(filepath: str) -> list[dict]:
    """Read the Data Sheet of a Screener xlsx, return long-format rows."""
    wb = load_workbook(filepath, data_only=True, read_only=True)
    if "Data Sheet" not in wb.sheetnames:
        wb.close()
        return []
    ws = wb["Data Sheet"]
    rows = list(ws.iter_rows(values_only=True))
    wb.close()
    if not rows:
        return []

    # Company name from row 1, column B
    company = None
    for r_idx in range(min(5, len(rows))):
        for c_idx in range(min(3, len(rows[r_idx]) if rows[r_idx] else 0)):
            v = rows[r_idx][c_idx]
            if isinstance(v, str) and "COMPANY NAME" in v.upper():
                if c_idx + 1 < len(rows[r_idx]):
                    company = str(rows[r_idx][c_idx + 1]).strip()
        if company:
            break

    out = []
    current_section = None
    current_periods: list[tuple[int, str]] = []  # list of (column_index, period_label)

    for r_idx, row in enumerate(rows):
        if row is None:
            continue
        first = row[0]
        # Detect section heading (strip trailing punctuation like "CASH FLOW:")
        if isinstance(first, str):
            up = first.strip().rstrip(":").rstrip(".").strip().upper()
            if up in SECTION_KEYS:
                current_section = SECTION_KEYS[up]
                current_periods = []
                # The next non-empty row that has multiple date-like cells is the period header
                for look in range(r_idx + 1, min(r_idx + 5, len(rows))):
                    look_row = rows[look]
                    if look_row is None:
                        continue
                    date_cols = [(i, _format_period(look_row[i]))
                                 for i in range(1, len(look_row))
                                 if _is_date_header(look_row[i])]
                    if len(date_cols) >= 2:
                        current_periods = date_cols
                        break
                continue

        if not current_section or not current_periods:
            continue

        # Line item rows: column A is text (the metric), column B+ are numbers
        if not isinstance(first, str):
            continue
        line_item = first.strip()
        # Skip blank rows AND any row matching a section header (with or without trailing colon)
        if not line_item or line_item.rstrip(":").rstrip(".").strip().upper() in SECTION_KEYS:
            continue
        # Also skip misc header rows (PRICE:, DERIVED:, META) that have trailing colons
        # and no corresponding SECTION_KEYS entry — these are reference rows in Screener sheets.
        if line_item.endswith(":") and line_item.strip(":").isupper():
            continue
        # Skip rows that don't have any numeric values
        had_numeric = False
        for col_i, period in current_periods:
            if col_i >= len(row):
                continue
            v = row[col_i]
            if isinstance(v, (int, float)) and v == v:  # not NaN
                had_numeric = True
                out.append({
                    "isin": None,
                    "stock_name": company,
                    "statement": current_section,
                    "line_item": line_item,
                    "period": period,
                    "value": float(v),
                })
        # Even if some rows are mostly blank we still emit numeric ones

    return out
