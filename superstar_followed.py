"""Copycat Investing — track stocks bought by named superstar investors.

Reads `data/superstar_followed.txt` (one investor name per line) and, for
each name, finds matching rows in the daily_deals table whose client_name
fuzzy-matches that name. Returns one section per named investor, listing
recent purchases as a watchlist for copycat investing.

Why fuzzy matching: Trendlyne's `client_name` strings vary by feed and
by day. The same investor might appear as "Rakesh Jhunjhunwala",
"RAKESH JHUNJHUNWALA", "Rakesh Radheshyam Jhunjhunwala", or even just
"Jhunjhunwala Rakesh" depending on how the disclosure was filed. We
tokenise both sides, drop common corporate suffixes (HUF, Ltd, PACs),
and require all tokens of the followed name to appear in the client
name. That gives us "Rakesh Jhunjhunwala" matching all four spellings
above without also catching unrelated parties named just "Rakesh".

File format (data/superstar_followed.txt):
    # Comments and blank lines are ignored
    Rakesh Jhunjhunwala
    Dolly Khanna
    Vijay Kedia

The dashboard renders one section per non-empty line. Adding a new
investor is as simple as appending the line and reloading the page —
no restart, no DB migration.
"""
from __future__ import annotations
import os
import re
import logging
from typing import Iterable

log = logging.getLogger("superstar_followed")

FOLLOWED_FILE = os.path.join(os.path.dirname(__file__), "data", "superstar_followed.txt")

# Tokens that show up in client_name strings but carry no identifying
# weight — stripping them before tokenisation prevents accidental
# matches via these noise words.
NOISE_TOKENS = {
    "huf", "ltd", "limited", "pvt", "private", "co", "company", "corp",
    "corporation", "inc", "trust", "trustee", "trusteeship", "&", "and",
    "pacs", "pac", "&pacs", "and pacs",
    "the", "a", "an", "of",
    "mr", "mrs", "ms", "shri", "smt", "dr",
}


def _tokenise(name: str) -> set[str]:
    """Lower-case, strip punctuation, drop noise tokens. Returns a set so
    word order doesn't matter ("Jhunjhunwala Rakesh" ≡ "Rakesh
    Jhunjhunwala")."""
    if not name:
        return set()
    cleaned = re.sub(r"[^a-z0-9 ]+", " ", name.lower())
    tokens = {t for t in cleaned.split() if t and t not in NOISE_TOKENS}
    return tokens


def _matches(followed_tokens: set[str], client_name: str) -> bool:
    """A client_name matches a followed name when ALL of the followed
    name's tokens appear in the client name's token set.

    Examples (followed = "Rakesh Jhunjhunwala", tokens = {rakesh, jhunjhunwala}):
      "Rakesh Jhunjhunwala"                 ✓ (exact)
      "RAKESH JHUNJHUNWALA"                 ✓ (case-insensitive)
      "Rakesh Radheshyam Jhunjhunwala"      ✓ (extra middle name OK)
      "Rakesh Jhunjhunwala HUF"             ✓ (HUF is noise)
      "Rakesh Sharma"                       ✗ (jhunjhunwala missing)
      "Bhavik Jhunjhunwala"                 ✗ (rakesh missing)

    Single-token followed names (e.g. just "Khanna") will match anything
    containing that token — by design, so users can deliberately follow
    a family/firm name. If precision matters, write the full name.
    """
    if not followed_tokens:
        return False
    client_tokens = _tokenise(client_name)
    return followed_tokens.issubset(client_tokens)


def load_followed_names() -> list[str]:
    """Read superstar_followed.txt. Comments (#…) and blank lines skipped.

    Order is preserved — the dashboard renders sections in file order so
    the user can prioritise their list by editing the file.

    Missing file = empty list (feature simply doesn't appear on
    dashboard, no error).
    """
    try:
        with open(FOLLOWED_FILE, "r", encoding="utf-8") as f:
            raw = f.readlines()
    except FileNotFoundError:
        return []
    except OSError as e:
        log.warning("Could not read %s: %s", FOLLOWED_FILE, e)
        return []

    out: list[str] = []
    for line in raw:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        out.append(line)
    return out


def get_superstar_purchases(conn, max_per_star: int = 30,
                            days_lookback: int = 365) -> list[dict]:
    """For each followed investor, find their recent buys in daily_deals.

    Returns one dict per followed investor:
        {
          "name":           "Rakesh Jhunjhunwala",     # as written in file
          "matched_clients": {"RAKESH JHUNJHUNWALA HUF",
                              "Rakesh Radheshyam Jhunjhunwala"},
          "purchases":      [ {isin, stock_name, sector, deal_date,
                                client_name, deal_kind, action,
                                quantity, traded_pct, post_holding,
                                price, market_cap, current_price,
                                pe_ttm, market_reaction, ...}, ...],
        }

    Returns an empty list when the followed file is missing or empty —
    callers should treat that as "feature off" rather than an error.

    Implementation note: we do the fuzzy match in Python rather than via
    SQL `LIKE` because SQL LIKE doesn't handle token reordering or
    noise-stripping. The cost is one full scan of distinct client_names
    per call (a few thousand rows) — trivial relative to a Yahoo round-trip.
    """
    followed = load_followed_names()
    if not followed:
        return []

    cur = conn.cursor()

    # Pull every distinct client_name that's appeared in a buy-class deal,
    # with its action so we can filter to acquisitions. We're casting a
    # wide net here (any deal_kind) and will filter to buys at the
    # purchase-row level.
    cur.execute(
        """SELECT DISTINCT client_name FROM daily_deals
           WHERE client_name IS NOT NULL AND TRIM(client_name) != ''"""
    )
    all_client_names = [r["client_name"] for r in cur.fetchall()]

    # Pre-tokenise once — important: the per-row matching that follows
    # would re-tokenise thousands of times otherwise.
    tokenised_clients = {n: _tokenise(n) for n in all_client_names}

    # Buy-action set kept inline rather than imported from signals.py
    # to keep this module standalone (signals.py imports a lot).
    BUY_LABELS = {
        "acquisition", "purchase", "bought", "buy", "allotment",
        "market purchase", "off market purchase", "off-market purchase",
    }

    out = []
    for name in followed:
        followed_tokens = _tokenise(name)
        if not followed_tokens:
            continue
        # Find every client_name whose token set is a superset.
        matched_clients = {
            cn for cn, ct in tokenised_clients.items()
            if followed_tokens.issubset(ct)
        }
        if not matched_clients:
            out.append({
                "name": name,
                "matched_clients": set(),
                "purchases": [],
                "n_purchases": 0,
                "n_unique_stocks": 0,
            })
            continue

        # Pull recent buys by any of these clients, joining stocks +
        # monthly_snapshot for the standard sidebar context the user
        # already sees on other dashboard sections.
        placeholders = ",".join("?" * len(matched_clients))
        cur.execute(
            f"""SELECT d.deal_date, d.isin, d.stock_name, d.client_name,
                       d.client_category, d.action, d.quantity,
                       d.traded_pct, d.post_holding, d.price, d.deal_kind,
                       s.sector,
                       ms.market_cap, ms.current_price, ms.pe_ttm,
                       ms.year_change_pct,
                       mc.classification AS market_reaction,
                       mc.three_month_change_pct AS mc_3m
                FROM daily_deals d
                LEFT JOIN stocks s ON s.isin = d.isin
                LEFT JOIN monthly_snapshot ms
                       ON ms.isin = d.isin
                       AND ms.snapshot_month = (SELECT MAX(snapshot_month)
                                                FROM monthly_snapshot
                                                WHERE isin = d.isin)
                LEFT JOIN market_checks mc ON mc.isin = d.isin
                WHERE d.client_name IN ({placeholders})
                  AND d.isin IS NOT NULL
                  AND d.deal_date >= date('now', ?)
                ORDER BY d.deal_date DESC, d.isin""",
            (*matched_clients, f"-{days_lookback} days"),
        )
        all_rows = [dict(r) for r in cur.fetchall()]

        # Filter to buys only — copycat strategy is about following them IN,
        # not out. classify by the action label.
        purchases = [
            r for r in all_rows
            if (r.get("action") or "").strip().lower() in BUY_LABELS
        ]

        # Deduplicate by (isin, deal_date) — same investor can show up in
        # both Insider and SAST sheets for the same disclosure event.
        seen_keys = set()
        unique = []
        for r in purchases:
            key = (r["isin"], r["deal_date"], r["client_name"])
            if key in seen_keys:
                continue
            seen_keys.add(key)
            unique.append(r)
        unique = unique[:max_per_star]

        out.append({
            "name": name,
            "matched_clients": matched_clients,
            "purchases": unique,
            "n_purchases": len(unique),
            "n_unique_stocks": len({r["isin"] for r in unique}),
        })

    return out
