from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from src.analytics import (
    compute_breakouts,
    compute_extremes,
    compute_foreign_flow,
    compute_hose_liquidity,
    compute_index_impact,
    compute_indices,
    compute_liquidity_impact,
)
from src.history import (
    apply_corporate_actions,
    backfill_history,
    load_adjusted_history,
    load_corporate_actions,
    upsert_trading_day,
)


def _trading_days(end_iso: str, count: int) -> list[str]:
    cur = date.fromisoformat(end_iso)
    days: list[str] = []
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur.isoformat())
        cur -= timedelta(days=1)
    days.reverse()
    return days


def _make_series(
    code: str,
    dates: list[str],
    closes: list[float],
    vols: list[float],
    nm_vals: list[float],
    last_pct: float = 0.0,
) -> list[dict]:
    rows = []
    for i, d in enumerate(dates):
        rows.append(
            {
                "date": d,
                "code": code,
                "basic_price": closes[i],
                "close": closes[i],
                "ad_close": closes[i],
                "adj_close": closes[i],
                "nm_volume": vols[i],
                "nm_value": nm_vals[i],
                "pct_change": last_pct if i == len(dates) - 1 else 0.0,
            }
        )
    return rows


def test_market_summary_indices_liquidity_and_foreign():
    indices_today = {
        "VNINDEX": {"code": "VNINDEX", "close": 1643.33, "change": -5.30, "pctChange": -0.32, "nmValue": 9_424.43e9},
        "VN30": {"code": "VN30", "close": 1735.84, "change": -8.39, "pctChange": -0.48},
        "VNMID": {"code": "VNMID", "close": 1737.44, "change": -13.25, "pctChange": -0.76},
        "VNSML": {"code": "VNSML", "close": 1138.25, "change": -7.13, "pctChange": -0.62},
    }
    res_idx = compute_indices(indices_today)
    assert [r["code"] for r in res_idx] == ["VNINDEX", "VN30", "VNMID", "VNSML"]
    assert res_idx[0]["close"] == 1643.33

    liq = compute_hose_liquidity(indices_today["VNINDEX"], {"nmValue": 7_268.51e9})
    assert liq["nm_value_bn"] == 9424.4
    assert liq["pct_change"] == pytest.approx(29.66, abs=0.02)

    fg_stocks = [
        {"code": f"BUY{i}", "type": "STOCK", "netVal": (i + 1) * 10e9} for i in range(6)
    ] + [
        {"code": f"SEL{i}", "type": "STOCK", "netVal": -(i + 1) * 10e9} for i in range(6)
    ] + [
        {"code": "E1VFVN30", "type": "ETF", "netVal": 999e9},
    ]
    fg = compute_foreign_flow(
        {"netVal": 107.52e9, "buyVal": 2388.38e9, "sellVal": 2280.86e9},
        {"netVal": -746.95e9},
        fg_stocks,
    )
    assert fg["net_val_bn"] == 107.5
    assert fg["prev_net_val_bn"] == -747.0
    assert [x["code"] for x in fg["top_buy"]] == ["BUY5", "BUY4", "BUY3", "BUY2", "BUY1"]
    assert [x["code"] for x in fg["top_sell"]] == ["SEL5", "SEL4", "SEL3", "SEL2", "SEL1"]


def test_sector_index_and_liquidity_impact():
    icb = {"VCB": "Ngân hàng", "BID": "Ngân hàng", "VIC": "Bất động sản", "VHM": "Bất động sản"}
    ll = [
        {"code": "VCB", "contributionScore": 1.2},
        {"code": "BID", "contributionScore": 0.8},
        {"code": "VIC", "contributionScore": -2.5},
        {"code": "VHM", "contributionScore": 0.3},
    ]
    stocks_today = [
        {"code": "VCB", "pctChange": 1.5, "nmValue": 500e9},
        {"code": "BID", "pctChange": 1.2, "nmValue": 300e9},
        {"code": "VIC", "pctChange": -3.0, "nmValue": 100e9},
        {"code": "VHM", "pctChange": 0.5, "nmValue": 120e9},
    ]
    stocks_prev = {
        "VCB": {"nm_value": 200e9},
        "BID": {"nm_value": 250e9},
        "VIC": {"nm_value": 400e9},
        "VHM": {"nm_value": 150e9},
    }

    idx_imp = compute_index_impact(ll, stocks_today, icb)
    assert idx_imp["gainers"][0]["sector"] == "Ngân hàng"
    assert idx_imp["gainers"][0]["score"] == 2.0
    assert idx_imp["losers"][0]["sector"] == "Bất động sản"
    assert idx_imp["losers"][0]["score"] == -2.2

    liq_imp = compute_liquidity_impact(stocks_today, stocks_prev, icb)
    assert liq_imp["increased"][0]["sector"] == "Ngân hàng"
    assert liq_imp["increased"][0]["delta_bn"] == 350.0
    assert liq_imp["decreased"][0]["sector"] == "Bất động sản"
    assert liq_imp["decreased"][0]["delta_bn"] == -330.0


def test_breakout_filter_enforces_all_four_quantitative_rules():
    dates = _trading_days("2026-12-18", 21)
    icb = {
        "PASS": "Ngân hàng",
        "LOW_PCT": "Ngân hàng",
        "BELOW_MA20": "Ngân hàng",
        "LOW_VOL": "Ngân hàng",
        "JUNK_LIQ": "Bất động sản",
    }
    history = {
        "PASS": _make_series("PASS", dates, [20.0] * 20 + [21.0], [100_000] * 20 + [150_000], [10e9] * 20 + [20e9], last_pct=3.2),
        "LOW_PCT": _make_series("LOW_PCT", dates, [20.0] * 20 + [20.4], [100_000] * 20 + [200_000], [10e9] * 20 + [20e9], last_pct=2.49),
        "BELOW_MA20": _make_series("BELOW_MA20", dates, [30.0] * 20 + [25.0], [100_000] * 20 + [200_000], [10e9] * 20 + [20e9], last_pct=4.0),
        "LOW_VOL": _make_series("LOW_VOL", dates, [20.0] * 20 + [21.0], [100_000] * 20 + [149_000], [10e9] * 20 + [20e9], last_pct=3.5),
        "JUNK_LIQ": _make_series("JUNK_LIQ", dates, [20.0] * 20 + [21.5], [100_000] * 20 + [300_000], [5e9] * 20 + [14.9e9], last_pct=6.8),
    }

    res = compute_breakouts("2026-12-18", history, icb)
    assert res["total_count"] == 1
    assert len(res["sectors"]) == 1
    assert res["sectors"][0]["sector"] == "Ngân hàng"
    assert [t["code"] for t in res["sectors"][0]["tickers"]] == ["PASS"]

    empty = compute_breakouts("2026-12-18", {"JUNK_LIQ": history["JUNK_LIQ"]}, icb)
    assert empty == {"total_count": 0, "sectors": []}


def test_extremes_exclusive_windows_and_liquidity_guard():
    dates = _trading_days("2026-12-18", 1250)
    n = len(dates)

    # HI5Y beats entire 5Y history -> must appear ONLY in 5Y bucket, never duplicated in 3Y/1Y/3M
    hi5_closes = [50.0] * (n - 1) + [55.0]
    # HI3M beats last 3M (~63 days) but stays below 1Y peak (60.0 placed 120 sessions ago)
    hi3m_closes = [40.0] * (n - 130) + [60.0] + [45.0] * 128 + [48.0]
    # LO1Y breaks below 1Y min (20.0) but stays above 3Y min (10.0 placed 350 sessions ago)
    lo1y_closes = [25.0] * (n - 360) + [10.0] + [20.0] * 358 + [18.0]
    # FLAT equals prior max -> must NOT trigger new high
    flat_closes = [50.0] * n
    # THIN beats 5Y high but nmValue < 1 bn -> filtered out
    thin_closes = [50.0] * (n - 1) + [99.0]

    history = {
        "HI5Y": _make_series("HI5Y", dates, hi5_closes, [500_000] * n, [20e9] * n, last_pct=3.0),
        "HI3M": _make_series("HI3M", dates, hi3m_closes, [500_000] * n, [15e9] * n, last_pct=2.1),
        "LO1Y": _make_series("LO1Y", dates, lo1y_closes, [500_000] * n, [12e9] * n, last_pct=-4.2),
        "FLAT": _make_series("FLAT", dates, flat_closes, [500_000] * n, [20e9] * n, last_pct=0.0),
        "THIN": _make_series("THIN", dates, thin_closes, [1_000] * n, [0.5e9] * n, last_pct=6.9),
    }

    ext = compute_extremes("2026-12-18", history)
    highs_by_win = {b["window"]: [t["code"] for t in b["tickers"]] for b in ext["highs"]}
    lows_by_win = {b["window"]: [t["code"] for t in b["tickers"]] for b in ext["lows"]}

    assert highs_by_win == {"5Y": ["HI5Y"], "3Y": [], "1Y": [], "3M": ["HI3M"]}
    assert lows_by_win == {"5Y": [], "3Y": [], "1Y": ["LO1Y"], "3M": []}


def test_corporate_actions_no_double_multiplication_and_no_false_low(tmp_path: Path):
    # 1. Backfill 60 sessions up to 2026-12-18 (already adjusted as of 2026-12-18)
    bf_dates = _trading_days("2026-12-18", 60)
    bf_rows = [
        {
            "date": d,
            "code": "VCB",
            "basicPrice": 50.0,
            "close": 50.0,
            "adClose": 50.0,
            "nmVolume": 1_000_000.0,
            "nmValue": 50e9,
            "pctChange": 0.0,
        }
        for d in bf_dates
    ]

    def fake_fetch_range(start: str, end: str):
        return [r for r in bf_rows if start <= r["date"] <= end]

    stats = backfill_history(tmp_path, date(2026, 12, 18), fake_fetch_range, years=1, extra_days=0)
    assert stats["backfill_as_of_date"] == "2026-12-18"

    # 2. Ex-dividend day 2026-12-21: 20% stock dividend -> basicPrice drops 50 -> 40, closes at 40.5 (+1.25%)
    # VNDirect now reports adClose=40.0 / close=50.0 (factor=0.8) on prev_date 2026-12-18.
    ex_day_rows = [
        {
            "date": "2026-12-21",
            "code": "VCB",
            "basicPrice": 40.0,
            "close": 40.5,
            "adClose": 40.5,
            "nmVolume": 1_200_000.0,
            "nmValue": 48.6e9,
            "pctChange": 1.25,
        }
    ]
    vnd_prev_adjusted = {"code": "VCB", "date": "2026-12-18", "close": 50.0, "adClose": 40.0}

    # Run upsert TWICE (simulating --force rerun) -> factor must NOT double-multiply!
    upsert_trading_day(tmp_path, "2026-12-21", ex_day_rows, fetch_prev_price_fn=lambda c, d: vnd_prev_adjusted)
    upsert_trading_day(tmp_path, "2026-12-21", ex_day_rows, fetch_prev_price_fn=lambda c, d: vnd_prev_adjusted)

    ca = load_corporate_actions(tmp_path)
    assert ca["backfill_as_of_date"] == "2026-12-18"
    assert ca["actions"]["VCB"] == {"2026-12-21": 0.8}

    hist = load_adjusted_history(tmp_path, "2026-12-21", lookback_years=1)
    vcb_rows = hist["VCB"]
    assert vcb_rows[-2]["date"] == "2026-12-18"
    assert vcb_rows[-2]["adj_close"] == pytest.approx(40.0, abs=1e-6)
    assert vcb_rows[-1]["date"] == "2026-12-21"
    assert vcb_rows[-1]["adj_close"] == pytest.approx(40.5, abs=1e-6)

    # Because prior ad_close was scaled 50 -> 40, today's 40.5 is a 3M HIGH, NOT a false 3M LOW!
    ext = compute_extremes("2026-12-21", hist)
    lows = [t["code"] for b in ext["lows"] for t in b["tickers"]]
    highs_3m = [t["code"] for b in ext["highs"] if b["window"] == "3M" for t in b["tickers"]]
    assert "VCB" not in lows
    assert "VCB" in highs_3m

    # 3. Verify actions <= backfill_as_of_date are strictly ignored even if present in JSON
    adjusted_manual = apply_corporate_actions(
        {"VCB": [{"date": "2026-12-15", "ad_close": 40.0}, {"date": "2026-12-21", "ad_close": 40.5}]},
        as_of_date="2026-12-21",
        backfill_as_of_date="2026-12-18",
        actions={"VCB": {"2026-12-16": 0.5, "2026-12-21": 0.8}},
    )
    assert adjusted_manual["VCB"][0]["adj_close"] == pytest.approx(32.0, abs=1e-6)  # only 0.8 applied, NOT 0.5!
    assert adjusted_manual["VCB"][1]["adj_close"] == pytest.approx(40.5, abs=1e-6)

    # 4. Exchange-transfer false positive (basicPrice != prev_close, but VNDirect adClose == close -> factor 1.0)
    transfer_rows = [
        {
            "date": "2026-12-22",
            "code": "VCB",
            "basicPrice": 42.0,
            "close": 42.0,
            "adClose": 42.0,
            "nmVolume": 500_000.0,
            "nmValue": 21e9,
            "pctChange": 0.0,
        }
    ]
    detected = upsert_trading_day(
        tmp_path,
        "2026-12-22",
        transfer_rows,
        fetch_prev_price_fn=lambda c, d: {"code": "VCB", "date": "2026-12-21", "close": 40.5, "adClose": 40.5},
    )
    assert detected == []
