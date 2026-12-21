from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

import src.midday as midday
from src.midday import (
    VN_TZ,
    MiddayDataError,
    MiddaySessionNotReady,
    build_midday_snapshot,
    epoch_ms_to_vn_datetime,
    fetch_ssi_midday_raw,
    format_midday_message,
    load_last_midday_date,
    today_vn,
)
from src.telegram import send_text_telegram

REAL_SSI_TS_2026_12_18_MS = 1797581105033  # 2026-12-18T15:05:05.033+07:00
REAL_SSI_VN30_TS_2026_12_18_MS = 1797581105015


def _sample_ssi_session(
    trading_date_yyyymmdd: str = "20261218",
    vni_ts_ms: int = REAL_SSI_TS_2026_12_18_MS,
    vn30_ts_ms: int = REAL_SSI_VN30_TS_2026_12_18_MS,
):
    vnindex = {
        "indexId": "VNINDEX",
        "indexValue": 1643.33,
        "prevIndexValue": 1648.63,
        "change": -5.3,
        "changePercent": -0.32,
        "totalValue": 9_424_434_581_210,
        "advances": 127,
        "ceiling": 7,
        "declines": 199,
        "floor": 4,
        "nochanges": 46,
        "time": vni_ts_ms,
    }
    vn30 = {
        "indexId": "VN30",
        "indexValue": 1735.84,
        "prevIndexValue": 1744.23,
        "change": -8.39,
        "changePercent": -0.48,
        "totalValue": 4_975_858_396_850,
        "time": vn30_ts_ms,
    }
    stocks = [
        {"stockSymbol": "ACB", "tradingDate": trading_date_yyyymmdd, "buyForeignValue": 100.0e9, "sellForeignValue": 7.2e9},
        {"stockSymbol": "VHM", "tradingDate": trading_date_yyyymmdd, "buyForeignValue": 90.0e9, "sellForeignValue": 6.0e9},
        {"stockSymbol": "HPG", "tradingDate": trading_date_yyyymmdd, "buyForeignValue": 80.0e9, "sellForeignValue": 3.8e9},
        {"stockSymbol": "BID", "tradingDate": trading_date_yyyymmdd, "buyForeignValue": 152.1e9, "sellForeignValue": 0.0},
        {"stockSymbol": "VIC", "tradingDate": trading_date_yyyymmdd, "buyForeignValue": 10.0e9, "sellForeignValue": 151.6e9},
        {"stockSymbol": "MBB", "tradingDate": trading_date_yyyymmdd, "buyForeignValue": 5.0e9, "sellForeignValue": 87.9e9},
        {"stockSymbol": "TCB", "tradingDate": trading_date_yyyymmdd, "buyForeignValue": 2.0e9, "sellForeignValue": 74.1e9},
    ]
    # Add neutral fillers so stock count >= 300 without changing foreign totals.
    for i in range(300):
        stocks.append(
            {
                "stockSymbol": f"S{i:03d}",
                "tradingDate": trading_date_yyyymmdd,
                "buyForeignValue": 0.0,
                "sellForeignValue": 0.0,
            }
        )
    etfs = [
        {"stockSymbol": "FUESSV30", "tradingDate": trading_date_yyyymmdd, "buyForeignValue": 0.36e9, "sellForeignValue": 1.0e9},
    ]
    return vnindex, vn30, stocks, etfs


def test_explicit_utc_plus_7_conversion_with_real_2026_12_18_timestamp_across_timezones(monkeypatch):
    orig_tz = os.environ.get("TZ")
    try:
        for tz_name in ("UTC", "America/New_York", "Asia/Tokyo", "Asia/Ho_Chi_Minh"):
            monkeypatch.setenv("TZ", tz_name)
            if hasattr(time, "tzset"):
                time.tzset()

            dt_vn = epoch_ms_to_vn_datetime(REAL_SSI_TS_2026_12_18_MS)
            assert dt_vn is not None
            assert dt_vn.tzinfo == VN_TZ
            assert dt_vn.utcoffset().total_seconds() == 7 * 3600
            assert dt_vn.date().isoformat() == "2026-12-18"
            assert dt_vn.strftime("%H:%M:%S") == "15:05:05"

            # now_vn() itself must always be explicit UTC+7 regardless of host TZ.
            cur_vn = midday.now_vn()
            assert cur_vn.tzinfo == VN_TZ
            assert cur_vn.utcoffset().total_seconds() == 7 * 3600

            # End-to-end snapshot date & HH:MM formatting under every host TZ.
            vni_s, vn30_s, stocks_s, etfs_s = _sample_ssi_session()
            snap_tz = build_midday_snapshot(vni_s, vn30_s, stocks_s, etfs_s, expected_date="2026-12-18")
            assert snap_tz["trading_date"] == "2026-12-18"
            assert snap_tz["as_of_time_vn"] == "15:05"

            # 2026-12-18 17:30 UTC is already 2026-12-19 00:30 UTC+7 in Vietnam.
            assert today_vn(lambda: datetime(2026, 12, 18, 17, 30, tzinfo=timezone.utc)) == "2026-12-19"
            # 2026-12-18 04:35 UTC is 2026-12-18 11:35 UTC+7 in Vietnam.
            assert today_vn(lambda: datetime(2026, 12, 18, 4, 35, tzinfo=timezone.utc)) == "2026-12-18"

        # Out-of-range epoch ms must return None cleanly instead of raising OSError/OverflowError.
        assert epoch_ms_to_vn_datetime(1e20) is None
        assert epoch_ms_to_vn_datetime(-1) is None
        assert epoch_ms_to_vn_datetime(float("nan")) is None
    finally:
        if orig_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = orig_tz
        if hasattr(time, "tzset"):
            time.tzset()


def test_build_midday_snapshot_units_dedup_and_sanity_checks():
    vnindex, vn30, stocks, etfs = _sample_ssi_session()
    # Adjust BID to 75.1 bn so total stocks+etfs net matches real 2026-12-18 (+107.9 bn) and top 3 buy is ACB, VHM, HPG
    stocks[3]["buyForeignValue"] = 75.1e9
    stocks.append({"stockSymbol": "FPT", "tradingDate": "20261218", "buyForeignValue": 77.0e9, "sellForeignValue": 0.0})
    # Make FPT 66.4 bn so top 3 buy stays ACB (92.8), VHM (84.0), HPG (76.2), and add matching balance
    stocks[-1]["buyForeignValue"] = 66.4e9
    stocks.append({"stockSymbol": "SSI", "tradingDate": "20261218", "buyForeignValue": 10.6e9, "sellForeignValue": 0.0})

    # Duplicate ACB in etfs list must not be double-counted
    etfs_with_dup = etfs + [dict(stocks[0])]

    snap = build_midday_snapshot(vnindex, vn30, stocks, etfs_with_dup, expected_date="2026-12-18")
    assert snap["trading_date"] == "2026-12-18"
    assert snap["display_date"] == "18/12/2026"
    assert snap["as_of_time_vn"] == "15:05"
    assert snap["hose_nm_value_bn"] == 9424.4
    assert snap["foreign"]["net_val_bn"] == 107.9
    assert [x["code"] for x in snap["foreign"]["top_buy"]] == ["ACB", "VHM", "HPG"]
    assert [x["code"] for x in snap["foreign"]["top_sell"]] == ["VIC", "MBB", "TCB"]
    assert snap["breadth"] == {"advances": 127, "ceiling": 7, "declines": 199, "floor": 4, "nochanges": 46}

    # Unit mismatch (1000x too large) must raise MiddayDataError
    bad_vni = {**vnindex, "totalValue": 9_424_434_581_210_000}
    with pytest.raises(MiddayDataError, match="sanity range"):
        build_midday_snapshot(bad_vni, vn30, stocks, etfs, expected_date="2026-12-18")

    # Truncated HOSE stock list on an active session must raise MiddayDataError
    with pytest.raises(MiddayDataError, match="Insufficient HOSE stock rows"):
        build_midday_snapshot(vnindex, vn30, stocks[:10], etfs, expected_date="2026-12-18")


def test_holiday_preopen_stale_date_and_zero_liquidity_raise_not_ready():
    vnindex, vn30, stocks, etfs = _sample_ssi_session()

    # 1. Holiday / weekend: SSI still shows 2026-12-18 when expecting 2026-12-21
    with pytest.raises(MiddaySessionNotReady, match="index timestamps"):
        build_midday_snapshot(vnindex, vn30, stocks, etfs, expected_date="2026-12-21")

    # 2. Stale VN30 timestamp while VNINDEX is today
    stale_vn30 = {**vn30, "time": REAL_SSI_VN30_TS_2026_12_18_MS - 86_400_000}
    with pytest.raises(MiddaySessionNotReady, match="index timestamps"):
        build_midday_snapshot(vnindex, stale_vn30, stocks, etfs, expected_date="2026-12-18")

    # 3. Unsynchronized stock tradingDate
    stale_stocks = [{**r, "tradingDate": "20261217"} for r in stocks]
    with pytest.raises(MiddaySessionNotReady, match="HOSE stock tradingDate"):
        build_midday_snapshot(vnindex, vn30, stale_stocks, etfs, expected_date="2026-12-18")

    # 4. Unsynchronized ETF tradingDate
    stale_etfs = [{**r, "tradingDate": "20261217"} for r in etfs]
    with pytest.raises(MiddaySessionNotReady, match="HOSE ETF tradingDate"):
        build_midday_snapshot(vnindex, vn30, stocks, stale_etfs, expected_date="2026-12-18")

    # 5. Live PRE-OPEN payload (missing totalValue/advances/declines/nochanges)
    preopen_vni = {
        "indexId": "VNINDEX",
        "indexValue": 1643.33,
        "prevIndexValue": 1643.33,
        "time": REAL_SSI_TS_2026_12_18_MS,
    }
    with pytest.raises(MiddaySessionNotReady, match="totalValue"):
        build_midday_snapshot(preopen_vni, vn30, stocks, etfs, expected_date="2026-12-18")

    # 6. Explicit totalValue == 0 (before market open)
    zero_liq_vni = {**vnindex, "totalValue": 0}
    with pytest.raises(MiddaySessionNotReady, match="totalValue"):
        build_midday_snapshot(zero_liq_vni, vn30, stocks, etfs, expected_date="2026-12-18")

    # 7. Inactive indexValue == 0
    zero_idx_vni = {**vnindex, "indexValue": 0}
    with pytest.raises(MiddaySessionNotReady, match="inactive index values"):
        build_midday_snapshot(zero_idx_vni, vn30, stocks, etfs, expected_date="2026-12-18")


def test_format_midday_message_exact_5_lines_and_foreign_sign_edge_cases():
    brand = {"brand_name": "AKIRA PARTNERS"}
    vnindex, vn30, stocks, etfs = _sample_ssi_session()
    stocks[3]["buyForeignValue"] = 75.1e9
    stocks.append({"stockSymbol": "FPT", "tradingDate": "20261218", "buyForeignValue": 66.4e9, "sellForeignValue": 0.0})
    stocks.append({"stockSymbol": "SSI", "tradingDate": "20261218", "buyForeignValue": 10.6e9, "sellForeignValue": 0.0})

    snap = build_midday_snapshot(vnindex, vn30, stocks, etfs, expected_date="2026-12-18")
    msg = format_midday_message(snap, brand)
    lines = msg.splitlines()
    assert len(lines) == 5
    assert lines[0] == "AKIRA PARTNERS | KẾT PHIÊN SÁNG 18/12/2026 (15:05)"
    assert lines[1] == "• VNINDEX: 1,643.33 (-5.30 / -0.32%) | VN30: 1,735.84 (-8.39 / -0.48%)"
    assert lines[2] == "• GTGD khớp lệnh HOSE: 9,424.4 tỷ"
    assert lines[3] == "• Khối ngoại: Mua ròng +107.9 tỷ (Mua: ACB, VHM, HPG | Bán: VIC, MBB, TCB)"
    assert lines[4] == "• Độ rộng HOSE: 127 tăng (7 trần) · 199 giảm (4 sàn) · 46 tham chiếu"
    assert "Kéo/Đè" not in msg
    assert "+-" not in msg
    assert "--" not in msg

    # Case 2: Net sell & no positive buyers -> Mua: — and "Bán ròng -X.X tỷ" (no "+-")
    all_sell_stocks = [
        {"stockSymbol": "VIC", "tradingDate": "20261218", "buyForeignValue": 0.0, "sellForeignValue": 141.6e9},
        {"stockSymbol": "MBB", "tradingDate": "20261218", "buyForeignValue": 0.0, "sellForeignValue": 82.9e9},
        {"stockSymbol": "FLAT", "tradingDate": "20261218", "buyForeignValue": 10.0e9, "sellForeignValue": 10.0e9},
    ]
    snap_sell = build_midday_snapshot(vnindex, vn30, all_sell_stocks, [], expected_date="2026-12-18", min_stock_count=1)
    assert snap_sell["foreign"]["top_buy"] == []
    assert [x["code"] for x in snap_sell["foreign"]["top_sell"]] == ["VIC", "MBB"]
    msg_sell = format_midday_message(snap_sell, brand)
    assert len(msg_sell.splitlines()) == 5
    assert "• Khối ngoại: Bán ròng -224.5 tỷ (Mua: — | Bán: VIC, MBB)" in msg_sell
    assert "+-" not in msg_sell
    assert "--" not in msg_sell

    # Case 3: Net buy & no sellers -> Bán: —
    all_buy_stocks = [
        {"stockSymbol": "ACB", "tradingDate": "20261218", "buyForeignValue": 50.0e9, "sellForeignValue": 0.0},
        {"stockSymbol": "ZERO", "tradingDate": "20261218", "buyForeignValue": 0.0, "sellForeignValue": 0.0},
    ]
    snap_buy = build_midday_snapshot(vnindex, vn30, all_buy_stocks, [], expected_date="2026-12-18", min_stock_count=1)
    msg_buy = format_midday_message(snap_buy, brand)
    assert "• Khối ngoại: Mua ròng +50.0 tỷ (Mua: ACB | Bán: —)" in msg_buy

    # Case 4: Balanced foreign (exact 0 and tiny -0.02 rounding to -0.0) -> "Cân bằng 0.0 tỷ", never "-0.0" or "+-"
    tiny_neg_stocks = [
        {"stockSymbol": "AAA", "tradingDate": "20261218", "buyForeignValue": 0.0, "sellForeignValue": 0.02e9},
    ]
    snap_bal = build_midday_snapshot(
        {**vnindex, "change": -0.001, "changePercent": -0.001},
        {**vn30, "change": 0.0, "changePercent": 0.0},
        tiny_neg_stocks,
        [],
        expected_date="2026-12-18",
        min_stock_count=1,
    )
    msg_bal = format_midday_message(snap_bal, brand)
    assert "• VNINDEX: 1,643.33 (0.00 / 0.00%) | VN30: 1,735.84 (0.00 / 0.00%)" in msg_bal
    assert "• Khối ngoại: Cân bằng 0.0 tỷ (Mua: — | Bán: AAA)" in msg_bal
    assert "-0.0" not in msg_bal
    assert "+-" not in msg_bal

    # Case 5: Zero foreign everywhere -> both top lists show "—"
    zero_stocks = [{"stockSymbol": "AAA", "tradingDate": "20261218", "buyForeignValue": 0.0, "sellForeignValue": 0.0}]
    snap_zero = build_midday_snapshot(vnindex, vn30, zero_stocks, [], expected_date="2026-12-18", min_stock_count=1)
    msg_zero = format_midday_message(snap_zero, brand)
    assert "• Khối ngoại: Cân bằng 0.0 tỷ (Mua: — | Bán: —)" in msg_zero


def test_as_of_with_send_telegram_fails_immediately_without_network(monkeypatch):
    def fail_if_called(*_a, **_kw):
        raise AssertionError("Should not touch SSI or Telegram when --as-of and --send-telegram are combined")

    monkeypatch.setattr(midday, "make_ssi_client", fail_if_called)
    monkeypatch.setattr(midday, "send_text_telegram", fail_if_called)

    with pytest.raises(ValueError, match="--as-of cannot be combined with --send-telegram"):
        midday.cmd_midday(as_of="2026-12-18", send_telegram=True, dry_run=False)

    with pytest.raises(ValueError, match="--as-of cannot be combined with --send-telegram"):
        midday.cmd_midday(as_of="2026-12-18", send_telegram=True, dry_run=True)

    with pytest.raises(SystemExit) as exc_info:
        midday.main(["--as-of", "2026-12-18", "--send-telegram"])
    assert exc_info.value.code == 2

    with pytest.raises(SystemExit) as bad_date_exc:
        midday.main(["--as-of", "not-a-date", "--dry-run"])
    assert bad_date_exc.value.code == 2

    # Non-YYYY-MM-DD ISO forms must also be rejected cleanly by CLI --as-of
    for non_strict in ("20261218", "2026-W51-5"):
        with pytest.raises(SystemExit) as non_strict_exc:
            midday.main(["--as-of", non_strict, "--dry-run"])
        assert non_strict_exc.value.code == 2


def test_send_text_telegram_mock_http_chunking_and_validation():
    sent_payloads: list[dict] = []

    def tg_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/botTEST_TOKEN/sendMessage"
        body = request.read().decode("utf-8")
        import json

        sent_payloads.append(json.loads(body))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(sent_payloads)}})

    short_msg = "AKIRA PARTNERS | KẾT PHIÊN SÁNG 18/12/2026 (11:30)"
    with httpx.Client(transport=httpx.MockTransport(tg_handler)) as client:
        res = send_text_telegram(short_msg, bot_token="TEST_TOKEN", chat_id="999", client=client)
    assert len(res) == 1
    assert sent_payloads == [{"chat_id": "999", "text": short_msg, "disable_web_page_preview": True}]

    # Multi-chunk text (> 4096 chars)
    sent_payloads.clear()
    long_msg = "\n".join(f"Line {i:03d}: " + "X" * 80 for i in range(60))
    assert len(long_msg) > 4096
    with httpx.Client(transport=httpx.MockTransport(tg_handler)) as client:
        res2 = send_text_telegram(long_msg, bot_token="TEST_TOKEN", chat_id="999", client=client)
    assert len(res2) >= 2
    assert all(len(p["text"]) <= 4096 for p in sent_payloads)
    assert "\n".join(p["text"] for p in sent_payloads) == long_msg

    # Error paths
    with pytest.raises(ValueError, match="TELEGRAM_BOT_TOKEN"):
        send_text_telegram(short_msg, bot_token="", chat_id="")
    with pytest.raises(ValueError, match="TELEGRAM_BOT_TOKEN"):
        send_text_telegram(short_msg, bot_token="   ", chat_id="   ")
    with pytest.raises(ValueError, match="empty"):
        send_text_telegram("   ", bot_token="TEST_TOKEN", chat_id="999")

    def fail_ok_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": False, "description": "Bad Request"})

    with httpx.Client(transport=httpx.MockTransport(fail_ok_handler)) as client:
        with pytest.raises(RuntimeError, match="sendMessage failed"):
            send_text_telegram(short_msg, bot_token="TEST_TOKEN", chat_id="999", client=client)


def test_fetch_ssi_midday_raw_uses_only_ssi_endpoints_and_retries():
    vnindex, vn30, stocks, etfs = _sample_ssi_session()
    seen_paths: list[str] = []
    attempts = {"vnindex": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "iboard-query.ssi.com.vn"
        seen_paths.append(request.url.path)
        if request.url.path == "/exchange-index/VNINDEX":
            attempts["vnindex"] += 1
            if attempts["vnindex"] == 1:
                return httpx.Response(503, text="temporary error")
            return httpx.Response(200, json={"code": "SUCCESS", "data": vnindex})
        if request.url.path == "/exchange-index/VN30":
            return httpx.Response(200, json={"code": "SUCCESS", "data": vn30})
        if request.url.path == "/stock/exchange/hose":
            return httpx.Response(200, json={"code": "SUCCESS", "data": stocks})
        if request.url.path == "/stock/type/e/hose":
            return httpx.Response(200, json={"code": "SUCCESS", "data": etfs})
        return httpx.Response(404)

    with httpx.Client(
        base_url="https://iboard-query.ssi.com.vn",
        transport=httpx.MockTransport(handler),
    ) as client:
        out = fetch_ssi_midday_raw(client, max_retries=2, backoff=(0.0,))

    assert out[0]["indexId"] == "VNINDEX"
    assert out[1]["indexId"] == "VN30"
    assert len(out[2]) == len(stocks)
    assert len(out[3]) == len(etfs)
    assert seen_paths == [
        "/exchange-index/VNINDEX",
        "/exchange-index/VNINDEX",
        "/exchange-index/VN30",
        "/stock/exchange/hose",
        "/stock/type/e/hose",
    ]


def test_cmd_midday_state_order_dry_run_holiday_skip_and_force(tmp_path: Path, monkeypatch, capsys):
    vnindex, vn30, stocks, etfs = _sample_ssi_session()
    state_file = tmp_path / "state" / "last_midday_sent.json"
    brand_path = Path("config/brand.json")

    class _DummyCtx:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(midday, "make_ssi_client", lambda: _DummyCtx())
    monkeypatch.setattr(midday, "fetch_ssi_midday_raw", lambda _c: (vnindex, vn30, stocks, etfs))

    sent_messages: list[str] = []
    monkeypatch.setattr(midday, "send_text_telegram", lambda text: sent_messages.append(text))

    fixed_now = lambda: datetime(2026, 12, 18, 11, 35, tzinfo=VN_TZ)

    # 1. --dry-run prints 5 lines, never sends Telegram, never writes state
    rc_dry = midday.cmd_midday(
        dry_run=True,
        send_telegram=False,
        now_fn=fixed_now,
        brand_path=brand_path,
        state_path=state_file,
    )
    assert rc_dry == 0
    assert sent_messages == []
    assert not state_file.exists()
    out_dry = capsys.readouterr().out
    assert "AKIRA PARTNERS | KẾT PHIÊN SÁNG 18/12/2026 (15:05)" in out_dry

    # 1b. Preview run without --send-telegram and without --dry-run must NOT poison state
    rc_preview = midday.cmd_midday(
        dry_run=False,
        send_telegram=False,
        now_fn=fixed_now,
        brand_path=brand_path,
        state_path=state_file,
    )
    assert rc_preview == 0
    assert sent_messages == []
    assert not state_file.exists()
    out_preview = capsys.readouterr().out
    assert "[preview] Telegram not enabled; state file not modified." in out_preview

    # 2. --dry-run --as-of 2026-12-18 prints 5 lines and never touches state
    rc_asof = midday.cmd_midday(
        dry_run=True,
        as_of="2026-12-18",
        now_fn=lambda: datetime(2026, 12, 21, 7, 30, tzinfo=VN_TZ),
        brand_path=brand_path,
        state_path=state_file,
    )
    assert rc_asof == 0
    assert not state_file.exists()
    assert sent_messages == []

    # 3. Holiday / non-matching date exits 0, never sends Telegram, never creates state
    rc_holiday = midday.cmd_midday(
        dry_run=False,
        send_telegram=True,
        now_fn=lambda: datetime(2026, 12, 21, 11, 35, tzinfo=VN_TZ),
        brand_path=brand_path,
        state_path=state_file,
    )
    assert rc_holiday == 0
    assert sent_messages == []
    assert not state_file.exists()

    # 4. Telegram failure must NOT persist state
    def boom_tg(_text: str):
        raise RuntimeError("telegram network error")

    monkeypatch.setattr(midday, "send_text_telegram", boom_tg)
    with pytest.raises(RuntimeError, match="telegram network error"):
        midday.cmd_midday(
            dry_run=False,
            send_telegram=True,
            now_fn=fixed_now,
            brand_path=brand_path,
            state_path=state_file,
        )
    assert not state_file.exists()

    # 5. Successful --send-telegram sends 5-line text and persists state/last_midday_sent.json
    monkeypatch.setattr(midday, "send_text_telegram", lambda text: sent_messages.append(text))
    rc_ok = midday.cmd_midday(
        dry_run=False,
        send_telegram=True,
        now_fn=fixed_now,
        brand_path=brand_path,
        state_path=state_file,
    )
    assert rc_ok == 0
    assert len(sent_messages) == 1
    assert len(sent_messages[0].splitlines()) == 5
    assert load_last_midday_date(state_file) == "2026-12-18"

    # 6. Duplicate run on same date skips cleanly BEFORE fetching SSI
    monkeypatch.setattr(
        midday,
        "fetch_ssi_midday_raw",
        lambda _c: (_ for _ in ()).throw(AssertionError("Should skip before calling SSI")),
    )
    rc_dup = midday.cmd_midday(
        dry_run=False,
        send_telegram=True,
        now_fn=fixed_now,
        brand_path=brand_path,
        state_path=state_file,
    )
    assert rc_dup == 0
    assert len(sent_messages) == 1

    # 7. --force overrides duplicate-date guard
    monkeypatch.setattr(midday, "fetch_ssi_midday_raw", lambda _c: (vnindex, vn30, stocks, etfs))
    rc_force = midday.cmd_midday(
        dry_run=False,
        force=True,
        send_telegram=True,
        now_fn=fixed_now,
        brand_path=brand_path,
        state_path=state_file,
    )
    assert rc_force == 0
    assert len(sent_messages) == 2


def test_build_snapshot_robustness_stray_halted_rows_and_sanity_guards():
    vnindex, vn30, stocks, etfs = _sample_ssi_session()

    # 1. Single halted stock with null/stale tradingDate out of 308 must NOT break the alert
    #    and its stale foreign value must be excluded from aggregation.
    baseline = build_midday_snapshot(vnindex, vn30, stocks, etfs, expected_date="2026-12-18")
    stocks_plus_halted = stocks + [
        {"stockSymbol": "HALT1", "tradingDate": None, "buyForeignValue": 999e9, "sellForeignValue": 0.0},
        {"stockSymbol": "OLD1", "tradingDate": "20261210", "buyForeignValue": 0.0, "sellForeignValue": 888e9},
    ]
    snap_resilient = build_midday_snapshot(vnindex, vn30, stocks_plus_halted, etfs, expected_date="2026-12-18")
    assert snap_resilient["foreign"]["net_val_bn"] == baseline["foreign"]["net_val_bn"]
    assert all(x["code"] not in {"HALT1", "OLD1"} for x in snap_resilient["foreign"]["top_buy"])
    assert all(x["code"] not in {"HALT1", "OLD1"} for x in snap_resilient["foreign"]["top_sell"])

    # 2. Mid-rollover (50% stale) must still raise MiddaySessionNotReady
    half = len(stocks) // 2
    half_stale = [{**r, "tradingDate": "20261217"} for r in stocks[:half]] + stocks[half:]
    with pytest.raises(MiddaySessionNotReady, match="HOSE stock tradingDate"):
        build_midday_snapshot(vnindex, vn30, half_stale, etfs, expected_date="2026-12-18")

    # 3. Single stale ETF out of 20 must NOT break the alert and must be excluded
    many_etfs = [
        {"stockSymbol": f"ETF{i:02d}", "tradingDate": "20261218", "buyForeignValue": 1e9, "sellForeignValue": 0.0}
        for i in range(19)
    ] + [{"stockSymbol": "ETFX", "tradingDate": None, "buyForeignValue": 500e9, "sellForeignValue": 0.0}]
    snap_etf = build_midday_snapshot(vnindex, vn30, stocks, many_etfs, expected_date="2026-12-18")
    assert all(x["code"] != "ETFX" for x in snap_etf["foreign"]["top_buy"])

    # 4. Compact ISO expected_date normalizes cleanly
    snap_compact = build_midday_snapshot(vnindex, vn30, stocks, etfs, expected_date="20261218")
    assert snap_compact["trading_date"] == "2026-12-18"

    # 5. Negative buyForeignValue / sellForeignValue raises MiddayDataError
    neg_stocks = [{"stockSymbol": "AAA", "tradingDate": "20261218", "buyForeignValue": -50e9, "sellForeignValue": 0.0}]
    with pytest.raises(MiddayDataError, match="Negative buyForeignValue"):
        build_midday_snapshot(vnindex, vn30, neg_stocks, [], expected_date="2026-12-18", min_stock_count=1)

    # 6. Gross foreign buy/sell > 200,000 bn raises MiddayDataError even when net cancels out
    huge_gross = [
        {"stockSymbol": "AAA", "tradingDate": "20261218", "buyForeignValue": 500_000e9, "sellForeignValue": 499_900e9}
    ]
    with pytest.raises(MiddayDataError, match="Foreign value out of sanity range"):
        build_midday_snapshot(vnindex, vn30, huge_gross, [], expected_date="2026-12-18", min_stock_count=1)

    # 7. Active VNINDEX foreign quantity with all-zero stock foreign values catches silent schema drift
    vni_with_fq = {**vnindex, "totalBuyForeignQtty": 25_000_000, "totalSellForeignQtty": 20_000_000}
    zero_val_stocks = [{"stockSymbol": "AAA", "tradingDate": "20261218", "buyForeignValue": 0.0, "sellForeignValue": 0.0}]
    with pytest.raises(MiddayDataError, match="Foreign value missing"):
        build_midday_snapshot(vni_with_fq, vn30, zero_val_stocks, [], expected_date="2026-12-18", min_stock_count=1)

    # 8. Invalid breadth integer fields (inf, fractional float, bool ceiling) raise MiddayDataError
    with pytest.raises(MiddayDataError, match="Invalid integer field"):
        build_midday_snapshot({**vnindex, "advances": float("inf")}, vn30, stocks, etfs, expected_date="2026-12-18")
    with pytest.raises(MiddayDataError, match="Invalid integer field"):
        build_midday_snapshot({**vnindex, "advances": 127.5}, vn30, stocks, etfs, expected_date="2026-12-18")
    with pytest.raises(MiddayDataError, match="Missing required integer field"):
        build_midday_snapshot({**vnindex, "ceiling": False}, vn30, stocks, etfs, expected_date="2026-12-18")

    # 9. Missing prevIndexValue derives pct_change from current - change instead of 0.0%
    vni_no_prev = {k: v for k, v in vnindex.items() if k not in ("prevIndexValue", "changePercent")}
    vni_no_prev["indexValue"] = 1010.0
    vni_no_prev["change"] = 10.0
    snap_derived = build_midday_snapshot(vni_no_prev, vn30, stocks, etfs, expected_date="2026-12-18")
    assert snap_derived["vnindex"]["pct_change"] == 1.0

    # 10. format_midday_message rejects None/NaN/wrong-sign net entries in top_buy/top_sell
    bad_snap = dict(baseline)
    bad_snap["foreign"] = {
        **baseline["foreign"],
        "top_buy": [
            {"code": "BAD_NONE", "net_vnd": None},
            {"code": "BAD_NAN", "net_val_bn": float("nan")},
            {"code": "BAD_FALLBACK_NEG", "net_vnd": None, "net_val_bn": -5.0},
            {"code": "BAD_ZERO", "net_vnd": 0.0},
            {"code": "GOOD_BUY", "net_vnd": None, "net_val_bn": 12.5},
            {"code": "GOOD_BUY", "net_vnd": 12.5e9},
        ],
        "top_sell": [
            {"code": "BAD_SELL_NONE", "net_vnd": None},
            {"code": "BAD_SELL_POS", "net_val_bn": 5.0},
        ],
    }
    msg = format_midday_message(bad_snap, {"brand_name": "AKIRA PARTNERS"})
    assert "(Mua: GOOD_BUY | Bán: —)" in msg
