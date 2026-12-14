"""Automated unit tests for @speakwithchuck pipeline modules and guardrails."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from pipeline.buffer_client import (
    BufferClient,
    BufferPost,
    DryRunBufferBackend,
    build_zapier_payload,
    parse_buffer_timestamp,
)
from pipeline.config import (
    BUFFER_IG_CHANNEL_ID,
    BUFFER_ORG_ID,
    BUFFER_TT_CHANNEL_ID,
    ExternalCallError,
    PipelinePaths,
    env_str,
    format_slot_iso,
    parse_slots,
    retry_twice,
    today_sao_paulo,
)
from pipeline.notify import DraftSummaryLine, format_drafts_message, notify_drafts_added
from pipeline.plan import (
    CURATED_REEL_BANK,
    ReelPlan,
    contains_emoji,
    plan_day,
    validate_reel_plan,
)
from pipeline.runner import enforce_date_horizon, run_daily_pipeline


# ---------------------------------------------------------------------------
# Config & Retry Guardrail
# ---------------------------------------------------------------------------
def test_retry_twice_stops_after_two_attempts() -> None:
    calls = {"n": 0}

    def always_fail() -> None:
        calls["n"] += 1
        raise RuntimeError("boom")

    with pytest.raises(ExternalCallError) as exc_info:
        retry_twice(always_fail, label="test.op", delay_seconds=0)

    assert calls["n"] == 2
    assert exc_info.value.attempts == 2


def test_env_str_falls_back_on_empty_string(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_MODEL", "")
    assert env_str("LLM_MODEL", "gemini-2.5-flash") == "gemini-2.5-flash"
    monkeypatch.setenv("LLM_MODEL", "   ")
    assert env_str("LLM_MODEL", "gemini-2.5-flash") == "gemini-2.5-flash"
    monkeypatch.setenv("LLM_MODEL", "gemini-2.5-pro")
    assert env_str("LLM_MODEL", "gemini-2.5-flash") == "gemini-2.5-pro"


def test_format_slot_iso_and_parse_slots() -> None:
    assert format_slot_iso(date(2026, 12, 15), "12:00") == "2026-12-15T12:00:00-03:00"
    assert parse_slots("12:00, 13:45, 15:30, 17:15, 19:00") == [
        "12:00",
        "13:45",
        "15:30",
        "17:15",
        "19:00",
    ]


# ---------------------------------------------------------------------------
# Buffer Client & Guardrails
# ---------------------------------------------------------------------------
def test_build_zapier_payload_enforces_drafts_and_ig_fields() -> None:
    ig = build_zapier_payload(
        channel="instagram",
        video_url="https://cdn.example/reel_cover.mp4",
        text="Caption #professorchuck",
        scheduled_at="2026-12-15T12:00:00-03:00",
        method="schedule_draft",
    )
    assert ig["organizationId"] == BUFFER_ORG_ID
    assert ig["channelId"] == BUFFER_IG_CHANNEL_ID
    assert ig["method"] == "schedule_draft"
    assert ig["attachment"] == "video"
    assert ig["scheduling_type"] == "direct"
    assert ig["ig_post_type"] == "reels"
    assert ig["ig_share_to_feed"] is True
    assert ig["scheduled_at"] == "2026-12-15T12:00:00-03:00"

    tt = build_zapier_payload(
        channel="tiktok",
        video_url="https://cdn.example/reel_cover.mp4",
        text="Caption #professorchuck",
        scheduled_at="2026-12-15T19:00:00-03:00",
        method="schedule_draft",
    )
    assert tt["channelId"] == BUFFER_TT_CHANNEL_ID
    assert "ig_post_type" not in tt

    with pytest.raises(ValueError):
        build_zapier_payload(
            channel="instagram",
            video_url="https://cdn.example/reel_cover.mp4",
            text="nope",
            scheduled_at="2026-12-15T12:00:00-03:00",
            method="schedule",  # forbidden by guardrail!
        )


def test_find_empty_slots_is_idempotent() -> None:
    client = BufferClient(DryRunBufferBackend())
    target = date(2026, 12, 15)
    ig_existing = [
        BufferPost(
            post_id="p1",
            channel="instagram",
            status="draft",
            text="Already drafted noon",
            scheduled_at_sp=parse_buffer_timestamp("2026-12-15T12:00:00-03:00"),
        )
    ]
    tt_existing: list[BufferPost] = []
    empty = client.find_empty_slots(
        target_date=target,
        slots=["12:00", "19:00"],
        ig_existing=ig_existing,
        tt_existing=tt_existing,
    )
    assert len(empty) == 1
    assert empty[0].slot == "19:00"
    assert empty[0].channels == ("instagram", "tiktok")


def test_buffer_cap_enforced() -> None:
    client = BufferClient(DryRunBufferBackend())
    client.check_cap("instagram", current_queued_count=8, planned_new=2)
    with pytest.raises(RuntimeError, match="cap exceeded"):
        client.check_cap("instagram", current_queued_count=9, planned_new=2)


class _FlakyScheduleDraftBackend:
    name = "fake"

    def __init__(self) -> None:
        self.methods_called: list[str] = []

    def list_posts(self, channel: str, status: str) -> list[BufferPost]:
        return []

    def create_draft(
        self,
        *,
        channel: str,
        video_url: str,
        text: str,
        scheduled_at: str,
        method: str,
        local_video_path: Path | None = None,
    ) -> dict[str, Any]:
        self.methods_called.append(method)
        if method == "schedule_draft":
            raise RuntimeError("schedule_draft unsupported")
        return {"id": "plain_draft_123"}


def test_schedule_draft_falls_back_to_plain_draft() -> None:
    backend = _FlakyScheduleDraftBackend()
    client = BufferClient(backend)
    receipt = client.create_scheduled_draft(
        channel="instagram",
        slot="12:00",
        video_url="https://cdn.example/a_cover.mp4",
        text="hello #professorchuck",
        scheduled_at="2026-12-15T12:00:00-03:00",
    )
    assert backend.methods_called == ["schedule_draft", "draft"]
    assert receipt.method_used == "draft"
    assert receipt.post_id == "plain_draft_123"
    assert receipt.fallback_note is not None
    assert "2026-12-15T12:00:00-03:00" in receipt.fallback_note


# ---------------------------------------------------------------------------
# Planning, Validation, Deduplication, and MWF Avatar Bonus
# ---------------------------------------------------------------------------
def test_all_curated_bank_reels_pass_validation() -> None:
    for idx, entry in enumerate(CURATED_REEL_BANK):
        plan = ReelPlan(
            reel_name=f"test_{entry['slug']}",
            slug=entry["slug"],
            topic=entry["topic"],
            format=entry["format"],
            slot="12:00",
            scheduled_at="2026-12-15T12:00:00-03:00",
            channels=["instagram"],
            keywords=entry["keywords"],
            thumbnail_title=entry["thumbnail_title"],
            thumbnail_highlight=entry["thumbnail_highlight"],
            thumbnail_color=idx % 6,
            scenes=entry["scenes"],
            caption=entry["caption"],
            hashtags=entry["hashtags"],
        )
        errors = validate_reel_plan(plan)
        assert errors == [], f"{entry['slug']} failed validation: {errors}"


def test_validate_reel_plan_catches_violations() -> None:
    bad = ReelPlan(
        reel_name="bad_reel",
        slug="bad_reel",
        topic="Duolingo tips",
        format="phrase_list",
        slot="12:00",
        scheduled_at="2026-12-15T12:00:00-03:00",
        channels=["instagram"],
        keywords=["bad"],
        thumbnail_title="Title with emoji 🔥 too many words here now",
        thumbnail_highlight="MissingWord",
        thumbnail_color=9,
        scenes=[
            {"type": "phrase", "args": ["Hello 😊", "essa tradução é muito longa demais mesmo", None], "dur": 3.0},
        ],
        caption="Just a caption without CTA",
        hashtags=["#inglês"],
    )
    errors = validate_reel_plan(bad)
    joined = "\n".join(errors)
    assert "First scene must be 'hook'" in joined
    assert "Last scene must be 'end'" in joined
    assert "emoji not allowed" in joined
    assert "max 25" in joined
    assert "15-30s" in joined
    assert "#professorchuck" in joined
    assert "segue pra uma frase nova por dia" in joined
    assert "duolingo" in joined.lower()
    assert contains_emoji("🔥")


def test_plan_day_distinct_formats_colors_and_mwf_bonus(tmp_path: Path) -> None:
    topics_path = Path(__file__).resolve().parent.parent / "data" / "topics_used.json"
    client = BufferClient(DryRunBufferBackend())

    # Tuesday (2026-12-15) -> NO avatar bonus
    tue = date(2026, 12, 15)
    tue_slots = client.find_empty_slots(
        target_date=tue, slots=["12:00", "19:00"], ig_existing=[], tt_existing=[]
    )
    reels, avatar_tue, _ = plan_day(
        target_date=tue,
        empty_slots=tue_slots,
        sent_posts=[],
        existing_buffer_posts=[],
        topics_used_path=topics_path,
        offline=True,
    )
    assert len(reels) == 2
    assert reels[0].topic != reels[1].topic
    assert reels[0].format != reels[1].format
    assert reels[0].thumbnail_color != reels[1].thumbnail_color
    assert reels[0].channels == ["instagram"]
    assert reels[1].channels == ["instagram", "tiktok"]
    assert avatar_tue is None

    # Wednesday (2026-12-16) -> YES avatar bonus
    wed = date(2026, 12, 16)
    wed_slots = client.find_empty_slots(
        target_date=wed, slots=["12:00", "19:00"], ig_existing=[], tt_existing=[]
    )
    _, avatar_wed, _ = plan_day(
        target_date=wed,
        empty_slots=wed_slots,
        sent_posts=[],
        existing_buffer_posts=[],
        topics_used_path=topics_path,
        offline=True,
    )
    assert avatar_wed is not None
    assert "optional" in avatar_wed.note.lower()


def test_horizon_guardrail_blocks_past_today_plus_2() -> None:
    too_far = today_sao_paulo() + timedelta(days=3)
    with pytest.raises(ValueError, match="today \\+ 2"):
        enforce_date_horizon(too_far)


def test_runner_exits_quietly_when_slots_filled(tmp_path: Path) -> None:
    target = today_sao_paulo() + timedelta(days=2)
    snapshot = {
        "instagram": {
            "queue": [
                {"id": "1", "text": "Noon", "scheduled_at": format_slot_iso(target, "12:00")},
                {"id": "2", "text": "Eve", "scheduled_at": format_slot_iso(target, "19:00")},
            ],
            "draft": [],
            "sent": [],
        },
        "tiktok": {
            "queue": [
                {"id": "3", "text": "Eve TT", "scheduled_at": format_slot_iso(target, "19:00")},
            ],
            "draft": [],
            "sent": [],
        },
    }
    snap_path = tmp_path / "snap.json"
    snap_path.write_text(__import__("json").dumps(snapshot), encoding="utf-8")
    client = BufferClient(DryRunBufferBackend(snapshot_path=snap_path))
    paths = PipelinePaths(
        out_dir=tmp_path / "out",
        thumbs_dir=tmp_path / "thumbs",
        work_dir=tmp_path / "work",
        topics_used_path=Path(__file__).resolve().parent.parent / "data" / "topics_used.json",
        content_log_path=tmp_path / "content_log.md",
    )
    report = run_daily_pipeline(
        target_date=target,
        slots=["12:00", "19:00"],
        dry_run=True,
        offline=True,
        paths=paths,
        buffer_client=client,
    )
    assert report.empty_slots_count == 0
    assert report.reels == []
    assert report.notification is None


def test_notify_skips_when_empty_and_formats_when_nonempty() -> None:
    assert notify_drafts_added("2026-12-15", [], dry_run=True) is None
    msg = format_drafts_message(
        [
            DraftSummaryLine("2026-12-15", "12:00", ("instagram",), "Alternatives to Thank you"),
            DraftSummaryLine("2026-12-15", "19:00", ("instagram", "tiktok"), "For vs Since quiz"),
        ]
    )
    assert "Approve them in Buffer → Drafts." in msg
    assert "2026-12-15 12:00 (IG)" in msg
    assert "2026-12-15 19:00 (IG + TikTok)" in msg


def test_hook_overlay_and_seasonal_hints_and_polish_cli(tmp_path: Path) -> None:
    from PIL import Image

    from pipeline.avatar import render_hook_overlay_png
    from pipeline.cli import build_parser
    from pipeline.plan import seasonal_theme_hint

    overlay = render_hook_overlay_png(
        "Superlativos em inglês: Teste rápido",
        tmp_path / "overlay.png",
        highlight="Superlativos",
    )
    im = Image.open(overlay)
    assert im.size == (1080, 1920)
    assert im.mode == "RGBA"
    # Verify upper face zone is transparent while lower-third safe zone has opaque pixels
    assert im.getpixel((540, 600))[3] == 0
    assert im.getpixel((540, 1440))[3] > 200

    assert "Holiday" in seasonal_theme_hint(date(2026, 12, 16))
    assert "New Year" in seasonal_theme_hint(date(2026, 12, 29))

    parser = build_parser()
    parsed = parser.parse_args(
        [
            "polish-avatar",
            "--intro",
            "intro.mp4",
            "--body",
            "body.mp4",
            "--thumb",
            "thumb.png",
            "--hook-caption",
            "MAKE ou DO? Teste rápido",
            "--highlight",
            "MAKE DO?",
        ]
    )
    assert parsed.command == "polish-avatar"
    assert parsed.hook_caption == "MAKE ou DO? Teste rápido"
    assert parsed.no_hook_caption is False
