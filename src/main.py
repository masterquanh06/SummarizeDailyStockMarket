from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from src.analytics import build_report
from src.fetch import (
    fetch_daily_bundle,
    fetch_icb_mapping,
    fetch_latest_trading_date,
    fetch_stock_prices_range,
    fetch_ticker_price_on_date,
    make_client,
)
from src.history import (
    backfill_history,
    load_adjusted_history,
    load_icb_cache,
    save_icb_cache,
    upsert_trading_day,
)
from src.render import build_caption, publish_docs, render_png, render_report_html
from src.telegram import send_report_telegram

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BRAND_PATH = PROJECT_ROOT / "config" / "brand.json"
CACHE_DIR = PROJECT_ROOT / "data" / "cache"
STATE_PATH = PROJECT_ROOT / "state" / "last_sent.json"
DOCS_DIR = PROJECT_ROOT / "docs"
OUTPUT_DIR = PROJECT_ROOT / "output"


def load_brand(path: Path = BRAND_PATH) -> dict[str, Any]:
    brand = json.loads(path.read_text(encoding="utf-8"))
    for key in ("brand_name", "report_title", "phone_zalo", "zalo_group_url", "disclaimer", "theme"):
        if not brand.get(key):
            raise ValueError(f"Missing required brand.json key: {key}")
    return brand


def load_last_sent_date(state_path: Path = STATE_PATH) -> str | None:
    if not state_path.exists():
        return None
    data = json.loads(state_path.read_text(encoding="utf-8"))
    return str(data["last_trading_date"]) if data.get("last_trading_date") else None


def save_last_sent_date(trading_date: str, state_path: Path = STATE_PATH) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "last_trading_date": trading_date,
        "updated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    state_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def should_skip_trading_date(trading_date: str, last_sent_date: str | None, *, force: bool = False) -> bool:
    if force or not last_sent_date:
        return False
    return trading_date <= last_sent_date


def cmd_backfill(years: int = 5, cache_dir: Path = CACHE_DIR) -> int:
    with make_client() as client:
        latest_iso = fetch_latest_trading_date(client)
        end_d = date.fromisoformat(latest_iso)
        print(f"[backfill] Fetching {years}Y HOSE STOCK history up to {latest_iso}...")
        stats = backfill_history(
            cache_dir,
            end_d,
            lambda s, e: fetch_stock_prices_range(client, s, e),
            years=years,
        )
        icb_map = fetch_icb_mapping(client)
        save_icb_cache(cache_dir, latest_iso, icb_map)
        print(
            f"[backfill] Done: {stats['months_written']} months, {stats['total_rows']} rows, "
            f"{stats['unique_codes']} HOSE tickers, backfill_as_of={stats['backfill_as_of_date']}, "
            f"ICB codes={len(icb_map)}"
        )
    return 0


def cmd_run(
    *,
    dry_run: bool = False,
    force: bool = False,
    target_date: str | None = None,
    send_telegram: bool = False,
    brand_path: Path = BRAND_PATH,
    cache_dir: Path = CACHE_DIR,
    state_path: Path = STATE_PATH,
    docs_dir: Path = DOCS_DIR,
    output_dir: Path = OUTPUT_DIR,
) -> int:
    brand = load_brand(brand_path)
    last_sent = load_last_sent_date(state_path)

    with make_client() as client:
        latest_date = target_date or fetch_latest_trading_date(client)
        if should_skip_trading_date(latest_date, last_sent, force=force):
            print(f"[skip] Phiên {latest_date} đã xử lý (last_sent={last_sent}) — nghỉ lễ/cuối tuần, thoát 0.")
            return 0

        bundle = fetch_daily_bundle(client, target_date=latest_date)
        trading_date = bundle["trading_date"]
        if should_skip_trading_date(trading_date, last_sent, force=force):
            print(f"[skip] Phiên {trading_date} đã xử lý (last_sent={last_sent}) — thoát 0.")
            return 0

        icb_cached = load_icb_cache(cache_dir)
        if icb_cached and icb_cached.get("mapping"):
            icb_map = icb_cached["mapping"]
        else:
            icb_map = fetch_icb_mapping(client)
            save_icb_cache(cache_dir, trading_date, icb_map)

        detected_ca = upsert_trading_day(
            cache_dir,
            trading_date,
            bundle["stocks"],
            fetch_prev_price_fn=lambda code, d: fetch_ticker_price_on_date(client, code, d),
        )
        if detected_ca:
            print(f"[cache] Detected {len(detected_ca)} corporate action(s): {detected_ca}")

    history_by_code = load_adjusted_history(cache_dir, trading_date, lookback_years=5)
    report = build_report(bundle, history_by_code, icb_map)

    output_dir.mkdir(parents=True, exist_ok=True)
    report_json_path = output_dir / f"report-{trading_date}.json"
    report_json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    html = render_report_html(report, brand)
    archive_png = docs_dir / "archive" / f"{trading_date}.png"
    render_png(html, archive_png)
    published = publish_docs(docs_dir, trading_date, archive_png, brand)

    caption = build_caption(report, brand)
    caption_path = output_dir / f"caption-{trading_date}.txt"
    caption_path.write_text(caption, encoding="utf-8")

    print(
        f"[ok] trading_date={trading_date} | VNINDEX={report['indices'][0]['close']} | "
        f"HOSE nmValue={report['hose_liquidity']['nm_value_bn']} bn VND | "
        f"Foreign={report['foreign']['net_val_bn']} bn VND | "
        f"Breakouts={report['breakouts']['total_count']} | caption_len={len(caption)}"
    )
    print(f"[files] png={published['latest_png']} | index={published['index_html']} | caption={caption_path}")

    if send_telegram and not dry_run:
        send_report_telegram(published["latest_png"], caption)
        print("[telegram] Sent photo report successfully.")
    elif send_telegram and dry_run:
        print("[dry-run] Skipped Telegram send.")

    # Only persist real state after the entire pipeline (including Telegram when enabled) succeeds.
    if not dry_run:
        save_last_sent_date(trading_date, state_path)
        print(f"[state] Updated {state_path} -> {trading_date}")
    else:
        print("[dry-run] State file not modified.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="akira-partners-eod")
    sub = parser.add_subparsers(dest="command", required=True)

    p_bf = sub.add_parser("backfill", help="Backfill 5 years of HOSE stock prices into data/cache/prices/")
    p_bf.add_argument("--years", type=int, default=5)

    p_run = sub.add_parser("run", help="Fetch latest EOD session, compute 8 metrics, render PNG/docs/caption")
    p_run.add_argument("--dry-run", action="store_true", help="Do not update state/last_sent.json or send Telegram")
    p_run.add_argument("--force", action="store_true", help="Ignore state/last_sent.json duplicate-date guard")
    p_run.add_argument("--date", dest="target_date", default=None, help="Specific trading date YYYY-MM-DD")
    p_run.add_argument("--send-telegram", action="store_true", help="Send PNG + caption via Telegram Bot API")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "backfill":
        return cmd_backfill(years=args.years)
    return cmd_run(
        dry_run=args.dry_run,
        force=args.force,
        target_date=args.target_date,
        send_telegram=args.send_telegram,
    )


if __name__ == "__main__":
    sys.exit(main())
