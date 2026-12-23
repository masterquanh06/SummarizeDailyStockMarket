from __future__ import annotations

import argparse
import csv
import gzip
import json
import re
import shutil
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from jinja2 import Environment, FileSystemLoader, select_autoescape

from src.fetch import get_json, make_client
from src.midday import (
    VN_TZ,
    MiddaySessionNotReady,
    build_midday_snapshot,
    fetch_ssi_midday_raw,
    make_ssi_client,
    now_vn,
    parse_ssi_trading_date,
    today_vn,
)
from src.render import render_png
from src.telegram import send_report_telegram

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BRAND_PATH = PROJECT_ROOT / "config" / "brand.json"
CACHE_DIR = PROJECT_ROOT / "data" / "cache"
TEMPLATES_DIR = PROJECT_ROOT / "templates"
DOCS_DIR = PROJECT_ROOT / "docs"
OUTPUT_DIR = PROJECT_ROOT / "output"

DCHART_URL = "https://dchart-api.vndirect.com.vn/dchart/history"
DCHART_HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36", "Accept": "*/*"}
HHMM_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})(?::\d{2})?\s*$")


def classify_session_phase(as_of_time_vn: str | None, *, session_mode: str = "live") -> str:
    """Classify HOSE session phase purely from ICT (UTC+7) HH:MM timestamp and mode."""
    if session_mode == "eod":
        return "KẾT PHIÊN"
    m = HHMM_RE.match(str(as_of_time_vn or ""))
    if not m:
        return "TRONG PHIÊN"
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return "TRONG PHIÊN"
    mins = hh * 60 + mm
    if mins < 11 * 60 + 30:
        return "PHIÊN SÁNG"
    if mins < 13 * 60:
        return "KẾT PHIÊN SÁNG"
    if mins < 14 * 60 + 45:
        return "PHIÊN CHIỀU"
    return "KẾT PHIÊN"


def load_icb_mapping_cached(cache_dir: Path = CACHE_DIR) -> dict[str, str]:
    icb_file = cache_dir / "icb_mapping.json"
    if not icb_file.exists():
        return {}
    data = json.loads(icb_file.read_text(encoding="utf-8"))
    return dict(data.get("mapping") or {})


def load_recent_baseline(
    target_date: str,
    cache_dir: Path = CACHE_DIR,
    *,
    window_days: int = 5,
) -> dict[str, Any]:
    """Load previous 5 trading sessions' matched volume/value per ticker & market total from local cache."""
    prices_dir = cache_dir / "prices"
    if not prices_dir.exists():
        return {"dates": [], "ticker_avg_vol": {}, "market_prev_val_bn": None, "market_avg5_val_bn": None}

    rows_by_date: dict[str, list[dict[str, Any]]] = {}
    for path in sorted(prices_dir.glob("*.csv.gz"), reverse=True)[:3]:
        with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                d = row.get("date") or ""
                if not d or d >= target_date:
                    continue
                rows_by_date.setdefault(d, []).append(row)

    prev_dates = sorted(rows_by_date.keys(), reverse=True)[:window_days]
    if not prev_dates:
        return {"dates": [], "ticker_avg_vol": {}, "market_prev_val_bn": None, "market_avg5_val_bn": None}

    vol_sums: dict[str, float] = {}
    vol_counts: dict[str, int] = {}
    market_vals_bn: list[float] = []
    for d in prev_dates:
        day_val = 0.0
        for r in rows_by_date[d]:
            code = str(r.get("code") or "").strip().upper()
            v = float(r.get("nm_volume") or 0.0)
            val = float(r.get("nm_value") or 0.0)
            day_val += val
            if code:
                vol_sums[code] = vol_sums.get(code, 0.0) + v
                vol_counts[code] = vol_counts.get(code, 0) + 1
        market_vals_bn.append(day_val / 1e9)

    ticker_avg_vol = {c: (vol_sums[c] / vol_counts[c]) for c in vol_sums if vol_counts[c] > 0}
    return {
        "dates": prev_dates,
        "ticker_avg_vol": ticker_avg_vol,
        "market_prev_val_bn": round(market_vals_bn[0], 1) if market_vals_bn else None,
        "market_avg5_val_bn": round(sum(market_vals_bn) / len(market_vals_bn), 1) if market_vals_bn else None,
    }


def fetch_intraday_15m_bars(
    target_date: str,
    *,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Fetch 15m VNINDEX bars from VNDirect dchart for live same-time volume comparison."""
    end_dt = datetime.fromisoformat(f"{target_date}T16:00:00+07:00")
    start_dt = end_dt - timedelta(days=14)
    params = {
        "resolution": "15",
        "symbol": "VNINDEX",
        "from": str(int(start_dt.timestamp())),
        "to": str(int(end_dt.timestamp())),
    }
    own_client = client is None
    http = client or httpx.Client(headers=DCHART_HEADERS, timeout=12.0)
    try:
        resp = http.get(DCHART_URL, params=params)
        resp.raise_for_status()
        payload = resp.json()
    except Exception:
        return {"bars": [], "vol_vs_prev_same_time_pct": None, "vol_vs_avg5_same_time_pct": None}
    finally:
        if own_client:
            http.close()

    ts_list = payload.get("t") or []
    closes = payload.get("c") or []
    opens = payload.get("o") or []
    highs = payload.get("h") or []
    lows = payload.get("l") or []
    vols = payload.get("v") or []
    n = min(len(ts_list), len(closes), len(opens), len(highs), len(lows), len(vols))
    if n == 0:
        return {"bars": [], "vol_vs_prev_same_time_pct": None, "vol_vs_avg5_same_time_pct": None}

    by_day: dict[str, list[dict[str, Any]]] = {}
    for i in range(n):
        dt = datetime.fromtimestamp(float(ts_list[i]), tz=VN_TZ)
        d_iso = dt.date().isoformat()
        hhmm = dt.strftime("%H:%M")
        by_day.setdefault(d_iso, []).append(
            {
                "time": hhmm,
                "open": float(opens[i]),
                "high": float(highs[i]),
                "low": float(lows[i]),
                "close": float(closes[i]),
                "vol": float(vols[i]),
            }
        )

    today_bars = [b for b in by_day.get(target_date, []) if b["time"] <= "15:00"]
    if not today_bars:
        return {"bars": [], "vol_vs_prev_same_time_pct": None, "vol_vs_avg5_same_time_pct": None}

    cutoff_hhmm = today_bars[-1]["time"]
    today_cum_vol = sum(b["vol"] for b in today_bars)

    prev_days = sorted((d for d in by_day if d < target_date), reverse=True)[:5]
    prev_cum_vols = [
        sum(b["vol"] for b in by_day[d] if b["time"] <= cutoff_hhmm)
        for d in prev_days
        if any(b["time"] <= cutoff_hhmm for b in by_day[d])
    ]
    vs_prev = None
    vs_avg5 = None
    if today_cum_vol > 0 and prev_cum_vols:
        if prev_cum_vols[0] > 0:
            vs_prev = round(((today_cum_vol - prev_cum_vols[0]) / prev_cum_vols[0]) * 100.0, 1)
        avg5 = sum(prev_cum_vols) / len(prev_cum_vols)
        if avg5 > 0:
            vs_avg5 = round(((today_cum_vol - avg5) / avg5) * 100.0, 1)

    return {
        "bars": today_bars,
        "cutoff_hhmm": cutoff_hhmm,
        "vol_vs_prev_same_time_pct": vs_prev,
        "vol_vs_avg5_same_time_pct": vs_avg5,
    }


def _clean_round(value: float, ndigits: int) -> float:
    """Round float and collapse IEEE-754 -0.0 to 0.0 so templates never render '-0.0'."""
    r = round(float(value), ndigits)
    return 0.0 if r == 0 else r


def build_market_chart_analysis(
    *,
    session_mode: str,
    trading_date: str,
    as_of_time_vn: str,
    vnindex: dict[str, Any],
    vn30: dict[str, Any],
    hose_nm_value_bn: float,
    breadth: dict[str, int],
    stock_metrics: list[dict[str, Any]],
    icb_map: dict[str, str],
    baseline: dict[str, Any],
    foreign_total: dict[str, float],
    index_leaders: list[dict[str, Any]] | None = None,
    index_laggards: list[dict[str, Any]] | None = None,
    intraday_bars: dict[str, Any] | None = None,
    bu_sd: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Pure quantitative aggregation of 19 ICB Level 2 sectors and foreign flow."""
    d_obj = date.fromisoformat(trading_date)
    ticker_avg_vol = baseline.get("ticker_avg_vol") or {}

    sector_buckets: dict[str, dict[str, Any]] = {}
    for row in stock_metrics:
        sym = str(row["code"]).strip().upper()
        if not sym:
            continue
        sec = icb_map.get(sym)
        if not sec:
            continue
        b = sector_buckets.setdefault(
            sec,
            {
                "sector": sec,
                "stock_count": 0,
                "advances": 0,
                "declines": 0,
                "matched_vol": 0.0,
                "matched_val": 0.0,
                "avg5_vol": 0.0,
                "weighted_pct_num": 0.0,
                "weighted_pct_den": 0.0,
                "eq_pct_sum": 0.0,
                "eq_pct_cnt": 0,
                "fg_net_vol": 0.0,
                "fg_net_val": 0.0,
                "movers": [],
                "fg_tickers": [],
            },
        )
        b["stock_count"] += 1
        pct = float(row.get("pct_change") or 0.0)
        vol = float(row.get("nm_volume") or 0.0)
        val = float(row.get("nm_value") or 0.0)
        weight = float(row.get("weight_val") or val)
        fg_net_val = float(row.get("fg_net_val") or 0.0)
        fg_net_vol = float(row.get("fg_net_vol") or 0.0)

        if pct > 0:
            b["advances"] += 1
        elif pct < 0:
            b["declines"] += 1
        b["matched_vol"] += vol
        b["matched_val"] += val
        b["avg5_vol"] += float(ticker_avg_vol.get(sym) or 0.0)
        if weight > 0:
            b["weighted_pct_num"] += pct * weight
            b["weighted_pct_den"] += weight
        if vol > 0 or pct != 0:
            b["eq_pct_sum"] += pct
            b["eq_pct_cnt"] += 1
        b["fg_net_vol"] += fg_net_vol
        b["fg_net_val"] += fg_net_val
        b["movers"].append(
            {
                "code": sym,
                "pct_change": _clean_round(pct, 2),
                "nm_value_bn": _clean_round(val / 1e9, 1),
                "is_ceiling": bool(row.get("is_ceiling")),
            }
        )
        if fg_net_val != 0:
            net_bn_val = _clean_round(fg_net_val / 1e9, 1)
            if net_bn_val != 0.0:
                b["fg_tickers"].append({"code": sym, "net_val_bn": net_bn_val})

    sectors: list[dict[str, Any]] = []
    for b in sector_buckets.values():
        if b["weighted_pct_den"] > 0:
            sec_pct = b["weighted_pct_num"] / b["weighted_pct_den"]
        elif b["eq_pct_cnt"] > 0:
            sec_pct = b["eq_pct_sum"] / b["eq_pct_cnt"]
        else:
            sec_pct = 0.0
        vol_ratio = (b["matched_vol"] / b["avg5_vol"]) if b["avg5_vol"] > 0 else None

        # Highlight top movers by turnover-weighted prominence (ceiling stocks prioritized on positive sectors)
        if sec_pct >= 0:
            notable = sorted(b["movers"], key=lambda m: (1 if m["is_ceiling"] else 0, m["pct_change"] > 0, m["nm_value_bn"]), reverse=True)[:3]
        else:
            notable = sorted(b["movers"], key=lambda m: (m["pct_change"] < 0, m["nm_value_bn"]), reverse=True)[:3]

        fg_buys = sorted((t for t in b["fg_tickers"] if t["net_val_bn"] > 0), key=lambda t: t["net_val_bn"], reverse=True)[:3]
        fg_sells = sorted((t for t in b["fg_tickers"] if t["net_val_bn"] < 0), key=lambda t: t["net_val_bn"])[:3]

        sectors.append(
            {
                "sector": b["sector"],
                "pct_change": _clean_round(sec_pct, 2),
                "matched_vol_k": _clean_round(b["matched_vol"] / 1000.0, 1),
                "matched_val_bn": _clean_round(b["matched_val"] / 1e9, 1),
                "vol_vs_5d": _clean_round(vol_ratio, 2) if vol_ratio is not None else None,
                "fg_net_vol_k": _clean_round(b["fg_net_vol"] / 1000.0, 1),
                "fg_net_val_bn": _clean_round(b["fg_net_val"] / 1e9, 1),
                "advances": b["advances"],
                "declines": b["declines"],
                "notable": notable,
                "fg_top_buy": fg_buys,
                "fg_top_sell": fg_sells,
            }
        )

    sectors_by_pct = sorted(sectors, key=lambda s: s["pct_change"], reverse=True)
    sectors_by_fg = sorted(sectors, key=lambda s: s["fg_net_val_bn"], reverse=True)

    # Top 8 foreign net buy / sell stocks (including HOSE ETFs) sorted by exact VND flow and normalized on one shared scale.
    buy_ranked: list[tuple[float, dict[str, Any]]] = []
    sell_ranked: list[tuple[float, dict[str, Any]]] = []
    for r in stock_metrics:
        raw_fg = float(r.get("fg_net_val") or 0.0)
        if raw_fg == 0.0:
            continue
        net_bn = _clean_round(raw_fg / 1e9, 1)
        if net_bn == 0.0:
            continue
        entry = {
            "code": str(r["code"]).upper(),
            "net_bn": net_bn,
            "pct_change": _clean_round(float(r.get("pct_change") or 0.0), 2),
        }
        if raw_fg > 0:
            buy_ranked.append((raw_fg, entry))
        else:
            sell_ranked.append((raw_fg, entry))

    buy_ranked.sort(key=lambda pair: (-pair[0], pair[1]["code"]))
    sell_ranked.sort(key=lambda pair: (pair[0], pair[1]["code"]))
    top_buy = [entry for _, entry in buy_ranked[:8]]
    top_sell = [entry for _, entry in sell_ranked[:8]]

    max_abs = max((abs(item["net_bn"]) for item in (*top_buy, *top_sell)), default=0.0)
    for item in (*top_buy, *top_sell):
        item["bar_pct"] = _clean_round((abs(item["net_bn"]) / max_abs) * 100.0, 1) if max_abs > 0 else 0.0

    # Liquidity comparison: live mode only uses same-time dchart volume (never compare partial session vs full-day EOD).
    liq_vs_prev_pct: float | None = None
    liq_vs_avg5_pct: float | None = None
    liq_compare_basis = ""
    if session_mode == "live":
        if intraday_bars:
            raw_prev = intraday_bars.get("vol_vs_prev_same_time_pct")
            raw_avg5 = intraday_bars.get("vol_vs_avg5_same_time_pct")
            liq_vs_prev_pct = _clean_round(raw_prev, 1) if raw_prev is not None else None
            liq_vs_avg5_pct = _clean_round(raw_avg5, 1) if raw_avg5 is not None else None
            if liq_vs_prev_pct is not None or liq_vs_avg5_pct is not None:
                liq_compare_basis = "KL cùng khung giờ"
    else:
        prev_val = baseline.get("market_prev_val_bn")
        avg5_val = baseline.get("market_avg5_val_bn")
        if prev_val and prev_val > 0:
            liq_vs_prev_pct = _clean_round(((hose_nm_value_bn - prev_val) / prev_val) * 100.0, 1)
        if avg5_val and avg5_val > 0:
            liq_vs_avg5_pct = _clean_round(((hose_nm_value_bn - avg5_val) / avg5_val) * 100.0, 1)
        if liq_vs_prev_pct is not None or liq_vs_avg5_pct is not None:
            liq_compare_basis = "GTGD khớp lệnh"

    up_sectors = sum(1 for s in sectors if s["pct_change"] > 0)
    dn_sectors = sum(1 for s in sectors if s["pct_change"] < 0)
    session_phase = classify_session_phase(as_of_time_vn, session_mode=session_mode)
    session_label = (
        f"{session_phase} ({as_of_time_vn})"
        if session_mode == "live" and session_phase == "KẾT PHIÊN" and as_of_time_vn
        else session_phase
    )

    return {
        "session_mode": session_mode,
        "session_phase": session_phase,
        "session_label": session_label,
        "trading_date": trading_date,
        "display_date": d_obj.strftime("%d/%m/%Y"),
        "as_of_time_vn": as_of_time_vn,
        "vnindex": {
            **vnindex,
            "close": _clean_round(vnindex["close"], 2),
            "change": _clean_round(vnindex["change"], 2),
            "pct_change": _clean_round(vnindex["pct_change"], 2),
        },
        "vn30": {
            **vn30,
            "close": _clean_round(vn30["close"], 2),
            "change": _clean_round(vn30["change"], 2),
            "pct_change": _clean_round(vn30["pct_change"], 2),
        },
        "hose_nm_value_bn": _clean_round(hose_nm_value_bn, 1),
        "liq_vs_prev_pct": liq_vs_prev_pct,
        "liq_vs_avg5_pct": liq_vs_avg5_pct,
        "liq_compare_basis": liq_compare_basis,
        "breadth": breadth,
        "bu_sd": bu_sd,
        "foreign": {
            "buy_val_bn": _clean_round(foreign_total["buy_val_bn"], 1),
            "sell_val_bn": _clean_round(foreign_total["sell_val_bn"], 1),
            "net_val_bn": _clean_round(foreign_total["net_val_bn"], 1),
            "top_buy_sum_bn": _clean_round(sum(x["net_bn"] for x in top_buy), 1),
            "top_sell_sum_bn": _clean_round(sum(abs(x["net_bn"]) for x in top_sell), 1),
            "top_buy": top_buy,
            "top_sell": top_sell,
        },
        "sectors_summary": {
            "total": len(sectors),
            "up": up_sectors,
            "down": dn_sectors,
            "flat": len(sectors) - up_sectors - dn_sectors,
        },
        "sectors_by_pct": sectors_by_pct,
        "sectors_by_fg": sectors_by_fg,
        "index_leaders": index_leaders or [],
        "index_laggards": index_laggards or [],
    }


def _fetch_vndirect_eod_analysis(
    *,
    target_date: str | None,
    require_exact_date: bool,
    icb_map: dict[str, str],
    cache_dir: Path,
    output_dir: Path,
) -> dict[str, Any]:
    with make_client() as client:
        idx_q = "code:VNINDEX,VN30" + (f"~date:lte:{target_date}" if target_date else "")
        idx_rows = get_json(client, "/vnmarket_prices", {"q": idx_q, "sort": "date:desc", "size": 6}).get("data") or []
        by_date: dict[str, dict[str, dict[str, Any]]] = {}
        for r in idx_rows:
            if r.get("date") and r.get("code"):
                by_date.setdefault(str(r["date"]), {})[str(r["code"])] = r
        if not by_date:
            raise MiddaySessionNotReady("VNDirect chưa có dữ liệu VNINDEX/VN30")
        resolved_date = target_date or max(by_date.keys())
        today_idx = by_date.get(resolved_date) or {}
        if require_exact_date and (
            "VNINDEX" not in today_idx
            or "VN30" not in today_idx
            or float(today_idx["VNINDEX"].get("nmValue") or 0.0) <= 0
        ):
            raise MiddaySessionNotReady(f"VNDirect chưa chốt EOD cho {resolved_date}")
        vni_r = today_idx["VNINDEX"]
        vn30_r = today_idx["VN30"]

        stock_rows = get_json(
            client,
            "/stock_prices",
            {"q": f"floor:HOSE~type:STOCK~date:{resolved_date}", "sort": "date:desc", "size": 1000},
        ).get("data") or []
        fg_idx_rows = get_json(
            client,
            "/foreigns",
            {"q": f"code:VNINDEX~type:INDEX~tradingDate:{resolved_date}", "size": 2},
        ).get("data") or []
        fg_stock_rows = get_json(
            client,
            "/foreigns",
            {"q": f"floor:HOSE~type:STOCK~tradingDate:{resolved_date}", "size": 1000},
        ).get("data") or []
        fg_etf_rows = get_json(
            client,
            "/foreigns",
            {"q": f"floor:HOSE~type:ETF~tradingDate:{resolved_date}", "size": 200},
        ).get("data") or []

    if require_exact_date and (len(stock_rows) < 200 or not fg_idx_rows or not fg_stock_rows):
        raise MiddaySessionNotReady(f"VNDirect EOD chưa đủ dữ liệu HOSE/khối ngoại cho {resolved_date}")

    fg_by_code = {str(r.get("code") or "").upper(): r for r in (*fg_stock_rows, *fg_etf_rows)}
    adv = dec = unch = ceil_cnt = floor_cnt = 0
    stock_metrics = []
    seen_codes: set[str] = set()
    for s in stock_rows:
        code = str(s.get("code") or "").strip().upper()
        if not code or code in seen_codes:
            continue
        seen_codes.add(code)
        pct = float(s.get("pctChange") or 0.0)
        vol = float(s.get("nmVolume") or 0.0)
        val = float(s.get("nmValue") or 0.0)
        close_p = float(s.get("close") or 0.0)
        ceil_p = float(s.get("ceilingPrice") or 0.0)
        fl_p = float(s.get("floorPrice") or 0.0)
        if pct > 0:
            adv += 1
        elif pct < 0:
            dec += 1
        elif vol > 0:
            unch += 1
        is_ceil = bool(close_p > 0 and ceil_p > 0 and close_p >= ceil_p - 1e-6)
        if is_ceil:
            ceil_cnt += 1
        if close_p > 0 and fl_p > 0 and close_p <= fl_p + 1e-6:
            floor_cnt += 1
        fg_r = fg_by_code.get(code) or {}
        stock_metrics.append(
            {
                "code": code,
                "pct_change": pct,
                "nm_volume": vol,
                "nm_value": val,
                "weight_val": val,
                "fg_net_val": float(fg_r.get("netVal") or 0.0),
                "fg_net_vol": float(fg_r.get("netVol") or 0.0),
                "is_ceiling": is_ceil,
            }
        )
    # Include HOSE ETFs with foreign activity in top foreign buy/sell pool
    for code, fg_r in fg_by_code.items():
        if code not in seen_codes and fg_r.get("type") == "ETF":
            stock_metrics.append(
                {
                    "code": code,
                    "pct_change": 0.0,
                    "nm_volume": 0.0,
                    "nm_value": 0.0,
                    "weight_val": 0.0,
                    "fg_net_val": float(fg_r.get("netVal") or 0.0),
                    "fg_net_vol": float(fg_r.get("netVol") or 0.0),
                    "is_ceiling": False,
                }
            )

    # Pull verified index leaders/laggards from saved EOD report JSON if present for resolved_date
    index_leaders: list[dict[str, Any]] = []
    index_laggards: list[dict[str, Any]] = []
    saved_report = output_dir / f"report-{resolved_date}.json"
    if saved_report.exists():
        rep = json.loads(saved_report.read_text(encoding="utf-8"))
        for sec_row in rep.get("index_impact", {}).get("gainers", []):
            for t in sec_row.get("tickers", []):
                index_leaders.append({"code": t["code"], "score": t["score"], "pct_change": t.get("pct_change")})
        for sec_row in rep.get("index_impact", {}).get("losers", []):
            for t in sec_row.get("tickers", []):
                index_laggards.append({"code": t["code"], "score": t["score"], "pct_change": t.get("pct_change")})
        index_leaders.sort(key=lambda x: x["score"], reverse=True)
        index_laggards.sort(key=lambda x: x["score"])

    fg_mkt = fg_idx_rows[0] if fg_idx_rows else {}
    fg_buy_bn = float(fg_mkt.get("buyVal") or 0.0) / 1e9
    fg_sell_bn = float(fg_mkt.get("sellVal") or 0.0) / 1e9
    fg_net_bn = float(fg_mkt.get("netVal") or 0.0) / 1e9

    baseline = load_recent_baseline(resolved_date, cache_dir)
    return build_market_chart_analysis(
        session_mode="eod",
        trading_date=resolved_date,
        as_of_time_vn=str(vni_r.get("time") or "15:00")[:5],
        vnindex={
            "close": round(float(vni_r["close"]), 2),
            "change": round(float(vni_r["change"]), 2),
            "pct_change": round(float(vni_r["pctChange"]), 2),
        },
        vn30={
            "close": round(float(vn30_r["close"]), 2),
            "change": round(float(vn30_r["change"]), 2),
            "pct_change": round(float(vn30_r["pctChange"]), 2),
        },
        hose_nm_value_bn=float(vni_r["nmValue"]) / 1e9,
        breadth={"advances": adv, "ceiling": ceil_cnt, "declines": dec, "floor": floor_cnt, "nochanges": unch},
        stock_metrics=stock_metrics,
        icb_map=icb_map,
        baseline=baseline,
        foreign_total={"buy_val_bn": fg_buy_bn, "sell_val_bn": fg_sell_bn, "net_val_bn": fg_net_bn},
        index_leaders=index_leaders[:3],
        index_laggards=index_laggards[:3],
        intraday_bars=None,
        bu_sd=None,
    )


def fetch_live_or_eod_analysis(
    *,
    mode: str = "auto",
    target_date: str | None = None,
    cache_dir: Path = CACHE_DIR,
    output_dir: Path = OUTPUT_DIR,
) -> dict[str, Any]:
    icb_map = load_icb_mapping_cached(cache_dir)
    if not icb_map:
        raise RuntimeError(f"Missing ICB Level 2 cache in {cache_dir / 'icb_mapping.json'}")

    if mode == "auto" and target_date is None:
        current_vn = now_vn()
        expected_today = current_vn.date().isoformat()
        if current_vn.strftime("%H:%M") >= "14:45":
            try:
                return _fetch_vndirect_eod_analysis(
                    target_date=expected_today,
                    require_exact_date=True,
                    icb_map=icb_map,
                    cache_dir=cache_dir,
                    output_dir=output_dir,
                )
            except Exception:
                pass

    if mode in ("auto", "live") and target_date is None:
        try:
            expected_today = today_vn(now_vn)
            with make_ssi_client() as ssi:
                vni_raw, vn30_raw, stocks_raw, etfs_raw = fetch_ssi_midday_raw(ssi)
            mid_snap = build_midday_snapshot(vni_raw, vn30_raw, stocks_raw, etfs_raw, expected_date=expected_today)

            # Check whether SSI stockBUVol / stockSDVol actually carry verified non-zero data!
            bu_total = 0.0
            sd_total = 0.0
            matched_vol_total = 0.0
            stock_metrics: list[dict[str, Any]] = []
            seen: set[str] = set()
            for r in (*stocks_raw, *etfs_raw):
                if parse_ssi_trading_date(r.get("tradingDate")) != expected_today:
                    continue
                sym = str(r.get("stockSymbol") or "").strip().upper()
                if not sym or sym in seen:
                    continue
                seen.add(sym)
                vol = float(r.get("nmTotalTradedQty") or 0.0)
                val = float(r.get("nmTotalTradedValue") or 0.0)
                bu = float(r.get("stockBUVol") or 0.0)
                sd = float(r.get("stockSDVol") or 0.0)
                matched_vol_total += vol
                bu_total += bu
                sd_total += sd
                matched_p = float(r.get("matchedPrice") or 0.0)
                ceil_p = float(r.get("ceiling") or 0.0)
                stock_metrics.append(
                    {
                        "code": sym,
                        "pct_change": float(r.get("priceChangePercent") or 0.0),
                        "nm_volume": vol,
                        "nm_value": val,
                        "weight_val": val,
                        "fg_net_val": float(r.get("buyForeignValue") or 0.0) - float(r.get("sellForeignValue") or 0.0),
                        "fg_net_vol": float(r.get("buyForeignQtty") or 0.0) - float(r.get("sellForeignQtty") or 0.0),
                        "is_ceiling": bool(matched_p > 0 and ceil_p > 0 and matched_p >= ceil_p),
                    }
                )

            bu_sd = None
            if (bu_total + sd_total) > 0 and matched_vol_total > 0 and (bu_total + sd_total) <= matched_vol_total * 1.15:
                bu_pct = round((bu_total / (bu_total + sd_total)) * 100.0, 1)
                bu_sd = {
                    "bu_vol_m": round(bu_total / 1e6, 2),
                    "sd_vol_m": round(sd_total / 1e6, 2),
                    "bu_pct": bu_pct,
                    "sd_pct": round(100.0 - bu_pct, 1),
                }

            baseline = load_recent_baseline(expected_today, cache_dir)
            intraday_bars = fetch_intraday_15m_bars(expected_today)
            return build_market_chart_analysis(
                session_mode="live",
                trading_date=expected_today,
                as_of_time_vn=mid_snap["as_of_time_vn"],
                vnindex=mid_snap["vnindex"],
                vn30=mid_snap["vn30"],
                hose_nm_value_bn=mid_snap["hose_nm_value_bn"],
                breadth=mid_snap["breadth"],
                stock_metrics=stock_metrics,
                icb_map=icb_map,
                baseline=baseline,
                foreign_total={
                    "buy_val_bn": mid_snap["foreign"]["buy_val_bn"],
                    "sell_val_bn": mid_snap["foreign"]["sell_val_bn"],
                    "net_val_bn": mid_snap["foreign"]["net_val_bn"],
                },
                intraday_bars=intraday_bars,
                bu_sd=bu_sd,
            )
        except MiddaySessionNotReady:
            if mode == "live":
                raise

    return _fetch_vndirect_eod_analysis(
        target_date=target_date,
        require_exact_date=False,
        icb_map=icb_map,
        cache_dir=cache_dir,
        output_dir=output_dir,
    )


def format_market_commentary(analysis: dict[str, Any], brand: dict[str, Any] | None = None) -> str:
    """Generate Image-4 style structured Vietnamese market commentary strictly from computed numbers."""
    brand_name = str((brand or {}).get("brand_name") or "AKIRA PARTNERS").strip()
    vni = analysis["vnindex"]
    vn30 = analysis["vn30"]
    br = analysis["breadth"]
    fg = analysis["foreign"]
    sec_sum = analysis["sectors_summary"]
    sec_pct = analysis["sectors_by_pct"]
    sec_fg = analysis["sectors_by_fg"]

    phase = analysis.get("session_phase") or classify_session_phase(
        analysis.get("as_of_time_vn"),
        session_mode=analysis.get("session_mode", "live"),
    )
    session_title = f"THỊ TRƯỜNG {phase}"
    direction = "tăng" if vni["change"] > 0 else ("giảm" if vni["change"] < 0 else "đi ngang")
    breadth_tone = "nghiêng về bên mua" if br["advances"] > br["declines"] else ("nghiêng về bên bán" if br["declines"] > br["advances"] else "cân bằng")

    liq_parts: list[str] = []
    if analysis.get("liq_vs_prev_pct") is not None:
        liq_parts.append(f"{analysis['liq_vs_prev_pct']:+.1f}% vs phiên trước")
    if analysis.get("liq_vs_avg5_pct") is not None:
        liq_parts.append(f"{analysis['liq_vs_avg5_pct']:+.1f}% vs TB 5 phiên")
    liq_detail = f" ({', '.join(liq_parts)}; {analysis['liq_compare_basis']})" if liq_parts else ""

    top_fg_buy_sec = [s for s in sec_fg if s["fg_net_val_bn"] > 0][:3]
    top_fg_sell_sec = [s for s in reversed(sec_fg) if s["fg_net_val_bn"] < 0][:3]
    fg_action = "mua ròng" if fg["net_val_bn"] > 0 else ("bán ròng" if fg["net_val_bn"] < 0 else "cân bằng")
    headline_fg = (
        f"Khối ngoại {fg_action} {top_fg_buy_sec[0]['sector']}"
        if fg["net_val_bn"] >= 0 and top_fg_buy_sec
        else (f"Khối ngoại bán ròng {top_fg_sell_sec[0]['sector']}" if top_fg_sell_sec else f"Khối ngoại {fg_action}")
    )

    lines = [
        f"{brand_name} | {session_title} {analysis['display_date']} ({analysis['as_of_time_vn']}): VNINDEX {direction} {vni['pct_change']:+.2f}%, {headline_fg}",
        "",
        (
            f"VNINDEX {direction} {vni['change']:+.2f}đ ({vni['pct_change']:+.2f}%) về {vni['close']:,.2f}đ "
            f"(VN30: {vn30['close']:,.2f}đ, {vn30['pct_change']:+.2f}%) với độ rộng {breadth_tone} "
            f"({br['advances']} tăng/{br['ceiling']} trần · {br['declines']} giảm/{br['floor']} sàn · {br['nochanges']} TC). "
            f"Thanh khoản khớp lệnh HOSE đạt {analysis['hose_nm_value_bn']:,.1f} tỷ{liq_detail}."
        ),
    ]

    if analysis.get("bu_sd"):
        bs = analysis["bu_sd"]
        dominant = "Mua chủ động" if bs["bu_pct"] >= bs["sd_pct"] else "Bán chủ động"
        lines.append(
            f"• Mua/Bán chủ động (SSI): {dominant} chiếm ưu thế — BU {bs['bu_pct']}% ({bs['bu_vol_m']} triệu cp) vs SD {bs['sd_pct']}% ({bs['sd_vol_m']} triệu cp)."
        )

    if analysis.get("index_leaders") or analysis.get("index_laggards"):
        ld_up = ", ".join(f"{x['code']} ({x['score']:+.2f}đ)" for x in analysis["index_leaders"][:3]) or "—"
        ld_dn = ", ".join(f"{x['code']} ({x['score']:+.2f}đ)" for x in analysis["index_laggards"][:3]) or "—"
        lines.append(f"• Tác động chỉ số: Kéo tăng {ld_up} | Gây áp lực {ld_dn}.")

    top_up_sec = [s for s in sec_pct if s["pct_change"] > 0][:3]
    top_dn_sec = [s for s in reversed(sec_pct) if s["pct_change"] < 0][:3]

    def _fmt_sec_brief(s: dict[str, Any]) -> str:
        vol_txt = f", KL {s['vol_vs_5d']:.2f}x TB5N" if s.get("vol_vs_5d") is not None else ""
        movers_txt = ", ".join(
            f"{m['code']} ({'trần' if m['is_ceiling'] else f'{m['pct_change']:+.1f}%'})"
            for m in s["notable"][:2]
        )
        tail = f": {movers_txt}" if movers_txt else ""
        return f"{s['sector']} ({s['pct_change']:+.2f}%{vol_txt}{tail})"

    lines.append(
        f"• Diễn biến {sec_sum['total']} nhóm ngành ICB cấp 2: {sec_sum['up']}/{sec_sum['total']} ngành tăng, {sec_sum['down']}/{sec_sum['total']} ngành giảm."
    )
    if top_up_sec:
        lines.append("  - Nhóm dẫn dắt: " + "; ".join(_fmt_sec_brief(s) for s in top_up_sec) + ".")
    if top_dn_sec:
        lines.append("  - Nhóm điều chỉnh mạnh: " + "; ".join(_fmt_sec_brief(s) for s in top_dn_sec) + ".")

    lines.append(
        f"• Khối ngoại HOSE: {fg_action.capitalize()} {fg['net_val_bn']:+.1f} tỷ (Mua {fg['buy_val_bn']:,.1f} tỷ / Bán {fg['sell_val_bn']:,.1f} tỷ)."
    )
    if top_fg_buy_sec:
        buy_sec_str = "; ".join(
            f"{s['sector']} ({s['fg_net_val_bn']:+.1f} tỷ"
            + (f": {', '.join(t['code'] for t in s['fg_top_buy'][:3])})" if s["fg_top_buy"] else ")")
            for s in top_fg_buy_sec
        )
        lines.append(f"  - Mua ròng mạnh: {buy_sec_str}.")
    if top_fg_sell_sec:
        sell_sec_str = "; ".join(
            f"{s['sector']} ({s['fg_net_val_bn']:+.1f} tỷ"
            + (f": {', '.join(t['code'] for t in s['fg_top_sell'][:3])})" if s["fg_top_sell"] else ")")
            for s in top_fg_sell_sec
        )
        lines.append(f"  - Bán ròng mạnh: {sell_sec_str}.")

    return "\n".join(lines)


def render_market_chart_html(
    analysis: dict[str, Any],
    brand: dict[str, Any],
    templates_dir: Path = TEMPLATES_DIR,
) -> str:
    env = Environment(
        loader=FileSystemLoader(str(templates_dir)),
        autoescape=select_autoescape(["html", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    template = env.get_template("market_chart.html")
    max_abs_pct = max((abs(s["pct_change"]) for s in analysis["sectors_by_pct"]), default=1.0)
    max_abs_pct = max(max_abs_pct, 1.0)

    phase = analysis.get("session_phase") or classify_session_phase(
        analysis.get("as_of_time_vn"),
        session_mode=analysis.get("session_mode", "live"),
    )
    vol_hot_threshold = 1.2 if (analysis["session_mode"] == "eod" or phase == "KẾT PHIÊN") else 0.75

    sector_rows = []
    for s in analysis["sectors_by_pct"]:
        bar_pct = min(100.0, round((abs(s["pct_change"]) / max_abs_pct) * 100.0, 1))
        sector_rows.append(
            {
                **s,
                "bar_pct": bar_pct,
                "cls": "pos" if s["pct_change"] > 0 else ("neg" if s["pct_change"] < 0 else "neu"),
                "vol_hot": bool(s["vol_vs_5d"] is not None and s["vol_vs_5d"] >= vol_hot_threshold),
            }
        )

    fg_buy_sectors = [s for s in analysis["sectors_by_fg"] if s["fg_net_val_bn"] > 0][:5]
    fg_sell_sectors = [s for s in reversed(analysis["sectors_by_fg"]) if s["fg_net_val_bn"] < 0][:5]

    return template.render(
        brand=brand,
        a=analysis,
        sector_rows=sector_rows,
        fg_buy_sectors=fg_buy_sectors,
        fg_sell_sectors=fg_sell_sectors,
    )


def generate_market_chart(
    *,
    mode: str = "auto",
    target_date: str | None = None,
    send_telegram: bool = False,
    dry_run: bool = False,
    brand_path: Path = BRAND_PATH,
    cache_dir: Path = CACHE_DIR,
    docs_dir: Path = DOCS_DIR,
    output_dir: Path = OUTPUT_DIR,
) -> dict[str, Any]:
    brand = json.loads(brand_path.read_text(encoding="utf-8"))
    analysis = fetch_live_or_eod_analysis(mode=mode, target_date=target_date, cache_dir=cache_dir, output_dir=output_dir)
    commentary = format_market_commentary(analysis, brand)
    html_doc = render_market_chart_html(analysis, brand)

    output_dir.mkdir(parents=True, exist_ok=True)
    suffix = "intraday" if analysis["session_mode"] == "live" else "eod"
    archive_png = docs_dir / "archive" / f"chart-{analysis['trading_date']}-{suffix}.png"
    latest_png = docs_dir / "chart-latest.png"
    render_png(html_doc, archive_png)
    shutil.copy2(archive_png, latest_png)

    note_path = output_dir / f"chart-commentary-{analysis['trading_date']}-{suffix}.txt"
    note_path.write_text(commentary + "\n", encoding="utf-8")
    json_path = output_dir / f"chart-data-{analysis['trading_date']}-{suffix}.json"
    json_path.write_text(json.dumps(analysis, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(commentary)
    print(f"\n[files] png={latest_png} | commentary={note_path} | json={json_path}")

    if send_telegram and not dry_run:
        send_report_telegram(latest_png, commentary)
        print("[telegram] Sent market chart + commentary successfully.")
    elif send_telegram and dry_run:
        print("[dry-run] Skipped Telegram send.")

    return {"analysis": analysis, "commentary": commentary, "latest_png": latest_png, "note_path": note_path}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="akira-partners-chart")
    parser.add_argument("--mode", choices=("auto", "live", "eod"), default="auto", help="auto tries SSI live then EOD")
    parser.add_argument("--date", dest="target_date", default=None, help="Specific EOD date YYYY-MM-DD")
    parser.add_argument("--dry-run", action="store_true", help="Generate PNG & commentary without Telegram send")
    parser.add_argument("--send-telegram", action="store_true", help="Send PNG chart + commentary to Telegram")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    generate_market_chart(
        mode=args.mode,
        target_date=args.target_date,
        send_telegram=args.send_telegram,
        dry_run=args.dry_run,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
