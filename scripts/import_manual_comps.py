import argparse
import csv
import sqlite3
from pathlib import Path
from typing import Optional

DB_PATH = Path(__file__).resolve().parents[1] / "data" / "comics.db"
CSV_PATH = Path(__file__).resolve().parents[1] / "data" / "manual_comps.csv"


def to_float(v: str | None) -> Optional[float]:
    if v is None:
        return None
    s = str(v).strip().replace(",", "")
    if not s:
        return None
    try:
        return float(s)
    except Exception:
        return None


def to_int01(v: str | None) -> int:
    s = (v or "").strip().lower()
    return 1 if s in {"1", "true", "yes", "y"} else 0


def find_comic_id(conn: sqlite3.Connection, title: str, issue: str, year: Optional[int]) -> Optional[int]:
    q = """
      SELECT id, year FROM comics
      WHERE lower(title)=lower(?) AND cast(issue_sort as int)=?
      ORDER BY id DESC
    """
    rows = conn.execute(q, (title.strip(), int(issue))).fetchall()
    if not rows:
        return None
    if year is None:
        return rows[0][0]
    # prefer closest year
    rows = sorted(rows, key=lambda r: abs((r[1] or 0) - year))
    return rows[0][0]


def main():
    ap = argparse.ArgumentParser(description="Import manual external comps CSV into market_comps")
    ap.add_argument("--csv", default=str(CSV_PATH), help="Path to manual comps CSV")
    ap.add_argument("--db", default=str(DB_PATH), help="Path to SQLite DB")
    args = ap.parse_args()

    csv_path = Path(args.csv)
    if not csv_path.exists():
        raise SystemExit(f"CSV not found: {csv_path}")

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row

    inserted = 0
    skipped = 0

    with csv_path.open(newline="", encoding="utf-8") as f:
        r = csv.DictReader(f)
        for row in r:
            title = (row.get("title") or "").strip()
            issue = (row.get("issue") or "").strip()
            if not title or not issue:
                skipped += 1
                continue

            year = None
            try:
                year = int((row.get("year") or "").strip()) if (row.get("year") or "").strip() else None
            except Exception:
                year = None

            comic_id = find_comic_id(conn, title, issue, year)
            if not comic_id:
                skipped += 1
                continue

            source = (row.get("source") or "manual").strip().lower()
            listing_type = (row.get("listing_type") or "sold").strip().lower()
            if listing_type not in {"sold", "active", "offer"}:
                listing_type = "sold"

            price = to_float(row.get("price"))
            if price is None:
                skipped += 1
                continue

            before = conn.total_changes
            conn.execute(
                """
                INSERT OR IGNORE INTO market_comps
                (comic_id, source, listing_type, title, issue, grade_numeric, grade_company,
                 is_raw, is_signed, price, shipping, sold_date, url, match_score, raw_payload)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                """,
                (
                    comic_id,
                    source,
                    listing_type,
                    title,
                    issue,
                    to_float(row.get("grade_numeric")),
                    (row.get("grade_company") or "").strip() or None,
                    to_int01(row.get("is_raw")),
                    to_int01(row.get("is_signed")),
                    price,
                    (row.get("sold_date") or "").strip() or None,
                    (row.get("url") or "").strip() or None,
                    to_float(row.get("match_score")) or 0.95,
                    (row.get("notes") or "manual import"),
                ),
            )
            if conn.total_changes > before:
                inserted += 1

    conn.commit()
    conn.close()
    print(f"Imported manual comps: inserted={inserted}, skipped={skipped}")


if __name__ == "__main__":
    main()
