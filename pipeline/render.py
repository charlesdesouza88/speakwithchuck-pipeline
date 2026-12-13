"""Step 3: Rendering wrapper around kit/render2.py and kit/thumb.py.

Uses kit/render2.py and kit/thumb.py as-is (preserving REEL_SPEED=0.85 and kit/assets/face.png).
Produces:
- spec JSON file
- raw render `<out>/<name>.mp4`
- thumbnail PNG `<thumbs>/<name>.png`
- cover-baked final video `<out>/<name>_cover.mp4` (this is the file uploaded to Buffer!)
- optional MWF avatar bonus thumbnail PNG
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .config import KIT_DIR, resolve_font_dir
from .plan import AvatarBonusPlan, ReelPlan

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RenderArtifacts:
    reel_name: str
    spec_path: Path
    raw_video_path: Path
    thumbnail_path: Path
    cover_video_path: Path


def _kit_env(out_dir: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["REELS_OUT"] = str(out_dir.resolve())
    env["INTER_FONT_DIR"] = str(resolve_font_dir().resolve())
    # Explicitly preserve Chuck's REEL_SPEED=0.85 choice unless overridden in env
    env.setdefault("REEL_SPEED", "0.85")
    return env


def _run_kit(cmd: list[str], env: dict[str, str], label: str) -> None:
    logger.info("Running %s: %s", label, " ".join(cmd))
    res = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(
            f"{label} failed (exit {res.returncode}):\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"
        )


def render_thumbnail(
    *,
    title: str,
    highlight: str | None,
    out_png: Path,
    color: int,
    out_dir: Path,
) -> Path:
    """Render a thumbnail PNG via kit/thumb.py make using '-' (kit/assets/face.png)."""
    out_png.parent.mkdir(parents=True, exist_ok=True)
    hl_arg = highlight.strip() if highlight and highlight.strip() else "-"
    cmd = [
        sys.executable,
        str(KIT_DIR / "thumb.py"),
        "make",
        title,
        hl_arg,
        "-",
        str(out_png),
        str(int(color) % 6),
    ]
    _run_kit(cmd, _kit_env(out_dir), label=f"thumb.make.{out_png.stem}")
    if not out_png.is_file():
        raise FileNotFoundError(f"Expected thumbnail not produced: {out_png}")
    return out_png


def bake_cover(
    *,
    thumb_png: Path,
    raw_mp4: Path,
    cover_mp4: Path,
    out_dir: Path,
) -> Path:
    """Prepend the thumbnail into the first 4 frames via kit/thumb.py cover."""
    cover_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        str(KIT_DIR / "thumb.py"),
        "cover",
        str(thumb_png),
        str(raw_mp4),
        str(cover_mp4),
    ]
    _run_kit(cmd, _kit_env(out_dir), label=f"thumb.cover.{cover_mp4.stem}")
    if not cover_mp4.is_file():
        raise FileNotFoundError(f"Expected cover MP4 not produced: {cover_mp4}")
    return cover_mp4


def render_spec_video(spec_path: Path, reel_name: str, out_dir: Path) -> Path:
    """Render raw MP4 from spec JSON via kit/render2.py."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        str(KIT_DIR / "render2.py"),
        str(spec_path),
    ]
    _run_kit(cmd, _kit_env(out_dir), label=f"render2.{reel_name}")
    raw_mp4 = out_dir / f"{reel_name}.mp4"
    if not raw_mp4.is_file():
        raise FileNotFoundError(f"Expected rendered MP4 not produced: {raw_mp4}")
    return raw_mp4


def render_reel(
    plan: ReelPlan,
    *,
    out_dir: Path,
    thumbs_dir: Path,
    specs_dir: Path,
) -> RenderArtifacts:
    """Full Step 3 for one ReelPlan: write spec JSON, render MP4, render thumb, bake cover."""
    specs_dir.mkdir(parents=True, exist_ok=True)
    spec_path = specs_dir / f"{plan.reel_name}.json"
    spec_path.write_text(
        json.dumps(plan.to_spec_dict(), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    raw_mp4 = render_spec_video(spec_path, plan.reel_name, out_dir)
    thumb_png = render_thumbnail(
        title=plan.thumbnail_title,
        highlight=plan.thumbnail_highlight,
        out_png=thumbs_dir / f"{plan.reel_name}.png",
        color=plan.thumbnail_color,
        out_dir=out_dir,
    )
    cover_mp4 = bake_cover(
        thumb_png=thumb_png,
        raw_mp4=raw_mp4,
        cover_mp4=out_dir / f"{plan.reel_name}_cover.mp4",
        out_dir=out_dir,
    )
    return RenderArtifacts(
        reel_name=plan.reel_name,
        spec_path=spec_path,
        raw_video_path=raw_mp4,
        thumbnail_path=thumb_png,
        cover_video_path=cover_mp4,
    )


def render_avatar_bonus_thumbnail(
    bonus: AvatarBonusPlan,
    *,
    target_date_str: str,
    thumbs_dir: Path,
    out_dir: Path,
) -> Path:
    """Render only the thumbnail PNG for a Mon/Wed/Fri optional avatar mini-lesson."""
    fname = f"{target_date_str}_{bonus.slug[:24]}_avatar.png"
    return render_thumbnail(
        title=bonus.thumbnail_title,
        highlight=bonus.thumbnail_highlight,
        out_png=thumbs_dir / fname,
        color=bonus.thumbnail_color,
        out_dir=out_dir,
    )
