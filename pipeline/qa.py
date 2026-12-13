"""Step 4: QA gate (ffprobe checks + contact sheet + visual & LLM vision checks + auto-repair).

Must pass before any video is uploaded or scheduled:
1. ffprobe: duration 15-40 s, 1080x1920, 30 fps, H.264 video + AAC audio.
2. Contact sheet: thumbnail + frames at 0.05s, ~5s, ~13s (and end card) stitched into a PNG.
3. Visual checks:
   - Programmatic checks: face card present, yellow highlight bar present when requested,
     no blank/frozen frames, text sprite bounding-box fit check against card width.
   - Optional LLM vision check on the contact sheet (when GEMINI/ANTHROPIC/OPENAI key is set)
     returning pass/fail + reason.
4. Auto-fix & re-render helper if QA fails; never upload a failing reel.
"""

from __future__ import annotations

import base64
import copy
import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import requests
from PIL import Image, ImageDraw, ImageFont

from .config import retry_twice
from .plan import ReelPlan, validate_reel_plan

logger = logging.getLogger(__name__)


class QAFailedError(RuntimeError):
    """Raised when a rendered reel fails the QA gate."""


@dataclass
class ProbeInfo:
    duration: float
    width: int
    height: int
    fps: float
    video_codec: str
    audio_codec: str


@dataclass
class QAResult:
    passed: bool
    probe: ProbeInfo | None
    contact_sheet_path: Path | None
    issues: list[str] = field(default_factory=list)
    vision_verdict: dict[str, Any] | None = None

    @property
    def summary(self) -> str:
        status = "PASS" if self.passed else "FAIL"
        if self.probe:
            tech = (
                f"{self.probe.duration:.1f}s {self.probe.width}x{self.probe.height} "
                f"{self.probe.fps:.0f}fps {self.probe.video_codec}/{self.probe.audio_codec}"
            )
        else:
            tech = "probe-failed"
        extra = ""
        if self.vision_verdict:
            extra = f" | vision={self.vision_verdict.get('pass')} ({self.vision_verdict.get('reason', '')})"
        if self.issues:
            extra += f" | issues={'; '.join(self.issues)}"
        return f"{status} ({tech}){extra}"


def _parse_fps(rate_str: str) -> float:
    if not rate_str or rate_str == "0/0":
        return 0.0
    if "/" in rate_str:
        num, den = rate_str.split("/", 1)
        d = float(den)
        return float(num) / d if d else 0.0
    return float(rate_str)


def probe_video(mp4_path: Path) -> tuple[ProbeInfo, list[str]]:
    """Run ffprobe and validate duration (15-40s), 1080x1920, 30fps, H.264 + AAC."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_format",
        "-show_streams",
        "-of",
        "json",
        str(mp4_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(res.stdout)
    streams = data.get("streams") or []
    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    astream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration = float((data.get("format") or {}).get("duration") or 0.0)
    width = int(vstream.get("width", 0)) if vstream else 0
    height = int(vstream.get("height", 0)) if vstream else 0
    fps = _parse_fps(
        (vstream.get("avg_frame_rate") or vstream.get("r_frame_rate") or "0/1") if vstream else "0/1"
    )
    vcodec = str(vstream.get("codec_name", "")).lower() if vstream else ""
    acodec = str(astream.get("codec_name", "")).lower() if astream else ""

    info = ProbeInfo(
        duration=duration,
        width=width,
        height=height,
        fps=fps,
        video_codec=vcodec,
        audio_codec=acodec,
    )
    issues: list[str] = []
    if not (15.0 <= duration <= 40.0):
        issues.append(f"Duration {duration:.2f}s outside required 15-40s.")
    if (width, height) != (1080, 1920):
        issues.append(f"Resolution {width}x{height} != 1080x1920.")
    if not (29.5 <= fps <= 30.5):
        issues.append(f"FPS {fps:.2f} != 30.")
    if vcodec != "h264":
        issues.append(f"Video codec {vcodec!r} != 'h264'.")
    if acodec != "aac":
        issues.append(f"Audio codec {acodec!r} != 'aac'.")
    return info, issues


def extract_frame(video_path: Path, timestamp_sec: float, out_png: Path) -> Path:
    out_png.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-loglevel",
        "error",
        "-ss",
        f"{max(0.0, timestamp_sec):.2f}",
        "-i",
        str(video_path),
        "-frames:v",
        "1",
        str(out_png),
    ]
    subprocess.run(cmd, check=True)
    return out_png


def build_contact_sheet(
    *,
    video_path: Path,
    thumb_path: Path,
    duration: float,
    out_sheet_path: Path,
    work_dir: Path,
) -> tuple[Path, list[Path]]:
    """Extract thumbnail + 3 video frames (0.05s, ~5s, ~13s) into a contact sheet PNG."""
    timestamps = [
        ("cover 0.05s", 0.05),
        ("card ~5.0s", min(5.0, max(1.5, duration * 0.25))),
        ("mid ~13.0s", min(13.0, max(4.0, duration * 0.58))),
        ("end", max(1.0, duration - 1.8)),
    ]
    extracted: list[tuple[str, Path]] = [("thumbnail", thumb_path)]
    frame_paths: list[Path] = []
    frames_dir = work_dir / f"{video_path.stem}_frames"
    for idx, (label, ts) in enumerate(timestamps):
        fp = frames_dir / f"frame_{idx}.png"
        extract_frame(video_path, ts, fp)
        extracted.append((f"{label} ({ts:.2f}s)", fp))
        frame_paths.append(fp)

    panel_w, panel_h = 360, 640
    pad, label_h = 20, 36
    sheet_w = pad + len(extracted) * (panel_w + pad)
    sheet_h = pad * 2 + label_h + panel_h
    sheet = Image.new("RGB", (sheet_w, sheet_h), (24, 20, 37))
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default()

    for idx, (label, path) in enumerate(extracted):
        im = Image.open(path).convert("RGB").resize((panel_w, panel_h), Image.LANCZOS)
        x = pad + idx * (panel_w + pad)
        y = pad + label_h
        sheet.paste(im, (x, y))
        draw.text((x + 6, pad + 8), label, fill=(255, 255, 255), font=font)

    out_sheet_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_sheet_path, quality=92)
    return out_sheet_path, frame_paths


def programmatic_visual_check(
    *,
    thumb_path: Path,
    frame_paths: list[Path],
    plan: ReelPlan | None = None,
) -> list[str]:
    """Deterministic visual sanity checks on thumbnail & extracted frames."""
    issues: list[str] = []
    thumb = Image.open(thumb_path).convert("RGB")
    arr = np.asarray(thumb)

    # 1. Check thumbnail resolution
    if thumb.size != (1080, 1920):
        issues.append(f"Thumbnail size {thumb.size} != (1080, 1920).")

    # 2. Check face card presence (lower-middle photo box y=950..1620, x=240..840)
    face_crop = arr[950:1620, 240:840]
    face_std = float(face_crop.std())
    if face_std < 18.0:
        issues.append(f"Thumbnail face region looks flat/missing (std={face_std:.1f}).")

    # 3. Check yellow highlight bar in title card region (y=420..1020) when highlight is set
    if plan and plan.thumbnail_highlight:
        title_crop = arr[420:1020, 80:1000]
        # YEL = (255, 201, 60) -> high R, high G, low B
        yel_mask = (
            (title_crop[:, :, 0] > 235)
            & (title_crop[:, :, 1] > 180)
            & (title_crop[:, :, 1] < 225)
            & (title_crop[:, :, 2] < 95)
        )
        yel_pixels = int(yel_mask.sum())
        if yel_pixels < 1500:
            issues.append(
                f"Expected yellow highlight for {plan.thumbnail_highlight!r} not clearly visible "
                f"in thumbnail (yellow_px={yel_pixels})."
            )

    # 4. Check cover frame (0.05s) actually matches thumbnail (proves cover bake worked)
    if frame_paths:
        cover_arr = np.asarray(Image.open(frame_paths[0]).convert("RGB").resize((270, 480)))
        thumb_small = np.asarray(thumb.resize((270, 480)))
        mae = float(np.abs(cover_arr.astype(float) - thumb_small.astype(float)).mean())
        if mae > 25.0:
            issues.append(f"First frame (0.05s) does not match thumbnail cover (MAE={mae:.1f}).")

    # 5. Check no extracted frame is blank/uniform
    for fp in frame_paths:
        farr = np.asarray(Image.open(fp).convert("RGB"))
        if float(farr.std()) < 10.0:
            issues.append(f"Extracted frame {fp.name} looks blank/uniform.")

    # 6. Check scene text lengths won't clip pill/card widths
    if plan:
        for idx, sc in enumerate(plan.scenes):
            stype, args = sc["type"], sc["args"]
            if stype == "phrase":
                en = str(args[0])
                pt = str(args[1])
                if len(en) > 34:
                    issues.append(f"Scene {idx} phrase EN too long ({len(en)} chars): {en!r}")
                if len(pt) > 25:
                    issues.append(f"Scene {idx} phrase PT cue too long ({len(pt)} chars): {pt!r}")
            elif stype == "reveal":
                word, wrong, right, ex = [str(a) for a in args]
                if len(word) > 15:
                    issues.append(f"Scene {idx} reveal word too wide for 140px font: {word!r}")
                if len(wrong) > 22 or len(right) > 20:
                    issues.append(f"Scene {idx} reveal pill text may overflow: {wrong!r} / {right!r}")
                if len(ex) > 42:
                    issues.append(f"Scene {idx} reveal example too long: {ex!r}")
            elif stype == "quiz":
                ans, rest = str(args[1]), str(args[2])
                if len(f"{ans} {rest}") > 32:
                    issues.append(f"Scene {idx} quiz sentence too long: '{ans} {rest}'")
            elif stype == "end":
                if len(str(args[1])) > 28:
                    issues.append(f"Scene {idx} end pill sub too long: {args[1]!r}")

    return issues


def _extract_json(raw: str) -> dict[str, Any]:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    s, e = text.find("{"), text.rfind("}")
    return json.loads(text[s : e + 1])


def llm_vision_check(contact_sheet_path: Path, plan: ReelPlan | None = None) -> dict[str, Any] | None:
    """Optional LLM vision QA check on the contact sheet PNG. Returns verdict dict or None."""
    if os.environ.get("QA_SKIP_VISION", "").lower() in ("1", "true", "yes"):
        return None

    provider = os.environ.get("LLM_PROVIDER", "").strip().lower()
    if not provider:
        if os.environ.get("GEMINI_API_KEY"):
            provider = "gemini"
        elif os.environ.get("ANTHROPIC_API_KEY"):
            provider = "anthropic"
        elif os.environ.get("OPENAI_API_KEY"):
            provider = "openai"
        else:
            return None

    img_b64 = base64.b64encode(contact_sheet_path.read_bytes()).decode("ascii")
    prompt = (
        "Inspect this 5-panel contact sheet for a 9:16 @speakwithchuck English lesson Reel "
        "(panel 1 = thumbnail, panel 2 = 0.05s cover frame, panels 3-5 = lesson frames). "
        "Verify: (1) No text is clipped or overflowing cards/edges, (2) Yellow highlight renders "
        "cleanly on the thumbnail title, (3) Chuck's face photo is clearly present on the thumbnail, "
        "(4) No missing-glyph boxes/tofu. "
        "Respond ONLY with JSON: {\"pass\": true/false, \"reason\": \"short explanation\", \"issues\": []}."
    )
    if plan:
        prompt += f" Expected thumbnail title: {plan.thumbnail_title!r}, highlight: {plan.thumbnail_highlight!r}."

    if provider == "gemini":
        api_key = os.environ["GEMINI_API_KEY"]
        model = os.environ.get("QA_VISION_MODEL", "gemini-2.5-flash")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

        def _do() -> dict[str, Any]:
            resp = requests.post(
                url,
                params={"key": api_key},
                json={
                    "contents": [
                        {
                            "parts": [
                                {"text": prompt},
                                {"inlineData": {"mimeType": "image/png", "data": img_b64}},
                            ]
                        }
                    ],
                    "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
                },
                timeout=45,
            )
            resp.raise_for_status()
            txt = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
            return _extract_json(txt)

        return retry_twice(_do, label="qa.vision.gemini")

    if provider == "anthropic":
        api_key = os.environ["ANTHROPIC_API_KEY"]
        model = os.environ.get("QA_VISION_MODEL", "claude-sonnet-4-20250514")

        def _do() -> dict[str, Any]:
            resp = requests.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": model,
                    "max_tokens": 500,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "image",
                                    "source": {"type": "base64", "media_type": "image/png", "data": img_b64},
                                },
                                {"type": "text", "text": prompt},
                            ],
                        }
                    ],
                },
                timeout=45,
            )
            resp.raise_for_status()
            txt = "".join(
                b.get("text", "") for b in resp.json().get("content", []) if b.get("type") == "text"
            )
            return _extract_json(txt)

        return retry_twice(_do, label="qa.vision.anthropic")

    if provider == "openai":
        api_key = os.environ["OPENAI_API_KEY"]
        model = os.environ.get("QA_VISION_MODEL", "gpt-4o-mini")

        def _do() -> dict[str, Any]:
            resp = requests.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={
                    "model": model,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": prompt},
                                {
                                    "type": "image_url",
                                    "image_url": {"url": f"data:image/png;base64,{img_b64}"},
                                },
                            ],
                        }
                    ],
                },
                timeout=45,
            )
            resp.raise_for_status()
            txt = resp.json()["choices"][0]["message"]["content"]
            return _extract_json(txt)

        return retry_twice(_do, label="qa.vision.openai")

    return None


def auto_repair_plan(plan: ReelPlan, issues: list[str]) -> ReelPlan:
    """Apply deterministic text-tightening fixes when QA reports clipping/highlight/length issues."""
    fixed = copy.deepcopy(plan)
    # Strip stray quotes from thumbnail title so title_sprite highlights words cleanly
    fixed.thumbnail_title = fixed.thumbnail_title.replace('"', "").strip()
    if fixed.thumbnail_highlight:
        fixed.thumbnail_highlight = fixed.thumbnail_highlight.replace('"', "").strip()
    words = fixed.thumbnail_title.split()
    if len(words) > 6:
        fixed.thumbnail_title = " ".join(words[:6])

    for sc in fixed.scenes:
        stype, args = sc["type"], sc["args"]
        if stype == "phrase":
            if len(str(args[1])) > 24:
                args[1] = str(args[1])[:24].rsplit(" ", 1)[0]
            if len(str(args[0])) > 32:
                args[0] = str(args[0])[:32].rsplit(" ", 1)[0]
        elif stype == "end" and len(str(args[1])) > 26:
            args[1] = "Salva pra treinar"
        elif stype == "reveal":
            if len(str(args[3])) > 38:
                args[3] = str(args[3])[:38].rsplit(" ", 1)[0]

    # Ensure total spec duration stays in 15-30s
    total = sum(float(s["dur"]) for s in fixed.scenes)
    if total > 29.5:
        scale = 28.0 / total
        for s in fixed.scenes:
            s["dur"] = round(max(2.2, float(s["dur"]) * scale), 1)
    elif total < 15.5:
        scale = 17.0 / max(total, 1.0)
        for s in fixed.scenes:
            s["dur"] = round(float(s["dur"]) * scale, 1)

    validate_reel_plan(fixed)
    logger.info("Auto-repaired plan %s for issues: %s", fixed.reel_name, issues)
    return fixed


def run_qa(
    *,
    video_path: Path,
    thumb_path: Path,
    work_dir: Path,
    plan: ReelPlan | None = None,
    run_vision: bool = True,
) -> QAResult:
    """Run the full QA gate on a rendered `_cover.mp4` and its thumbnail PNG."""
    probe_info, issues = probe_video(video_path)
    sheet_path = work_dir / f"{video_path.stem}_contact_sheet.png"
    sheet_path, frame_paths = build_contact_sheet(
        video_path=video_path,
        thumb_path=thumb_path,
        duration=probe_info.duration,
        out_sheet_path=sheet_path,
        work_dir=work_dir,
    )
    issues.extend(
        programmatic_visual_check(thumb_path=thumb_path, frame_paths=frame_paths, plan=plan)
    )

    vision_verdict: dict[str, Any] | None = None
    if run_vision:
        vision_verdict = llm_vision_check(sheet_path, plan=plan)
        if vision_verdict is not None and not vision_verdict.get("pass", False):
            reason = vision_verdict.get("reason", "Vision check failed")
            issues.append(f"LLM vision QA failed: {reason}")

    return QAResult(
        passed=len(issues) == 0,
        probe=probe_info,
        contact_sheet_path=sheet_path,
        issues=issues,
        vision_verdict=vision_verdict,
    )
