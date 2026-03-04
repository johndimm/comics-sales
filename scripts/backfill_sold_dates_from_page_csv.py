#!/usr/bin/env python3
import argparse
import csv
import re
import sqlite3
from datetime import datetime
from pathlib import Path

LOT_RE = re.compile(r"\b(lot|set\s+of|lot\s+of)\b", re.I)
GRADE_RE = re.compile(r"\bCGC\s*(10\.0|9\.[0-9]|8\.[0-9]|7\.[0-9]|6\.[0-9]|5\.[0-9]|4\.[0-9]|3\.[0-9]|2\.[0-9]|1\.[0-9]|0\.[0-9])\b", re.I)
ANY_GRADE_RE = re.compile(r"\b(10\.0|9\.[0-9]|8\.[0-9]|7\.[0-9]|6\.[0-9]|5\.[0-9]|4\.[0-9]|3\.[0-9]|2\.[0-9]|1\.[0-9]|0\.[0-9])\b")


def parse_money(s: str):
    if not s:
        return None
    try:
        return float(s.replace("$", "").replace(",", "").strip())
    except Exception:
        return None


def parse_sold_date(s: str):
    if not s:
        return None
    s = s.strip()
    try:
        return datetime.strptime(s, "%b %d, %Y").date().isoformat()
    except Exception:
        return None


def parse_grade(title: str):
    t = title or ""
    m = GRADE_RE.search(t)
    if m:
        return float(m.group(1))
    m2 = ANY_GRADE_RE.search(t)
    if m2:
        return float(m2.group(1))
    return None


def clean_title(title: str):
    return (title or "").replace("Opens in a new window or tab", "").strip()


def main():
    ap = argparse.ArgumentParser(description="Backfill/replace eBay sold comps from sold-page CSV export")
    ap.add_argument("--db", default="data/comics.db")
    ap.add_argument("--comic-id", type=int, required=True)
    ap.add_argument("--issue", required=True)
    ap.add_argument("--csv", required=True, help="CSV with columns: itemId,soldText,price,title")
    ap.add_argument("--replace", action="store_true", help="Delete existing ebay sold rows for comic_id first")
    args = ap.parse_args()

    rows = []
    with open(args.csv, newline="", encoding="utf-8") as f:
        r = csv.DictReader(f)
        for x in r:
            iid = (x.get("itemId") or "").strip()
            sold = parse_sold_date(x.get("soldText") or "")
            price = parse_money(x.get("price") or "")
            title = clean_title(x.get("title") or "")
            if not iid or not sold or price is None or not title:
                continue
            if LOT_RE.search(title):
                continue
            grade = parse_grade(title)
            rows.append((iid, sold, price, title, grade))

    conn = sqlite3.connect(args.db)
    cur = conn.cursor()

    if args.replace:
        cur.execute("DELETE FROM market_comps WHERE comic_id=? AND source='ebay' AND listing_type='sold'", (args.comic_id,))

    inserted = 0
    for iid, sold, price, title, grade in rows:
        url = f"https://www.ebay.com/itm/{iid}"
        cur.execute(
            """
            INSERT INTO market_comps
            (comic_id, source, platform, listing_type, title, issue, grade_numeric, grade_company,
             is_raw, is_signed, price, shipping, sold_date, url, match_score, raw_payload)
            VALUES (?, 'ebay', 'ebay', 'sold', ?, ?, ?, 'CGC', 0, 0, ?, 0, ?, ?, 0.90, ?)
            """,
            (args.comic_id, title, args.issue, grade, price, sold, url, f"sold-page csv {iid}"),
        )
        inserted += 1

    conn.commit()
    print(f"loaded_rows={len(rows)} inserted={inserted}")
    for d, c in cur.execute(
        "SELECT COALESCE(sold_date,'NULL') d, COUNT(*) c FROM market_comps WHERE comic_id=? AND source='ebay' AND listing_type='sold' GROUP BY COALESCE(sold_date,'NULL') ORDER BY d DESC LIMIT 15",
        (args.comic_id,),
    ):
        print(d, c)
    conn.close()


if __name__ == "__main__":
    main()
