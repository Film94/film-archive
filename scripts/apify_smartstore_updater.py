#!/usr/bin/env python3
"""Automated Film Archive price updater (SmartStore via Apify + free direct official malls).

Primary Apify actor: zen-studio/naver-shopping-scraper (listing-only mode, $3.99/1,000 products).
Backup Apify actor (if free-plan 25-run cap is exceeded): cliqtomedia/naver-shopping-scraper.

Updated URL policy:
- Prefer smartstore.naver.com click URLs first.
- Allow verified direct official sales websites (geekfoto.kr, allycamera.com, film09.com)
  when a shop has NO SmartStore (still NEVER search.shopping.naver.com or danawa.com).
- Strict same-store seller/price/link/discount matching (clears stale/cross-store listPrice).
- Filters out cameras, accessories, developing-only services, overseas items, multi-packs, and expired lots.
- Deduplicates overlapping films across stores by keeping the verified lowest price.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html as html_lib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
FILMS_PATH = ROOT_DIR / "data" / "films.json"
INDEX_PATH = ROOT_DIR / "index.html"

APIFY_ACTOR_ID = "zen-studio~naver-shopping-scraper"
APIFY_ENDPOINT = (
    f"https://api.apify.com/v2/actors/{APIFY_ACTOR_ID}/run-sync-get-dataset-items"
)

# 6 verified SmartStores batched in ONE Apify run per execution
# 6 × 16 = 96 products/run (<= 100 cap) -> 8~9 runs/month ≈ $3.06~$3.45/month (under $5 free credit)
DEFAULT_SMARTSTORE_URLS = [
    "https://smartstore.naver.com/film09/category/55c4458178084bc693d952d947cf6975?cp=1",
    "https://smartstore.naver.com/paulcamera/category/aa36ab380bb04823bc41d56f6733a327?cp=1",
    "https://smartstore.naver.com/waterstone-film-and-camera/category/4d551ed2ff8b4d55a7ffce5ac7a20729?cp=1",
    "https://smartstore.naver.com/slowlens/category/7c83685fcd974affa0b99f2d6459b99a?cp=1",
    "https://smartstore.naver.com/allycamera",
    "https://smartstore.naver.com/novasis",
    "https://smartstore.naver.com/filmlog/category/20374017f68644dfb44b9029567351e0?cp=1",
]

# Verified direct official sales websites (free direct HTTP check, zero Apify credit)
DIRECT_OFFICIAL_SITES = [
    {"seller": "긱포토", "url": "https://geekfoto.kr/35mm", "host": "geekfoto.kr"},
    {"seller": "엘리카메라", "url": "https://www.allycamera.com/films/", "host": "allycamera.com"},
]

ALLOWED_DIRECT_HOSTS = (
    "geekfoto.kr",
    "allycamera.com",
    "film09.com",
)

BLOCKED_URL_HOSTS = (
    "search.shopping.naver.com",
    "danawa.com",
)

STORE_LABELS = {
    "film09": "Film09",
    "filmlog": "필름로그",
    "paulcamera": "폴카메라",
    "allycamera": "엘리카메라",
    "novasis": "novasis",
    "waterstone-film-and-camera": "수석 필름앤 카메라",
    "film_shop": "film_shop",
    "pototree": "포토트리",
    "slowlens": "고래사진관",
    "dretro": "디레트로",
    "dslrstore": "디에스엘알스토어",
    "saeki": "세기몰",
    "instax-shop": "instax-shop",
}

EXCLUDE_KEYWORDS = (
    "카메라", "렌즈", "스트랩", "케이스", "가방", "배터리", "필터",
    "현상만", "스캔만", "현상/스캔", "현상 스캔 서비스", "인화",
    "액자", "앨범", "파우치", "삼각대", "플래시", "리필기", "현상기",
    "탱크", "약품", "벌크", "100ft",
)

EXP_DATE_RE = re.compile(r"\b(20\d{2})[./-](\d{1,2})\b")
PACK_MULTI_RE = re.compile(r"(\d+)\s*(?:롤팩|개입|팩|pack|롤\s*세트|롤\s*묶음|롤\s*패키지)", re.I)
ISO_RE = re.compile(r"\b(?:iso\s*)?(50|64|80|100|125|160|200|250|320|400|500|800|1000|1600|3200)\b", re.I)
PRICE_RE = re.compile(r"(\d{1,3}(?:,\d{3})+|\d{4,6})\s*원")


def kst_today() -> dt.date:
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=9)).date()


def parse_smartstore_urls() -> list[str]:
    raw = os.environ.get("SMARTSTORE_URLS", "").strip()
    if not raw:
        return list(DEFAULT_SMARTSTORE_URLS)
    urls = [u.strip() for u in re.split(r"[\n,]+", raw) if u.strip()]
    return [u for u in urls if u.startswith("https://smartstore.naver.com/")]


def is_allowed_click_url(url: str) -> bool:
    if not url or not url.startswith("https://"):
        return False
    low = url.lower()
    if any(bad in low for bad in BLOCKED_URL_HOSTS):
        return False
    if "smartstore.naver.com/" in low:
        return True
    return any(host in low for host in ALLOWED_DIRECT_HOSTS)


def extract_store_slug(url: str, fallback: str = "") -> str:
    if fallback:
        return fallback.strip().lower()
    try:
        parsed = urllib.parse.urlparse(url)
        host = parsed.netloc.lower()
        if "smartstore.naver.com" in host:
            parts = [p for p in parsed.path.split("/") if p]
            return parts[0].lower() if parts else ""
        return host.replace("www.", "")
    except Exception:
        return ""


def is_expired_title(title: str, today: dt.date) -> bool:
    for m in EXP_DATE_RE.finditer(title):
        year, month = int(m.group(1)), int(m.group(2))
        if 1 <= month <= 12 and (year, month) < (today.year, today.month):
            return True
    return False


def is_excluded_item(item: dict[str, Any], today: dt.date) -> bool:
    if item.get("isOverseaProduct") is True:
        return True
    stock = item.get("stockQuantity")
    if isinstance(stock, int) and stock <= 0:
        return True
    title = str(item.get("productName") or item.get("title") or "").strip()
    if not title:
        return True
    low = title.lower()
    if "soldout" in low or "품절" in low:
        return True
    if any(kw in low for kw in EXCLUDE_KEYWORDS):
        if "필름" not in title or any(bad in low for bad in ("카메라", "렌즈", "스트랩", "케이스", "가방", "배터리", "약품", "현상기", "벌크", "100ft")):
            return True
    pack_match = PACK_MULTI_RE.search(title)
    if pack_match and int(pack_match.group(1)) > 1:
        return True
    if is_expired_title(title, today):
        return True
    return False


def normalize_text(text: str) -> str:
    t = text.lower()
    t = re.sub(r"[^a-z0-9가-힣]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def detect_format(text: str) -> str:
    low = text.lower()
    if any(k in low for k in ("120", "중형", "medium format", "브로니")):
        return "120"
    if any(k in low for k in ("instax", "인스탁스", "폴라로이드", "미니필름")):
        return "instant"
    return "35mm"


def extract_film_signature(film: dict[str, Any]) -> tuple[str, str, int | None, list[str]]:
    name_ko = str(film.get("name") or "")
    name_en = str(film.get("en") or "")
    fmt = "120" if "120" in str(film.get("format") or "") else (
        "instant" if "인스탁스" in str(film.get("format") or "") else "35mm"
    )
    iso = film.get("iso") if isinstance(film.get("iso"), int) else None
    brand = str(film.get("brandShort") or film.get("brand") or "").strip().lower()
    brand_words = set(normalize_text(str(film.get("brand") or "")).split())
    brand_words.update(normalize_text(brand).split())
    brand_words.update({"kodak", "fujifilm", "fuji", "ilford", "lomography", "lomo", "cinestill", "kentmere", "agfa", "rollei", "foma", "harman"})
    stop = {"mm", "iso", "film", "필름", "컬러", "흑백", "네거티브", "슬라이드", "35mm", "120", "120mm", "color", "negative", "black", "white", "professional", "pro"} | brand_words
    tokens = []
    for raw in (name_ko, name_en):
        for tok in normalize_text(raw).split():
            if len(tok) < 2 or tok in stop or tok.isdigit():
                continue
            if tok not in tokens:
                tokens.append(tok)
    return (brand, fmt, iso, tokens)


def score_match(item_title: str, film: dict[str, Any]) -> int:
    norm_title = normalize_text(item_title)
    brand, fmt, iso, tokens = extract_film_signature(film)
    if fmt != detect_format(item_title):
        return 0
    if iso is not None:
        isos = {int(m.group(1)) for m in ISO_RE.finditer(item_title)}
        if isos and iso not in isos:
            return 0
        if not isos and str(iso) not in norm_title:
            return 0
    hits = sum(1 for tok in tokens if tok in norm_title)
    if hits < 1:
        return 0
    score = hits * 10
    if brand and brand in norm_title:
        score += 5
    if fmt == "35mm" and ("36" in norm_title or "36컷" in item_title):
        score += 3
    if fmt == "35mm" and ("24" in norm_title and "36" not in norm_title):
        score -= 4
    return score


def parse_listing(item: dict[str, Any]) -> dict[str, Any] | None:
    title = str(item.get("productName") or item.get("title") or "").strip()
    url_obj = item.get("productUrl")
    raw_url = ""
    if isinstance(url_obj, dict):
        raw_url = str(url_obj.get("pcUrl") or url_obj.get("mobileUrl") or "").strip()
    if not raw_url:
        raw_url = str(item.get("productPageUrl") or item.get("url") or "").strip()

    if not is_allowed_click_url(raw_url):
        return None

    slug = extract_store_slug(raw_url, str(item.get("storeSlug") or ""))
    seller_name = STORE_LABELS.get(slug, str(item.get("mallName") or slug).strip())
    is_smartstore = "smartstore.naver.com/" in raw_url.lower()

    try:
        sale_val = int(item.get("salePrice")) if item.get("salePrice") is not None else 0
    except (TypeError, ValueError):
        sale_val = 0
    try:
        disc_val = int(item.get("discountedSalePrice")) if item.get("discountedSalePrice") is not None else 0
    except (TypeError, ValueError):
        disc_val = 0

    if disc_val > 0 and sale_val > disc_val:
        final_price = disc_val
        list_price = sale_val
        ratio = item.get("discountedRatio")
        disc_pct = int(ratio) if isinstance(ratio, (int, float)) and ratio > 0 else round(
            (sale_val - disc_val) * 100 / sale_val
        )
    else:
        final_price = disc_val if disc_val > 0 else sale_val
        list_price = None
        disc_pct = None

    if final_price <= 0:
        return None

    delivery = item.get("productDeliveryInfo")
    shipping = None
    if isinstance(delivery, dict):
        if delivery.get("freeDelivery") is True:
            shipping = "무료배송"
        elif isinstance(delivery.get("baseFee"), int) and delivery["baseFee"] >= 0:
            shipping = f"배송비 {delivery['baseFee']:,}원"

    return {
        "title": title,
        "url": raw_url,
        "storeSlug": slug,
        "seller": seller_name,
        "price": final_price,
        "listPrice": list_price,
        "discountRate": disc_pct,
        "shipping": shipping,
        "isSmartStore": is_smartstore,
    }


def fetch_apify_items(token: str, store_urls: list[str], max_per_store: int, max_total: int) -> list[dict[str, Any]]:
    payload = {
        "productUrls": store_urls,
        "maxProductsPerStore": max_per_store,
        "bestOnly": False,
        "sort": "REL",
        "includeDetail": False,
        "includeSellers": False,
        "includeReviews": False,
        "includeQna": False,
        "includeSellerRecord": False,
        "includeDetailContent": False,
        "includeDetailHtml": False,
        "includePriceHistory": False,
        "includeReviewStats": False,
        "includeAiSummary": False,
    }
    req_url = f"{APIFY_ENDPOINT}?token={urllib.parse.quote(token)}&timeout=240"
    req = urllib.request.Request(
        req_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=260) as resp:
        parsed = json.loads(resp.read().decode("utf-8"))
    if not isinstance(parsed, list):
        raise ValueError("Unexpected Apify dataset response shape")
    return parsed[:max_total]


def fetch_direct_official_items() -> list[dict[str, Any]]:
    """Best-effort free HTTP extraction from verified Imweb official film malls."""
    items: list[dict[str, Any]] = []
    for site in DIRECT_OFFICIAL_SITES:
        try:
            req = urllib.request.Request(
                site["url"],
                headers={"User-Agent": "Mozilla/5.0 (compatible; FilmArchiveBot/1.0)"},
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw_html = resp.read().decode("utf-8", errors="ignore")
        except Exception as exc:
            print(f"[DIRECT-SKIP] {site['seller']} ({type(exc).__name__})")
            continue

        # Parse Imweb shop item blocks safely (name + price, skip SOLDOUT)
        for block in re.findall(r'<div class="item-detail"[^>]*>(.*?)</div>\s*</div>', raw_html, re.S):
            if "sold_out" in block.lower() or "soldout" in block.lower():
                continue
            title_m = re.search(r'<div class="item-title"[^>]*>(.*?)</div>', block, re.S)
            if not title_m:
                continue
            title = html_lib.unescape(re.sub(r"<[^>]+>", "", title_m.group(1))).strip()
            prices = [int(p.replace(",", "")) for p in PRICE_RE.findall(block)]
            prices = [p for p in prices if 5000 <= p <= 120000]
            if not title or not prices:
                continue
            sale_price = max(prices)
            final_price = min(prices)
            items.append({
                "productName": title,
                "productPageUrl": site["url"],
                "storeSlug": site["host"],
                "mallName": site["seller"],
                "salePrice": sale_price,
                "discountedSalePrice": final_price if final_price < sale_price else sale_price,
                "stockQuantity": 1,
                "isOverseaProduct": False,
            })
    return items


def apply_updates(films_data: dict[str, Any], raw_items: list[dict[str, Any]], today: dt.date) -> tuple[dict[str, Any], dict[str, int]]:
    stats = {
        "raw_items": len(raw_items),
        "kept_listings": 0,
        "matched_films": 0,
        "price_changes": 0,
        "skipped_excluded": 0,
        "skipped_invalid_url": 0,
    }
    listings: list[dict[str, Any]] = []
    for item in raw_items:
        if is_excluded_item(item, today):
            stats["skipped_excluded"] += 1
            continue
        parsed = parse_listing(item)
        if not parsed:
            stats["skipped_invalid_url"] += 1
            continue
        listings.append(parsed)
    stats["kept_listings"] = len(listings)

    updated = json.loads(json.dumps(films_data))
    for film in updated.get("films", []):
        best_by_store: dict[str, tuple[int, dict[str, Any]]] = {}
        for listing in listings:
            sc = score_match(listing["title"], film)
            if sc < 15:
                continue
            slug = listing["storeSlug"]
            prev = best_by_store.get(slug)
            if prev is None or sc > prev[0] or (sc == prev[0] and listing["price"] < prev[1]["price"]):
                best_by_store[slug] = (sc, listing)

        if not best_by_store:
            continue

        # Lowest price wins; on exact price tie, SmartStore wins over direct mall
        winner = min(
            (pair[1] for pair in best_by_store.values()),
            key=lambda x: (x["price"], 0 if x["isSmartStore"] else 1),
        )
        stats["matched_films"] += 1

        old_sig = (film.get("price"), film.get("seller"), film.get("url"), film.get("listPrice"))
        film["price"] = winner["price"]
        film["seller"] = winner["seller"]
        film["url"] = winner["url"]
        film["inStock"] = True
        film["statusLabel"] = "구매 가능"

        if winner["listPrice"] and winner["listPrice"] > winner["price"]:
            film["listPrice"] = winner["listPrice"]
            film["discountRate"] = winner["discountRate"]
        else:
            film.pop("listPrice", None)
            film.pop("discountRate", None)

        if winner["shipping"]:
            film["priceNote"] = winner["shipping"]

        if old_sig != (film.get("price"), film.get("seller"), film.get("url"), film.get("listPrice")):
            stats["price_changes"] += 1

    films = updated.get("films", [])
    updated["updatedAt"] = today.isoformat()
    updated["totalCount"] = len(films)
    updated["availableCount"] = sum(1 for f in films if f.get("inStock") and f.get("price"))
    updated["unavailableCount"] = updated["totalCount"] - updated["availableCount"]
    return updated, stats


def sync_index_html(updated_data: dict[str, Any]) -> bool:
    html = INDEX_PATH.read_text(encoding="utf-8")
    films_json = json.dumps(updated_data["films"], ensure_ascii=False, indent=2)
    new_html, count = re.subn(r"const BASE_FILMS = \[.*?\];\n", f"const BASE_FILMS = {films_json};\n", html, count=1, flags=re.S)
    if count != 1:
        raise RuntimeError("Could not locate BASE_FILMS array in index.html")
    new_html = re.sub(r'const UPDATED_AT = "[^"]+";', f'const UPDATED_AT = "{updated_data["updatedAt"]}";', new_html, count=1)
    if new_html == html:
        return False
    INDEX_PATH.write_text(new_html, encoding="utf-8")
    return True


def dry_run_fixture() -> list[dict[str, Any]]:
    return [
        {
            "productName": "코닥 흑백필름 티맥스 100-36 (1롤) 2027.10",
            "productUrl": {"pcUrl": "https://smartstore.naver.com/film09/products/9990001"},
            "salePrice": 24300, "discountedSalePrice": 20800, "discountedRatio": 14,
            "storeSlug": "film09", "mallName": "Film09", "stockQuantity": 12, "isOverseaProduct": False,
        },
        {
            "productName": "켄트미어 팬 400 흑백필름, 35mm",
            "productPageUrl": "https://geekfoto.kr/35mm",
            "salePrice": 9900, "discountedSalePrice": 9900,
            "storeSlug": "geekfoto.kr", "mallName": "긱포토", "stockQuantity": 5, "isOverseaProduct": False,
        },
        {
            "productName": "코닥 컬러필름 포트라 400-36 (1롤) 2025.01",  # Expired -> filtered
            "productUrl": {"pcUrl": "https://smartstore.naver.com/film09/products/9990003"},
            "salePrice": 30000, "discountedSalePrice": 20000, "discountedRatio": 33,
            "storeSlug": "film09", "stockQuantity": 2, "isOverseaProduct": False,
        },
        {
            "productName": "코닥 필름카메라 M35",  # Camera -> filtered
            "productUrl": {"pcUrl": "https://smartstore.naver.com/film09/products/9990004"},
            "salePrice": 49000, "discountedSalePrice": 45000,
            "storeSlug": "film09", "stockQuantity": 4, "isOverseaProduct": False,
        },
        {
            "productName": "코닥 골드 200-36",  # Blocked host -> filtered
            "productPageUrl": "https://search.shopping.naver.com/search/all?query=gold200",
            "salePrice": 15000, "discountedSalePrice": 14000,
            "storeSlug": "naver", "stockQuantity": 10, "isOverseaProduct": False,
        },
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description="SmartStore (Apify) + direct official site price updater")
    parser.add_argument("--dry-run", action="store_true", help="Run safety check without API call or file writes")
    args = parser.parse_args()

    today = kst_today()
    max_total = min(int(os.environ.get("MAX_TOTAL_PRODUCTS", "100")), 100)
    max_per_store = min(int(os.environ.get("MAX_PRODUCTS_PER_STORE", "14")), max_total)
    store_urls = parse_smartstore_urls()
    films_data = json.loads(FILMS_PATH.read_text(encoding="utf-8"))

    if args.dry_run:
        updated, stats = apply_updates(films_data, dry_run_fixture(), today)
        print(f"[DRY-RUN] smartstores={len(store_urls)} direct_sites={len(DIRECT_OFFICIAL_SITES)} max_total={max_total} max_per_store={max_per_store}")
        print(f"[DRY-RUN] stats={json.dumps(stats, ensure_ascii=False)}")
        print(f"[DRY-RUN] totals: total={updated['totalCount']} available={updated['availableCount']} unavailable={updated['unavailableCount']}")
        return 0

    raw_items: list[dict[str, Any]] = []
    token = os.environ.get("APIFY_TOKEN", "").strip()
    if token and store_urls:
        try:
            raw_items.extend(fetch_apify_items(token, store_urls, max_per_store, max_total))
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError) as exc:
            print(f"[SKIP-APIFY] {type(exc).__name__}: {exc}")
    else:
        print("[SKIP-APIFY] APIFY_TOKEN not set.")

    raw_items.extend(fetch_direct_official_items())

    if not raw_items:
        print("[SKIP] No live items fetched. Existing verified data preserved.")
        return 0

    updated, stats = apply_updates(films_data, raw_items, today)
    print(f"[DONE] stats={json.dumps(stats, ensure_ascii=False)}")
    if stats["matched_films"] == 0:
        print("[SKIP] 0 matched films. Existing verified data preserved.")
        return 0

    FILMS_PATH.write_text(json.dumps(updated, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    sync_index_html(updated)
    print(f"[UPDATED] total={updated['totalCount']} available={updated['availableCount']} unavailable={updated['unavailableCount']} changes={stats['price_changes']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
