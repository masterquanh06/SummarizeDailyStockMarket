from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from src.telegram import send_text_telegram

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BRAND_PATH = PROJECT_ROOT / "config" / "brand.json"
STATE_PATH = PROJECT_ROOT / "state" / "last_midday_sent.json"

VN_TZ = timezone(timedelta(hours=7))

SSI_BASE = "https://iboard-query.ssi.com.vn"
SSI_VNINDEX_PATH = "/exchange-index/VNINDEX?hasHistory=false"
SSI_VN30_PATH = "/exchange-index/VN30?hasHistory=false"
SSI_HOSE_STOCKS_PATH = "/stock/exchange/hose"
SSI_HOSE_ETFS_PATH = "/stock/type/e/hose"

SSI_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://iboard.ssi.com.vn",
    "Referer": "https://iboard.ssi.com.vn/",
}

DEFAULT_BACKOFF = (2.0, 5.0, 10.0)
HOSE_NM_VALUE_MAX_BN = 200_000.0
MIN_HOSE_STOCK_COUNT = 300
MIN_STOCK_DATE_SYNC_RATIO = 0.95
MIN_ETF_DATE_SYNC_RATIO = 0.90
TOP_FOREIGN_N = 3
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class MiddayDataError(RuntimeError):
    """Raised when SSI intraday payload is unreachable, malformed, or fails unit sanity."""


class MiddaySessionNotReady(RuntimeError):
    """Raised when no active session matches expected_date (holiday, weekend, pre-open, stale)."""


def now_vn() -> datetime:
    return datetime.now(VN_TZ)


def today_vn(now_fn: Callable[[], datetime] = now_vn) -> str:
    current = now_fn()
    if current.tzinfo is None:
        current = current.replace(tzinfo=VN_TZ)
    else:
        current = current.astimezone(VN_TZ)
    return current.date().isoformat()


def _parse_strict_iso_date(raw: str) -> date:
    s = raw.strip()
    if not _ISO_DATE_RE.fullmatch(s):
        raise ValueError(f"Invalid date {raw!r}; expected YYYY-MM-DD")
    return date.fromisoformat(s)


def epoch_ms_to_vn_datetime(epoch_ms: Any) -> datetime | None:
    if epoch_ms is None or isinstance(epoch_ms, bool):
        return None
    try:
        ms = float(epoch_ms)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(ms) or ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000.0, tz=VN_TZ)
    except (OverflowError, OSError, ValueError):
        return None


def parse_ssi_trading_date(raw: Any) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if len(s) == 8 and s.isdigit():
        try:
            return date(int(s[0:4]), int(s[4:6]), int(s[6:8])).isoformat()
        except ValueError:
            return None
    try:
        return date.fromisoformat(s).isoformat()
    except ValueError:
        return None


def _to_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _to_non_negative_int(value: Any, label: str) -> int:
    if value is None or isinstance(value, bool):
        raise MiddayDataError(f"Missing required integer field: {label}")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise MiddayDataError(f"Invalid integer field {label}: {value!r}")
        num = int(value)
    else:
        try:
            num = int(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise MiddayDataError(f"Invalid integer field {label}: {value!r}") from exc
    if num < 0:
        raise MiddayDataError(f"Negative value for {label}: {num}")
    return num


def _normalize_zero(val: float) -> float:
    return 0.0 if val == 0.0 else val


def _fmt_signed(val: float, decimals: int = 2, suffix: str = "") -> str:
    rounded = _normalize_zero(round(float(val), decimals))
    if rounded > 0:
        return f"+{rounded:,.{decimals}f}{suffix}"
    if rounded < 0:
        return f"-{abs(rounded):,.{decimals}f}{suffix}"
    return f"{0.0:,.{decimals}f}{suffix}"


def _format_foreign_summary(net_val_bn: float) -> str:
    rounded = _normalize_zero(round(float(net_val_bn), 1))
    if rounded > 0:
        return f"Mua ròng +{rounded:,.1f} tỷ"
    if rounded < 0:
        return f"Bán ròng -{abs(rounded):,.1f} tỷ"
    return "Cân bằng 0.0 tỷ"


def make_ssi_client(timeout: float = 15.0) -> httpx.Client:
    return httpx.Client(base_url=SSI_BASE, headers=SSI_HEADERS, timeout=timeout, follow_redirects=True)


def get_ssi_data(
    client: httpx.Client,
    path: str,
    *,
    max_retries: int = 3,
    backoff: tuple[float, ...] = DEFAULT_BACKOFF,
) -> Any:
    last_err: Exception | None = None
    for attempt in range(max_retries):
        try:
            resp = client.get(path)
            if resp.status_code in (429, 500, 502, 503, 504):
                raise httpx.HTTPStatusError(
                    f"Transient HTTP {resp.status_code} for {path}",
                    request=resp.request,
                    response=resp,
                )
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                raise MiddayDataError(f"Unexpected SSI JSON root for {path}: {type(payload).__name__}")
            code = payload.get("code")
            if code is not None and str(code).upper() != "SUCCESS":
                raise MiddayDataError(f"SSI API error for {path}: code={code} message={payload.get('message')}")
            if "data" not in payload:
                raise MiddayDataError(f"Missing 'data' key in SSI response for {path}")
            return payload["data"]
        except (httpx.HTTPError, ValueError, MiddayDataError) as exc:
            last_err = exc
            if attempt < max_retries - 1:
                delay = backoff[min(attempt, len(backoff) - 1)]
                if delay > 0:
                    time.sleep(delay)
    raise MiddayDataError(f"Failed GET {path} after {max_retries} attempts: {last_err}") from last_err


def fetch_ssi_midday_raw(
    client: httpx.Client,
    *,
    max_retries: int = 3,
    backoff: tuple[float, ...] = DEFAULT_BACKOFF,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    vnindex_data = get_ssi_data(client, SSI_VNINDEX_PATH, max_retries=max_retries, backoff=backoff)
    vn30_data = get_ssi_data(client, SSI_VN30_PATH, max_retries=max_retries, backoff=backoff)
    stock_rows = get_ssi_data(client, SSI_HOSE_STOCKS_PATH, max_retries=max_retries, backoff=backoff)
    etf_rows = get_ssi_data(client, SSI_HOSE_ETFS_PATH, max_retries=max_retries, backoff=backoff)

    if not isinstance(vnindex_data, dict):
        raise MiddayDataError(f"Expected dict for VNINDEX data, got {type(vnindex_data).__name__}")
    if not isinstance(vn30_data, dict):
        raise MiddayDataError(f"Expected dict for VN30 data, got {type(vn30_data).__name__}")
    if not isinstance(stock_rows, list):
        raise MiddayDataError(f"Expected list for HOSE stocks, got {type(stock_rows).__name__}")
    if not isinstance(etf_rows, list):
        raise MiddayDataError(f"Expected list for HOSE ETFs, got {type(etf_rows).__name__}")
    return vnindex_data, vn30_data, stock_rows, etf_rows


def _extract_index_change(row: dict[str, Any], current_val: float, label: str) -> tuple[float, float]:
    chg = _to_finite_float(row.get("change"))
    pct = _to_finite_float(row.get("changePercent"))
    prev = _to_finite_float(row.get("prevIndexValue"))

    if chg is None:
        if prev is not None and prev > 0:
            chg = current_val - prev
        else:
            raise MiddayDataError(f"Missing {label} change and prevIndexValue")
    if pct is None:
        if prev is not None and prev > 0:
            pct = (chg / prev) * 100.0
        else:
            derived_prev = current_val - chg
            pct = (chg / derived_prev) * 100.0 if derived_prev > 0 else 0.0
    return chg, pct


def build_midday_snapshot(
    vnindex_data: dict[str, Any],
    vn30_data: dict[str, Any],
    stock_rows: list[dict[str, Any]],
    etf_rows: list[dict[str, Any]],
    *,
    expected_date: str,
    min_stock_count: int = MIN_HOSE_STOCK_COUNT,
) -> dict[str, Any]:
    if not isinstance(vnindex_data, dict) or not isinstance(vn30_data, dict):
        raise MiddayDataError("VNINDEX and VN30 payloads must be dicts")
    if not isinstance(stock_rows, list) or not isinstance(etf_rows, list):
        raise MiddayDataError("HOSE stocks and ETFs payloads must be lists")

    expected_d = date.fromisoformat(expected_date)
    expected_date = expected_d.isoformat()

    vni_dt = epoch_ms_to_vn_datetime(vnindex_data.get("time"))
    vn30_dt = epoch_ms_to_vn_datetime(vn30_data.get("time"))
    if vni_dt is None or vn30_dt is None:
        raise MiddaySessionNotReady("missing VNINDEX or VN30 timestamp")

    vni_date = vni_dt.date().isoformat()
    vn30_date = vn30_dt.date().isoformat()
    if vni_date != expected_date or vn30_date != expected_date:
        raise MiddaySessionNotReady(
            f"index timestamps VNINDEX={vni_date}, VN30={vn30_date} != expected {expected_date}"
        )

    dict_stocks = [r for r in stock_rows if isinstance(r, dict)]
    if not dict_stocks:
        raise MiddaySessionNotReady("empty HOSE stock rows")

    matching_stocks = [r for r in dict_stocks if parse_ssi_trading_date(r.get("tradingDate")) == expected_date]
    stock_sync_ratio = len(matching_stocks) / len(dict_stocks)
    if not matching_stocks or stock_sync_ratio < MIN_STOCK_DATE_SYNC_RATIO:
        stock_dates = {parse_ssi_trading_date(r.get("tradingDate")) for r in dict_stocks}
        raise MiddaySessionNotReady(
            f"HOSE stock tradingDate {sorted(str(d) for d in stock_dates)} != expected {expected_date}"
            f" ({len(matching_stocks)}/{len(dict_stocks)} matched)"
        )

    dict_etfs = [r for r in etf_rows if isinstance(r, dict)]
    matching_etfs: list[dict[str, Any]] = []
    if dict_etfs:
        matching_etfs = [r for r in dict_etfs if parse_ssi_trading_date(r.get("tradingDate")) == expected_date]
        etf_sync_ratio = len(matching_etfs) / len(dict_etfs)
        if not matching_etfs or etf_sync_ratio < MIN_ETF_DATE_SYNC_RATIO:
            etf_dates = {parse_ssi_trading_date(r.get("tradingDate")) for r in dict_etfs}
            raise MiddaySessionNotReady(
                f"HOSE ETF tradingDate {sorted(str(d) for d in etf_dates)} != expected {expected_date}"
                f" ({len(matching_etfs)}/{len(dict_etfs)} matched)"
            )

    vni_val = _to_finite_float(vnindex_data.get("indexValue"))
    vn30_val = _to_finite_float(vn30_data.get("indexValue"))
    if vni_val is None or vni_val <= 0 or vn30_val is None or vn30_val <= 0:
        raise MiddaySessionNotReady(f"inactive index values VNINDEX={vni_val}, VN30={vn30_val}")

    total_val_vnd = _to_finite_float(vnindex_data.get("totalValue"))
    if total_val_vnd is None or total_val_vnd <= 0:
        raise MiddaySessionNotReady(f"HOSE matched totalValue missing or <= 0 ({total_val_vnd})")

    nm_value_bn = total_val_vnd / 1e9
    if nm_value_bn > HOSE_NM_VALUE_MAX_BN:
        raise MiddayDataError(
            f"HOSE matched value out of sanity range: {nm_value_bn:.2f} bn > {HOSE_NM_VALUE_MAX_BN} bn"
        )

    if len(matching_stocks) < min_stock_count:
        raise MiddayDataError(f"Insufficient HOSE stock rows: {len(matching_stocks)} < {min_stock_count}")

    vni_chg, vni_pct = _extract_index_change(vnindex_data, vni_val, "VNINDEX")
    vn30_chg, vn30_pct = _extract_index_change(vn30_data, vn30_val, "VN30")

    advances = _to_non_negative_int(vnindex_data.get("advances"), "VNINDEX.advances")
    declines = _to_non_negative_int(vnindex_data.get("declines"), "VNINDEX.declines")
    nochanges = _to_non_negative_int(vnindex_data.get("nochanges"), "VNINDEX.nochanges")
    raw_ceiling = vnindex_data.get("ceiling")
    raw_floor = vnindex_data.get("floor")
    ceiling = 0 if raw_ceiling is None else _to_non_negative_int(raw_ceiling, "VNINDEX.ceiling")
    floor = 0 if raw_floor is None else _to_non_negative_int(raw_floor, "VNINDEX.floor")

    seen_symbols: set[str] = set()
    total_buy_vnd = 0.0
    total_sell_vnd = 0.0
    net_by_symbol: list[tuple[str, float]] = []

    for row in (*matching_stocks, *matching_etfs):
        sym = str(row.get("stockSymbol") or row.get("symbol") or "").strip().upper()
        if not sym or sym in seen_symbols:
            continue
        seen_symbols.add(sym)

        raw_buy = _to_finite_float(row.get("buyForeignValue"))
        raw_sell = _to_finite_float(row.get("sellForeignValue"))
        if raw_buy is not None and raw_buy < 0:
            raise MiddayDataError(f"Negative buyForeignValue for {sym}: {raw_buy}")
        if raw_sell is not None and raw_sell < 0:
            raise MiddayDataError(f"Negative sellForeignValue for {sym}: {raw_sell}")
        buy_v = raw_buy or 0.0
        sell_v = raw_sell or 0.0
        total_buy_vnd += buy_v
        total_sell_vnd += sell_v
        net_by_symbol.append((sym, buy_v - sell_v))

    buy_val_bn = total_buy_vnd / 1e9
    sell_val_bn = total_sell_vnd / 1e9
    foreign_net_bn = (total_buy_vnd - total_sell_vnd) / 1e9
    if max(buy_val_bn, sell_val_bn, abs(foreign_net_bn)) > HOSE_NM_VALUE_MAX_BN:
        raise MiddayDataError(
            f"Foreign value out of sanity range: buy={buy_val_bn:.2f} bn, sell={sell_val_bn:.2f} bn, net={foreign_net_bn:.2f} bn"
        )

    vni_buy_fq = _to_finite_float(vnindex_data.get("totalBuyForeignQtty")) or 0.0
    vni_sell_fq = _to_finite_float(vnindex_data.get("totalSellForeignQtty")) or 0.0
    if (vni_buy_fq + vni_sell_fq) > 1000 and total_buy_vnd == 0.0 and total_sell_vnd == 0.0:
        raise MiddayDataError(
            f"Foreign value missing across HOSE rows despite VNINDEX foreign qtty ({vni_buy_fq + vni_sell_fq:.0f})"
        )

    top_buy_raw = sorted((item for item in net_by_symbol if item[1] > 0), key=lambda x: (-x[1], x[0]))[:TOP_FOREIGN_N]
    top_sell_raw = sorted((item for item in net_by_symbol if item[1] < 0), key=lambda x: (x[1], x[0]))[:TOP_FOREIGN_N]

    return {
        "trading_date": expected_date,
        "display_date": expected_d.strftime("%d/%m/%Y"),
        "as_of_time_vn": vni_dt.strftime("%H:%M"),
        "as_of_iso_vn": vni_dt.isoformat(timespec="seconds"),
        "vnindex": {
            "close": round(vni_val, 2),
            "change": _normalize_zero(round(vni_chg, 2)),
            "pct_change": _normalize_zero(round(vni_pct, 2)),
        },
        "vn30": {
            "close": round(vn30_val, 2),
            "change": _normalize_zero(round(vn30_chg, 2)),
            "pct_change": _normalize_zero(round(vn30_pct, 2)),
        },
        "hose_nm_value_bn": round(nm_value_bn, 1),
        "foreign": {
            "net_val_bn": _normalize_zero(round(foreign_net_bn, 1)),
            "buy_val_bn": round(total_buy_vnd / 1e9, 1),
            "sell_val_bn": round(total_sell_vnd / 1e9, 1),
            "top_buy": [
                {"code": sym, "net_val_bn": round(net_vnd / 1e9, 1), "net_vnd": net_vnd}
                for sym, net_vnd in top_buy_raw
            ],
            "top_sell": [
                {"code": sym, "net_val_bn": round(net_vnd / 1e9, 1), "net_vnd": net_vnd}
                for sym, net_vnd in top_sell_raw
            ],
        },
        "breadth": {
            "advances": advances,
            "ceiling": ceiling,
            "declines": declines,
            "floor": floor,
            "nochanges": nochanges,
        },
    }


def _foreign_item_net(item: dict[str, Any]) -> tuple[bool, float | None]:
    has_key = ("net_vnd" in item) or ("net_val_bn" in item)
    if not has_key:
        return False, None
    net_vnd = _to_finite_float(item.get("net_vnd")) if "net_vnd" in item else None
    if net_vnd is not None:
        return True, net_vnd
    net_bn = _to_finite_float(item.get("net_val_bn")) if "net_val_bn" in item else None
    return True, net_bn


def format_midday_message(snapshot: dict[str, Any], brand: dict[str, Any]) -> str:
    brand_name = str(brand.get("brand_name") or "AKIRA PARTNERS").strip()
    vni = snapshot["vnindex"]
    vn30 = snapshot["vn30"]
    fg = snapshot["foreign"]
    br = snapshot["breadth"]

    buy_codes: list[str] = []
    for item in fg.get("top_buy") or []:
        if not isinstance(item, dict):
            continue
        has_net, net = _foreign_item_net(item)
        if (not has_net) or (net is not None and net > 0):
            code = str(item.get("code") or "").strip()
            if code and code not in buy_codes:
                buy_codes.append(code)

    sell_codes: list[str] = []
    for item in fg.get("top_sell") or []:
        if not isinstance(item, dict):
            continue
        has_net, net = _foreign_item_net(item)
        if (not has_net) or (net is not None and net < 0):
            code = str(item.get("code") or "").strip()
            if code and code not in sell_codes:
                sell_codes.append(code)

    buy_str = ", ".join(buy_codes[:TOP_FOREIGN_N]) or "—"
    sell_str = ", ".join(sell_codes[:TOP_FOREIGN_N]) or "—"

    lines = [
        f"{brand_name} | KẾT PHIÊN SÁNG {snapshot['display_date']} ({snapshot['as_of_time_vn']})",
        (
            f"• VNINDEX: {vni['close']:,.2f} ({_fmt_signed(vni['change'], 2)} / {_fmt_signed(vni['pct_change'], 2, '%')})"
            f" | VN30: {vn30['close']:,.2f} ({_fmt_signed(vn30['change'], 2)} / {_fmt_signed(vn30['pct_change'], 2, '%')})"
        ),
        f"• GTGD khớp lệnh HOSE: {snapshot['hose_nm_value_bn']:,.1f} tỷ",
        f"• Khối ngoại: {_format_foreign_summary(fg['net_val_bn'])} (Mua: {buy_str} | Bán: {sell_str})",
        (
            f"• Độ rộng HOSE: {br['advances']} tăng ({br['ceiling']} trần)"
            f" · {br['declines']} giảm ({br['floor']} sàn)"
            f" · {br['nochanges']} tham chiếu"
        ),
    ]
    return "\n".join(lines)


def load_last_midday_date(state_path: Path = STATE_PATH) -> str | None:
    if not state_path.exists():
        return None
    data = json.loads(state_path.read_text(encoding="utf-8"))
    return str(data["last_date"]) if data.get("last_date") else None


def save_last_midday_date(trading_date: str, state_path: Path = STATE_PATH) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "last_date": trading_date,
        "updated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    state_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def cmd_midday(
    *,
    dry_run: bool = False,
    force: bool = False,
    send_telegram: bool = False,
    as_of: str | None = None,
    now_fn: Callable[[], datetime] = now_vn,
    brand_path: Path = BRAND_PATH,
    state_path: Path = STATE_PATH,
    min_stock_count: int = MIN_HOSE_STOCK_COUNT,
) -> int:
    if as_of is not None:
        if send_telegram:
            raise ValueError("--as-of cannot be combined with --send-telegram (prevents sending stale session data)")
        expected_date = _parse_strict_iso_date(as_of).isoformat()
    else:
        expected_date = today_vn(now_fn)

    last_sent = load_last_midday_date(state_path)
    if as_of is None and not force and last_sent and expected_date <= last_sent:
        print(f"[skip] Bản tin hết phiên sáng {expected_date} đã gửi (last_date={last_sent}) — thoát 0.")
        return 0

    brand = json.loads(brand_path.read_text(encoding="utf-8"))

    with make_ssi_client() as client:
        vnindex_data, vn30_data, stock_rows, etf_rows = fetch_ssi_midday_raw(client)

    try:
        snapshot = build_midday_snapshot(
            vnindex_data,
            vn30_data,
            stock_rows,
            etf_rows,
            expected_date=expected_date,
            min_stock_count=min_stock_count,
        )
    except MiddaySessionNotReady as exc:
        print(f"[skip] Chưa có dữ liệu phiên giao dịch hợp lệ cho {expected_date}: {exc} — thoát 0.")
        return 0

    message = format_midday_message(snapshot, brand)
    print(message)

    if send_telegram and not dry_run:
        send_text_telegram(message)
        print("[telegram] Sent midday text alert successfully.")
    elif send_telegram and dry_run:
        print("[dry-run] Skipped Telegram send.")

    if send_telegram and not dry_run and as_of is None:
        save_last_midday_date(expected_date, state_path)
        print(f"[state] Updated {state_path} -> {expected_date}")
    elif dry_run:
        print("[dry-run] State file not modified.")
    elif as_of is not None:
        print("[as-of] State file not modified.")
    else:
        print("[preview] Telegram not enabled; state file not modified.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="akira-partners-midday")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print 5-line midday alert without sending Telegram or modifying state/last_midday_sent.json",
    )
    parser.add_argument(
        "--send-telegram",
        action="store_true",
        help="Send 5-line plain text midday alert via Telegram Bot API",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Ignore state/last_midday_sent.json duplicate-date guard",
    )
    parser.add_argument(
        "--as-of",
        default=None,
        help="Override expected trading date YYYY-MM-DD for offline/dry-run testing (forbidden with --send-telegram)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.as_of is not None:
        if args.send_telegram:
            parser.error("--as-of cannot be combined with --send-telegram (prevents sending stale session data)")
        try:
            _parse_strict_iso_date(args.as_of)
        except ValueError:
            parser.error(f"Invalid --as-of date {args.as_of!r}; expected YYYY-MM-DD")
    return cmd_midday(
        dry_run=args.dry_run,
        force=args.force,
        send_telegram=args.send_telegram,
        as_of=args.as_of,
    )


if __name__ == "__main__":
    sys.exit(main())
