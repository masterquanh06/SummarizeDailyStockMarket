from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

import httpx
import pytest

import src.morning as morning
from src.morning import (
    VN_TZ,
    build_morning_brief,
    build_morning_caption,
    deduplicate_items,
    extract_ticker,
    filter_recent_items,
    lookback_hours_for,
    render_morning_html,
)


def _item(
    title: str,
    *,
    source: str = "Vietstock",
    url: str | None = None,
    published_at: str = "2026-12-19T07:00:00+07:00",
    hint: str = "auto",
    tags: list[str] | None = None,
) -> dict:
    return {
        "title": title,
        "source_name": source,
        "source_url": url or f"https://example.com/{abs(hash((source, title)))}",
        "published_at": published_at,
        "category_hint": hint,
        "tagged_symbols": tags or [],
    }


def test_time_window_24h_weekday_and_72h_monday():
    tue = datetime(2026, 12, 22, 7, 30, tzinfo=VN_TZ)  # Tuesday
    mon = datetime(2026, 12, 21, 7, 30, tzinfo=VN_TZ)  # Monday
    assert lookback_hours_for(tue) == 24
    assert lookback_hours_for(mon) == 72

    items = [
        _item("Tin mới 10 giờ trước", published_at="2026-12-20T21:30:00+07:00"),
        _item("Tin cuối tuần 55 giờ trước", published_at="2026-12-19T00:30:00+07:00"),
        _item("Tin quá cũ 80 giờ trước", published_at="2026-12-17T23:00:00+07:00"),
    ]
    mon_recent = filter_recent_items(items, mon)
    assert [x["title"] for x in mon_recent] == ["Tin mới 10 giờ trước", "Tin cuối tuần 55 giờ trước"]

    tue_items = [
        _item("Tin mới sáng thứ 3", published_at="2026-12-21T15:00:00+07:00"),
        _item("Tin 30 giờ trước", published_at="2026-12-21T01:00:00+07:00"),
    ]
    tue_recent = filter_recent_items(tue_items, tue)
    assert [x["title"] for x in tue_recent] == ["Tin mới sáng thứ 3"]


def test_deduplicate_similar_headlines_across_newspapers():
    items = [
        {
            **_item("Dow Jones tăng mạnh 600 điểm sau tín hiệu lãi suất từ Fed", source="CafeF", url="https://cafef.vn/1"),
            "published_ts": 100.0,
        },
        {
            **_item("Dow Jones tăng 600 điểm sau tín hiệu lãi suất từ Fed", source="Vietstock", url="https://vietstock.vn/1"),
            "published_ts": 90.0,
        },
        {
            **_item("Vàng thế giới giảm hai tuần liên tiếp", source="Vietstock", url="https://vietstock.vn/2"),
            "published_ts": 80.0,
        },
    ]
    deduped = deduplicate_items(items)
    assert len(deduped) == 2
    # Higher-priority Vietstock kept over near-duplicate CafeF headline
    assert deduped[0]["source_name"] == "Vietstock"
    assert "Dow Jones" in deduped[0]["title"]


def test_extract_ticker_accepts_valid_and_rejects_macro_acronyms():
    # Include real tricky UPCOM/HOSE codes (USD, VND, CEO, CPI, CCP, HCM, SCB) to prove false positives are blocked!
    valid = {"MBB", "HPG", "SAM", "VIC", "VND", "CEO", "USD", "CPI", "GAS", "CCP", "HCM", "SCB", "KLB", "DCL", "PDR"}

    # Must REJECT macro/currency/city/title acronyms even when present in valid ticker cache
    assert extract_ticker("Tỷ giá USD ngân hàng lập đỉnh mới", [], valid) is None
    assert extract_ticker("Fed phát tín hiệu giữ nguyên lãi suất trong quý tới", [], valid) is None
    assert extract_ticker("Quỹ ETF ngoại đảo chiều mua ròng 143 tỷ VND", [], valid) is None
    assert extract_ticker("ADB dự báo tăng trưởng GDP Việt Nam đạt 9%", [], valid) is None
    assert extract_ticker("Thương vụ IPO công nghệ lớn nhất năm", [], valid) is None
    assert extract_ticker("CPI tháng 12 tăng nhẹ theo giá năng lượng", [], valid) is None
    assert extract_ticker("CEO Apple nhận định về chuỗi cung ứng châu Á", [], valid) is None
    assert extract_ticker("Thị trường chứng khoán khi triển khai CCP năm 2027", [], valid) is None
    assert extract_ticker("Người mua nhà TP.HCM tìm căn hộ xa trung tâm", [], valid) is None
    assert extract_ticker("SCB lên tiếng về bảo trì hệ thống thẻ", [], valid) is None
    assert extract_ticker("Tài chính doanh nghiệp 24/7: PVTrans ước lãi 3.000 tỷ", ["PDR", "PVT"], valid) is None

    # Must ACCEPT genuine stock ticker mentions & explicit publisher tags (earliest headline mention wins)
    assert extract_ticker("MBB: Huy động 1,875 tỷ USD vốn quốc tế", [], valid) == "MBB"
    assert extract_ticker("Một hãng bảo hiểm chi 17 tỷ mua cổ phiếu SAM", [], valid) == "SAM"
    assert extract_ticker("Chứng khoán VNDirect (VND) công bố kế hoạch tăng vốn", [], valid) == "VND"
    assert extract_ticker("Tập đoàn CEO (CEO) công bố tiến độ dự án", [], valid) == "CEO"
    assert extract_ticker("HPG ghi nhận sản lượng thép xây dựng tăng 18%", [], valid) == "HPG"
    assert extract_ticker("Cổ phiếu KLB thăng hoa, DCL được giải cứu", ["DCL", "KLB"], valid) == "KLB"
    assert extract_ticker("Tin doanh nghiệp bất kỳ", ["VIC"], valid) == "VIC"
    assert extract_ticker("Tin ngoại hối bất kỳ", ["USD"], valid) is None


def test_caption_format_html_escape_and_no_css_comments():
    assert build_morning_caption("19/12/2026") == "CẬP NHẬT TRƯỚC GIỜ GIAO DỊCH 19/12/2026"
    assert "\n" not in build_morning_caption("19/12/2026")

    brand = json.loads(Path("config/brand.json").read_text(encoding="utf-8"))
    xss_brand = {**brand, "brand_name": 'AKIRA <script>"&\'test'}
    brief = {
        "date": "2026-12-19",
        "display_date": "19/12/2026",
        "weekday_vi": "Thứ Bảy",
        "international": [
            {"title": 'Fed & "ECB" <signal>\'s impact', "source_name": "Vietstock"},
        ],
        "macro": [
            {"title": "Tỷ giá trung tâm lập đỉnh mới", "source_name": "Vietstock"},
        ],
        "corporate": [
            {"ticker": "MBB", "title": "MBB: Huy động vốn <100>", "display_body": 'Huy động vốn <100> & "trái phiếu"', "source_name": "FireAnt"},
        ],
    }
    html_out = render_morning_html(brief, xss_brand)
    assert "<script>" not in html_out
    assert "&lt;script&gt;" in html_out
    assert "&#39;" in html_out
    assert "Fed &amp; &#34;ECB&#34; &lt;signal&gt;&#39;s impact" in html_out
    assert "/*" not in html_out
    assert "<!--" not in html_out
    style_block = re.search(r"<style>(.*?)</style>", html_out, re.S)
    assert style_block and "/*" not in style_block.group(1)


def test_minimum_items_guard_and_dry_run_state_ordering(tmp_path: Path, monkeypatch):
    as_of = datetime(2026, 12, 19, 7, 30, tzinfo=VN_TZ)
    valid = {"MBB", "HPG", "VIC", "FPT", "ACB"}

    # Fewer than 5 valid items must fail cleanly rather than rendering an empty PNG
    with pytest.raises(RuntimeError, match="Too few valid morning news items"):
        build_morning_brief(
            [_item("Fed họp lãi suất", hint="intl", published_at="2026-12-19T06:00:00+07:00")],
            as_of,
            valid,
        )

    sample_raw = [
        _item("Chứng khoán Mỹ tăng mạnh, Dow Jones tăng 600 điểm", hint="intl"),
        _item("Vàng thế giới giảm hai tuần liên tiếp", hint="intl"),
        _item("Tỷ giá trung tâm lập đỉnh mới trong tuần qua", hint="macro"),
        _item("Lãi suất huy động tại nhiều ngân hàng điều chỉnh tăng", hint="macro"),
        _item("MBB: Huy động 1,875 tỷ USD vốn quốc tế", hint="corp", tags=["MBB"], source="FireAnt"),
        _item("HPG công bố sản lượng thép tháng 12 tăng trưởng", hint="corp"),
    ]

    state_file = tmp_path / "state" / "last_morning_sent.json"
    docs_dir = tmp_path / "docs"
    out_dir = tmp_path / "output"
    brand_path = Path("config/brand.json")

    monkeypatch.setattr(morning, "load_valid_tickers", lambda _c: valid)
    monkeypatch.setattr(morning, "fetch_all_news", lambda _cl: (sample_raw, [{"source": "Vietstock", "status": "ok", "count": 6}]))

    def fake_render_png(_html: str, out_png: Path) -> Path:
        out_png.parent.mkdir(parents=True, exist_ok=True)
        out_png.write_bytes(b"\x89PNG\r\n\x1a\n")
        return out_png

    monkeypatch.setattr(morning, "render_png", fake_render_png)

    # 1. --dry-run must NOT write state or send Telegram
    sent: list[str] = []
    monkeypatch.setattr(morning, "send_report_telegram", lambda _p, cap: sent.append(cap))

    rc = morning.cmd_morning(
        dry_run=True,
        send_telegram=True,
        as_of=as_of,
        brand_path=brand_path,
        state_path=state_file,
        docs_dir=docs_dir,
        output_dir=out_dir,
    )
    assert rc == 0
    assert (docs_dir / "morning-latest.png").exists()
    assert not state_file.exists()
    assert sent == []

    # 2. Failed Telegram send must NOT persist state
    def fail_tg(*_a, **_kw):
        raise RuntimeError("telegram error")

    monkeypatch.setattr(morning, "send_report_telegram", fail_tg)
    with pytest.raises(RuntimeError, match="telegram error"):
        morning.cmd_morning(
            dry_run=False,
            send_telegram=True,
            as_of=as_of,
            brand_path=brand_path,
            state_path=state_file,
            docs_dir=docs_dir,
            output_dir=out_dir,
        )
    assert not state_file.exists()

    # 3. Successful --send-telegram sends exact 1-line caption and writes state; repeat run skips with exit 0
    monkeypatch.setattr(morning, "send_report_telegram", lambda _p, cap: sent.append(cap))
    rc_ok = morning.cmd_morning(
        dry_run=False,
        send_telegram=True,
        as_of=as_of,
        brand_path=brand_path,
        state_path=state_file,
        docs_dir=docs_dir,
        output_dir=out_dir,
    )
    assert rc_ok == 0
    assert sent == ["CẬP NHẬT TRƯỚC GIỜ GIAO DỊCH 19/12/2026"]
    assert morning.load_last_morning_date(state_file) == "2026-12-19"

    monkeypatch.setattr(morning, "fetch_all_news", lambda _cl: (_ for _ in ()).throw(AssertionError("should skip")))
    rc_skip = morning.cmd_morning(
        dry_run=False,
        send_telegram=True,
        as_of=as_of,
        brand_path=brand_path,
        state_path=state_file,
        docs_dir=docs_dir,
        output_dir=out_dir,
    )
    assert rc_skip == 0


def test_fetch_all_news_tolerates_failing_source(monkeypatch):
    rss_ok = """<?xml version="1.0" encoding="UTF-8"?>
    <rss><channel><item>
      <title>Dow Jones tăng 600 điểm</title>
      <link>https://vietstock.vn/ok</link>
      <pubDate>Sat, 19 Dec 2026 07:00:00 +0700</pubDate>
    </item></channel></rss>"""

    monkeypatch.setattr(
        morning,
        "RSS_FEEDS",
        (
            ("Vietstock", "intl", "https://mock.local/ok.rss"),
            ("CafeF", "intl", "https://mock.local/fail.rss"),
        ),
    )
    monkeypatch.setattr(morning, "FIREANT_URL", "https://mock.local/fireant-fail")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ok.rss":
            return httpx.Response(200, text=rss_ok)
        return httpx.Response(503, text="blocked")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        items, status = morning.fetch_all_news(client, max_retries=1, backoff=(0.0,))

    assert len(items) == 1
    assert items[0]["title"] == "Dow Jones tăng 600 điểm"
    assert [s["status"] for s in status] == ["ok", "error", "error"]
