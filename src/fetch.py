from __future__ import annotations

import time
from typing import Any

import httpx

VNDIRECT_BASE = "https://api-finfo.vndirect.com.vn/v4"
REQUIRED_INDICES = ("VNINDEX", "VN30", "VNMID", "VNSML")
HOSE_NM_VALUE_MIN_BN = 1_000.0
HOSE_NM_VALUE_MAX_BN = 200_000.0
MIN_HOSE_STOCK_COUNT = 300
DEFAULT_BACKOFF = (5.0, 15.0, 30.0)
DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; AkiraPartnersEOD/1.0)",
    "Accept": "application/json",
}


class EodDataError(RuntimeError):
    """Raised when VNDirect EOD data is missing, unsynchronized, or invalid."""


def make_client(timeout: float = 20.0) -> httpx.Client:
    return httpx.Client(base_url=VNDIRECT_BASE, headers=DEFAULT_HEADERS, timeout=timeout)


def get_json(
    client: httpx.Client,
    path: str,
    params: dict[str, Any],
    *,
    max_retries: int = 3,
    backoff: tuple[float, ...] = DEFAULT_BACKOFF,
) -> dict[str, Any]:
    last_err: Exception | None = None
    for attempt in range(max_retries):
        try:
            resp = client.get(path, params=params)
            if resp.status_code in (429, 500, 502, 503, 504):
                raise httpx.HTTPStatusError(
                    f"Transient HTTP {resp.status_code} for {path}",
                    request=resp.request,
                    response=resp,
                )
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                raise EodDataError(f"Unexpected JSON root for {path}: {type(payload).__name__}")
            return payload
        except (httpx.HTTPError, ValueError, EodDataError) as exc:
            last_err = exc
            if attempt < max_retries - 1:
                delay = backoff[min(attempt, len(backoff) - 1)]
                if delay > 0:
                    time.sleep(delay)
    raise EodDataError(f"Failed GET {path} after {max_retries} attempts: {last_err}") from last_err


def fetch_latest_trading_date(client: httpx.Client) -> str:
    payload = get_json(
        client,
        "/vnmarket_prices",
        {"q": "code:VNINDEX", "sort": "date:desc", "size": 2},
    )
    rows = payload.get("data") or []
    if not rows or not rows[0].get("date"):
        raise EodDataError("VNINDEX vnmarket_prices returned no trading date")
    return str(rows[0]["date"])


def fetch_icb_mapping(client: httpx.Client) -> dict[str, str]:
    payload = get_json(
        client,
        "/industry_classification",
        {"q": "industryLevel:2", "size": 50},
    )
    mapping: dict[str, str] = {}
    for row in payload.get("data") or []:
        name = str(row.get("vietnameseName") or row.get("englishName") or "").strip()
        if not name:
            continue
        for raw_code in str(row.get("codeList") or "").split(","):
            code = raw_code.strip()
            if code:
                mapping[code] = name
    if len(mapping) < MIN_HOSE_STOCK_COUNT:
        raise EodDataError(f"ICB Level 2 mapping too small: {len(mapping)} codes")
    return mapping


def fetch_stock_prices_range(
    client: httpx.Client,
    start_date: str,
    end_date: str,
    *,
    page_size: int = 5000,
    max_retries: int = 3,
    backoff: tuple[float, ...] = DEFAULT_BACKOFF,
) -> list[dict[str, Any]]:
    base_params = {
        "q": f"floor:HOSE~type:STOCK~date:gte:{start_date}~date:lte:{end_date}",
        "sort": "date:asc",
        "size": page_size,
    }
    first = get_json(
        client,
        "/stock_prices",
        {**base_params, "page": 1},
        max_retries=max_retries,
        backoff=backoff,
    )
    total_elements = first.get("totalElements")
    total_pages = int(first.get("totalPages") or 1)
    if total_elements is None:
        raise EodDataError(f"Missing totalElements on page 1 for {start_date}..{end_date}")

    rows: list[dict[str, Any]] = list(first.get("data") or [])
    for page in range(2, total_pages + 1):
        chunk = get_json(
            client,
            "/stock_prices",
            {**base_params, "page": page},
            max_retries=max_retries,
            backoff=backoff,
        )
        rows.extend(chunk.get("data") or [])

    if len(rows) != int(total_elements):
        raise EodDataError(
            f"Truncated stock_prices for {start_date}..{end_date}: "
            f"got {len(rows)} != totalElements {total_elements}"
        )
    return rows


def fetch_ticker_price_on_date(
    client: httpx.Client,
    code: str,
    trading_date: str,
) -> dict[str, Any] | None:
    payload = get_json(
        client,
        "/stock_prices",
        {"q": f"code:{code}~date:{trading_date}", "sort": "date:desc", "size": 5},
    )
    for row in payload.get("data") or []:
        if row.get("code") == code and row.get("date") == trading_date:
            return row
    return None


def _require_positive_float(value: Any, label: str) -> float:
    if value is None:
        raise EodDataError(f"Missing required field: {label}")
    num = float(value)
    if num <= 0:
        raise EodDataError(f"Expected positive value for {label}, got {num}")
    return num


def validate_daily_bundle(
    indices_rows: list[dict[str, Any]],
    stock_rows: list[dict[str, Any]],
    foreign_index_rows: list[dict[str, Any]],
    foreign_stock_rows: list[dict[str, Any]],
    leader_laggard_rows: list[dict[str, Any]],
    *,
    target_date: str | None = None,
    min_stock_count: int = MIN_HOSE_STOCK_COUNT,
) -> dict[str, Any]:
    by_date: dict[str, dict[str, dict[str, Any]]] = {}
    for row in indices_rows:
        d = row.get("date")
        c = row.get("code")
        if d and c in REQUIRED_INDICES:
            by_date.setdefault(str(d), {})[str(c)] = row

    sorted_dates = sorted(by_date.keys(), reverse=True)
    if not sorted_dates:
        raise EodDataError("No index rows returned from vnmarket_prices")

    trading_date = target_date or sorted_dates[0]
    if trading_date not in by_date:
        raise EodDataError(f"Target trading_date {trading_date} not present in vnmarket_prices")

    today_indices = by_date[trading_date]
    missing_indices = [code for code in REQUIRED_INDICES if code not in today_indices]
    if missing_indices:
        raise EodDataError(f"Missing core indices for {trading_date}: {missing_indices}")

    for code in REQUIRED_INDICES:
        _require_positive_float(today_indices[code].get("close"), f"{code}.close")

    prev_candidates = [d for d in sorted_dates if d < trading_date and "VNINDEX" in by_date[d]]
    if not prev_candidates:
        raise EodDataError(f"Missing previous VNINDEX session before {trading_date}")
    prev_trading_date = prev_candidates[0]
    prev_vnindex = by_date[prev_trading_date]["VNINDEX"]

    # Unit guard: VNDirect nmValue is in VND (dividing by 1e9 yields billion VND).
    today_nm_bn = _require_positive_float(today_indices["VNINDEX"].get("nmValue"), "VNINDEX.nmValue") / 1e9
    prev_nm_bn = _require_positive_float(prev_vnindex.get("nmValue"), "prev_VNINDEX.nmValue") / 1e9
    for label, val_bn in (("today", today_nm_bn), ("prev", prev_nm_bn)):
        if not (HOSE_NM_VALUE_MIN_BN <= val_bn <= HOSE_NM_VALUE_MAX_BN):
            raise EodDataError(
                f"HOSE {label} nmValue out of sanity range [{HOSE_NM_VALUE_MIN_BN}, {HOSE_NM_VALUE_MAX_BN}] bn: "
                f"{val_bn:.2f} bn (possible 1000x unit mismatch)"
            )

    if len(stock_rows) < min_stock_count:
        raise EodDataError(f"Insufficient HOSE stock_prices rows: {len(stock_rows)} < {min_stock_count}")
    bad_stock_dates = {str(r.get("date")) for r in stock_rows if r.get("date") != trading_date}
    if bad_stock_dates:
        raise EodDataError(f"Unsynchronized stock_prices dates {bad_stock_dates} != {trading_date}")

    fg_by_date = {
        str(r.get("tradingDate")): r
        for r in foreign_index_rows
        if r.get("code") == "VNINDEX" and r.get("type") == "INDEX" and r.get("tradingDate")
    }
    if trading_date not in fg_by_date:
        raise EodDataError(f"Missing VNINDEX foreign summary for {trading_date}")
    fg_today = fg_by_date[trading_date]
    if fg_today.get("netVal") is None:
        raise EodDataError(f"Missing VNINDEX foreign netVal for {trading_date}")
    if abs(float(fg_today["netVal"]) / 1e9) > HOSE_NM_VALUE_MAX_BN:
        raise EodDataError(f"Foreign netVal out of sanity range: {fg_today['netVal']}")
    prev_fg_dates = sorted((d for d in fg_by_date if d < trading_date), reverse=True)
    fg_prev = fg_by_date[prev_fg_dates[0]] if prev_fg_dates else None

    if not foreign_stock_rows:
        raise EodDataError(f"Missing per-stock foreign rows for {trading_date}")
    bad_fg_dates = {str(r.get("tradingDate")) for r in foreign_stock_rows if r.get("tradingDate") != trading_date}
    if bad_fg_dates:
        raise EodDataError(f"Unsynchronized foreign stock dates {bad_fg_dates} != {trading_date}")

    if len(leader_laggard_rows) < min_stock_count:
        raise EodDataError(
            f"Insufficient leader_laggard rows for {trading_date}: {len(leader_laggard_rows)} < {min_stock_count}"
        )
    bad_ll_dates = {str(r.get("tradingDate")) for r in leader_laggard_rows if r.get("tradingDate") != trading_date}
    if bad_ll_dates:
        raise EodDataError(f"Unsynchronized leader_laggard dates {bad_ll_dates} != {trading_date}")

    return {
        "trading_date": trading_date,
        "prev_trading_date": prev_trading_date,
        "indices": today_indices,
        "prev_vnindex": prev_vnindex,
        "foreign_market": fg_today,
        "prev_foreign_market": fg_prev,
        "stocks": stock_rows,
        "foreign_stocks": foreign_stock_rows,
        "leader_laggard": leader_laggard_rows,
    }


def fetch_daily_bundle(
    client: httpx.Client,
    *,
    target_date: str | None = None,
    max_retries: int = 3,
    backoff: tuple[float, ...] = DEFAULT_BACKOFF,
) -> dict[str, Any]:
    last_err: Exception | None = None
    for attempt in range(max_retries):
        try:
            idx_q = f"code:{','.join(REQUIRED_INDICES)}"
            if target_date:
                idx_q += f"~date:lte:{target_date}"
            indices_rows = get_json(
                client,
                "/vnmarket_prices",
                {"q": idx_q, "sort": "date:desc", "size": 16},
                max_retries=1,
            ).get("data") or []

            if not indices_rows:
                raise EodDataError("Empty vnmarket_prices response")
            resolved_date = target_date or str(indices_rows[0]["date"])

            stock_rows = get_json(
                client,
                "/stock_prices",
                {"q": f"floor:HOSE~type:STOCK~date:{resolved_date}", "sort": "date:desc", "size": 1000},
                max_retries=1,
            ).get("data") or []

            fg_idx_q = "code:VNINDEX~type:INDEX"
            if target_date:
                fg_idx_q += f"~tradingDate:lte:{target_date}"
            foreign_index_rows = get_json(
                client,
                "/foreigns",
                {"q": fg_idx_q, "sort": "tradingDate:desc", "size": 5},
                max_retries=1,
            ).get("data") or []

            foreign_stock_rows = get_json(
                client,
                "/foreigns",
                {"q": f"floor:HOSE~type:STOCK~tradingDate:{resolved_date}", "sort": "tradingDate:desc", "size": 1000},
                max_retries=1,
            ).get("data") or []

            leader_laggard_rows = get_json(
                client,
                "/leader_laggard",
                {"q": f"indexCode:VNINDEX~tradingDate:{resolved_date}", "sort": "tradingDate:desc", "size": 1000},
                max_retries=1,
            ).get("data") or []

            return validate_daily_bundle(
                indices_rows,
                stock_rows,
                foreign_index_rows,
                foreign_stock_rows,
                leader_laggard_rows,
                target_date=resolved_date,
            )
        except (EodDataError, httpx.HTTPError, ValueError) as exc:
            last_err = exc
            if attempt < max_retries - 1:
                delay = backoff[min(attempt, len(backoff) - 1)]
                if delay > 0:
                    time.sleep(delay)

    raise EodDataError(f"EOD validation failed after {max_retries} attempts: {last_err}") from last_err
