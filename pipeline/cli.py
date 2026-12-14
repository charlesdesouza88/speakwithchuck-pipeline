"""Command-line interface for @speakwithchuck daily Reels pipeline.

Main command:
    python -m pipeline run --date YYYY-MM-DD [--slots 12:00,19:00] [--dry-run]

Manual per-step subcommands:
    python -m pipeline check --date YYYY-MM-DD [--slots 12:00,19:00]
    python -m pipeline plan  --date YYYY-MM-DD [--slots 12:00,19:00] [--offline]
    python -m pipeline render --spec path/to/spec.json --title "..." --highlight "..." --color 0
    python -m pipeline qa    --video out/foo_cover.mp4 --thumb thumbs/foo.png
    python -m pipeline host  --file out/foo_cover.mp4 [--dry-run]
    python -m pipeline schedule --channel instagram --slot 12:00 --date YYYY-MM-DD --video-url URL --caption-file cap.txt [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date
from pathlib import Path

from .avatar import DEFAULT_AVATAR_FRAME, assemble_avatar_reel, generate_avatar_intro
from .buffer_client import BufferClient
from .config import PipelinePaths, default_target_date, format_slot_iso, parse_slots
from .host import upload_video
from .plan import plan_day
from .qa import run_qa
from .render import bake_cover, render_spec_video, render_thumbnail
from .runner import run_daily_pipeline


def _parse_date(raw: str | None) -> date:
    if not raw:
        return default_target_date()
    return date.fromisoformat(raw.strip())


def _cmd_run(args: argparse.Namespace) -> int:
    target = _parse_date(args.date)
    slots = parse_slots(args.slots)
    report = run_daily_pipeline(
        target_date=target,
        slots=slots,
        dry_run=args.dry_run,
        offline=args.offline,
        allow_future=args.allow_future,
    )

    if report.empty_slots_count == 0:
        print(f"All slots for {report.target_date} are already filled. Nothing to do.")
        return 0

    print(f"\n=== @speakwithchuck Pipeline Summary ({report.target_date}) ===")
    print(f"Mode: {'DRY RUN (no uploads / no Buffer writes)' if report.dry_run else 'LIVE'}")
    print(f"Content log: {report.content_log_path}")
    for outcome in report.reels:
        print(f"\n--- Slot {outcome.plan.slot} | {', '.join(outcome.plan.channels)} ---")
        print(f"Topic:     {outcome.plan.topic} ({outcome.plan.format})")
        print(f"Spec dur:  {outcome.plan.spec_duration:.1f}s")
        print(f"Cover MP4: {outcome.artifacts.cover_video_path}")
        print(f"Thumbnail: {outcome.artifacts.thumbnail_path}")
        print(f"Sheet PNG: {outcome.qa.contact_sheet_path}")
        print(f"QA:        {outcome.qa.summary}")
        print(f"Video URL: {outcome.upload.public_url}")
        print("Buffer payload(s):")
        for rc in outcome.receipts:
            print(json.dumps(rc.payload, indent=2, ensure_ascii=False))

    if report.avatar_bonus:
        print("\n--- Optional Avatar Mini-Lesson (Mon/Wed/Fri) ---")
        print(f"Topic:     {report.avatar_bonus.topic}")
        print(f"Note:      {report.avatar_bonus.note}")
        print(f"Thumbnail: {report.avatar_thumbnail_path}")
        print(f"Script:\n{report.avatar_bonus.script}")

    if report.notification:
        print("\n--- Notification Preview ---")
        if "body" in report.notification:
            print(report.notification["body"])
        else:
            print(json.dumps(report.notification, indent=2, ensure_ascii=False))

    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    target = _parse_date(args.date)
    slots = parse_slots(args.slots)
    client = BufferClient.from_env(dry_run=args.dry_run)
    state = client.read_channel_state()
    ig_existing = state["instagram"]["queue"] + state["instagram"]["draft"]
    tt_existing = state["tiktok"]["queue"] + state["tiktok"]["draft"]
    empty = client.find_empty_slots(
        target_date=target, slots=slots, ig_existing=ig_existing, tt_existing=tt_existing
    )
    print(
        json.dumps(
            {
                "target_date": target.isoformat(),
                "instagram_queue_count": len(state["instagram"]["queue"]),
                "instagram_draft_count": len(state["instagram"]["draft"]),
                "tiktok_queue_count": len(state["tiktok"]["queue"]),
                "tiktok_draft_count": len(state["tiktok"]["draft"]),
                "empty_slots": [
                    {"slot": a.slot, "scheduled_at": a.scheduled_at, "channels": list(a.channels)}
                    for a in empty
                ],
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def _cmd_plan(args: argparse.Namespace) -> int:
    target = _parse_date(args.date)
    slots = parse_slots(args.slots)
    paths = PipelinePaths()
    client = BufferClient.from_env(dry_run=args.dry_run)
    state = client.read_channel_state()
    ig_existing = state["instagram"]["queue"] + state["instagram"]["draft"]
    tt_existing = state["tiktok"]["queue"] + state["tiktok"]["draft"]
    sent_posts = state["instagram"]["sent"] + state["tiktok"]["sent"]
    empty = client.find_empty_slots(
        target_date=target, slots=slots, ig_existing=ig_existing, tt_existing=tt_existing
    )
    reels, avatar, perf = plan_day(
        target_date=target,
        empty_slots=empty,
        sent_posts=sent_posts,
        existing_buffer_posts=ig_existing + tt_existing,
        topics_used_path=paths.topics_used_path,
        offline=args.offline,
    )
    out = {
        "target_date": target.isoformat(),
        "performance_summary": perf,
        "reels": [r.to_dict() for r in reels],
        "avatar_bonus": avatar.to_dict() if avatar else None,
    }
    if args.output:
        Path(args.output).write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"Wrote plan to {args.output}")
    else:
        print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def _cmd_render(args: argparse.Namespace) -> int:
    paths = PipelinePaths()
    paths.ensure_dirs()
    spec_path = Path(args.spec)
    spec_data = json.loads(spec_path.read_text(encoding="utf-8"))
    reel_name = args.name or next(iter(spec_data.keys()))
    raw_mp4 = render_spec_video(spec_path, reel_name, paths.out_dir)
    thumb_png = render_thumbnail(
        title=args.title,
        highlight=None if args.highlight == "-" else args.highlight,
        out_png=paths.thumbs_dir / f"{reel_name}.png",
        color=args.color,
        out_dir=paths.out_dir,
    )
    cover_mp4 = bake_cover(
        thumb_png=thumb_png,
        raw_mp4=raw_mp4,
        cover_mp4=paths.out_dir / f"{reel_name}_cover.mp4",
        out_dir=paths.out_dir,
    )
    print(json.dumps({"raw": str(raw_mp4), "thumb": str(thumb_png), "cover": str(cover_mp4)}, indent=2))
    return 0


def _cmd_qa(args: argparse.Namespace) -> int:
    paths = PipelinePaths()
    qa_dir = paths.work_dir / "manual_qa"
    result = run_qa(
        video_path=Path(args.video),
        thumb_path=Path(args.thumb),
        work_dir=qa_dir,
        run_vision=not args.no_vision,
    )
    print(
        json.dumps(
            {
                "passed": result.passed,
                "summary": result.summary,
                "contact_sheet": str(result.contact_sheet_path),
                "issues": result.issues,
                "vision_verdict": result.vision_verdict,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0 if result.passed else 1


def _cmd_host(args: argparse.Namespace) -> int:
    res = upload_video(Path(args.file), remote_prefix=args.prefix, dry_run=args.dry_run)
    print(
        json.dumps(
            {
                "backend": res.backend,
                "local_path": res.local_path,
                "public_url": res.public_url,
                "size_bytes": res.size_bytes,
                "verified": res.verified,
            },
            indent=2,
        )
    )
    return 0


def _cmd_polish_avatar(args: argparse.Namespace) -> int:
    """1-command CLI: clean avatar audio, burn muted-viewer hook pill, stitch body, bake cover, QA."""
    paths = PipelinePaths()
    paths.ensure_dirs()
    intro_path = Path(args.intro)
    if not intro_path.is_file():
        raise FileNotFoundError(f"Avatar intro clip not found: {intro_path}")

    reel_name = args.name or intro_path.stem
    work_dir = paths.work_dir / f"polish_{reel_name}"
    work_dir.mkdir(parents=True, exist_ok=True)

    if args.body:
        body_mp4 = Path(args.body)
    elif args.spec:
        spec_path = Path(args.spec)
        spec_data = json.loads(spec_path.read_text(encoding="utf-8"))
        reel_name = args.name or next(iter(spec_data.keys()))
        body_mp4 = render_spec_video(spec_path, reel_name, work_dir)
    else:
        raise ValueError("Provide either --body <video.mp4> or --spec <spec.json>.")

    if args.thumb:
        thumb_png = Path(args.thumb)
    elif args.title:
        thumb_png = render_thumbnail(
            title=args.title,
            highlight=None if args.highlight == "-" else args.highlight,
            out_png=paths.thumbs_dir / f"{reel_name}_avatar.png",
            color=args.color,
            out_dir=paths.out_dir,
        )
    else:
        raise ValueError("Provide either --thumb <thumb.png> or --title '...'.")

    out_cover = Path(args.out) if args.out else (paths.out_dir / f"{reel_name}_avatar_cover.mp4")
    hook_caption = None if args.no_hook_caption else (args.hook_caption or args.title)
    hook_highlight = None if args.highlight == "-" else args.highlight

    assembled = assemble_avatar_reel(
        avatar_mp4=intro_path,
        body_mp4=body_mp4,
        thumb_png=thumb_png,
        out_cover_mp4=out_cover,
        work_dir=work_dir,
        hook_caption=hook_caption,
        hook_highlight=hook_highlight,
    )
    qa_result = run_qa(
        video_path=assembled.cover_mp4,
        thumb_path=thumb_png,
        work_dir=work_dir / "qa",
        run_vision=not args.no_vision,
    )
    print(
        json.dumps(
            {
                "cover_mp4": str(assembled.cover_mp4),
                "thumbnail_png": str(thumb_png),
                "eye_contact_sheet": str(assembled.eye_contact_sheet_png),
                "qa_contact_sheet": str(qa_result.contact_sheet_path),
                "qa_passed": qa_result.passed,
                "qa_summary": qa_result.summary,
                "hook_caption_burned": hook_caption,
                "audio_stats": {
                    "raw_snr_db": assembled.audio_stats.raw_snr_db,
                    "clean_snr_db": assembled.audio_stats.clean_snr_db,
                    "raw_pause_db": assembled.audio_stats.raw_pause_db,
                    "clean_pause_db": assembled.audio_stats.clean_pause_db,
                },
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0 if qa_result.passed else 1


def _cmd_avatar_reel(args: argparse.Namespace) -> int:
    paths = PipelinePaths()
    paths.ensure_dirs()
    spec_path = Path(args.spec)
    spec_data = json.loads(spec_path.read_text(encoding="utf-8"))
    reel_name = args.name or next(iter(spec_data.keys()))
    work_dir = paths.work_dir / f"avatar_{reel_name}"
    work_dir.mkdir(parents=True, exist_ok=True)

    # 1. Render body + thumbnail
    body_mp4 = render_spec_video(spec_path, reel_name, work_dir)
    thumb_png = render_thumbnail(
        title=args.title,
        highlight=None if args.highlight == "-" else args.highlight,
        out_png=paths.thumbs_dir / f"{reel_name}_avatar.png",
        color=args.color,
        out_dir=paths.out_dir,
    )

    # 2. Obtain or generate avatar intro clip
    if args.intro:
        avatar_mp4 = Path(args.intro)
    else:
        if not args.spoken_lines:
            raise ValueError("Provide either --intro <video.mp4> or --spoken-lines '...'")
        avatar_mp4 = generate_avatar_intro(
            spoken_lines=args.spoken_lines,
            out_mp4=work_dir / f"{reel_name}_omni_raw.mp4",
            first_frame=Path(args.first_frame) if args.first_frame else DEFAULT_AVATAR_FRAME,
            duration=args.duration,
            resolution=args.resolution,
            language_note=args.language,
        )

    # 3. Clean audio + burn bold hook caption (default: thumbnail title) + stitch + bake cover
    out_cover = paths.out_dir / f"{reel_name}_avatar_cover.mp4"
    hook_caption = None if args.no_hook_caption else (args.hook_caption or args.title)
    hook_highlight = None if args.highlight == "-" else args.highlight
    assembled = assemble_avatar_reel(
        avatar_mp4=avatar_mp4,
        body_mp4=body_mp4,
        thumb_png=thumb_png,
        out_cover_mp4=out_cover,
        work_dir=work_dir,
        hook_caption=hook_caption,
        hook_highlight=hook_highlight,
    )

    # 4. Run full QA
    qa_result = run_qa(
        video_path=assembled.cover_mp4,
        thumb_path=thumb_png,
        work_dir=work_dir / "qa",
        run_vision=not args.no_vision,
    )
    print(
        json.dumps(
            {
                "cover_mp4": str(assembled.cover_mp4),
                "thumbnail_png": str(thumb_png),
                "eye_contact_sheet": str(assembled.eye_contact_sheet_png),
                "qa_contact_sheet": str(qa_result.contact_sheet_path),
                "qa_passed": qa_result.passed,
                "qa_summary": qa_result.summary,
                "audio_stats": {
                    "raw_snr_db": assembled.audio_stats.raw_snr_db,
                    "clean_snr_db": assembled.audio_stats.clean_snr_db,
                    "raw_pause_db": assembled.audio_stats.raw_pause_db,
                    "clean_pause_db": assembled.audio_stats.clean_pause_db,
                },
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0 if qa_result.passed else 1


def _cmd_schedule(args: argparse.Namespace) -> int:
    target = _parse_date(args.date)
    scheduled_at = format_slot_iso(target, args.slot)
    caption = Path(args.caption_file).read_text(encoding="utf-8").strip()
    client = BufferClient.from_env(dry_run=args.dry_run)
    receipt = client.create_scheduled_draft(
        channel=args.channel,
        slot=args.slot,
        video_url=args.video_url,
        text=caption,
        scheduled_at=scheduled_at,
        dry_run=args.dry_run,
    )
    print(
        json.dumps(
            {
                "channel": receipt.channel,
                "method_used": receipt.method_used,
                "post_id": receipt.post_id,
                "scheduled_at": receipt.scheduled_at,
                "fallback_note": receipt.fallback_note,
                "payload": receipt.payload,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pipeline",
        description="@speakwithchuck automated daily Reels pipeline",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    # run
    p_run = sub.add_parser("run", help="Run full daily pipeline (Steps 0-7)")
    p_run.add_argument("--date", default=None, help="Target date YYYY-MM-DD (default: today + 2 in Sao Paulo)")
    p_run.add_argument("--slots", default=None, help="Comma-separated HH:MM slots (default: 12:00,19:00)")
    p_run.add_argument("--dry-run", action="store_true", help="Render & QA locally, print Buffer payloads without posting")
    p_run.add_argument("--offline", action="store_true", help="Use curated offline bank & skip LLM API calls")
    p_run.add_argument("--allow-future", action="store_true", help="Bypass the today+2 horizon guard (testing only)")
    p_run.set_defaults(func=_cmd_run)

    # check
    p_chk = sub.add_parser("check", help="Step 0: Inspect Buffer queue/drafts and show empty slots")
    p_chk.add_argument("--date", default=None)
    p_chk.add_argument("--slots", default=None)
    p_chk.add_argument("--dry-run", action="store_true")
    p_chk.set_defaults(func=_cmd_check)

    # plan
    p_pln = sub.add_parser("plan", help="Steps 1-2: Plan reels & MWF avatar bonus without rendering")
    p_pln.add_argument("--date", default=None)
    p_pln.add_argument("--slots", default=None)
    p_pln.add_argument("--dry-run", action="store_true")
    p_pln.add_argument("--offline", action="store_true")
    p_pln.add_argument("-o", "--output", default=None, help="Write JSON plan to file")
    p_pln.set_defaults(func=_cmd_plan)

    # render
    p_rnd = sub.add_parser("render", help="Step 3: Render MP4, thumbnail PNG, and _cover.mp4 from a spec JSON")
    p_rnd.add_argument("--spec", required=True)
    p_rnd.add_argument("--name", default=None)
    p_rnd.add_argument("--title", required=True)
    p_rnd.add_argument("--highlight", default="-")
    p_rnd.add_argument("--color", type=int, default=0)
    p_rnd.set_defaults(func=_cmd_render)

    # qa
    p_qa = sub.add_parser("qa", help="Step 4: Run ffprobe + contact sheet + visual QA on a cover MP4")
    p_qa.add_argument("--video", required=True)
    p_qa.add_argument("--thumb", required=True)
    p_qa.add_argument("--no-vision", action="store_true")
    p_qa.set_defaults(func=_cmd_qa)

    # host
    p_hst = sub.add_parser("host", help="Step 5a: Upload a _cover.mp4 to public storage")
    p_hst.add_argument("--file", required=True)
    p_hst.add_argument("--prefix", default="reels")
    p_hst.add_argument("--dry-run", action="store_true")
    p_hst.set_defaults(func=_cmd_host)

    # polish-avatar (1-command local audio denoise + hook caption + stitch + cover bake + QA)
    p_pol = sub.add_parser(
        "polish-avatar",
        help="Clean buzz from a filmed avatar clip, burn muted-viewer hook pill, stitch onto body, bake cover, and QA",
    )
    p_pol.add_argument("--intro", required=True, help="Filmed avatar intro MP4/MOV")
    p_pol.add_argument("--body", default=None, help="Already-rendered motion-graphics body MP4")
    p_pol.add_argument("--spec", default=None, help="Or render body directly from spec JSON")
    p_pol.add_argument("--thumb", default=None, help="Existing thumbnail PNG")
    p_pol.add_argument("--title", default=None, help="Thumbnail title (also default burned hook caption)")
    p_pol.add_argument("--highlight", default="-", help="Highlight word(s) for thumbnail and hook pill")
    p_pol.add_argument("--color", type=int, default=2, help="Thumbnail color 0-5 (when rendering thumb)")
    p_pol.add_argument("--name", default=None, help="Output base name")
    p_pol.add_argument("--out", default=None, help="Output _cover.mp4 path")
    p_pol.add_argument("--hook-caption", default=None, help="Override burned hook caption text")
    p_pol.add_argument("--no-hook-caption", action="store_true", help="Skip burning hook caption pill")
    p_pol.add_argument("--no-vision", action="store_true")
    p_pol.set_defaults(func=_cmd_polish_avatar)

    # avatar-reel
    p_av = sub.add_parser(
        "avatar-reel",
        help="Generate (Gemini Omni) or polish an avatar intro, clean buzz, stitch onto spec, bake cover, and QA",
    )
    p_av.add_argument("--spec", required=True, help="Spec JSON for the motion-graphics body")
    p_av.add_argument("--name", default=None)
    p_av.add_argument("--title", required=True, help="Thumbnail title")
    p_av.add_argument("--highlight", default="-", help="Thumbnail highlight words")
    p_av.add_argument("--color", type=int, default=2, help="Thumbnail palette color 0-5")
    p_av.add_argument("--intro", default=None, help="Existing avatar intro MP4 (skip Gemini generation)")
    p_av.add_argument("--spoken-lines", default=None, help="Exact spoken lines for Gemini Omni 1.2 Flash")
    p_av.add_argument("--first-frame", default=None, help="Override reference portrait image path")
    p_av.add_argument("--duration", type=int, default=6, help="Avatar clip duration in seconds (3-15)")
    p_av.add_argument("--resolution", default="1080p", choices=["720p", "1080p"])
    p_av.add_argument("--language", default="American English", help="Voice/language description")
    p_av.add_argument("--hook-caption", default=None, help="Bold hook caption burned onto avatar intro (defaults to --title)")
    p_av.add_argument("--no-hook-caption", action="store_true", help="Disable burned hook caption on avatar intro")
    p_av.add_argument("--no-vision", action="store_true")
    p_av.set_defaults(func=_cmd_avatar_reel)

    # schedule
    p_sch = sub.add_parser("schedule", help="Step 5b: Create a single Buffer scheduled draft")
    p_sch.add_argument("--channel", required=True, choices=["instagram", "tiktok"])
    p_sch.add_argument("--date", required=True)
    p_sch.add_argument("--slot", required=True)
    p_sch.add_argument("--video-url", required=True)
    p_sch.add_argument("--caption-file", required=True)
    p_sch.add_argument("--dry-run", action="store_true")
    p_sch.set_defaults(func=_cmd_schedule)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
