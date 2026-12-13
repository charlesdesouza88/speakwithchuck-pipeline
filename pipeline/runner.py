"""End-to-end daily Reels pipeline runner (Steps 0 through 7)."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from .buffer_client import BufferClient, DraftReceipt
from .config import (
    ExternalCallError,
    PipelinePaths,
    default_target_date,
    today_sao_paulo,
)
from .host import HostUploadResult, upload_video
from .log import append_content_log, record_used_topic
from .notify import DraftSummaryLine, notify_drafts_added, notify_error
from .plan import AvatarBonusPlan, ReelPlan, plan_day
from .qa import QAFailedError, QAResult, auto_repair_plan, run_qa
from .render import RenderArtifacts, render_avatar_bonus_thumbnail, render_reel

logger = logging.getLogger(__name__)


@dataclass
class ReelRunOutcome:
    plan: ReelPlan
    artifacts: RenderArtifacts
    qa: QAResult
    upload: HostUploadResult
    receipts: list[DraftReceipt] = field(default_factory=list)


@dataclass
class PipelineRunReport:
    target_date: str
    dry_run: bool
    slots_requested: list[str]
    empty_slots_count: int
    reels: list[ReelRunOutcome] = field(default_factory=list)
    avatar_bonus: AvatarBonusPlan | None = None
    avatar_thumbnail_path: Path | None = None
    content_log_path: Path | None = None
    notification: dict[str, Any] | None = None
    performance_summary: dict[str, Any] = field(default_factory=dict)

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "target_date": self.target_date,
            "dry_run": self.dry_run,
            "slots_requested": self.slots_requested,
            "empty_slots_count": self.empty_slots_count,
            "performance_summary": self.performance_summary,
            "reels": [
                {
                    "reel_name": r.plan.reel_name,
                    "slot": r.plan.slot,
                    "scheduled_at": r.plan.scheduled_at,
                    "channels": r.plan.channels,
                    "format": r.plan.format,
                    "topic": r.plan.topic,
                    "thumbnail_title": r.plan.thumbnail_title,
                    "thumbnail_highlight": r.plan.thumbnail_highlight,
                    "thumbnail_color": r.plan.thumbnail_color,
                    "spec_duration": r.plan.spec_duration,
                    "cover_video_path": str(r.artifacts.cover_video_path),
                    "thumbnail_path": str(r.artifacts.thumbnail_path),
                    "contact_sheet_path": str(r.qa.contact_sheet_path) if r.qa.contact_sheet_path else None,
                    "qa_passed": r.qa.passed,
                    "qa_summary": r.qa.summary,
                    "public_url": r.upload.public_url,
                    "buffer_payloads": [rc.payload for rc in r.receipts],
                    "buffer_receipts": [
                        {
                            "channel": rc.channel,
                            "method_used": rc.method_used,
                            "post_id": rc.post_id,
                            "scheduled_at": rc.scheduled_at,
                            "fallback_note": rc.fallback_note,
                        }
                        for rc in r.receipts
                    ],
                }
                for r in self.reels
            ],
            "avatar_bonus": (
                {
                    **self.avatar_bonus.to_dict(),
                    "thumbnail_path": str(self.avatar_thumbnail_path)
                    if self.avatar_thumbnail_path
                    else None,
                }
                if self.avatar_bonus
                else None
            ),
            "content_log_path": str(self.content_log_path) if self.content_log_path else None,
            "notification": self.notification,
        }


def enforce_date_horizon(target_date: date, *, allow_future: bool = False) -> None:
    """Guardrail: never schedule past today + 2 in America/Sao_Paulo."""
    if allow_future:
        return
    max_date = today_sao_paulo() + timedelta(days=2)
    if target_date > max_date:
        raise ValueError(
            f"Refusing target date {target_date.isoformat()}: exceeds today + 2 "
            f"({max_date.isoformat()}). Buffer's 10-post cap requires filling at most today + 2."
        )


def run_daily_pipeline(
    *,
    target_date: date | None = None,
    slots: list[str] | None = None,
    dry_run: bool = False,
    offline: bool = False,
    allow_future: bool = False,
    paths: PipelinePaths | None = None,
    buffer_client: BufferClient | None = None,
) -> PipelineRunReport:
    """Execute Steps 0-7 for target_date (defaults to today + 2 in America/Sao_Paulo)."""
    paths = paths or PipelinePaths()
    paths.ensure_dirs()
    target = target_date or default_target_date()
    target_str = target.isoformat()
    slot_list = slots or ["12:00", "19:00"]

    enforce_date_horizon(target, allow_future=allow_future)

    client = buffer_client or BufferClient.from_env(dry_run=dry_run)
    stage = "step0_check_buffer"

    try:
        # ------------------------------------------------------------------
        # Step 0: Check Buffer queue + drafts for both channels
        # ------------------------------------------------------------------
        logger.info("Step 0: Checking Buffer queue and drafts for %s...", target_str)
        state = client.read_channel_state()
        ig_existing = state["instagram"]["queue"] + state["instagram"]["draft"]
        tt_existing = state["tiktok"]["queue"] + state["tiktok"]["draft"]
        sent_posts = state["instagram"]["sent"] + state["tiktok"]["sent"]

        empty_slots = client.find_empty_slots(
            target_date=target,
            slots=slot_list,
            ig_existing=ig_existing,
            tt_existing=tt_existing,
        )

        if not empty_slots:
            logger.info("All requested slots for %s are already filled. Exiting quietly.", target_str)
            return PipelineRunReport(
                target_date=target_str,
                dry_run=dry_run,
                slots_requested=slot_list,
                empty_slots_count=0,
            )

        # Enforce Buffer 10-post free-plan cap per channel
        ig_planned = sum(1 for a in empty_slots if "instagram" in a.channels)
        tt_planned = sum(1 for a in empty_slots if "tiktok" in a.channels)
        client.check_cap("instagram", len(state["instagram"]["queue"]), ig_planned)
        client.check_cap("tiktok", len(state["tiktok"]["queue"]), tt_planned)

        # ------------------------------------------------------------------
        # Step 1 & 2 (plus Step 6 script): Learn + Write
        # ------------------------------------------------------------------
        stage = "step1_2_plan"
        logger.info("Step 1-2: Planning %d reel(s) for %s...", len(empty_slots), target_str)
        planned_reels, avatar_bonus, perf_summary = plan_day(
            target_date=target,
            empty_slots=empty_slots,
            sent_posts=sent_posts,
            existing_buffer_posts=ig_existing + tt_existing,
            topics_used_path=paths.topics_used_path,
            offline=offline,
        )

        day_work_dir = paths.work_dir / target_str
        specs_dir = day_work_dir / "specs"
        qa_dir = day_work_dir / "qa"
        specs_dir.mkdir(parents=True, exist_ok=True)
        qa_dir.mkdir(parents=True, exist_ok=True)

        outcomes: list[ReelRunOutcome] = []
        summary_lines: list[DraftSummaryLine] = []
        log_entries: list[dict[str, Any]] = []

        # ------------------------------------------------------------------
        # Step 3, 4, 5: Render -> QA (with repair loop) -> Host -> Schedule
        # ------------------------------------------------------------------
        for plan in planned_reels:
            current_plan = plan
            artifacts: RenderArtifacts | None = None
            qa_result: QAResult | None = None

            for qa_attempt in (1, 2):
                stage = f"step3_render_{current_plan.reel_name}"
                logger.info(
                    "Step 3: Rendering %s (attempt %d/2)...", current_plan.reel_name, qa_attempt
                )
                artifacts = render_reel(
                    current_plan,
                    out_dir=paths.out_dir,
                    thumbs_dir=paths.thumbs_dir,
                    specs_dir=specs_dir,
                )

                stage = f"step4_qa_{current_plan.reel_name}"
                logger.info("Step 4: Running QA gate on %s...", artifacts.cover_video_path.name)
                qa_result = run_qa(
                    video_path=artifacts.cover_video_path,
                    thumb_path=artifacts.thumbnail_path,
                    work_dir=qa_dir,
                    plan=current_plan,
                    run_vision=not offline,
                )
                logger.info("QA verdict for %s: %s", current_plan.reel_name, qa_result.summary)
                if qa_result.passed:
                    break
                if qa_attempt == 1:
                    logger.warning(
                        "QA failed for %s (%s); auto-fixing spec and re-rendering...",
                        current_plan.reel_name,
                        qa_result.issues,
                    )
                    current_plan = auto_repair_plan(current_plan, qa_result.issues)

            assert artifacts is not None and qa_result is not None
            if not qa_result.passed:
                raise QAFailedError(
                    f"Reel {current_plan.reel_name} failed QA after repair: {qa_result.issues}. "
                    "Refusing to upload."
                )

            # Step 5a: Upload `_cover.mp4` (NEVER raw render)
            stage = f"step5_host_{current_plan.reel_name}"
            logger.info("Step 5a: Uploading %s...", artifacts.cover_video_path.name)
            upload_res = upload_video(
                artifacts.cover_video_path,
                remote_prefix=f"reels/{target_str}",
                dry_run=dry_run,
            )

            # Step 5b: Create Buffer scheduled drafts
            stage = f"step5_buffer_{current_plan.reel_name}"
            receipts: list[DraftReceipt] = []
            for channel in current_plan.channels:
                logger.info(
                    "Step 5b: Creating %s draft for %s at %s...",
                    channel,
                    current_plan.reel_name,
                    current_plan.scheduled_at,
                )
                rc = client.create_scheduled_draft(
                    channel=channel,
                    slot=current_plan.slot,
                    video_url=upload_res.public_url,
                    text=current_plan.full_caption,
                    scheduled_at=current_plan.scheduled_at,
                    dry_run=dry_run,
                    local_video_path=artifacts.cover_video_path,
                )
                receipts.append(rc)

            outcomes.append(
                ReelRunOutcome(
                    plan=current_plan,
                    artifacts=artifacts,
                    qa=qa_result,
                    upload=upload_res,
                    receipts=receipts,
                )
            )
            fallback_notes = [r.fallback_note for r in receipts if r.fallback_note]
            summary_lines.append(
                DraftSummaryLine(
                    day=target_str,
                    time_slot=current_plan.slot,
                    channels=tuple(current_plan.channels),
                    topic=current_plan.topic,
                    thumb_path=artifacts.thumbnail_path,
                    fallback_note="; ".join(fallback_notes) if fallback_notes else None,
                )
            )

            entry_dict = current_plan.to_dict()
            entry_dict.update(
                {
                    "cover_video_path": str(artifacts.cover_video_path),
                    "thumbnail_path": str(artifacts.thumbnail_path),
                    "public_url": upload_res.public_url,
                    "qa_summary": qa_result.summary,
                    "buffer_receipts": [
                        {
                            "channel": r.channel,
                            "method_used": r.method_used,
                            "post_id": r.post_id,
                            "fallback_note": r.fallback_note,
                        }
                        for r in receipts
                    ],
                }
            )
            log_entries.append(entry_dict)

            if not dry_run:
                record_used_topic(
                    slug=current_plan.slug,
                    topic=current_plan.topic,
                    fmt=current_plan.format,
                    keywords=current_plan.keywords,
                    target_date=target_str,
                    status="drafted",
                    path=paths.topics_used_path,
                )

        # ------------------------------------------------------------------
        # Step 6: Avatar bonus thumbnail (Mon/Wed/Fri only, never TTS/video)
        # ------------------------------------------------------------------
        avatar_thumb_path: Path | None = None
        avatar_log_dict: dict[str, Any] | None = None
        if avatar_bonus:
            stage = "step6_avatar_bonus"
            logger.info("Step 6: Rendering MWF avatar bonus thumbnail for %s...", target_str)
            avatar_thumb_path = render_avatar_bonus_thumbnail(
                avatar_bonus,
                target_date_str=target_str,
                thumbs_dir=paths.thumbs_dir,
                out_dir=paths.out_dir,
            )
            avatar_log_dict = avatar_bonus.to_dict()
            avatar_log_dict["thumbnail_path"] = str(avatar_thumb_path)

        # ------------------------------------------------------------------
        # Running Content Log
        # ------------------------------------------------------------------
        stage = "step6_log"
        log_target = (day_work_dir / "dry_run_content_log.md") if dry_run else paths.content_log_path
        written_log = append_content_log(
            target_date=target_str,
            reels=log_entries,
            avatar_bonus=avatar_log_dict,
            log_path=log_target,
            dry_run=dry_run,
        )

        # ------------------------------------------------------------------
        # Step 7: Notify Chuck (only when drafts were added)
        # ------------------------------------------------------------------
        stage = "step7_notify"
        notification = notify_drafts_added(
            target_str,
            summary_lines,
            avatar_bonus_title=avatar_bonus.topic if avatar_bonus else None,
            avatar_thumb_path=avatar_thumb_path,
            dry_run=dry_run,
        )

        report = PipelineRunReport(
            target_date=target_str,
            dry_run=dry_run,
            slots_requested=slot_list,
            empty_slots_count=len(empty_slots),
            reels=outcomes,
            avatar_bonus=avatar_bonus,
            avatar_thumbnail_path=avatar_thumb_path,
            content_log_path=written_log,
            notification=notification,
            performance_summary=perf_summary,
        )

        # Persist machine-readable run summary in work/<date>/run_report.json
        (day_work_dir / "run_report.json").write_text(
            json.dumps(report.to_json_dict(), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return report

    except ExternalCallError as exc:
        logger.error("Stopping pipeline at %s after 2 failed external attempts: %s", stage, exc)
        if not dry_run:
            notify_error(stage, exc, target_date=target_str)
        raise
    except Exception as exc:
        logger.error("Pipeline failed at %s: %s", stage, exc)
        if not dry_run:
            notify_error(stage, exc, target_date=target_str)
        raise
