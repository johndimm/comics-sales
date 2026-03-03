#!/usr/bin/env python3
import argparse
import csv
import io
import json
import sys
from pathlib import Path

import requests
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.fetch_ebay_comps import (
    fetch_items,
    get_oauth_token,
    get_own_seller_markers,
    is_likely_sold_item,
    is_own_listing,
    likely_modern_high_grade_noise,
    parse_grade_signals,
    query_candidates,
    similarity_score,
    strict_title_issue_match,
)
from app.db import get_conn


def dhash_bytes(img_bytes: bytes, hash_size: int = 8) -> int:
    img = Image.open(io.BytesIO(img_bytes)).convert("L").resize((hash_size + 1, hash_size), Image.Resampling.LANCZOS)
    pixels = list(img.getdata())
    row_len = hash_size + 1
    value = 0
    for y in range(hash_size):
        row = pixels[y * row_len : (y + 1) * row_len]
        for x in range(hash_size):
            value <<= 1
            value |= 1 if row[x] > row[x + 1] else 0
    return value


def hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def fetch_image_hash(url: str) -> int | None:
    if not url:
        return None
    try:
        r = requests.get(url, timeout=20)
        if r.status_code != 200 or not r.content:
            return None
        return dhash_bytes(r.content)
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser(description="Report active listing filter reasons + image similarity to reference cover")
    ap.add_argument("--comic-id", type=int, required=True)
    ap.add_argument("--ref-image", required=True, help="Path to reference cover image")
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--min-score", type=float, default=0.45)
    ap.add_argument("--hash-threshold", type=int, default=16, help="max Hamming distance to consider image match")
    ap.add_argument("--out", default="data/active_photo_match_report.csv")
    args = ap.parse_args()

    conn = get_conn()
    t = conn.execute(
        """
        SELECT id, title, issue, year, grade_numeric,
               CASE WHEN cgc_cert IS NOT NULL AND TRIM(cgc_cert)<>'' THEN 1 ELSE 0 END AS is_slabbed
        FROM comics
        WHERE id=?
        """,
        (args.comic_id,),
    ).fetchone()
    conn.close()
    if not t:
        raise SystemExit(f"comic_id {args.comic_id} not found")

    target = dict(t)
    ref_path = Path(args.ref_image)
    if not ref_path.exists():
        raise SystemExit(f"ref image not found: {ref_path}")
    ref_hash = dhash_bytes(ref_path.read_bytes())

    token = get_oauth_token()
    own = get_own_seller_markers()

    rows = []
    seen = set()
    for q in query_candidates(target["title"], target["issue"], target["year"]):
        try:
            items = fetch_items(token, q, limit=args.limit, sold_only=False)
        except Exception as e:
            rows.append({"query": q, "reason": f"api_error:{e}", "title": "", "url": ""})
            continue

        for item in items:
            title = item.get("title") or ""
            url = (item.get("itemWebUrl") or "").strip() or title.strip().lower()
            if url in seen:
                continue
            seen.add(url)

            image_url = ((item.get("image") or {}).get("imageUrl")) or ""
            img_hash = fetch_image_hash(image_url)
            img_dist = hamming(ref_hash, img_hash) if img_hash is not None else None
            img_match = (img_dist is not None and img_dist <= args.hash_threshold)

            reason = "kept"
            detail = ""
            parsed = parse_grade_signals(title)
            score = similarity_score(target["grade_numeric"], int(target["is_slabbed"] or 0), parsed)
            price_val = ((item.get("price") or {}).get("value"))
            try:
                price = float(price_val) if price_val is not None else None
            except Exception:
                price = None

            if is_own_listing(item, own):
                reason = "own_listing"
            elif is_likely_sold_item(item):
                reason = "ended_listing_returned_in_active_search"
            elif not strict_title_issue_match(target["title"], target["issue"], target["year"], title):
                reason = "strict_title_issue_match_failed"
            elif score < args.min_score:
                reason = "below_min_score"
            elif price is None:
                reason = "missing_price"
            elif likely_modern_high_grade_noise(target["year"], parsed, price):
                reason = "modern_high_grade_noise"

            if img_match and reason != "kept":
                detail = f"photo_match_override_candidate dist={img_dist}"
            else:
                detail = f"score={score:.2f}, parsed_grade={parsed.get('grade_numeric')}, company={parsed.get('grade_company')}, img_dist={img_dist}"

            rows.append(
                {
                    "query": q,
                    "title": title,
                    "price": price_val,
                    "url": item.get("itemWebUrl") or "",
                    "image_url": image_url,
                    "reason": reason,
                    "detail": detail,
                    "img_dist": "" if img_dist is None else img_dist,
                    "img_match": img_match,
                }
            )

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=["query", "reason", "img_match", "img_dist", "title", "price", "detail", "url", "image_url"],
        )
        w.writeheader()
        w.writerows(rows)

    summary = {
        "total": len(rows),
        "kept": sum(1 for r in rows if r["reason"] == "kept"),
        "ruled_out": sum(1 for r in rows if r["reason"] != "kept"),
        "ruled_out_but_photo_match": sum(1 for r in rows if r["reason"] != "kept" and r.get("img_match")),
        "out": str(out),
    }
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
