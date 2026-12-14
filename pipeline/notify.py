"""Notification module (Email via SMTP, Telegram Bot API, or dry-run console).

Rules:
- Notify Chuck ONLY when drafts were added (short summary + thumbnails attached +
  'Approve them in Buffer → Drafts.').
- Also supports short error alerts when an external call fails twice.
"""

from __future__ import annotations

import json
import logging
import os
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import requests

from .config import env_str, retry_twice

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DraftSummaryLine:
    day: str
    time_slot: str
    channels: tuple[str, ...]
    topic: str
    thumb_path: Path | None = None
    fallback_note: str | None = None


def format_drafts_message(
    lines: list[DraftSummaryLine],
    *,
    avatar_bonus_title: str | None = None,
) -> str:
    """Build the short notification body sent to Chuck when drafts are ready."""
    parts = []
    for item in lines:
        ch_label = " + ".join("IG" if c == "instagram" else "TikTok" for c in item.channels)
        line = f"- {item.day} {item.time_slot} ({ch_label}): {item.topic}"
        if item.fallback_note:
            line += f" [plain draft — schedule for {item.day} {item.time_slot}]"
        parts.append(line)
    if avatar_bonus_title:
        parts.append(f"- Avatar bonus (optional): {avatar_bonus_title}")
    parts.append("")
    parts.append("Approve them in Buffer → Drafts.")
    return "\n".join(parts)


def _send_email(
    subject: str,
    body: str,
    attachments: list[Path],
) -> dict[str, Any]:
    host = env_str("SMTP_HOST")
    port = int(env_str("SMTP_PORT", "587"))
    user = env_str("SMTP_USER")
    password = env_str("SMTP_PASSWORD")
    to_addr = env_str("NOTIFY_EMAIL_TO")
    from_addr = env_str("NOTIFY_EMAIL_FROM", user or "noreply@speakwithchuck.local")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg.set_content(body)

    for att in attachments:
        if att and att.is_file():
            msg.add_attachment(
                att.read_bytes(),
                maintype="image",
                subtype="png",
                filename=att.name,
            )

    def _do() -> None:
        with smtplib.SMTP(host, port, timeout=20) as smtp:
            smtp.ehlo()
            if port in (587, 25):
                smtp.starttls()
                smtp.ehlo()
            if user and password:
                smtp.login(user, password)
            smtp.send_message(msg)

    retry_twice(_do, label="notify.smtp")
    return {"backend": "smtp", "to": to_addr, "attachments": [a.name for a in attachments if a.is_file()]}


def _send_telegram(body: str, attachments: list[Path]) -> dict[str, Any]:
    token = env_str("TELEGRAM_BOT_TOKEN")
    chat_id = env_str("TELEGRAM_CHAT_ID")
    base = f"https://api.telegram.org/bot{token}"

    def _raise_with_detail(resp: requests.Response) -> None:
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("description") or resp.text
            except ValueError:
                detail = resp.text
            raise RuntimeError(f"Telegram API HTTP {resp.status_code}: {detail}")

    def _send_text() -> dict[str, Any]:
        resp = requests.post(
            f"{base}/sendMessage",
            json={"chat_id": chat_id, "text": body},
            timeout=20,
        )
        _raise_with_detail(resp)
        return resp.json()

    retry_twice(_send_text, label="notify.telegram.message")

    valid_files = [p for p in attachments if p and p.is_file()]
    if len(valid_files) == 1:
        p = valid_files[0]

        def _send_one() -> None:
            with p.open("rb") as fh:
                resp = requests.post(
                    f"{base}/sendPhoto",
                    data={"chat_id": chat_id, "caption": p.stem},
                    files={"photo": (p.name, fh, "image/png")},
                    timeout=30,
                )
            _raise_with_detail(resp)

        retry_twice(_send_one, label="notify.telegram.photo")
    elif len(valid_files) > 1:
        def _send_group() -> None:
            media = []
            files = {}
            handles = []
            try:
                for idx, p in enumerate(valid_files[:10]):
                    key = f"photo{idx}"
                    fh = p.open("rb")
                    handles.append(fh)
                    files[key] = (p.name, fh, "image/png")
                    media.append({"type": "photo", "media": f"attach://{key}", "caption": p.stem})
                resp = requests.post(
                    f"{base}/sendMediaGroup",
                    data={"chat_id": chat_id, "media": json.dumps(media)},
                    files=files,
                    timeout=45,
                )
                _raise_with_detail(resp)
            finally:
                for fh in handles:
                    fh.close()

        retry_twice(_send_group, label="notify.telegram.media_group")

    return {"backend": "telegram", "chat_id": chat_id, "attachments": [p.name for p in valid_files]}


def _detect_backend() -> str:
    forced = os.environ.get("NOTIFY_BACKEND", "").strip().lower()
    if forced:
        return forced
    if os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"):
        return "telegram"
    if os.environ.get("SMTP_HOST") and os.environ.get("NOTIFY_EMAIL_TO"):
        return "smtp"
    return "console"


def notify_drafts_added(
    target_date: str,
    lines: list[DraftSummaryLine],
    *,
    avatar_bonus_title: str | None = None,
    avatar_thumb_path: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any] | None:
    """Notify Chuck ONLY when drafts were actually added."""
    if not lines:
        logger.info("No drafts were added for %s; skipping notification.", target_date)
        return None

    body = format_drafts_message(lines, avatar_bonus_title=avatar_bonus_title)
    attachments: list[Path] = []
    seen: set[Path] = set()
    for item in lines:
        if item.thumb_path and item.thumb_path not in seen:
            attachments.append(item.thumb_path)
            seen.add(item.thumb_path)
    if avatar_thumb_path and avatar_thumb_path not in seen:
        attachments.append(avatar_thumb_path)

    subject = f"@speakwithchuck — {len(lines)} draft(s) ready for {target_date}"
    backend = "console" if dry_run else _detect_backend()

    if backend == "smtp":
        return _send_email(subject, body, attachments)
    if backend == "telegram":
        return _send_telegram(body, attachments)

    logger.info("Notification (%s):\n%s", backend, body)
    return {
        "backend": backend,
        "subject": subject,
        "body": body,
        "attachments": [str(p) for p in attachments],
    }


def notify_error(stage: str, error: Exception | str, *, target_date: str | None = None) -> None:
    """Send a concise error alert to Chuck when an external call fails twice. Never raises."""
    date_part = f" ({target_date})" if target_date else ""
    subject = f"@speakwithchuck pipeline FAILED at {stage}{date_part}"
    body = (
        f"@speakwithchuck pipeline stopped{date_part}.\n"
        f"Stage: {stage}\n"
        f"Error: {error}\n\n"
        "Stopped after 2 failed attempts (no further retries)."
    )
    backend = _detect_backend()
    try:
        if backend == "smtp":
            _send_email(subject, body, [])
        elif backend == "telegram":
            _send_telegram(body, [])
        else:
            logger.error("ERROR ALERT (console):\n%s", body)
    except Exception as notify_exc:  # noqa: BLE001
        logger.error("Failed to deliver error notification (%s): %s", backend, notify_exc)
