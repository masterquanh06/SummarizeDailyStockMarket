from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest

from src.fetch import EodDataError, fetch_stock_prices_range, validate_daily_bundle
from src.main import load_last_sent_date, save_last_sent_date, should_skip_trading_date
from src.render import render_pages_index_html, render_report_html
from src.telegram import send_report_telegram, split_telegram_payload


def _valid_bundle_inputs(trading_date: str = "2026-12-18", prev_date: str = "2026-12-17"):
    indices = [
        {"code": "VNINDEX", "date": trading_date, "close": 1643.33, "change": -5.3, "pctChange": -0.32, "nmValue": 9_424e9},
        {"code": "VN30", "date": trading_date, "close": 1735.84, "change": -8.39, "pctChange": -0.48, "nmValue": 4_975e9},
        {"code": "VNMID", "date": trading_date, "close": 1737.44, "change": -13.25, "pctChange": -0.76, "nmValue": 3_554e9},
        {"code": "VNSML", "date": trading_date, "close": 1138.25, "change": -7.13, "pctChange": -0.62, "nmValue": 673e9},
        {"code": "VNINDEX", "date": prev_date, "close": 1648.63, "change": -8.97, "pctChange": -0.54, "nmValue": 7_268e9},
    ]
    stocks = [{"code": f"S{i:03d}", "date": trading_date, "close": 20.0, "adClose": 20.0, "nmValue": 10e9} for i in range(310)]
    fg_idx = [
        {"code": "VNINDEX", "type": "INDEX", "tradingDate": trading_date, "buyVal": 2000e9, "sellVal": 1892e9, "netVal": 108e9},
        {"code": "VNINDEX", "type": "INDEX", "tradingDate": prev_date, "buyVal": 1000e9, "sellVal": 1747e9, "netVal": -747e9},
    ]
    fg_stocks = [{"code": "ACB", "type": "STOCK", "tradingDate": trading_date, "netVal": 92e9}]
    ll = [{"code": f"S{i:03d}", "tradingDate": trading_date, "contributionScore": 0.01} for i in range(310)]
    return indices, stocks, fg_idx, fg_stocks, ll


def test_validator_catches_unit_mismatch_missing_index_and_date_drift():
    indices, stocks, fg_idx, fg_stocks, ll = _valid_bundle_inputs()
    ok = validate_daily_bundle(indices, stocks, fg_idx, fg_stocks, ll)
    assert ok["trading_date"] == "2026-12-18"

    # 1000x unit mismatch (nmValue in thousands instead of VND -> 9.42 bn < 1000 bn)
    bad_unit = [dict(r, nmValue=9_424e6) if r["code"] == "VNINDEX" and r["date"] == "2026-12-18" else r for r in indices]
    with pytest.raises(EodDataError, match="sanity range"):
        validate_daily_bundle(bad_unit, stocks, fg_idx, fg_stocks, ll)

    # Missing core index VNSML
    missing_vnsml = [r for r in indices if r["code"] != "VNSML"]
    with pytest.raises(EodDataError, match="Missing core indices"):
        validate_daily_bundle(missing_vnsml, stocks, fg_idx, fg_stocks, ll)

    # Unsynchronized leader_laggard date (still stuck on previous day)
    stale_ll = [dict(r, tradingDate="2026-12-17") for r in ll]
    with pytest.raises(EodDataError, match="Unsynchronized leader_laggard"):
        validate_daily_bundle(indices, stocks, fg_idx, fg_stocks, stale_ll)


def test_backfill_pagination_reads_all_pages_and_detects_truncation():
    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        if page == 1:
            return httpx.Response(200, json={"totalPages": 2, "totalElements": 3, "data": [{"code": "A"}, {"code": "B"}]})
        # Mirrors live VNDirect behavior where page 2 returns totalPages=None, totalElements=None
        return httpx.Response(200, json={"totalPages": None, "totalElements": None, "data": [{"code": "C"}]})

    with httpx.Client(base_url="https://mock.local", transport=httpx.MockTransport(handler)) as client:
        rows = fetch_stock_prices_range(client, "2026-11-01", "2026-11-30", page_size=2, backoff=(0.0,))
    assert [r["code"] for r in rows] == ["A", "B", "C"]

    def truncated_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"totalPages": 1, "totalElements": 5, "data": [{"code": "A"}]})

    with httpx.Client(base_url="https://mock.local", transport=httpx.MockTransport(truncated_handler)) as client:
        with pytest.raises(EodDataError, match="Truncated stock_prices"):
            fetch_stock_prices_range(client, "2026-11-01", "2026-11-30", backoff=(0.0,))


def test_holiday_duplicate_date_guard_and_state_file(tmp_path: Path):
    state_file = tmp_path / "last_sent.json"
    assert load_last_sent_date(state_file) is None
    assert should_skip_trading_date("2026-12-18", None) is False

    save_last_sent_date("2026-12-18", state_file)
    saved = load_last_sent_date(state_file)
    assert saved == "2026-12-18"
    # Holiday/weekend returns the previous trading day -> must skip cleanly (exit 0)
    assert should_skip_trading_date("2026-12-18", saved) is True
    assert should_skip_trading_date("2026-12-17", saved) is True
    # Next trading session -> must run
    assert should_skip_trading_date("2026-12-21", saved) is False
    # Explicit --force overrides duplicate guard
    assert should_skip_trading_date("2026-12-18", saved, force=True) is False


def test_html_escape_special_chars_and_no_css_js_comments():
    brand = json.loads(Path("config/brand.json").read_text(encoding="utf-8"))
    xss_brand = {**brand, "brand_name": 'AKIRA <script>"&\'test'}
    report = {
        "trading_date": "2026-12-18",
        "prev_trading_date": "2026-12-17",
        "indices": [
            {"code": "VNINDEX", "close": 1643.33, "change": -5.3, "pct_change": -0.32},
            {"code": "VN30", "close": 1735.84, "change": -8.39, "pct_change": -0.48},
            {"code": "VNMID", "close": 1737.44, "change": -13.25, "pct_change": -0.76},
            {"code": "VNSML", "close": 1138.25, "change": -7.13, "pct_change": -0.62},
        ],
        "hose_liquidity": {"nm_value_bn": 9424.4, "prev_nm_value_bn": 7268.5, "delta_bn": 2155.9, "pct_change": 29.66},
        "foreign": {"net_val_bn": 107.5, "prev_net_val_bn": -747.0, "buy_val_bn": 2388.4, "sell_val_bn": 2280.9, "top_buy": [], "top_sell": []},
        "index_impact": {
            "gainers": [{"sector": 'Xây dựng & "Vật liệu" <A>\'B', "score": 1.2, "tickers": [{"code": "CTD", "score": 1.2, "pct_change": 2.0}]}],
            "losers": [],
        },
        "liquidity_impact": {"increased": [], "decreased": []},
        "breakouts": {"total_count": 0, "sectors": []},
        "new_highs": [{"window": "5Y", "label": "5 năm", "total_count": 0, "tickers": []}],
        "new_lows": [{"window": "5Y", "label": "5 năm", "total_count": 0, "tickers": []}],
    }

    html = render_report_html(report, xss_brand)
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert "&#34;" in html or "&quot;" in html
    assert "&#39;" in html
    assert "Xây dựng &amp; &#34;Vật liệu&#34; &lt;A&gt;&#39;B" in html
    assert "/*" not in html
    assert "<!--" not in html
    style_block = re.search(r"<style>(.*?)</style>", html, re.S)
    assert style_block and "/*" not in style_block.group(1)

    idx_html = render_pages_index_html(xss_brand, "2026-12-18", ["2026-12-18", "2026-12-17"])
    assert "<script>" not in idx_html
    assert "&lt;script&gt;" in idx_html
    assert "/*" not in idx_html


def test_telegram_1024_char_split_and_mock_http_dispatch(tmp_path: Path):
    short_caption = "AKIRA PARTNERS | Ngắn gọn dưới 1024 ký tự."
    p_cap, extras = split_telegram_payload(short_caption)
    assert p_cap == short_caption
    assert extras == []

    long_lines = [f"Dòng nhận định số {i:02d}: VNINDEX diễn biến tích cực với thanh khoản cải thiện rõ rệt." for i in range(30)]
    long_caption = "\n".join(long_lines)
    assert len(long_caption) > 1024
    p_cap2, extras2 = split_telegram_payload(long_caption)
    assert len(p_cap2) <= 1024
    assert len(extras2) >= 1
    assert all(len(m) <= 4096 for m in extras2)
    assert "\n".join([p_cap2] + extras2) == long_caption

    # Degenerate single line > 1024 chars without line breaks
    giant_line = "A" * 1500
    p_cap3, extras3 = split_telegram_payload(giant_line)
    assert len(p_cap3) == 1024
    assert extras3 == ["A" * 476]

    # Mock HTTP dispatch verifies sendPhoto + sendMessage sequence
    dummy_png = tmp_path / "latest.png"
    dummy_png.write_bytes(b"\x89PNG\r\n\x1a\n")
    calls: list[str] = []

    def tg_handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(calls)}})

    with httpx.Client(transport=httpx.MockTransport(tg_handler)) as client:
        send_report_telegram(dummy_png, long_caption, bot_token="TEST_TOKEN", chat_id="12345", client=client)
    assert calls == ["/botTEST_TOKEN/sendPhoto", "/botTEST_TOKEN/sendMessage"]

    with pytest.raises(ValueError, match="TELEGRAM_BOT_TOKEN"):
        send_report_telegram(dummy_png, short_caption, bot_token="", chat_id="")


def test_cmd_run_state_order_dry_run_holiday_skip_and_telegram_failure(tmp_path: Path, monkeypatch):
    import src.main as main_mod

    state_file = tmp_path / "state" / "last_sent.json"
    docs_dir = tmp_path / "docs"
    out_dir = tmp_path / "output"
    cache_dir = tmp_path / "cache"
    brand_path = Path("config/brand.json")

    class _DummyCtx:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    indices, stocks, fg_idx, fg_stocks, ll = _valid_bundle_inputs("2026-12-18", "2026-12-17")
    bundle = validate_daily_bundle(indices, stocks, fg_idx, fg_stocks, ll)

    monkeypatch.setattr(main_mod, "make_client", lambda: _DummyCtx())
    monkeypatch.setattr(main_mod, "fetch_latest_trading_date", lambda c: "2026-12-18")
    monkeypatch.setattr(main_mod, "fetch_daily_bundle", lambda c, target_date=None: bundle)
    monkeypatch.setattr(main_mod, "fetch_icb_mapping", lambda c: {s["code"]: "Ngân hàng" for s in stocks})
    monkeypatch.setattr(main_mod, "fetch_ticker_price_on_date", lambda c, code, d: None)

    def fake_render_png(html: str, out_png: Path) -> Path:
        out_png.parent.mkdir(parents=True, exist_ok=True)
        out_png.write_bytes(b"\x89PNG\r\n\x1a\n")
        return out_png

    monkeypatch.setattr(main_mod, "render_png", fake_render_png)

    # 1. --dry-run must render artifacts but NEVER create/overwrite state/last_sent.json
    rc = main_mod.cmd_run(
        dry_run=True,
        send_telegram=True,
        brand_path=brand_path,
        cache_dir=cache_dir,
        state_path=state_file,
        docs_dir=docs_dir,
        output_dir=out_dir,
    )
    assert rc == 0
    assert (docs_dir / "latest.png").exists()
    assert not state_file.exists()

    # 2. Failed Telegram send must NOT persist state/last_sent.json
    def boom_telegram(*args, **kwargs):
        raise RuntimeError("telegram timeout")

    monkeypatch.setattr(main_mod, "send_report_telegram", boom_telegram)
    with pytest.raises(RuntimeError, match="telegram timeout"):
        main_mod.cmd_run(
            dry_run=False,
            send_telegram=True,
            brand_path=brand_path,
            cache_dir=cache_dir,
            state_path=state_file,
            docs_dir=docs_dir,
            output_dir=out_dir,
        )
    assert not state_file.exists()

    # 3. Successful non-dry-run persists state; immediate repeat run skips with exit 0
    monkeypatch.setattr(main_mod, "send_report_telegram", lambda *a, **kw: [{"ok": True}])
    rc_ok = main_mod.cmd_run(
        dry_run=False,
        send_telegram=True,
        brand_path=brand_path,
        cache_dir=cache_dir,
        state_path=state_file,
        docs_dir=docs_dir,
        output_dir=out_dir,
    )
    assert rc_ok == 0
    assert load_last_sent_date(state_file) == "2026-12-18"

    called_fetch_bundle = False

    def fail_if_called(*args, **kwargs):
        nonlocal called_fetch_bundle
        called_fetch_bundle = True
        raise AssertionError("Should skip on duplicate trading date")

    monkeypatch.setattr(main_mod, "fetch_daily_bundle", fail_if_called)
    rc_skip = main_mod.cmd_run(
        dry_run=False,
        send_telegram=True,
        brand_path=brand_path,
        cache_dir=cache_dir,
        state_path=state_file,
        docs_dir=docs_dir,
        output_dir=out_dir,
    )
    assert rc_skip == 0
    assert called_fetch_bundle is False

