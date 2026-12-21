from __future__ import annotations

import argparse
import csv
import email.utils
import gzip
import html
import json
import re
import shutil
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from jinja2 import Environment, FileSystemLoader, select_autoescape

from src.render import render_png
from src.telegram import send_report_telegram

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BRAND_PATH = PROJECT_ROOT / "config" / "brand.json"
CACHE_DIR = PROJECT_ROOT / "data" / "cache"
TEMPLATES_DIR = PROJECT_ROOT / "templates"
STATE_PATH = PROJECT_ROOT / "state" / "last_morning_sent.json"
DOCS_DIR = PROJECT_ROOT / "docs"
OUTPUT_DIR = PROJECT_ROOT / "output"

VN_TZ = timezone(timedelta(hours=7))
DEFAULT_BACKOFF = (2.0, 5.0, 10.0)
MIN_TOTAL_ITEMS = 5
MAX_INTL_ITEMS = 5
MAX_MACRO_ITEMS = 5
MAX_CORP_ITEMS = 14

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Accept": "application/rss+xml, application/xml, text/xml, text/html;q=0.9, */*;q=0.8",
}

# (source_name, category_hint, url)
RSS_FEEDS: tuple[tuple[str, str, str], ...] = (
    ("Vietstock", "intl", "https://vietstock.vn/773/the-gioi/tai-chinh-quoc-te.rss"),
    ("Vietstock", "intl", "https://vietstock.vn/772/the-gioi/chung-khoan-the-gioi.rss"),
    ("Vietstock", "intl", "https://vietstock.vn/759/hang-hoa/vang-va-kim-loai-quy.rss"),
    ("Vietstock", "macro", "https://vietstock.vn/761/kinh-te/vi-mo.rss"),
    ("Vietstock", "macro", "https://vietstock.vn/757/tai-chinh/ngan-hang.rss"),
    ("Vietstock", "macro", "https://vietstock.vn/3358/chung-khoan/etf-va-cac-quy.rss"),
    ("Vietstock", "corp", "https://vietstock.vn/830/chung-khoan/co-phieu.rss"),
    ("Vietstock", "corp", "https://vietstock.vn/737/doanh-nghiep/hoat-dong-kinh-doanh.rss"),
    ("Vietstock", "corp", "https://vietstock.vn/738/doanh-nghiep/co-tuc.rss"),
    ("Vietstock", "corp", "https://vietstock.vn/739/doanh-nghiep/giao-dich-noi-bo.rss"),
    ("CafeF", "intl", "https://cafef.vn/tai-chinh-quoc-te.rss"),
    ("CafeF", "macro", "https://cafef.vn/vi-mo-dau-tu.rss"),
    ("CafeF", "macro", "https://cafef.vn/tai-chinh-ngan-hang.rss"),
    ("CafeF", "corp", "https://cafef.vn/thi-truong-chung-khoan.rss"),
    ("CafeF", "corp", "https://cafef.vn/doanh-nghiep.rss"),
)
FIREANT_URL = "https://fireant.vn/bai-viet"

SOURCE_PRIORITY = {"Vietstock": 3, "FireAnt": 2, "CafeF": 1}

# Hard macro/currency/institutional acronyms never treated as stock tickers from headline text.
HARD_NON_TICKERS = frozenset(
    {
        "USD", "EUR", "JPY", "CNY", "GBP", "AUD", "CAD", "CHF", "KRW", "THB",
        "FED", "ETF", "GDP", "IPO", "FDI", "PMI", "CPI", "PPI", "PCE", "ECB",
        "BOJ", "IMF", "ADB", "WTO", "WHO", "SEC", "BOT", "ODA", "PPP", "ESG",
        "VAT", "CIT", "PIT", "CAR", "NIM", "NPL", "ROE", "ROA", "EPS", "NAV",
        "AUM", "OTC", "HNX", "HSX", "VSD", "SSC", "SBV", "MOF", "MPI", "LPR",
        "WTI", "DXY", "USA", "UAE", "BĐS", "BTC", "ETH", "FOM", "NFP",
        "CCP", "KRX", "SCB", "GTGT", "TNCN", "TNDN",
    }
)

# Valid tickers that collide with common words/currencies; accepted ONLY via explicit ticker syntax or source tags.
CONTEXT_ONLY_TICKERS = frozenset(
    {
        "VND", "CEO", "CFO", "CTO", "COO", "BIG", "TOP", "NET", "NEW", "ONE",
        "PRO", "MAX", "HOT", "VIP", "SUN", "SEA", "AIR", "APP", "WEB", "HUB",
        "LAB", "LOG", "MED", "PAY", "TAX", "LAW", "WAR", "VTV", "VOV", "OIL",
        "SJC", "FPT" if False else "DOC", "COM", "GOV", "ORG", "EDU", "BIZ",
        "THE", "AND", "FOR", "ALL", "NOW", "YES", "TWO", "SIX", "TEN", "DAY",
        "BOX", "CAR", "CAT", "DOG", "MAN", "MEN", "RUN", "SET", "FIT", "FUN",
        "HIT", "KEY", "LOW", "MID", "OLD", "OUT", "OWN", "RAW", "RED", "WIN",
        "VNA", "VNE", "TTX", "AFP", "BBC", "CNN", "UBS", "DBS", "ANZ", "JPM",
    }
)

NOISE_PATTERNS = (
    "giả danh", "lừa đảo", "đường dây", "tử vong", "án mạng", "truy tố", "bắt giữ",
    "động đất", "hiện tượng lạ", "bầu trời", "hoa hậu", "ca sĩ", "diễn viên", "showbiz",
    "bóng đá", "cầu thủ", "huấn luyện viên", "world cup", "ngoại hạng anh",
    "là gì?", "cách tính", "hướng dẫn mở tài khoản", "tử vi", "phong thủy",
    "khám phá", "ẩm thực", "du lịch bụi", "tai nạn giao thông", "trúng số",
    "nhận được bao nhiêu tiền lãi", "gửi dưới ", "giá vàng nhẫn trơn", "tên lửa",
    "căn cứ xác định thuế gtgt",
)

INTL_KEYWORDS = (
    "fed", "fomc", "ecb", "boj", "pboc", "dow jones", "s&p 500", "nasdaq", "phố wall",
    "chứng khoán mỹ", "chứng khoán châu á", "chứng khoán thế giới", "chứng khoán châu âu",
    "chứng khoán trung quốc", "chứng khoán nhật", "nikkei", "hang seng",
    "vàng thế giới", "giá dầu", "dầu thô", "brent", "wti", "opec", "lạm phát mỹ",
    "lãi suất mỹ", "kinh tế mỹ", "kinh tế trung quốc", "kinh tế nhật", "lpr",
    "thuế quan", "trái phiếu mỹ", "dxy", "usd index", "quỹ etf", "dòng vốn toàn cầu",
    "nvidia", "apple", "tesla", "anthropic", "openai", "hormuz", "biển đỏ", "bán dẫn",
    "imf", "adb", "world bank", "ngân hàng trung ương", "kinh tế thế giới", "toàn cầu",
)

MACRO_KEYWORDS = (
    "tỷ giá", "lãi suất", "nhnn", "ngân hàng nhà nước", "tín dụng", "trái phiếu",
    "vàng sjc", "vàng miếng", "giá vàng", "gdp", "cpi", "lạm phát", "fdi", "pmi",
    "xuất khẩu", "nhập khẩu", "đầu tư công", "chính sách", "nghị quyết", "thủ tướng",
    "bộ tài chính", "ubcknn", "ủy ban chứng khoán", "nâng hạng", "etf", "quỹ ngoại",
    "khối ngoại", "vn-index", "vnindex", "thanh khoản", "hải quan", "thuế", "ngân sách",
    "xăng dầu", "khu công nghiệp", "huy động vốn", "thị trường chứng khoán", "ccp", "krx",
    "dòng vốn", "chính phủ", "quốc hội", "kinh tế việt nam", "nông sản việt",
)

WEEKDAYS_VI = {
    0: "Thứ Hai",
    1: "Thứ Ba",
    2: "Thứ Tư",
    3: "Thứ Năm",
    4: "Thứ Sáu",
    5: "Thứ Bảy",
    6: "Chủ Nhật",
}


def clean_text(raw: str | None) -> str:
    if not raw:
        return ""
    return " ".join(html.unescape(raw).split())


def _strip_accents_lower(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.replace("đ", "d").replace("Đ", "D"))
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9\s]", " ", ascii_only.lower())


def _tokenize_title(title: str) -> set[str]:
    return {tok for tok in _strip_accents_lower(title).split() if len(tok) >= 2}


def parse_published_at(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = raw.strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt.astimezone(VN_TZ) if dt.tzinfo else dt.replace(tzinfo=VN_TZ)
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(text)
        return dt.astimezone(VN_TZ) if dt.tzinfo else dt.replace(tzinfo=VN_TZ)
    except (TypeError, ValueError):
        return None


def load_valid_tickers(cache_dir: Path = CACHE_DIR) -> set[str]:
    tickers: set[str] = set()
    icb_file = cache_dir / "icb_mapping.json"
    if icb_file.exists():
        data = json.loads(icb_file.read_text(encoding="utf-8"))
        for code in (data.get("mapping") or {}).keys():
            c = str(code).strip().upper()
            if len(c) == 3 and c.isalpha():
                tickers.add(c)
    prices_dir = cache_dir / "prices"
    if prices_dir.exists():
        month_files = sorted(prices_dir.glob("*.csv.gz"), reverse=True)
        for path in month_files[:2]:
            with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
                for row in csv.DictReader(fh):
                    c = str(row.get("code") or "").strip().upper()
                    if len(c) == 3 and c.isalpha():
                        tickers.add(c)
    return tickers


def extract_ticker(
    title: str,
    tagged_symbols: list[str] | None,
    valid_tickers: set[str],
) -> str | None:
    clean_tags = [
        str(sym).strip().upper()
        for sym in (tagged_symbols or [])
        if len(str(sym).strip()) == 3
        and str(sym).strip().isalpha()
        and str(sym).strip().upper() in valid_tickers
        and str(sym).strip().upper() not in HARD_NON_TICKERS
    ]

    # 1. Explicit prefix: "MBB: ..." or "SMC - ..."
    m = re.match(r"^([A-Z]{3})\s*[:–—-]\s+", title)
    if m:
        c = m.group(1)
        if c in valid_tickers and c not in HARD_NON_TICKERS:
            return c

    # 2. Publisher tags that explicitly appear in the title (earliest mention wins).
    if clean_tags:
        in_title: list[tuple[int, str]] = []
        for c in clean_tags:
            hit = re.search(rf"(?<![A-Za-z0-9À-ỹ.]){re.escape(c)}(?![A-Za-z0-9À-ỹ])", title)
            if hit:
                in_title.append((hit.start(), c))
        if in_title:
            in_title.sort(key=lambda pair: pair[0])
            return in_title[0][1]

    # 3. Parenthesized or exchange-qualified: "(VND)", "HOSE: HPG", "HNX: CEO"
    for pat in (r"\(([A-Z]{3})\)", r"(?:HOSE|HSX|HNX|UPCoM|UPCOM)\s*:\s*([A-Z]{3})\b"):
        for match in re.finditer(pat, title):
            c = match.group(1)
            if c in valid_tickers and c not in HARD_NON_TICKERS:
                return c

    # 4. Explicit stock phrase: "cổ phiếu SAM", "mã HPG", "CP VIC"
    for match in re.finditer(r"(?:cổ phiếu|mã|CP)\s+([A-Z]{3})\b", title, flags=re.IGNORECASE):
        c = match.group(1)
        if c.isupper() and c in valid_tickers and c not in HARD_NON_TICKERS:
            return c

    # 5. Bare 3-letter uppercase ticker in title (rejects dotted city names like TP.HCM and acronyms).
    for match in re.finditer(r"(?<![A-Za-z0-9À-ỹ.])([A-Z]{3})(?![A-Za-z0-9À-ỹ])", title):
        c = match.group(1)
        if c in HARD_NON_TICKERS or c in CONTEXT_ONLY_TICKERS or c not in valid_tickers:
            continue
        before = title[: match.start()].rstrip()
        if before and before[-1].isdigit():
            continue
        if c == "HCM" and re.search(r"TP\s*$", before, flags=re.IGNORECASE):
            continue
        return c

    # 6. Single-ticker publisher tag fallback when title doesn't repeat the code (skip multi-news digests).
    low = title.lower()
    if len(clean_tags) == 1 and "24/7" not in low and "tp.hcm" not in low:
        return clean_tags[0]

    return None


def _get_text_with_retry(
    client: httpx.Client,
    url: str,
    *,
    max_retries: int = 3,
    backoff: tuple[float, ...] = DEFAULT_BACKOFF,
) -> str:
    last_err: Exception | None = None
    for attempt in range(max_retries):
        try:
            resp = client.get(url)
            if resp.status_code in (429, 500, 502, 503, 504):
                raise httpx.HTTPStatusError(f"HTTP {resp.status_code}", request=resp.request, response=resp)
            resp.raise_for_status()
            return resp.text
        except httpx.HTTPError as exc:
            last_err = exc
            if attempt < max_retries - 1:
                delay = backoff[min(attempt, len(backoff) - 1)]
                if delay > 0:
                    time.sleep(delay)
    raise RuntimeError(f"Failed GET {url} after {max_retries} attempts: {last_err}") from last_err


def parse_rss_items(xml_text: str, source_name: str, category_hint: str) -> list[dict[str, Any]]:
    root = ET.fromstring(xml_text)
    out: list[dict[str, Any]] = []
    for item in root.findall(".//item"):
        title = clean_text(item.findtext("title"))
        link = clean_text(item.findtext("link"))
        pub_dt = parse_published_at(item.findtext("pubDate"))
        if not title or not link or pub_dt is None:
            continue
        out.append(
            {
                "title": title,
                "source_name": source_name,
                "source_url": link,
                "published_at": pub_dt.isoformat(),
                "published_ts": pub_dt.timestamp(),
                "category_hint": category_hint,
                "tagged_symbols": [],
            }
        )
    return out


def parse_fireant_items(html_text: str) -> list[dict[str, Any]]:
    # shortcut: parses FireAnt SSR __NEXT_DATA__ initialPosts (~20 newest posts) because FireAnt REST API requires auth; upgrade if a public RSS/JSON endpoint opens.
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html_text, re.S)
    if not m:
        return []
    payload = json.loads(m.group(1))
    posts = payload.get("props", {}).get("pageProps", {}).get("initialPosts") or []
    out: list[dict[str, Any]] = []
    for p in posts:
        title = clean_text(p.get("title"))
        pid = p.get("postID")
        pub_dt = parse_published_at(p.get("date"))
        if not title or not pid or pub_dt is None:
            continue
        tags = [str(s.get("symbol", "")).strip().upper() for s in (p.get("taggedSymbols") or []) if s.get("symbol")]
        out.append(
            {
                "title": title,
                "source_name": "FireAnt",
                "source_url": f"https://fireant.vn/bai-viet/tin-tuc/{pid}",
                "published_at": pub_dt.isoformat(),
                "published_ts": pub_dt.timestamp(),
                "category_hint": "corp" if tags else "auto",
                "tagged_symbols": tags,
            }
        )
    return out


def fetch_all_news(
    client: httpx.Client,
    *,
    max_retries: int = 3,
    backoff: tuple[float, ...] = DEFAULT_BACKOFF,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    items: list[dict[str, Any]] = []
    feed_status: list[dict[str, Any]] = []

    for source_name, cat_hint, url in RSS_FEEDS:
        try:
            text = _get_text_with_retry(client, url, max_retries=max_retries, backoff=backoff)
            parsed = parse_rss_items(text, source_name, cat_hint)
            items.extend(parsed)
            feed_status.append({"source": source_name, "url": url, "status": "ok", "count": len(parsed)})
        except Exception as exc:
            print(f"[warn] Feed failed ({source_name} {url}): {exc}", file=sys.stderr)
            feed_status.append({"source": source_name, "url": url, "status": "error", "error": str(exc)})

    try:
        fa_html = _get_text_with_retry(client, FIREANT_URL, max_retries=max_retries, backoff=backoff)
        fa_items = parse_fireant_items(fa_html)
        items.extend(fa_items)
        feed_status.append({"source": "FireAnt", "url": FIREANT_URL, "status": "ok", "count": len(fa_items)})
    except Exception as exc:
        print(f"[warn] Feed failed (FireAnt {FIREANT_URL}): {exc}", file=sys.stderr)
        feed_status.append({"source": "FireAnt", "url": FIREANT_URL, "status": "error", "error": str(exc)})

    return items, feed_status


def lookback_hours_for(as_of: datetime) -> int:
    # Monday morning covers the entire weekend (72h); Tue–Sun uses 24h.
    return 72 if as_of.weekday() == 0 else 24


def filter_recent_items(items: list[dict[str, Any]], as_of: datetime) -> list[dict[str, Any]]:
    hours = lookback_hours_for(as_of)
    cutoff = as_of - timedelta(hours=hours)
    kept: list[dict[str, Any]] = []
    for item in items:
        pub_dt = parse_published_at(item.get("published_at"))
        if pub_dt is None:
            continue
        if cutoff <= pub_dt <= as_of + timedelta(minutes=15):
            kept.append({**item, "published_ts": pub_dt.timestamp()})
    return kept


def _is_noise(title: str) -> bool:
    low = title.lower()
    return any(p in low for p in NOISE_PATTERNS)


def _titles_similar(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if a["source_url"] == b["source_url"]:
        return True
    ta = _tokenize_title(a["title"])
    tb = _tokenize_title(b["title"])
    if not ta or not tb:
        return False
    inter = len(ta & tb)
    union = len(ta | tb)
    if union > 0 and (inter / union) >= 0.55:
        return True
    min_len = min(len(ta), len(tb))
    if min_len >= 4 and (inter / min_len) >= 0.72:
        return True
    if a.get("ticker") and a.get("ticker") == b.get("ticker") and union > 0 and (inter / union) >= 0.35:
        return True
    return False


def deduplicate_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ranked = sorted(
        items,
        key=lambda x: (
            1 if x.get("tagged_symbols") else 0,
            SOURCE_PRIORITY.get(x["source_name"], 0),
            x.get("published_ts", 0.0),
        ),
        reverse=True,
    )
    unique: list[dict[str, Any]] = []
    for item in ranked:
        if any(_titles_similar(item, kept) for kept in unique):
            continue
        unique.append(item)
    return unique


def _keyword_score(title: str, keywords: tuple[str, ...]) -> int:
    low = f" {title.lower()} "
    return sum(1 for kw in keywords if kw in low)


def _display_corp_body(ticker: str, title: str) -> str:
    # Keep 100% verbatim wording; strip only a duplicate leading "TICKER: " prefix because ticker is bolded at start.
    return re.sub(rf"^{re.escape(ticker)}\s*[:–—-]\s+", "", title)


def build_morning_brief(
    raw_items: list[dict[str, Any]],
    as_of: datetime,
    valid_tickers: set[str],
) -> dict[str, Any]:
    recent = [it for it in filter_recent_items(raw_items, as_of) if not _is_noise(it["title"])]
    enriched = [
        {**it, "ticker": extract_ticker(it["title"], it.get("tagged_symbols"), valid_tickers)}
        for it in recent
    ]
    deduped = deduplicate_items(enriched)

    intl_candidates: list[tuple[tuple[int, int, float], dict[str, Any]]] = []
    macro_candidates: list[tuple[tuple[int, int, float], dict[str, Any]]] = []
    corp_candidates: list[tuple[tuple[int, int, float], dict[str, Any]]] = []

    for item in deduped:
        title = item["title"]
        hint = item.get("category_hint", "auto")
        ticker = item.get("ticker")
        intl_hits = _keyword_score(title, INTL_KEYWORDS)
        macro_hits = _keyword_score(title, MACRO_KEYWORDS)
        src_rank = SOURCE_PRIORITY.get(item["source_name"], 0)
        ts = float(item.get("published_ts", 0.0))

        # Corporate items must have a verified 3-letter VN stock ticker (never hijack intl or macro feeds).
        explicit_corp_syntax = bool(re.match(r"^[A-Z]{3}\s*[:–—-]\s+", title) or re.search(r"\([A-Z]{3}\)", title))
        if ticker and hint != "intl" and (hint == "corp" or item.get("tagged_symbols") or explicit_corp_syntax or (hint != "macro" and intl_hits == 0)):
            corp_candidates.append(((1 if item.get("tagged_symbols") else 0, src_rank, ts), item))
            continue

        if hint == "intl" and intl_hits >= 1:
            intl_candidates.append(((intl_hits, src_rank, ts), item))
        elif hint == "auto" and intl_hits >= 2 and macro_hits == 0:
            intl_candidates.append(((intl_hits, src_rank, ts), item))
        elif hint == "macro" and macro_hits >= 1:
            macro_candidates.append(((macro_hits, src_rank, ts), item))
        elif macro_hits >= 2 and intl_hits == 0:
            macro_candidates.append(((macro_hits, src_rank, ts), item))
        elif hint == "intl" and macro_hits == 0 and item["source_name"] == "Vietstock":
            intl_candidates.append(((0, src_rank, ts), item))
        elif hint == "macro" and item["source_name"] == "Vietstock":
            macro_candidates.append(((0, src_rank, ts), item))

    intl_candidates.sort(key=lambda pair: pair[0], reverse=True)
    macro_candidates.sort(key=lambda pair: pair[0], reverse=True)
    corp_candidates.sort(key=lambda pair: pair[0], reverse=True)

    used_urls: set[str] = set()

    def _pick(cands: list[tuple[Any, dict[str, Any]]], limit: int) -> list[dict[str, Any]]:
        picked: list[dict[str, Any]] = []
        for _, it in cands:
            if it["source_url"] in used_urls:
                continue
            used_urls.add(it["source_url"])
            picked.append(
                {
                    "title": it["title"],
                    "source_name": it["source_name"],
                    "source_url": it["source_url"],
                    "published_at": it["published_at"],
                }
            )
            if len(picked) >= limit:
                break
        return picked

    intl_items = _pick(intl_candidates, MAX_INTL_ITEMS)
    macro_items = _pick(macro_candidates, MAX_MACRO_ITEMS)

    # Prefer 1 item per ticker first for breadth; fill up to MAX_CORP_ITEMS with a 2nd item per ticker only if needed.
    corp_items: list[dict[str, Any]] = []
    ticker_counts: dict[str, int] = {}
    for max_per_ticker in (1, 2):
        for _, it in corp_candidates:
            if len(corp_items) >= MAX_CORP_ITEMS:
                break
            if it["source_url"] in used_urls:
                continue
            tk = str(it["ticker"])
            if ticker_counts.get(tk, 0) >= max_per_ticker:
                continue
            used_urls.add(it["source_url"])
            ticker_counts[tk] = ticker_counts.get(tk, 0) + 1
            corp_items.append(
                {
                    "ticker": tk,
                    "title": it["title"],
                    "display_body": _display_corp_body(tk, it["title"]),
                    "source_name": it["source_name"],
                    "source_url": it["source_url"],
                    "published_at": it["published_at"],
                }
            )

    total = len(intl_items) + len(macro_items) + len(corp_items)
    if total < MIN_TOTAL_ITEMS:
        raise RuntimeError(
            f"Too few valid morning news items ({total} < {MIN_TOTAL_ITEMS}); aborting to avoid empty report."
        )

    return {
        "date": as_of.date().isoformat(),
        "display_date": as_of.strftime("%d/%m/%Y"),
        "weekday_vi": WEEKDAYS_VI[as_of.weekday()],
        "generated_at": as_of.isoformat(timespec="seconds"),
        "window_hours": lookback_hours_for(as_of),
        "total_items": total,
        "international": intl_items,
        "macro": macro_items,
        "corporate": corp_items,
    }


def build_morning_caption(display_date: str) -> str:
    return f"CẬP NHẬT TRƯỚC GIỜ GIAO DỊCH {display_date}"


def render_morning_html(brief: dict[str, Any], brand: dict[str, Any], templates_dir: Path = TEMPLATES_DIR) -> str:
    env = Environment(
        loader=FileSystemLoader(str(templates_dir)),
        autoescape=select_autoescape(["html", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    template = env.get_template("morning.html")
    intl = [{"num": i + 1, **item} for i, item in enumerate(brief["international"])]
    offset_macro = len(intl)
    macro = [{"num": offset_macro + i + 1, **item} for i, item in enumerate(brief["macro"])]
    offset_corp = offset_macro + len(macro)
    corp_all = [{"num": offset_corp + i + 1, **item} for i, item in enumerate(brief["corporate"])]
    mid = (len(corp_all) + 1) // 2
    return template.render(
        brand=brand,
        brief=brief,
        intl_items=intl,
        macro_items=macro,
        corp_left=corp_all[:mid],
        corp_right=corp_all[mid:],
    )


def load_last_morning_date(state_path: Path = STATE_PATH) -> str | None:
    if not state_path.exists():
        return None
    data = json.loads(state_path.read_text(encoding="utf-8"))
    return str(data["last_date"]) if data.get("last_date") else None


def save_last_morning_date(report_date: str, state_path: Path = STATE_PATH) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "last_date": report_date,
        "updated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    state_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def cmd_morning(
    *,
    dry_run: bool = False,
    force: bool = False,
    send_telegram: bool = False,
    as_of: datetime | None = None,
    brand_path: Path = BRAND_PATH,
    cache_dir: Path = CACHE_DIR,
    state_path: Path = STATE_PATH,
    docs_dir: Path = DOCS_DIR,
    output_dir: Path = OUTPUT_DIR,
) -> int:
    now_vn = as_of or datetime.now(VN_TZ)
    report_date = now_vn.date().isoformat()
    last_sent = load_last_morning_date(state_path)
    if not force and last_sent and report_date <= last_sent:
        print(f"[skip] Bản tin sáng {report_date} đã gửi (last_date={last_sent}) — thoát 0.")
        return 0

    brand = json.loads(brand_path.read_text(encoding="utf-8"))
    valid_tickers = load_valid_tickers(cache_dir)
    if not valid_tickers:
        raise RuntimeError(f"No valid VN stock tickers found in {cache_dir}; run backfill first.")

    with httpx.Client(headers=HTTP_HEADERS, timeout=15.0, follow_redirects=True) as client:
        raw_items, feed_status = fetch_all_news(client)

    brief = build_morning_brief(raw_items, now_vn, valid_tickers)
    brief["feeds_status"] = feed_status

    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / f"morning-{report_date}.json"
    json_path.write_text(json.dumps(brief, ensure_ascii=False, indent=2), encoding="utf-8")

    html_doc = render_morning_html(brief, brand)
    archive_png = docs_dir / "archive" / f"morning-{report_date}.png"
    latest_png = docs_dir / "morning-latest.png"
    render_png(html_doc, archive_png)
    shutil.copy2(archive_png, latest_png)

    caption = build_morning_caption(brief["display_date"])
    ok_feeds = sum(1 for f in feed_status if f["status"] == "ok")
    print(
        f"[ok] morning_date={report_date} | window={brief['window_hours']}h | "
        f"feeds={ok_feeds}/{len(feed_status)} | "
        f"intl={len(brief['international'])} macro={len(brief['macro'])} corp={len(brief['corporate'])} | "
        f"caption={caption!r}"
    )
    print(f"[files] png={latest_png} | archive={archive_png} | json={json_path}")

    if send_telegram and not dry_run:
        send_report_telegram(latest_png, caption)
        print("[telegram] Sent morning brief successfully.")
    elif send_telegram and dry_run:
        print("[dry-run] Skipped Telegram send.")

    if not dry_run:
        save_last_morning_date(report_date, state_path)
        print(f"[state] Updated {state_path} -> {report_date}")
    else:
        print("[dry-run] State file not modified.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="akira-partners-morning")
    parser.add_argument("--dry-run", action="store_true", help="Render PNG & JSON without sending Telegram or saving state")
    parser.add_argument("--force", action="store_true", help="Ignore state/last_morning_sent.json guard")
    parser.add_argument("--send-telegram", action="store_true", help="Send morning PNG + 1-line caption to Telegram")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return cmd_morning(dry_run=args.dry_run, force=args.force, send_telegram=args.send_telegram)


if __name__ == "__main__":
    sys.exit(main())
