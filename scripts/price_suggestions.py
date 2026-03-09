from statistics import median
import math
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.db import get_conn


def confidence_from_count(n):
    if n >= 8:
        return "high"
    if n >= 3:
        return "medium"
    return "low"


def ensure_tables(cur):
    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS price_suggestion_evidence (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          comic_id INTEGER NOT NULL,
          comp_id INTEGER NOT NULL,
          rank INTEGER,
          used_in_fmv INTEGER DEFAULT 1,
          created_at TEXT DEFAULT CURRENT_TIMESTAMP,
          FOREIGN KEY(comic_id) REFERENCES comics(id) ON DELETE CASCADE,
          FOREIGN KEY(comp_id) REFERENCES market_comps(id) ON DELETE CASCADE,
          UNIQUE(comic_id, comp_id)
        );
        CREATE INDEX IF NOT EXISTS idx_pse_comic ON price_suggestion_evidence(comic_id, rank);
        """
    )

    cols = {r[1] for r in cur.execute("PRAGMA table_info(price_suggestions)").fetchall()}
    if "universal_market_price" not in cols:
        cur.execute("ALTER TABLE price_suggestions ADD COLUMN universal_market_price REAL")
    if "qualified_market_price" not in cols:
        cur.execute("ALTER TABLE price_suggestions ADD COLUMN qualified_market_price REAL")
    if "active_anchor_price" not in cols:
        cur.execute("ALTER TABLE price_suggestions ADD COLUMN active_anchor_price REAL")
    if "active_count" not in cols:
        cur.execute("ALTER TABLE price_suggestions ADD COLUMN active_count INTEGER")


def _norm_title(s: str | None) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", (s or "").lower())).strip()


def dedupe_comp_rows(rows):
    out = []
    seen = set()
    for r in rows:
        key = (_norm_title(r["title"] if "title" in r.keys() else None), round(float(r["price"] or 0), 2), r["sold_date"])
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def median_val(vals):
    if not vals:
        return None
    s = sorted(float(v) for v in vals)
    n = len(s)
    m = n // 2
    if n % 2 == 1:
        return s[m]
    return (s[m - 1] + s[m]) / 2.0


def recency_weight(sold_date: str | None) -> float:
    # Date is critical for trend-aware FMV; heavily discount undated rows.
    if not sold_date:
        return 0.05
    try:
        dt = datetime.fromisoformat(str(sold_date).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_days = (datetime.now(timezone.utc) - dt).days
    except Exception:
        return 0.20

    if age_days <= 90:
        return 1.00
    if age_days <= 365:
        return 0.60
    if age_days <= 365 * 3:
        return 0.30
    return 0.10


def weighted_median(values_with_weights):
    if not values_with_weights:
        return None
    arr = sorted((float(v), max(0.0001, float(w))) for v, w in values_with_weights)
    total = sum(w for _, w in arr)
    acc = 0.0
    for v, w in arr:
        acc += w
        if acc >= total * 0.5:
            return v
    return arr[-1][0]


def grade_trend_price(rows, target_grade, is_slabbed_book=False):
    use_rows = rows
    if is_slabbed_book:
        certified = [r for r in rows if (r["grade_company"] or "").strip().upper() in {"CGC", "CBCS"}]
        if len(certified) >= 3:
            use_rows = certified

    pts = [
        (float(r["grade_numeric"]), float(r["price"]), recency_weight(r["sold_date"]))
        for r in use_rows
        if r["grade_numeric"] is not None and r["price"] is not None and float(r["price"]) > 0
    ]
    if target_grade is None or len(pts) < 2:
        return None

    tg = float(target_grade)
    local = [p for p in pts if abs(p[0] - tg) <= 1.5]
    if len(local) >= 3:
        pts = local

    if tg >= 9.0:
        bw = 0.22
    elif tg >= 8.0:
        bw = 0.35
    else:
        bw = 0.60

    wsum = 0.0
    lsum = 0.0
    for g, p, rw in pts:
        w = math.exp(-abs(g - tg) / bw) * rw
        wsum += w
        lsum += w * math.log(p)
    if wsum <= 0:
        return None
    return math.exp(lsum / wsum)


def main():
    conn = get_conn()
    cur = conn.cursor()
    ensure_tables(cur)

    comics = cur.execute("SELECT id, title, issue, qualified_flag, grade_numeric, cgc_cert FROM comics").fetchall()
    upserts = 0

    for c in comics:
        rows = cur.execute(
            """
            SELECT id, title, price, sold_date, grade_numeric, match_score, grade_company, is_raw FROM market_comps
            WHERE comic_id = ?
              AND listing_type = 'sold'
              AND price IS NOT NULL
            ORDER BY COALESCE(match_score, 0) DESC, sold_date DESC
            LIMIT 160
            """,
            (c["id"],),
        ).fetchall()
        rows = dedupe_comp_rows(rows)

        is_slabbed_book = bool((c["cgc_cert"] or "").strip())
        tgt_grade = c["grade_numeric"]

        # Keep all sold evidence rows (deduped), any grade.
        prices = [r["price"] for r in rows if r["price"] and r["price"] > 0]
        if not prices:
            # No sold comps — fall back to close-grade active listings as a rough FMV proxy.
            # This gives a working estimate while real sold data is sourced.
            active_close = cur.execute(
                """
                SELECT price FROM market_comps
                WHERE comic_id = ?
                  AND listing_type = 'active'
                  AND price IS NOT NULL
                  AND price > 0
                  AND (
                    ? IS NULL
                    OR (grade_numeric IS NOT NULL AND ABS(grade_numeric - ?) <= 1.0)
                  )
                ORDER BY COALESCE(match_score, 0) DESC
                LIMIT 30
                """,
                (c["id"], c["grade_numeric"], c["grade_numeric"]),
            ).fetchall()
            active_fallback_prices = [r["price"] for r in active_close if r["price"] and r["price"] > 0]
            if not active_fallback_prices:
                cur.execute("DELETE FROM price_suggestion_evidence WHERE comic_id = ?", (c["id"],))
                cur.execute("DELETE FROM price_suggestions WHERE comic_id = ?", (c["id"],))
                continue

            # Use 25th-percentile of close-grade active prices as conservative FMV proxy
            # (active asks skew high; 25th percentile is closer to actual clearing price).
            sorted_active = sorted(float(p) for p in active_fallback_prices)
            q25_idx = max(0, int(len(sorted_active) * 0.25) - 1)
            active_fmv = round(sorted_active[q25_idx], 2)

            active_all_prices = [r["price"] for r in cur.execute(
                "SELECT price FROM market_comps WHERE comic_id=? AND listing_type='active' AND price IS NOT NULL AND price > 0",
                (c["id"],),
            ).fetchall() if r["price"] and r["price"] > 0]
            active_anchor = round(float(median(active_all_prices)), 2) if active_all_prices else None

            qual_mult = 0.6 if c["qualified_flag"] else 1.0
            cur.execute(
                """
                INSERT INTO price_suggestions (
                  comic_id, quick_sale, market_price, premium_price,
                  universal_market_price, qualified_market_price,
                  active_anchor_price, active_count,
                  confidence, basis_count, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(comic_id) DO UPDATE SET
                  quick_sale=excluded.quick_sale,
                  market_price=excluded.market_price,
                  premium_price=excluded.premium_price,
                  universal_market_price=excluded.universal_market_price,
                  qualified_market_price=excluded.qualified_market_price,
                  active_anchor_price=excluded.active_anchor_price,
                  active_count=excluded.active_count,
                  confidence=excluded.confidence,
                  basis_count=excluded.basis_count,
                  updated_at=CURRENT_TIMESTAMP
                """,
                (
                    c["id"],
                    round(active_fmv * 0.9 * qual_mult, 2),
                    round(active_fmv * qual_mult, 2),
                    round(active_fmv * 1.08 * qual_mult, 2),
                    round(active_fmv, 2),
                    round(active_fmv * 0.6, 2),
                    active_anchor,
                    len(active_all_prices),
                    "active_only",
                    0,
                ),
            )
            cur.execute("DELETE FROM price_suggestion_evidence WHERE comic_id = ?", (c["id"],))
            upserts += 1
            continue

        active_rows = cur.execute(
            """
            SELECT price FROM market_comps
            WHERE comic_id = ?
              AND listing_type = 'active'
              AND price IS NOT NULL
            ORDER BY COALESCE(match_score, 0) DESC
            LIMIT 20
            """,
            (c["id"],),
        ).fetchall()
        active_prices = [r["price"] for r in active_rows if r["price"] and r["price"] > 0]

        # Primary FMV: recency-weighted trend estimate at target grade.
        trend_at_grade = grade_trend_price(rows, tgt_grade, is_slabbed_book=is_slabbed_book)
        if trend_at_grade is not None:
            universal_market = round(trend_at_grade * 1.05, 2)
        else:
            # Fallback: recency-weighted median of all sold comps.
            wm = weighted_median([(float(r['price']), recency_weight(r['sold_date'])) for r in rows if r['price'] and r['price'] > 0])
            universal_market = round(float(wm if wm is not None else median(prices)), 2)

        # Downtrend guard: if same-grade band is clearly declining, temper valuation.
        trend_label = "flat"
        trend_pct = None
        if tgt_grade is not None:
            band = [r for r in rows if r['grade_numeric'] is not None and abs(float(r['grade_numeric']) - float(tgt_grade)) <= 0.5 and float(r['price'] or 0) > 0]
            def _parse_dt(s):
                try:
                    if not s:
                        return None
                    dt = datetime.fromisoformat(str(s).replace('Z','+00:00'))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    return dt
                except Exception:
                    return None
            now = datetime.now(timezone.utc)
            recent = [float(r['price']) for r in band if (_parse_dt(r['sold_date']) and (now - _parse_dt(r['sold_date'])).days <= 365)]
            prior = [float(r['price']) for r in band if (_parse_dt(r['sold_date']) and 365 < (now - _parse_dt(r['sold_date'])).days <= 365*3)]
            if len(recent) >= 2 and len(prior) >= 2:
                rmed = median_val(recent)
                pmed = median_val(prior)
                if rmed is not None and pmed and pmed > 0:
                    trend_pct = ((rmed - pmed) / pmed) * 100.0
                    if trend_pct <= -12:
                        trend_label = 'falling'
                    elif trend_pct >= 12:
                        trend_label = 'rising'

        # High-grade guardrail: if a very close higher-grade sale exists, keep this
        # valuation reasonably close to it (non-linear premium behavior near top grades).
        if tgt_grade is not None and float(tgt_grade) >= 9.0:
            higher = [float(r["price"]) for r in rows if r["grade_numeric"] is not None and float(r["grade_numeric"]) >= float(tgt_grade) + 0.1 and float(r["grade_numeric"]) <= float(tgt_grade) + 0.4 and float(r["price"]) > 0]
            if higher:
                universal_market = round(max(universal_market, max(higher) * 0.80), 2)

        # Slabbed guardrail: keep slab valuation anchored to nearby slab sales.
        if is_slabbed_book and tgt_grade is not None:
            slab_vals = {}
            for r in rows:
                if float(r["price"]) <= 0:
                    continue
                if (r["grade_company"] or "").strip().upper() not in {"CGC", "CBCS"}:
                    continue
                if r["grade_numeric"] is None:
                    continue
                g = float(r["grade_numeric"])
                slab_vals.setdefault(g, []).append(float(r["price"]))

            slab_pts = []
            for g, vals in slab_vals.items():
                # Use robust central value per grade bucket (median), not top sale.
                # This avoids old outlier highs masking current declines.
                med = median_val(vals)
                if med is not None:
                    slab_pts.append((g, float(med)))
            slab_pts.sort(key=lambda t: t[0])

            # If we have certified comps strictly below and above target grade,
            # enforce interpolation between those neighbor buckets.
            # This prevents exact-grade outliers from pinning FMV to the lower bound.
            below = [p for p in slab_pts if p[0] < float(tgt_grade)]
            above = [p for p in slab_pts if p[0] > float(tgt_grade)]
            if below and above:
                gb, pb = max(below, key=lambda t: t[0])
                ga, pa = min(above, key=lambda t: t[0])
                if ga > gb:
                    t = (float(tgt_grade) - gb) / (ga - gb)
                    interp = pb + t * (pa - pb)
                    universal_market = round(max(universal_market, interp), 2)

            # Fallback anchor: nearby certified median within ±0.5
            slab_near = [p for g, p in slab_pts if abs(g - float(tgt_grade)) <= 0.5]
            if len(slab_near) >= 2:
                slab_med = median_val(slab_near)
                universal_market = round(max(universal_market, slab_med), 2)

            # Also do not price a slab below comparable raw sales at same grade band.
            raw_near = [
                float(r["price"]) for r in rows
                if float(r["price"]) > 0
                and (r["grade_company"] or "").strip() == ""
                and r["grade_numeric"] is not None
                and abs(float(r["grade_numeric"]) - float(tgt_grade)) <= 0.5
            ]
            if raw_near:
                universal_market = round(max(universal_market, max(raw_near) * 1.05), 2)

            # Monotonic sanity guard for slabs:
            # if nearby *higher* certified grades are selling lower, cap this grade below them.
            higher_near = [
                float(r["price"]) for r in rows
                if float(r["price"]) > 0
                and (r["grade_company"] or "").strip().upper() in {"CGC", "CBCS"}
                and r["grade_numeric"] is not None
                and float(r["grade_numeric"]) > float(tgt_grade)
                and float(r["grade_numeric"]) <= float(tgt_grade) + 2.0
            ]
            if higher_near:
                higher_med = median_val(higher_near)
                if higher_med is not None:
                    universal_market = round(min(universal_market, higher_med * 0.98), 2)

        qualified_market = round(universal_market * 0.6, 2)

        qual_mult = 0.6 if c["qualified_flag"] else 1.0
        quick = round(universal_market * 0.9 * qual_mult, 2)
        market = round(universal_market * qual_mult, 2)

        premium_mult = 1.15
        if trend_label == 'falling':
            premium_mult = 1.08
        elif trend_label == 'rising':
            premium_mult = 1.18

        premium = round(universal_market * premium_mult * qual_mult, 2)
        conf = confidence_from_count(len(prices))

        active_anchor_price = None
        if active_prices:
            active_anchor_price = round(float(median(active_prices)), 2)

        cur.execute(
            """
            INSERT INTO price_suggestions (
              comic_id, quick_sale, market_price, premium_price,
              universal_market_price, qualified_market_price,
              active_anchor_price, active_count,
              confidence, basis_count, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(comic_id) DO UPDATE SET
              quick_sale=excluded.quick_sale,
              market_price=excluded.market_price,
              premium_price=excluded.premium_price,
              universal_market_price=excluded.universal_market_price,
              qualified_market_price=excluded.qualified_market_price,
              active_anchor_price=excluded.active_anchor_price,
              active_count=excluded.active_count,
              confidence=excluded.confidence,
              basis_count=excluded.basis_count,
              updated_at=CURRENT_TIMESTAMP
            """,
            (
                c["id"],
                quick,
                market,
                premium,
                universal_market,
                qualified_market,
                active_anchor_price,
                len(active_prices),
                conf,
                len(prices),
            ),
        )

        cur.execute("DELETE FROM price_suggestion_evidence WHERE comic_id = ?", (c["id"],))
        for idx, r in enumerate(rows, start=1):
            cur.execute(
                """
                INSERT OR IGNORE INTO price_suggestion_evidence (comic_id, comp_id, rank, used_in_fmv)
                VALUES (?, ?, ?, 1)
                """,
                (c["id"], r["id"], idx),
            )

        upserts += 1

    conn.commit()
    conn.close()
    print(f"Updated {upserts} price suggestion rows + FMV evidence links")


if __name__ == "__main__":
    main()
