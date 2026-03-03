import argparse
import csv
import re
from datetime import datetime
from pathlib import Path

OUT_DEFAULT = Path(__file__).resolve().parents[1] / "data" / "manual_comps.csv"

ROW_RE = re.compile(
    r"(?P<grade>\d+\.\d)\s+[A-Za-z /+\-\[\]\(\)]+\s+\$(?P<fmv>[\d,]+)\s+\$(?P<last>[\d,]+)\s+(?P<date>\d{2}/\d{2}/\d{2})\*?"
)


def ensure_csv(path: Path):
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "source",
                "listing_type",
                "title",
                "issue",
                "year",
                "grade_numeric",
                "grade_company",
                "is_raw",
                "is_signed",
                "price",
                "sold_date",
                "url",
                "match_score",
                "notes",
            ]
        )


def main():
    ap = argparse.ArgumentParser(description="Parse CovrPrice text paste into manual comps CSV")
    ap.add_argument("--title", required=True)
    ap.add_argument("--issue", required=True)
    ap.add_argument("--year", type=int, required=True)
    ap.add_argument("--input", required=True, help="Text file containing CovrPrice pasted text")
    ap.add_argument("--out", default=str(OUT_DEFAULT))
    args = ap.parse_args()

    txt = Path(args.input).read_text(encoding="utf-8", errors="ignore")

    u = txt.upper()
    start = u.find("SLABBED COMIC SALES")
    end = u.find("ISSUE SUMMARY")
    slab_txt = txt[start:end] if start != -1 and end != -1 and end > start else txt

    rows = []
    for m in ROW_RE.finditer(slab_txt):
        grade = float(m.group("grade"))
        last_sale = float(m.group("last").replace(",", ""))
        sold_date = datetime.strptime(m.group("date"), "%m/%d/%y").strftime("%Y-%m-%d")
        rows.append(
            {
                "source": "covrprice",
                "listing_type": "sold",
                "title": args.title,
                "issue": str(args.issue),
                "year": str(args.year),
                "grade_numeric": f"{grade:.1f}",
                "grade_company": "CGC",
                "is_raw": "0",
                "is_signed": "0",
                "price": f"{last_sale:.2f}",
                "sold_date": sold_date,
                "url": "",
                "match_score": "0.97",
                "notes": "covrprice pasted slab table",
            }
        )

    out = Path(args.out)
    ensure_csv(out)
    with out.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=[
            "source", "listing_type", "title", "issue", "year", "grade_numeric", "grade_company",
            "is_raw", "is_signed", "price", "sold_date", "url", "match_score", "notes"
        ])
        for r in rows:
            w.writerow(r)

    print(f"Parsed {len(rows)} slab rows into {out}")


if __name__ == "__main__":
    main()
