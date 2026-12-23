from __future__ import annotations

import gzip
import json
import re
import unicodedata
from datetime import datetime
from pathlib import Path

import httpx
import pytest

import src.morning as morning
from src.morning import (
    CORP_NUMBER_RE,
    VN_TZ,
    build_morning_brief,
    build_morning_caption,
    deduplicate_items,
    extract_ticker,
    filter_recent_items,
    load_large_cap_tickers,
    lookback_hours_for,
    render_morning_html,
    score_corporate_item,
    score_macro_intl_item,
    strip_tabloid_prefix,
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

    monkeypatch.setattr(morning, "load_valid_tickers", lambda _c, **_kw: valid)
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


def test_extract_ticker_blocks_non_stock_phrases_and_delisted_codes(tmp_path: Path):
    valid = {"ART", "SAM", "HPG", "CEO", "VEC", "MBB", "HCM", "POS", "VND", "SJC", "OIL"}

    # Non-stock prefixes must be rejected both bare and with noisy FireAnt tags (including quoted, hyphenated, lowercase & step-6 fallback)
    assert extract_ticker("Hiệp định ART: Củng cố niềm tin vào tương lai", [], valid) is None
    assert extract_ticker("Hiệp định ART: Củng cố niềm tin vào tương lai", ["ART"], valid) is None
    assert extract_ticker('Hiệp định "ART": Củng cố niềm tin vào tương lai', ["ART"], valid) is None
    assert extract_ticker("Hiệp định ART-2026: Củng cố niềm tin vào tương lai", ["ART"], valid) is None
    assert extract_ticker("Hiệp định art: Củng cố niềm tin vào tương lai", ["ART"], valid) is None
    assert extract_ticker("Hiệp định ART về phát hành tín chỉ carbon", ["ART"], valid) is None
    assert extract_ticker("Dự án SAM khởi công hạ tầng mới", ["SAM"], valid) is None
    assert extract_ticker('Dự án "SAM" khởi công hạ tầng mới', ["SAM"], valid) is None
    assert extract_ticker("Nghị định VEC về quản lý hành chính", ["VEC"], valid) is None
    assert extract_ticker("Tập đoàn VEC ký hợp tác chiến lược", ["VEC"], valid) is None
    assert extract_ticker("Người mua nhà TP. HCM tìm căn hộ", [], valid) is None
    assert extract_ticker("Người mua nhà TP. HCM tìm căn hộ", ["HCM"], valid) is None
    assert extract_ticker("Giải pháp thanh toán VNPAY-POS tăng trưởng", ["POS"], valid) is None
    assert extract_ticker("SJC: Giá vàng miếng tăng mạnh hôm nay", [], valid) is None
    assert extract_ticker("OIL: Giá dầu thế giới tăng 3%", [], valid) is None

    # Legitimate stock contexts or explicit parenthesized/prefixed codes remain accepted
    assert extract_ticker("Tập đoàn HPG chia cổ tức tiền mặt 10%", [], valid) == "HPG"
    assert extract_ticker("Tập đoàn CEO (CEO) công bố tiến độ dự án", ["CEO"], valid) == "CEO"
    assert extract_ticker("VND:Tăng vốn điều lệ không khoảng trắng", [], valid) == "VND"

    # Offline loader excludes known delisted codes (e.g. FLC, ROS) and writes no cache files
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True)
    (cache_dir / "icb_mapping.json").write_text(
        json.dumps({"mapping": {"MBB": "Ngân hàng", "FLC": "Bất động sản", "ROS": "Xây dựng"}}),
        encoding="utf-8",
    )
    offline_tickers = morning.load_valid_tickers(cache_dir)
    assert "MBB" in offline_tickers
    assert "FLC" not in offline_tickers
    assert "ROS" not in offline_tickers
    assert sorted(p.name for p in cache_dir.iterdir()) == ["icb_mapping.json"]

    # Online RAM-only fetch: success uses live list, error falls back to offline, neither writes to cache_dir
    synthetic_rows = [{"code": f"{chr(65 + i // 676)}{chr(65 + (i // 26) % 26)}{chr(65 + i % 26)}"} for i in range(320)]
    synthetic_rows.append({"code": "FLC"})

    def ok_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": synthetic_rows})

    with httpx.Client(transport=httpx.MockTransport(ok_handler)) as client:
        online_tickers = morning.load_valid_tickers(cache_dir, client=client)
    assert "AAA" in online_tickers
    assert "FLC" not in online_tickers
    assert not (cache_dir / "listed_tickers.json").exists()

    def err_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="down")

    with httpx.Client(transport=httpx.MockTransport(err_handler)) as client:
        fallback_tickers = morning.load_valid_tickers(cache_dir, client=client)
    assert fallback_tickers == {"MBB"}
    assert not (cache_dir / "listed_tickers.json").exists()


def test_intl_macro_isolation_cosmetics_guard_topic_dedup_and_pr_filter():
    as_of = datetime(2026, 12, 21, 7, 30, tzinfo=VN_TZ)
    valid = {"PLX", "ACB", "SMC", "HPG", "MBB", "FPT", "NTC", "DVN", "SBM", "SAM", "IJC", "DCL", "VPS", "LPS"}

    raw = [
        _item("Chứng khoán Mỹ tăng mạnh, Dow Jones tăng 600 điểm", hint="intl", published_at="2026-12-20T08:00:00+07:00"),
        # Foreign bond headline must stay in international even if tagged macro or intl
        _item("Dự báo thế giới 2027: Đức phát hành lượng trái phiếu chính phủ kỷ lục", hint="intl", published_at="2026-12-20T19:00:00+07:00"),
        _item("Trái phiếu Đức tăng lợi suất mạnh trong phiên cuối tuần", hint="macro", published_at="2026-12-20T18:00:00+07:00"),
        # Two gold stories in intl -> max 1 gold item kept in section
        _item("Vàng thế giới giảm hai tuần liên tiếp", hint="intl", source="Vietstock", published_at="2026-12-20T10:00:00+07:00"),
        _item("Giá vàng thế giới đối mặt áp lực chốt lời cuối năm", hint="intl", source="CafeF", published_at="2026-12-20T09:00:00+07:00"),
        # Bilateral VN-Germany story stays in domestic macro
        _item("Xuất khẩu Việt Nam sang Đức tăng 31% trong năm 2026", hint="macro", published_at="2026-12-20T15:00:00+07:00"),
        # "mỹ phẩm" / "thị trường mỹ phẩm" / local places / personal names / "doanh nghiệp Việt" must NOT leak into international
        _item("Thị trường mỹ phẩm tăng trưởng 15% với chính sách thuế tiêu dùng mới", hint="macro", published_at="2026-12-20T14:00:00+07:00"),
        _item("Dự án khu công nghiệp tại Mỹ Phước thu hút vốn FDI", hint="macro", published_at="2026-12-20T13:50:00+07:00"),
        _item("Tăng trưởng tín dụng tại Đức Hòa nhờ đầu tư hạ tầng", hint="macro", published_at="2026-12-20T13:40:00+07:00"),
        _item("Bầu Đức phát hành trái phiếu huy động vốn sản xuất nông nghiệp", hint="macro", published_at="2026-12-20T13:35:00+07:00"),
        _item("Tăng cường chuẩn mực đạo đức nghề nghiệp và tín dụng ngân hàng trong nước", hint="macro", published_at="2026-12-20T13:30:00+07:00"),
        _item("Từng có tàu mắc kẹt tại eo biển Hormuz, một doanh nghiệp Việt ước lãi lớn nhất 25 năm", hint="corp", published_at="2026-12-20T13:20:00+07:00"),
        # PR award, bank advertorial, and tabloid gossip noise must be dropped
        _item('Petrolimex (PLX) được vinh danh "Thương hiệu sáng tạo của năm" sau khi đổi mới nhận diện thương hiệu', hint="corp", published_at="2026-12-20T15:30:00+07:00"),
        _item("Giải pháp tối ưu phí chuyển tiền và tỷ giá cho doanh nghiệp xuất nhập khẩu", hint="macro", published_at="2026-12-20T15:25:00+07:00"),
        _item("Bịa tin gần 5.000 nhân viên nghỉ việc, đối tượng thua kiện bồi thường", hint="corp", tags=["HPG"], published_at="2026-12-20T15:20:00+07:00"),
        # Corporate prefix deduplication + natural subject preservation + 10-item cap
        _item("ACB: Bổ nhiệm lại ba Phó Tổng giám đốc", hint="corp", tags=["ACB"], source="FireAnt", published_at="2026-12-21T07:00:00+07:00"),
        _item("MBB:Tăng vốn điều lệ qua phát hành cổ phiếu trả cổ tức", hint="corp", tags=["MBB"], published_at="2026-12-20T12:00:00+07:00"),
        _item("SMC lần thứ hai kéo dài thời gian chào bán 36,8 triệu cổ phiếu cho cổ đông", hint="corp", published_at="2026-12-20T11:00:00+07:00"),
        _item("HPG công bố lợi nhuận quý 4 tăng mạnh 28%", hint="corp", published_at="2026-12-20T10:50:00+07:00"),
        _item("FPT ký hợp đồng chuyển đổi số trị giá 150 triệu USD", hint="corp", published_at="2026-12-20T10:40:00+07:00"),
        _item("NTC có hơn 5.200 tỷ đồng doanh thu chờ ghi nhận", hint="corp", published_at="2026-12-20T10:30:00+07:00"),
        _item("DVN chốt cổ tức tiền mặt tỷ lệ 10%", hint="corp", published_at="2026-12-20T10:20:00+07:00"),
        _item("SBM chi hơn 135 tỷ đồng hoàn thành kế hoạch cổ tức", hint="corp", published_at="2026-12-20T10:10:00+07:00"),
        _item("Một cá nhân mua 9,7 triệu cp, trở thành cổ đông lớn tại SAM", hint="corp", published_at="2026-12-20T10:00:00+07:00"),
        _item("Becamex IJC dự kiến tăng sở hữu tại công ty liên kết", hint="corp", published_at="2026-12-20T09:50:00+07:00"),
        _item("DCL dứt chuỗi giảm sàn sau phiên thanh khoản đột biến", hint="corp", published_at="2026-12-20T09:40:00+07:00"),
        _item("Chứng khoán LPS công bố phương án sử dụng vốn IPO", hint="corp", published_at="2026-12-20T09:30:00+07:00"),
    ]

    brief = build_morning_brief(raw, as_of, valid)

    intl_titles = [x["title"] for x in brief["international"]]
    macro_titles = [x["title"] for x in brief["macro"]]
    corp_tickers = [x["ticker"] for x in brief["corporate"]]

    # Foreign stories stay in international, never leak to macro
    assert any("Đức phát hành lượng trái phiếu" in t for t in intl_titles)
    assert any("Trái phiếu Đức" in t for t in intl_titles)
    assert not any("Đức phát hành lượng trái phiếu" in t or "Trái phiếu Đức" in t for t in macro_titles)

    # Bilateral VN-Germany, "thị trường mỹ phẩm", local places ("Mỹ Phước", "Đức Hòa"), "Bầu Đức", "đạo đức", and "doanh nghiệp Việt" never leak to international
    assert any("Xuất khẩu Việt Nam sang Đức" in t for t in macro_titles)
    assert any("Thị trường mỹ phẩm" in t for t in macro_titles)
    assert any("Mỹ Phước" in t for t in macro_titles)
    assert any("Đức Hòa" in t for t in macro_titles)
    assert not any(
        any(tok in t for tok in ("mỹ phẩm", "Mỹ Phước", "Đức Hòa", "Bầu Đức", "đạo đức", "doanh nghiệp Việt"))
        for t in intl_titles
    )
    assert not any("Giải pháp tối ưu phí" in t for t in (*intl_titles, *macro_titles))
    assert not any("Bịa tin" in x["title"] for x in brief["corporate"])

    # Max 1 gold story in international
    assert sum(1 for t in intl_titles if "vàng" in t.lower()) == 1

    # PR award filtered out, all 11 qualified corporate items kept (<= MAX_CORP_ITEMS=15), routine HR (ACB) excluded
    assert "PLX" not in corp_tickers
    assert len(brief["corporate"]) == 11
    assert "ACB" not in corp_tickers

    # Prefix dedup strips "TICKER:" while preserving natural subject "SMC lần thứ hai..."
    by_tk = {x["ticker"]: x["display_body"] for x in brief["corporate"]}
    assert by_tk["MBB"] == "Tăng vốn điều lệ qua phát hành cổ phiếu trả cổ tức"
    assert by_tk["SMC"].startswith("SMC lần thứ hai")

    # Rendered HTML hides source names, removes Google Fonts & old subheader, omits numbers/colon in corp rows
    brand = json.loads(Path("config/brand.json").read_text(encoding="utf-8"))
    html_out = render_morning_html(brief, brand)
    for forbidden in ("(CafeF)", "(Vietstock)", "(FireAnt)", "Tổng hợp nguyên văn từ báo tài chính", "fonts.googleapis.com"):
        assert forbidden not in html_out
    assert "Điểm tin trước giờ giao dịch" in html_out
    assert html_out.count('class="corp-row"') == 11
    assert '<span class="ticker">MBB</span>' in html_out
    assert '<span class="ticker">MBB:</span>' not in html_out
    assert "/*" not in html_out
    assert "<!--" not in html_out
    assert "<script" not in html_out


def test_company_aliases_priority_and_citation_guard():
    valid = {
        "VCK", "VPS", "TCX", "VPX", "LPS", "VCB", "VHM", "VJC",
        "VGC", "GMD", "HDB", "CTG", "TCB", "HAG", "HNG", "VNM",
        "HPG", "IPA", "VND", "CEO",
    }

    # Brand alias locked ahead of FireAnt tags and 3-letter regex
    assert extract_ticker("Chứng khoán VPS muốn đầu tư ra nước ngoài", [], valid) == "VCK"
    assert extract_ticker("Chứng khoán VPS muốn đầu tư ra nước ngoài", ["VPS"], valid) == "VCK"
    assert extract_ticker("CTCK VPS muốn đầu tư ra nước ngoài", ["VPS"], valid) == "VCK"
    assert extract_ticker("VPS Securities mở rộng dịch vụ môi giới", ["VPS"], valid) == "VCK"
    # NFD-decomposed Vietnamese must resolve identically to NFC
    assert extract_ticker(unicodedata.normalize("NFD", "Chứng khoán VPS muốn đầu tư ra nước ngoài"), ["VPS"], valid) == "VCK"
    # Even if VCK is absent from valid_tickers, never fall back to VPS (Vipesco)
    assert extract_ticker("Chứng khoán VPS muốn đầu tư ra nước ngoài", ["VPS"], {"VPS", "HPG"}) is None

    # Legitimate Vipesco & all major brand aliases resolve accurately (including HAGL Agrico -> HNG vs HAGL -> HAG)
    assert extract_ticker("Vipesco công bố cổ tức 15%", [], valid) == "VPS"
    assert extract_ticker("Thuốc sát trùng Việt Nam chốt quyền cổ tức", [], valid) == "VPS"
    assert extract_ticker("TCBS công bố lợi nhuận quý 4 tăng mạnh", [], valid) == "TCX"
    assert extract_ticker("Chứng khoán Kỹ Thương chuẩn bị tăng vốn", [], valid) == "TCX"
    assert extract_ticker("Chứng khoán VPBank chào bán cổ phiếu", [], valid) == "VPX"
    assert extract_ticker("VPBanks huy động thành công 2.000 tỷ", [], valid) == "VPX"
    assert extract_ticker("Chứng khoán LPBank công bố kế hoạch kinh doanh", [], valid) == "LPS"
    assert extract_ticker("LPBS tăng vốn điều lệ lên 3.000 tỷ", [], valid) == "LPS"
    assert extract_ticker("HDBank chốt lập ngân hàng mới HDBank Global, vốn điều lệ 3.000 tỷ đồng", [], valid) == "HDB"
    assert extract_ticker("Vietcombank phát hành 5.000 tỷ trái phiếu", [], valid) == "VCB"
    assert extract_ticker("Hoàng Anh Gia Lai ước lãi 2.000 tỷ", [], valid) == "HAG"
    assert extract_ticker("HAGL Agrico (HNG) báo lỗ quý 4 năm 2026", ["HNG"], valid) == "HNG"
    assert extract_ticker("Vinamilk chốt cổ tức tiền mặt 15%", [], valid) == "VNM"
    assert extract_ticker("Lợi nhuận kỷ lục tại Ngân hàng TMCP Ngoại thương Việt Nam (Vietcombank)", [], valid) == "VCB"

    # Explicit leading prefix and earlier primary subject beat later counterparty aliases / object tickers
    assert extract_ticker("IPA: Ký kết hợp tác chiến lược cùng Vietcombank", [], valid) == "IPA"
    assert extract_ticker("HPG hợp tác cùng Vietcombank mở rộng nhà máy", [], valid) == "HPG"
    assert extract_ticker("Tập đoàn Hòa Phát (HPG) ký hợp đồng tín dụng với Vietcombank", [], valid) == "HPG"
    assert extract_ticker("IPA đem 60 triệu cổ phiếu VND góp vốn vào một công ty con", [], valid) == "IPA"
    # CONTEXT_ONLY_TICKERS publisher tag must not beat a real company alias
    assert extract_ticker("CEO Vietcombank phát biểu về tăng trưởng tín dụng", ["CEO"], valid) == "VCB"

    # Trailing source citations, parenthetical broker tags, "theo ..." attributions, and broker recs must NOT hijack primary ticker
    assert extract_ticker("HPG báo lãi quý 4 - TCBS", [], valid) == "HPG"
    assert extract_ticker("HPG báo lãi quý 4 - CK TCBS", [], valid) == "HPG"
    assert extract_ticker("HPG báo lãi quý 4 - Chứng khoán VPS", [], valid) == "HPG"
    assert extract_ticker("HPG báo lãi quý 4 - Chứng khoán VPS", ["VPS"], valid) == "HPG"
    assert extract_ticker("HPG báo lãi quý 4 - Chứng khoán VPS (VCK)", ["VCK"], valid) == "HPG"
    assert extract_ticker("HPG báo lãi quý 4 - Công ty Chứng khoán VPS", [], valid) == "HPG"
    assert extract_ticker("HPG báo lãi quý 4 (TCBS)", [], valid) == "HPG"
    assert extract_ticker("Theo TCBS, HPG báo lãi quý 4 tăng 15%", [], valid) == "HPG"
    assert extract_ticker("Theo báo cáo từ TCBS, HPG báo lãi quý 4", [], valid) == "HPG"
    assert extract_ticker("HPG báo lãi quý 4 theo Chứng khoán VPS", [], valid) == "HPG"
    assert extract_ticker("TCBS khuyến nghị mua cổ phiếu HPG", [], valid) == "HPG"
    assert extract_ticker("Chứng khoán VPS - Khuyến nghị mua HPG", ["VPS"], valid) == "HPG"
    assert extract_ticker("Theo Chứng khoán VPS, ngành thép phục hồi mạnh", ["VPS"], valid) is None
    assert extract_ticker("Theo báo cáo phân tích của Chứng khoán VPS (VCK), ngành thép phục hồi", [], valid) is None
    assert extract_ticker("Theo CTCK VPS, ngành thép phục hồi mạnh", ["VPS"], valid) is None
    assert extract_ticker("Triển vọng ngành thép năm 2027 - TCBS", ["TCX"], valid) is None


def test_noise_clickbait_anchor_and_macro_blocklist():
    as_of = datetime(2026, 12, 22, 7, 30, tzinfo=VN_TZ)
    valid = {"BSR", "VNM", "VCB", "HPG", "VCK", "VPS", "FPT", "MSB", "HDB"}

    raw = [
        _item("Giá dầu Brent dao động trên mốc 90 USD", hint="intl", published_at="2026-12-22T06:00:00+07:00"),
        # Domestic macro: true pillars kept, market commentary / VN-Index / VN Index / VEIL / retail tax Q&A / credit-card ads blocked
        _item("Tỷ giá USD/VND tại ngân hàng thương mại tăng nhẹ", hint="macro", published_at="2026-12-22T06:10:00+07:00"),
        _item("NHNN điều tiết lãi suất qua kênh OMO phiên đầu tuần", hint="macro", published_at="2026-12-22T06:05:00+07:00"),
        _item("Chủ động thích ứng chính sách thuế, ngành dệt may tăng lợi thế cạnh tranh", hint="auto", published_at="2026-12-22T06:00:00+07:00"),
        _item("Thu ngân sách vượt 2,8 triệu tỷ đồng dù chưa hết năm 2026", hint="auto", published_at="2026-12-22T06:01:00+07:00"),
        _item("Nhịp đập Thị trường 21/12: VN-Index tiếp tục lao dốc, khối ngoại quay lại bán ròng nhóm Large Cap", hint="macro", published_at="2026-12-22T06:20:00+07:00"),
        _item("VN Index lao dốc mạnh phiên đầu tuần do lãi suất tăng", hint="macro", published_at="2026-12-22T06:19:00+07:00"),
        _item("Vingroup chiếm 1/4 VN-Index, quỹ tỷ USD VEIL quyết định thay đổi cách đầu tư tại thị trường chứng khoán Việt Nam", hint="macro", published_at="2026-12-22T06:15:00+07:00"),
        _item("Quỹ tỷ USD VEIL cơ cấu lại danh mục đầu tư cuối năm", hint="macro", published_at="2026-12-22T06:12:00+07:00"),
        _item("Khối ngoại bán ròng 800 tỷ đồng trong phiên đầu tuần", hint="macro", published_at="2026-12-22T06:11:00+07:00"),
        _item("Đón Tết 2027: Hộ kinh doanh cần chuẩn bị gì về vốn, dòng tiền và nghĩa vụ Thuế?", hint="macro", published_at="2026-12-22T06:09:00+07:00"),
        _item("MSB ra mắt dòng thẻ tín dụng dành riêng cho chủ hộ kinh doanh thế hệ mới", hint="macro", published_at="2026-12-22T06:08:00+07:00"),
        # Awards (including NFD), multi-part (including Kỳ 4), generic commentary, and clickbait (including quoted noun) must be dropped
        _item(unicodedata.normalize("NFD", "BSR đạt giải Nhì Cuộc thi Đổi mới sáng tạo - Chuyển đổi số ngành Công Thương năm 2026"), hint="corp", published_at="2026-12-22T06:30:00+07:00"),
        _item("VNM - Dư địa tăng trưởng giữa áp lực chi phí và cạnh tranh (Kỳ 1)", hint="corp", published_at="2026-12-22T06:25:00+07:00"),
        _item("FPT - Chuyển đổi mô hình tăng trưởng dài hạn (Kỳ 4)", hint="corp", published_at="2026-12-22T06:24:00+07:00"),
        _item('Một cổ phiếu Bluechips bị khối ngoại "xả" hơn 500 tỷ trong ngày VN-Index mất 25 điểm', hint="macro", published_at="2026-12-22T06:22:00+07:00"),
        _item('Sản lượng điện tiếp tục tăng, vì sao một "đại gia" có thể hụt gần 2.000 tỷ đồng lợi nhuận?', hint="corp", published_at="2026-12-22T06:21:00+07:00"),
        _item("CEO toàn cầu lạc quan về triển vọng kinh tế và đầu tư AI năm 2027", hint="intl", published_at="2026-12-22T06:18:00+07:00"),
        _item("Sau 3 năm khó khăn, một doanh nghiệp ngành thép bất ngờ báo lãi nghìn tỷ", hint="corp", tags=["HPG"], published_at="2026-12-22T06:16:00+07:00"),
        # Genuine corporate M&A/partnership with explicit ticker & mid-title "một ngân hàng" must NOT be falsely filtered
        _item("VCB hợp tác với một ngân hàng Nhật mở rộng tài trợ thương mại", hint="corp", published_at="2026-12-22T06:14:00+07:00"),
        _item("Chứng khoán VPS muốn đầu tư ra nước ngoài", hint="corp", tags=["VPS"], published_at="2026-12-22T06:13:00+07:00"),
        # Bank corporate earnings from macro bank feed with "tín dụng" & "cổ phiếu" must route to corporate, not macro or drop
        _item("HDBank báo lãi quý 4 tăng 25% nhờ tín dụng, cổ phiếu lập đỉnh", hint="macro", published_at="2026-12-22T06:12:30+07:00"),
    ]

    brief = build_morning_brief(raw, as_of, valid)
    intl_titles = [x["title"] for x in brief["international"]]
    macro_titles = [x["title"] for x in brief["macro"]]
    corp_titles = [x["title"] for x in brief["corporate"]]
    corp_tickers = [x["ticker"] for x in brief["corporate"]]
    all_titles = intl_titles + macro_titles + corp_titles

    # Blocked items must not appear in any section
    for blocked in (
        "BSR đạt giải Nhì",
        "(Kỳ 1)",
        "(Kỳ 4)",
        "Một cổ phiếu Bluechips",
        'một "đại gia"',
        "lạc quan về triển vọng",
        "một doanh nghiệp ngành thép",
        "thẻ tín dụng",
        "nghĩa vụ Thuế",
    ):
        assert not any(blocked in t for t in all_titles), f"Expected blocked: {blocked}"

    # Market commentary / VN-Index / VN Index / VEIL / khối ngoại / single-bank earnings must never enter domestic macro
    for bad_macro in ("VN-Index", "VN Index", "VEIL", "Khối ngoại", "Nhịp đập", "HDBank"):
        assert not any(bad_macro in t for t in macro_titles), f"Unexpected in macro: {bad_macro}"

    # True domestic macro items are kept
    assert any("Tỷ giá USD/VND" in t for t in macro_titles)
    assert any("OMO" in t for t in macro_titles)
    assert any("chính sách thuế" in t for t in macro_titles)
    assert any("Thu ngân sách" in t for t in macro_titles)

    # Genuine corporate partnership with mid-title "một ngân hàng" is preserved, VPS alias resolves to VCK, and HDBank routes to corp
    assert "VCB" in corp_tickers
    assert any("VCB hợp tác với một ngân hàng Nhật" in t for t in corp_titles)
    assert "VCK" in corp_tickers
    assert "VPS" not in corp_tickers
    assert "HDB" in corp_tickers


def test_score_corporate_item_number_regex_large_cap_loader_and_max_one_per_ticker(tmp_path: Path):
    # Number regex must match percentages without trailing \b and Vietnamese currency/unit formats (including "tỉ")
    for positive in ("15%", "18,5%", "29,2 tỷ USD", "390.000 tỷ đồng", "500 tỉ đồng", "5 nghìn tỷ đồng", "120 ngàn tỷ", "8 triệu cổ phiếu"):
        assert CORP_NUMBER_RE.search(f"Doanh nghiệp công bố {positive} trong năm 2026"), f"Failed to match: {positive}"
    for negative in ("Quý 4 năm 2026", "Bổ nhiệm lại 3 Phó Tổng giám đốc", "Triển khai 140 qubit tại Việt Nam"):
        assert not CORP_NUMBER_RE.search(negative), f"Unexpected match: {negative}"

    large_caps = {"HPG", "VCB"}

    # Routine HR mentioning "Chủ tịch" / "lãnh đạo" must stay penalized (-3), not cancelled to 0
    hr_chair = score_corporate_item(
        {"ticker": "HPG", "title": "HPG bổ nhiệm Chủ tịch HĐQT nhiệm kỳ mới", "source_name": "Vietstock", "published_ts": 100.0},
        large_caps,
    )
    hr_leader = score_corporate_item(
        {"ticker": "AAA", "title": "AAA miễn nhiệm lãnh đạo chi nhánh miền Nam", "source_name": "Vietstock", "published_ts": 100.0},
        large_caps,
    )
    insider_buy = score_corporate_item(
        {"ticker": "HPG", "title": "Chủ tịch HPG đăng ký mua 10 triệu cổ phiếu", "source_name": "Vietstock", "published_ts": 100.0},
        large_caps,
    )
    small_no_num = score_corporate_item(
        {"ticker": "AAA", "title": "AAA công bố kế hoạch kinh doanh năm mới", "source_name": "Vietstock", "published_ts": 100.0},
        large_caps,
    )
    large_with_num = score_corporate_item(
        {"ticker": "VCB", "title": "VCB chia cổ tức tiền mặt tỷ lệ 15%", "source_name": "Vietstock", "published_ts": 100.0},
        large_caps,
    )
    bond_raise = score_corporate_item(
        {"ticker": "HPG", "title": "HPG ‘hút’ thêm 9.000 tỷ đồng từ kênh trái phiếu", "source_name": "CafeF", "published_ts": 100.0},
        large_caps,
    )
    nfd_and_none_ts = score_corporate_item(
        {"ticker": " hpg ", "title": unicodedata.normalize("NFD", "HPG ước lãi 390.000 tỷ đồng"), "published_ts": None},
        large_caps,
    )

    assert hr_chair[1] == -2  # -3 routine HR + 1 large cap (no +3 for bare "Chủ tịch")
    assert hr_leader[1] == -3
    assert insider_buy[1] == 6  # +3 đăng ký mua + 2 number + 1 large cap
    assert large_with_num[1] == 6  # +3 cổ tức + 2 "15%" + 1 large cap
    assert bond_raise[1] == 6  # +3 trái phiếu + 2 "9.000 tỷ" + 1 large cap
    assert small_no_num[1] == 3  # +3 kế hoạch
    assert nfd_and_none_ts[1] == 6 and nfd_and_none_ts[4] == 0.0  # NFD + None published_ts safe
    assert insider_buy > small_no_num > hr_chair > hr_leader

    # load_large_cap_tickers handles missing/empty/corrupt/invalid-UTF8 cache safely and excludes zero-liquidity tickers
    assert load_large_cap_tickers(tmp_path / "does-not-exist") == set()
    prices_dir = tmp_path / "cache" / "prices"
    prices_dir.mkdir(parents=True)
    assert load_large_cap_tickers(tmp_path / "cache") == set()

    (prices_dir / "2026-12.csv.gz").write_bytes(b"not-a-valid-gzip")
    assert load_large_cap_tickers(tmp_path / "cache") == set()

    with gzip.open(prices_dir / "2026-12.csv.gz", "wb") as fh:
        fh.write(b"\xff\xfe\xfd")
    assert load_large_cap_tickers(tmp_path / "cache") == set()

    # Valid older & newer cache files: only newest file is read, delisted, zero-value & malformed rows skipped
    with gzip.open(prices_dir / "2026-11.csv.gz", "wt", encoding="utf-8", newline="") as fh:
        fh.write("date,code,basic_price,close,ad_close,nm_volume,nm_value,pct_change\n")
        fh.write("2026-11-30,OLD,10,10,10,1000,999999999999.0,0.0\n")
    with gzip.open(prices_dir / "2026-12.csv.gz", "wt", encoding="utf-8", newline="") as fh:
        fh.write("date,code,basic_price,close,ad_close,nm_volume,nm_value,pct_change\n")
        fh.write("2026-12-01,HPG,25,26,26,1000,500000000000.0,1.0\n")
        fh.write("2026-12-02,HPG,26,26,26,1000,700000000000.0,0.0\n")
        fh.write("2026-12-01,VCB,90,91,91,1000,400000000000.0,1.0\n")
        fh.write("2026-12-01,AAA,8,8,8,100,1000000000.0,0.0\n")
        fh.write("2026-12-01,AAM,7,7,7,0,0.0,0.0\n")
        fh.write("2026-12-01,FLC,1,1,1,1000,900000000000.0,0.0\n")
        fh.write("2026-12-01,BAD,1,1,1,1000,NaN,0.0\n")
    assert load_large_cap_tickers(tmp_path / "cache", top_n=2) == {"HPG", "VCB"}
    assert "AAM" not in load_large_cap_tickers(tmp_path / "cache", top_n=40)

    # Strictly max 1 item per ticker even when fewer than MAX_CORP_ITEMS unique tickers exist
    as_of = datetime(2026, 12, 22, 7, 30, tzinfo=VN_TZ)
    raw = [
        _item("Giá dầu Brent tăng 2% vượt 90 USD", hint="intl", published_at="2026-12-22T06:00:00+07:00"),
        _item("Vàng thế giới biến động mạnh trước tin Fed", hint="intl", published_at="2026-12-22T06:00:00+07:00"),
        _item("Tỷ giá trung tâm tiếp tục đi ngang", hint="macro", published_at="2026-12-22T06:00:00+07:00"),
        _item("Lãi suất liên ngân hàng giảm nhẹ", hint="macro", published_at="2026-12-22T06:00:00+07:00"),
        _item("HPG bổ nhiệm lãnh đạo nhà máy thép", hint="corp", published_at="2026-12-22T06:30:00+07:00"),
        _item("HPG công bố lợi nhuận quý 4 đạt 3.500 tỷ đồng", hint="corp", published_at="2026-12-22T06:10:00+07:00"),
        _item("VCB chia cổ tức tiền mặt tỷ lệ 15%", hint="corp", published_at="2026-12-22T06:05:00+07:00"),
    ]
    brief = build_morning_brief(raw, as_of, {"HPG", "VCB"}, large_cap_tickers=large_caps)
    corp_by_tk = [x["ticker"] for x in brief["corporate"]]
    assert corp_by_tk.count("HPG") == 1
    assert any("3.500 tỷ đồng" in x["title"] for x in brief["corporate"])
    assert not any("bổ nhiệm" in x["title"] for x in brief["corporate"])


def test_density_macro_intl_scoring_speech_cap_corp_threshold_and_tabloid_strip():
    # Tabloid prefix stripping (case-insensitive, NFD safe, preserves numbers)
    assert strip_tabloid_prefix("Nóng: Hãng thép Nhật Bản thoái sạch vốn 100%") == "Hãng thép Nhật Bản thoái sạch vốn 100%"
    assert strip_tabloid_prefix("cận cảnh:Tỷ giá USD/VND tăng 0,5%") == "Tỷ giá USD/VND tăng 0,5%"
    assert strip_tabloid_prefix("Góc nhìn: Giá dầu Brent trên 90 USD") == "Giá dầu Brent trên 90 USD"
    assert strip_tabloid_prefix("Điểm nóng: Lãi suất liên ngân hàng đạt 4,2%") == "Lãi suất liên ngân hàng đạt 4,2%"
    assert strip_tabloid_prefix(unicodedata.normalize("NFD", "Đáng chú ý: Xuất khẩu gạo đạt 8 triệu tấn")) == "Xuất khẩu gạo đạt 8 triệu tấn"
    assert strip_tabloid_prefix("Nóng:") == "Nóng:"

    # Macro/intl scoring ranks financial numeric & rate headlines above speeches and non-finance foreign tabloids
    num_item = score_macro_intl_item({"title": "Thu ngân sách vượt 2,8 triệu tỷ đồng năm 2026", "source_name": "CafeF", "published_ts": 10.0}, keyword_hits=1)
    rate_item = score_macro_intl_item({"title": "Lãi suất huy động có dấu hiệu hạ nhiệt", "source_name": "Vietstock", "published_ts": 20.0}, keyword_hits=1)
    nonfin_num = score_macro_intl_item({"title": "Tiêm kích F-16 Ukraine đánh chặn 40% UAV", "source_name": "CafeF", "published_ts": 999.0}, keyword_hits=0)
    speech_item = score_macro_intl_item({"title": "Thủ tướng: Lấy đời sống người dân làm thước đo chất lượng tăng trưởng", "source_name": "Vietstock", "published_ts": 999.0}, keyword_hits=2)
    assert num_item > rate_item > nonfin_num > speech_item

    # Live regression: "DIC Corp ... cổ phiếu DIG" must map to DIG (not DIC), and promo giveaway noise is dropped
    assert extract_ticker("Chủ tịch DIC Corp hoàn tất mua thêm 5 triệu cổ phiếu DIG", [], {"DIC", "DIG"}) == "DIG"
    assert morning._is_noise("Hơn 1.5 tỷ đồng quà công nghệ chờ chủ nhân trong chương trình của SHB")

    as_of = datetime(2026, 12, 22, 7, 30, tzinfo=VN_TZ)
    # 16 distinct tickers: 12 qualified (score >= 2), 2 weak (score == 1: large cap only), 2 routine HR (score < 0)
    qual_tickers = [f"Q{chr(65 + i)}{chr(65 + i)}" for i in range(12)]
    weak_tickers = ["WAA", "WBB"]
    hr_tickers = ["HAA", "HBB"]
    valid = set(qual_tickers + weak_tickers + hr_tickers)
    large_caps = set(weak_tickers)

    raw = [
        # 6 intl items with numbers -> all 6 kept, and "Nóng: " stripped
        _item("Nóng: Giá dầu Brent dao động trên mốc 90 USD", hint="intl", published_at="2026-12-22T06:00:00+07:00"),
        _item("Dow Jones tăng 450 điểm phiên đầu tuần", hint="intl", published_at="2026-12-22T06:01:00+07:00"),
        _item("Trung Quốc giữ nguyên lãi suất LPR ở mức 3,1%", hint="intl", published_at="2026-12-22T06:02:00+07:00"),
        _item("ECB thúc đẩy gói 12 tỷ USD cho hạ tầng năng lượng", hint="intl", published_at="2026-12-22T06:03:00+07:00"),
        _item("Cận cảnh: Xuất khẩu gạo toàn cầu đạt 1,5 triệu tấn", hint="intl", published_at="2026-12-22T06:04:00+07:00"),
        _item("Giá cà phê toàn cầu tăng 3% lên 5.200 USD", hint="intl", published_at="2026-12-22T06:05:00+07:00"),
        _item("Tiêm kích F-16 Ukraine đánh chặn 40% UAV", hint="intl", published_at="2026-12-22T06:06:00+07:00"),
        # Macro: 5 numeric items + 1 non-numeric item (should NOT become 6th!) + 2 speech items (max 1 speech allowed)
        _item("Thu ngân sách vượt 2,8 triệu tỷ đồng dù chưa hết năm 2026", hint="auto", published_at="2026-12-22T06:00:00+07:00"),
        _item("Tỷ giá USD/VND tại ngân hàng tăng 20 đồng", hint="macro", published_at="2026-12-22T06:01:00+07:00"),
        _item("NHNN điều tiết lãi suất OMO giảm còn 4%", hint="macro", published_at="2026-12-22T06:02:00+07:00"),
        _item("Xuất khẩu hàng hóa tăng 14% trong 11 tháng", hint="macro", published_at="2026-12-22T06:03:00+07:00"),
        _item("Thủ tướng: Tăng tốc tự chủ nền kinh tế trong năm 2027", hint="macro", published_at="2026-12-22T06:08:00+07:00"),
        _item("Thủ tướng: Lấy đời sống người dân làm thước đo chất lượng tăng trưởng", hint="macro", published_at="2026-12-22T06:09:00+07:00"),
        _item("Thanh khoản ngân hàng năm 2026: Phép thử cân đối vốn", hint="macro", published_at="2026-12-22T06:10:00+07:00"),
    ]
    corp_templates = [
        "{tk} báo lãi quý 4 đạt {n} tỷ đồng",
        "{tk} chốt cổ tức tiền mặt tỷ lệ {n}%",
        "{tk} phát hành {n} triệu cổ phiếu tăng vốn",
        "{tk} huy động {n} tỷ đồng trái phiếu doanh nghiệp",
        "{tk} ký hợp đồng xuất khẩu trị giá {n} triệu USD",
        "{tk} trúng thầu dự án hạ tầng {n} tỷ đồng",
        "{tk} ước doanh thu năm nay vượt {n} tỷ đồng",
        "{tk} khởi công khu công nghiệp quy mô {n} tỷ đồng",
        "Cổ đông lớn đăng ký mua {n} triệu cổ phiếu {tk}",
        "{tk} thoái vốn công ty con thu về {n} tỷ đồng",
        "{tk} trình kế hoạch lợi nhuận {n} tỷ đồng",
        "{tk} nhận chuyển nhượng quyền mua {n} triệu cổ phiếu",
        "{tk} tăng sở hữu liên kết thêm {n}%",
        "{tk} thông qua phương án M&A trị giá {n} tỷ đồng",
        "{tk} ghi nhận lãi ròng tăng {n}%",
        "{tk} giải ngân dự án năng lượng {n} triệu USD",
    ]
    for i, tk in enumerate(qual_tickers):
        raw.append(_item(corp_templates[i].format(tk=tk, n=100 + i * 7), hint="corp", published_at="2026-12-22T06:00:00+07:00"))
    for tk in weak_tickers:
        raw.append(_item(f"{tk} tổ chức hội nghị khách hàng cuối năm", hint="corp", published_at="2026-12-22T06:15:00+07:00"))
    for tk in hr_tickers:
        raw.append(_item(f"{tk} bổ nhiệm Phó Tổng giám đốc mới", hint="corp", published_at="2026-12-22T06:20:00+07:00"))

    brief = build_morning_brief(raw, as_of, valid, large_cap_tickers=large_caps)

    assert len(brief["international"]) == 6
    assert not any(x["title"].startswith(("Nóng:", "Cận cảnh:")) for x in brief["international"])
    assert not any("F-16" in x["title"] for x in brief["international"])
    # Macro gets 4 numeric items + at most 1 speech item; the 6th slot is NOT filled by a non-numeric speech item
    macro_titles = [x["title"] for x in brief["macro"]]
    assert len(macro_titles) == 5
    speech_hits = sum(1 for t in macro_titles if any(p in t.lower() for p in ("thủ tướng:", "tăng tốc tự chủ", "lấy đời sống", "thước đo chất lượng", "phép thử")))
    assert speech_hits == 1
    assert macro_titles[0].startswith("Thu ngân sách") or macro_titles[0].startswith(("Tỷ giá", "NHNN", "Xuất khẩu"))
    # Corp takes strictly the 12 qualified items (NOT padded to 15 with score=1 or HR score=-3)
    assert len(brief["corporate"]) == 12
    assert set(x["ticker"] for x in brief["corporate"]) == set(qual_tickers)

    # Low-news fallback: when only 8 qualified exist, top up to max 10 with score >= 0 (never HR score < 0)
    low_raw = raw[:12] + [
        _item(corp_templates[i].format(tk=tk, n=200 + i * 5), hint="corp", published_at="2026-12-22T06:00:00+07:00")
        for i, tk in enumerate(qual_tickers[:8])
    ] + [
        _item("WAA tổ chức hội nghị khách hàng cuối năm", hint="corp", published_at="2026-12-22T06:15:00+07:00"),
        _item("WBB tham gia diễn đàn doanh nghiệp", hint="corp", published_at="2026-12-22T06:14:00+07:00"),
        _item("HAA bổ nhiệm Phó Tổng giám đốc mới", hint="corp", published_at="2026-12-22T06:20:00+07:00"),
    ]
    low_brief = build_morning_brief(low_raw, as_of, valid, large_cap_tickers=large_caps)
    low_tickers = [x["ticker"] for x in low_brief["corporate"]]
    assert len(low_tickers) == 10
    assert "WAA" in low_tickers and "WBB" in low_tickers
    assert "HAA" not in low_tickers

    # 6th macro slot IS used when a 6th numeric macro headline exists
    sixth_macro_raw = low_raw + [
        _item("Giải ngân đầu tư công đạt 620.000 tỷ đồng", hint="macro", published_at="2026-12-22T06:04:00+07:00"),
        _item("CPI bình quân năm 2026 tăng 3,5%", hint="macro", published_at="2026-12-22T06:05:00+07:00"),
    ]
    sixth_brief = build_morning_brief(sixth_macro_raw, as_of, valid, large_cap_tickers=large_caps)
    assert len(sixth_brief["macro"]) == 6
    assert all("Thủ tướng:" not in x["title"] for x in sixth_brief["macro"])

    # Up to 15 qualified corp items are all kept when available
    fifteen_tks = [f"F{chr(65 + i)}{chr(65 + i)}" for i in range(16)]
    fifteen_raw = raw[:12] + [
        _item(corp_templates[i].format(tk=tk, n=300 + i * 3), hint="corp", published_at="2026-12-22T06:00:00+07:00")
        for i, tk in enumerate(fifteen_tks)
    ]
    fifteen_brief = build_morning_brief(fifteen_raw, as_of, set(fifteen_tks))
    assert len(fifteen_brief["corporate"]) == 15
