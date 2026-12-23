from __future__ import annotations

import csv
import gzip
import json
import os
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import pytest

import src.bot as bot_mod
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
    classify_session_phase,
    format_market_commentary,
    render_market_chart_html,
)
from src.morning import VN_TZ, build_morning_brief, load_custom_news
import src.news_url as news_url
from src.news_url import (
    UrlSafetyError,
    analyze_article,
    build_price_chart_svg_data,
    build_snap_caption,
    format_url_analysis_message,
    load_ticker_cache_context,
    parse_article_html,
    parse_gemini_interaction_response,
    render_snap_card_html,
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


def test_market_chart_session_phase_labels_and_eod_priority_after_1445(tmp_path: Path, monkeypatch):
    # Pure ICT time-bucket checks
    assert classify_session_phase("10:30", session_mode="live") == "PHIÊN SÁNG"
    assert classify_session_phase("11:35", session_mode="live") == "KẾT PHIÊN SÁNG"
    assert classify_session_phase("13:45", session_mode="live") == "PHIÊN CHIỀU"
    assert classify_session_phase("14:45", session_mode="live") == "KẾT PHIÊN"
    assert classify_session_phase("15:20", session_mode="live") == "KẾT PHIÊN"
    assert classify_session_phase("15:20", session_mode="eod") == "KẾT PHIÊN"
    assert classify_session_phase("invalid", session_mode="live") == "TRONG PHIÊN"

    icb_map = {"ACB": "Ngân hàng"}
    baseline = {"dates": ["2026-12-22"], "ticker_avg_vol": {"ACB": 1_000_000}, "market_prev_val_bn": 7000.0, "market_avg5_val_bn": 7000.0}
    stock_metrics = [{"code": "ACB", "pct_change": 1.0, "nm_volume": 1_500_000, "nm_value": 40e9, "weight_val": 40e9, "fg_net_val": 10e9, "fg_net_vol": 400_000, "is_ceiling": False}]

    for hhmm, mode, expected_phase in (
        ("10:30", "live", "PHIÊN SÁNG"),
        ("11:35", "live", "KẾT PHIÊN SÁNG"),
        ("13:45", "live", "PHIÊN CHIỀU"),
        ("14:45", "live", "KẾT PHIÊN"),
        ("15:20", "eod", "KẾT PHIÊN"),
    ):
        a = build_market_chart_analysis(
            session_mode=mode,
            trading_date="2026-12-23",
            as_of_time_vn=hhmm,
            vnindex={"close": 1605.59, "change": -14.0, "pct_change": -0.86},
            vn30={"close": 1700.28, "change": -11.79, "pct_change": -0.69},
            hose_nm_value_bn=6692.0,
            breadth={"advances": 88, "ceiling": 1, "declines": 219, "floor": 10, "nochanges": 63},
            stock_metrics=stock_metrics,
            icb_map=icb_map,
            baseline=baseline,
            foreign_total={"buy_val_bn": 1286.4, "sell_val_bn": 1516.1, "net_val_bn": -229.7},
        )
        assert a["session_phase"] == expected_phase
        commentary = format_market_commentary(a, {"brand_name": "AKIRA PARTNERS"})
        first_line = commentary.splitlines()[0]
        assert f"THỊ TRƯỜNG {expected_phase} 23/12/2026 ({hhmm})" in first_line
        if hhmm >= "13:00":
            assert "PHIÊN SÁNG" not in first_line
        if mode == "live" and hhmm == "14:45":
            assert a["session_label"] == "KẾT PHIÊN (14:45)"

    # Verify /help dropped legacy Treemap wording
    help_text = build_help_message({"brand_name": "AKIRA PARTNERS"})
    assert "Treemap khối ngoại" not in help_text
    assert "Top 8 khối ngoại" in help_text

    # After 14:45 in mode="auto": prioritize VNDirect EOD when complete for today, else fallback SSI labeled KẾT PHIÊN (14:45)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    (cache_dir / "icb_mapping.json").write_text(json.dumps({"mapping": icb_map}), encoding="utf-8")

    class _DummyCtx:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(market_chart, "now_vn", lambda: datetime(2026, 12, 23, 15, 3, tzinfo=VN_TZ))
    monkeypatch.setattr(market_chart, "today_vn", lambda *_a: "2026-12-23")
    monkeypatch.setattr(market_chart, "make_client", lambda: _DummyCtx())

    # Subcase A: VNDirect EOD ready (>= 200 stocks + foreigns) -> picks EOD without calling SSI
    eod_stocks_200 = [
        {"code": f"S{i:02d}" if i < 100 else f"T{i:02d}", "pctChange": 0.5, "nmVolume": 100_000, "nmValue": 5e9, "close": 20.0, "ceilingPrice": 21.4, "floorPrice": 18.6}
        for i in range(205)
    ]
    eod_stocks_200[0]["code"] = "ACB"

    def fake_vnd_ready(_client, path, params):
        if path == "/vnmarket_prices":
            return {
                "data": [
                    {"date": "2026-12-23", "code": "VNINDEX", "close": 1605.59, "change": -14.0, "pctChange": -0.86, "nmValue": 6692e9, "time": "15:00:00"},
                    {"date": "2026-12-23", "code": "VN30", "close": 1700.28, "change": -11.79, "pctChange": -0.69, "nmValue": 3200e9, "time": "15:00:00"},
                ]
            }
        if path == "/stock_prices":
            return {"data": eod_stocks_200}
        if path == "/foreigns":
            if "VNINDEX" in params.get("q", ""):
                return {"data": [{"buyVal": 1286.4e9, "sellVal": 1516.1e9, "netVal": -229.7e9}]}
            if "type:STOCK" in params.get("q", ""):
                return {"data": [{"code": "ACB", "type": "STOCK", "netVal": -50e9, "netVol": -2_000_000}]}
        return {"data": []}

    monkeypatch.setattr(market_chart, "get_json", fake_vnd_ready)
    monkeypatch.setattr(
        market_chart,
        "make_ssi_client",
        lambda: (_ for _ in ()).throw(AssertionError("Should not call SSI when VNDirect EOD is ready after 14:45")),
    )
    res_eod = market_chart.fetch_live_or_eod_analysis(mode="auto", cache_dir=cache_dir, output_dir=tmp_path)
    assert res_eod["session_mode"] == "eod"
    assert res_eod["session_phase"] == "KẾT PHIÊN"

    # Subcase B: VNDirect EOD not published yet for 2026-12-23 -> falls back to SSI live labeled KẾT PHIÊN (14:45)
    monkeypatch.setattr(market_chart, "get_json", lambda *_a, **_kw: {"data": []})
    monkeypatch.setattr(market_chart, "make_ssi_client", lambda: _DummyCtx())
    monkeypatch.setattr(
        market_chart,
        "fetch_ssi_midday_raw",
        lambda _ssi: (
            {"indexValue": 1605.59, "indexChange": -14.0, "indexChangePercent": -0.86, "allValue": 6692e9, "advances": 88, "declines": 219, "nochanges": 63, "ceiling": 1, "floor": 10, "time": "14:45:00", "tradingDate": "23/12/2026"},
            {"indexValue": 1700.28, "indexChange": -11.79, "indexChangePercent": -0.69},
            [{"stockSymbol": "ACB", "tradingDate": "23/12/2026", "priceChangePercent": -1.2, "nmTotalTradedQty": 2_000_000, "nmTotalTradedValue": 50e9, "buyForeignValue": 10e9, "sellForeignValue": 40e9, "buyForeignQtty": 400_000, "sellForeignQtty": 1_600_000, "matchedPrice": 25.0, "ceiling": 26.5}],
            [],
        ),
    )
    monkeypatch.setattr(
        market_chart,
        "build_midday_snapshot",
        lambda *_a, **_kw: {
            "as_of_time_vn": "14:45",
            "vnindex": {"close": 1605.59, "change": -14.0, "pct_change": -0.86},
            "vn30": {"close": 1700.28, "change": -11.79, "pct_change": -0.69},
            "hose_nm_value_bn": 6692.0,
            "breadth": {"advances": 88, "ceiling": 1, "declines": 219, "floor": 10, "nochanges": 63},
            "foreign": {"buy_val_bn": 10.0, "sell_val_bn": 40.0, "net_val_bn": -30.0},
        },
    )
    monkeypatch.setattr(market_chart, "fetch_intraday_15m_bars", lambda *_a, **_kw: {"bars": [], "vol_vs_prev_same_time_pct": -26.0, "vol_vs_avg5_same_time_pct": -23.2})
    res_ssi = market_chart.fetch_live_or_eod_analysis(mode="auto", cache_dir=cache_dir, output_dir=tmp_path)
    assert res_ssi["session_mode"] == "live"
    assert res_ssi["session_phase"] == "KẾT PHIÊN"
    assert res_ssi["session_label"] == "KẾT PHIÊN (14:45)"
    commentary_ssi = format_market_commentary(res_ssi, {"brand_name": "AKIRA PARTNERS"})
    assert "THỊ TRƯỜNG KẾT PHIÊN 23/12/2026 (14:45)" in commentary_ssi
    assert "PHIÊN SÁNG" not in commentary_ssi


def test_news_url_word_boundary_fomo_gemini_parser_fallback_and_caption_limit(tmp_path: Path, monkeypatch, capsys):
    brand = json.loads(Path("config/brand.json").read_text(encoding="utf-8"))
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    (cache_dir / "icb_mapping.json").write_text(json.dumps({"mapping": {"HPG": "Tài nguyên"}}), encoding="utf-8")

    # Word-boundary guard: "fomo" must NOT match "omo" into "Vĩ mô trong nước"
    fomo_article = {
        "title": "Tâm lý FOMO quay trở lại nhóm midcap sau hai tuần đi ngang",
        "source_name": "CafeF",
        "source_url": "https://cafef.vn/fomo-midcap.chn",
        "published_at": "2026-12-23T09:00:00+07:00",
        "lead": "Nhiều nhà đầu tư cá nhân FOMO mua đuổi trong phiên sáng.",
        "paragraphs": ["Tâm lý FOMO khiến thanh khoản biến động nhanh trong ngắn hạn."],
        "body_text": "Tâm lý FOMO khiến thanh khoản biến động nhanh trong ngắn hạn.",
        "key_facts": [],
    }
    res_fomo = analyze_article(fomo_article, cache_dir=cache_dir, use_llm=False)
    assert res_fomo["category"] == "Tin thị trường chung"
    assert "Trung tính / Thông tin nền" not in res_fomo["stance"]

    # Real standalone "OMO" DOES classify as Vĩ mô trong nước
    omo_article = {
        **fomo_article,
        "title": "NHNN hút ròng 12.000 tỷ đồng qua kênh OMO phiên đầu tuần",
        "lead": "Kênh OMO ghi nhận khối lượng đáo hạn lớn trong tuần.",
        "key_facts": ["NHNN hút ròng 12.000 tỷ đồng qua kênh OMO phiên đầu tuần."],
    }
    res_omo = analyze_article(omo_article, cache_dir=cache_dir, use_llm=False)
    assert res_omo["category"] == "Vĩ mô trong nước"

    # Gemini Interactions v1 `steps` parser (plain JSON + markdown fenced JSON + invalid)
    valid_payload = {
        "id": "int_1",
        "steps": [
            {"type": "thought", "summary": "thinking"},
            {
                "type": "model_output",
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "headline_tag": "Hút ròng thanh khoản",
                                "key_points": ["NHNN hút ròng 12.000 tỷ đồng qua kênh OMO."],
                                "market_impact": ["Nhóm ngân hàng và chứng khoán nhạy cảm với lãi suất liên ngân hàng."],
                                "watch_next": ["Theo dõi lãi suất qua đêm và lượng OMO đáo hạn các phiên tới."],
                            },
                            ensure_ascii=False,
                        ),
                    }
                ],
            },
        ],
    }
    parsed = parse_gemini_interaction_response(valid_payload)
    assert parsed is not None
    assert parsed["headline_tag"] == "Hút ròng thanh khoản"
    assert len(parsed["key_points"]) == 1

    fenced_payload = {
        "steps": [
            {
                "type": "model_output",
                "content": [{"type": "text", "text": "```json\n" + valid_payload["steps"][1]["content"][0]["text"] + "\n```"}],
            }
        ]
    }
    assert parse_gemini_interaction_response(fenced_payload) is not None
    assert parse_gemini_interaction_response({"steps": [{"type": "model_output", "content": [{"type": "text", "text": "not json"}]}]}) is None

    # Mock Gemini HTTP 200 success
    def ok_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("x-goog-api-key") == "SECRET_KEY_12345"
        assert "SECRET_KEY_12345" not in str(req.url)
        return httpx.Response(200, json=valid_payload)

    with httpx.Client(transport=httpx.MockTransport(ok_handler)) as mock_client:
        res_llm = analyze_article(
            omo_article,
            cache_dir=cache_dir,
            use_llm=True,
            gemini_api_key="SECRET_KEY_12345",
            gemini_client=mock_client,
        )
    assert res_llm["analysis_mode"] == "gemini"
    assert res_llm["fallback_notice"] is None
    assert res_llm["structured_analysis"]["headline_tag"] == "Hút ròng thanh khoản"

    # Mock Gemini HTTP 500 -> redacts API key in stderr log and falls back cleanly without polluting HTML card
    def err_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="Internal error echoing SECRET_KEY_99999 in trace")

    with httpx.Client(transport=httpx.MockTransport(err_handler)) as mock_err_client:
        res_err = analyze_article(
            omo_article,
            cache_dir=cache_dir,
            use_llm=True,
            gemini_api_key="SECRET_KEY_99999",
            gemini_client=mock_err_client,
        )
    err_logs = capsys.readouterr().err
    assert "HTTP 500" in err_logs
    assert "SECRET_KEY_99999" not in err_logs
    assert "[REDACTED]" in err_logs
    assert res_err["analysis_mode"] == "fallback"
    assert res_err["fallback_reason"] == "http_500"
    assert res_err["fallback_notice"] and "tạm gián đoạn" in res_err["fallback_notice"]

    # Missing GEMINI_API_KEY -> notice goes to caption ONLY, never to snap_card.html
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    res_nokey = analyze_article(omo_article, cache_dir=cache_dir, use_llm=True, gemini_api_key="")
    assert res_nokey["analysis_mode"] == "fallback"
    assert res_nokey["fallback_reason"] == "missing_key"
    assert "chưa cấu hình GEMINI_API_KEY" in (res_nokey["fallback_notice"] or "")

    html_nokey = render_snap_card_html(res_nokey, brand)
    assert "GEMINI_API_KEY" not in html_nokey
    assert "Chế độ tóm tắt nhanh" not in html_nokey
    assert "Trung tính / Thông tin nền" not in html_nokey
    assert "Số liệu cốt lõi từ bài" in html_nokey
    assert "<polyline" not in html_nokey

    cap_nokey = build_snap_caption(res_nokey, brand)
    assert "chưa cấu hình GEMINI_API_KEY" in cap_nokey
    assert len(cap_nokey) <= 900

    # Extremely long title + URL must ALWAYS be clamped to <= 900 chars
    huge_analysis = {
        **res_nokey,
        "title": "Tiêu đề siêu dài " * 80,
        "source_url": "https://cafef.vn/" + ("a" * 500) + ".chn",
    }
    huge_cap = build_snap_caption(huge_analysis, brand)
    assert len(huge_cap) <= 900


def test_news_url_60_session_svg_chart_ma20_guards_and_snap_card_hygiene(tmp_path: Path):
    brand = json.loads(Path("config/brand.json").read_text(encoding="utf-8"))
    cache_dir = tmp_path / "cache"
    prices_dir = cache_dir / "prices"
    prices_dir.mkdir(parents=True)
    (cache_dir / "icb_mapping.json").write_text(
        json.dumps({"mapping": {"AAA": "Hóa chất", "BBB": "Thép", "HPG": "Tài nguyên"}}),
        encoding="utf-8",
    )

    def _write_month(filename: str, rows: list[dict[str, object]]) -> None:
        with gzip.open(prices_dir / filename, "wt", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=["date", "code", "basic_price", "close", "ad_close", "nm_volume", "nm_value", "pct_change"])
            w.writeheader()
            w.writerows(rows)

    # AAA: only 3 sessions (< 5 -> chart hidden)
    # BBB: 12 sessions with out-of-order + duplicate date (5..19 -> price line rendered, MA20 skipped cleanly)
    # HPG: 70 sessions across 4 months (>= 60 -> slices 60 sessions + MA20 + 3M high/low)
    base_d = date(2026, 9, 1)
    by_month: dict[str, list[dict[str, object]]] = {}
    hpg_days = [base_d + timedelta(days=i) for i in range(110) if (base_d + timedelta(days=i)).weekday() < 5][:70]
    for idx, d in enumerate(hpg_days):
        px = round(24.0 + idx * 0.08 + (0.4 if idx % 5 == 0 else -0.1), 2)
        ym = d.strftime("%Y-%m")
        by_month.setdefault(ym, []).append(
            {
                "date": d.isoformat(),
                "code": "HPG",
                "basic_price": px,
                "close": px,
                "ad_close": px,
                "nm_volume": 10_000_000 + idx * 50_000,
                "nm_value": px * 1000 * 10_000_000,
                "pct_change": 1.25 if idx == len(hpg_days) - 1 else 0.2,
            }
        )

    # Add BBB (12 sessions, reversed order + duplicate date) & AAA (3 sessions) into latest month
    latest_ym = sorted(by_month.keys())[-1]
    for idx, d in enumerate(reversed(hpg_days[-12:])):
        px = round(15.0 + (11 - idx) * 0.15, 2)
        row = {"date": d.isoformat(), "code": "BBB", "basic_price": px, "close": px, "ad_close": px, "nm_volume": 500_000, "nm_value": 8e9, "pct_change": 0.5}
        by_month[latest_ym].append(row)
        if idx == 0:
            by_month[latest_ym].append(row)  # duplicate date must deduplicate
    for idx, d in enumerate(hpg_days[-3:]):
        by_month[latest_ym].append(
            {"date": d.isoformat(), "code": "AAA", "basic_price": 8.0, "close": 8.0 + idx * 0.1, "ad_close": 8.0 + idx * 0.1, "nm_volume": 200_000, "nm_value": 2e9, "pct_change": 0.5}
        )

    for ym, rows in by_month.items():
        _write_month(f"{ym}.csv.gz", rows)

    ctxs = {c["code"]: c for c in load_ticker_cache_context(["AAA", "BBB", "HPG"], cache_dir=cache_dir)}

    # < 5 sessions -> hide chart
    assert build_price_chart_svg_data(ctxs["AAA"]) is None

    # 5..19 sessions -> sorted ascending, deduped to 12, renders price polyline without MA20
    bbb_chart = build_price_chart_svg_data(ctxs["BBB"])
    assert bbb_chart is not None
    assert bbb_chart["session_count"] == 12
    assert bbb_chart["ma20"] is None
    assert bbb_chart["has_ma20"] is False
    assert bbb_chart["price_points"]
    bbb_article = {
        "title": "BBB công bố kế hoạch mở rộng dây chuyền sản xuất 500 tỷ đồng",
        "source_name": "Vietstock",
        "source_url": "https://vietstock.vn/bbb.htm",
        "published_at": "2026-12-23T08:00:00+07:00",
        "lead": "BBB đầu tư 500 tỷ đồng mở rộng công suất.",
        "paragraphs": ["BBB dự kiến giải ngân 500 tỷ đồng trong năm 2027."],
        "body_text": "BBB dự kiến giải ngân 500 tỷ đồng trong năm 2027.",
        "key_facts": ["BBB đầu tư 500 tỷ đồng mở rộng công suất."],
    }
    bbb_analysis = analyze_article(bbb_article, cache_dir=cache_dir, use_llm=False)
    bbb_html = render_snap_card_html(bbb_analysis, brand)
    assert "Chưa đủ 20 phiên" in bbb_html
    assert 'stroke-dasharray="5 4"' not in bbb_html
    assert "<polyline" in bbb_html

    # 70 sessions -> 60 plotted points + valid MA20 + 3M range + HTML hygiene & XSS escape
    hpg_chart = build_price_chart_svg_data(ctxs["HPG"])
    assert hpg_chart is not None
    assert hpg_chart["session_count"] == 60
    assert hpg_chart["has_ma20"] is True
    assert hpg_chart["ma20"] is not None
    assert "Diễn biến 60 phiên · chốt " in hpg_chart["chart_title"]

    xss_article = {
        "title": 'HPG: Lãi tăng 25% đạt 12.000 tỷ <script>alert("x")</script>',
        "source_name": "CafeF",
        "source_url": "https://cafef.vn/hpg-test.chn",
        "published_at": "2026-12-23T08:30:00+07:00",
        "lead": "Hòa Phát (HPG) ghi nhận lợi nhuận 12.000 tỷ đồng.",
        "paragraphs": ["Lợi nhuận sau thuế đạt 12.000 tỷ đồng, tăng 25%."],
        "body_text": "Lợi nhuận sau thuế đạt 12.000 tỷ đồng, tăng 25%.",
        "key_facts": ["Hòa Phát (HPG) ghi nhận lợi nhuận 12.000 tỷ đồng, tăng 25%."],
    }
    hpg_analysis = analyze_article(xss_article, cache_dir=cache_dir, use_llm=False)
    hpg_html = render_snap_card_html(hpg_analysis, brand)
    assert "<script>" not in hpg_html
    assert "&lt;script&gt;" in hpg_html
    assert "/*" not in hpg_html
    assert "<!--" not in hpg_html
    assert "GEMINI_API_KEY" not in hpg_html
    assert "Trung tính / Thông tin nền" not in hpg_html
    assert 'stroke-dasharray="5 4"' in hpg_html
    assert "Diễn biến 60 phiên · chốt " in hpg_html


def test_bot_snap_uses_llm_and_tempdir_while_news_and_addnews_skip_llm(tmp_path: Path, monkeypatch):
    llm_flags: list[tuple[str, bool]] = []
    sent_texts: list[str] = []
    sent_photos: list[tuple[Path, str]] = []
    captured_card_paths: list[Path] = []

    fake_article = {
        "title": "Giá vàng thế giới tăng 2% lên 3.650 USD/oz",
        "source_name": "CafeF",
        "source_url": "https://cafef.vn/gia-vang-the-gioi.chn",
        "published_at": "2026-12-23T08:00:00+07:00",
        "lead": "Giá vàng thế giới tăng 2% lên 3.650 USD/oz.",
        "paragraphs": ["Giá vàng tăng 2% trong phiên Mỹ."],
        "body_text": "Giá vàng tăng 2% trong phiên Mỹ.",
        "key_facts": ["Giá vàng thế giới tăng 2% lên 3.650 USD/oz."],
    }

    monkeypatch.setattr(bot_mod, "fetch_article", lambda _url: fake_article)

    def spy_analyze(article, *, use_llm=False, **_kw):
        llm_flags.append((article["source_url"], bool(use_llm)))
        return analyze_article(article, use_llm=False)

    def fake_render_png(_analysis, _brand, out_png: Path):
        out_png.write_bytes(b"\x89PNG\r\n\x1a\n")
        captured_card_paths.append(out_png)
        return out_png

    monkeypatch.setattr(bot_mod, "analyze_article", spy_analyze)
    monkeypatch.setattr(bot_mod, "render_snap_card_png", fake_render_png)
    monkeypatch.setattr(bot_mod, "save_custom_news_item", lambda _a: tmp_path / "custom.json")

    assert handle_command("news", "https://cafef.vn/gia-vang-the-gioi.chn", send_text_fn=sent_texts.append) == "sent_news"
    assert handle_command("addnews", "https://cafef.vn/gia-vang-the-gioi.chn", send_text_fn=sent_texts.append) == "sent_addnews"
    assert (
        handle_command(
            "snap",
            "https://cafef.vn/gia-vang-the-gioi.chn",
            send_text_fn=sent_texts.append,
            send_photo_fn=lambda p, c: sent_photos.append((p, c)),
        )
        == "sent_snap"
    )

    assert [flag for _, flag in llm_flags] == [False, False, True]
    assert len(sent_photos) == 1
    assert len(sent_photos[0][1]) <= 900
    # Temp directory containing rendered card PNG must be cleaned up automatically after send_photo_fn returns
    assert len(captured_card_paths) == 1
    assert not captured_card_paths[0].exists()
