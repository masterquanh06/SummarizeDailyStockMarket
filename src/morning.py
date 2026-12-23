from __future__ import annotations

import argparse
import csv
import email.utils
import gzip
import html
import json
import math
import re
import shutil
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
import zlib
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
CUSTOM_NEWS_PATH = PROJECT_ROOT / "data" / "custom_news.json"
DOCS_DIR = PROJECT_ROOT / "docs"
OUTPUT_DIR = PROJECT_ROOT / "output"

VN_TZ = timezone(timedelta(hours=7))
DEFAULT_BACKOFF = (2.0, 5.0, 10.0)
MIN_TOTAL_ITEMS = 5
MAX_INTL_ITEMS = 6
MAX_MACRO_ITEMS = 6
MAX_CORP_ITEMS = 15
CORP_MIN_SCORE = 2
CORP_FALLBACK_MAX = 10

VNDIRECT_LISTED_STOCKS_URL = "https://api-finfo.vndirect.com.vn/v4/stocks"
KNOWN_DELISTED_TICKERS = frozenset(
    {
        "FLC", "ROS", "HAI", "AMD", "GAB", "KLF", "IBC", "BII", "HVG", "SGO",
        "KSA", "KSH", "KSS", "PTK", "MTM", "KTB", "BGM", "RDP", "DAG", "SJC",
    }
)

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
        "SJC", "DOC", "COM", "GOV", "ORG", "EDU", "BIZ",
        "THE", "AND", "FOR", "ALL", "NOW", "YES", "TWO", "SIX", "TEN", "DAY",
        "BOX", "CAR", "CAT", "DOG", "MAN", "MEN", "RUN", "SET", "FIT", "FUN",
        "HIT", "KEY", "LOW", "MID", "OLD", "OUT", "OWN", "RAW", "RED", "WIN",
        "VNA", "VNE", "TTX", "AFP", "BBC", "CNN", "UBS", "DBS", "ANZ", "JPM", "POS", "ART",
    }
)

STRICT_NON_STOCK_PREFIX_RE = re.compile(
    r"(?:^|[\s,;:\-\(\"'«“])(?:hiệp định|nghị định|thông tư|quyết định|dự án|luật|chỉ thị|đề án|chương trình)\s*$",
    re.IGNORECASE,
)
CORP_GROUP_PREFIX_RE = re.compile(
    r"(?:^|[\s,;:\-\(\"'«“])tập đoàn\s*$",
    re.IGNORECASE,
)
STOCK_CONTEXT_KEYWORDS = (
    "cổ phiếu", "cổ đông", "cổ tức", "chào bán", "phát hành", "lợi nhuận",
    "doanh thu", "báo lãi", "báo lỗ", "lãi ròng", "lỗ ròng", "tăng vốn",
    "niêm yết", "hđqt", "đhđcđ", "giao dịch nội bộ", "thâu tóm", "sở hữu",
)

# Brand-name aliases locked before tags/3-letter regex to prevent collisions (e.g. "Chứng khoán VPS" -> VCK, not VPS).
COMPANY_ALIAS_TO_TICKER: dict[str, str] = {
    "chứng khoán vps": "VCK",
    "ctck vps": "VCK",
    "ck vps": "VCK",
    "vps securities": "VCK",
    "vipesco": "VPS",
    "thuốc sát trùng việt nam": "VPS",
    "chứng khoán kỹ thương": "TCX",
    "ctck kỹ thương": "TCX",
    "tcbs": "TCX",
    "chứng khoán vpbank": "VPX",
    "ctck vpbank": "VPX",
    "vpbanks": "VPX",
    "chứng khoán lpbank": "LPS",
    "ctck lpbank": "LPS",
    "lpbs": "LPS",
    "vietcombank": "VCB",
    "vinhomes": "VHM",
    "vietjet": "VJC",
    "viglacera": "VGC",
    "gemadept": "GMD",
    "hdbank": "HDB",
    "vietinbank": "CTG",
    "techcombank": "TCB",
    "hagl agrico": "HNG",
    "hagl": "HAG",
    "hoàng anh gia lai": "HAG",
    "vinamilk": "VNM",
    "dic corp": "DIG",
}
BROKER_ALIAS_TICKERS = frozenset({"VCK", "TCX", "VPX", "LPS"})
_COMPANY_ALIAS_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = tuple(
    (alias, ticker, re.compile(rf"(?<!\w){re.escape(alias)}(?!\w)"))
    for alias, ticker in COMPANY_ALIAS_TO_TICKER.items()
)
_ALIAS_ORG_PREFIX = r"(?:công\s+ty\s+(?:cổ\s+phần\s+|cp\s+)?|ctcp\s+|(?:ct)?ck\s+)?"
ALIAS_TRAILING_CITATION_RE = re.compile(rf"[-–—|]\s*{_ALIAS_ORG_PREFIX}$")
ALIAS_PAREN_CITATION_RE = re.compile(rf"\(\s*{_ALIAS_ORG_PREFIX}$")
ALIAS_TRAILING_TICKER_RE = re.compile(r"^\s*\([a-z]{3}\)")
ALIAS_ATTRIBUTION_PREFIX_RE = re.compile(
    rf"(?:(?<!\w)theo(?:(?:\s+(?:báo cáo|đánh giá|nhận định|dự báo|ước tính|phân tích|nghiên cứu|chiến lược)){{1,2}}(?:\s+(?:của|từ))?)?|"
    rf"(?<!\w)nguồn\s*:|(?:^|[-–—|(,]\s*)nguồn)\s+{_ALIAS_ORG_PREFIX}$"
)
ALIAS_BROKER_RECO_AFTER_RE = re.compile(
    r"^(?:\s*[-–—:]\s*|\s+)(?:(?:nâng|hạ|giữ)\s+)?khuyến\s+nghị(?!\w)"
)

NOISE_PATTERNS = (
    "giả danh", "lừa đảo", "đường dây", "tử vong", "án mạng", "truy tố", "bắt giữ",
    "động đất", "hiện tượng lạ", "bầu trời", "hoa hậu", "ca sĩ", "diễn viên", "showbiz",
    "bóng đá", "cầu thủ", "huấn luyện viên", "world cup", "ngoại hạng anh",
    "là gì?", "cách tính", "hướng dẫn mở tài khoản", "tử vi", "phong thủy",
    "khám phá", "ẩm thực", "du lịch bụi", "tai nạn giao thông", "trúng số",
    "nhận được bao nhiêu tiền lãi", "gửi dưới ", "giá vàng nhẫn trơn", "tên lửa",
    "căn cứ xác định thuế gtgt", "giá vàng hôm nay", "phòng chờ sân bay",
    "vinh danh", "thương hiệu sáng tạo", "thương hiệu mạnh", "thương hiệu quốc gia",
    "giải thưởng uy tín", "đổi mới nhận diện thương hiệu", "tin dùng việt nam",
    "giá vàng miếng, vàng nhẫn", "giá vàng 9999", "bao nhiêu 1 chỉ", "có nên mua vào?",
    "giải pháp tối ưu phí", "ưu đãi phí", "gói vay ưu đãi", "mở thẻ tín dụng",
    "dòng thẻ tín dụng", "ra mắt thẻ tín dụng",
    "hoàn tiền lên đến", "chương trình khuyến mãi", "bịa tin",
    "quà công nghệ", "quà tặng hấp dẫn", "trúng thưởng", "tri ân khách hàng",
    # Awards / PR
    "đạt giải", "giành giải", "giải nhất", "giải nhì", "giải ba",
    "cuộc thi", "lễ trao giải", "chuyển đổi số ngành",
    # Multi-part / generic commentary
    "(kỳ 1)", "(kỳ 2)", "(kỳ 3)", "(kỳ cuối)", "kỳ 1:", "kỳ 2:",
    "nhịp đập thị trường", "theo dấu dòng tiền", "top cổ phiếu đáng chú ý",
    "góc nhìn chuyên gia", "lạc quan về triển vọng",
    # Hidden-ticker clickbait (unanchored safe phrases)
    "cổ phiếu này", "doanh nghiệp này", "mã này",
)

MULTIPART_NOISE_RE = re.compile(
    r"(?:\(\s*kỳ\s+(?:\d+|cuối)\s*\)|(?<!\w)kỳ\s+(?:\d+|cuối)\s*:)",
    re.IGNORECASE,
)

# Anchored clickbait ("một ...") blocks head-of-title unconditionally, or mid-title only when no explicit ticker is present.
CLICKBAIT_HEAD_RE = re.compile(
    r"^\s*[\"'«“‘]?một\s+[\"'«“‘]?(?:cổ phiếu|doanh nghiệp|ngân hàng|đại gia)(?!\w)",
    re.IGNORECASE,
)
CLICKBAIT_ANY_RE = re.compile(
    r"(?<!\w)một\s+[\"'«“‘]?(?:cổ phiếu|doanh nghiệp|ngân hàng|đại gia)(?!\w)",
    re.IGNORECASE,
)

FOREIGN_CONTEXT_KEYWORDS = (
    "thế giới", "toàn cầu", "châu âu", "châu á", "eurozone", "khu vực đồng euro",
    "chứng khoán mỹ", "kinh tế mỹ", "nước mỹ", "lạm phát mỹ", "lãi suất mỹ",
    "trái phiếu mỹ", "chính phủ mỹ", "tổng thống mỹ", "thuế quan mỹ",
    "chính phủ đức", "trái phiếu đức", "kinh tế đức", "nước đức",
    "nhật bản", "trung quốc", "hàn quốc", "đài loan", "ấn độ", "nước nga", "kinh tế nga",
    "ukraine", "trung đông", "fed", "fomc", "ecb", "boj", "pboc", "imf", "world bank",
    "opec", "phố wall", "wall street", "dow jones", "s&p 500", "nasdaq", "nikkei",
    "hang seng", "kospi", "trump", "powell", "hormuz", "biển đỏ", "dxy", "usd index",
    "brent", "wti", "dầu thô", "vàng thế giới",
)

# Guard ambiguous Vietnamese phrases ending in "mỹ"/"đức" against cosmetics, local places, and personal names.
FOREIGN_CONTEXT_PATTERNS = (
    re.compile(r"(?<!\w)(?:tại mỹ|thị trường mỹ)(?!\w)(?!\s+(?:phẩm|thuật|đình|tho|phước|đức|xuyên|hào|lộc|linh|nhân|nghệ)(?!\w))"),
    re.compile(r"(?<!\w)tại đức(?!\w)(?!\s+(?:hòa|hoà|giang|long|trọng|phổ|cơ|linh|thọ|huệ|hạnh)(?!\w))"),
    re.compile(r"(?:^|[:\-–—,]\s*)đức\s+(?:phát hành|tăng|giảm|công bố|dự báo|đẩy mạnh|hạ|nâng)(?!\w)"),
)

DOMESTIC_VN_KEYWORDS = (
    "việt nam", "doanh nghiệp việt", "kinh tế việt", "thị trường việt", "nhà đầu tư việt",
    "trong nước", "nội địa", "nhnn", "ngân hàng nhà nước", "sjc",
    "vn-index", "vnindex", "hose", "hnx", "upcom", "tp.hcm", "tp hcm", "tp. hcm", "hà nội",
    "đà nẵng", "hải phòng", "bình dương", "đồng nai", "bộ tài chính", "bộ công thương",
    "thủ tướng", "quốc hội", "cục hải quan", "ubcknn", "ủy ban chứng khoán", "vamc",
    "nâng hạng", "khối ngoại", "tự doanh", "liên ngân hàng",
)

CORP_MATERIAL_KEYWORDS = (
    "trái phiếu", "phát hành", "tăng vốn", "chào bán", "huy động", "ipo",
    "kết quả kinh doanh", "kqkd", "lợi nhuận", "doanh thu", "báo lãi", "báo lỗ",
    "lãi lớn", "lãi ròng", "lỗ ròng", "ước lãi", "ước lỗ", "kế hoạch",
    "cổ tức",
    "giao dịch lãnh đạo", "giao dịch nội bộ", "đăng ký mua", "đăng ký bán",
    "đã mua", "đã bán", "vừa mua", "vừa bán", "mua vào", "bán ra",
    "quyền mua", "cổ đông lớn", "tăng sở hữu", "thoái vốn",
    "m&a", "thâu tóm", "sáp nhập", "trúng thầu", "dự án", "khởi công",
    "góp vốn", "lập ngân hàng", "hợp đồng",
    "giảm sàn", "tăng trần", "khởi tố", "phá sản", "hủy niêm yết", "xử phạt",
)
CORP_ROUTINE_HR_KEYWORDS = ("bổ nhiệm", "miễn nhiệm", "từ nhiệm", "thay đổi nhân sự")
# Do not place \b after '%' because '%' is non-word and would fail on "15%" / "18,5%".
CORP_NUMBER_RE = re.compile(
    r"(?<![A-Za-zÀ-ỹ])\d(?:[\d.,]*\d)?\s*(?:%|(?:(?:ngàn|nghìn)\s+)?t[ỷỉ](?!\w)|triệu(?!\w)|usd(?!\w))",
    re.IGNORECASE,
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

MACRO_BLOCKLIST_KEYWORDS = (
    "vn-index", "vnindex", "vn index", "nhịp đập", "khối ngoại", "tự doanh",
    "bluechips", "bluechip", "large cap", "large-cap", "quỹ veil", "veil",
    "cổ phiếu", "thanh khoản thị trường", "thẻ tín dụng",
)
MARKET_WRAP_BLOCKLIST = ("vn-index", "vnindex", "vn index", "nhịp đập")

MACRO_KEYWORDS = (
    "tỷ giá", "usd/vnd",
    "lãi suất", "nhnn", "ngân hàng nhà nước", "omo", "tín dụng",
    "liên ngân hàng", "thanh khoản ngân hàng",
    "trái phiếu chính phủ",
    "xuất khẩu", "nhập khẩu", "xuất nhập khẩu", "cán cân thương mại", "xuất siêu", "nhập siêu",
    "cpi", "lạm phát", "gdp", "fdi", "pmi", "đầu tư công",
    "chính sách thuế", "thu ngân sách", "bộ tài chính", "hải quan", "ngân sách",
    "chính phủ", "quốc hội", "nghị quyết", "thủ tướng", "kinh tế việt nam",
    "vàng sjc", "vàng miếng", "giá vàng", "xăng dầu", "giá xăng",
    "giá điện", "giá gạo", "thịt heo", "giá heo",
)

# Unambiguous macro pillars that qualify single-hit articles from mixed feeds (hint="auto", e.g. FireAnt).
AUTO_MACRO_STRONG_KEYWORDS = (
    "tỷ giá", "usd/vnd", "nhnn", "ngân hàng nhà nước", "omo",
    "liên ngân hàng", "thanh khoản ngân hàng", "trái phiếu chính phủ",
    "xuất nhập khẩu", "cán cân thương mại", "xuất siêu", "nhập siêu",
    "cpi", "lạm phát", "gdp", "fdi", "pmi", "đầu tư công",
    "chính sách thuế", "thu ngân sách", "ngân sách nhà nước",
)

TABLOID_PREFIX_RE = re.compile(
    r"^(?:nóng|cận cảnh|góc nhìn|điểm nóng|đáng chú ý)\s*:\s*",
    re.IGNORECASE,
)
# No \b after '%' so "15%" / "18,5%" match cleanly alongside Vietnamese units.
MACRO_INTL_NUMBER_RE = re.compile(
    r"(?<![A-Za-zÀ-ỹ])\d(?:[\d.,]*\d)?\s*(?:%|(?:(?:ngàn|nghìn)\s+)?t[ỷỉ](?!\w)|triệu(?!\w)|usd(?!\w)|đồng(?!\w)|điểm(?!\w)|tấn(?!\w)|kg(?!\w))",
    re.IGNORECASE,
)
MACRO_RATE_KEYWORDS = ("lãi suất", "tỷ giá")
MACRO_SPEECH_PATTERNS = (
    "thủ tướng:",
    "tăng tốc tự chủ",
    "lấy đời sống",
    "thước đo chất lượng",
    "phép thử",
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
    return unicodedata.normalize("NFC", " ".join(html.unescape(raw).split()))


def strip_tabloid_prefix(title: str) -> str:
    norm = unicodedata.normalize("NFC", title)
    stripped = TABLOID_PREFIX_RE.sub("", norm).strip()
    return stripped or norm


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


def fetch_listed_tickers(
    client: httpx.Client,
    *,
    timeout: float = 6.0,
    min_count: int = 300,
) -> set[str] | None:
    """Fetch currently listed VN stock codes into RAM only (never writes to disk)."""
    try:
        resp = client.get(
            VNDIRECT_LISTED_STOCKS_URL,
            params={"q": "type:STOCK~status:listed", "size": 3000},
            headers={"Accept": "application/json"},
            timeout=timeout,
        )
        resp.raise_for_status()
        payload = resp.json()
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return None
        tickers: set[str] = set()
        for row in rows:
            c = str((row or {}).get("code") or "").strip().upper()
            if len(c) == 3 and c.isalpha():
                tickers.add(c)
        if len(tickers) >= min_count:
            return tickers - KNOWN_DELISTED_TICKERS
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        print(f"[warn] Live listed tickers fetch failed (using offline fallback): {exc}", file=sys.stderr)
    return None


def load_valid_tickers(
    cache_dir: Path = CACHE_DIR,
    *,
    client: httpx.Client | None = None,
) -> set[str]:
    if client is not None:
        live = fetch_listed_tickers(client)
        if live:
            return live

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
    return tickers - KNOWN_DELISTED_TICKERS


def load_large_cap_tickers(cache_dir: Path = CACHE_DIR, top_n: int = 40) -> set[str]:
    """Return top-N liquid tickers by average session nm_value from the latest cached prices file."""
    if top_n <= 0:
        return set()
    prices_dir = cache_dir / "prices"
    if not prices_dir.is_dir():
        return set()
    month_files = sorted(prices_dir.glob("*.csv.gz"), reverse=True)
    if not month_files:
        return set()

    totals: dict[str, float] = {}
    counts: dict[str, int] = {}
    try:
        with gzip.open(month_files[0], "rt", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                code = str(row.get("code") or "").strip().upper()
                if len(code) != 3 or not code.isalpha() or code in KNOWN_DELISTED_TICKERS:
                    continue
                try:
                    val = float(row.get("nm_value") or "")
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(val) or val < 0:
                    continue
                totals[code] = totals.get(code, 0.0) + val
                counts[code] = counts.get(code, 0) + 1
    except (OSError, EOFError, zlib.error, csv.Error, UnicodeDecodeError):
        return set()

    ranked = sorted(
        (c for c in totals if totals[c] > 0),
        key=lambda c: (totals[c] / counts[c], c),
        reverse=True,
    )
    return set(ranked[:top_n])


def _citation_alias_end(low: str, start: int, end: int, alias_ticker: str) -> int | None:
    """Return end index of a source-citation/broker-attribution alias span (including trailing '(XXX)'), else None."""
    before = low[:start]
    after = low[end:]
    trailing_tk = ALIAS_TRAILING_TICKER_RE.match(after)
    ext_end = end + trailing_tk.end() if trailing_tk else end
    after_ext = low[ext_end:]

    if ALIAS_TRAILING_CITATION_RE.search(before) and not after_ext.strip(" .)\"'»”"):
        return ext_end
    if alias_ticker in BROKER_ALIAS_TICKERS and ALIAS_PAREN_CITATION_RE.search(before):
        stripped = after_ext.lstrip()
        if stripped.startswith(")") and not stripped[1:].strip(" .\"'»”"):
            return ext_end
    if ALIAS_ATTRIBUTION_PREFIX_RE.search(before):
        return ext_end
    if alias_ticker in BROKER_ALIAS_TICKERS and ALIAS_BROKER_RECO_AFTER_RE.match(after_ext):
        return ext_end
    return None


def _overlaps_any(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    return any(start < s_end and end > s_start for s_start, s_end in spans)


def _is_non_stock_mention(title: str, start: int, end: int) -> bool:
    # Strip trailing quotes (not '(') so 'Hiệp định "ART"' is blocked while 'Tập đoàn (CEO)' remains explicit syntax.
    before = title[:start].rstrip(" \t\"'«“‘")
    if STRICT_NON_STOCK_PREFIX_RE.search(before):
        return True
    if CORP_GROUP_PREFIX_RE.search(before):
        low = title.lower()
        return not any(kw in low for kw in STOCK_CONTEXT_KEYWORDS)
    return False


def extract_ticker(
    title: str,
    tagged_symbols: list[str] | None,
    valid_tickers: set[str],
) -> str | None:
    title = unicodedata.normalize("NFC", title)
    clean_tags = [
        str(sym).strip().upper()
        for sym in (tagged_symbols or [])
        if len(str(sym).strip()) == 3
        and str(sym).strip().isalpha()
        and str(sym).strip().upper() in valid_tickers
        and str(sym).strip().upper() not in HARD_NON_TICKERS
    ]
    low = title.lower()

    # 1. Explicit prefix: "MBB: ...", "MBB:...", or "SMC - ..."
    m = re.match(r"^([A-Z]{3})\s*(?::\s*|[–—-]\s+)", title)
    if m:
        c = m.group(1)
        if c in valid_tickers and c not in HARD_NON_TICKERS:
            if c not in CONTEXT_ONLY_TICKERS or c in clean_tags or any(kw in low for kw in STOCK_CONTEXT_KEYWORDS):
                return c

    # 2. Company brand aliases (evaluated before tags & 3-letter regex; masks overlapping tokens like "VPS" in "Chứng khoán VPS").
    raw_aliases: list[tuple[int, int, int, str]] = []
    for alias, alias_ticker, pat in _COMPANY_ALIAS_PATTERNS:
        for match in pat.finditer(low):
            raw_aliases.append((match.start(), -len(alias), match.end(), alias_ticker))
    raw_aliases.sort()

    blocked_spans: list[tuple[int, int]] = []
    citation_rejected_tags: set[str] = set()
    # (pos, tier_tiebreak, neg_span_len, ticker, is_alias)
    title_candidates: list[tuple[int, int, int, str, bool]] = []
    for start, neg_len, end, alias_ticker in raw_aliases:
        if _overlaps_any(start, end, blocked_spans):
            continue
        cit_end = _citation_alias_end(low, start, end, alias_ticker)
        if cit_end is not None:
            blocked_spans.append((start, cit_end))
            citation_rejected_tags.add(alias_ticker)
            continue
        blocked_spans.append((start, end))
        title_candidates.append((start, 0, neg_len, alias_ticker, True))

    # 3. Publisher tags that explicitly appear in the title (earliest non-blocked mention wins; CONTEXT_ONLY_TICKERS defer to aliases/explicit syntax).
    rejected_tags: set[str] = set()
    context_tag_candidates: list[tuple[int, str]] = []
    if clean_tags:
        for c in clean_tags:
            matches = list(re.finditer(rf"(?<![A-Za-z0-9À-ỹ.\-]){re.escape(c)}(?![A-Za-z0-9À-ỹ\-])", title))
            if not matches:
                # Reject case-insensitive or hyphenated/dotted non-stock mentions (e.g. "Hiệp định ART-2026", "VNPAY-POS", "TP.HCM")
                loose_matches = list(re.finditer(rf"(?<![A-Za-z0-9À-ỹ]){re.escape(c)}(?![A-Za-z0-9À-ỹ])", title, flags=re.IGNORECASE))
                if loose_matches and all(
                    _overlaps_any(hit.start(), hit.end(), blocked_spans)
                    or _is_non_stock_mention(title, hit.start(), hit.end())
                    or (c == "HCM" and re.search(r"TP\.?\s*$", title[: hit.start()].rstrip(), flags=re.IGNORECASE))
                    or (hit.start() > 0 and title[hit.start() - 1] == "-")
                    or (hit.end() < len(title) and title[hit.end()] == "-")
                    for hit in loose_matches
                ):
                    rejected_tags.add(c)
                continue
            valid_hits = []
            for hit in matches:
                if _overlaps_any(hit.start(), hit.end(), blocked_spans):
                    continue
                before = title[: hit.start()].rstrip()
                if before and before[-1].isdigit():
                    continue
                if c == "HCM" and re.search(r"TP\.?\s*$", before, flags=re.IGNORECASE):
                    continue
                if _is_non_stock_mention(title, hit.start(), hit.end()):
                    continue
                valid_hits.append(hit.start())
            if valid_hits:
                if c in CONTEXT_ONLY_TICKERS:
                    context_tag_candidates.append((valid_hits[0], c))
                else:
                    title_candidates.append((valid_hits[0], 1, -len(c), c, False))
            else:
                rejected_tags.add(c)

    # 4. Parenthesized or exchange-qualified: "(VND)", "HOSE: HPG", "HNX: CEO"
    for pat in (r"\(([A-Z]{3})\)", r"(?:HOSE|HSX|HNX|UPCoM|UPCOM)\s*:\s*([A-Z]{3})\b"):
        for match in re.finditer(pat, title):
            if _overlaps_any(match.start(), match.end(), blocked_spans):
                continue
            c = match.group(1)
            if c in valid_tickers and c not in HARD_NON_TICKERS:
                title_candidates.append((match.start(), 2, -(match.end() - match.start()), c, False))

    # 5. Explicit stock phrase: "cổ phiếu SAM", "mã HPG", "CP VIC"
    for match in re.finditer(r"(?:cổ phiếu|mã|CP)\s+([A-Z]{3})\b", title, flags=re.IGNORECASE):
        if _overlaps_any(match.start(), match.end(), blocked_spans):
            continue
        c = match.group(1)
        if c.isupper() and c in valid_tickers and c not in HARD_NON_TICKERS:
            title_candidates.append((match.start(), 3, -(match.end() - match.start()), c, False))

    # 6. Bare 3-letter uppercase ticker in title (rejects dotted city names, hyphenated compounds, acronyms, and non-stock phrases).
    for match in re.finditer(r"(?<![A-Za-z0-9À-ỹ.\-])([A-Z]{3})(?![A-Za-z0-9À-ỹ\-])", title):
        if _overlaps_any(match.start(), match.end(), blocked_spans):
            continue
        c = match.group(1)
        if c in HARD_NON_TICKERS or c in CONTEXT_ONLY_TICKERS or c not in valid_tickers:
            continue
        before = title[: match.start()].rstrip()
        if before and before[-1].isdigit():
            continue
        if c == "HCM" and re.search(r"TP\.?\s*$", before, flags=re.IGNORECASE):
            continue
        if _is_non_stock_mention(title, match.start(), match.end()):
            continue
        title_candidates.append((match.start(), 4, -len(c), c, False))

    if title_candidates:
        title_candidates.sort()
        _, _, _, mapped, is_alias = title_candidates[0]
        if is_alias:
            return mapped if mapped in valid_tickers else None
        return mapped

    if context_tag_candidates:
        context_tag_candidates.sort(key=lambda pair: pair[0])
        return context_tag_candidates[0][1]

    # 7. Single-ticker publisher tag fallback when title doesn't repeat the code (skip multi-news digests & rejected tags).
    remaining_tags = [c for c in clean_tags if c not in rejected_tags and c not in citation_rejected_tags]
    if (
        len(clean_tags) == 1
        and len(remaining_tags) == 1
        and "24/7" not in low
        and not (remaining_tags[0] == "HCM" and re.search(r"\btp\.?\s*hcm\b", low))
    ):
        return remaining_tags[0]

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
    norm = unicodedata.normalize("NFC", title)
    low = norm.lower()
    return (
        any(p in low for p in NOISE_PATTERNS)
        or bool(MULTIPART_NOISE_RE.search(norm))
        or bool(CLICKBAIT_HEAD_RE.search(norm))
    )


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
    low = unicodedata.normalize("NFC", title).lower()
    return sum(1 for kw in keywords if re.search(rf"(?<!\w){re.escape(kw)}(?!\w)", low))


def _has_foreign_context(title: str) -> bool:
    norm = unicodedata.normalize("NFC", title)
    if _keyword_score(norm, FOREIGN_CONTEXT_KEYWORDS) > 0:
        return True
    low = norm.lower()
    return any(pat.search(low) for pat in FOREIGN_CONTEXT_PATTERNS)


def _topic_key(title: str) -> str | None:
    low = unicodedata.normalize("NFC", title).lower()
    if any(k in low for k in ("giá vàng", "vàng thế giới", "vàng sjc", "vàng miếng", "vàng nhẫn", "vàng giao ngay", "thị trường vàng", "kim loại quý")):
        return "gold"
    if any(k in low for k in ("giá dầu", "dầu thô", "dầu brent", "dầu wti", "giá xăng dầu", "giá xăng")):
        return "oil"
    if any(k in low for k in ("tỷ giá trung tâm", "tỷ giá usd", "tỷ giá hối đoái")):
        return "fx"
    return None


def _is_macro_speech(title: str) -> bool:
    low = unicodedata.normalize("NFC", title).lower()
    return any(p in low for p in MACRO_SPEECH_PATTERNS)


def _has_macro_intl_number(title: str) -> bool:
    return bool(MACRO_INTL_NUMBER_RE.search(unicodedata.normalize("NFC", title)))


def score_macro_intl_item(
    item: dict[str, Any],
    *,
    keyword_hits: int = 0,
) -> tuple[int, int, int, int, float]:
    title = unicodedata.normalize("NFC", str(item.get("title") or ""))
    data_score = 0
    # Gate number bonus on relevant financial/macro keywords so non-finance stories (e.g. military/gadgets) don't outrank markets.
    if keyword_hits > 0 and MACRO_INTL_NUMBER_RE.search(title):
        data_score += 3
    if _keyword_score(title, MACRO_RATE_KEYWORDS) > 0:
        data_score += 1
    if _is_macro_speech(title):
        data_score -= 2
    return (
        1 if item.get("pinned") else 0,
        data_score,
        keyword_hits,
        SOURCE_PRIORITY.get(str(item.get("source_name") or ""), 0),
        float(item.get("published_ts") or 0.0),
    )


def score_corporate_item(
    item: dict[str, Any],
    large_cap_tickers: set[str] | None = None,
) -> tuple[int, int, int, int, float]:
    title = unicodedata.normalize("NFC", str(item.get("title") or ""))
    ticker = str(item.get("ticker") or "").strip().upper()
    corp_score = 0
    if _keyword_score(title, CORP_MATERIAL_KEYWORDS) > 0:
        corp_score += 3
    if CORP_NUMBER_RE.search(title):
        corp_score += 2
    if ticker and large_cap_tickers and ticker in large_cap_tickers:
        corp_score += 1
    if _keyword_score(title, CORP_ROUTINE_HR_KEYWORDS) > 0:
        corp_score -= 3
    return (
        1 if item.get("pinned") else 0,
        corp_score,
        1 if item.get("tagged_symbols") else 0,
        SOURCE_PRIORITY.get(str(item.get("source_name") or ""), 0),
        float(item.get("published_ts") or 0.0),
    )


def _display_corp_body(ticker: str, title: str) -> str:
    # Keep 100% verbatim wording; strip only a duplicate leading "TICKER:" / "TICKER - " prefix because ticker is bolded at left.
    stripped = re.sub(rf"^{re.escape(ticker)}\s*(?::\s*|[–—-]\s+)", "", title)
    return stripped or title


def build_morning_brief(
    raw_items: list[dict[str, Any]],
    as_of: datetime,
    valid_tickers: set[str],
    large_cap_tickers: set[str] | None = None,
) -> dict[str, Any]:
    enriched: list[dict[str, Any]] = []
    for it in filter_recent_items(raw_items, as_of):
        title = strip_tabloid_prefix(it["title"])
        if _is_noise(title):
            continue
        if CLICKBAIT_ANY_RE.search(title) and extract_ticker(title, None, valid_tickers) is None:
            continue
        enriched.append({**it, "title": title, "ticker": extract_ticker(title, it.get("tagged_symbols"), valid_tickers)})
    deduped = deduplicate_items(enriched)

    intl_candidates: list[tuple[tuple[int, int, int, int, float], dict[str, Any]]] = []
    macro_candidates: list[tuple[tuple[int, int, int, int, float], dict[str, Any]]] = []
    corp_candidates: list[tuple[tuple[int, int, int, int, float], dict[str, Any]]] = []

    for item in deduped:
        title = item["title"]
        hint = item.get("category_hint", "auto")
        ticker = item.get("ticker")
        intl_hits = _keyword_score(title, INTL_KEYWORDS)
        macro_hits = _keyword_score(title, MACRO_KEYWORDS)
        auto_macro_hits = _keyword_score(title, AUTO_MACRO_STRONG_KEYWORDS)
        is_macro_blocked = _keyword_score(title, MACRO_BLOCKLIST_KEYWORDS) > 0
        is_market_wrap = _keyword_score(title, MARKET_WRAP_BLOCKLIST) > 0
        is_corp_material = _keyword_score(title, CORP_MATERIAL_KEYWORDS) > 0
        has_foreign_ctx = _has_foreign_context(title)
        has_domestic_ctx = _keyword_score(title, DOMESTIC_VN_KEYWORDS) > 0
        is_foreign_only = has_foreign_ctx and not has_domestic_ctx
        pin_rank = 1 if item.get("pinned") else 0

        # Corporate items must have a verified 3-letter VN stock ticker (never hijack intl feeds or index wraps).
        explicit_corp_syntax = bool(re.match(r"^[A-Z]{3}\s*(?::\s*|[–—-]\s+)", title) or re.search(r"\([A-Z]{3}\)", title))
        if ticker and hint != "intl" and (
            hint == "corp"
            or item.get("tagged_symbols")
            or explicit_corp_syntax
            or (is_corp_material and not is_foreign_only and not is_market_wrap)
            or ((hint != "macro" or macro_hits == 0) and intl_hits == 0 and not is_foreign_only)
        ):
            corp_candidates.append((score_corporate_item(item, large_cap_tickers), item))
            continue

        # Articles from intl feeds or pure foreign-context stories never leak into domestic macro.
        if hint == "intl":
            if intl_hits >= 1 or has_foreign_ctx or pin_rank or (macro_hits == 0 and item["source_name"] == "Vietstock"):
                intl_candidates.append((score_macro_intl_item(item, keyword_hits=intl_hits), item))
        elif is_foreign_only:
            intl_candidates.append((score_macro_intl_item(item, keyword_hits=intl_hits), item))
        elif hint == "auto" and intl_hits >= 2 and macro_hits == 0:
            intl_candidates.append((score_macro_intl_item(item, keyword_hits=intl_hits), item))
        elif pin_rank:
            macro_candidates.append((score_macro_intl_item(item, keyword_hits=macro_hits), item))
        elif not is_macro_blocked and hint == "macro" and macro_hits >= 1:
            macro_candidates.append((score_macro_intl_item(item, keyword_hits=macro_hits), item))
        elif not is_macro_blocked and hint == "auto" and auto_macro_hits >= 1 and intl_hits == 0 and not has_foreign_ctx:
            macro_candidates.append((score_macro_intl_item(item, keyword_hits=max(macro_hits, auto_macro_hits)), item))
        elif not is_macro_blocked and macro_hits >= 2 and intl_hits == 0:
            macro_candidates.append((score_macro_intl_item(item, keyword_hits=macro_hits), item))

    intl_candidates.sort(key=lambda pair: pair[0], reverse=True)
    macro_candidates.sort(key=lambda pair: pair[0], reverse=True)
    corp_candidates.sort(key=lambda pair: pair[0], reverse=True)

    used_urls: set[str] = set()

    def _pick(
        cands: list[tuple[Any, dict[str, Any]]],
        limit: int,
        *,
        max_speech: int | None = None,
        require_number_after: int = 5,
    ) -> list[dict[str, Any]]:
        picked: list[dict[str, Any]] = []
        used_topics: set[str] = set()
        speech_count = 0
        for score, it in cands:
            if it["source_url"] in used_urls:
                continue
            is_pinned = bool(it.get("pinned"))
            if (
                not is_pinned
                and len(picked) >= require_number_after
                and (score[2] <= 0 or not _has_macro_intl_number(it["title"]))
            ):
                continue
            is_speech = max_speech is not None and _is_macro_speech(it["title"])
            if is_speech and not is_pinned and speech_count >= max_speech:
                continue
            topic = _topic_key(it["title"])
            if topic and topic in used_topics and not is_pinned:
                continue
            used_urls.add(it["source_url"])
            if topic:
                used_topics.add(topic)
            if is_speech:
                speech_count += 1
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

    intl_items = _pick(intl_candidates, MAX_INTL_ITEMS, require_number_after=5)
    macro_items = _pick(macro_candidates, MAX_MACRO_ITEMS, max_speech=1, require_number_after=5)

    # Strictly max 1 item per ticker. Accept qualified items (pinned or corp_score >= 2) up to MAX_CORP_ITEMS (15);
    # only if fewer than 10 qualified items exist, top up to 10 with non-negative items (never routine HR).
    corp_items: list[dict[str, Any]] = []
    seen_tickers: set[str] = set()
    fallback_cands: list[tuple[tuple[int, int, int, int, float], dict[str, Any]]] = []

    def _add_corp(it: dict[str, Any]) -> bool:
        if it["source_url"] in used_urls:
            return False
        tk = str(it["ticker"])
        if tk in seen_tickers:
            return False
        used_urls.add(it["source_url"])
        seen_tickers.add(tk)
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
        return True

    for score, it in corp_candidates:
        if len(corp_items) >= MAX_CORP_ITEMS:
            break
        if score[0] == 1 or score[1] >= CORP_MIN_SCORE:
            _add_corp(it)
        elif score[1] >= 0:
            fallback_cands.append((score, it))

    if len(corp_items) < CORP_FALLBACK_MAX:
        for _, it in fallback_cands:
            if len(corp_items) >= CORP_FALLBACK_MAX:
                break
            _add_corp(it)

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
    return template.render(brand=brand, brief=brief)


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


def load_custom_news(path: Path = CUSTOM_NEWS_PATH) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return []
    if not isinstance(rows, list):
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        title = clean_text(row.get("title"))
        url = clean_text(row.get("source_url"))
        pub_dt = parse_published_at(row.get("published_at"))
        if not title or not url or pub_dt is None:
            continue
        out.append(
            {
                "title": title,
                "source_name": clean_text(row.get("source_name")) or "Web",
                "source_url": url,
                "published_at": pub_dt.isoformat(),
                "published_ts": pub_dt.timestamp(),
                "category_hint": str(row.get("category_hint") or "auto"),
                "tagged_symbols": list(row.get("tagged_symbols") or []),
                "pinned": bool(row.get("pinned", True)),
            }
        )
    return out


def cmd_morning(
    *,
    dry_run: bool = False,
    force: bool = False,
    send_telegram: bool = False,
    as_of: datetime | None = None,
    brand_path: Path = BRAND_PATH,
    cache_dir: Path = CACHE_DIR,
    state_path: Path = STATE_PATH,
    custom_news_path: Path = CUSTOM_NEWS_PATH,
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

    with httpx.Client(headers=HTTP_HEADERS, timeout=15.0, follow_redirects=True) as client:
        valid_tickers = load_valid_tickers(cache_dir, client=client)
        if not valid_tickers:
            raise RuntimeError(f"No valid VN stock tickers found in {cache_dir}; run backfill first.")
        raw_items, feed_status = fetch_all_news(client)

    custom_items = load_custom_news(custom_news_path)
    if custom_items:
        raw_items = custom_items + raw_items
        feed_status.append({"source": "CustomURL", "url": str(custom_news_path), "status": "ok", "count": len(custom_items)})

    large_cap_tickers = load_large_cap_tickers(cache_dir)
    brief = build_morning_brief(raw_items, now_vn, valid_tickers, large_cap_tickers=large_cap_tickers)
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
