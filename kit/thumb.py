"""@speakwithchuck thumbnails (cover frames) — same sticker style as render2.

  python3 thumb.py make  "<title>" "<highlight|->" <face.png|intro.mp4> <out.png> [color 0-5]
  python3 thumb.py cover <thumb.png> <video.mp4> <out.mp4>
      -> prepends the thumbnail as the first 0.13 s (4 frames) so Instagram/TikTok
         pick it as the cover; audio is shifted with silence so voice timing stays intact.

Layout keeps all key content inside the 3:4 grid crop (y 240-1680) and clear of
the TikTok/IG UI (right rail, bottom caption).
"""
import sys, subprocess, math, os, tempfile
from PIL import Image, ImageDraw, ImageFilter
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from render2 import (W, H, INK, WHITE, YEL, PALETTE, F, card_sprite,
                     pill_sprite, put, background, mix, wrap)


def title_sprite(text, size, hl=None, maxw=860, weight="Black"):
    """Like render2.text_sprite but highlights every word of `hl`, even across line breaks."""
    font = F(weight, size); lines = wrap(text, font, maxw)
    hw = set(w.lower().strip(".,!?") for w in (hl or "").split())
    d0 = ImageDraw.Draw(Image.new("L", (1, 1)))
    lh = int(size * 1.16); wmax = max(d0.textlength(l, font=font) for l in lines); pad = 26
    im = Image.new("RGBA", (int(wmax) + pad * 2, lh * len(lines) + pad * 2), (0, 0, 0, 0)); d = ImageDraw.Draw(im)
    sp = d0.textlength(" ", font=font)
    for i, ln in enumerate(lines):
        x = pad + (wmax - d.textlength(ln, font=font)) / 2; y = pad + i * lh
        words = ln.split(); xs = []; cx = x
        for w in words: xs.append(cx); cx += d.textlength(w, font=font) + sp
        j = 0
        while j < len(words):   # merge consecutive highlighted words into one bar
            if words[j].lower().strip(".,!?") in hw:
                k = j
                while k + 1 < len(words) and words[k + 1].lower().strip(".,!?") in hw: k += 1
                x1 = xs[k] + d.textlength(words[k], font=font)
                d.rounded_rectangle([xs[j] - 12, y + size * 0.16, x1 + 12, y + size * 1.1], 16, fill=YEL + (255,))
                j = k + 1
            else: j += 1
        d.text((x, y), ln, font=font, fill=INK + (255,))
    return im

DEFAULT_FACE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "face.png")


def face_from(src):
    """Return an RGB face image. Accepts a still or a video (grabs a frame ~0.8 s before
    the end, after the line is spoken, where the avatar holds a relaxed closed-mouth smile)."""
    if src.lower().endswith((".mp4", ".mov", ".m4v")):
        tmp = tempfile.mktemp(suffix=".png")
        d = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", src],
                                 capture_output=True, text=True).stdout or 10)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{max(0, d - 0.8):.2f}", "-i", src,
                        "-frames:v", "1", tmp], check=True)
        im = Image.open(tmp).convert("RGB"); os.remove(tmp)
    else:
        im = Image.open(src).convert("RGB")
        if im.size[1] / im.size[0] < 1.4:   # already a head-and-shoulders crop
            return im
    # crop to head-and-shoulders (upper ~62% of a portrait frame), 6:7 aspect
    w, h = im.size
    ch = int(h * 0.60); cw = min(w, int(ch * 6 / 7))
    x0 = (w - cw) // 2; y0 = int(h * 0.04)
    return im.crop((x0, y0, x0 + cw, y0 + ch))


def photo_card(face, w=600, h=700, r=48, bw=9, sh=18):
    face = face.resize((w, h), Image.LANCZOS)
    mask = Image.new("L", (w, h), 0); ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1], r, fill=255)
    im = Image.new("RGBA", (w + sh + 4, h + sh + 4), (0, 0, 0, 0)); d = ImageDraw.Draw(im)
    d.rounded_rectangle([sh, sh, w + sh, h + sh], r, fill=INK + (255,))
    im.paste(face, (0, 0), mask)
    d.rounded_rectangle([0, 0, w, h], r, outline=INK + (255,), width=bw)
    return im


def make(title, hl, face_src, out, ci=0):
    col = PALETTE[ci % len(PALETTE)]
    fr = background(col, 0.0, ci + 7)
    # brand pill
    put(fr, pill_sprite("@speakwithchuck", 40, WHITE, INK, "SemiBold"), W / 2, 330)
    # title on a white sticker card, auto-shrinks to fit 3 lines
    for size in (128, 116, 104, 94, 86):
        spr = title_sprite(title, size, hl)
        if spr.height <= 520: break
    cw, chh = max(spr.width + 70, 820), spr.height + 70
    card = card_sprite(cw, chh, WHITE, INK, 54, 8, 18)
    ty = 450 + chh / 2
    put(fr, card, W / 2, ty, 1.0, 2.0)
    put(fr, spr, W / 2 - 6, ty - 6, 1.0, 2.0)
    # face card
    face = face_from(face_src if face_src and face_src != "-" else DEFAULT_FACE)
    pc = photo_card(face)
    py = max(ty + chh / 2 + 40 + pc.height / 2, 1230)
    py = min(py, 1680 - pc.height / 2 + 40)
    put(fr, pc, W / 2 + 10, py, 1.0, -3.0)
    put(fr, pill_sprite("Professor Chuck", 46, YEL, INK), W / 2 + 150, py + pc.height / 2 - 30, 1.0, -5)
    fr.convert("RGB").save(out, quality=95)
    return out


def cover(thumb, video, out, frames=4):
    dur = frames / 30
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error",
                    "-loop", "1", "-t", f"{dur}", "-framerate", "30", "-i", thumb,
                    "-i", video,
                    "-filter_complex",
                    f"[0:v]scale={W}:{H},fps=30,format=yuv420p,setsar=1[v0];"
                    f"[1:v]fps=30,format=yuv420p,setsar=1[v1];"
                    f"[v0][v1]concat=n=2:v=1:a=0[v];"
                    f"[1:a]adelay={int(dur*1000)}:all=1[a]",
                    "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                    "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out], check=True)
    return out


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[0] == "make":
        make(a[1], None if a[2] == "-" else a[2], a[3], a[4], int(a[5]) if len(a) > 5 else 0)
    elif a[0] == "cover":
        cover(a[1], a[2], a[3])
    print("ok")
