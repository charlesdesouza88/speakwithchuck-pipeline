"""Shared configuration, constants, and retry guardrails for @speakwithchuck pipeline."""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, TypeVar
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

T = TypeVar("T")

TIMEZONE_NAME = "America/Sao_Paulo"
SAO_PAULO_TZ = ZoneInfo(TIMEZONE_NAME)
SAO_PAULO_UTC_OFFSET = "-03:00"


def env_str(name: str, default: str = "") -> str:
    """Return stripped env var value, falling back to default if unset or empty."""
    val = os.environ.get(name)
    return val.strip() if val and val.strip() else default


# Buffer free-plan identifiers & guardrails
BUFFER_ORG_ID = env_str("BUFFER_ORG_ID", "6b06dbcefcfcd9b982ecdeca")
BUFFER_IG_CHANNEL_ID = env_str("BUFFER_IG_CHANNEL_ID", "6b06e93d8541f09ecb9d41b6")
BUFFER_TT_CHANNEL_ID = env_str("BUFFER_TT_CHANNEL_ID", "6b06e9738541f09ecb9d4330")
BUFFER_MAX_QUEUE_PER_CHANNEL = 10

CHANNEL_IDS = {
    "instagram": BUFFER_IG_CHANNEL_ID,
    "tiktok": BUFFER_TT_CHANNEL_ID,
}

DEFAULT_SLOTS = ("12:00", "19:00")
AVATAR_BONUS_WEEKDAYS = {0, 2, 4}  # Monday, Wednesday, Friday

REPO_ROOT = Path(__file__).resolve().parent.parent
KIT_DIR = REPO_ROOT / "kit"
DEFAULT_OUT_DIR = Path(env_str("REELS_OUT", str(REPO_ROOT / "out")))
DEFAULT_THUMBS_DIR = Path(env_str("REELS_THUMBS", str(REPO_ROOT / "thumbs")))
DEFAULT_WORK_DIR = Path(env_str("REELS_WORK", str(REPO_ROOT / "work")))
DATA_DIR = REPO_ROOT / "data"
TOPICS_USED_PATH = Path(env_str("TOPICS_USED_PATH", str(DATA_DIR / "topics_used.json")))
CONTENT_LOG_PATH = Path(env_str("CONTENT_LOG_PATH", str(REPO_ROOT / "content_log.md")))

DEFAULT_SYSTEM_FONT_DIR = Path("/usr/share/fonts/opentype/inter")
LOCAL_FONT_DIR = REPO_ROOT / "fonts" / "inter"


def resolve_font_dir() -> Path:
    """Resolve Inter OTF font directory from env, system path, or repo fonts/inter."""
    env_dir = os.environ.get("INTER_FONT_DIR")
    if env_dir:
        return Path(env_dir)
    if DEFAULT_SYSTEM_FONT_DIR.is_dir():
        return DEFAULT_SYSTEM_FONT_DIR
    return LOCAL_FONT_DIR


def today_sao_paulo() -> date:
    """Return today's date in America/Sao_Paulo."""
    return datetime.now(SAO_PAULO_TZ).date()


def default_target_date() -> date:
    """Daily job fills only today + 2 (day after tomorrow) to respect Buffer's 10-post cap."""
    return today_sao_paulo() + timedelta(days=2)


def format_slot_iso(target_date: date, slot_hhmm: str) -> str:
    """Format a date and HH:MM slot as ISO 8601 with -03:00 offset."""
    hour_str, minute_str = slot_hhmm.strip().split(":")
    hour, minute = int(hour_str), int(minute_str)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Invalid slot time: {slot_hhmm!r}")
    return f"{target_date.isoformat()}T{hour:02d}:{minute:02d}:00{SAO_PAULO_UTC_OFFSET}"


def parse_slots(slots_arg: str | None) -> list[str]:
    """Parse comma-separated HH:MM slots (defaults to 12:00,19:00)."""
    if not slots_arg:
        return list(DEFAULT_SLOTS)
    result: list[str] = []
    for raw in slots_arg.split(","):
        s = raw.strip()
        if not s:
            continue
        parts = s.split(":")
        if len(parts) != 2:
            raise ValueError(f"Invalid slot format (expected HH:MM): {s!r}")
        h, m = int(parts[0]), int(parts[1])
        if not (0 <= h <= 23 and 0 <= m <= 59):
            raise ValueError(f"Slot out of range: {s!r}")
        result.append(f"{h:02d}:{m:02d}")
    if not result:
        raise ValueError("At least one slot is required.")
    return result


class ExternalCallError(RuntimeError):
    """Raised when an external API call fails twice (max retry guardrail)."""

    def __init__(self, label: str, attempts: int, cause: Exception) -> None:
        self.label = label
        self.attempts = attempts
        self.cause = cause
        super().__init__(f"External call '{label}' failed after {attempts} attempts: {cause}")


def retry_twice(
    fn: Callable[[], T],
    *,
    label: str,
    delay_seconds: float = 1.5,
) -> T:
    """Execute an external call at most twice (1 initial attempt + 1 retry).

    Guardrail: If any external call fails twice, stop immediately and notify Chuck.
    """
    last_exc: Exception | None = None
    for attempt in (1, 2):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            logger.warning("External call '%s' failed (attempt %d/2): %s", label, attempt, exc)
            if attempt < 2 and delay_seconds > 0:
                time.sleep(delay_seconds)
    assert last_exc is not None
    raise ExternalCallError(label=label, attempts=2, cause=last_exc)


@dataclass(frozen=True)
class PipelinePaths:
    out_dir: Path = DEFAULT_OUT_DIR
    thumbs_dir: Path = DEFAULT_THUMBS_DIR
    work_dir: Path = DEFAULT_WORK_DIR
    topics_used_path: Path = TOPICS_USED_PATH
    content_log_path: Path = CONTENT_LOG_PATH

    def ensure_dirs(self) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.thumbs_dir.mkdir(parents=True, exist_ok=True)
        self.work_dir.mkdir(parents=True, exist_ok=True)
