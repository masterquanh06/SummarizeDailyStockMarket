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

    # PR award filtered out, corporate capped at 10, routine HR (ACB) ranked behind 10 material items
    assert "PLX" not in corp_tickers
    assert len(brief["corporate"]) == 10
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
    assert html_out.count('class="corp-row"') == 10
    assert '<span class="ticker">MBB</span>' in html_out
    assert '<span class="ticker">MBB:</span>' not in html_out
    assert "/*" not in html_out
    assert "<!--" not in html_out
    assert "<script" not in html_out
