"""Content log (Markdown) and topics_used.json state persistence."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import CONTENT_LOG_PATH, SAO_PAULO_TZ, TOPICS_USED_PATH


def load_topics_used(path: Path = TOPICS_USED_PATH) -> dict[str, Any]:
    if not path.is_file():
        return {"schema_version": 1, "updated_at": None, "topics": []}
    return json.loads(path.read_text(encoding="utf-8"))


def save_topics_used(data: dict[str, Any], path: Path = TOPICS_USED_PATH) -> None:
    data["updated_at"] = datetime.now(SAO_PAULO_TZ).isoformat(timespec="seconds")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def record_used_topic(
    *,
    slug: str,
    topic: str,
    fmt: str,
    keywords: list[str],
    target_date: str,
    status: str = "drafted",
    path: Path = TOPICS_USED_PATH,
) -> None:
    """Append a newly planned/drafted topic to topics_used.json (idempotent by slug)."""
    data = load_topics_used(path)
    topics = data.setdefault("topics", [])
    for existing in topics:
        if existing.get("slug") == slug:
            existing["status"] = status
            existing["date"] = target_date
            save_topics_used(data, path)
            return
    topics.append(
        {
            "slug": slug,
            "topic": topic,
            "format": fmt,
            "keywords": keywords,
            "date": target_date,
            "status": status,
        }
    )
    save_topics_used(data, path)


def format_content_log_entry(
    *,
    target_date: str,
    reels: list[dict[str, Any]],
    avatar_bonus: dict[str, Any] | None = None,
    dry_run: bool = False,
) -> str:
    """Render a structured Markdown section for a given date."""
    heading_suffix = " (DRY RUN)" if dry_run else ""
    lines: list[str] = [f"## {target_date}{heading_suffix}", ""]

    for reel in reels:
        slot = reel.get("slot", "")
        channels = ", ".join(reel.get("channels") or [])
        lines.append(f"### {slot} — {reel['topic']} (`{reel['format']}` | {channels})")
        lines.append("")
        lines.append(f"- **Reel ID:** `{reel['reel_name']}`")
        lines.append(
            f"- **Thumbnail:** \"{reel['thumbnail_title']}\" "
            f"(highlight: `{reel.get('thumbnail_highlight') or '-'}`, color: `{reel['thumbnail_color']}`)"
        )
        if reel.get("cover_video_path"):
            lines.append(f"- **Cover MP4:** `{reel['cover_video_path']}`")
        if reel.get("thumbnail_path"):
            lines.append(f"- **Thumbnail PNG:** `{reel['thumbnail_path']}`")
        if reel.get("public_url"):
            lines.append(f"- **Public URL:** {reel['public_url']}")
        if reel.get("qa_summary"):
            lines.append(f"- **QA:** {reel['qa_summary']}")
        if reel.get("buffer_receipts"):
            receipt_strs = [
                f"{r['channel']}:{r['method_used']}"
                + (f" ({r['post_id']})" if r.get("post_id") else "")
                + (f" — {r['fallback_note']}" if r.get("fallback_note") else "")
                for r in reel["buffer_receipts"]
            ]
            lines.append(f"- **Buffer:** {'; '.join(receipt_strs)}")
        lines.append("")
        lines.append("**Scenes:**")
        for sc in reel["scenes"]:
            lines.append(f"- `{sc['type']}` ({sc['dur']}s): {json.dumps(sc['args'], ensure_ascii=False)}")
        lines.append("")
        lines.append("**Caption:**")
        lines.append("```text")
        lines.append(reel["full_caption"])
        lines.append("```")
        lines.append("")

    if avatar_bonus:
        lines.append("### Avatar Mini-Lesson — optional — film to replace the 19:00 reel")
        lines.append("")
        lines.append(f"- **Topic:** {avatar_bonus['topic']}")
        lines.append(f"- **Estimated Duration:** {avatar_bonus.get('estimated_seconds', 35)}s")
        lines.append(
            f"- **Thumbnail:** \"{avatar_bonus['thumbnail_title']}\" "
            f"(highlight: `{avatar_bonus.get('thumbnail_highlight') or '-'}`, color: `{avatar_bonus['thumbnail_color']}`)"
        )
        if avatar_bonus.get("thumbnail_path"):
            lines.append(f"- **Thumbnail PNG:** `{avatar_bonus['thumbnail_path']}`")
        lines.append("- **Note:** Film with Chuck's Gemini avatar (never substitute TTS or a generic avatar).")
        lines.append("")
        lines.append("**Spoken Script:**")
        lines.append("```text")
        lines.append(avatar_bonus["script"])
        lines.append("```")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n\n"


def append_content_log(
    *,
    target_date: str,
    reels: list[dict[str, Any]],
    avatar_bonus: dict[str, Any] | None = None,
    log_path: Path = CONTENT_LOG_PATH,
    dry_run: bool = False,
) -> Path:
    """Append a daily entry to the running Markdown content log."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if not log_path.exists():
        log_path.write_text("# @speakwithchuck — Content Log\n\n", encoding="utf-8")
    entry = format_content_log_entry(
        target_date=target_date,
        reels=reels,
        avatar_bonus=avatar_bonus,
        dry_run=dry_run,
    )
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(entry)
    return log_path
