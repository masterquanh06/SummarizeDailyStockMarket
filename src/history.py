from __future__ import annotations

import calendar
import csv
import gzip
import json
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

CSV_COLUMNS = ("date", "code", "basic_price", "close", "ad_close", "nm_volume", "nm_value", "pct_change")
CA_TRIGGER_DIFF_RATIO = 0.002
CA_MIN_FACTOR_DIFF = 0.001


def _prices_dir(cache_dir: Path) -> Path:
    return cache_dir / "prices"


def _ca_path(cache_dir: Path) -> Path:
    return cache_dir / "corporate_actions.json"


def _icb_path(cache_dir: Path) -> Path:
    return cache_dir / "icb_mapping.json"


def normalize_price_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "date": str(row["date"]),
        "code": str(row["code"]),
        "basic_price": float(row.get("basicPrice") if "basicPrice" in row else row.get("basic_price") or 0.0),
        "close": float(row.get("close") or 0.0),
        "ad_close": float(row.get("adClose") if "adClose" in row else row.get("ad_close") or 0.0),
        "nm_volume": float(row.get("nmVolume") if "nmVolume" in row else row.get("nm_volume") or 0.0),
        "nm_value": float(row.get("nmValue") if "nmValue" in row else row.get("nm_value") or 0.0),
        "pct_change": float(row.get("pctChange") if "pctChange" in row else row.get("pct_change") or 0.0),
    }


def read_month_file(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
        for raw in csv.DictReader(fh):
            rows.append(
                {
                    "date": raw["date"],
                    "code": raw["code"],
                    "basic_price": float(raw["basic_price"]),
                    "close": float(raw["close"]),
                    "ad_close": float(raw["ad_close"]),
                    "nm_volume": float(raw["nm_volume"]),
                    "nm_value": float(raw["nm_value"]),
                    "pct_change": float(raw["pct_change"]),
                }
            )
    return rows


def write_month_file(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    dedup: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        norm = normalize_price_row(row)
        dedup[(norm["date"], norm["code"])] = norm
    ordered = sorted(dedup.values(), key=lambda r: (r["date"], r["code"]))
    with gzip.open(path, "wt", encoding="utf-8", newline="", compresslevel=9) as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(ordered)


def load_corporate_actions(cache_dir: Path) -> dict[str, Any]:
    path = _ca_path(cache_dir)
    if not path.exists():
        return {"backfill_as_of_date": "", "actions": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def save_corporate_actions(cache_dir: Path, payload: dict[str, Any]) -> None:
    path = _ca_path(cache_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")


def load_icb_cache(cache_dir: Path) -> dict[str, Any] | None:
    path = _icb_path(cache_dir)
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def save_icb_cache(cache_dir: Path, updated_date: str, mapping: dict[str, str]) -> None:
    path = _icb_path(cache_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"updated_date": updated_date, "mapping": mapping}, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )


def iter_month_ranges(start: date, end: date) -> list[tuple[str, str, str]]:
    ranges: list[tuple[str, str, str]] = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        last_day = calendar.monthrange(year, month)[1]
        m_start = max(start, date(year, month, 1))
        m_end = min(end, date(year, month, last_day))
        ranges.append((f"{year:04d}-{month:02d}", m_start.isoformat(), m_end.isoformat()))
        if month == 12:
            year += 1
            month = 1
        else:
            month += 1
    return ranges


def backfill_history(
    cache_dir: Path,
    end_date: date,
    fetch_range_fn: Callable[[str, str], list[dict[str, Any]]],
    *,
    years: int = 5,
    extra_days: int = 15,
) -> dict[str, Any]:
    start_date = end_date - timedelta(days=years * 365 + extra_days)
    total_rows = 0
    max_date = ""
    codes: set[str] = set()
    months_written = 0

    for ym, m_start, m_end in iter_month_ranges(start_date, end_date):
        rows = fetch_range_fn(m_start, m_end)
        if not rows:
            continue
        norm_rows = [normalize_price_row(r) for r in rows]
        write_month_file(_prices_dir(cache_dir) / f"{ym}.csv.gz", norm_rows)
        months_written += 1
        total_rows += len(norm_rows)
        for r in norm_rows:
            codes.add(r["code"])
            if r["date"] > max_date:
                max_date = r["date"]

    # Backfill already embeds VNDirect adClose adjusted as of max_date; reset older actions to avoid double scaling.
    ca_data = load_corporate_actions(cache_dir)
    kept_actions: dict[str, dict[str, float]] = {}
    for code, events in ca_data.get("actions", {}).items():
        future = {d: f for d, f in events.items() if d > max_date}
        if future:
            kept_actions[code] = future
    save_corporate_actions(cache_dir, {"backfill_as_of_date": max_date, "actions": kept_actions})

    return {
        "start_date": start_date.isoformat(),
        "backfill_as_of_date": max_date,
        "months_written": months_written,
        "total_rows": total_rows,
        "unique_codes": len(codes),
    }


def _find_prev_session_by_code(cache_dir: Path, trading_date: str) -> dict[str, dict[str, Any]]:
    prices_dir = _prices_dir(cache_dir)
    if not prices_dir.exists():
        return {}
    ym = trading_date[:7]
    candidates = sorted((p for p in prices_dir.glob("*.csv.gz") if p.stem.removesuffix(".csv") <= ym), reverse=True)
    latest_by_code: dict[str, dict[str, Any]] = {}
    # Checking the 2 most recent month files covers long holidays (e.g., Tet across Jan/Feb).
    for path in candidates[:2]:
        for row in read_month_file(path):
            if row["date"] >= trading_date:
                continue
            prev = latest_by_code.get(row["code"])
            if prev is None or row["date"] > prev["date"]:
                latest_by_code[row["code"]] = row
    return latest_by_code


def upsert_trading_day(
    cache_dir: Path,
    trading_date: str,
    stock_rows: list[dict[str, Any]],
    *,
    fetch_prev_price_fn: Callable[[str, str], dict[str, Any] | None] | None = None,
) -> list[dict[str, Any]]:
    prev_by_code = _find_prev_session_by_code(cache_dir, trading_date)
    norm_today = [normalize_price_row(r) for r in stock_rows]

    month_path = _prices_dir(cache_dir) / f"{trading_date[:7]}.csv.gz"
    existing = read_month_file(month_path)
    write_month_file(month_path, existing + norm_today)

    ca_data = load_corporate_actions(cache_dir)
    backfill_as_of = str(ca_data.get("backfill_as_of_date") or "")
    actions: dict[str, dict[str, float]] = ca_data.setdefault("actions", {})
    detected: list[dict[str, Any]] = []

    if trading_date > backfill_as_of and fetch_prev_price_fn is not None:
        for row in norm_today:
            prev = prev_by_code.get(row["code"])
            if not prev or prev["close"] <= 0 or row["basic_price"] <= 0:
                continue
            if abs(row["basic_price"] - prev["close"]) / prev["close"] <= CA_TRIGGER_DIFF_RATIO:
                continue

            # Query VNDirect for prev_date to obtain exact adClose/close factor (avoids tick rounding & exchange-transfer false positives).
            vnd_prev = fetch_prev_price_fn(row["code"], prev["date"])
            if not vnd_prev:
                # shortcut: skip if VNDirect prev-day row is temporarily unavailable; full backfill heals it later.
                continue
            vnd_close = float(vnd_prev.get("close") or 0.0)
            vnd_ad = float(vnd_prev.get("adClose") or 0.0)
            if vnd_close <= 0 or vnd_ad <= 0:
                continue
            factor = vnd_ad / vnd_close
            if 0.05 < factor < 2.0 and abs(factor - 1.0) > CA_MIN_FACTOR_DIFF:
                actions.setdefault(row["code"], {})[trading_date] = round(factor, 8)
                detected.append({"code": row["code"], "ex_date": trading_date, "factor": round(factor, 8)})

    if detected:
        save_corporate_actions(cache_dir, ca_data)
    return detected


def apply_corporate_actions(
    raw_history_by_code: dict[str, list[dict[str, Any]]],
    *,
    as_of_date: str,
    backfill_as_of_date: str,
    actions: dict[str, dict[str, float]],
) -> dict[str, list[dict[str, Any]]]:
    adjusted: dict[str, list[dict[str, Any]]] = {}
    for code, rows in raw_history_by_code.items():
        ordered = sorted((r for r in rows if r["date"] <= as_of_date), key=lambda r: r["date"])
        if not ordered:
            continue
        code_events = [
            (ex_date, float(factor))
            for ex_date, factor in actions.get(code, {}).items()
            if ex_date > backfill_as_of_date and ex_date <= as_of_date
        ]
        out_rows: list[dict[str, Any]] = []
        for r in ordered:
            mult = 1.0
            for ex_date, factor in code_events:
                if r["date"] < ex_date:
                    mult *= factor
            out_rows.append({**r, "adj_close": r["ad_close"] * mult})
        adjusted[code] = out_rows
    return adjusted


def load_adjusted_history(
    cache_dir: Path,
    as_of_date: str,
    *,
    lookback_years: int = 5,
) -> dict[str, list[dict[str, Any]]]:
    prices_dir = _prices_dir(cache_dir)
    if not prices_dir.exists():
        return {}
    as_of = date.fromisoformat(as_of_date)
    min_ym = (as_of - timedelta(days=lookback_years * 365 + 31)).strftime("%Y-%m")
    max_ym = as_of.strftime("%Y-%m")

    raw_by_code: dict[str, list[dict[str, Any]]] = {}
    for path in sorted(prices_dir.glob("*.csv.gz")):
        ym = path.stem.removesuffix(".csv")
        if ym < min_ym or ym > max_ym:
            continue
        for row in read_month_file(path):
            if row["date"] <= as_of_date:
                raw_by_code.setdefault(row["code"], []).append(row)

    ca_data = load_corporate_actions(cache_dir)
    return apply_corporate_actions(
        raw_by_code,
        as_of_date=as_of_date,
        backfill_as_of_date=str(ca_data.get("backfill_as_of_date") or ""),
        actions=ca_data.get("actions") or {},
    )
