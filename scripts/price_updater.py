#!/usr/bin/env python3
# SAFEGUARD (2026-12-29): film09.com / m.film09.com may carry outdated/expired-film promo prices
# that differ from live smartstore.naver.com/film09. Always verify steep discounts (>=20%) or expired lots.
"""필름 아카이브 2시간 주기 가격 재파싱 및 상품 내림 감지 업데이터.

규칙:
- 네이버 쇼핑 검색 API(2026-07-31 종료) 관련 코드/시크릿 없음.
- 자사몰 직접 파싱 우선: official_url(우선) 또는 url이 일반 국내 자사몰인 항목만
  2시간(120분) 주기로 파싱 (요청 간 2~5초 랜덤 딜레이).
- 스마트스토어 클릭 분리 유지: 필름공구(smartstore_search)는 official_url(film09.com)에서만
  가격을 파싱하고, 클릭 이동용 url(smartstore.naver.com/film09/search?q=...)은 덮어쓰지 않음.
- 스마트스토어 단독 항목(smartstore_manual)은 차단 방지를 위해 에러 없이 manual_keep으로 스킵.
- 검색 폴백(search_fallback)은 자동 조회 대상에서 제외.
- HTTP 404 / 삭제 / 가격 파싱 실패 감지 시 기존 가격을 보존하고
  status: "REMAP_NEEDED" 로 플래그 후 data/remap_queue.json 에 기록.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
FILMS_PATH = ROOT / "data" / "films.json"
MAPPINGS_PATH = ROOT / "data" / "url_mappings.json"
REMAP_QUEUE_PATH = ROOT / "data" / "remap_queue.json"

KST = dt.timezone(dt.timedelta(hours=9))
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

BLOCKED_SMARTSTORE_DOMAINS = ("smartstore.naver.com", "brand.naver.com")
SEARCH_FALLBACK_DOMAINS = ("search.shopping.naver.com",)

PRICE_PATTERNS = [
    re.compile(r'"price"\s*:\s*"?(\d{4,6})"?'),
    re.compile(r'property=["\']product:price:amount["\']\s+content=["\'](\d{4,6})["\']', re.I),
    re.compile(r'class=["\'][^"\']*(?:price|lowest|cost)[^"\']*["\'][^>]*>\s*([0-9]{1,3}(?:,[0-9]{3})+)\s*원?', re.I),
    re.compile(r'([0-9]{1,3}(?:,[0-9]{3})+)\s*원'),
]

REMOVED_KEYWORDS = [
    "삭제된 상품",
    "존재하지 않는 상품",
    "판매가 종료",
    "페이지를 찾을 수 없",
    "not found",
]


def now_kst() -> dt.datetime:
    return dt.datetime.now(KST)


def parse_iso(ts: str | None) -> dt.datetime | None:
    if not ts:
        return None
    try:
        parsed = dt.datetime.fromisoformat(ts)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=KST)
        return parsed
    except ValueError:
        return None


def entry_id(entry: dict[str, Any]) -> str:
    return str(entry.get("film_id") or entry.get("id") or "unknown")


def entry_store(entry: dict[str, Any]) -> str:
    return str(entry.get("store") or entry.get("seller") or "미확인")


def classify_entry(entry: dict[str, Any]) -> tuple[str, str]:
    """(mode, parse_url) 반환.

    mode:
      - 'auto_parse': 자사몰(url 또는 official_url) 자동 파싱 대상
      - 'manual_keep': 스마트스토어 단독 항목(수동 유지, 에러 없이 스킵)
      - 'search_fallback': 검색 폴백 링크(자동 파싱 제외)
    """
    ch = entry.get("channel") or ""
    official_url = (entry.get("official_url") or "").strip()
    click_url = (entry.get("url") or "").strip()
    parse_url = official_url or click_url
    host = urllib.parse.urlparse(parse_url).netloc.lower()

    if any(d in host for d in SEARCH_FALLBACK_DOMAINS) or ch == "search_fallback":
        return "search_fallback", parse_url
    if any(d in host for d in BLOCKED_SMARTSTORE_DOMAINS) or ch == "smartstore_manual":
        # official_url이 일반 자사몰이면 auto_parse로 이미 걸러졌음
        return "manual_keep", parse_url
    if parse_url.startswith(("http://", "https://")):
        return "auto_parse", parse_url
    return "manual_keep", parse_url


def should_check(entry: dict[str, Any], now: dt.datetime, coupang_hours: float, force: bool) -> bool:
    if force:
        return True
    last = parse_iso(entry.get("last_checked"))
    if last is None:
        return True
    elapsed_minutes = (now - last).total_seconds() / 60.0
    channel = entry.get("channel", "shop")
    if channel == "coupang":
        return elapsed_minutes >= (coupang_hours * 60.0)
    # 자사몰 파싱: 2시간 주기 (스케줄 실행 오차 감안 105분 이상)
    return elapsed_minutes >= 105.0


def fetch_html(url: str, timeout: int = 12) -> tuple[int, str]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.status, raw.decode(charset, errors="replace")


def extract_price_from_html(html: str) -> tuple[int | None, str]:
    lower = html.lower()
    if any(k.lower() in lower for k in REMOVED_KEYWORDS):
        return None, "PRODUCT_REMOVED"
    for pat in PRICE_PATTERNS:
        for m in pat.finditer(html):
            val = int(m.group(1).replace(",", ""))
            if 5000 <= val <= 120000:
                return val, "OK"
    return None, "PARSE_FAILED"


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def enqueue_remap(
    queue: list[dict[str, Any]],
    entry: dict[str, Any],
    parse_url: str,
    reason: str,
    ts: str,
) -> None:
    fid = entry_id(entry)
    existing = next((q for q in queue if q.get("film_id") == fid), None)
    record = {
        "film_id": fid,
        "store": entry_store(entry),
        "url": parse_url,
        "click_url": entry.get("url", ""),
        "channel": entry.get("channel", "shop"),
        "last_known_price": entry.get("last_price"),
        "reason": reason,
        "detected_at": ts,
        "new_url": "",
        "new_store": "",
        "resolved": False,
    }
    if existing:
        existing.update({k: v for k, v in record.items() if k not in ("new_url", "new_store")})
    else:
        queue.append(record)


def sync_films_master(films_doc: dict[str, Any], mappings: list[dict[str, Any]], date_str: str) -> None:
    by_id = {entry_id(m): m for m in mappings}
    avail = 0
    for film in films_doc.get("films", []):
        m = by_id.get(film["id"])
        if not m:
            continue
        mode, _ = classify_entry(m)
        # smartstore_manual / search_fallback 항목은 기존 가격·링크를 그대로 보존
        if mode == "auto_parse":
            if m.get("status") == "OK" and m.get("last_price") is not None:
                film["price"] = m["last_price"]
                film["inStock"] = True
                film["statusLabel"] = "구매 가능"
                # 스마트스토어 클릭 분리 유지: official_url 기반 파싱 항목은
                # 화면 클릭용 url(smartstore.naver.com/film09/search?q=...) 및 seller를 덮어쓰지 않음
                if not m.get("official_url"):
                    film["seller"] = entry_store(m)
                    film["url"] = m["url"]
            elif m.get("status") == "SOLD_OUT":
                film["inStock"] = False
                film["statusLabel"] = "품절/미확인"
        if film.get("inStock") and film.get("price") is not None:
            avail += 1
    films_doc["updatedAt"] = date_str
    films_doc["totalCount"] = len(films_doc.get("films", []))
    films_doc["availableCount"] = avail
    films_doc["unavailableCount"] = films_doc["totalCount"] - avail


def run(dry_run: bool, force: bool, coupang_hours: float, only_channel: str | None) -> int:
    now = now_kst()
    ts = now.isoformat(timespec="seconds")
    date_str = now.strftime("%Y-%m-%d")

    films_doc = load_json(FILMS_PATH, {"films": []})
    mappings: list[dict[str, Any]] = load_json(MAPPINGS_PATH, [])
    remap_queue: list[dict[str, Any]] = load_json(REMAP_QUEUE_PATH, [])

    if not mappings:
        print("[ERROR] data/url_mappings.json 이 비어 있습니다.", file=sys.stderr)
        return 1

    auto_checked = 0
    manual_kept = 0
    search_skipped = 0
    interval_skipped = 0
    remap_flagged = 0
    price_changed = 0

    for entry in mappings:
        ch = entry.get("channel") or "shop"
        if only_channel and ch != only_channel:
            interval_skipped += 1
            continue

        fid = entry_id(entry)
        store = entry_store(entry)
        mode, parse_url = classify_entry(entry)

        if mode == "manual_keep":
            manual_kept += 1
            if dry_run:
                print(
                    f"[DRY-RUN][MANUAL_KEEP]     {fid:24s} | {ch:17s} | "
                    f"price={entry.get('last_price')} | {store}"
                )
            continue

        if mode == "search_fallback":
            search_skipped += 1
            if dry_run:
                print(
                    f"[DRY-RUN][SEARCH_FALLBACK] {fid:24s} | {ch:17s} | "
                    f"price={entry.get('last_price')} | {store}"
                )
            continue

        if not should_check(entry, now, coupang_hours, force):
            interval_skipped += 1
            continue

        auto_checked += 1
        if dry_run:
            interval_label = f"{coupang_hours:g}h" if ch == "coupang" else "2h"
            split_tag = "official_url→click 분리" if entry.get("official_url") else "url 직접"
            print(
                f"[DRY-RUN][AUTO_PARSE]      {fid:24s} | {ch:17s} ({interval_label}) | "
                f"{split_tag:20s} | price={entry.get('last_price')} | {store}"
            )
            continue

        # 요청 간 2~5초 랜덤 딜레이
        if auto_checked > 1:
            time.sleep(random.uniform(2.0, 5.0))

        try:
            http_code, html = fetch_html(parse_url)
            if http_code == 404:
                price, reason = None, "HTTP_404"
            else:
                price, reason = extract_price_from_html(html)
        except urllib.error.HTTPError as e:
            price, reason = None, f"HTTP_{e.code}"
        except Exception as e:
            price, reason = None, f"REQUEST_ERROR:{type(e).__name__}"

        entry["last_checked"] = ts
        if price is not None:
            if entry.get("last_price") != price:
                entry["prev_price"] = entry.get("last_price")
                entry["last_price"] = price
                price_changed += 1
            entry["status"] = "OK"
            print(f"[OK] {fid}: {price:,}원 ({store} / 파싱: {parse_url})")
        else:
            # 기존 가격 보존 + REMAP_NEEDED 플래그 + 수동 재매핑 큐 적재
            entry["status"] = "REMAP_NEEDED"
            enqueue_remap(remap_queue, entry, parse_url, reason, ts)
            remap_flagged += 1
            print(
                f"[REMAP_NEEDED] {fid}: {reason} -> remap_queue.json 기록 "
                f"(기존가 보존: {entry.get('last_price')})"
            )

    print(
        f"\n[SUMMARY] mode={'dry-run' if dry_run else 'live'} | total={len(mappings)} | "
        f"auto_parse={auto_checked} | manual_keep={manual_kept} | "
        f"search_fallback={search_skipped} | interval_skipped={interval_skipped} | "
        f"changed={price_changed} | remap_needed={remap_flagged}"
    )

    if not dry_run:
        sync_films_master(films_doc, mappings, date_str)
        save_json(MAPPINGS_PATH, mappings)
        save_json(REMAP_QUEUE_PATH, remap_queue)
        save_json(FILMS_PATH, films_doc)

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="필름 아카이브 자사몰 가격 재파싱 업데이터")
    parser.add_argument("--dry-run", action="store_true", help="실제 HTTP 요청 없이 대상만 검증")
    parser.add_argument("--force", action="store_true", help="주기 무시하고 전체 즉시 검사")
    parser.add_argument(
        "--coupang-hours",
        type=float,
        default=8.0,
        help="쿠팡 채널 검사 주기(시간, 권장 6~12시간, 기본 8시간)",
    )
    parser.add_argument(
        "--channel",
        choices=["shop", "smartstore_search", "smartstore_manual", "search_fallback", "coupang"],
        default=None,
        help="특정 채널만 실행",
    )
    args = parser.parse_args()
    return run(args.dry_run, args.force, args.coupang_hours, args.channel)


if __name__ == "__main__":
    raise SystemExit(main())
