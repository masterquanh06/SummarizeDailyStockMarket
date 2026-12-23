from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from src.main import STATE_PATH as EOD_STATE_PATH
from src.main import cmd_run
from src.market_chart import generate_market_chart
from src.midday import (
    VN_TZ,
    MiddaySessionNotReady,
    build_midday_snapshot,
    fetch_ssi_midday_raw,
    format_midday_message,
    load_last_midday_date,
    make_ssi_client,
    now_vn,
    save_last_midday_date,
    today_vn,
)
from src.midday import STATE_PATH as MIDDAY_STATE_PATH
from src.morning import CUSTOM_NEWS_PATH, STATE_PATH as MORNING_STATE_PATH
from src.morning import cmd_morning, load_custom_news, load_last_morning_date
from src.news_url import (
    UrlSafetyError,
    analyze_article,
    build_snap_caption,
    fetch_article,
    format_url_analysis_message,
    render_snap_card_png,
    save_custom_news_item,
)
from src.telegram import _resolve_credentials, send_report_telegram, send_text_telegram

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BRAND_PATH = PROJECT_ROOT / "config" / "brand.json"
OFFSET_PATH = PROJECT_ROOT / "state" / "bot_offset.json"
DOCS_DIR = PROJECT_ROOT / "docs"
OUTPUT_DIR = PROJECT_ROOT / "output"

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

BOT_COMMANDS: list[dict[str, str]] = [
    {"command": "morning", "description": "Gửi bản tin trước giờ giao dịch sáng"},
    {"command": "midday", "description": "Gửi tóm tắt nhanh hết phiên sáng (SSI)"},
    {"command": "chart", "description": "Xuất biểu đồ 19 ngành ICB + Khối ngoại & nhận định"},
    {"command": "eod", "description": "Xuất báo cáo tổng hợp cuối phiên HOSE"},
    {"command": "news", "description": "Phân tích nhanh số liệu từ 1 link bài báo"},
    {"command": "addnews", "description": "Phân tích & ghim link vào bản tin sáng"},
    {"command": "snap", "description": "Xuất thẻ ảnh phân tích AKIRA PARTNERS từ 1 link bài báo"},
    {"command": "status", "description": "Kiểm tra trạng thái bot và dữ liệu"},
    {"command": "help", "description": "Xem hướng dẫn các lệnh"},
]


def parse_bot_command(raw_text: str | None) -> tuple[str, str]:
    """Parse incoming Telegram text into (action, argument). Pure & deterministic."""
    text = (raw_text or "").strip()
    if not text:
        return "ignore", ""

    lower = text.lower()
    # Support user typing "/make morning" or "make morning" naturally
    m_make = re.match(r"^/?make\s+(morning|midday|eod|chart)(?:\s+(.*))?$", lower)
    if m_make:
        return m_make.group(1), (m_make.group(2) or "").strip()

    if text.startswith("/"):
        parts = text.split(None, 1)
        cmd = parts[0].lstrip("/").split("@", 1)[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        if cmd in ("start", "help"):
            return "help", arg
        if cmd in ("morning", "midday", "eod", "status"):
            return cmd, arg
        if cmd in ("chart", "market"):
            return "chart", arg
        if cmd in ("news", "url"):
            return "news", arg
        if cmd in ("addnews", "pin"):
            return "addnews", arg
        if cmd in ("snap", "screenshot"):
            return "snap", arg
        return "unknown", cmd

    # Bare URL pasted directly into chat -> auto-analyze!
    m_url = URL_RE.search(text)
    if m_url:
        return "news", m_url.group(0)

    return "ignore", ""


def build_help_message(brand: dict[str, Any] | None = None) -> str:
    brand_name = str((brand or {}).get("brand_name") or "AKIRA PARTNERS").strip()
    return "\n".join(
        [
            f"{brand_name} | DANH SÁCH LỆNH BOT TELEGRAM",
            "• /morning — Gửi bản tin trước phiên sáng ngay lập tức",
            "• /midday — Gửi tóm tắt 5 dòng hết phiên sáng (SSI live)",
            "• /chart [live|eod|YYYY-MM-DD] — Xuất biểu đồ 19 ngành ICB + Top 8 khối ngoại mua/bán ròng & nhận định",
            "• /eod — Xuất ảnh & caption tổng hợp cuối phiên HOSE",
            "• /news <url> (hoặc dán thẳng link bài báo) — Trích số liệu gốc, mã CP & đánh giá nhanh",
            "• /addnews <url> — Phân tích & ghim tin vào bản tin sáng hôm sau",
            "• /snap <url> — Bóc bài báo, xuất thẻ ảnh phân tích AKIRA PARTNERS (+ biểu đồ 60 phiên nếu có mã HOSE)",
            "• /status — Kiểm tra trạng thái gửi gần nhất & dữ liệu cache",
        ]
    )


def build_status_message(
    *,
    morning_state: Path = MORNING_STATE_PATH,
    midday_state: Path = MIDDAY_STATE_PATH,
    eod_state: Path = EOD_STATE_PATH,
    custom_news_path: Path = CUSTOM_NEWS_PATH,
) -> str:
    m_last = load_last_morning_date(morning_state) or "chưa gửi"
    md_last = load_last_midday_date(midday_state) or "chưa gửi"
    e_last = "chưa gửi"
    if eod_state.exists():
        try:
            e_last = str(json.loads(eod_state.read_text(encoding="utf-8")).get("last_trading_date") or "chưa gửi")
        except ValueError:
            pass
    pinned_cnt = len(load_custom_news(custom_news_path))
    now_str = now_vn().strftime("%d/%m/%Y %H:%M ICT")
    return "\n".join(
        [
            f"AKIRA PARTNERS | TRẠNG THÁI HỆ THỐNG ({now_str})",
            f"• Bản tin sáng (07:30): lần gửi gần nhất = {m_last}",
            f"• Hết phiên sáng (11:35): lần gửi gần nhất = {md_last}",
            f"• Chốt phiên chiều (15:35): lần gửi gần nhất = {e_last}",
            f"• Tin URL đã ghim chờ bản tin sáng: {pinned_cnt} tin",
        ]
    )


def _extract_first_url(arg: str) -> str | None:
    m = URL_RE.search(arg or "")
    return m.group(0) if m else None


def handle_command(
    action: str,
    arg: str,
    *,
    send_text_fn=send_text_telegram,
    send_photo_fn=send_report_telegram,
    brand_path: Path = BRAND_PATH,
) -> str:
    """Execute one authorized Telegram bot command and return status summary."""
    brand = json.loads(brand_path.read_text(encoding="utf-8")) if brand_path.exists() else {}

    if action == "ignore":
        return "ignored"

    if action == "help":
        send_text_fn(build_help_message(brand))
        return "sent_help"

    if action == "status":
        send_text_fn(build_status_message())
        return "sent_status"

    if action == "unknown":
        send_text_fn(f"Chưa hỗ trợ lệnh '/{arg}'. Gõ /help để xem danh sách lệnh.")
        return "sent_unknown"

    if action == "morning":
        send_text_fn("Đang tổng hợp bản tin trước giờ giao dịch...")
        cmd_morning(dry_run=False, force=True, send_telegram=True)
        return "sent_morning"

    if action == "midday":
        expected = today_vn(now_vn)
        with make_ssi_client() as ssi:
            vni, vn30, stocks, etfs = fetch_ssi_midday_raw(ssi)
        try:
            snap = build_midday_snapshot(vni, vn30, stocks, etfs, expected_date=expected)
        except MiddaySessionNotReady as exc:
            send_text_fn(
                f"Chưa có dữ liệu phiên giao dịch trực tiếp cho hôm nay ({expected}): {exc}.\n"
                "Gõ /chart để xem biểu đồ phân tích 19 ngành & khối ngoại phiên chốt gần nhất."
            )
            return "midday_not_ready"
        msg = format_midday_message(snap, brand)
        send_text_fn(msg)
        save_last_midday_date(expected, MIDDAY_STATE_PATH)
        return "sent_midday"

    if action == "chart":
        mode = "auto"
        target_date = None
        tok = arg.strip().lower()
        if tok in ("live", "eod", "auto"):
            mode = tok
        elif ISO_DATE_RE.fullmatch(arg.strip()):
            mode = "eod"
            target_date = arg.strip()
        send_text_fn("Đang tổng hợp biểu đồ 19 nhóm ngành & dòng tiền khối ngoại...")
        generate_market_chart(mode=mode, target_date=target_date, send_telegram=True, dry_run=False)
        return "sent_chart"

    if action == "eod":
        target_date = arg.strip() if ISO_DATE_RE.fullmatch(arg.strip()) else None
        send_text_fn("Đang tổng hợp báo cáo chốt phiên HOSE...")
        try:
            cmd_run(dry_run=False, force=True, target_date=target_date, send_telegram=True)
            return "sent_eod"
        except Exception as exc:
            latest_png = DOCS_DIR / "latest.png"
            if latest_png.exists() and target_date is None:
                caps = sorted(OUTPUT_DIR.glob("caption-????-??-??.txt"), reverse=True)
                cap = caps[0].read_text(encoding="utf-8") if caps else "Báo cáo EOD gần nhất (đã lưu sẵn)"
                send_photo_fn(
                    latest_png,
                    f"[Lưu ý: VNDirect chưa có phiên EOD mới ({exc}) — gửi lại bản chốt gần nhất]\n\n{cap}",
                )
                return "sent_eod_cached"
            send_text_fn(f"Không thể tạo báo cáo EOD lúc này: {exc}")
            return "eod_error"

    if action in ("news", "addnews", "snap"):
        url = _extract_first_url(arg)
        if not url:
            send_text_fn(f"Vui lòng kèm link hợp lệ, ví dụ: /{action} https://cafef.vn/...")
            return "missing_url"
        try:
            if action == "snap":
                send_text_fn(f"Đang phân tích bài viết và dựng thẻ ảnh: {url}")
                with tempfile.TemporaryDirectory(prefix="botsnap_") as tmpdir:
                    card_path = Path(tmpdir) / "snap-card.png"
                    article = fetch_article(url)
                    analysis = analyze_article(article, use_llm=True)
                    render_snap_card_png(analysis, brand, card_path)
                    caption = build_snap_caption(analysis, brand)
                    send_photo_fn(card_path, caption)
                return "sent_snap"

            article = fetch_article(url)
            analysis = analyze_article(article, use_llm=False)
            msg = format_url_analysis_message(analysis, brand)
            if action == "addnews":
                save_custom_news_item(analysis)
                msg = "[Đã ghim vào danh sách tin cho bản tin sáng]\n\n" + msg
            send_text_fn(msg)
            return "sent_addnews" if action == "addnews" else "sent_news"
        except UrlSafetyError as exc:
            send_text_fn(f"URL bị từ chối vì lý do bảo mật: {exc}")
            return "unsafe_url"
        except Exception as exc:
            send_text_fn(f"Không đọc được bài viết từ link: {exc}")
            return "news_error"

    return "ignored"


def load_offset(path: Path = OFFSET_PATH) -> int | None:
    if not path.exists():
        return None
    try:
        val = json.loads(path.read_text(encoding="utf-8")).get("next_offset")
        return int(val) if val is not None else None
    except (ValueError, TypeError):
        return None


def save_offset(next_offset: int, path: Path = OFFSET_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "next_offset": int(next_offset),
        "updated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def register_bot_commands(token: str, client: httpx.Client | None = None) -> bool:
    own = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        resp = http.post(f"https://api.telegram.org/bot{token}/setMyCommands", json={"commands": BOT_COMMANDS})
        resp.raise_for_status()
        return bool(resp.json().get("ok"))
    finally:
        if own:
            http.close()


def poll_once(
    *,
    token: str,
    allowed_chat_id: str,
    offset: int | None,
    timeout_sec: int = 25,
    max_age_seconds: int = 600,
    client: httpx.Client | None = None,
    dry_run: bool = False,
) -> tuple[int | None, int]:
    own = client is None
    http = client or httpx.Client(timeout=float(timeout_sec + 10))
    params: dict[str, Any] = {"timeout": timeout_sec, "allowed_updates": ["message"]}
    if offset is not None:
        params["offset"] = offset

    try:
        resp = http.get(f"https://api.telegram.org/bot{token}/getUpdates", params=params)
        resp.raise_for_status()
        body = resp.json()
        if not body.get("ok"):
            raise RuntimeError(f"Telegram getUpdates failed: {body}")
        updates = body.get("result") or []
    finally:
        if own:
            http.close()

    next_offset = offset
    allowed_ids = {cid.strip() for cid in allowed_chat_id.split(",") if cid.strip()}
    handled = 0
    now_ts = time.time()
    for upd in updates:
        uid = int(upd["update_id"])
        next_offset = uid + 1
        msg = upd.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id") or "")
        text = msg.get("text") or msg.get("caption") or ""
        msg_date = int(msg.get("date") or 0)

        if chat_id not in allowed_ids:
            print(f"[bot][ignore] unauthorized chat_id={chat_id}")
            continue
        if max_age_seconds > 0 and msg_date > 0 and (now_ts - msg_date) > max_age_seconds:
            print(f"[bot][skip-stale] update_id={uid} age={int(now_ts - msg_date)}s text={text!r}")
            continue

        action, arg = parse_bot_command(text)
        if action == "ignore":
            continue
        print(f"[bot] update_id={uid} action={action} arg={arg!r}")
        if dry_run:
            handled += 1
            continue
        try:
            res = handle_command(
                action,
                arg,
                send_text_fn=lambda t, _cid=chat_id: send_text_telegram(t, chat_id=_cid),
                send_photo_fn=lambda p, c, _cid=chat_id: send_report_telegram(p, c, chat_id=_cid),
            )
            print(f"[bot][done] update_id={uid} result={res}")
            handled += 1
        except Exception as exc:
            print(f"[bot][error] update_id={uid} action={action}: {exc}", file=sys.stderr)
            try:
                send_text_telegram(f"Lỗi khi xử lý /{action}: {exc}", chat_id=chat_id)
            except Exception:
                pass

    return next_offset, handled


def run_bot(*, once: bool = False, dry_run: bool = False, poll_timeout: int = 25, max_age_seconds: int = 600) -> int:
    token, allowed_chat_id = _resolve_credentials(None, None)
    if not dry_run:
        ok = register_bot_commands(token)
        print(f"[bot] Registered {len(BOT_COMMANDS)} Telegram commands (ok={ok}).")
    offset = load_offset()
    print(f"[bot] AKIRA PARTNERS interactive bot listening (allowed_chat={allowed_chat_id}, offset={offset}, once={once})...")

    while True:
        try:
            new_offset, handled = poll_once(
                token=token,
                allowed_chat_id=allowed_chat_id,
                offset=offset,
                timeout_sec=0 if once else poll_timeout,
                max_age_seconds=max_age_seconds,
                dry_run=dry_run,
            )
            if new_offset is not None and new_offset != offset:
                offset = new_offset
                if not dry_run:
                    save_offset(offset)
            if once:
                print(f"[bot] --once finished (handled={handled}, next_offset={offset}).")
                return 0
        except KeyboardInterrupt:
            print("\n[bot] Stopped cleanly.")
            return 0
        except Exception as exc:
            print(f"[bot][warn] Polling error: {exc}", file=sys.stderr)
            if once:
                return 1
            time.sleep(3.0)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="akira-partners-bot")
    parser.add_argument("--once", action="store_true", help="Poll once and exit")
    parser.add_argument("--dry-run", action="store_true", help="Inspect updates without replying or updating offset")
    parser.add_argument("--max-age", type=int, default=600, help="Skip stale messages older than N seconds (0=disable)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return run_bot(once=args.once, dry_run=args.dry_run, max_age_seconds=args.max_age)


if __name__ == "__main__":
    sys.exit(main())
