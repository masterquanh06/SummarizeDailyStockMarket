from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import httpx

TELEGRAM_PHOTO_CAPTION_LIMIT = 1024
TELEGRAM_MESSAGE_LIMIT = 4096
DOTENV_PATH = Path(__file__).resolve().parent.parent / ".env"


def _load_dotenv(path: Path = DOTENV_PATH) -> None:
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def _parse_chat_ids(raw: str) -> list[str]:
    return [cid.strip() for cid in raw.split(",") if cid.strip()]


def _resolve_credentials(bot_token: str | None, chat_id: str | None) -> tuple[str, str]:
    if bot_token is None or chat_id is None:
        _load_dotenv()
    token = (bot_token if bot_token is not None else os.environ.get("TELEGRAM_BOT_TOKEN", "")).strip()
    target_chat = (chat_id if chat_id is not None else os.environ.get("TELEGRAM_CHAT_ID", "")).strip()
    if not token or not _parse_chat_ids(target_chat):
        raise ValueError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID environment variable")
    return token, target_chat


def _chunk_text(text: str, limit: int) -> list[str]:
    text = text.strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    current = ""
    for line in text.splitlines():
        if len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            for i in range(0, len(line), limit):
                chunks.append(line[i : i + limit])
            continue

        candidate = f"{current}\n{line}" if current else line
        if len(candidate) <= limit:
            current = candidate
        else:
            chunks.append(current)
            current = line
    if current:
        chunks.append(current)
    return chunks


def split_telegram_payload(
    caption: str,
    *,
    photo_limit: int = TELEGRAM_PHOTO_CAPTION_LIMIT,
    message_limit: int = TELEGRAM_MESSAGE_LIMIT,
) -> tuple[str, list[str]]:
    cleaned = caption.strip()
    if len(cleaned) <= photo_limit:
        return cleaned, []

    lines = cleaned.splitlines()
    photo_lines: list[str] = []
    idx = 0
    while idx < len(lines):
        candidate = "\n".join(photo_lines + [lines[idx]])
        if len(candidate) <= photo_limit:
            photo_lines.append(lines[idx])
            idx += 1
        else:
            break

    if photo_lines:
        photo_caption = "\n".join(photo_lines)
        remaining = "\n".join(lines[idx:]).strip()
    else:
        photo_caption = cleaned[:photo_limit]
        remaining = cleaned[photo_limit:].strip()

    extra_messages = _chunk_text(remaining, message_limit)
    return photo_caption, extra_messages


def send_report_telegram(
    photo_path: Path,
    caption: str,
    *,
    bot_token: str | None = None,
    chat_id: str | None = None,
    client: httpx.Client | None = None,
) -> list[dict[str, Any]]:
    token, target_chat = _resolve_credentials(bot_token, chat_id)
    target_chats = _parse_chat_ids(target_chat)

    photo_caption, extra_messages = split_telegram_payload(caption)
    base_url = f"https://api.telegram.org/bot{token}"

    own_client = client is None
    http = client or httpx.Client(timeout=30.0)
    responses: list[dict[str, Any]] = []
    try:
        for cid in target_chats:
            with photo_path.open("rb") as fh:
                resp = http.post(
                    f"{base_url}/sendPhoto",
                    data={"chat_id": cid, "caption": photo_caption},
                    files={"photo": (photo_path.name, fh, "image/png")},
                )
            resp.raise_for_status()
            body = resp.json()
            if not body.get("ok"):
                raise RuntimeError(f"Telegram sendPhoto failed: {body}")
            responses.append(body)

            for msg in extra_messages:
                m_resp = http.post(
                    f"{base_url}/sendMessage",
                    json={"chat_id": cid, "text": msg, "disable_web_page_preview": True},
                )
                m_resp.raise_for_status()
                m_body = m_resp.json()
                if not m_body.get("ok"):
                    raise RuntimeError(f"Telegram sendMessage failed: {m_body}")
                responses.append(m_body)
    finally:
        if own_client:
            http.close()
    return responses


def send_text_telegram(
    text: str,
    *,
    bot_token: str | None = None,
    chat_id: str | None = None,
    client: httpx.Client | None = None,
) -> list[dict[str, Any]]:
    token, target_chat = _resolve_credentials(bot_token, chat_id)
    target_chats = _parse_chat_ids(target_chat)

    chunks = _chunk_text(text, TELEGRAM_MESSAGE_LIMIT)
    if not chunks:
        raise ValueError("Cannot send empty Telegram message")

    base_url = f"https://api.telegram.org/bot{token}"
    own_client = client is None
    http = client or httpx.Client(timeout=30.0)
    responses: list[dict[str, Any]] = []
    try:
        for cid in target_chats:
            for msg in chunks:
                resp = http.post(
                    f"{base_url}/sendMessage",
                    json={"chat_id": cid, "text": msg, "disable_web_page_preview": True},
                )
                resp.raise_for_status()
                body = resp.json()
                if not body.get("ok"):
                    raise RuntimeError(f"Telegram sendMessage failed: {body}")
                responses.append(body)
    finally:
        if own_client:
            http.close()
    return responses
