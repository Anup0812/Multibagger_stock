"""Stock name <-> filename matching utilities.

Goal: when a user drops a Screener.in xlsx like "Force_Motors.xlsx" into
/data/fundamental, we need to find the canonical Trendlyne stock name
("Force Motors Ltd.") and ISIN it represents.
"""
from __future__ import annotations
import re
import os
from typing import Optional

# Common corporate suffixes to strip
SUFFIXES = [
    " ltd.", " limited", " ltd", " pvt ltd", " pvt. ltd.", " pvt. ltd",
    " private limited", " private ltd", " corp.", " corporation",
    " inc.", " inc", " co.", " company", " pcl", " plc",
]


def normalize(name: str) -> str:
    """Lowercase, strip suffixes, collapse whitespace and punctuation."""
    if not name:
        return ""
    n = str(name).lower().strip()
    # Replace underscores/hyphens with spaces
    n = n.replace("_", " ").replace("-", " ")
    # Strip suffixes
    for s in SUFFIXES:
        if n.endswith(s):
            n = n[: -len(s)]
            break
    # Remove punctuation except &
    n = re.sub(r"[^\w\s&]", " ", n)
    # Collapse whitespace
    n = re.sub(r"\s+", " ", n).strip()
    return n


def filename_to_query(filepath: str) -> str:
    """Turn /path/to/Force_Motors.xlsx into 'force motors' for lookup."""
    base = os.path.splitext(os.path.basename(filepath))[0]
    return normalize(base)


def find_isin(conn, query_name: str) -> Optional[tuple[str, str]]:
    """Return (isin, canonical_name) for a normalized name, or None.

    Tries (in order): alias table, exact normalized match, prefix match.
    """
    cur = conn.cursor()

    # 1. Alias table
    cur.execute("SELECT isin FROM aliases WHERE alias = ?", (query_name,))
    r = cur.fetchone()
    if r:
        cur.execute("SELECT isin, stock_name FROM stocks WHERE isin = ?", (r["isin"],))
        s = cur.fetchone()
        if s:
            return (s["isin"], s["stock_name"])

    # 2. Exact normalized match against stocks table
    cur.execute("SELECT isin, stock_name FROM stocks")
    candidates = cur.fetchall()
    for s in candidates:
        if normalize(s["stock_name"]) == query_name:
            return (s["isin"], s["stock_name"])

    # 3. Prefix match (>= 3 words) — guards against "Bank" matching everything
    if len(query_name.split()) >= 1:
        for s in candidates:
            ns = normalize(s["stock_name"])
            if ns.startswith(query_name + " ") or query_name.startswith(ns + " "):
                return (s["isin"], s["stock_name"])

    # 4. Loose contains match (only if query is sufficiently distinctive)
    if len(query_name) >= 6 and len(query_name.split()) >= 1:
        hits = [s for s in candidates if query_name in normalize(s["stock_name"])]
        if len(hits) == 1:
            return (hits[0]["isin"], hits[0]["stock_name"])

    return None


def add_alias(conn, alias: str, isin: str):
    """Persist a manual alias for future lookups."""
    cur = conn.cursor()
    cur.execute(
        "INSERT OR REPLACE INTO aliases (alias, isin) VALUES (?, ?)",
        (normalize(alias), isin),
    )
    conn.commit()
