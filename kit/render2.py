"""@speakwithchuck reels v2 — colorful, animated (9:16).
Usage: python3 render2.py spec.json   |   python3 render2.py <builtin names>
Scene types (spec JSON: {"name": [{"type":..., "args":[...], "dur":s}]}):
  hook(text, highlight_or_null)            ~2.6s
  phrase(english, pt_cue, sub_or_null)     ~3.4s
  reveal(word, wrong, right, example)      ~4.6s
  quiz(prompt, answer, rest_of_sentence)       ~4.8s
  rule([[BIG, small], [BIG, small]])       ~4.0s
  end(text, sub)                           ~3.0s
"""
import math, random, subprocess, sys, json, wave, os
from functools import lru_cache
import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageFilter

W, H, FPS = 1080, 1920, 30
# Pace: <1 slows everything (cards stay up longer, animations move slower). 0.85 = ~18% slower.
SPEED = float(os.environ.get("REEL_SPEED", "0.85"))
OUT = os.environ.get("REELS_OUT", os.path.join(os.getcwd(), "out"))
_DEFAULT_FONT_DIR = "/usr/share/fonts/opentype/inter/"
_LOCAL_FONT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fonts", "inter")
FD = os.environ.get(
    "INTER_FONT_DIR",
    _DEFAULT_FONT_DIR if os.path.isdir(_DEFAULT_FONT_DIR) else _LOCAL_FONT_DIR,
)
INK = (24, 20, 37); WHITE = (255, 255, 255)
YEL = (255, 201, 60); RED = (255, 77, 90); GREEN = (24, 196, 120)
PALETTE = [(108, 60, 225), (255, 107, 74), (18, 178, 160), (46, 124, 246), (240, 84, 160), (255, 170, 40)]

def F(w, s): return _font(w, s)
@lru_cache(None)
def _font(w, s): return ImageFont.truetype(os.path.join(FD, f"Inter-{w}.otf"), s)

def clamp(x): return max(0.0, min(1.0, x))
def e_out(x): x = clamp(x); return 1 - (1 - x) ** 3
def e_back(x, s=1.9): x = clamp(x); x -= 1; return x * x * ((s + 1) * x + s) + 1
def e_elastic(x):
    x = clamp(x)
    if x in (0, 1): return x
    return 2 ** (-10 * x) * math.sin((x * 10 - 0.75) * (2 * math.pi) / 3) + 1
def mix(a, b, k): return tuple(int(a[i] + (b[i] - a[i]) * k) for i in range(3))

# ---------------- sprites ----------------
def wrap(text, font, maxw):
    d = ImageDraw.Draw(Image.new("L", (1, 1)))
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if d.textlength(t, font=font) <= maxw or not cur: cur = t
        else: lines.append(cur); cur = w
    if cur: lines.append(cur)
    return lines

@lru_cache(None)
def text_sprite(text, weight, size, fill, maxw=900, hl=None, hlcol=YEL, align="c", stroke=0, scol=INK):
    font = F(weight, size); lines = wrap(text, font, maxw)
    d0 = ImageDraw.Draw(Image.new("L", (1, 1)))
    lh = int(size * 1.18); wmax = max(d0.textlength(l, font=font) for l in lines)
    pad = 24 + stroke
    im = Image.new("RGBA", (int(wmax) + pad * 2, lh * len(lines) + pad * 2), (0, 0, 0, 0)); d = ImageDraw.Draw(im)
    for i, ln in enumerate(lines):
        tw = d.textlength(ln, font=font); x = pad + ((wmax - tw) / 2 if align == "c" else 0); y = pad + i * lh
        if hl and hl in ln:
            pre = d.textlength(ln.split(hl)[0], font=font); hw = d.textlength(hl, font=font)
            d.rounded_rectangle([x + pre - 12, y + size * 0.18, x + pre + hw + 12, y + size * 1.12], 14, fill=hlcol + (255,))
        d.text((x, y), ln, font=font, fill=fill + (255,), stroke_width=stroke, stroke_fill=scol + (255,))
    return im

@lru_cache(None)
def card_sprite(w, h, fill=WHITE, border=INK, r=44, bw=7, sh=16):
    im = Image.new("RGBA", (w + sh + 4, h + sh + 4), (0, 0, 0, 0)); d = ImageDraw.Draw(im)
    d.rounded_rectangle([sh, sh, w + sh, h + sh], r, fill=INK + (255,))
    d.rounded_rectangle([0, 0, w, h], r, fill=fill + (255,), outline=border + (255,), width=bw)
    return im

@lru_cache(None)
def pill_sprite(text, size, bg, fg, weight="Bold", icon=None):
    font = F(weight, size); d0 = ImageDraw.Draw(Image.new("L", (1, 1)))
    tw = d0.textlength(text, font=font); ic = int(size * 1.15) if icon else 0
    w = int(tw + size * 1.3 + (ic + 18 if icon else 0)); h = int(size * 1.75); sh = 9
    im = Image.new("RGBA", (w + sh + 2, h + sh + 2), (0, 0, 0, 0)); d = ImageDraw.Draw(im)
    d.rounded_rectangle([sh, sh, w + sh, h + sh], h // 2, fill=INK + (255,))
    d.rounded_rectangle([0, 0, w, h], h // 2, fill=bg + (255,), outline=INK + (255,), width=5)
    x = size * 0.65
    if icon:
        cy = h / 2; cx = x + ic / 2; r = ic / 2
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=WHITE + (255,))
        col = GREEN if icon == "ok" else RED; k = r * 0.5
        if icon == "ok": d.line([(cx - k, cy), (cx - k * 0.2, cy + k * 0.75), (cx + k, cy - k * 0.7)], fill=col + (255,), width=max(5, int(size / 9)))
        else:
            d.line([(cx - k, cy - k), (cx + k, cy + k)], fill=col + (255,), width=max(5, int(size / 9)))
            d.line([(cx - k, cy + k), (cx + k, cy - k)], fill=col + (255,), width=max(5, int(size / 9)))
        x += ic + 18
    d.text((x, (h - size * 1.2) / 2), text, font=font, fill=fg + (255,))
    return im

@lru_cache(None)
def badge_sprite(n, bg):
    s = 120; im = Image.new("RGBA", (s + 10, s + 10), (0, 0, 0, 0)); d = ImageDraw.Draw(im)
    d.ellipse([8, 8, s + 8, s + 8], fill=INK + (255,)); d.ellipse([0, 0, s, s], fill=bg + (255,), outline=INK + (255,), width=6)
    f = F("Bold", 64); t = str(n); tw = d.textlength(t, font=f); d.text(((s - tw) / 2, s / 2 - 40), t, font=f, fill=INK + (255,))
    return im

def put(frame, spr, cx, cy, scale=1.0, rot=0.0, alpha=1.0):
    if scale <= 0.01 or alpha <= 0.01: return
    s = spr
    if abs(scale - 1) > 0.005:
        s = s.resize((max(1, int(s.width * scale)), max(1, int(s.height * scale))), Image.BILINEAR)
    if abs(rot) > 0.05: s = s.rotate(rot, Image.BILINEAR, expand=True)
    if alpha < 0.99:
        a = s.getchannel("A").point(lambda p: int(p * alpha)); s = s.copy(); s.putalpha(a)
    frame.alpha_composite(s, (int(cx - s.width / 2), int(cy - s.height / 2)))

# ---------------- background ----------------
def deco_seed(si):
    rnd = random.Random(si * 97 + 13); items = []
    for i in range(11):
        x = rnd.choice([rnd.uniform(30, 190), rnd.uniform(890, 1050)]) if i % 3 else rnd.uniform(100, 980)
        y = rnd.uniform(330, 1780) if i % 3 else rnd.choice([rnd.uniform(330, 420), rnd.uniform(1600, 1760)])
        items.append(dict(kind=rnd.choice(["ring", "dot", "plus", "squig", "tri"]), x=x, y=y,
                          r=rnd.uniform(26, 70), sp=rnd.uniform(0.3, 0.9), ph=rnd.uniform(0, 6.28), rot=rnd.uniform(-40, 40)))
    return items

def background(col, t, si):
    im = Image.new("RGBA", (W, H), col + (255,)); d = ImageDraw.Draw(im)
    light = mix(col, WHITE, 0.16); dark = mix(col, INK, 0.12)
    # big drifting blobs
    for k, (bx, by, br) in enumerate([(0.15, 0.2, 420), (0.9, 0.55, 520), (0.3, 0.95, 460)]):
        x = bx * W + math.sin(t * 0.6 + k * 2) * 60; y = by * H + math.cos(t * 0.5 + k) * 70
        d.ellipse([x - br, y - br, x + br, y + br], fill=(light if k != 1 else dark) + (255,))
    # diagonal stripes band
    off = (t * 80) % 80
    for i in range(-3, 30):
        x0 = i * 80 - off
        d.polygon([(x0, H - 130), (x0 + 36, H - 130), (x0 - 40, H - 40), (x0 - 76, H - 40)], fill=light + (255,))
    # deco shapes
    for it in deco_seed(si):
        x = it["x"] + math.sin(t * it["sp"] + it["ph"]) * 30; y = it["y"] + math.cos(t * it["sp"] * 1.3 + it["ph"]) * 40
        r = it["r"] * (1 + 0.08 * math.sin(t * 3 + it["ph"])); c = WHITE + (255,); rot = it["rot"] + t * 40 * it["sp"]
        if it["kind"] == "ring": d.ellipse([x - r, y - r, x + r, y + r], outline=c, width=9)
        elif it["kind"] == "dot": d.ellipse([x - r * .4, y - r * .4, x + r * .4, y + r * .4], fill=YEL + (255,))
        elif it["kind"] == "plus":
            a = math.radians(rot)
            for ang in (a, a + math.pi / 2):
                dx, dy = math.cos(ang) * r * .7, math.sin(ang) * r * .7
                d.line([(x - dx, y - dy), (x + dx, y + dy)], fill=c, width=12)
        elif it["kind"] == "tri":
            pts = [(x + math.cos(math.radians(rot + k * 120)) * r * .8, y + math.sin(math.radians(rot + k * 120)) * r * .8) for k in range(3)]
            d.polygon(pts, outline=YEL + (255,), width=8)
        else:
            pts = [(x - r + j * (2 * r / 12), y + math.sin(j * 0.9 + t * 4) * 12) for j in range(13)]
            d.line(pts, fill=c, width=8, joint="curve")
    return im

# ---------------- confetti ----------------
def confetti(frame, t0, t, cx, cy, n=110, seed=1):
    if t < t0 or t > t0 + 1.6: return
    dt = t - t0; rnd = random.Random(seed); d = ImageDraw.Draw(frame)
    cols = [YEL, RED, GREEN, (46, 124, 246), (240, 84, 160), WHITE]
    for i in range(n):
        ang = rnd.uniform(0, 2 * math.pi); sp = rnd.uniform(500, 1300)
        x = cx + math.cos(ang) * sp * dt; y = cy + math.sin(ang) * sp * dt + 1400 * dt * dt
        s = rnd.uniform(16, 30); rot = rnd.uniform(0, 6) + dt * 12
        a = 1 - clamp((dt - 1.1) / 0.5)
        if a <= 0: continue
        c = rnd.choice(cols)
        pts = [(x + math.cos(rot + k * math.pi / 2) * s, y + math.sin(rot + k * math.pi / 2) * s * 0.5) for k in range(4)]
        d.polygon(pts, fill=c + (int(255 * a),))

# ---------------- scenes ----------------
EV = []  # (time, sfx) collected while building timeline

def out_k(t, dur, fo=0.28):
    return 1 - e_out((t - (dur - fo)) / fo) if t > dur - fo else 1.0

def s_hook(text, hl=None):
    def r(fr, t, dur, ctx):
        words = text.split(); k_out = out_k(t, dur)
        spr = text_sprite(text, "Bold", 104, WHITE, 900, hl, YEL, "c", 0)
        sc = e_back(t / 0.45) * (0.92 + 0.08 * k_out)
        wob = math.sin(t * 5) * 2.2
        put(fr, spr, W / 2, H / 2 - 60, sc, wob, k_out)
        # sticker under
        st = pill_sprite("Professor Chuck", 46, YEL, INK)
        put(fr, st, W / 2, H / 2 + spr.height / 2 + 30, e_back((t - 0.35) / 0.4), -4, k_out)
    r.events = lambda t0, dur: [(t0, "whoosh"), (t0 + 0.05, "pop"), (t0 + 0.4, "pop2")]
    return r

def s_phrase(en, pt, sub=None):
    def r(fr, t, dur, ctx):
        k = out_k(t, dur); cw, ch = 900, 640
        c = card_sprite(cw, ch); rot = -2.5 + math.sin(t * 2.2) * 1.2
        sc = e_back(t / 0.42)
        put(fr, c, W / 2 + (1 - e_out(t / 0.4)) * 700, H / 2, sc * (0.9 + 0.1 * k), rot, k)
        put(fr, text_sprite(en, "Bold", 100, INK, 780), W / 2 + (1 - e_out((t - 0.1) / 0.4)) * 700, H / 2 - 120, e_back((t - 0.12) / 0.45), rot, k)
        put(fr, pill_sprite(pt, 56, ctx["col"], WHITE, "Bold") if len(pt) < 26 else text_sprite(pt, "Bold", 52, ctx["col"], 760),
            W / 2, H / 2 + 110, e_back((t - 0.55) / 0.4), rot * 0.6, k)
        if sub: put(fr, text_sprite(sub, "Medium", 44, INK, 760), W / 2, H / 2 + 230, e_out((t - 0.8) / 0.4), rot, k)
        put(fr, badge_sprite(ctx["n"], YEL), W / 2 - cw / 2 + 30, H / 2 - ch / 2 + 20, e_elastic((t - 0.25) / 0.7), -10, k)
    r.events = lambda t0, dur: [(t0, "whoosh"), (t0 + 0.15, "pop"), (t0 + 0.6, "pop2")]
    return r

def s_reveal(word, wrong, right, ex):
    TW, TR = 0.75, 2.0
    def r(fr, t, dur, ctx):
        k = out_k(t, dur); cw, ch = 920, 860
        c = card_sprite(cw, ch); rot = 2 + math.sin(t * 2) * 1
        put(fr, c, W / 2, H / 2 + 20, e_back(t / 0.42) * (0.9 + 0.1 * k), rot, k)
        put(fr, text_sprite(word, "Bold", 140, INK, 860), W / 2, H / 2 - 240, e_back((t - 0.1) / 0.45), rot, k)
        shake = math.sin(t * 60) * 18 * clamp(1 - (t - TW) / 0.45) if TW < t < TW + 0.45 else 0
        dim = 0.45 if t > TR else 1.0
        put(fr, pill_sprite(wrong, 62, (255, 214, 218), INK, "SemiBold", "x"), W / 2 + shake, H / 2 - 30, e_back((t - TW) / 0.35), 0, k * dim)
        if t > TW + 0.1:
            # strike line
            d = ImageDraw.Draw(fr); sp = pill_sprite(wrong, 62, (255, 214, 218), INK, "SemiBold", "x")
            x0 = W / 2 - sp.width / 2 + 62 * 1.9; ln = e_out((t - TW - 0.1) / 0.3) * (sp.width - 62 * 2.4)
            if k > 0.5: d.line([(x0 + shake, H / 2 - 34), (x0 + ln + shake, H / 2 - 34)], fill=RED + (255,), width=9)
        put(fr, pill_sprite(right, 80, GREEN, WHITE, "Bold", "ok"), W / 2, H / 2 + 150, e_elastic((t - TR) / 0.8), -3, k)
        put(fr, text_sprite(ex, "Bold", 52, ctx["col"], 820), W / 2, H / 2 + 330, e_out((t - TR - 0.5) / 0.4), rot, k)
        confetti(fr, TR, t, W / 2, H / 2 + 150, seed=ctx["n"])
    r.events = lambda t0, dur: [(t0, "whoosh"), (t0 + 0.12, "pop"), (t0 + TW, "buzz"), (t0 + TR, "ding")]
    return r

def s_quiz(_, answer, rest):
    TA = 3.5
    def r(fr, t, dur, ctx):
        k = out_k(t, dur); cw, ch = 940, 560
        rot = -1.5 + math.sin(t * 2) * 0.8
        put(fr, card_sprite(cw, ch), W / 2, H / 2 - 120, e_back(t / 0.42) * (0.9 + 0.1 * k), rot, k)
        if t < TA:
            put(fr, text_sprite(f"____ {rest}", "Bold", 88, INK, 860), W / 2, H / 2 - 160, e_back((t - 0.12) / 0.45), rot, k)
            put(fr, text_sprite(_ or "Complete a frase", "Bold", 46, ctx["col"], 800), W / 2, H / 2 - 20, e_out((t - 0.3) / 0.4), rot, k)
            # countdown bubble
            n = 3 - int(max(0, t - 0.4)); n = max(1, min(3, n)); ph = (t - 0.4) % 1.0 if t > 0.4 else 0
            r0 = 120 * (1 + 0.18 * (1 - e_out(ph / 0.35)))
            d = ImageDraw.Draw(fr); cx, cy = W / 2, H / 2 + 330
            d.ellipse([cx - r0 + 10, cy - r0 + 10, cx + r0 + 10, cy + r0 + 10], fill=INK + (255,))
            d.ellipse([cx - r0, cy - r0, cx + r0, cy + r0], fill=YEL + (255,), outline=INK + (255,), width=7)
            frac = clamp((t - 0.4) / 3.0)
            d.arc([cx - r0 + 16, cy - r0 + 16, cx + r0 - 16, cy + r0 - 16], -90, -90 + 360 * frac, fill=INK + (255,), width=14)
            put(fr, text_sprite(str(n), "Bold", 120, INK), cx, cy - 6, 1 + 0.25 * (1 - e_out(ph / 0.3)))
        else:
            tt = t - TA
            put(fr, text_sprite(f"{answer} {rest}", "Bold", 88, INK, 860, answer), W / 2, H / 2 - 160, e_elastic(tt / 0.8), rot, k)
            put(fr, pill_sprite("ACERTOU?", 56, GREEN, WHITE, "Bold", "ok"), W / 2, H / 2 + 330, e_back((tt - 0.2) / 0.4), -4, k)
            confetti(fr, TA, t, W / 2, H / 2 - 160, seed=ctx["n"] + 5)
    r.events = lambda t0, dur: [(t0, "whoosh"), (t0 + 0.12, "pop")] + [(t0 + 0.4 + i, "tick") for i in range(3)] + [(t0 + TA, "ding")]
    return r

def s_rule(lines):
    def r(fr, t, dur, ctx):
        k = out_k(t, dur)
        for i, (big, small) in enumerate(lines):
            t0 = 0.15 + i * 0.6; y = H / 2 - 260 + i * 520; rot = (-4 if i == 0 else 3) + math.sin(t * 2 + i) * 1
            put(fr, card_sprite(860, 400, YEL if i == 0 else WHITE), W / 2, y, e_back((t - t0) / 0.45), rot, k)
            put(fr, text_sprite(big, "Bold", 130, INK), W / 2, y - 60, e_back((t - t0 - 0.1) / 0.45), rot, k)
            put(fr, text_sprite(small, "SemiBold", 54, INK, 760), W / 2, y + 90, e_out((t - t0 - 0.3) / 0.4), rot, k)
    r.events = lambda t0, dur: [(t0, "whoosh"), (t0 + 0.15, "pop"), (t0 + 0.75, "pop2")]
    return r

def s_end(text, sub):
    def r(fr, t, dur, ctx):
        k = out_k(t, dur, 0.4)
        put(fr, text_sprite(text, "Bold", 100, WHITE, 900, None, YEL, "c", 0), W / 2, H / 2 - 200, e_back(t / 0.45), math.sin(t * 4) * 2, k)
        put(fr, pill_sprite(sub, 50, YEL, INK), W / 2, H / 2 + 20, e_back((t - 0.3) / 0.4), -3, k)
        # bouncing arrow
        d = ImageDraw.Draw(fr); by = H / 2 + 230 + abs(math.sin(t * 6)) * -40; a = k * clamp((t - 0.5) / 0.3)
        if a > 0:
            cx = W / 2
            d.polygon([(cx - 70, by), (cx + 70, by), (cx, by + 90)], fill=WHITE + (int(255 * a),), outline=INK + (int(255 * a),), width=6)
            d.rectangle([cx - 26, by - 110, cx + 26, by + 2], fill=WHITE + (int(255 * a),), outline=INK + (int(255 * a),), width=6)
        put(fr, pill_sprite("Segue @speakwithchuck", 44, WHITE, INK), W / 2, H / 2 + 520, e_back((t - 0.7) / 0.4), 2, k)
    r.events = lambda t0, dur: [(t0, "whoosh"), (t0 + 0.05, "pop"), (t0 + 0.35, "pop2")]
    return r

# ---------------- chrome + transitions ----------------
def chrome(fr, t, total):
    d = ImageDraw.Draw(fr)
    d.rounded_rectangle([90, 150, W - 90, 166], 8, fill=(255, 255, 255, 90))
    d.rounded_rectangle([90, 150, 90 + (W - 180) * clamp(t / total), 166], 8, fill=WHITE + (255,))
    put(fr, pill_sprite("@speakwithchuck", 34, WHITE, INK, "SemiBold"), W / 2, 240)

@lru_cache(None)
def circle_mask(rr):
    m = Image.new("L", (W, H), 0); ImageDraw.Draw(m).ellipse([W / 2 - rr, H / 2 - rr, W / 2 + rr, H / 2 + rr], fill=255); return m

# ---------------- audio ----------------
SR = 44100
def synth_music(dur, bpm=112):
    n = int(dur * SR); t = np.arange(n) / SR; out = np.zeros(n); beat = 60 / bpm
    def add(at, sig):
        i0 = int(at * SR); seg = sig[: max(0, n - i0)]; out[i0:i0 + len(seg)] += seg
    tt = np.arange(int(0.35 * SR)) / SR
    kick = np.sin(2 * np.pi * (50 + 120 * np.exp(-tt * 25)) * tt) * np.exp(-tt * 9) * 0.9
    tn = np.arange(int(0.2 * SR)) / SR
    snare = (np.random.RandomState(1).randn(len(tn)) * 0.5 + np.sin(2 * np.pi * 190 * tn) * 0.4) * np.exp(-tn * 18) * 0.55
    th = np.arange(int(0.05 * SR)) / SR
    hat = np.random.RandomState(2).randn(len(th)) * np.exp(-th * 90) * 0.18
    chords = [[261.6, 329.6, 392.0], [220.0, 261.6, 329.6], [174.6, 220.0, 261.6], [196.0, 246.9, 293.7]]
    bass = [65.4, 55.0, 43.7, 49.0]
    nb = int(dur / beat) + 1
    for b in range(nb):
        at = b * beat; bar = (b // 4) % 4
        if b % 4 in (0, 2) or (b % 8 == 7): add(at, kick)
        if b % 4 in (1, 3): add(at, snare)
        add(at, hat); add(at + beat / 2, hat * 0.7)
        tb = np.arange(int(beat * 0.9 * SR)) / SR
        add(at, np.sign(np.sin(2 * np.pi * bass[bar] * tb)) * 0.12 * np.exp(-tb * 3))
        if b % 2 == 0:
            ts = np.arange(int(beat * 0.6 * SR)) / SR; st = np.zeros(len(ts))
            for f in chords[bar]: st += (np.sin(2 * np.pi * f * 2 * ts) + 0.3 * np.sin(2 * np.pi * f * 4 * ts))
            add(at + beat / 2 if b % 4 == 2 else at, st * 0.06 * np.exp(-ts * 7))
        # arpeggio pluck
        f = chords[bar][b % 3] * 4; tp = np.arange(int(0.18 * SR)) / SR
        add(at + beat * 0.75, np.sin(2 * np.pi * f * tp) * np.exp(-tp * 20) * 0.05)
    return out

def sfx(kind):
    if kind == "whoosh":
        tt = np.arange(int(0.35 * SR)) / SR; nz = np.random.RandomState(3).randn(len(tt))
        env = np.sin(np.pi * tt / tt[-1]) ** 2
        k = np.ones(40) / 40; nz = np.convolve(nz, k, "same")
        return nz * env * 1.1
    if kind in ("pop", "pop2"):
        tt = np.arange(int(0.12 * SR)) / SR; f0 = 600 if kind == "pop" else 880
        return np.sin(2 * np.pi * (f0 + 900 * np.exp(-tt * 40)) * tt) * np.exp(-tt * 35) * 0.55
    if kind == "ding":
        tt = np.arange(int(0.9 * SR)) / SR
        return (np.sin(2 * np.pi * 1318.5 * tt) + 0.6 * np.sin(2 * np.pi * 1975.5 * tt) + 0.4 * np.sin(2 * np.pi * 2637 * tt)) * np.exp(-tt * 5) * 0.35
    if kind == "buzz":
        tt = np.arange(int(0.4 * SR)) / SR
        return np.sign(np.sin(2 * np.pi * 110 * tt)) * np.exp(-tt * 6) * 0.25
    if kind == "tick":
        tt = np.arange(int(0.06 * SR)) / SR
        return np.sin(2 * np.pi * 1800 * tt) * np.exp(-tt * 70) * 0.6
    return np.zeros(1)

def build_audio(dur, events, path):
    n = int(dur * SR); m = synth_music(dur, bpm=round(112 * (0.5 + 0.5 * SPEED))) * 0.55
    fx = np.zeros(n)
    for at, k in events:
        s = sfx(k); i0 = int(at * SR); seg = s[: max(0, n - i0)]; fx[i0:i0 + len(seg)] += seg
    t = np.arange(n) / SR; fade = np.minimum(1, np.minimum(t / 0.3, (dur - t) / 0.8))
    mixd = (m / (np.abs(m).max() + 1e-9) * 0.55 + fx * 0.6) * fade
    mixd = np.tanh(mixd * 1.2) / np.tanh(1.2)
    mixd = mixd / (np.abs(mixd).max() + 1e-9) * 0.89
    with wave.open(path, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR); w.writeframes((mixd * 32767).astype(np.int16).tobytes())

# ---------------- render ----------------
def render(name, scenes):
    os.makedirs(OUT, exist_ok=True)
    total = sum(d / SPEED for _, d in scenes); events = []; t0 = 0; starts = []
    for fn, d in scenes:
        starts.append(t0); events += [(t0 + e / SPEED, k) for e, k in fn.events(0, d)]; t0 += d / SPEED
    wav = f"{OUT}/{name}.wav"; build_audio(total, events, wav)
    out = f"{OUT}/{name}.mp4"
    p = subprocess.Popen(["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
                          "-i", wav, "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
                          "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart", out], stdin=subprocess.PIPE)
    n_card = 0
    for si, (fn, d) in enumerate(scenes):
        col = PALETTE[si % len(PALETTE)]; prev = PALETTE[(si - 1) % len(PALETTE)]
        kind = fn.__qualname__.split(".")[0]
        if kind not in ("s_hook", "s_end"): n_card += 1
        ctx = {"col": col, "n": n_card}
        for f in range(int(round(d / SPEED * FPS))):
            t = f / FPS * SPEED; gt = starts[si] + f / FPS
            fr = background(col, gt, si)
            if si > 0 and t < 0.38:  # circle wipe from previous color
                rr = int(e_out(t / 0.38) * 1150)
                base = background(prev, gt, si - 1)
                base.paste(fr, (0, 0), circle_mask(rr // 10 * 10)); fr = base
            fn(fr, t, d, ctx)
            chrome(fr, gt, total)
            p.stdin.write(fr.convert("RGB").tobytes())
    p.stdin.close(); p.wait(); os.remove(wav)
    print("done", out, round(total, 1))

KINDS = {"hook": s_hook, "phrase": s_phrase, "reveal": s_reveal, "quiz": s_quiz, "rule": s_rule, "end": s_end}
def build(spec_scenes):
    res = []
    for sc in spec_scenes:
        a = sc["args"]
        if sc["type"] == "rule": a = [[tuple(x) for x in a[0]]]
        res.append((KINDS[sc["type"]](*a), sc["dur"]))
    return res

REELS = {
 "d2_tired": [
  {"type": "hook", "args": ["Pare de dizer só \"I'm tired\"", "\"I'm tired\""], "dur": 2.6},
  {"type": "phrase", "args": ["I'm exhausted", "muito cansado"], "dur": 3.2},
  {"type": "phrase", "args": ["I'm worn out", "esgotado"], "dur": 3.2},
  {"type": "phrase", "args": ["I'm beat", "morto de cansaço"], "dur": 3.2},
  {"type": "phrase", "args": ["I'm drained", "sem energia"], "dur": 3.2},
  {"type": "phrase", "args": ["I'm running on empty", "no modo reserva"], "dur": 3.4},
  {"type": "end", "args": ["Qual é você hoje?", "Comenta aqui embaixo"], "dur": 3.0}],
 "d4_false_friends": [
  {"type": "hook", "args": ["3 palavras que te enganam em inglês", "enganam"], "dur": 2.6},
  {"type": "reveal", "args": ["pretend", "pretender", "fingir", "\"He pretended to be sick.\""], "dur": 4.6},
  {"type": "reveal", "args": ["push", "puxar", "empurrar", "\"Push the door.\""], "dur": 4.6},
  {"type": "reveal", "args": ["parents", "parentes", "pais", "\"My parents live in Minas.\""], "dur": 4.6},
  {"type": "end", "args": ["Você acertou quantas?", "0, 1, 2 ou 3? Comenta"], "dur": 3.0}],
 "d6_make_do": [
  {"type": "hook", "args": ["MAKE ou DO? Teste rápido", "MAKE"], "dur": 2.6},
  {"type": "quiz", "args": ["MAKE ou DO?", "make", "a mistake"], "dur": 4.8},
  {"type": "quiz", "args": ["MAKE ou DO?", "do", "your homework"], "dur": 4.8},
  {"type": "quiz", "args": ["MAKE ou DO?", "make", "a decision"], "dur": 4.8},
  {"type": "quiz", "args": ["MAKE ou DO?", "do", "the dishes"], "dur": 4.8},
  {"type": "quiz", "args": ["MAKE ou DO?", "make", "friends"], "dur": 4.8},
  {"type": "rule", "args": [[["MAKE", "criar algo novo"], ["DO", "tarefas e atividades"]]], "dur": 4.0},
  {"type": "end", "args": ["Quantas você acertou?", "Comenta de 0 a 5"], "dur": 3.0}],
 "d7_pronunciation": [
  {"type": "hook", "args": ["Você fala essas 3 palavras errado?", "errado?"], "dur": 2.6},
  {"type": "reveal", "args": ["comfortable", "com-for-TÁ-bou", "KUMF-ter-bul", "3 sílabas"], "dur": 4.6},
  {"type": "reveal", "args": ["vegetable", "ve-ge-TÁ-bou", "VEJ-ta-bul", "3 sílabas"], "dur": 4.6},
  {"type": "reveal", "args": ["Wednesday", "wed-NES-day", "WENZ-day", "o primeiro \"d\" é mudo"], "dur": 4.6},
  {"type": "end", "args": ["Repete comigo!", "Salva pra treinar"], "dur": 3.0}],
}

if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0].endswith(".json"):
        for n, sc in json.load(open(args[0])).items(): render(n, build(sc))
    else:
        for n in args or REELS: render(n, build(REELS[n]))
