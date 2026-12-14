"""Gemini Omni 1.2 Flash avatar intro generator, studio audio denoiser, and Reel assembler.

Provides:
- `generate_avatar_intro`: generates a 9:16 1080p talking-head intro via Gemini Omni 1.2 Flash
  using `kit/assets/avatar_full.png` as the starting frame, prompted for natural steady eye contact.
- `clean_avatar_audio`: adaptive STFT Wiener spectral denoise + surgical 60 Hz harmonic notches +
  smooth vocal gate + -16 LUFS broadcast loudness normalization (removes hum/buzz cleanly).
- `build_eye_contact_sheet`: extracts 6 evenly spaced frames across the avatar clip for visual review.
- `assemble_avatar_reel`: cleans avatar audio, stitches `[avatar] + [motion_graphics_body]`,
  bakes the 4-frame cover thumbnail, and runs full QA.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .config import KIT_DIR, env_str
from .qa import extract_frame, probe_video
from .render import bake_cover

logger = logging.getLogger(__name__)

DEFAULT_AVATAR_FRAME = KIT_DIR / "assets" / "avatar_full.png"
DEFAULT_OMNI_MODEL = "gemini-omni-1.2-flash"


def render_hook_overlay_png(
    hook_text: str,
    out_png: Path,
    *,
    highlight: str | None = None,
) -> Path:
    """Render a transparent 1080x1920 RGBA hook-caption sticker overlay for muted scrollers.

    Placed in the lower-third safe zone (y ~ 1390-1540): completely below Chuck's face
    and well above Instagram/TikTok's bottom UI caption rail (y > 1650).
    """
    import sys

    kit_str = str(KIT_DIR)
    if kit_str not in sys.path:
        sys.path.insert(0, kit_str)
    from render2 import H, INK, W, WHITE, YEL, card_sprite, pill_sprite, put
    from thumb import title_sprite

    canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    clean_text = hook_text.strip()
    spr = None
    for size in (72, 64, 56, 48):
        spr = title_sprite(clean_text, size, highlight, maxw=780, weight="Black")
        if spr.height <= 230 and spr.width <= 840:
            break
    assert spr is not None
    cw = max(spr.width + 56, 580)
    ch = spr.height + 44
    card = card_sprite(cw, ch, WHITE, INK, r=36, bw=7, sh=14)
    cy = 1440
    put(canvas, card, W / 2, cy, 1.0, -1.5)
    put(canvas, spr, W / 2 - 4, cy - 4, 1.0, -1.5)
    put(canvas, pill_sprite("@speakwithchuck", 32, YEL, INK, "Bold"), W / 2, cy - ch / 2 - 8, 1.0, 2.0)

    out_png.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_png)
    return out_png


@dataclass(frozen=True)
class AudioCleanStats:
    raw_speech_db: float
    raw_pause_db: float
    raw_snr_db: float
    clean_speech_db: float
    clean_pause_db: float
    clean_snr_db: float


@dataclass(frozen=True)
class AvatarAssemblyResult:
    avatar_raw_mp4: Path
    avatar_clean_mp4: Path
    joined_mp4: Path
    cover_mp4: Path
    eye_contact_sheet_png: Path
    raw_wav: Path
    clean_wav: Path
    audio_stats: AudioCleanStats


def _measure_snr(wav_path: Path) -> tuple[float, float, float]:
    """Estimate active-speech RMS, quiet-floor RMS, and SNR (dB) using 100ms frames."""
    with wave.open(str(wav_path), "rb") as w:
        sr = w.getframerate()
        x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float64) / 32768.0
    win = max(1, int(0.1 * sr))
    n_win = max(1, len(x) // win)
    rms_list = [
        float(np.sqrt(np.mean(x[i * win : (i + 1) * win] ** 2)))
        for i in range(n_win)
    ]
    rms_arr = np.array(rms_list)
    speech_rms = float(np.percentile(rms_arr, 80))
    noise_rms = float(np.percentile(rms_arr, 15))
    s_db = 20.0 * np.log10(speech_rms + 1e-12)
    n_db = 20.0 * np.log10(noise_rms + 1e-12)
    return round(s_db, 1), round(n_db, 1), round(s_db - n_db, 1)


def clean_avatar_audio(raw_wav: Path, out_wav: Path, work_dir: Path) -> AudioCleanStats:
    """Remove 60Hz hum/harmonics and broadband room buzz while preserving natural vocal tone."""
    with wave.open(str(raw_wav), "rb") as w:
        sr = w.getframerate()
        x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float64) / 32768.0

    # 1. Adaptive STFT Wiener spectral subtraction trained on quietest 18% of frames
    n_fft = 2048
    hop = 512
    win = np.hanning(n_fft)
    pad = n_fft
    xp = np.pad(x, (pad, pad))
    n_frames = 1 + (len(xp) - n_fft) // hop
    frames = np.stack([xp[i * hop : i * hop + n_fft] * win for i in range(n_frames)])
    spec = np.fft.rfft(frames, axis=1)
    mag = np.abs(spec)
    phase = np.angle(spec)
    power = mag**2

    frame_energy = np.mean(power, axis=1)
    # Ignore first/last 3 padded frames when estimating noise floor
    inner = np.arange(3, max(4, n_frames - 3))
    thresh = np.percentile(frame_energy[inner], 20)
    noise_idx = inner[frame_energy[inner] <= thresh]
    if len(noise_idx) < 3:
        noise_idx = inner[np.argsort(frame_energy[inner])[: max(3, len(inner) // 5)]]

    noise_psd = np.percentile(power[noise_idx], 75, axis=0)

    power_smooth = np.copy(power)
    if n_frames > 2:
        power_smooth[1:-1] = 0.25 * power[:-2] + 0.5 * power[1:-1] + 0.25 * power[2:]

    alpha = 2.2
    beta = 0.015
    gain = np.maximum(beta, 1.0 - alpha * (noise_psd[None, :] / (power_smooth + 1e-18)))
    gain_s = np.copy(gain)
    gain_s[:, 1:-1] = 0.2 * gain[:, :-2] + 0.6 * gain[:, 1:-1] + 0.2 * gain[:, 2:]

    clean_frames = np.fft.irfft((mag * gain_s) * np.exp(1j * phase), n=n_fft, axis=1) * win
    out = np.zeros(len(xp))
    norm = np.zeros(len(xp))
    for i in range(n_frames):
        out[i * hop : i * hop + n_fft] += clean_frames[i]
        norm[i * hop : i * hop + n_fft] += win**2
    out = np.clip(out / np.maximum(norm, 1e-8), -0.99, 0.99)[pad : pad + len(x)]

    wiener_wav = work_dir / f"{raw_wav.stem}_wiener.wav"
    wiener_wav.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(wiener_wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((out * 32767).astype(np.int16).tobytes())

    # 2. Surgical highpass + 60Hz harmonic notches + gentle presence + smooth gate + -16 LUFS
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    af = (
        "highpass=f=85:poles=2,"
        "equalizer=f=120:t=q:w=14:g=-18,"
        "equalizer=f=180:t=q:w=16:g=-12,"
        "equalizer=f=240:t=q:w=16:g=-10,"
        "equalizer=f=360:t=q:w=14:g=-18,"
        "equalizer=f=3200:t=q:w=1.2:g=1.5,"
        "agate=threshold=0.008:ratio=6:attack=12:release=180:range=0.002:knee=4,"
        "loudnorm=I=-16:TP=-1.5:LRA=9"
    )
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(wiener_wav),
            "-af",
            af,
            "-acodec",
            "pcm_s16le",
            "-ar",
            "44100",
            "-ac",
            "1",
            str(out_wav),
        ],
        check=True,
    )

    rs, rn, rsnr = _measure_snr(raw_wav)
    cs, cn, csnr = _measure_snr(out_wav)
    return AudioCleanStats(
        raw_speech_db=rs,
        raw_pause_db=rn,
        raw_snr_db=rsnr,
        clean_speech_db=cs,
        clean_pause_db=cn,
        clean_snr_db=csnr,
    )


def build_avatar_prompt(spoken_lines: str, *, language_note: str = "American English") -> str:
    """Build a single-shot Gemini Omni 1.2 Flash prompt tuned for natural eye contact & clean audio."""
    return (
        "In a single continuous unbroken shot with no scene cuts. "
        "Use this image as the starting frame. "
        "Direct-to-camera talking-head video of the exact same man in the reference photo "
        "(same black hoodie, thin round glasses, curly dark hair, full beard, terracotta wall "
        "with potted plants and wooden bookshelf, steady tripod eye-level camera, warm natural studio lighting). "
        "He maintains completely natural, relaxed, steady eye contact directly with the camera lens "
        "throughout the entire clip, with natural blinking and subtle authentic head movement "
        "(never looking off-camera, no wandering eyes, no glassy stare). "
        f"He smiles warmly with natural light hand gestures and speaks clearly in a friendly, energetic "
        f"{language_note} male voice: \"{spoken_lines}\" "
        "He finishes with a relaxed closed-mouth smile looking naturally into the lens. "
        "No on-screen text, no captions, no background music, crisp studio microphone voice audio "
        "with clean silent room tone and zero electrical hum or buzzing."
    )


def generate_avatar_intro(
    *,
    spoken_lines: str,
    out_mp4: Path,
    first_frame: Path = DEFAULT_AVATAR_FRAME,
    duration: int = 6,
    resolution: str = "1080p",
    model: str = DEFAULT_OMNI_MODEL,
    language_note: str = "American English",
    timeout: int = 600,
) -> Path:
    """Generate a 9:16 talking-head avatar intro via Gemini Omni 1.2 Flash (google-genai SDK)."""
    api_key = env_str("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is required to generate an avatar clip via Gemini Omni.")
    if not first_frame.is_file():
        raise FileNotFoundError(f"Reference avatar frame not found: {first_frame}")

    from google import genai
    from google.genai import types

    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(api_version="v1beta", timeout=timeout * 1000),
    )

    logger.info("Uploading reference frame %s to Gemini Files API...", first_frame.name)
    uploaded = client.files.upload(file=str(first_frame))
    file_name = uploaded.name
    for _ in range(60):
        meta = client.files.get(name=file_name)
        state = getattr(meta, "state", None)
        state_str = getattr(state, "name", str(state or "")).upper()
        if "ACTIVE" in state_str:
            uploaded = meta
            break
        if "FAILED" in state_str:
            raise RuntimeError(f"Gemini file upload failed for {first_frame}: {meta}")
        time.sleep(2)

    raw_uri = str(getattr(uploaded, "uri", ""))
    match = re.search(r"files/([a-zA-Z0-9]+)", raw_uri)
    img_uri = f"https://generativelanguage.googleapis.com/files/{match.group(1)}" if match else raw_uri
    img_mime = getattr(uploaded, "mime_type", None) or "image/png"

    prompt = build_avatar_prompt(spoken_lines, language_note=language_note)
    logger.info("Calling %s (duration=%ds, resolution=%s, 9:16, background=True)...", model, duration, resolution)
    interaction = client.interactions.create(
        model=model,
        input=[
            {"type": "image", "uri": img_uri, "mime_type": img_mime},
            {"type": "text", "text": prompt},
        ],
        response_format={
            "type": "video",
            "delivery": "uri",
            "aspect_ratio": "9:16",
            "resolution": resolution,
            "duration": f"{int(duration)}s",
        },
        background=True,
    )

    interaction_id = getattr(interaction, "id", None)
    status = str(getattr(interaction, "status", "") or "").lower()
    logger.info("Gemini Omni interaction started: id=%s status=%s", interaction_id, status)

    deadline = time.monotonic() + timeout
    while status in ("", "queued", "in_progress", "running", "pending"):
        if time.monotonic() > deadline:
            raise TimeoutError(
                f"Gemini Omni interaction {interaction_id} timed out after {timeout}s (last status={status})."
            )
        time.sleep(10)
        interaction = client.interactions.get(id=interaction_id)
        status = str(getattr(interaction, "status", "") or "").lower()
        logger.info("Gemini Omni polling id=%s status=%s", interaction_id, status)

    if status not in ("completed", "succeeded", "done"):
        raise RuntimeError(f"Gemini Omni interaction {interaction_id} ended with status={status}: {interaction}")

    output_video = getattr(interaction, "output_video", None)
    if not output_video or not getattr(output_video, "uri", None):
        raise RuntimeError(f"Gemini Omni returned no output_video (interaction_id={interaction_id}).")

    video_bytes = client.files.download(file=output_video.uri)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    out_mp4.write_bytes(video_bytes)
    logger.info("Saved Gemini Omni avatar intro to %s (%d bytes)", out_mp4, len(video_bytes))
    return out_mp4


def build_eye_contact_sheet(avatar_mp4: Path, out_sheet_png: Path, work_dir: Path) -> Path:
    """Extract 6 evenly spaced frames across the avatar clip to inspect eye contact & framing."""
    probe, _ = probe_video(avatar_mp4)
    dur = max(1.0, probe.duration)
    timestamps = [round(dur * frac, 2) for frac in (0.08, 0.25, 0.42, 0.58, 0.75, 0.92)]
    frames_dir = work_dir / "eye_contact_frames"
    panels: list[tuple[str, Path]] = []
    for idx, ts in enumerate(timestamps):
        fp = frames_dir / f"eye_{idx}.png"
        extract_frame(avatar_mp4, ts, fp)
        panels.append((f"{ts:.2f}s", fp))

    pw, ph = 320, 568
    pad, lh = 16, 32
    sheet = Image.new("RGB", (pad + len(panels) * (pw + pad), pad * 2 + lh + ph), (24, 20, 37))
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default()
    for idx, (lbl, fp) in enumerate(panels):
        im = Image.open(fp).convert("RGB").resize((pw, ph), Image.LANCZOS)
        x = pad + idx * (pw + pad)
        sheet.paste(im, (x, pad + lh))
        draw.text((x + 6, pad + 8), lbl, fill=(255, 255, 255), font=font)

    out_sheet_png.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_sheet_png, quality=92)
    return out_sheet_png


def assemble_avatar_reel(
    *,
    avatar_mp4: Path,
    body_mp4: Path,
    thumb_png: Path,
    out_cover_mp4: Path,
    work_dir: Path,
    hook_caption: str | None = None,
    hook_highlight: str | None = None,
    max_total_seconds: float = 39.8,
) -> AvatarAssemblyResult:
    """Clean avatar intro audio, optionally burn bold hook caption, stitch onto body, bake cover."""
    work_dir.mkdir(parents=True, exist_ok=True)
    raw_wav = work_dir / "avatar_raw.wav"
    clean_wav = work_dir / "avatar_clean.wav"
    avatar_clean_mp4 = work_dir / "avatar_intro_clean.mp4"
    joined_mp4 = work_dir / "reel_joined.mp4"
    eye_sheet = work_dir / "eye_contact_sheet.png"

    # Extract raw mono 44.1k WAV
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(avatar_mp4),
            "-vn",
            "-acodec",
            "pcm_s16le",
            "-ar",
            "44100",
            "-ac",
            "1",
            str(raw_wav),
        ],
        check=True,
    )

    audio_stats = clean_avatar_audio(raw_wav, clean_wav, work_dir)
    logger.info(
        "Avatar audio cleaned: SNR %.1f dB -> %.1f dB (pause %.1f -> %.1f dBFS)",
        audio_stats.raw_snr_db,
        audio_stats.clean_snr_db,
        audio_stats.raw_pause_db,
        audio_stats.clean_pause_db,
    )

    avatar_probe, _ = probe_video(avatar_mp4)
    body_probe, _ = probe_video(body_mp4)
    # Trim intro tail gently if needed so cover (0.13s) + intro + body stays under 40s QA limit
    allowed_intro = max(3.0, min(avatar_probe.duration, max_total_seconds - body_probe.duration - 0.14))
    fade_out_start = max(0.2, allowed_intro - 0.08)

    if hook_caption and hook_caption.strip():
        overlay_png = render_hook_overlay_png(
            hook_caption,
            work_dir / "avatar_hook_overlay.png",
            highlight=hook_highlight,
        )
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-loglevel",
                "error",
                "-i",
                str(avatar_mp4),
                "-i",
                str(clean_wav),
                "-i",
                str(overlay_png),
                "-filter_complex",
                "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,fps=30,setsar=1[bg];"
                "[bg][2:v]overlay=0:0:shortest=0,format=yuv420p[v]",
                "-map",
                "[v]",
                "-map",
                "1:a:0",
                "-af",
                f"afade=t=in:st=0:d=0.04,afade=t=out:st={fade_out_start:.2f}:d=0.08,aresample=44100",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "18",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                "44100",
                "-ac",
                "1",
                "-t",
                f"{allowed_intro:.3f}",
                str(avatar_clean_mp4),
            ],
            check=True,
        )
    else:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-loglevel",
                "error",
                "-i",
                str(avatar_mp4),
                "-i",
                str(clean_wav),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-vf",
                "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,fps=30,format=yuv420p,setsar=1",
                "-af",
                f"afade=t=in:st=0:d=0.04,afade=t=out:st={fade_out_start:.2f}:d=0.08,aresample=44100",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "18",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                "44100",
                "-ac",
                "1",
                "-t",
                f"{allowed_intro:.3f}",
                str(avatar_clean_mp4),
            ],
            check=True,
        )

    build_eye_contact_sheet(avatar_clean_mp4, eye_sheet, work_dir)

    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(avatar_clean_mp4),
            "-i",
            str(body_mp4),
            "-filter_complex",
            "[0:v]fps=30,format=yuv420p,setsar=1[v0];"
            "[1:v]fps=30,format=yuv420p,setsar=1[v1];"
            "[0:a]aresample=44100,aformat=channel_layouts=mono[a0];"
            "[1:a]aresample=44100,aformat=channel_layouts=mono[a1];"
            "[v0][a0][v1][a1]concat=n=2:v=1:a=1[v][a]",
            "-map",
            "[v]",
            "-map",
            "[a]",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "19",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "44100",
            "-ac",
            "1",
            "-movflags",
            "+faststart",
            str(joined_mp4),
        ],
        check=True,
    )

    bake_cover(
        thumb_png=thumb_png,
        raw_mp4=joined_mp4,
        cover_mp4=out_cover_mp4,
        out_dir=out_cover_mp4.parent,
    )

    return AvatarAssemblyResult(
        avatar_raw_mp4=avatar_mp4,
        avatar_clean_mp4=avatar_clean_mp4,
        joined_mp4=joined_mp4,
        cover_mp4=out_cover_mp4,
        eye_contact_sheet_png=eye_sheet,
        raw_wav=raw_wav,
        clean_wav=clean_wav,
        audio_stats=audio_stats,
    )
