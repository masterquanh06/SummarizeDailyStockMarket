from __future__ import annotations

import argparse
import csv
import gzip
import html
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from jinja2 import Environment, FileSystemLoader, select_autoescape

from src.morning import (
    CONTEXT_ONLY_TICKERS,
    DOMESTIC_VN_KEYWORDS,
    HARD_NON_TICKERS,
    INTL_KEYWORDS,
    MACRO_KEYWORDS,
    VN_TZ,
    _has_foreign_context,
    _keyword_score,
    clean_text,
    extract_ticker,
    load_valid_tickers,
    parse_published_at,
)
from src.render import render_png
from src.telegram import _load_dotenv, send_report_telegram, send_text_telegram

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BRAND_PATH = PROJECT_ROOT / "config" / "brand.json"
CACHE_DIR = PROJECT_ROOT / "data" / "cache"
TEMPLATES_DIR = PROJECT_ROOT / "templates"
CUSTOM_NEWS_PATH = PROJECT_ROOT / "data" / "custom_news.json"
OUTPUT_DIR = PROJECT_ROOT / "output" / "url_notes"

GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1/interactions"
DEFAULT_GEMINI_MODEL = "gemini-4-hydrogen"
GEMINI_TIMEOUT_SEC = 15.0
SNAP_CAPTION_MAX_CHARS = 900
CHART_MAX_SESSIONS = 60
CHART_MIN_SESSIONS = 5
MA20_WINDOW = 20
WINDOW_3M_DAYS = 92

GEMINI_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "headline_tag": {
            "type": "string",
            "description": "Nhãn tác động ngắn 2-5 từ bằng tiếng Việt (vd: Hỗ trợ ngành thép, Áp lực tỷ giá, Cổ tức tiền mặt).",
        },
        "key_points": {
            "type": "array",
            "items": {"type": "string"},
            "description": "2-4 gạch đầu dòng điểm chính kèm đúng số liệu gốc từ bài viết.",
        },
        "market_impact": {
            "type": "array",
            "items": {"type": "string"},
            "description": "2-3 gạch đầu dòng tác động thị trường, nêu rõ ngành/mã hưởng lợi hoặc chịu áp lực và lý do ngắn gọn.",
        },
        "watch_next": {
            "type": "array",
            "items": {"type": "string"},
            "description": "1-3 gạch đầu dòng mốc giá, dữ liệu hoặc sự kiện cần theo dõi kế tiếp.",
        },
    },
    "required": ["headline_tag", "key_points", "market_impact", "watch_next"],
}

GEMINI_SYSTEM_INSTRUCTION = (
    "Bạn là chuyên viên phân tích thị trường chứng khoán Việt Nam (HOSE) của AKIRA PARTNERS. "
    "Nhiệm vụ: đọc bài báo và dữ liệu giá HOSE (nếu có) được cung cấp, trả về JSON đúng schema yêu cầu.\n"
    "QUY TẮC BẮT BUỘC:\n"
    "1. CHỈ sử dụng các con số có mặt trực tiếp trong bài viết và dữ liệu cache HOSE đi kèm. "
    "TUYỆT ĐỐI KHÔNG tự bịa hay suy diễn thêm số liệu, giá mục tiêu, định giá P/E hay KQKD không có trong nguồn.\n"
    "2. Viết tiếng Việt tài chính sắc nét, khách quan, ngắn gọn (mỗi ý 15-35 từ), KHÔNG dùng câu sáo rỗng kiểu 'Trung tính / Thông tin nền'.\n"
    "3. Không khuyến nghị mua/bán cụ thể; chỉ nêu rõ cơ chế tác động, nhóm ngành/mã hưởng lợi hoặc chịu áp lực và mốc cần theo dõi tiếp."
)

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
    seen: list[str] = []
    # Scan full body paragraphs before meta lead so complete sentences beat truncated og:description snippets ("...").
    pool = paragraphs[:15] + ([lead] if lead else [])
    for block in pool:
        for sentence in re.split(r"(?<=[.!?])\s+", block):
            s = clean_text(sentence)
            if len(s) < 30 or len(s) > 260:
                continue
            if not FACT_NUMBER_RE.search(s):
                continue
            key = s.rstrip(".… ").lower()
            if any(key == prev or prev.startswith(key) or key.startswith(prev) for prev in seen):
                continue
            seen.append(key)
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

    body_text = "\n".join(parser.p_list[:25])
    key_facts = extract_key_facts(lead, parser.p_list)

    return {
        "title": title,
        "source_name": source_name_from_url(url),
        "source_url": url,
        "published_at": pub_dt.isoformat() if pub_dt else None,
        "lead": lead,
        "paragraphs": parser.p_list[:25],
        "body_text": body_text,
        "key_facts": key_facts,
    }


def _fetch_via_playwright_cli(url: str, *, timeout: int = 35) -> dict[str, Any]:
    cli = shutil.which("playwright-cli")
    if not cli:
        raise FileNotFoundError("playwright-cli binary not found on PATH")

    session = f"url_{uuid.uuid4().hex[:8]}"
    js_extract = (
        "(() => {"
        "const noiseSel = 'nav,header,footer,aside,[class*=\"sidebar\"],[class*=\"related\"],[class*=\"comment\"],[class*=\"menu\"],[class*=\"box-tin\"]';"
        "const containers = ['article','[role=\"main\"]','.detail-content','.fck_detail','.content-detail','.article-body','.main-detail','main'];"
        "let paras = [];"
        "for (const sel of containers) {"
        "  const root = document.querySelector(sel);"
        "  if (!root) continue;"
        "  const list = [...root.querySelectorAll('p')].filter(p => !p.closest(noiseSel)).map(p => (p.innerText || '').trim()).filter(t => t.length >= 35);"
        "  if (list.length >= 2) { paras = list; break; }"
        "}"
        "if (paras.length < 2) {"
        "  paras = [...document.querySelectorAll('p')].filter(p => !p.closest(noiseSel)).map(p => (p.innerText || '').trim()).filter(t => t.length >= 35);"
        "}"
        "return JSON.stringify({"
        "  title: document.querySelector('meta[property=\"og:title\"]')?.content || document.querySelector('h1')?.innerText || document.title || '',"
        "  lead: document.querySelector('meta[property=\"og:description\"]')?.content || document.querySelector('meta[name=\"description\"]')?.content || '',"
        "  published_at: document.querySelector('meta[property=\"article:published_time\"]')?.content || document.querySelector('time')?.getAttribute('datetime') || '',"
        "  date_hint: (document.querySelector('time, [class*=\"date\"], [class*=\"time\"]')?.innerText || '').trim(),"
        "  paragraphs: paras.slice(0, 25)"
        "});"
        "})()"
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
    parsed = json.loads(raw_out)
    if isinstance(parsed, str):
        parsed = json.loads(parsed)
    title = _clean_site_title_suffix(clean_text(parsed.get("title")))
    lead = clean_text(parsed.get("lead"))
    paragraphs = [clean_text(p) for p in (parsed.get("paragraphs") or []) if clean_text(p)]
    pub_dt = parse_published_at(parsed.get("published_at")) or _parse_vn_date_fallback(str(parsed.get("date_hint") or ""))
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


def _fetch_via_python_playwright(url: str, *, timeout_ms: int = 20000) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            page.wait_for_timeout(1200)
            html_text = page.content()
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
    validate_url: bool = True,
) -> dict[str, Any]:
    target = validate_public_url(url) if validate_url else url.strip()

    article: dict[str, Any] | None = None
    http_err: Exception | None = None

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
    if thin_content and use_browser_fallback:
        try:
            article = _fetch_via_playwright_cli(target)
        except Exception:
            try:
                article = _fetch_via_python_playwright(target)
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


def _clean_round(value: float, ndigits: int) -> float:
    r = round(float(value), ndigits)
    return 0.0 if r == 0 else r


def load_ticker_cache_context(tickers: list[str], cache_dir: Path = CACHE_DIR) -> list[dict[str, Any]]:
    if not tickers:
        return []
    icb_map: dict[str, str] = {}
    icb_file = cache_dir / "icb_mapping.json"
    if icb_file.exists():
        icb_map = json.loads(icb_file.read_text(encoding="utf-8")).get("mapping") or {}

    target_set = set(tickers)
    rows_by_code: dict[str, dict[str, dict[str, Any]]] = {c: {} for c in tickers}
    prices_dir = cache_dir / "prices"
    if prices_dir.exists():
        # Read latest 5 monthly files (~95-105 trading sessions -> 60-session chart + MA20 warm-up + 3M high/low).
        for path in sorted(prices_dir.glob("*.csv.gz"), reverse=True)[:5]:
            try:
                with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
                    for row in csv.DictReader(fh):
                        code = str(row.get("code") or "").strip().upper()
                        d_str = str(row.get("date") or "").strip()
                        if code not in target_set or not d_str:
                            continue
                        try:
                            rows_by_code[code][d_str] = {
                                "date": d_str,
                                "close": float(row["close"]),
                                "ad_close": float(row["ad_close"]),
                                "nm_volume": float(row["nm_volume"]),
                                "nm_value": float(row["nm_value"]),
                                "pct_change": float(row["pct_change"]),
                            }
                        except (KeyError, TypeError, ValueError):
                            continue
            except OSError:
                continue

    contexts: list[dict[str, Any]] = []
    for code in tickers:
        # Sort ascending and deduplicate by trading date before computing rolling MA20 and slicing 60 sessions.
        hist = [rows_by_code[code][d] for d in sorted(rows_by_code[code].keys())]
        sector = icb_map.get(code)
        if not hist:
            contexts.append({"code": code, "sector": sector, "has_hose_cache": False})
            continue

        latest = hist[-1]
        ma20_list: list[float | None] = []
        running_sum = 0.0
        for idx, rec in enumerate(hist):
            running_sum += rec["ad_close"]
            if idx >= MA20_WINDOW:
                running_sum -= hist[idx - MA20_WINDOW]["ad_close"]
            ma20_list.append((running_sum / MA20_WINDOW) if idx >= MA20_WINDOW - 1 else None)

        ma20 = ma20_list[-1]
        pct_vs_ma20 = (
            _clean_round(((latest["ad_close"] - ma20) / ma20) * 100.0, 2)
            if ma20 is not None and ma20 > 0
            else None
        )
        prev_20 = hist[-21:-1] if len(hist) >= 21 else hist[:-1]
        avg_vol20 = sum(r["nm_volume"] for r in prev_20) / len(prev_20) if prev_20 else None

        try:
            latest_d = date.fromisoformat(latest["date"])
            latest_display_date = latest_d.strftime("%d/%m/%Y")
            cutoff_3m = (latest_d - timedelta(days=WINDOW_3M_DAYS)).isoformat()
            w3m = [r for r in hist if r["date"] >= cutoff_3m] or hist[-63:]
        except ValueError:
            latest_display_date = latest["date"]
            w3m = hist[-63:]

        high_3m = max(r["ad_close"] for r in w3m)
        low_3m = min(r["ad_close"] for r in w3m)
        pct_from_high_3m = _clean_round(((latest["ad_close"] - high_3m) / high_3m) * 100.0, 2) if high_3m > 0 else 0.0
        pct_from_low_3m = _clean_round(((latest["ad_close"] - low_3m) / low_3m) * 100.0, 2) if low_3m > 0 else 0.0
        pos_3m_pct = (
            _clean_round(((latest["ad_close"] - low_3m) / (high_3m - low_3m)) * 100.0, 1)
            if high_3m > low_3m
            else 50.0
        )

        start_idx = max(0, len(hist) - CHART_MAX_SESSIONS)
        chart_series = [
            {
                "date": hist[i]["date"],
                "ad_close": _clean_round(hist[i]["ad_close"], 2),
                "ma20": _clean_round(ma20_list[i], 2) if ma20_list[i] is not None else None,
            }
            for i in range(start_idx, len(hist))
        ]

        contexts.append(
            {
                "code": code,
                "sector": sector,
                "has_hose_cache": True,
                "latest_date": latest["date"],
                "latest_display_date": latest_display_date,
                "close": _clean_round(latest["close"], 2),
                "ad_close": _clean_round(latest["ad_close"], 2),
                "pct_change": _clean_round(latest["pct_change"], 2),
                "nm_value_bn": _clean_round(latest["nm_value"] / 1e9, 1),
                "ma20": _clean_round(ma20, 2) if ma20 is not None else None,
                "pct_vs_ma20": pct_vs_ma20,
                "above_ma20": (latest["ad_close"] > ma20) if ma20 is not None else None,
                "vol_vs_avg20": _clean_round(latest["nm_volume"] / avg_vol20, 2) if avg_vol20 and avg_vol20 > 0 else None,
                "high_3m": _clean_round(high_3m, 2),
                "low_3m": _clean_round(low_3m, 2),
                "pct_from_high_3m": pct_from_high_3m,
                "pct_from_low_3m": pct_from_low_3m,
                "pos_3m_pct": pos_3m_pct,
                "chart_series": chart_series,
            }
        )
    return contexts


def build_price_chart_svg_data(ticker_ctx: dict[str, Any] | None) -> dict[str, Any] | None:
    """Build deterministic SVG polyline coordinates for up to 60 HOSE sessions + optional MA20."""
    if not ticker_ctx or not ticker_ctx.get("has_hose_cache"):
        return None
    series = ticker_ctx.get("chart_series") or []
    if len(series) < CHART_MIN_SESSIONS:
        return None

    left, right, top, bottom = 64.0, 996.0, 18.0, 186.0
    width = right - left
    height = bottom - top

    vals = [float(pt["ad_close"]) for pt in series] + [
        float(pt["ma20"]) for pt in series if pt.get("ma20") is not None
    ]
    lo, hi = min(vals), max(vals)
    span = hi - lo
    if span <= 1e-6:
        lo -= max(1.0, lo * 0.05)
        hi += max(1.0, hi * 0.05)
    else:
        pad = span * 0.08
        lo = max(0.0, lo - pad)
        hi += pad
    y_span = hi - lo

    n = len(series)

    def _xy(idx: int, val: float) -> tuple[float, float]:
        x = left + (width * idx / (n - 1)) if n > 1 else left + width / 2.0
        y = bottom - ((val - lo) / y_span) * height
        return round(x, 1), round(y, 1)

    price_coords = [_xy(i, float(pt["ad_close"])) for i, pt in enumerate(series)]
    ma20_coords = [
        _xy(i, float(pt["ma20"])) for i, pt in enumerate(series) if pt.get("ma20") is not None
    ]

    y_ticks = []
    for k in range(4):
        frac = k / 3.0
        val = lo + frac * y_span
        y_pos = round(bottom - frac * height, 1)
        y_ticks.append({"y": y_pos, "label": f"{val:,.2f}"})

    tick_indices = sorted({0, n // 3, (2 * n) // 3, n - 1})
    x_ticks = []
    for idx in tick_indices:
        d_raw = series[idx]["date"]
        try:
            d_lbl = date.fromisoformat(d_raw).strftime("%d/%m")
        except ValueError:
            d_lbl = d_raw[-5:]
        x_pos = _xy(idx, lo)[0]
        anchor = "start" if idx == 0 else ("end" if idx == n - 1 else "middle")
        x_ticks.append({"x": x_pos, "label": d_lbl, "anchor": anchor})

    last_x, last_y = price_coords[-1]
    pct_chg = float(ticker_ctx.get("pct_change") or 0.0)
    latest_disp = ticker_ctx.get("latest_display_date") or ticker_ctx.get("latest_date") or ""

    return {
        "code": ticker_ctx["code"],
        "sector": ticker_ctx.get("sector"),
        "session_count": n,
        "chart_title": f"Diễn biến {n} phiên · chốt {latest_disp}",
        "latest_display_date": latest_disp,
        "close": ticker_ctx["close"],
        "pct_change": pct_chg,
        "ma20": ticker_ctx.get("ma20"),
        "pct_vs_ma20": ticker_ctx.get("pct_vs_ma20"),
        "high_3m": ticker_ctx["high_3m"],
        "low_3m": ticker_ctx["low_3m"],
        "pct_from_high_3m": ticker_ctx["pct_from_high_3m"],
        "pct_from_low_3m": ticker_ctx["pct_from_low_3m"],
        "pos_3m_pct": ticker_ctx["pos_3m_pct"],
        "nm_value_bn": ticker_ctx["nm_value_bn"],
        "vol_vs_avg20": ticker_ctx.get("vol_vs_avg20"),
        "price_points": " ".join(f"{x},{y}" for x, y in price_coords),
        "ma20_points": " ".join(f"{x},{y}" for x, y in ma20_coords),
        "has_ma20": len(ma20_coords) >= 2,
        "last_x": last_x,
        "last_y": last_y,
        "last_dot_color": "#0F7A4A" if pct_chg >= 0 else "#C0392B",
        "y_ticks": y_ticks,
        "x_ticks": x_ticks,
    }


def _redact_secret(text: str, secret: str) -> str:
    if not secret:
        return text
    return text.replace(secret, "[REDACTED]")


def _trim_sentence(text: str, limit: int = 230) -> str:
    cleaned = clean_text(text)
    if len(cleaned) <= limit:
        return cleaned
    cut = cleaned[:limit].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{cut}..."


def _normalize_str_list(raw: Any, *, max_items: int) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        cleaned = clean_text(item).lstrip("-•* ").strip()
        if not cleaned or cleaned.lower() in seen:
            continue
        seen.add(cleaned.lower())
        out.append(cleaned)
        if len(out) >= max_items:
            break
    return out


def parse_gemini_interaction_response(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Parse structured JSON response from Gemini Interactions API `steps` payload."""
    if not isinstance(payload, dict):
        return None
    steps = payload.get("steps")
    if not isinstance(steps, list):
        return None

    text_chunks: list[str] = []
    for step in reversed(steps):
        if not isinstance(step, dict):
            continue
        if step.get("type") != "model_output":
            if text_chunks:
                break
            continue
        content = step.get("content") or []
        if not isinstance(content, list):
            continue
        step_texts = [
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text" and part.get("text")
        ]
        if step_texts:
            text_chunks.insert(0, "".join(step_texts))

    raw_text = "".join(text_chunks).strip()
    if not raw_text:
        return None
    if raw_text.startswith("```"):
        raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.I | re.S).strip()

    try:
        parsed = json.loads(raw_text)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None

    key_points = _normalize_str_list(parsed.get("key_points"), max_items=4)
    market_impact = _normalize_str_list(parsed.get("market_impact"), max_items=3)
    watch_next = _normalize_str_list(parsed.get("watch_next"), max_items=3)
    headline_tag = clean_text(str(parsed.get("headline_tag") or ""))
    if not key_points or not market_impact or not watch_next:
        return None
    if not headline_tag or "trung tính" in headline_tag.lower():
        headline_tag = "Phân tích sự kiện"

    return {
        "headline_tag": headline_tag[:60],
        "key_points": key_points,
        "market_impact": market_impact,
        "watch_next": watch_next,
    }


def _build_gemini_prompt(
    article: dict[str, Any],
    ticker_contexts: list[dict[str, Any]],
    category: str,
) -> str:
    parts = [
        f"Nhóm tin: {category}",
        f"Nguồn: {article.get('source_name') or 'Web'}",
        f"Thời gian đăng: {article.get('published_at') or 'Chưa rõ'}",
        f"Tiêu đề: {article.get('title') or ''}",
    ]
    if article.get("lead"):
        parts.append(f"Mở đầu: {article['lead']}")
    body = (article.get("body_text") or "").strip()
    if body:
        parts.append(f"Nội dung bài:\n{body[:4500]}")

    hose_ctxs = [c for c in ticker_contexts if c.get("has_hose_cache")]
    if hose_ctxs:
        parts.append("\nDữ liệu chốt phiên HOSE đã xác thực từ cache nội bộ (đơn vị giá: nghìn đồng):")
        for c in hose_ctxs[:3]:
            ma_txt = f"MA20={c['ma20']} ({c['pct_vs_ma20']:+.2f}%)" if c.get("ma20") is not None else "chưa đủ 20 phiên MA20"
            parts.append(
                f"- {c['code']} [{c.get('sector') or 'HOSE'}] chốt {c['latest_date']}: "
                f"giá {c['close']} ({c['pct_change']:+.2f}%), {ma_txt}, "
                f"đỉnh 3T={c['high_3m']} ({c['pct_from_high_3m']:+.1f}%), đáy 3T={c['low_3m']} ({c['pct_from_low_3m']:+.1f}%), "
                f"GTGD={c['nm_value_bn']} tỷ."
            )
    return "\n".join(parts)


def call_gemini_analysis(
    article: dict[str, Any],
    ticker_contexts: list[dict[str, Any]],
    category: str,
    *,
    api_key: str | None = None,
    model: str | None = None,
    client: httpx.Client | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    if api_key is None:
        _load_dotenv()
    key = (api_key if api_key is not None else os.environ.get("GEMINI_API_KEY", "")).strip()
    if not key:
        return None, "missing_key"

    model_name = (model or os.environ.get("GEMINI_MODEL", "") or DEFAULT_GEMINI_MODEL).strip()
    req_body: dict[str, Any] = {
        "model": model_name,
        "store": False,
        "system_instruction": GEMINI_SYSTEM_INSTRUCTION,
        "input": _build_gemini_prompt(article, ticker_contexts, category),
        "generation_config": {
            "temperature": 0.15,
            "thinking_level": "low",
            "max_output_tokens": 900,
        },
        "response_format": {
            "type": "text",
            "mime_type": "application/json",
            "schema": GEMINI_RESPONSE_SCHEMA,
        },
    }

    own_client = client is None
    http = client or httpx.Client(timeout=GEMINI_TIMEOUT_SEC)
    try:
        resp = http.post(
            GEMINI_API_URL,
            headers={"x-goog-api-key": key, "Content-Type": "application/json"},
            json=req_body,
        )
        if resp.status_code >= 400:
            snippet = _redact_secret(resp.text[:300].replace("\n", " "), key)
            print(f"[news_url][gemini] HTTP {resp.status_code} (model={model_name}): {snippet}", file=sys.stderr)
            return None, f"http_{resp.status_code}"
        payload = resp.json()
    except Exception as exc:
        err_txt = _redact_secret(str(exc)[:300], key)
        print(f"[news_url][gemini] Request failed (model={model_name}): {err_txt}", file=sys.stderr)
        return None, "api_error"
    finally:
        if own_client:
            http.close()

    parsed = parse_gemini_interaction_response(payload)
    if parsed is None:
        snippet = _redact_secret(json.dumps(payload, ensure_ascii=False)[:300], key)
        print(f"[news_url][gemini] Invalid structured JSON response (model={model_name}): {snippet}", file=sys.stderr)
        return None, "parse_error"
    return parsed, None


def build_structured_fallback_summary(
    article: dict[str, Any],
    *,
    category: str,
    tickers: list[str],
    ticker_contexts: list[dict[str, Any]],
    pos_tags: list[str],
    neg_tags: list[str],
    text_blob: str,
) -> dict[str, Any]:
    """Deterministic 3-section fallback without LLM (never emits 'Trung tính / Thông tin nền')."""
    if pos_tags and not neg_tags:
        headline_tag = "Tín hiệu hỗ trợ"
    elif neg_tags and not pos_tags:
        headline_tag = "Yếu tố cần thận trọng"
    elif pos_tags and neg_tags:
        headline_tag = "Tác động đa chiều"
    elif category == "Thị trường quốc tế":
        headline_tag = "Diễn biến quốc tế"
    elif category == "Vĩ mô trong nước":
        headline_tag = "Cập nhật vĩ mô"
    elif tickers:
        headline_tag = f"Cập nhật doanh nghiệp · {tickers[0]}"
    else:
        headline_tag = "Tiêu điểm thị trường"

    key_points: list[str] = []
    seen_pts: set[str] = set()
    for fact in article.get("key_facts") or []:
        trimmed = _trim_sentence(fact, 240)
        if trimmed and trimmed.lower() not in seen_pts:
            seen_pts.add(trimmed.lower())
            key_points.append(trimmed)
        if len(key_points) >= 3:
            break

    if len(key_points) < 2:
        for extra in [article.get("lead") or "", *(article.get("paragraphs") or [])[:3]]:
            trimmed = _trim_sentence(extra, 240)
            if len(trimmed) < 35 or trimmed.lower() in seen_pts:
                continue
            seen_pts.add(trimmed.lower())
            key_points.append(trimmed)
            if len(key_points) >= 2:
                break
    if not key_points:
        key_points.append(_trim_sentence(article.get("title") or "Xem chi tiết nội dung tại bài viết gốc.", 240))

    market_impact: list[str] = []
    if pos_tags:
        market_impact.append(f"Yếu tố hỗ trợ ghi nhận trực tiếp từ bài: {', '.join(pos_tags)}.")
    if neg_tags:
        market_impact.append(f"Yếu tố rủi ro / áp lực cần lưu ý: {', '.join(neg_tags)}.")

    hose_ctxs = [c for c in ticker_contexts if c.get("has_hose_cache")]
    for ctx in hose_ctxs[:2]:
        sec_part = f" (nhóm {ctx['sector']})" if ctx.get("sector") else ""
        pct_str = "0.00%" if ctx["pct_change"] == 0 else f"{ctx['pct_change']:+.2f}%"
        if ctx.get("ma20") is not None and ctx.get("pct_vs_ma20") is not None:
            ma_pct_str = "0.00%" if ctx["pct_vs_ma20"] == 0 else f"{ctx['pct_vs_ma20']:+.2f}%"
            ma_desc = f"{'trên' if ctx['above_ma20'] else 'dưới'} MA20 ({ctx['ma20']:,.2f}, {ma_pct_str})"
        else:
            ma_desc = "chưa đủ 20 phiên tính MA20"
        market_impact.append(
            f"{ctx['code']}{sec_part} chốt {ctx['latest_display_date']} tại {ctx['close']:,.2f} nghìn đ "
            f"({pct_str}), {ma_desc}, thanh khoản {ctx['nm_value_bn']:,.1f} tỷ."
        )
    for ctx in ticker_contexts:
        if not ctx.get("has_hose_cache") and len(market_impact) < 3:
            sec_part = f" [{ctx['sector']}]" if ctx.get("sector") else ""
            market_impact.append(f"Mã liên quan {ctx['code']}{sec_part} hiện nằm ngoài tập dữ liệu HOSE nội bộ (HNX/UPCoM hoặc mới niêm yết).")

    if not hose_ctxs and len(market_impact) < 3:
        if _keyword_score(text_blob, ("giá vàng", "vàng thế giới", "vàng sjc", "vàng miếng", "kim loại quý")) > 0:
            market_impact.append("Tác động trực tiếp đến tâm lý tài sản phòng thủ, chênh lệch giá vàng trong nước – thế giới và nhóm bán lẻ trang sức.")
        if len(market_impact) < 3 and _keyword_score(text_blob, ("giá dầu", "dầu thô", "brent", "wti", "opec", "xăng dầu", "hormuz")) > 0:
            market_impact.append("Ảnh hưởng trực tiếp biên lợi nhuận nhóm dầu khí – lọc hóa dầu và chi phí nhiên liệu đầu vào của nhóm vận tải, hàng không.")
        if len(market_impact) < 3 and _keyword_score(text_blob, ("tỷ giá", "usd/vnd", "dxy", "fed", "lãi suất", "omo", "nhnn", "trái phiếu chính phủ mỹ", "lợi suất")) > 0:
            market_impact.append("Liên quan đến chi phí vốn và áp lực tỷ giá: nhóm xuất khẩu nhạy theo USD, trong khi ngân hàng và bất động sản nhạy với mặt bằng lãi suất.")
        if len(market_impact) < 3 and _keyword_score(text_blob, ("nâng hạng", "ftse", "msci", "etf", "khối ngoại")) > 0:
            market_impact.append("Tác động tới kỳ vọng dòng vốn ngoại, thanh khoản toàn sàn và nhóm vốn hóa lớn (ngân hàng, chứng khoán, VN30).")
        if not market_impact:
            market_impact.append(f"Thuộc nhóm {category.lower()}; cần theo dõi mức độ lan tỏa sang nhóm ngành dẫn dắt và thanh khoản thị trường chung.")

    watch_next: list[str] = []
    if hose_ctxs:
        p0 = hose_ctxs[0]
        ma_watch = f"mốc MA20 ({p0['ma20']:,.2f} nghìn đ)" if p0.get("ma20") is not None else "vùng giá cân bằng ngắn hạn"
        watch_next.append(
            f"Theo dõi phản ứng giá {p0['code']} quanh {ma_watch} trong biên 3 tháng "
            f"{p0['low_3m']:,.2f} – {p0['high_3m']:,.2f} nghìn đ (hiện cách đỉnh 3T {p0['pct_from_high_3m']:+.1f}%)."
        )
        if p0.get("vol_vs_avg20") is not None:
            watch_next.append(
                f"Kiểm chứng xác nhận dòng tiền ở phiên tới so với mặt bằng thanh khoản hiện tại ({p0['vol_vs_avg20']:.2f}x TB20 phiên)."
            )
    else:
        if category == "Thị trường quốc tế":
            watch_next.append("Theo dõi diễn biến phiên Mỹ/châu Á kế tiếp, chỉ số DXY, lợi suất trái phiếu Mỹ và giá hàng hóa liên quan.")
        elif category == "Vĩ mô trong nước":
            watch_next.append("Theo dõi phản ứng tỷ giá USD/VND, lãi suất liên ngân hàng và động thái điều tiết thanh khoản của NHNN trong các phiên tới.")
        else:
            watch_next.append("Theo dõi thông báo chính thức kế tiếp từ doanh nghiệp/cơ quan quản lý và phản ứng thanh khoản nhóm cổ phiếu liên quan.")
        if not article.get("key_facts"):
            watch_next.append("Bài gốc ít câu định lượng trích xuất tự động — cần đối chiếu trực tiếp bảng biểu/chi tiết tại link nguồn.")

    return {
        "headline_tag": headline_tag,
        "key_points": key_points[:4],
        "market_impact": market_impact[:3],
        "watch_next": watch_next[:3],
    }


def analyze_article(
    article: dict[str, Any],
    *,
    cache_dir: Path = CACHE_DIR,
    use_llm: bool = False,
    gemini_api_key: str | None = None,
    gemini_model: str | None = None,
    gemini_client: httpx.Client | None = None,
) -> dict[str, Any]:
    valid_tickers = load_valid_tickers(cache_dir)
    tickers = extract_all_tickers(article, valid_tickers)
    ticker_contexts = load_ticker_cache_context(tickers, cache_dir)

    title_text = article.get("title") or ""
    text_blob = f" {title_text} {article.get('lead', '')} {' '.join(article.get('key_facts') or [])} "
    intl_hits = _keyword_score(text_blob, INTL_KEYWORDS)
    macro_hits = _keyword_score(text_blob, MACRO_KEYWORDS)
    title_is_foreign = _has_foreign_context(title_text) and _keyword_score(title_text, DOMESTIC_VN_KEYWORDS) == 0

    if tickers:
        category = "Cập nhật doanh nghiệp"
        category_hint = "corp"
    elif title_is_foreign or (intl_hits > macro_hits and intl_hits >= 1):
        category = "Thị trường quốc tế"
        category_hint = "intl"
    elif macro_hits >= 1:
        category = "Vĩ mô trong nước"
        category_hint = "macro"
    else:
        category = "Tin thị trường chung"
        category_hint = "auto"

    pos_tags = [label for label, kws in POSITIVE_SIGNALS if _keyword_score(text_blob, kws) > 0]
    neg_tags = [label for label, kws in CAUTION_SIGNALS if _keyword_score(text_blob, kws) > 0]

    structured: dict[str, Any] | None = None
    analysis_mode = "fallback"
    fallback_reason: str | None = None
    if use_llm:
        structured, fallback_reason = call_gemini_analysis(
            article,
            ticker_contexts,
            category,
            api_key=gemini_api_key,
            model=gemini_model,
            client=gemini_client,
        )
        if structured is not None:
            analysis_mode = "gemini"

    if structured is None:
        structured = build_structured_fallback_summary(
            article,
            category=category,
            tickers=tickers,
            ticker_contexts=ticker_contexts,
            pos_tags=pos_tags,
            neg_tags=neg_tags,
            text_blob=text_blob,
        )

    fallback_notice: str | None = None
    if analysis_mode != "gemini":
        if fallback_reason == "missing_key" or not use_llm:
            fallback_notice = "[Chế độ tóm tắt nhanh — chưa cấu hình GEMINI_API_KEY]"
        else:
            fallback_notice = f"[Chế độ tóm tắt nhanh — Gemini API tạm gián đoạn ({fallback_reason})]"

    if pos_tags and not neg_tags:
        stance = "Tích cực (tín hiệu sự kiện hỗ trợ)"
    elif neg_tags and not pos_tags:
        stance = "Thận trọng (có yếu tố rủi ro cần theo dõi)"
    elif pos_tags and neg_tags:
        stance = "Đa chiều (vừa có yếu tố hỗ trợ vừa có rủi ro)"
    else:
        stance = structured["headline_tag"]

    primary_chart_ctx = next((c for c in ticker_contexts if c.get("has_hose_cache")), None)
    chart_svg = build_price_chart_svg_data(primary_chart_ctx)

    return {
        **article,
        "category": category,
        "category_hint": category_hint,
        "tickers": tickers,
        "ticker_contexts": ticker_contexts,
        "chart_svg": chart_svg,
        "stance": stance,
        "positive_signals": pos_tags,
        "caution_signals": neg_tags,
        "structured_analysis": structured,
        "analysis_mode": analysis_mode,
        "fallback_reason": fallback_reason,
        "fallback_notice": fallback_notice,
        "evaluation_notes": list(structured["market_impact"]) + list(structured["watch_next"]),
        "analyzed_at_vn": datetime.now(VN_TZ).isoformat(timespec="seconds"),
    }


def render_snap_card_html(
    analysis: dict[str, Any],
    brand: dict[str, Any],
    templates_dir: Path = TEMPLATES_DIR,
) -> str:
    env = Environment(
        loader=FileSystemLoader(str(templates_dir)),
        autoescape=select_autoescape(["html", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    template = env.get_template("snap_card.html")

    pub_display = ""
    if analysis.get("published_at"):
        dt = parse_published_at(analysis["published_at"])
        if dt:
            pub_display = dt.strftime("%d/%m/%Y %H:%M")

    pos_tags = analysis.get("positive_signals") or []
    neg_tags = analysis.get("caution_signals") or []
    if pos_tags and not neg_tags:
        tag_cls = "pos"
    elif neg_tags and not pos_tags:
        tag_cls = "neg"
    else:
        tag_cls = "neu"

    ticker_summary_parts = [
        {"code": c["code"], "sector": c.get("sector")}
        for c in (analysis.get("ticker_contexts") or [])
    ]

    return template.render(
        brand=brand,
        a=analysis,
        structured=analysis["structured_analysis"],
        chart=analysis.get("chart_svg"),
        pub_display=pub_display,
        tag_cls=tag_cls,
        ticker_summary_parts=ticker_summary_parts,
    )


def render_snap_card_png(
    analysis: dict[str, Any],
    brand: dict[str, Any],
    output_png: Path,
    templates_dir: Path = TEMPLATES_DIR,
) -> Path:
    html_doc = render_snap_card_html(analysis, brand, templates_dir=templates_dir)
    return render_png(html_doc, output_png)


def build_snap_caption(
    analysis: dict[str, Any],
    brand: dict[str, Any] | None = None,
    *,
    max_chars: int = SNAP_CAPTION_MAX_CHARS,
) -> str:
    """Build concise, Telegram-safe photo caption (<= 900 chars) with optional admin fallback notice."""
    brand_name = str((brand or {}).get("brand_name") or "AKIRA PARTNERS").strip()
    source_name = str(analysis.get("source_name") or "Web").strip()
    source_url = str(analysis.get("source_url") or "").strip()
    title = clean_text(str(analysis.get("title") or ""))
    notice = analysis.get("fallback_notice") if analysis.get("analysis_mode") != "gemini" else None

    header = f"{brand_name} | PHÂN TÍCH TIN TỨC"
    tail_lines = [f"Nguồn: {source_name}"]
    if source_url:
        tail_lines.append(source_url)
    if notice:
        tail_lines.append(str(notice))
    tail = "\n".join(tail_lines)

    fixed_len = len(header) + 1 + len(tail) + 1
    avail_title = max_chars - fixed_len
    if avail_title < 20:
        full = f"{header}\n{title}\n{tail}"
        return full[: max(1, max_chars - 3)].rstrip() + "..." if len(full) > max_chars else full

    if len(title) > avail_title:
        title = title[: avail_title - 3].rstrip() + "..."
    res = f"{header}\n{title}\n{tail}"
    if len(res) > max_chars:
        res = res[: max(1, max_chars - 3)].rstrip() + "..."
    return res


def format_url_analysis_message(analysis: dict[str, Any], brand: dict[str, Any] | None = None) -> str:
    brand_name = str((brand or {}).get("brand_name") or "AKIRA PARTNERS").strip()
    pub_str = "Chưa rõ thời gian đăng"
    if analysis.get("published_at"):
        dt = parse_published_at(analysis["published_at"])
        if dt:
            pub_str = dt.strftime("%d/%m/%Y %H:%M")

    structured = analysis.get("structured_analysis") or {}
    lines = [
        f"{brand_name} | PHÂN TÍCH NHANH TIN TỪ LINK",
        f"• Tiêu đề: {analysis['title']}",
        f"• Nguồn: {analysis['source_name']} ({pub_str}) | Nhóm: {analysis['category']}",
    ]

    if analysis.get("tickers"):
        lines.append(f"• Mã liên quan: {', '.join(analysis['tickers'])}")

    key_points = structured.get("key_points") or analysis.get("key_facts") or []
    if key_points:
        lines.append("• Điểm chính & số liệu gốc:")
        for pt in key_points[:3]:
            lines.append(f"  - {pt}")
    elif analysis.get("lead"):
        lines.append(f"• Tóm lược gốc: {analysis['lead'][:240]}")

    lines.append(f"• Nhận định nhanh: {analysis['stance']}")
    for imp in (structured.get("market_impact") or [])[:3]:
        lines.append(f"  - {imp}")

    watch_next = structured.get("watch_next") or []
    if watch_next:
        lines.append("• Cần theo dõi tiếp:")
        for wt in watch_next[:2]:
            lines.append(f"  - {wt}")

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
    parser.add_argument("--card", default=None, help="Optional PNG path to render AKIRA PARTNERS snap analysis card")
    parser.add_argument("--no-llm", action="store_true", help="Skip Gemini API even if GEMINI_API_KEY is configured")
    parser.add_argument("--save-json", action="store_true", help="Save full analysis JSON to output/url_notes/")
    parser.add_argument("--send-telegram", action="store_true", help="Send analysis (or rendered snap card) to Telegram")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    brand = json.loads(BRAND_PATH.read_text(encoding="utf-8")) if BRAND_PATH.exists() else {}
    card_path = Path(args.card) if args.card else None

    article = fetch_article(args.url)
    analysis = analyze_article(article, use_llm=not args.no_llm)
    msg = format_url_analysis_message(analysis, brand)
    print(msg)
    if analysis.get("analysis_mode") != "gemini" and analysis.get("fallback_notice"):
        print(analysis["fallback_notice"])

    if card_path is not None:
        render_snap_card_png(analysis, brand, card_path)
        print(f"[card] Rendered {card_path}")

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
        if card_path and card_path.exists():
            send_report_telegram(card_path, build_snap_caption(analysis, brand))
        else:
            send_text_telegram(msg)
        print("[telegram] Sent URL analysis successfully.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
