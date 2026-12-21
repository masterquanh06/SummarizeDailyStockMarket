from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from src.bot import (
    build_help_message,
    build_status_message,
    handle_command,
    parse_bot_command,
    poll_once,
)
import src.market_chart as market_chart
from src.market_chart import (
    build_market_chart_analysis,
    format_market_commentary,
    render_market_chart_html,
)
from src.morning import VN_TZ, build_morning_brief, load_custom_news
from src.news_url import (
    UrlSafetyError,
    analyze_article,
    format_url_analysis_message,
    parse_article_html,
    save_custom_news_item,
    validate_public_url,
)
from src.telegram import _load_dotenv


def test_telegram_dotenv_autoload_respects_existing_env(tmp_path: Path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment line\n"
        "TELEGRAM_BOT_TOKEN='from_dotenv_token'\n"
        'export TELEGRAM_CHAT_ID="987654321"\n'
        "EXTRA_KEY=hello\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "existing_secret_id")
    monkeypatch.delenv("EXTRA_KEY", raising=False)

    _load_dotenv(env_file)
    assert os.environ["TELEGRAM_BOT_TOKEN"] == "from_dotenv_token"
    # Existing env / GitHub Secret must NEVER be overwritten by .env
    assert os.environ["TELEGRAM_CHAT_ID"] == "existing_secret_id"
    assert os.environ["EXTRA_KEY"] == "hello"


def test_news_url_ssrf_guard_and_article_analysis(tmp_path: Path):
    for bad_url in (
        "file:///etc/passwd",
        "ftp://example.com/a",
        "http://localhost:8080/admin",
        "http://127.0.0.1/internal",
        "http://169.254.169.254/latest/meta-data/",
        "http://192.168.1.10/router",
        "http://10.0.0.1/secret",
        "not-a-url",
    ):
        with pytest.raises(UrlSafetyError):
            validate_public_url(bad_url)

    sample_html = """<!DOCTYPE html>
    <html><head>
      <title>HPG báo lãi tăng mạnh - CafeF</title>
      <meta property="og:title" content="HPG: Hòa Phát vượt kế hoạch năm, lãi tăng 28% đạt 12.500 tỷ đồng">
      <meta property="og:description" content="Hòa Phát (HPG) ghi nhận doanh thu 140.000 tỷ đồng, vượt kế hoạch lợi nhuận năm 2026.">
      <meta property="article:published_time" content="2026-12-21T07:15:00+07:00">
    </head><body>
      <article>
        <p>Tập đoàn Hòa Phát (HPG) công bố doanh thu năm 2026 đạt 140.000 tỷ đồng, tăng 19% so với năm trước trong bối cảnh tỷ giá USD và ETF ngoại biến động tại TP.HCM.</p>
        <p>Lợi nhuận sau thuế đạt 12.500 tỷ đồng, vượt kế hoạch đề ra 14% và dự kiến chia cổ tức tiền mặt tỷ lệ 10%.</p>
      </article>
    </body></html>"""

    article = parse_article_html(sample_html, "https://cafef.vn/hpg-vuot-ke-hoach-2026.chn")
    assert article["source_name"] == "CafeF"
    assert article["title"] == "HPG: Hòa Phát vượt kế hoạch năm, lãi tăng 28% đạt 12.500 tỷ đồng"
    assert article["published_at"] == "2026-12-21T07:15:00+07:00"
    assert len(article["key_facts"]) >= 2

    # Prepare minimal cache with valid tickers & ICB mapping
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True)
    (cache_dir / "icb_mapping.json").write_text(
        json.dumps({"mapping": {"HPG": "Tài nguyên", "USD": "Test", "ETF": "Test", "HCM": "Dịch vụ tài chính"}}),
        encoding="utf-8",
    )

    analysis = analyze_article(article, cache_dir=cache_dir)
    # Must detect HPG and reject USD/ETF/TP.HCM false positives
    assert analysis["tickers"] == ["HPG"]
    assert analysis["category"] == "Cập nhật doanh nghiệp"
    assert "Tích cực" in analysis["stance"]
    assert any("Cổ tức" in s for s in analysis["positive_signals"])

    # Hyphenated product names like VNPAY-POS must never false-match ticker POS
    from src.morning import extract_ticker

    assert extract_ticker("Giải pháp thanh toán VNPAY-POS được vinh danh Tin dùng 2026", [], {"POS", "HPG"}) is None

    msg = format_url_analysis_message(analysis, {"brand_name": "AKIRA PARTNERS"})
    assert "AKIRA PARTNERS | PHÂN TÍCH NHANH TIN TỪ LINK" in msg
    assert "HPG" in msg
    assert "12.500 tỷ đồng" in msg
    assert "https://cafef.vn/hpg-vuot-ke-hoach-2026.chn" in msg


def test_custom_news_pin_integrates_into_morning_brief(tmp_path: Path):
    custom_path = tmp_path / "custom_news.json"
    analysis = {
        "title": "FPT: Ký hợp đồng chuyển đổi số trị giá 150 triệu USD tại Nhật Bản",
        "source_name": "CafeF",
        "source_url": "https://cafef.vn/fpt-hop-dong-150-trieu-usd.chn",
        "published_at": "2026-12-21T06:30:00+07:00",
        "category_hint": "corp",
        "tickers": ["FPT"],
    }
    save_custom_news_item(analysis, custom_path)
    # Re-saving same URL must deduplicate cleanly
    save_custom_news_item(analysis, custom_path)
    loaded = load_custom_news(custom_path)
    assert len(loaded) == 1
    assert loaded[0]["pinned"] is True

    as_of = datetime(2026, 12, 21, 7, 30, tzinfo=VN_TZ)
    other_items = [
        {"title": "Dow Jones tăng 500 điểm sau tin Fed", "source_name": "Vietstock", "source_url": "https://v.vn/1", "published_at": "2026-12-21T06:00:00+07:00", "category_hint": "intl", "tagged_symbols": []},
        {"title": "Giá dầu thế giới tăng 3% trong tuần", "source_name": "Vietstock", "source_url": "https://v.vn/2", "published_at": "2026-12-21T06:00:00+07:00", "category_hint": "intl", "tagged_symbols": []},
        {"title": "Tỷ giá trung tâm tiếp tục tăng nhẹ", "source_name": "Vietstock", "source_url": "https://v.vn/3", "published_at": "2026-12-21T06:00:00+07:00", "category_hint": "macro", "tagged_symbols": []},
        {"title": "Lãi suất liên ngân hàng hạ nhiệt", "source_name": "Vietstock", "source_url": "https://v.vn/4", "published_at": "2026-12-21T06:00:00+07:00", "category_hint": "macro", "tagged_symbols": []},
        {"title": "MBB công bố kế hoạch tăng trưởng tín dụng 20%", "source_name": "Vietstock", "source_url": "https://v.vn/5", "published_at": "2026-12-21T06:00:00+07:00", "category_hint": "corp", "tagged_symbols": ["MBB"]},
    ]
    brief = build_morning_brief(loaded + other_items, as_of, {"FPT", "MBB"})
    # Pinned user URL must appear first in corporate section with original source
    assert brief["corporate"][0]["ticker"] == "FPT"
    assert brief["corporate"][0]["source_name"] == "CafeF"


def test_market_chart_analytics_treemap_bounds_commentary_and_html_escape():
    icb_map = {"ACB": "Ngân hàng", "BID": "Ngân hàng", "VIC": "Bất động sản", "PNJ": "Dịch vụ bán lẻ"}
    stock_metrics = [
        {"code": "ACB", "pct_change": 1.54, "nm_volume": 7_000_000, "nm_value": 150e9, "weight_val": 150e9, "fg_net_val": 92.8e9, "fg_net_vol": 4_500_000, "is_ceiling": False},
        {"code": "BID", "pct_change": 2.10, "nm_volume": 4_000_000, "nm_value": 120e9, "weight_val": 120e9, "fg_net_val": 75.1e9, "fg_net_vol": 2_000_000, "is_ceiling": False},
        {"code": "VIC", "pct_change": -1.50, "nm_volume": 6_000_000, "nm_value": 250e9, "weight_val": 250e9, "fg_net_val": -141.6e9, "fg_net_vol": -3_000_000, "is_ceiling": False},
        {"code": "PNJ", "pct_change": 6.90, "nm_volume": 2_000_000, "nm_value": 180e9, "weight_val": 180e9, "fg_net_val": 15.0e9, "fg_net_vol": 150_000, "is_ceiling": True},
    ]
    baseline = {
        "dates": ["2026-12-17"],
        "ticker_avg_vol": {"ACB": 5_000_000, "BID": 4_000_000, "VIC": 5_000_000, "PNJ": 1_000_000},
        "market_prev_val_bn": 7268.5,
        "market_avg5_val_bn": 7718.0,
    }
    analysis = build_market_chart_analysis(
        session_mode="eod",
        trading_date="2026-12-18",
        as_of_time_vn="15:12",
        vnindex={"close": 1643.33, "change": -5.3, "pct_change": -0.32},
        vn30={"close": 1735.84, "change": -8.39, "pct_change": -0.48},
        hose_nm_value_bn=9424.4,
        breadth={"advances": 127, "ceiling": 7, "declines": 199, "floor": 4, "nochanges": 46},
        stock_metrics=stock_metrics,
        icb_map=icb_map,
        baseline=baseline,
        foreign_total={"buy_val_bn": 2388.4, "sell_val_bn": 2280.9, "net_val_bn": 107.5},
        index_leaders=[{"code": "BID", "score": 0.73}],
        index_laggards=[{"code": "VIC", "score": -1.3}],
        intraday_bars={"bars": [{"time": "09:15", "open": 1650.0, "high": 1655.0, "low": 1640.0, "close": 1648.0, "vol": 100}, {"time": "15:00", "open": 1648.0, "high": 1648.0, "low": 1642.0, "close": 1643.33, "vol": 200}]},
        bu_sd=None,
    )

    assert analysis["sectors_summary"] == {"total": 3, "up": 2, "down": 1, "flat": 0}
    assert analysis["sectors_by_pct"][0]["sector"] == "Dịch vụ bán lẻ"
    assert analysis["sectors_by_pct"][0]["vol_vs_5d"] == 2.0
    assert analysis["sectors_by_fg"][0]["sector"] == "Ngân hàng"
    assert analysis["sectors_by_fg"][0]["fg_net_val_bn"] == 167.9
    assert analysis["sectors_by_fg"][-1]["sector"] == "Bất động sản"
    assert analysis["sectors_by_fg"][-1]["fg_net_val_bn"] == -141.6

    # Verify Top 8 horizontal bar schema & shared absolute scale (max_abs = 141.6 for VIC)
    top_buy = analysis["foreign"]["top_buy"]
    top_sell = analysis["foreign"]["top_sell"]
    assert "buy_treemap" not in analysis["foreign"]
    assert "sell_treemap" not in analysis["foreign"]
    assert "intraday_bars" not in analysis
    assert [x["code"] for x in top_buy] == ["ACB", "BID", "PNJ"]
    assert [x["code"] for x in top_sell] == ["VIC"]
    assert top_sell[0]["bar_pct"] == 100.0
    assert top_buy[0]["bar_pct"] == round((92.8 / 141.6) * 100.0, 1)
    assert all(0.0 < x["bar_pct"] <= 100.0 for x in (*top_buy, *top_sell))
    assert analysis["foreign"]["top_buy_sum_bn"] == round(92.8 + 75.1 + 15.0, 1)
    assert analysis["foreign"]["top_sell_sum_bn"] == 141.6

    # Commentary must include verified numbers and omit BU/SD when bu_sd=None
    commentary = format_market_commentary(analysis, {"brand_name": "AKIRA PARTNERS"})
    assert "1,643.33đ" in commentary
    assert "127 tăng/7 trần" in commentary
    assert "Ngân hàng (+167.9 tỷ: ACB, BID)" in commentary
    assert "Bất động sản (-141.6 tỷ: VIC)" in commentary
    assert "Mua/Bán chủ động" not in commentary

    # HTML template hygiene, editorial copy cleanup, & XSS autoescape
    brand = json.loads(Path("config/brand.json").read_text(encoding="utf-8"))
    xss_brand = {**brand, "brand_name": 'AKIRA <script>"&\'x'}
    html_out = render_market_chart_html(analysis, xss_brand)
    assert "<script>" not in html_out
    assert "&lt;script&gt;" in html_out
    assert "/*" not in html_out
    assert "<!--" not in html_out
    # Horizontal teal bars must NOT exist in circular logo SVG
    assert 'width="18" height="3.2"' not in html_out
    for forbidden in (
        "text-decoration: underline",
        "Số liệu định lượng 100%",
        "Chốt phiên EOD",
        "Diễn biến VNINDEX khung 15 phút",
        "curve-box",
        "GTNN ròng",
        "Ngành cấp 2",
        "nhóm ngành cấp 2",
    ):
        assert forbidden not in html_out
    assert "Tổng hợp diễn biến dòng tiền HOSE" in html_out
    assert "Top 8 khối ngoại mua / bán ròng" in html_out
    assert "Ròng (tỷ)" in html_out
    assert '<span class="tk-pair">ACB (+92.8)</span>' in html_out
    assert html_out.count("ICB") == 1


def test_market_chart_empty_or_one_sided_foreign_and_eod_skips_dchart(tmp_path: Path, monkeypatch):
    brand = json.loads(Path("config/brand.json").read_text(encoding="utf-8"))
    icb_map = {"ACB": "Ngân hàng", "VIC": "Bất động sản"}
    baseline = {"dates": ["2026-12-17"], "ticker_avg_vol": {"ACB": 1_000_000}, "market_prev_val_bn": 5000.0, "market_avg5_val_bn": 5000.0}

    # Case 1: top_sell empty (one-sided buy only)
    buy_only = build_market_chart_analysis(
        session_mode="eod",
        trading_date="2026-12-18",
        as_of_time_vn="15:00",
        vnindex={"close": 1650.0, "change": 5.0, "pct_change": 0.3},
        vn30={"close": 1740.0, "change": 4.0, "pct_change": 0.23},
        hose_nm_value_bn=8000.0,
        breadth={"advances": 200, "ceiling": 5, "declines": 100, "floor": 1, "nochanges": 50},
        stock_metrics=[
            {"code": "ACB", "pct_change": 1.2, "nm_volume": 1_000_000, "nm_value": 25e9, "weight_val": 25e9, "fg_net_val": 40e9, "fg_net_vol": 1_500_000, "is_ceiling": False},
        ],
        icb_map=icb_map,
        baseline=baseline,
        foreign_total={"buy_val_bn": 40.0, "sell_val_bn": 0.0, "net_val_bn": 40.0},
    )
    assert len(buy_only["foreign"]["top_buy"]) == 1
    assert buy_only["foreign"]["top_buy"][0]["bar_pct"] == 100.0
    assert buy_only["foreign"]["top_sell"] == []
    html_buy_only = render_market_chart_html(buy_only, brand)
    assert "Không có dữ liệu" in html_buy_only

    # Case 1b: top_buy empty (one-sided sell only)
    sell_only = build_market_chart_analysis(
        session_mode="eod",
        trading_date="2026-12-18",
        as_of_time_vn="15:00",
        vnindex={"close": 1640.0, "change": -5.0, "pct_change": -0.3},
        vn30={"close": 1730.0, "change": -4.0, "pct_change": -0.23},
        hose_nm_value_bn=8000.0,
        breadth={"advances": 100, "ceiling": 1, "declines": 200, "floor": 3, "nochanges": 50},
        stock_metrics=[
            {"code": "VIC", "pct_change": -1.5, "nm_volume": 1_000_000, "nm_value": 25e9, "weight_val": 25e9, "fg_net_val": -50e9, "fg_net_vol": -1_000_000, "is_ceiling": False},
        ],
        icb_map=icb_map,
        baseline=baseline,
        foreign_total={"buy_val_bn": 0.0, "sell_val_bn": 50.0, "net_val_bn": -50.0},
    )
    assert sell_only["foreign"]["top_buy"] == []
    assert len(sell_only["foreign"]["top_sell"]) == 1
    assert sell_only["foreign"]["top_sell"][0]["bar_pct"] == 100.0
    assert "Không có dữ liệu" in render_market_chart_html(sell_only, brand)

    # Case 2: both sides empty AND tiny fg_net_val rounding to 0.0 (max_abs == 0 -> no ValueError / ZeroDivisionError)
    both_empty = build_market_chart_analysis(
        session_mode="eod",
        trading_date="2026-12-18",
        as_of_time_vn="15:00",
        vnindex={"close": 1650.0, "change": 0.0, "pct_change": 0.0},
        vn30={"close": 1740.0, "change": 0.0, "pct_change": 0.0},
        hose_nm_value_bn=8000.0,
        breadth={"advances": 150, "ceiling": 0, "declines": 150, "floor": 0, "nochanges": 50},
        stock_metrics=[
            {"code": "ACB", "pct_change": 0.0, "nm_volume": 1_000_000, "nm_value": 25e9, "weight_val": 25e9, "fg_net_val": 0.0, "fg_net_vol": 0.0, "is_ceiling": False},
        ],
        icb_map=icb_map,
        baseline=baseline,
        foreign_total={"buy_val_bn": 0.0, "sell_val_bn": 0.0, "net_val_bn": 0.0},
    )
    assert both_empty["foreign"]["top_buy"] == []
    assert both_empty["foreign"]["top_sell"] == []
    html_empty = render_market_chart_html(both_empty, brand)
    assert html_empty.count("Không có dữ liệu") >= 2

    tiny_rounded = build_market_chart_analysis(
        session_mode="eod",
        trading_date="2026-12-18",
        as_of_time_vn="15:00",
        vnindex={"close": 1650.0, "change": 0.0, "pct_change": 0.0},
        vn30={"close": 1740.0, "change": 0.0, "pct_change": 0.0},
        hose_nm_value_bn=8000.0,
        breadth={"advances": 150, "ceiling": 0, "declines": 150, "floor": 0, "nochanges": 50},
        stock_metrics=[
            {"code": "ACB", "pct_change": -0.04, "nm_volume": 1_000_000, "nm_value": 25e9, "weight_val": 25e9, "fg_net_val": 10_000.0, "fg_net_vol": 100.0, "is_ceiling": False},
            {"code": "VIC", "pct_change": 0.04, "nm_volume": 1_000_000, "nm_value": 25e9, "weight_val": 25e9, "fg_net_val": -10_000.0, "fg_net_vol": -100.0, "is_ceiling": False},
        ],
        icb_map=icb_map,
        baseline=baseline,
        foreign_total={"buy_val_bn": 0.0, "sell_val_bn": 0.0, "net_val_bn": -0.04},
    )
    assert tiny_rounded["foreign"]["top_buy"] == []
    assert tiny_rounded["foreign"]["top_sell"] == []
    html_tiny = render_market_chart_html(tiny_rounded, brand)
    assert "-0.0%" not in html_tiny
    assert "+0.0%" not in html_tiny
    assert "-0.0 tỷ" not in html_tiny
    assert "+0.0 tỷ" not in html_tiny
    assert ">-0.0<" not in html_tiny
    assert ">+0.0<" not in html_tiny

    # Case 2b: Signed sub-0.05 pct_change in Top 8 and live mode without intraday_bars (no EOD fallback & no stray ' · ')
    live_no_bars = build_market_chart_analysis(
        session_mode="live",
        trading_date="2026-12-21",
        as_of_time_vn="11:30",
        vnindex={"close": 1650.0, "change": 0.0, "pct_change": 0.0},
        vn30={"close": 1740.0, "change": 0.0, "pct_change": 0.0},
        hose_nm_value_bn=4000.0,
        breadth={"advances": 150, "ceiling": 0, "declines": 150, "floor": 0, "nochanges": 50},
        stock_metrics=[
            {"code": "FUEVFVND", "pct_change": -0.04, "nm_volume": 1_000_000, "nm_value": 25e9, "weight_val": 25e9, "fg_net_val": 120.4e9, "fg_net_vol": 1_000_000, "is_ceiling": False},
            {"code": "E1VFVN30", "pct_change": 0.04, "nm_volume": 1_000_000, "nm_value": 25e9, "weight_val": 25e9, "fg_net_val": -80.2e9, "fg_net_vol": -1_000_000, "is_ceiling": False},
        ],
        icb_map=icb_map,
        baseline=baseline,
        foreign_total={"buy_val_bn": 120.4, "sell_val_bn": 80.2, "net_val_bn": 40.2},
        intraday_bars=None,
    )
    assert live_no_bars["liq_vs_prev_pct"] is None
    assert live_no_bars["liq_vs_avg5_pct"] is None
    assert live_no_bars["liq_compare_basis"] == ""
    html_live_no_bars = render_market_chart_html(live_no_bars, brand)
    assert "-0.0%" not in html_live_no_bars
    assert "+0.0%" not in html_live_no_bars

    # Case 2c: live mode WITH intraday_bars uses same-time volume comparison and omits stray leading dot when only avg5 exists
    live_avg5_only = build_market_chart_analysis(
        session_mode="live",
        trading_date="2026-12-21",
        as_of_time_vn="11:30",
        vnindex={"close": 1650.0, "change": 5.0, "pct_change": 0.3},
        vn30={"close": 1740.0, "change": 4.0, "pct_change": 0.23},
        hose_nm_value_bn=4000.0,
        breadth={"advances": 150, "ceiling": 0, "declines": 150, "floor": 0, "nochanges": 50},
        stock_metrics=[
            {"code": "ACB", "pct_change": 1.2, "nm_volume": 1_000_000, "nm_value": 25e9, "weight_val": 25e9, "fg_net_val": 40e9, "fg_net_vol": 1_000_000, "is_ceiling": False},
        ],
        icb_map=icb_map,
        baseline=baseline,
        foreign_total={"buy_val_bn": 40.0, "sell_val_bn": 0.0, "net_val_bn": 40.0},
        intraday_bars={"bars": [], "vol_vs_prev_same_time_pct": None, "vol_vs_avg5_same_time_pct": 12.5},
    )
    assert live_avg5_only["liq_compare_basis"] == "KL cùng khung giờ"
    assert live_avg5_only["liq_vs_prev_pct"] is None
    assert live_avg5_only["liq_vs_avg5_pct"] == 12.5
    assert "intraday_bars" not in live_avg5_only
    html_live_avg5 = render_market_chart_html(live_avg5_only, brand)
    assert '<div class="kpi-sub">\n         · ' not in html_live_avg5
    assert " · <strong class=\"pos\">+12.5%</strong> vs TB5N" not in html_live_avg5
    assert "<strong class=\"pos\">+12.5%</strong> vs TB5N" in html_live_avg5

    # Case 3: EOD mode must NOT call fetch_intraday_15m_bars (dchart skipped)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    (cache_dir / "icb_mapping.json").write_text(json.dumps({"mapping": icb_map}), encoding="utf-8")

    def fake_get_json(_client, path, params):
        if path == "/vnmarket_prices":
            return {
                "data": [
                    {"date": "2026-12-18", "code": "VNINDEX", "close": 1643.33, "change": -5.3, "pctChange": -0.32, "nmValue": 9424.4e9, "time": "15:00:00"},
                    {"date": "2026-12-18", "code": "VN30", "close": 1735.84, "change": -8.39, "pctChange": -0.48, "nmValue": 5000e9, "time": "15:00:00"},
                ]
            }
        if path == "/stock_prices":
            return {"data": [{"code": "ACB", "pctChange": 1.5, "nmVolume": 1_000_000, "nmValue": 25e9, "close": 25.0, "ceilingPrice": 26.5, "floorPrice": 23.5}]}
        if path == "/foreigns":
            if "VNINDEX" in params.get("q", ""):
                return {"data": [{"buyVal": 100e9, "sellVal": 60e9, "netVal": 40e9}]}
            if "type:STOCK" in params.get("q", ""):
                return {"data": [{"code": "ACB", "type": "STOCK", "netVal": 40e9, "netVol": 1_500_000}]}
            return {"data": []}
        return {"data": []}

    class _DummyCtx:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(market_chart, "make_client", lambda: _DummyCtx())
    monkeypatch.setattr(market_chart, "get_json", fake_get_json)
    monkeypatch.setattr(
        market_chart,
        "fetch_intraday_15m_bars",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("EOD mode must not call dchart")),
    )
    eod_analysis = market_chart.fetch_live_or_eod_analysis(mode="eod", target_date="2026-12-18", cache_dir=cache_dir, output_dir=tmp_path)
    assert eod_analysis["session_mode"] == "eod"
    assert "intraday_bars" not in eod_analysis
    assert "1,643.33đ" in format_market_commentary(eod_analysis, brand)

    # Case 4: Live mode DOES call fetch_intraday_15m_bars for KPI 3 same-time comparison while omitting intraday_bars from schema
    dchart_calls: list[str] = []
    monkeypatch.setattr(market_chart, "today_vn", lambda *_a: "2026-12-21")
    monkeypatch.setattr(market_chart, "make_ssi_client", lambda: _DummyCtx())
    monkeypatch.setattr(
        market_chart,
        "fetch_ssi_midday_raw",
        lambda _ssi: (
            {"indexValue": 1655.0, "indexChange": 11.67, "indexChangePercent": 0.71, "allValue": 5100e9, "advances": 210, "declines": 110, "nochanges": 40, "ceiling": 6, "floor": 1, "time": "11:30:00", "tradingDate": "21/12/2026"},
            {"indexValue": 1750.0, "indexChange": 14.16, "indexChangePercent": 0.82},
            [{"stockSymbol": "ACB", "tradingDate": "21/12/2026", "priceChangePercent": 1.4, "nmTotalTradedQty": 3_000_000, "nmTotalTradedValue": 75e9, "buyForeignValue": 50e9, "sellForeignValue": 10e9, "buyForeignQtty": 2_000_000, "sellForeignQtty": 400_000, "matchedPrice": 25.0, "ceiling": 26.5}],
            [],
        ),
    )
    monkeypatch.setattr(
        market_chart,
        "build_midday_snapshot",
        lambda *_a, **_kw: {
            "as_of_time_vn": "11:30",
            "vnindex": {"close": 1655.0, "change": 11.67, "pct_change": 0.71},
            "vn30": {"close": 1750.0, "change": 14.16, "pct_change": 0.82},
            "hose_nm_value_bn": 5100.0,
            "breadth": {"advances": 210, "ceiling": 6, "declines": 110, "floor": 1, "nochanges": 40},
            "foreign": {"buy_val_bn": 50.0, "sell_val_bn": 10.0, "net_val_bn": 40.0},
        },
    )

    def fake_dchart(target_d: str, **_kw):
        dchart_calls.append(target_d)
        return {"bars": [{"time": "11:30", "close": 1655.0, "vol": 100.0}], "vol_vs_prev_same_time_pct": 18.4, "vol_vs_avg5_same_time_pct": 9.2}

    monkeypatch.setattr(market_chart, "fetch_intraday_15m_bars", fake_dchart)
    live_analysis = market_chart.fetch_live_or_eod_analysis(mode="live", cache_dir=cache_dir, output_dir=tmp_path)
    assert dchart_calls == ["2026-12-21"]
    assert live_analysis["session_mode"] == "live"
    assert live_analysis["liq_compare_basis"] == "KL cùng khung giờ"
    assert live_analysis["liq_vs_prev_pct"] == 18.4
    assert live_analysis["liq_vs_avg5_pct"] == 9.2
    assert "intraday_bars" not in live_analysis
    assert "KL cùng khung giờ" in format_market_commentary(live_analysis, brand)


def test_bot_command_parsing_authorization_and_stale_skip(tmp_path: Path):
    assert parse_bot_command("/start") == ("help", "")
    assert parse_bot_command("/help") == ("help", "")
    assert parse_bot_command("/morning") == ("morning", "")
    assert parse_bot_command("/morning@Stockmarketanalyzerdailybot") == ("morning", "")
    assert parse_bot_command("/make morning") == ("morning", "")
    assert parse_bot_command("make chart eod") == ("chart", "eod")
    assert parse_bot_command("/midday") == ("midday", "")
    assert parse_bot_command("/eod 2026-12-18") == ("eod", "2026-12-18")
    assert parse_bot_command("/news https://cafef.vn/abc.chn") == ("news", "https://cafef.vn/abc.chn")
    assert parse_bot_command("/addnews https://cafef.vn/abc.chn") == ("addnews", "https://cafef.vn/abc.chn")
    assert parse_bot_command("/snap https://fireant.vn/bai-viet") == ("snap", "https://fireant.vn/bai-viet")
    assert parse_bot_command("Check giúp tin này https://vietstock.vn/tin-1.htm nhé") == ("news", "https://vietstock.vn/tin-1.htm")
    assert parse_bot_command("/unknowncmd") == ("unknown", "unknowncmd")
    assert parse_bot_command("chào buổi sáng") == ("ignore", "")

    # Test handler safety & help/status replies
    sent: list[str] = []
    assert handle_command("help", "", send_text_fn=sent.append) == "sent_help"
    assert "/morning" in sent[-1] and "/chart" in sent[-1]
    assert handle_command("status", "", send_text_fn=sent.append) == "sent_status"
    assert "TRẠNG THÁI HỆ THỐNG" in sent[-1]
    assert handle_command("news", "http://127.0.0.1/secret", send_text_fn=sent.append) == "unsafe_url"
    assert "bảo mật" in sent[-1]

    # Verify poll_once ignores unauthorized chat IDs and stale messages while accepting fresh authorized ones
    now_ts = int(time.time())
    updates = [
        {"update_id": 100, "message": {"chat": {"id": 999999}, "date": now_ts, "text": "/morning"}},
        {"update_id": 101, "message": {"chat": {"id": 12345}, "date": now_ts - 3600, "text": "/morning"}},
        {"update_id": 102, "message": {"chat": {"id": 12345}, "date": now_ts, "text": "/help"}},
    ]

    def tg_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": updates})

    with httpx.Client(transport=httpx.MockTransport(tg_handler)) as client:
        next_off, handled = poll_once(
            token="TEST",
            allowed_chat_id="12345",
            offset=None,
            timeout_sec=0,
            max_age_seconds=600,
            client=client,
            dry_run=True,
        )
    assert next_off == 103
    assert handled == 1

    assert "/addnews" in build_help_message({"brand_name": "AKIRA PARTNERS"})
    assert "chưa gửi" in build_status_message(
        morning_state=tmp_path / "m.json",
        midday_state=tmp_path / "md.json",
        eod_state=tmp_path / "e.json",
        custom_news_path=tmp_path / "c.json",
    )
