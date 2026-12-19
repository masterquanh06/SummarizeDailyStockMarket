from __future__ import annotations

from datetime import date, timedelta
from typing import Any

# Quantitative thresholds & lookback rules (no extra rules.json needed)
INDEX_ORDER = ("VNINDEX", "VN30", "VNMID", "VNSML")
BREAKOUT_MIN_PCT_CHANGE = 2.5
BREAKOUT_MA_WINDOW = 20
BREAKOUT_VOL_MULTIPLIER = 1.5
BREAKOUT_MIN_NM_VALUE_VND = 15_000_000_000.0  # 15 tỷ đồng

EXTREME_MIN_NM_VALUE_VND = 1_000_000_000.0  # 1 tỷ đồng (lọc penny quá mỏng)
EXTREME_EPSILON = 1e-6
# Ordered longest -> shortest so each ticker lands exclusively in its highest/deepest milestone
EXTREME_WINDOWS: tuple[tuple[str, str, int, int], ...] = (
    ("5Y", "5 năm", 365 * 5 + 1, 900),
    ("3Y", "3 năm", 365 * 3 + 1, 540),
    ("1Y", "1 năm", 365, 180),
    ("3M", "3 tháng", 92, 45),
)

TOP_FOREIGN_N = 5
TOP_SECTORS_N = 4
TOP_TICKERS_PER_SECTOR = 3
TOP_BREAKOUT_SECTORS = 6
TOP_BREAKOUT_TICKERS_PER_SECTOR = 5
TOP_EXTREMES_PER_BUCKET = 8


def compute_indices(indices_today: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for code in INDEX_ORDER:
        row = indices_today[code]
        result.append(
            {
                "code": code,
                "close": round(float(row["close"]), 2),
                "change": round(float(row.get("change") or 0.0), 2),
                "pct_change": round(float(row.get("pctChange") or 0.0), 2),
            }
        )
    return result


def compute_hose_liquidity(vnindex_today: dict[str, Any], vnindex_prev: dict[str, Any]) -> dict[str, Any]:
    nm_bn = float(vnindex_today["nmValue"]) / 1e9
    prev_nm_bn = float(vnindex_prev["nmValue"]) / 1e9
    pct_change = ((nm_bn - prev_nm_bn) / prev_nm_bn) * 100.0
    return {
        "nm_value_bn": round(nm_bn, 1),
        "prev_nm_value_bn": round(prev_nm_bn, 1),
        "delta_bn": round(nm_bn - prev_nm_bn, 1),
        "pct_change": round(pct_change, 2),
    }


def compute_foreign_flow(
    foreign_market_today: dict[str, Any],
    foreign_market_prev: dict[str, Any] | None,
    foreign_stocks_today: list[dict[str, Any]],
) -> dict[str, Any]:
    net_bn = float(foreign_market_today["netVal"]) / 1e9
    buy_bn = float(foreign_market_today.get("buyVal") or 0.0) / 1e9
    sell_bn = float(foreign_market_today.get("sellVal") or 0.0) / 1e9
    prev_net_bn = float(foreign_market_prev["netVal"]) / 1e9 if foreign_market_prev else None

    stocks_only = [r for r in foreign_stocks_today if r.get("type", "STOCK") == "STOCK" and r.get("netVal") is not None]
    top_buy = sorted((r for r in stocks_only if float(r["netVal"]) > 0), key=lambda r: float(r["netVal"]), reverse=True)[
        :TOP_FOREIGN_N
    ]
    top_sell = sorted((r for r in stocks_only if float(r["netVal"]) < 0), key=lambda r: float(r["netVal"]))[
        :TOP_FOREIGN_N
    ]

    return {
        "net_val_bn": round(net_bn, 1),
        "prev_net_val_bn": round(prev_net_bn, 1) if prev_net_bn is not None else None,
        "buy_val_bn": round(buy_bn, 1),
        "sell_val_bn": round(sell_bn, 1),
        "top_buy": [{"code": str(r["code"]), "net_val_bn": round(float(r["netVal"]) / 1e9, 1)} for r in top_buy],
        "top_sell": [{"code": str(r["code"]), "net_val_bn": round(float(r["netVal"]) / 1e9, 1)} for r in top_sell],
    }


def compute_index_impact(
    leader_laggard_today: list[dict[str, Any]],
    stocks_today: list[dict[str, Any]],
    icb_map: dict[str, str],
) -> dict[str, list[dict[str, Any]]]:
    pct_by_code = {str(r["code"]): float(r.get("pctChange") or 0.0) for r in stocks_today}
    sectors: dict[str, list[dict[str, Any]]] = {}
    for row in leader_laggard_today:
        code = str(row["code"])
        score = float(row.get("contributionScore") or 0.0)
        if score == 0.0:
            continue
        sector = icb_map.get(code, "Khác")
        sectors.setdefault(sector, []).append(
            {"code": code, "score": score, "pct_change": round(pct_by_code.get(code, 0.0), 2)}
        )

    gainers: list[dict[str, Any]] = []
    losers: list[dict[str, Any]] = []
    for sector, items in sectors.items():
        total_score = sum(x["score"] for x in items)
        if total_score > 0:
            top_items = sorted((x for x in items if x["score"] > 0), key=lambda x: x["score"], reverse=True)[
                :TOP_TICKERS_PER_SECTOR
            ]
            gainers.append(
                {
                    "sector": sector,
                    "score": round(total_score, 2),
                    "tickers": [{"code": x["code"], "score": round(x["score"], 2), "pct_change": x["pct_change"]} for x in top_items],
                }
            )
        elif total_score < 0:
            top_items = sorted((x for x in items if x["score"] < 0), key=lambda x: x["score"])[:TOP_TICKERS_PER_SECTOR]
            losers.append(
                {
                    "sector": sector,
                    "score": round(total_score, 2),
                    "tickers": [{"code": x["code"], "score": round(x["score"], 2), "pct_change": x["pct_change"]} for x in top_items],
                }
            )

    gainers.sort(key=lambda s: s["score"], reverse=True)
    losers.sort(key=lambda s: s["score"])
    return {"gainers": gainers[:TOP_SECTORS_N], "losers": losers[:TOP_SECTORS_N]}


def compute_liquidity_impact(
    stocks_today: list[dict[str, Any]],
    stocks_prev_by_code: dict[str, dict[str, Any]],
    icb_map: dict[str, str],
) -> dict[str, list[dict[str, Any]]]:
    today_nm_by_code = {str(r["code"]): float(r.get("nmValue") if "nmValue" in r else r.get("nm_value") or 0.0) for r in stocks_today}
    prev_nm_by_code = {
        str(code): float(r.get("nm_value") if "nm_value" in r else r.get("nmValue") or 0.0)
        for code, r in stocks_prev_by_code.items()
    }

    sectors: dict[str, dict[str, Any]] = {}
    for code in set(today_nm_by_code) | set(prev_nm_by_code):
        t_val = today_nm_by_code.get(code, 0.0)
        p_val = prev_nm_by_code.get(code, 0.0)
        delta_bn = (t_val - p_val) / 1e9
        if abs(delta_bn) < 1e-6:
            continue
        sector = icb_map.get(code, "Khác")
        bucket = sectors.setdefault(sector, {"today_bn": 0.0, "prev_bn": 0.0, "delta_bn": 0.0, "items": []})
        bucket["today_bn"] += t_val / 1e9
        bucket["prev_bn"] += p_val / 1e9
        bucket["delta_bn"] += delta_bn
        bucket["items"].append({"code": code, "delta_bn": delta_bn, "today_bn": t_val / 1e9})

    increased: list[dict[str, Any]] = []
    decreased: list[dict[str, Any]] = []
    for sector, b in sectors.items():
        pct = ((b["delta_bn"] / b["prev_bn"]) * 100.0) if b["prev_bn"] > 0 else None
        if b["delta_bn"] > 0:
            top_items = sorted((x for x in b["items"] if x["delta_bn"] > 0), key=lambda x: x["delta_bn"], reverse=True)[
                :TOP_TICKERS_PER_SECTOR
            ]
            increased.append(
                {
                    "sector": sector,
                    "delta_bn": round(b["delta_bn"], 1),
                    "pct_change": round(pct, 1) if pct is not None else None,
                    "tickers": [{"code": x["code"], "delta_bn": round(x["delta_bn"], 1)} for x in top_items],
                }
            )
        elif b["delta_bn"] < 0:
            top_items = sorted((x for x in b["items"] if x["delta_bn"] < 0), key=lambda x: x["delta_bn"])[
                :TOP_TICKERS_PER_SECTOR
            ]
            decreased.append(
                {
                    "sector": sector,
                    "delta_bn": round(b["delta_bn"], 1),
                    "pct_change": round(pct, 1) if pct is not None else None,
                    "tickers": [{"code": x["code"], "delta_bn": round(x["delta_bn"], 1)} for x in top_items],
                }
            )

    increased.sort(key=lambda s: s["delta_bn"], reverse=True)
    decreased.sort(key=lambda s: s["delta_bn"])
    return {"increased": increased[:TOP_SECTORS_N], "decreased": decreased[:TOP_SECTORS_N]}


def compute_breakouts(
    trading_date: str,
    history_by_code: dict[str, list[dict[str, Any]]],
    icb_map: dict[str, str],
) -> dict[str, Any]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    total_count = 0

    for code, rows in history_by_code.items():
        if len(rows) < BREAKOUT_MA_WINDOW + 1:
            continue
        today = rows[-1]
        if today["date"] != trading_date:
            continue
        if today["pct_change"] < BREAKOUT_MIN_PCT_CHANGE:
            continue
        if today["nm_value"] < BREAKOUT_MIN_NM_VALUE_VND:
            continue

        ma20 = sum(r["adj_close"] for r in rows[-BREAKOUT_MA_WINDOW:]) / BREAKOUT_MA_WINDOW
        if today["adj_close"] <= ma20:
            continue

        prev_20_vols = [r["nm_volume"] for r in rows[-(BREAKOUT_MA_WINDOW + 1) : -1]]
        avg20_vol = sum(prev_20_vols) / BREAKOUT_MA_WINDOW
        if avg20_vol <= 0 or today["nm_volume"] < BREAKOUT_VOL_MULTIPLIER * avg20_vol:
            continue

        vol_ratio = today["nm_volume"] / avg20_vol
        sector = icb_map.get(code, "Khác")
        grouped.setdefault(sector, []).append(
            {
                "code": code,
                "pct_change": round(today["pct_change"], 2),
                "vol_ratio": round(vol_ratio, 2),
                "nm_value_bn": round(today["nm_value"] / 1e9, 1),
            }
        )
        total_count += 1

    sectors_out: list[dict[str, Any]] = []
    for sector, items in grouped.items():
        items.sort(key=lambda x: (x["nm_value_bn"], x["pct_change"]), reverse=True)
        sectors_out.append(
            {
                "sector": sector,
                "count": len(items),
                "total_nm_value_bn": round(sum(x["nm_value_bn"] for x in items), 1),
                "tickers": items[:TOP_BREAKOUT_TICKERS_PER_SECTOR],
            }
        )
    sectors_out.sort(key=lambda s: (s["total_nm_value_bn"], s["count"]), reverse=True)
    return {"total_count": total_count, "sectors": sectors_out[:TOP_BREAKOUT_SECTORS]}


def compute_extremes(
    trading_date: str,
    history_by_code: dict[str, list[dict[str, Any]]],
) -> dict[str, list[dict[str, Any]]]:
    as_of = date.fromisoformat(trading_date)
    highs_raw: dict[str, list[dict[str, Any]]] = {key: [] for key, _, _, _ in EXTREME_WINDOWS}
    lows_raw: dict[str, list[dict[str, Any]]] = {key: [] for key, _, _, _ in EXTREME_WINDOWS}

    for code, rows in history_by_code.items():
        if not rows or rows[-1]["date"] != trading_date:
            continue
        today = rows[-1]
        if today["nm_volume"] <= 0 or today["nm_value"] < EXTREME_MIN_NM_VALUE_VND or today["adj_close"] <= 0:
            continue
        prior_rows = rows[:-1]
        if not prior_rows:
            continue

        item = {
            "code": code,
            "pct_change": round(today["pct_change"], 2),
            "adj_close": round(today["adj_close"], 2),
            "nm_value_bn": round(today["nm_value"] / 1e9, 1),
        }

        for key, _, cal_days, min_sessions in EXTREME_WINDOWS:
            cutoff = (as_of - timedelta(days=cal_days)).isoformat()
            vals = [r["adj_close"] for r in prior_rows if r["date"] >= cutoff and r["adj_close"] > 0]
            if len(vals) < min_sessions:
                continue
            if today["adj_close"] > max(vals) + EXTREME_EPSILON:
                highs_raw[key].append(item)
                break

        for key, _, cal_days, min_sessions in EXTREME_WINDOWS:
            cutoff = (as_of - timedelta(days=cal_days)).isoformat()
            vals = [r["adj_close"] for r in prior_rows if r["date"] >= cutoff and r["adj_close"] > 0]
            if len(vals) < min_sessions:
                continue
            if today["adj_close"] < min(vals) - EXTREME_EPSILON:
                lows_raw[key].append(item)
                break

    def _pack(raw: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
        buckets: list[dict[str, Any]] = []
        for key, label, _, _ in EXTREME_WINDOWS:
            items = sorted(raw[key], key=lambda x: x["nm_value_bn"], reverse=True)
            buckets.append(
                {
                    "window": key,
                    "label": label,
                    "total_count": len(items),
                    "tickers": items[:TOP_EXTREMES_PER_BUCKET],
                }
            )
        return buckets

    return {"highs": _pack(highs_raw), "lows": _pack(lows_raw)}


def build_report(
    daily_bundle: dict[str, Any],
    history_by_code: dict[str, list[dict[str, Any]]],
    icb_map: dict[str, str],
) -> dict[str, Any]:
    trading_date = daily_bundle["trading_date"]
    prev_trading_date = daily_bundle["prev_trading_date"]

    prev_stocks_by_code: dict[str, dict[str, Any]] = {}
    for code, rows in history_by_code.items():
        for r in reversed(rows):
            if r["date"] == prev_trading_date:
                prev_stocks_by_code[code] = r
                break
            if r["date"] < prev_trading_date:
                break

    extremes = compute_extremes(trading_date, history_by_code)
    return {
        "trading_date": trading_date,
        "prev_trading_date": prev_trading_date,
        "indices": compute_indices(daily_bundle["indices"]),
        "hose_liquidity": compute_hose_liquidity(daily_bundle["indices"]["VNINDEX"], daily_bundle["prev_vnindex"]),
        "foreign": compute_foreign_flow(
            daily_bundle["foreign_market"],
            daily_bundle["prev_foreign_market"],
            daily_bundle["foreign_stocks"],
        ),
        "index_impact": compute_index_impact(daily_bundle["leader_laggard"], daily_bundle["stocks"], icb_map),
        "liquidity_impact": compute_liquidity_impact(daily_bundle["stocks"], prev_stocks_by_code, icb_map),
        "breakouts": compute_breakouts(trading_date, history_by_code, icb_map),
        "new_highs": extremes["highs"],
        "new_lows": extremes["lows"],
    }
