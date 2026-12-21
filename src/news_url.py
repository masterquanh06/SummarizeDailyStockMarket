from __future__ import annotations

import argparse
import csv
import gzip
import html
import ipaddress
import json
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from src.morning import (
    CONTEXT_ONLY_TICKERS,
    HARD_NON_TICKERS,
    INTL_KEYWORDS,
    MACRO_KEYWORDS,
    VN_TZ,
    clean_text,
    extract_ticker,
    load_valid_tickers,
    parse_published_at,
)
from src.telegram import send_report_telegram, send_text_telegram

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BRAND_PATH = PROJECT_ROOT / "config" / "brand.json"
CACHE_DIR = PROJECT_ROOT / "data" / "cache"
CUSTOM_NEWS_PATH = PROJECT_ROOT / "data" / "custom_news.json"
OUTPUT_DIR = PROJECT_ROOT / "output" / "url_notes"

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
}

DOMAIN_SOURCE_MAP: dict[str, str] = {
    "cafef.vn": "CafeF",
    "vietstock.vn": "Vietstock",
    "fireant.vn": "FireAnt",
    "vnexpress.net": "VnExpress",
    "vneconomy.vn": "VnEconomy",
    "tinnhanhchungkhoan.vn": "ĐTCK",
    "nguoiquansat.vn": "Người Quan Sát",
    "vietnamfinance.vn": "VietnamFinance",
    "ndh.vn": "NDH",
    "bloomberg.com": "Bloomberg",
    "reuters.com": "Reuters",
    "cnbc.com": "CNBC",
    "investing.com": "Investing",
    "ssi.com.vn": "SSI",
    "vndirect.com.vn": "VNDirect",
}

POSITIVE_SIGNALS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Cổ tức tiền mặt / chia thưởng", ("cổ tức tiền mặt", "tạm ứng cổ tức", "chốt quyền cổ tức", "chia cổ tức")),
    ("KQKD tích cực / vượt kế hoạch", ("vượt kế hoạch", "lãi kỷ lục", "lợi nhuận tăng", "lãi tăng", "lãi lớn", "tăng trưởng mạnh", "doanh thu tăng")),
    ("Huy động vốn / trúng thầu / dự án mới", ("trúng thầu", "khởi công", "huy động", "ký kết hợp đồng", "mở rộng công suất", "chấp thuận chủ trương")),
    ("Cổ đông lớn / nội bộ mua vào", ("mua thêm", "đăng ký mua", "trở thành cổ đông lớn", "nâng sở hữu", "gom mạnh")),
    ("Chính sách / dòng vốn hỗ trợ", ("nâng hạng", "hạ lãi suất", "giảm thuế", "mua ròng mạnh", "hỗ trợ thanh khoản")),
)

CAUTION_SIGNALS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Rủi ro pháp lý / phá sản / xử phạt", ("phá sản", "khởi tố", "bắt giữ", "xử phạt", "đình chỉ giao dịch", "hủy niêm yết", "cảnh báo", "kiểm soát đặc biệt")),
    ("KQKD suy giảm / thua lỗ", ("báo lỗ", "lỗ ròng", "lợi nhuận giảm", "sụt giảm mạnh", "không hoàn thành kế hoạch", "kéo dài thời gian chào bán")),
    ("Pha loãng / áp lực phát hành", ("chào bán cổ phiếu", "phát hành thêm", "tăng vốn điều lệ", "esop", "trái phiếu chuyển đổi")),
    ("Nội bộ / cổ đông lớn bán ra", ("đăng ký bán", "bán thỏa thuận", "không còn là cổ đông lớn", "thoái vốn", "bán hết cổ phiếu")),
    ("Áp lực vĩ mô / chi phí vốn", ("tăng lãi suất", "lạm phát vượt", "tỷ giá lập đỉnh", "thuế quan", "gián đoạn vận tải", "bán ròng mạnh")),
)

FACT_NUMBER_RE = re.compile(
    r"(?:\d[\d.,]*\s*(?:%|tỷ|triệu|nghìn|ngàn|điểm|usd|vnd|đồng|cp|cổ phiếu|lần|phiên|tháng|năm|quý|ha|mw))",
    re.IGNORECASE,
)
VN_DATE_RE = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})(?:\s*[,-]?\s*(\d{1,2}):(\d{2}))?")


class UrlSafetyError(ValueError):
    """Raised when a URL fails scheme or public-host SSRF validation."""


def validate_public_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise UrlSafetyError(f"URL không hợp lệ (chỉ hỗ trợ http/https công khai): {url!r}")

    host = parsed.hostname.lower().rstrip(".")
    if host in ("localhost", "localhost.localdomain") or host.endswith((".local", ".internal", ".localhost")):
        raise UrlSafetyError(f"Chặn truy cập host nội bộ: {host}")

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, None)
        except socket.gaierror as exc:
            raise UrlSafetyError(f"Không phân giải được tên miền {host}: {exc}") from exc
        ips = {ipaddress.ip_address(info[4][0]) for info in infos if info[4]}
        if not ips or any(not addr.is_global for addr in ips):
            raise UrlSafetyError(f"Chặn truy cập IP không công khai cho host: {host}")
    else:
        if not ip.is_global:
            raise UrlSafetyError(f"Chặn truy cập IP nội bộ: {host}")
    return cleaned


def source_name_from_url(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    for domain, label in DOMAIN_SOURCE_MAP.items():
        if host == domain or host.endswith("." + domain):
            return label
    return host or "Web"


class _ArticleHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.title_parts: list[str] = []
        self.h1_parts: list[str] = []
        self.p_list: list[str] = []
        self.json_ld_blocks: list[str] = []
        self.time_attrs: list[str] = []

        self._skip_depth = 0
        self._in_title = False
        self._in_h1 = False
        self._in_p = False
        self._in_json_ld = False
        self._cur_p: list[str] = []
        self._cur_json: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if t == "meta":
            key = (attr_map.get("property") or attr_map.get("name") or "").strip().lower()
            content = attr_map.get("content", "").strip()
            if key and content and key not in self.meta:
                self.meta[key] = content
            return

        if t == "time" and attr_map.get("datetime"):
            self.time_attrs.append(attr_map["datetime"].strip())

        if t == "script":
            stype = attr_map.get("type", "").lower()
            if "ld+json" in stype:
                self._in_json_ld = True
                self._cur_json = []
            else:
                self._skip_depth += 1
            return

        if t in ("style", "noscript", "svg", "nav", "footer", "aside", "header"):
            self._skip_depth += 1
            return

        if self._skip_depth > 0:
            return

        if t == "title":
            self._in_title = True
        elif t == "h1" and not self.h1_parts:
            self._in_h1 = True
        elif t == "p":
            self._in_p = True
            self._cur_p = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "script":
            if self._in_json_ld:
                self._in_json_ld = False
                block = "".join(self._cur_json).strip()
                if block:
                    self.json_ld_blocks.append(block)
            elif self._skip_depth > 0:
                self._skip_depth -= 1
            return

        if t in ("style", "noscript", "svg", "nav", "footer", "aside", "header"):
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return

        if t == "title":
            self._in_title = False
        elif t == "h1":
            self._in_h1 = False
        elif t == "p" and self._in_p:
            self._in_p = False
            para = clean_text("".join(self._cur_p))
            if len(para) >= 35:
                self.p_list.append(para)

    def handle_data(self, data: str) -> None:
        if self._in_json_ld:
            self._cur_json.append(data)
            return
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
        if self._in_h1:
            self.h1_parts.append(data)
        if self._in_p:
            self._cur_p.append(data)


def _extract_json_ld_fields(blocks: list[str]) -> tuple[str | None, str | None, str | None]:
    headline: str | None = None
    published: str | None = None
    description: str | None = None

    def _walk(obj: Any) -> None:
        nonlocal headline, published, description
        if isinstance(obj, list):
            for item in obj:
                _walk(item)
            return
        if not isinstance(obj, dict):
            return
        if not headline and isinstance(obj.get("headline"), str):
            headline = clean_text(obj["headline"])
        if not published and isinstance(obj.get("datePublished"), str):
            published = obj["datePublished"].strip()
        if not description and isinstance(obj.get("description"), str):
            description = clean_text(obj["description"])
        if "@graph" in obj:
            _walk(obj["@graph"])

    for raw in blocks:
        try:
            _walk(json.loads(raw))
        except ValueError:
            continue
    return headline, published, description


def _clean_site_title_suffix(title: str) -> str:
    return re.sub(r"\s*[\-|–|—|\|]\s*(?:CafeF|Vietstock|FireAnt|VnExpress|VnEconomy).*$", "", title, flags=re.I).strip()


def _parse_vn_date_fallback(text: str) -> datetime | None:
    m = VN_DATE_RE.search(text[:2000])
    if not m:
        return None
    day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
    hour = int(m.group(4)) if m.group(4) else 0
    minute = int(m.group(5)) if m.group(5) else 0
    try:
        return datetime(year, month, day, hour, minute, tzinfo=VN_TZ)
    except ValueError:
        return None


def extract_key_facts(lead: str, paragraphs: list[str], *, max_facts: int = 3) -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()
    pool = ([lead] if lead else []) + paragraphs[:15]
    for block in pool:
        for sentence in re.split(r"(?<=[.!?])\s+", block):
            s = clean_text(sentence)
            if len(s) < 30 or len(s) > 260:
                continue
            if not FACT_NUMBER_RE.search(s):
                continue
            key = s.lower()
            if key in seen:
                continue
            seen.add(key)
            candidates.append(s)
            if len(candidates) >= max_facts:
                return candidates
    return candidates


def parse_article_html(html_text: str, url: str) -> dict[str, Any]:
    parser = _ArticleHTMLParser()
    parser.feed(html_text)
    ld_title, ld_pub, ld_desc = _extract_json_ld_fields(parser.json_ld_blocks)

    raw_title = (
        ld_title
        or clean_text(parser.meta.get("og:title"))
        or clean_text("".join(parser.h1_parts))
        or clean_text("".join(parser.title_parts))
    )
    title = _clean_site_title_suffix(raw_title)

    lead = (
        clean_text(parser.meta.get("og:description"))
        or clean_text(parser.meta.get("description"))
        or (ld_desc or "")
        or (parser.p_list[0] if parser.p_list else "")
    )

    pub_dt: datetime | None = None
    for raw_pub in (
        ld_pub,
        parser.meta.get("article:published_time"),
        parser.meta.get("pubdate"),
        parser.meta.get("publishdate"),
        parser.meta.get("date"),
        *(parser.time_attrs[:2]),
    ):
        pub_dt = parse_published_at(raw_pub)
        if pub_dt is not None:
            break
    if pub_dt is None:
        pub_dt = _parse_vn_date_fallback(html.unescape(html_text[:8000]))

    body_text = "\n".join(parser.p_list[:20])
    key_facts = extract_key_facts(lead, parser.p_list)

    return {
        "title": title,
        "source_name": source_name_from_url(url),
        "source_url": url,
        "published_at": pub_dt.isoformat() if pub_dt else None,
        "lead": lead,
        "paragraphs": parser.p_list[:20],
        "body_text": body_text,
        "key_facts": key_facts,
    }


def _fetch_via_playwright_cli(url: str, *, screenshot_path: Path | None = None, timeout: int = 35) -> dict[str, Any]:
    cli = shutil.which("playwright-cli")
    if not cli:
        raise FileNotFoundError("playwright-cli binary not found on PATH")

    session = f"url_{uuid.uuid4().hex[:8]}"
    js_extract = (
        "JSON.stringify({"
        "title: document.querySelector('meta[property=\"og:title\"]')?.content || document.querySelector('h1')?.innerText || document.title || '',"
        "lead: document.querySelector('meta[property=\"og:description\"]')?.content || document.querySelector('meta[name=\"description\"]')?.content || '',"
        "published_at: document.querySelector('meta[property=\"article:published_time\"]')?.content || document.querySelector('time')?.getAttribute('datetime') || '',"
        "paragraphs: [...document.querySelectorAll('article p, main p, p')].map(p => (p.innerText || '').trim()).filter(t => t.length >= 35).slice(0, 20)"
        "})"
    )
    with tempfile.TemporaryDirectory(prefix="pwcli_") as tmpdir:
        try:
            subprocess.run(
                [cli, f"-s={session}", "open", url],
                cwd=tmpdir,
                check=True,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            ev = subprocess.run(
                [cli, f"-s={session}", "--raw", "eval", js_extract],
                cwd=tmpdir,
                check=True,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            if screenshot_path is not None:
                # Dismiss common notification/cookie modal overlays (e.g. FireAnt "Để sau") before screenshot.
                js_dismiss = (
                    "(() => {"
                    "for (const b of document.querySelectorAll('button, [role=button]')) {"
                    "  const t = (b.innerText || '').trim().toLowerCase();"
                    "  if (['để sau', 'bỏ qua', 'đóng', 'later', 'close', 'not now'].includes(t)) { b.click(); break; }"
                    "}"
                    "})()"
                )
                subprocess.run([cli, f"-s={session}", "eval", js_dismiss], cwd=tmpdir, check=False, capture_output=True, text=True, timeout=10)
                subprocess.run([cli, f"-s={session}", "press", "Escape"], cwd=tmpdir, check=False, capture_output=True, text=True, timeout=10)
                screenshot_path.parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(
                    [cli, f"-s={session}", "screenshot", f"--filename={screenshot_path.resolve()}"],
                    cwd=tmpdir,
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )
        finally:
            subprocess.run(
                [cli, f"-s={session}", "close"],
                cwd=tmpdir,
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )

    raw_out = ev.stdout.strip()
    # playwright-cli --raw returns a JSON-encoded string literal when JS returns JSON.stringify(...)
    parsed = json.loads(raw_out)
    if isinstance(parsed, str):
        parsed = json.loads(parsed)
    title = _clean_site_title_suffix(clean_text(parsed.get("title")))
    lead = clean_text(parsed.get("lead"))
    paragraphs = [clean_text(p) for p in (parsed.get("paragraphs") or []) if clean_text(p)]
    pub_dt = parse_published_at(parsed.get("published_at"))
    return {
        "title": title,
        "source_name": source_name_from_url(url),
        "source_url": url,
        "published_at": pub_dt.isoformat() if pub_dt else None,
        "lead": lead or (paragraphs[0] if paragraphs else ""),
        "paragraphs": paragraphs,
        "body_text": "\n".join(paragraphs),
        "key_facts": extract_key_facts(lead, paragraphs),
        "fetched_via": "playwright-cli",
    }


def _fetch_via_python_playwright(url: str, *, screenshot_path: Path | None = None, timeout_ms: int = 20000) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            page.wait_for_timeout(1200)
            html_text = page.content()
            if screenshot_path is not None:
                screenshot_path.parent.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(screenshot_path), full_page=False)
        finally:
            browser.close()
    article = parse_article_html(html_text, url)
    article["fetched_via"] = "playwright-python"
    return article


def fetch_article(
    url: str,
    *,
    client: httpx.Client | None = None,
    use_browser_fallback: bool = True,
    screenshot_path: Path | None = None,
    validate_url: bool = True,
) -> dict[str, Any]:
    target = validate_public_url(url) if validate_url else url.strip()

    article: dict[str, Any] | None = None
    http_err: Exception | None = None

    if screenshot_path is None:
        own_client = client is None
        http = client or httpx.Client(headers=HTTP_HEADERS, timeout=15.0, follow_redirects=True)
        try:
            for attempt in range(2):
                try:
                    resp = http.get(target)
                    resp.raise_for_status()
                    article = parse_article_html(resp.text, target)
                    article["fetched_via"] = "httpx"
                    break
                except httpx.HTTPError as exc:
                    http_err = exc
                    if attempt == 0:
                        time.sleep(1.0)
        finally:
            if own_client:
                http.close()

    thin_content = article is None or (not article.get("title")) or (len(article.get("body_text", "")) < 220)
    if (thin_content or screenshot_path is not None) and use_browser_fallback:
        try:
            article = _fetch_via_playwright_cli(target, screenshot_path=screenshot_path)
        except Exception:
            try:
                article = _fetch_via_python_playwright(target, screenshot_path=screenshot_path)
            except Exception as bw_exc:
                if article is None:
                    raise RuntimeError(f"Không tải được URL {target}: http={http_err}, browser={bw_exc}") from bw_exc

    if article is None or not article.get("title"):
        raise RuntimeError(f"Không trích xuất được tiêu đề từ URL {target}: {http_err}")
    return article


def extract_all_tickers(article: dict[str, Any], valid_tickers: set[str], *, max_tickers: int = 4) -> list[str]:
    found: list[str] = []
    title = article.get("title") or ""
    lead = article.get("lead") or ""
    body = article.get("body_text") or ""

    primary = extract_ticker(title, None, valid_tickers)
    if primary:
        found.append(primary)

    # Scan title + lead + opening excerpt for additional explicit or safe bare 3-letter VN tickers.
    excerpt = f"{title}\n{lead}\n{body[:1200]}"
    for pat in (
        r"\(([A-Z]{3})\)",
        r"(?:HOSE|HSX|HNX|UPCoM|UPCOM)\s*:\s*([A-Z]{3})\b",
        r"(?:cổ phiếu|mã|CP)\s+([A-Z]{3})\b",
    ):
        for m in re.finditer(pat, excerpt):
            c = m.group(1)
            if c in valid_tickers and c not in HARD_NON_TICKERS and c not in found:
                found.append(c)
                if len(found) >= max_tickers:
                    return found

    for m in re.finditer(r"(?<![A-Za-z0-9À-ỹ.])([A-Z]{3})(?![A-Za-z0-9À-ỹ])", f"{title}\n{lead}"):
        c = m.group(1)
        if c in HARD_NON_TICKERS or c in CONTEXT_ONLY_TICKERS or c not in valid_tickers or c in found:
            continue
        before = f"{title}\n{lead}"[: m.start()].rstrip()
        if before and before[-1].isdigit():
            continue
        if c == "HCM" and re.search(r"TP\s*$", before, flags=re.IGNORECASE):
            continue
        found.append(c)
        if len(found) >= max_tickers:
            return found

    return found


def load_ticker_cache_context(tickers: list[str], cache_dir: Path = CACHE_DIR) -> list[dict[str, Any]]:
    if not tickers:
        return []
    icb_map: dict[str, str] = {}
    icb_file = cache_dir / "icb_mapping.json"
    if icb_file.exists():
        icb_map = json.loads(icb_file.read_text(encoding="utf-8")).get("mapping") or {}

    target_set = set(tickers)
    rows_by_code: dict[str, list[dict[str, Any]]] = {c: [] for c in tickers}
    prices_dir = cache_dir / "prices"
    if prices_dir.exists():
        # Read latest 2 monthly files (up to ~42 trading sessions -> enough for MA20 & 20D avg vol).
        for path in sorted(prices_dir.glob("*.csv.gz"), reverse=True)[:2]:
            with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
                for row in csv.DictReader(fh):
                    code = str(row.get("code") or "").strip().upper()
                    if code in target_set:
                        rows_by_code[code].append(
                            {
                                "date": row["date"],
                                "close": float(row["close"]),
                                "ad_close": float(row["ad_close"]),
                                "nm_volume": float(row["nm_volume"]),
                                "nm_value": float(row["nm_value"]),
                                "pct_change": float(row["pct_change"]),
                            }
                        )

    contexts: list[dict[str, Any]] = []
    for code in tickers:
        hist = sorted({r["date"]: r for r in rows_by_code[code]}.values(), key=lambda x: x["date"])
        sector = icb_map.get(code)
        if not hist:
            contexts.append({"code": code, "sector": sector, "has_hose_cache": False})
            continue
        latest = hist[-1]
        ma20 = sum(r["ad_close"] for r in hist[-20:]) / len(hist[-20:]) if len(hist) >= 20 else None
        prev_20 = hist[-21:-1] if len(hist) >= 21 else hist[:-1]
        avg_vol20 = sum(r["nm_volume"] for r in prev_20) / len(prev_20) if prev_20 else None
        contexts.append(
            {
                "code": code,
                "sector": sector,
                "has_hose_cache": True,
                "latest_date": latest["date"],
                "close": round(latest["close"], 2),
                "pct_change": round(latest["pct_change"], 2),
                "nm_value_bn": round(latest["nm_value"] / 1e9, 1),
                "ma20": round(ma20, 2) if ma20 is not None else None,
                "above_ma20": (latest["ad_close"] > ma20) if ma20 is not None else None,
                "vol_vs_avg20": round(latest["nm_volume"] / avg_vol20, 2) if avg_vol20 and avg_vol20 > 0 else None,
            }
        )
    return contexts


def analyze_article(article: dict[str, Any], *, cache_dir: Path = CACHE_DIR) -> dict[str, Any]:
    valid_tickers = load_valid_tickers(cache_dir)
    tickers = extract_all_tickers(article, valid_tickers)
    ticker_contexts = load_ticker_cache_context(tickers, cache_dir)

    text_blob = f" {article.get('title', '')} {article.get('lead', '')} {' '.join(article.get('key_facts') or [])} ".lower()
    intl_hits = sum(1 for kw in INTL_KEYWORDS if kw in text_blob)
    macro_hits = sum(1 for kw in MACRO_KEYWORDS if kw in text_blob)

    if tickers:
        category = "Cập nhật doanh nghiệp"
        category_hint = "corp"
    elif intl_hits > macro_hits and intl_hits >= 1:
        category = "Thị trường quốc tế"
        category_hint = "intl"
    elif macro_hits >= 1:
        category = "Vĩ mô trong nước"
        category_hint = "macro"
    else:
        category = "Tin thị trường chung"
        category_hint = "auto"

    pos_tags = [label for label, kws in POSITIVE_SIGNALS if any(k in text_blob for k in kws)]
    neg_tags = [label for label, kws in CAUTION_SIGNALS if any(k in text_blob for k in kws)]

    if pos_tags and not neg_tags:
        stance = "Tích cực (tín hiệu sự kiện hỗ trợ)"
    elif neg_tags and not pos_tags:
        stance = "Thận trọng (có yếu tố rủi ro cần theo dõi)"
    elif pos_tags and neg_tags:
        stance = "Đa chiều (vừa có yếu tố hỗ trợ vừa có rủi ro)"
    else:
        stance = "Trung tính / Thông tin nền"

    notes: list[str] = []
    if pos_tags:
        notes.append(f"Yếu tố hỗ trợ ghi nhận trong bài: {', '.join(pos_tags)}.")
    if neg_tags:
        notes.append(f"Yếu tố rủi ro / cần theo dõi: {', '.join(neg_tags)}.")
    for ctx in ticker_contexts:
        if ctx.get("has_hose_cache"):
            ma_note = ""
            if ctx["above_ma20"] is True:
                ma_note = f", trên MA20 ({ctx['ma20']})"
            elif ctx["above_ma20"] is False:
                ma_note = f", dưới MA20 ({ctx['ma20']})"
            sec_part = f" [{ctx['sector']}]" if ctx.get("sector") else ""
            notes.append(
                f"{ctx['code']}{sec_part} (phiên {ctx['latest_date']}): giá {ctx['close']} "
                f"({ctx['pct_change']:+.2f}%), GTGD {ctx['nm_value_bn']} tỷ{ma_note}."
            )
        else:
            sec_part = f" [{ctx['sector']}]" if ctx.get("sector") else ""
            notes.append(f"{ctx['code']}{sec_part}: chưa có trong cache HOSE (mã HNX/UPCoM hoặc mới niêm yết).")

    if not article.get("key_facts"):
        notes.append("Lưu ý kiểm chứng: Chưa trích được câu chứa số liệu định lượng rõ ràng từ bài gốc — cần đọc trực tiếp link nguồn.")

    return {
        **article,
        "category": category,
        "category_hint": category_hint,
        "tickers": tickers,
        "ticker_contexts": ticker_contexts,
        "stance": stance,
        "positive_signals": pos_tags,
        "caution_signals": neg_tags,
        "evaluation_notes": notes,
        "analyzed_at_vn": datetime.now(VN_TZ).isoformat(timespec="seconds"),
    }


def format_url_analysis_message(analysis: dict[str, Any], brand: dict[str, Any] | None = None) -> str:
    brand_name = str((brand or {}).get("brand_name") or "AKIRA PARTNERS").strip()
    pub_str = "Chưa rõ thời gian đăng"
    if analysis.get("published_at"):
        dt = parse_published_at(analysis["published_at"])
        if dt:
            pub_str = dt.strftime("%d/%m/%Y %H:%M")

    lines = [
        f"{brand_name} | PHÂN TÍCH NHANH TIN TỪ LINK",
        f"• Tiêu đề: {analysis['title']}",
        f"• Nguồn: {analysis['source_name']} ({pub_str}) | Nhóm: {analysis['category']}",
    ]

    if analysis.get("tickers"):
        lines.append(f"• Mã liên quan: {', '.join(analysis['tickers'])}")

    if analysis.get("key_facts"):
        lines.append("• Số liệu nguyên văn từ bài:")
        for fact in analysis["key_facts"][:3]:
            lines.append(f"  - {fact}")
    elif analysis.get("lead"):
        lines.append(f"• Tóm lược gốc: {analysis['lead'][:240]}")

    lines.append(f"• Đánh giá nhanh: {analysis['stance']}")
    for note in (analysis.get("evaluation_notes") or [])[:4]:
        lines.append(f"  - {note}")

    lines.append(f"• Link gốc: {analysis['source_url']}")
    return "\n".join(lines)


def save_custom_news_item(
    analysis: dict[str, Any],
    custom_news_path: Path = CUSTOM_NEWS_PATH,
    *,
    max_items: int = 50,
) -> Path:
    custom_news_path.parent.mkdir(parents=True, exist_ok=True)
    existing: list[dict[str, Any]] = []
    if custom_news_path.exists():
        try:
            loaded = json.loads(custom_news_path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                existing = loaded
        except ValueError:
            existing = []

    pub_iso = analysis.get("published_at") or datetime.now(VN_TZ).isoformat(timespec="seconds")
    record = {
        "title": analysis["title"],
        "source_name": analysis["source_name"],
        "source_url": analysis["source_url"],
        "published_at": pub_iso,
        "category_hint": analysis.get("category_hint", "auto"),
        "tagged_symbols": list(analysis.get("tickers") or []),
        "pinned": True,
        "added_at_vn": datetime.now(VN_TZ).isoformat(timespec="seconds"),
    }
    filtered = [item for item in existing if item.get("source_url") != record["source_url"]]
    filtered.insert(0, record)
    custom_news_path.write_text(
        json.dumps(filtered[:max_items], ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return custom_news_path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="akira-partners-news-url")
    parser.add_argument("url", help="Public article URL to fetch, verify, and analyze")
    parser.add_argument("--add", action="store_true", help="Pin verified article into data/custom_news.json for morning brief")
    parser.add_argument("--screenshot", default=None, help="Optional PNG path to capture webpage via playwright-cli")
    parser.add_argument("--save-json", action="store_true", help="Save full analysis JSON to output/url_notes/")
    parser.add_argument("--send-telegram", action="store_true", help="Send analysis (and optional screenshot) to Telegram")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    brand = json.loads(BRAND_PATH.read_text(encoding="utf-8")) if BRAND_PATH.exists() else {}
    shot = Path(args.screenshot) if args.screenshot else None

    article = fetch_article(args.url, screenshot_path=shot)
    analysis = analyze_article(article)
    msg = format_url_analysis_message(analysis, brand)
    print(msg)

    if args.add:
        path = save_custom_news_item(analysis)
        print(f"[custom-news] Pinned into {path}")

    if args.save_json:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(VN_TZ).strftime("%Y%m%d-%H%M%S")
        out_json = OUTPUT_DIR / f"url-{stamp}.json"
        out_json.write_text(json.dumps(analysis, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[saved] {out_json}")

    if args.send_telegram:
        if shot and shot.exists():
            send_report_telegram(shot, msg)
        else:
            send_text_telegram(msg)
        print("[telegram] Sent URL analysis successfully.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
