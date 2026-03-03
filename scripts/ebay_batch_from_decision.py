#!/usr/bin/env python3
import base64
import csv
import glob
import json
import os
import re
import shutil
import sqlite3
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv('.env')

BASE = 'https://api.ebay.com' if (os.getenv('EBAY_ENV') or 'production').lower().startswith('prod') else 'https://api.sandbox.ebay.com'
DB = Path('data/comics.db')
LEDGER = Path('data/api_offer_ledger.jsonl')
SRC_ROOT = Path('/home/john-dimm/Comics/comic-photos/PleaseGradeMe')
UP_ROOT = Path('/home/john-dimm/uploads')
CGC_PHOTO_ROOT = Path('data/cgc-photos')

SERIES_PREFIX = {
    'amazing spider-man': 'asm',
    'fantastic four': 'ff',
    'silver surfer': 'ss',
    'x-men': 'xmen',
}

KEY_ISSUE_NOTES = {
    ('amazing spider-man', '14'): 'First appearance of Green Goblin.',
    ('amazing spider-man', '31'): 'First Gwen Stacy and Harry Osborn (cameo).',
    ('amazing spider-man', '39'): 'Green Goblin identity revealed.',
    ('fantastic four', '48'): 'First Silver Surfer and first Galactus (cameo).',
    ('fantastic four', '49'): 'First full Galactus.',
    ('fantastic four', '50'): 'Silver Surfer turns against Galactus.',
    ('fantastic four', '52'): 'First appearance of Black Panther.',
    ('fantastic four', '56'): 'Part of the Lee/Kirby Doctor Doom and Klaw sequence that continues the early Wakanda/Black Panther arc from FF #52–53.',
    ('mighty thor', '134'): 'First appearance of the High Evolutionary (and the Man-Beast), introducing key Wundagore mythology in the Lee/Kirby Thor run.',
    ('x-men', '23'): 'A Silver Age original-team era issue from the Roy Thomas period, with classic school-era X-Men storytelling and character dynamics.',
}


def api_token():
    cid, sec, rt = os.getenv('EBAY_CLIENT_ID'), os.getenv('EBAY_CLIENT_SECRET'), os.getenv('EBAY_REFRESH_TOKEN')
    auth = base64.b64encode(f'{cid}:{sec}'.encode()).decode()
    scopes = ' '.join([
        'https://api.ebay.com/oauth/api_scope',
        'https://api.ebay.com/oauth/api_scope/sell.inventory',
        'https://api.ebay.com/oauth/api_scope/sell.account',
        'https://api.ebay.com/oauth/api_scope/sell.fulfillment',
        'https://api.ebay.com/oauth/api_scope/commerce.identity.readonly',
    ])
    r = requests.post(
        BASE + '/identity/v1/oauth2/token',
        headers={'Authorization': 'Basic ' + auth, 'Content-Type': 'application/x-www-form-urlencoded'},
        data={'grant_type': 'refresh_token', 'refresh_token': rt, 'scope': scopes},
        timeout=30,
    )
    r.raise_for_status()
    return r.json()['access_token']


def issue_num(issue):
    m = re.search(r'\d+', str(issue or ''))
    return str(int(m.group(0))) if m else str(issue or '').strip()


def load_existing():
    out = set()
    if not LEDGER.exists():
        return out
    for line in LEDGER.read_text(encoding='utf-8').splitlines():
        try:
            r = json.loads(line)
        except Exception:
            continue
        t = (r.get('title') or '').lower()
        m = re.search(r'^(.*?)\s*#\s*(\d+)', t)
        if m:
            out.add((m.group(1).strip(), str(int(m.group(2)))))
    return out


def load_pgm_links():
    p = Path('data/comp_targets_unsold.csv')
    links = {}
    if not p.exists():
        return links
    with p.open(newline='', encoding='utf-8') as f:
        rd = csv.DictReader(f)
        for r in rd:
            t = (r.get('title') or '').strip().lower()
            i = issue_num(r.get('issue'))
            gc = (r.get('grade_class') or '').strip()
            u = (r.get('community_url') or '').strip()
            if t and i and u:
                links[(t, i, gc)] = u
                links[(t, i, 'any')] = u
    return links


def issue_importance_text(title: str, issue: str):
    t = (title or '').strip().lower()
    i = issue_num(issue)

    if (t, i) in KEY_ISSUE_NOTES:
        base = KEY_ISSUE_NOTES[(t, i)]
        return f"{base} It sits in a well-known stretch of Marvel Silver Age continuity and reads as a strong character/story chapter even outside first-appearance collecting."

    try:
        inum = int(i)
    except Exception:
        inum = None

    if t == 'fantastic four':
        if inum is not None and inum <= 102:
            return f"Fantastic Four #{i} is from the Lee/Kirby Silver Age run and sits in one of Marvel's foundational family/sci-fi eras. It connects to major long-form continuity threads that many FF readers specifically chase."
        return f"Fantastic Four #{i} is part of Marvel's classic FF run with strong creator-era identity. It works well as both a standalone Silver Age read and as a bridge issue within larger arcs."

    if t == 'amazing spider-man':
        if inum is not None and inum <= 50:
            return f"Amazing Spider-Man #{i} is an early Silver Age issue from the Ditko/Romita era with classic Peter Parker storytelling. It sits in the formative stretch of the title where many defining supporting characters and rivalries were established."
        return f"Amazing Spider-Man #{i} is a classic run issue with recognizable era-specific tone and artwork. It fits naturally in run-building for readers focused on foundational Spider-Man continuity."

    if t == 'x-men':
        return f"X-Men #{i} is from the original-team Silver Age period with early school-era mutant dynamics. It reflects the pre-relaunch voice of the title and has strong historical context within the franchise's first run."

    return f"{title} #{i} is a vintage issue with period-correct storytelling and artwork. It fits naturally for readers building era runs and for collectors who want classic Marvel continuity in original format."


def fmt_grade(v):
    try:
        return f"{float(v):.1f}"
    except Exception:
        return str(v or '').strip()


def dynamic_ask_multiplier(row):
    market = float(row['market_price'] or 0)
    conf = (row['confidence'] or '').lower()
    slabbed = bool((row['cgc_cert'] or '').strip())
    active_count = int(row['active_count'] or 0)

    m = 1.05
    if slabbed:
        m += 0.03
    if conf == 'high':
        m += 0.02
    elif conf == 'low':
        m -= 0.02

    if market >= 1000:
        m += 0.03
    elif market >= 300:
        m += 0.01

    if active_count >= 8:
        m += 0.01
    elif active_count == 0:
        m -= 0.01

    return max(1.03, min(1.18, m))


def select_image_paths(folder: str, up_dir: Path | None) -> list[Path]:
    exts = {'.jpg', '.jpeg', '.png', '.webp'}
    merged: list[Path] = []
    seen = set()

    def add_path(p: Path):
        if p.is_file() and p.suffix.lower() in exts and p not in seen:
            merged.append(p)
            seen.add(p)

    # 1) Put slabbed photo set first from data/cgc-photos.
    if folder and CGC_PHOTO_ROOT.exists():
        pats = [
            f'{folder}_OBV.*',
            f'{folder}_REV.*',
            f'{folder}_*.*',
            f'{folder.upper()}_OBV.*',
            f'{folder.upper()}_REV.*',
            f'{folder.upper()}_*.*',
        ]
        for pat in pats:
            for p in sorted(CGC_PHOTO_ROOT.glob(pat)):
                add_path(p)

    # 2) Then include curated per-book upload folder photos (Please Grade Me / raw set).
    if up_dir and up_dir.exists():
        for p in sorted(up_dir.iterdir()):
            add_path(p)

    return merged


def upload_eps(token, image_paths: list[Path]):
    headers = {
        'X-EBAY-API-CALL-NAME': 'UploadSiteHostedPictures',
        'X-EBAY-API-COMPATIBILITY-LEVEL': '1231',
        'X-EBAY-API-SITEID': '0',
        'X-EBAY-API-IAF-TOKEN': token,
    }
    ns = {'e': 'urn:ebay:apis:eBLBaseComponents'}
    urls = []
    for pth in image_paths:
        p = str(pth)
        if not os.path.isfile(p):
            continue
        xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<UploadSiteHostedPicturesRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
            f'<PictureName>{os.path.basename(p)}</PictureName>'
            '<PictureSet>Standard</PictureSet>'
            '</UploadSiteHostedPicturesRequest>'
        )
        try:
            with open(p, 'rb') as fh:
                r = requests.post('https://api.ebay.com/ws/api.dll', data={'XML Payload': xml}, files={'file': (os.path.basename(p), fh, 'image/jpeg')}, headers=headers, timeout=60)
            if r.status_code != 200:
                continue
            root = ET.fromstring(r.text)
            fu = root.find('.//e:FullURL', ns)
            if fu is not None and fu.text:
                urls.append(fu.text)
        except Exception:
            continue
    return urls


def main():
    token = api_token()
    H = {'Authorization': f'Bearer {token}', 'Content-Type': 'application/json', 'Content-Language': 'en-US'}

    fp = requests.get(BASE + '/sell/account/v1/fulfillment_policy', headers=H, params={'marketplace_id': 'EBAY_US'}, timeout=30).json()['fulfillmentPolicies'][0]['fulfillmentPolicyId']
    pp = requests.get(BASE + '/sell/account/v1/payment_policy', headers=H, params={'marketplace_id': 'EBAY_US'}, timeout=30).json()['paymentPolicies'][0]['paymentPolicyId']
    rp = requests.get(BASE + '/sell/account/v1/return_policy', headers=H, params={'marketplace_id': 'EBAY_US'}, timeout=30).json()['returnPolicies'][0]['returnPolicyId']

    existing = load_existing()
    pgm = load_pgm_links()

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT c.id,c.title,c.issue,c.year,c.grade_numeric,c.qualified_flag,c.cgc_cert,c.status,
               ps.market_price, ps.confidence, ps.active_count
        FROM comics c
        LEFT JOIN price_suggestions ps ON ps.comic_id=c.id
        WHERE c.status IN ('unlisted','drafted')
          AND c.sold_price IS NULL
        ORDER BY c.title, c.issue_sort
        """
    ).fetchall()
    conn.close()

    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    created = 0
    skipped = 0
    failed = 0

    for r in rows:
        t = (r['title'] or '').strip()
        t_key = t.lower()
        i = issue_num(r['issue'])
        if (t_key, i) in existing:
            skipped += 1
            continue
        if r['market_price'] is None:
            skipped += 1
            continue

        prefix = SERIES_PREFIX.get(t_key)
        folder = f"{prefix}{i}" if prefix else None
        up_dir = UP_ROOT / folder if folder else None
        src_dir = SRC_ROOT / folder if folder else None
        if up_dir and (not up_dir.exists()) and src_dir and src_dir.exists():
            up_dir.mkdir(parents=True, exist_ok=True)
            for p in src_dir.glob('*'):
                if p.is_file():
                    shutil.copy2(p, up_dir / p.name)

        image_paths = select_image_paths(folder or '', up_dir)
        image_urls = upload_eps(token, image_paths) if image_paths else []

        grade = r['grade_numeric']
        slabbed = bool((r['cgc_cert'] or '').strip())
        qualified = bool(r['qualified_flag'])
        state = 'CGC' if slabbed else 'RAW'
        qtxt = ' Qualified' if qualified else ''
        year = r['year'] or ''
        title_line = f"{t} #{i} ({year}) Marvel Comics {state} {fmt_grade(grade)}{qtxt}".replace('  ', ' ').strip()
        cls = 'slabbed' if qualified else 'raw_community'
        link = pgm.get((t_key, i, cls)) or pgm.get((t_key, i, 'any')) or ''
        why = issue_importance_text(t, i)
        desc = (
            f"Why this issue matters: {why}\n\n"
            "Please review all photos carefully and judge condition for yourself.\n\n"
            "Ships bagged/boarded with secure packaging.\n\n"
            + (f"Please Grade Me: {link}" if link else '')
        ).strip()
        # Use dynamic suggested ask logic, not a fixed multiplier.
        price = round(float(r['market_price']) * dynamic_ask_multiplier(r), 2)
        sku = f"{(folder or 'book').upper()}API{int(time.time())}"[:50]

        inv_payload = {
            'availability': {'shipToLocationAvailability': {'quantity': 1}},
            'product': {'title': title_line, 'description': desc, 'imageUrls': image_urls},
        }
        rinv = requests.put(BASE + f'/sell/inventory/v1/inventory_item/{sku}', headers=H, data=json.dumps(inv_payload), timeout=40)
        if rinv.status_code >= 300:
            failed += 1
            continue
        offer_payload = {
            'sku': sku,
            'marketplaceId': 'EBAY_US',
            'format': 'FIXED_PRICE',
            'availableQuantity': 1,
            'categoryId': '259104',
            'listingDescription': desc,
            'pricingSummary': {'price': {'value': f'{price:.2f}', 'currency': 'USD'}},
            'listingPolicies': {'fulfillmentPolicyId': fp, 'paymentPolicyId': pp, 'returnPolicyId': rp},
        }
        ro = requests.post(BASE + '/sell/inventory/v1/offer', headers=H, data=json.dumps(offer_payload), timeout=40)
        if ro.status_code >= 300:
            failed += 1
            continue
        oid = ro.json().get('offerId')
        entry = {
            'createdAt': datetime.now(timezone.utc).isoformat(),
            'offerId': oid,
            'sku': sku,
            'title': title_line,
            'price': f'{price:.2f}',
            'images': len(image_urls),
            'marketplace': 'EBAY_US',
            'categoryId': '259104',
        }
        with LEDGER.open('a', encoding='utf-8') as f:
            f.write(json.dumps(entry) + '\n')
        created += 1
        existing.add((t_key, i))
        time.sleep(1)

    print(json.dumps({'created': created, 'skipped': skipped, 'failed': failed, 'total_rows': len(rows)}, indent=2))


if __name__ == '__main__':
    main()
