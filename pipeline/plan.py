"""Step 1 (learn), Step 2 (write), and Step 6 (MWF avatar bonus) for @speakwithchuck.

Supports:
- Performance analysis of Buffer sent posts + baseline stats
- Strict topic deduplication against data/topics_used.json AND live Buffer queue/drafts/sent
- LLM generation via Gemini, Anthropic, or OpenAI (with retry_twice)
- Deterministic curated Professor Chuck curriculum fallback when no LLM key is set (or --offline)
- Strict spec validation (duration 15-30s, hook first, end last, no emojis in rendered text,
  PT cues <= 25 chars, valid highlight word matching, 4-6 hashtags with #professorchuck,
  caption CTA + 'segue pra uma frase nova por dia', zero third-party platform/product names)
"""

from __future__ import annotations

import json
import logging
import os
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import requests

from .buffer_client import BufferPost, SlotAssignment
from .config import AVATAR_BONUS_WEEKDAYS, env_str, retry_twice
from .log import load_topics_used

logger = logging.getLogger(__name__)

# Baseline historical performance from existing @speakwithchuck channel history
BASELINE_FORMAT_SCORES = {
    "phrase_list": [50 + 6 * 3, 23 + 3 * 3, 15 + 2 * 3],  # How are you, Thanksgiving, tired
    "quiz": [12 + 2 * 3],  # Make vs do
    "reveal": [15 + 2 * 3, 10 + 1 * 3, 8, 3],  # pronunciation, false friends
}

FORBIDDEN_BRANDS = (
    "duolingo",
    "cambly",
    "open english",
    "openenglish",
    "babbel",
    "busuu",
    "rosetta stone",
    "preply",
    "italki",
    "chatgpt",
    "openai",
    "claude",
    "anthropic",
    "midjourney",
    "capcut",
    "canva",
    "buffer.com",
    "zapier",
    "http://",
    "https://",
    "www.",
)

COMMON_HASHTAGS = [
    "#professorchuck",
    "#inglês",
    "#aprenderingles",
    "#inglesparabrasileiros",
    "#speakwithchuck",
    "#vocabulario",
    "#gramatica",
    "#quizdeingles",
    "#falsoscognatos",
    "#pronuncia",
]

VALID_SCENE_TYPES = {"hook", "phrase", "reveal", "quiz", "rule", "end"}


@dataclass
class ReelPlan:
    reel_name: str
    slug: str
    topic: str
    format: str  # "phrase_list" | "quiz" | "reveal"
    slot: str
    scheduled_at: str
    channels: list[str]
    keywords: list[str]
    thumbnail_title: str
    thumbnail_highlight: str | None
    thumbnail_color: int
    scenes: list[dict[str, Any]]
    caption: str
    hashtags: list[str]
    spec_duration: float = 0.0

    @property
    def full_caption(self) -> str:
        tags = " ".join(self.hashtags)
        return f"{self.caption.strip()}\n\n{tags}"

    def to_spec_dict(self) -> dict[str, list[dict[str, Any]]]:
        return {self.reel_name: self.scenes}

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["full_caption"] = self.full_caption
        return d


@dataclass
class AvatarBonusPlan:
    slug: str
    topic: str
    estimated_seconds: int
    thumbnail_title: str
    thumbnail_highlight: str | None
    thumbnail_color: int
    script: str
    note: str = "optional — film to replace the 19:00 reel"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def contains_emoji(text: str) -> bool:
    """Return True if text contains emoji or pictographic symbols Inter cannot render."""
    for ch in text:
        cp = ord(ch)
        if (
            0x1F300 <= cp <= 0x1FAFF
            or 0x2600 <= cp <= 0x27BF
            or 0xFE00 <= cp <= 0xFE0F
            or cp == 0x200D
        ):
            return True
        if unicodedata.category(ch) == "So":
            return True
    return False


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower()).strip()


def infer_format_from_text(text: str) -> str:
    low = text.lower()
    if any(k in low for k in ("quiz", "quantas você acertou", " ou ", "vs ")):
        if "falsos cognatos" in low or "pronuncia" in low or "erros que" in low:
            return "reveal"
        return "quiz"
    if any(k in low for k in ("falsos cognatos", "pronuncia", "erros que", "≠")):
        return "reveal"
    return "phrase_list"


def analyze_performance(sent_posts: list[BufferPost]) -> dict[str, Any]:
    """Compute format performance rankings from baseline + live Buffer sent posts."""
    scores: dict[str, list[float]] = {k: list(v) for k, v in BASELINE_FORMAT_SCORES.items()}
    top_examples: list[dict[str, Any]] = []

    for post in sent_posts:
        if not post.text.strip():
            continue
        fmt = infer_format_from_text(post.text)
        engagement = post.likes + post.comments * 3 + post.views * 0.02
        if engagement > 0:
            scores.setdefault(fmt, []).append(engagement)
            first_line = post.text.strip().splitlines()[0][:80]
            top_examples.append(
                {
                    "title": first_line,
                    "format": fmt,
                    "likes": post.likes,
                    "comments": post.comments,
                    "views": post.views,
                    "score": round(engagement, 1),
                }
            )

    averages = {
        fmt: round(sum(vals) / len(vals), 2) if vals else 0.0
        for fmt, vals in scores.items()
    }
    ranked_formats = sorted(averages.keys(), key=lambda f: averages[f], reverse=True)
    top_examples.sort(key=lambda x: x["score"], reverse=True)
    return {
        "ranked_formats": ranked_formats,
        "average_scores": averages,
        "top_sent_posts": top_examples[:5],
    }


def collect_used_markers(
    topics_used_data: dict[str, Any],
    buffer_posts: list[BufferPost],
) -> tuple[set[str], set[str], list[str]]:
    """Build sets of used slugs, normalized keywords, and raw Buffer post texts."""
    slugs: set[str] = set()
    keywords: set[str] = set()
    for entry in topics_used_data.get("topics") or []:
        if entry.get("slug"):
            slugs.add(_normalize_text(str(entry["slug"])))
        if entry.get("topic"):
            keywords.add(_normalize_text(str(entry["topic"])))
        for kw in entry.get("keywords") or []:
            if kw:
                keywords.add(_normalize_text(str(kw)))
    buffer_texts = [_normalize_text(p.text) for p in buffer_posts if p.text]
    return slugs, keywords, buffer_texts


def is_topic_duplicate(
    slug: str,
    topic: str,
    candidate_keywords: list[str],
    used_slugs: set[str],
    used_keywords: set[str],
    buffer_texts: list[str],
) -> bool:
    """Return True if candidate overlaps with any used topic or existing Buffer post."""
    norm_slug = _normalize_text(slug)
    norm_topic = _normalize_text(topic)
    if norm_slug in used_slugs or norm_topic in used_keywords:
        return True
    for kw in candidate_keywords:
        nkw = _normalize_text(kw)
        if not nkw or len(nkw) < 3:
            continue
        if nkw in used_keywords:
            return True
        if any(nkw in bt for bt in buffer_texts):
            return True
    return False


def validate_reel_plan(plan: ReelPlan) -> list[str]:
    """Validate a ReelPlan against every kit and editorial rule. Returns list of errors."""
    errors: list[str] = []
    scenes = plan.scenes
    if not scenes:
        return ["Spec has no scenes."]
    if scenes[0].get("type") != "hook":
        errors.append(f"First scene must be 'hook', got {scenes[0].get('type')!r}.")
    if scenes[-1].get("type") != "end":
        errors.append(f"Last scene must be 'end', got {scenes[-1].get('type')!r}.")

    total_dur = 0.0
    for idx, sc in enumerate(scenes):
        stype = sc.get("type")
        args = sc.get("args")
        dur = sc.get("dur")
        if stype not in VALID_SCENE_TYPES:
            errors.append(f"Scene {idx}: unknown type {stype!r}.")
            continue
        if not isinstance(args, list):
            errors.append(f"Scene {idx}: args must be a list.")
            continue
        if not isinstance(dur, (int, float)) or dur <= 0:
            errors.append(f"Scene {idx}: invalid duration {dur!r}.")
        else:
            total_dur += float(dur)

        # Validate per-scene argument shapes and rendered text constraints
        rendered_strings: list[str] = []
        if stype == "hook":
            if len(args) != 2:
                errors.append(f"Scene {idx} (hook): expected 2 args [text, hl].")
            else:
                rendered_strings.append(str(args[0] or ""))
                if args[1]:
                    rendered_strings.append(str(args[1]))
                    if str(args[1]) not in str(args[0]):
                        errors.append(
                            f"Scene {idx} (hook): highlight {args[1]!r} not found in hook text."
                        )
        elif stype == "phrase":
            if len(args) not in (2, 3):
                errors.append(f"Scene {idx} (phrase): expected 2-3 args [en, pt, sub?].")
            else:
                en, pt = str(args[0] or ""), str(args[1] or "")
                rendered_strings.extend([en, pt])
                if len(pt) > 25:
                    errors.append(
                        f"Scene {idx} (phrase): PT cue {pt!r} is {len(pt)} chars (max 25)."
                    )
                if len(args) == 3 and args[2]:
                    rendered_strings.append(str(args[2]))
        elif stype == "reveal":
            if len(args) != 4:
                errors.append(f"Scene {idx} (reveal): expected 4 args [word, wrong, right, ex].")
            else:
                rendered_strings.extend(str(a or "") for a in args)
        elif stype == "quiz":
            if len(args) != 3:
                errors.append(f"Scene {idx} (quiz): expected 3 args [prompt, answer, rest].")
            else:
                rendered_strings.extend(str(a or "") for a in args)
        elif stype == "rule":
            if (
                len(args) != 1
                or not isinstance(args[0], list)
                or len(args[0]) != 2
                or any(not isinstance(row, list) or len(row) != 2 for row in args[0])
            ):
                errors.append(f"Scene {idx} (rule): expected [[[BIG, small], [BIG, small]]].")
            else:
                for row in args[0]:
                    rendered_strings.extend(str(x or "") for x in row)
        elif stype == "end":
            if len(args) != 2:
                errors.append(f"Scene {idx} (end): expected 2 args [text, sub].")
            else:
                rendered_strings.extend(str(a or "") for a in args)

        for s in rendered_strings:
            if contains_emoji(s):
                errors.append(f"Scene {idx} ({stype}): emoji not allowed in rendered text: {s!r}.")

    plan.spec_duration = round(total_dur, 2)
    if not (15.0 <= total_dur <= 30.0):
        errors.append(f"Total spec duration {total_dur:.1f}s outside required 15-30s range.")

    # Thumbnail validation
    title = plan.thumbnail_title.strip()
    if not title:
        errors.append("thumbnail_title is empty.")
    if contains_emoji(title):
        errors.append(f"thumbnail_title cannot contain emojis: {title!r}.")
    title_words = title.split()
    if len(title_words) > 7:
        errors.append(f"thumbnail_title has {len(title_words)} words (target <= 6 words): {title!r}.")
    if plan.thumbnail_highlight:
        hl_tokens = [w.lower().strip(".,!?") for w in plan.thumbnail_highlight.split() if w.strip()]
        title_tokens = {w.lower().strip(".,!?") for w in title_words}
        missing = [t for t in hl_tokens if t not in title_tokens]
        if missing:
            errors.append(
                f"thumbnail_highlight tokens {missing} won't match title_sprite in {title!r} "
                "(avoid quotes around highlighted words)."
            )
    if not (0 <= plan.thumbnail_color <= 5):
        errors.append(f"thumbnail_color must be 0-5, got {plan.thumbnail_color}.")

    # Caption & hashtags validation
    cap_low = plan.caption.lower()
    if "segue pra uma frase nova por dia" not in cap_low:
        errors.append("Caption must include 'segue pra uma frase nova por dia'.")
    if not any(w in cap_low for w in ("comenta", "salva", "comentário", "comentario", "qual")):
        errors.append("Caption must invite a comment or save.")
    if not (4 <= len(plan.hashtags) <= 6):
        errors.append(f"Expected 4-6 hashtags, got {len(plan.hashtags)}: {plan.hashtags}.")
    norm_tags = [h.lower() for h in plan.hashtags]
    if "#professorchuck" not in norm_tags:
        errors.append("Hashtags must always include #professorchuck.")
    if any(not h.startswith("#") for h in plan.hashtags):
        errors.append("Every hashtag must start with '#'.")

    # Brand / URL guardrail across all text
    all_text = " ".join(
        [plan.topic, plan.thumbnail_title, plan.caption, " ".join(plan.hashtags)]
        + [json.dumps(s.get("args"), ensure_ascii=False) for s in scenes]
    ).lower()
    for bad in FORBIDDEN_BRANDS:
        if bad in all_text:
            errors.append(f"Forbidden brand/URL reference detected: {bad!r}.")

    return errors


# ---------------------------------------------------------------------------
# Curated fallback curriculum bank (fresh, unused Professor Chuck lessons)
# ---------------------------------------------------------------------------
CURATED_REEL_BANK: list[dict[str, Any]] = [
    {
        "slug": "alternatives_thank_you",
        "topic": "Alternatives to Thank you",
        "format": "phrase_list",
        "keywords": ["thank you", "appreciate it", "thanks a lot", "you're a lifesaver"],
        "thumbnail_title": "Pare de dizer só Thank you",
        "thumbnail_highlight": "Thank you",
        "scenes": [
            {"type": "hook", "args": ["Pare de dizer só \"Thank you\"", "Thank you"], "dur": 2.6},
            {"type": "phrase", "args": ["I appreciate it.", "eu agradeço muito", None], "dur": 3.2},
            {"type": "phrase", "args": ["Thanks a million!", "muito obrigado mesmo", None], "dur": 3.2},
            {"type": "phrase", "args": ["You're a lifesaver!", "você me salvou", "super natural"], "dur": 3.2},
            {"type": "phrase", "args": ["I owe you one.", "te devo uma", None], "dur": 3.2},
            {"type": "phrase", "args": ["Cheers!", "valeu", "muito comum no UK"], "dur": 3.2},
            {"type": "end", "args": ["Qual você vai usar hoje?", "Salva pra não esquecer"], "dur": 3.0},
        ],
        "caption": (
            "Pare de dizer só \"Thank you\" 🙌\n\n"
            "5 jeitos mais naturais de agradecer em inglês:\n"
            "✅ I appreciate it.\n"
            "✅ Thanks a million!\n"
            "✅ You're a lifesaver!\n"
            "✅ I owe you one.\n"
            "✅ Cheers!\n\n"
            "Qual dessas você vai usar primeiro? Comenta aqui 👇 e segue pra uma frase nova por dia."
        ),
        "hashtags": ["#inglês", "#vocabulario", "#aprenderingles", "#inglesparabrasileiros", "#professorchuck"],
    },
    {
        "slug": "for_vs_since_quiz",
        "topic": "For vs Since (time expressions) quiz",
        "format": "quiz",
        "keywords": ["for ou since", "for vs since", "three years", "2020"],
        "thumbnail_title": "FOR ou SINCE? Teste rápido",
        "thumbnail_highlight": "FOR ou SINCE?",
        "scenes": [
            {"type": "hook", "args": ["FOR ou SINCE? Quase todo mundo confunde", "FOR ou SINCE?"], "dur": 2.6},
            {"type": "quiz", "args": ["FOR ou SINCE?", "for", "three years"], "dur": 4.8},
            {"type": "quiz", "args": ["FOR ou SINCE?", "since", "2020"], "dur": 4.8},
            {"type": "quiz", "args": ["FOR ou SINCE?", "for", "two hours"], "dur": 4.8},
            {"type": "quiz", "args": ["FOR ou SINCE?", "since", "Monday"], "dur": 4.8},
            {"type": "rule", "args": [[["FOR", "duração de tempo"], ["SINCE", "ponto de início"]]], "dur": 4.0},
            {"type": "end", "args": ["Quantas você acertou?", "Comenta de 0 a 4"], "dur": 3.0},
        ],
        "caption": (
            "FOR ou SINCE? A dúvida que derruba muita gente 😅\n\n"
            "Regra rápida:\n"
            "⏱️ FOR = duração (for three years, for two hours)\n"
            "📅 SINCE = ponto de início (since 2020, since Monday)\n\n"
            "Quantas você acertou de 4? Comenta aqui 👇 e segue pra uma frase nova por dia."
        ),
        "hashtags": ["#inglês", "#gramatica", "#quizdeingles", "#aprenderingles", "#professorchuck"],
    },
    {
        "slug": "alternatives_good_luck",
        "topic": "Alternatives to Good luck",
        "format": "phrase_list",
        "keywords": ["good luck", "fingers crossed", "you got this", "break a leg"],
        "thumbnail_title": "Pare de dizer só Good luck",
        "thumbnail_highlight": "Good luck",
        "scenes": [
            {"type": "hook", "args": ["Pare de dizer só \"Good luck\"", "Good luck"], "dur": 2.6},
            {"type": "phrase", "args": ["You've got this!", "você consegue", None], "dur": 3.2},
            {"type": "phrase", "args": ["Fingers crossed!", "dedos cruzados", None], "dur": 3.2},
            {"type": "phrase", "args": ["Break a leg!", "boa sorte", "antes de apresentações"], "dur": 3.2},
            {"type": "phrase", "args": ["Rooting for you!", "torcendo por você", None], "dur": 3.2},
            {"type": "phrase", "args": ["Go crush it!", "vai lá e arrasa", "bem informal"], "dur": 3.2},
            {"type": "end", "args": ["Salva pra usar depois!", "Uma frase nova por dia"], "dur": 3.0},
        ],
        "caption": (
            "Pare de dizer só \"Good luck\" 🍀\n\n"
            "5 jeitos muito mais naturais de desejar boa sorte em inglês:\n"
            "✅ You've got this!\n"
            "✅ Fingers crossed!\n"
            "✅ Break a leg!\n"
            "✅ Rooting for you!\n"
            "✅ Go crush it!\n\n"
            "Qual você gostou mais? Salva esse post e comenta 👇 e segue pra uma frase nova por dia."
        ),
        "hashtags": ["#inglês", "#vocabulario", "#aprenderingles", "#speakwithchuck", "#professorchuck"],
    },
    {
        "slug": "false_friends_attend_intend_fabric",
        "topic": "False friends: attend, intend, fabric",
        "format": "reveal",
        "keywords": ["attend", "intend", "fabric", "falsos cognatos attend"],
        "thumbnail_title": "3 palavras que enganam brasileiros",
        "thumbnail_highlight": "enganam",
        "scenes": [
            {"type": "hook", "args": ["3 falsos cognatos que enganam todo mundo", "enganam"], "dur": 2.6},
            {"type": "reveal", "args": ["attend", "atender", "participar / ir", "\"I attended the meeting.\""], "dur": 4.6},
            {"type": "reveal", "args": ["intend", "entender", "pretender", "\"I intend to travel soon.\""], "dur": 4.6},
            {"type": "reveal", "args": ["fabric", "fábrica", "tecido", "\"Soft cotton fabric.\""], "dur": 4.6},
            {"type": "end", "args": ["Você acertou quantas?", "0, 1, 2 ou 3? Comenta"], "dur": 3.0},
        ],
        "caption": (
            "Mais 3 falsos cognatos que pegam todo brasileiro 🤯\n\n"
            "❌ attend ≠ atender → ✅ participar / comparecer\n"
            "❌ intend ≠ entender → ✅ pretender\n"
            "❌ fabric ≠ fábrica → ✅ tecido\n\n"
            "Você acertou quantas de 3? Comenta aqui 👇 e segue pra uma frase nova por dia."
        ),
        "hashtags": ["#falsoscognatos", "#inglês", "#aprenderingles", "#inglesparabrasileiros", "#professorchuck"],
    },
    {
        "slug": "alternatives_no_problem",
        "topic": "Alternatives to You're welcome",
        "format": "phrase_list",
        "keywords": ["you're welcome", "my pleasure", "anytime", "happy to help"],
        "thumbnail_title": "Pare de dizer só You're welcome",
        "thumbnail_highlight": "You're welcome",
        "scenes": [
            {"type": "hook", "args": ["Pare de dizer só \"You're welcome\"", "You're welcome"], "dur": 2.6},
            {"type": "phrase", "args": ["My pleasure!", "o prazer é meu", None], "dur": 3.2},
            {"type": "phrase", "args": ["Anytime!", "sempre que precisar", None], "dur": 3.2},
            {"type": "phrase", "args": ["Happy to help!", "feliz em ajudar", "ótimo no trabalho"], "dur": 3.2},
            {"type": "phrase", "args": ["Don't mention it.", "não há de quê", None], "dur": 3.2},
            {"type": "phrase", "args": ["Of course!", "imagina", "super natural"], "dur": 3.2},
            {"type": "end", "args": ["Qual você mais usa?", "Comenta aqui embaixo"], "dur": 3.0},
        ],
        "caption": (
            "Pare de responder só \"You're welcome\" 😊\n\n"
            "5 jeitos super naturais de dizer \"de nada\" em inglês:\n"
            "✅ My pleasure!\n"
            "✅ Anytime!\n"
            "✅ Happy to help!\n"
            "✅ Don't mention it.\n"
            "✅ Of course!\n\n"
            "Qual é a sua favorita? Comenta aqui 👇 e segue pra uma frase nova por dia."
        ),
        "hashtags": ["#inglês", "#vocabulario", "#aprenderingles", "#speakwithchuck", "#professorchuck"],
    },
    {
        "slug": "borrow_vs_lend_quiz",
        "topic": "Borrow vs Lend quiz",
        "format": "quiz",
        "keywords": ["borrow ou lend", "borrow vs lend", "pegar emprestado"],
        "thumbnail_title": "BORROW ou LEND? Teste rápido",
        "thumbnail_highlight": "BORROW ou LEND?",
        "scenes": [
            {"type": "hook", "args": ["BORROW ou LEND? 85% confunde", "BORROW ou LEND?"], "dur": 2.6},
            {"type": "quiz", "args": ["BORROW ou LEND?", "borrow", "your pen? (Can I...)"], "dur": 4.8},
            {"type": "quiz", "args": ["BORROW ou LEND?", "lend", "me 10 bucks? (Can you...)"], "dur": 4.8},
            {"type": "quiz", "args": ["BORROW ou LEND?", "borrow", "a book from class"], "dur": 4.8},
            {"type": "quiz", "args": ["BORROW ou LEND?", "lend", "him your jacket"], "dur": 4.8},
            {"type": "rule", "args": [[["BORROW", "pegar emprestado"], ["LEND", "dar emprestado"]]], "dur": 4.0},
            {"type": "end", "args": ["Quantas você acertou?", "Comenta de 0 a 4"], "dur": 3.0},
        ],
        "caption": (
            "BORROW ou LEND? Em português é tudo \"emprestar\", mas em inglês não! 🤯\n\n"
            "Regra rápida:\n"
            "📥 BORROW = pegar emprestado\n"
            "📤 LEND = dar emprestado\n\n"
            "Quantas você acertou de 4? Comenta 👇 e segue pra uma frase nova por dia."
        ),
        "hashtags": ["#inglês", "#gramatica", "#quizdeingles", "#aprenderingles", "#professorchuck"],
    },
    {
        "slug": "pronunciation_island_receipt_debt",
        "topic": "Pronunciation: silent letters (island, receipt, debt)",
        "format": "reveal",
        "keywords": ["island", "receipt", "debt", "letras mudas"],
        "thumbnail_title": "3 letras mudas em inglês",
        "thumbnail_highlight": "letras mudas",
        "scenes": [
            {"type": "hook", "args": ["3 palavras com letra muda em inglês", "letra muda"], "dur": 2.6},
            {"type": "reveal", "args": ["island", "IZ-land", "AI-land", "o \"s\" é mudo"], "dur": 4.6},
            {"type": "reveal", "args": ["receipt", "re-SIPT", "ri-SIT", "o \"p\" é mudo"], "dur": 4.6},
            {"type": "reveal", "args": ["debt", "DEBT", "DET", "o \"b\" é mudo"], "dur": 4.6},
            {"type": "end", "args": ["Repete comigo!", "Salva pra treinar"], "dur": 3.0},
        ],
        "caption": (
            "3 palavras em inglês com letra muda que pegam quase todo mundo 🗣️\n\n"
            "🔹 island → AI-land (sem o S)\n"
            "🔹 receipt → ri-SIT (sem o P)\n"
            "🔹 debt → DET (sem o B)\n\n"
            "Qual dessas você falava errado? Comenta 👇 e segue pra uma frase nova por dia."
        ),
        "hashtags": ["#pronuncia", "#inglês", "#aprenderingles", "#inglesparabrasileiros", "#professorchuck"],
    },
    {
        "slug": "alternatives_wait_a_minute",
        "topic": "Alternatives to Wait a minute",
        "format": "phrase_list",
        "keywords": ["wait a minute", "hang on", "hold on", "bear with me"],
        "thumbnail_title": "Pare de dizer só Wait",
        "thumbnail_highlight": "Wait",
        "scenes": [
            {"type": "hook", "args": ["Pare de dizer só \"Wait a minute\"", "Wait a minute"], "dur": 2.6},
            {"type": "phrase", "args": ["Hang on!", "peraí", None], "dur": 3.2},
            {"type": "phrase", "args": ["Hold on a sec.", "só um segundinho", None], "dur": 3.2},
            {"type": "phrase", "args": ["Bear with me.", "tenha paciência comigo", "ótimo no trabalho"], "dur": 3.2},
            {"type": "phrase", "args": ["Give me a second.", "me dá um segundo", None], "dur": 3.2},
            {"type": "phrase", "args": ["Just a moment.", "só um momento", "mais educado"], "dur": 3.2},
            {"type": "end", "args": ["Salva pra usar hoje!", "Uma frase nova por dia"], "dur": 3.0},
        ],
        "caption": (
            "Pare de dizer só \"Wait a minute\" ⏳\n\n"
            "5 jeitos muito mais naturais de pedir um segundo em inglês:\n"
            "✅ Hang on!\n"
            "✅ Hold on a sec.\n"
            "✅ Bear with me.\n"
            "✅ Give me a second.\n"
            "✅ Just a moment.\n\n"
            "Qual você vai usar no trabalho ou no dia a dia? Comenta 👇 e segue pra uma frase nova por dia."
        ),
        "hashtags": ["#inglês", "#vocabulario", "#aprenderingles", "#speakwithchuck", "#professorchuck"],
    },
    {
        "slug": "miss_vs_lose_quiz",
        "topic": "Miss vs Lose quiz",
        "format": "quiz",
        "keywords": ["miss ou lose", "miss vs lose", "missed the bus", "lost my keys"],
        "thumbnail_title": "MISS ou LOSE? Teste rápido",
        "thumbnail_highlight": "MISS ou LOSE?",
        "scenes": [
            {"type": "hook", "args": ["MISS ou LOSE? Quase todo mundo erra", "MISS ou LOSE?"], "dur": 2.6},
            {"type": "quiz", "args": ["MISS ou LOSE?", "missed", "the bus"], "dur": 4.8},
            {"type": "quiz", "args": ["MISS ou LOSE?", "lost", "my keys"], "dur": 4.8},
            {"type": "quiz", "args": ["MISS ou LOSE?", "missed", "the deadline"], "dur": 4.8},
            {"type": "quiz", "args": ["MISS ou LOSE?", "lost", "the game"], "dur": 4.8},
            {"type": "rule", "args": [[["MISS", "transporte, eventos, prazos"], ["LOSE", "objetos, jogos, dinheiro"]]], "dur": 4.0},
            {"type": "end", "args": ["Quantas você acertou?", "Comenta de 0 a 4"], "dur": 3.0},
        ],
        "caption": (
            "MISS ou LOSE? Os dois significam \"perder\", mas não são iguais! 😅\n\n"
            "Regra rápida:\n"
            "🚌 MISS = perder transporte, eventos ou prazos\n"
            "🔑 LOSE = perder objetos, jogos ou dinheiro\n\n"
            "Quantas você acertou de 4? Comenta 👇 e segue pra uma frase nova por dia."
        ),
        "hashtags": ["#inglês", "#gramatica", "#quizdeingles", "#aprenderingles", "#professorchuck"],
    },
]

CURATED_AVATAR_BANK: list[dict[str, Any]] = [
    {
        "slug": "avatar_coffee_shop_order",
        "topic": "How to order coffee naturally in English (instead of I want)",
        "estimated_seconds": 35,
        "thumbnail_title": "Nunca peça café com I want",
        "thumbnail_highlight": "I want",
        "script": (
            "Se você pedir café em inglês dizendo \"I want a coffee\", pode soar meio seco demais! "
            "Nativos quase nunca usam \"I want\" no balcão. "
            "Troque por três jeitos super educados e naturais: "
            "Primeiro: \"Can I get an iced latte, please?\" — o mais comum nos Estados Unidos. "
            "Segundo: \"I'll have a cappuccino, please.\" — perfeito em restaurantes e cafés. "
            "Terceiro: \"Could I have a medium coffee to go?\" — mais educado ainda. "
            "Da próxima vez, testa um desses três! Salva esse vídeo e segue pra uma frase nova por dia."
        ),
    },
    {
        "slug": "avatar_actually_vs_in_fact",
        "topic": "How to sound polite when correcting someone in English",
        "estimated_seconds": 36,
        "thumbnail_title": "Como corrigir alguém com educação",
        "thumbnail_highlight": "com educação",
        "script": (
            "Você precisa corrigir alguém numa reunião em inglês, mas tem medo de parecer grosso? "
            "Em vez de falar \"You're wrong\", use uma dessas três frases que os nativos usam o tempo todo: "
            "Número um: \"Just to clarify, the meeting is at three.\" — só pra esclarecer. "
            "Número dois: \"I think it might actually be Thursday.\" — eu acho que talvez seja quinta. "
            "Número três: \"If I'm not mistaken, we already sent that file.\" — se eu não me engano. "
            "Bem mais leve, né? Comenta qual você usaria no trabalho e segue pra uma frase nova por dia."
        ),
    },
    {
        "slug": "avatar_small_talk_elevator",
        "topic": "3 easy small-talk openers that never feel awkward",
        "estimated_seconds": 34,
        "thumbnail_title": "3 jeitos fáceis de puxar papo",
        "thumbnail_highlight": "puxar papo",
        "script": (
            "Travou na hora de puxar papo em inglês? Relaxa, você só precisa de três frases prontas. "
            "Primeira: \"How's your week going so far?\" — como tá sua semana até agora? "
            "Segunda: \"Any fun plans for the weekend?\" — algum plano legal pro fim de semana? "
            "Terceira: \"Long time no see! What have you been up to?\" — quanto tempo, o que você tem feito? "
            "São leves, naturais e funcionam com qualquer pessoa. "
            "Salva pra não esquecer e segue pra uma frase nova por dia!"
        ),
    },
]


# ---------------------------------------------------------------------------
# LLM integration (Gemini / Anthropic / OpenAI) with strict JSON parsing
# ---------------------------------------------------------------------------
def _detect_llm_provider() -> str | None:
    forced = os.environ.get("LLM_PROVIDER", "").strip().lower()
    if forced:
        return forced
    if os.environ.get("GEMINI_API_KEY"):
        return "gemini"
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    if os.environ.get("OPENAI_API_KEY"):
        return "openai"
    return None


def _extract_json_object(raw: str) -> dict[str, Any]:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError(f"LLM response did not contain a JSON object: {raw[:200]!r}")
    return json.loads(text[start : end + 1])


def _available_llm_providers() -> list[str]:
    forced = env_str("LLM_PROVIDER").lower()
    order: list[str] = []
    if forced:
        order.append(forced)
    for name, key in (
        ("gemini", "GEMINI_API_KEY"),
        ("anthropic", "ANTHROPIC_API_KEY"),
        ("openai", "OPENAI_API_KEY"),
    ):
        if env_str(key) and name not in order:
            order.append(name)
    return order


def _call_single_llm_provider(provider: str, system_prompt: str, user_prompt: str, *, label: str) -> dict[str, Any]:
    if provider == "gemini":
        api_key = env_str("GEMINI_API_KEY")
        model = env_str("LLM_MODEL", "gemini-3.8-flash")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

        def _do_gemini() -> dict[str, Any]:
            resp = requests.post(
                url,
                params={"key": api_key},
                json={
                    "systemInstruction": {"parts": [{"text": system_prompt}]},
                    "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                    "generationConfig": {
                        "temperature": 0.7,
                        "responseMimeType": "application/json",
                    },
                },
                timeout=90,
            )
            resp.raise_for_status()
            data = resp.json()
            text = data["candidates"][0]["content"]["parts"][0]["text"]
            return _extract_json_object(text)

        return retry_twice(_do_gemini, label=label)

    if provider == "anthropic":
        api_key = env_str("ANTHROPIC_API_KEY")
        model = env_str("LLM_MODEL", "claude-sonnet-5-5") if env_str("LLM_PROVIDER").lower() == "anthropic" else "claude-sonnet-5-5"

        def _do_anthropic() -> dict[str, Any]:
            resp = requests.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": model,
                    "max_tokens": 2000,
                    "system": system_prompt,
                    "messages": [{"role": "user", "content": user_prompt}],
                },
                timeout=90,
            )
            resp.raise_for_status()
            data = resp.json()
            text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
            return _extract_json_object(text)

        return retry_twice(_do_anthropic, label=f"{label}.anthropic")

    if provider == "openai":
        api_key = env_str("OPENAI_API_KEY")
        model = env_str("LLM_MODEL", "gpt-4o-mini") if env_str("LLM_PROVIDER").lower() == "openai" else "gpt-4o-mini"

        def _do_openai() -> dict[str, Any]:
            resp = requests.post(
                "https://api.openai.com/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                },
                timeout=90,
            )
            resp.raise_for_status()
            data = resp.json()
            text = data["choices"][0]["message"]["content"]
            return _extract_json_object(text)

        return retry_twice(_do_openai, label=f"{label}.openai")

    raise RuntimeError(f"Unsupported LLM_PROVIDER: {provider!r}")


def call_llm_json(system_prompt: str, user_prompt: str, *, label: str) -> dict[str, Any]:
    """Call configured LLM provider with automatic fallback to backup provider on outage."""
    providers = _available_llm_providers()
    if not providers:
        raise RuntimeError("No LLM API key set (GEMINI_API_KEY, ANTHROPIC_API_KEY, or OPENAI_API_KEY).")

    last_exc: Exception | None = None
    for idx, provider in enumerate(providers):
        try:
            return _call_single_llm_provider(provider, system_prompt, user_prompt, label=label)
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if idx + 1 < len(providers):
                logger.warning(
                    "LLM provider '%s' failed (%s); falling back to '%s'.",
                    provider,
                    exc,
                    providers[idx + 1],
                )
    assert last_exc is not None
    raise last_exc


def seasonal_theme_hint(target_date: date) -> str:
    """Return timely seasonal/real-life topic cues based on target_date (boosting reach like Thanksgiving)."""
    m, d = target_date.month, target_date.day
    if m == 12 and d <= 25:
        return (
            "Late December / Holiday travel & Christmas season: prioritize timely travel/airport, "
            "year-end celebration, family dinner, or high-performing 'Pare de dizer só...' swaps."
        )
    if (m == 12 and d >= 26) or (m == 1 and d <= 15):
        return (
            "New Year & Vacation season: prioritize New Year's resolutions, vacation/travel English, "
            "back-to-work greetings, and 'Pare de dizer só...' conversational swaps."
        )
    if m == 2:
        return "February / Carnival & travel season: prioritize social small-talk, travel, and 'Pare de dizer só...' swaps."
    if m == 11:
        return "November / Thanksgiving & Black Friday season: prioritize gratitude, shopping, and 'Pare de dizer só...' swaps."
    return (
        "Everyday conversational English: prioritize 'Pare de dizer só...' native swaps, "
        "work/travel survival phrases, and quick-hit quizzes."
    )


def _generate_reel_via_llm(
    *,
    target_date: date,
    slot: str,
    desired_format: str,
    perf_summary: dict[str, Any],
    avoid_topics: list[str],
    thumbnail_color: int,
    channels: tuple[str, ...],
) -> ReelPlan:
    system_prompt = (
        "You are the creative director for @speakwithchuck ('Professor Chuck'), creating short "
        "animated English lessons for Brazilian Portuguese (PT-BR) learners. Output ONLY valid JSON."
    )
    user_prompt = json.dumps(
        {
            "task": "Write one complete animated Reel spec for @speakwithchuck.",
            "target_date": target_date.isoformat(),
            "slot": slot,
            "required_format": desired_format,
            "performance_context": perf_summary,
            "growth_strategy": {
                "top_winners": (
                    "'Pare de dizer só...' everyday conversational phrase swaps (How are you = 50 likes/6 comments) "
                    "and timely seasonal packs (Thanksgiving = 23 likes/3 comments) outperform generic grammar by 2-4x."
                ),
                "seasonal_hint": seasonal_theme_hint(target_date),
                "target_pacing": "Aim for 17-24 seconds of spec time (~20-28s rendered at 0.85 speed) for stronger loop and completion rates.",
            },
            "topics_already_used_DO_NOT_REPEAT": avoid_topics,
            "rules": {
                "scene_types": {
                    "hook": "[text, highlight_or_null], dur ~2.6",
                    "phrase": "[english, short_pt_cue_under_25_chars, sub_or_null], dur ~3.2",
                    "reveal": "[word, wrong_guess, right_answer, example], dur ~4.6",
                    "quiz": "[prompt_label, answer, rest_of_sentence], dur ~4.8",
                    "rule": "[[[BIG, small], [BIG, small]]] (exactly 2 rows), dur ~4.0",
                    "end": "[text, sub], dur ~3.0",
                },
                "constraints": [
                    "First scene MUST be hook, last scene MUST be end.",
                    "Total spec duration MUST be between 15 and 30 seconds.",
                    "NO emojis anywhere in scenes or thumbnail_title (Inter font cannot draw emojis).",
                    "PT cues in phrase scenes MUST be <= 25 characters.",
                    "thumbnail_title: PT-BR, <= 6 words, punchy. Do NOT wrap thumbnail_highlight words in quotes.",
                    "caption: PT-BR, emojis OK, ends by inviting a comment or save + 'segue pra uma frase nova por dia'.",
                    "hashtags: 4 to 6 hashtags, MUST include #professorchuck.",
                    "NEVER mention any other platform, app, product name, or URL.",
                ],
            },
            "output_schema": {
                "slug": "snake_case_unique_slug",
                "topic": "Short English/PT description of topic",
                "keywords": ["3 to 5 lowercase deduplication keywords"],
                "thumbnail_title": "Max 6 words PT-BR title",
                "thumbnail_highlight": "1-3 words from thumbnail_title without quotes",
                "scenes": [{"type": "hook", "args": ["...", "..."], "dur": 2.6}],
                "caption": "PT-BR caption without hashtags",
                "hashtags": ["#inglês", "#aprenderingles", "#speakwithchuck", "#professorchuck"],
            },
        },
        ensure_ascii=False,
    )

    raw = call_llm_json(system_prompt, user_prompt, label=f"plan.llm.{slot}")
    short_date = target_date.strftime("%b%d").lower()
    slug = re.sub(r"[^a-z0-9_]+", "_", str(raw["slug"]).lower()).strip("_") or f"reel_{slot.replace(':', '')}"
    reel_name = f"{short_date}_{slug[:28]}"
    return ReelPlan(
        reel_name=reel_name,
        slug=slug,
        topic=str(raw["topic"]),
        format=desired_format,
        slot=slot,
        scheduled_at=f"{target_date.isoformat()}T{slot}:00-03:00",
        channels=list(channels),
        keywords=[str(k) for k in (raw.get("keywords") or [slug])],
        thumbnail_title=str(raw["thumbnail_title"]),
        thumbnail_highlight=raw.get("thumbnail_highlight") or None,
        thumbnail_color=thumbnail_color,
        scenes=list(raw["scenes"]),
        caption=str(raw["caption"]),
        hashtags=[str(h) for h in raw["hashtags"]],
    )


def _pick_from_curated_bank(
    *,
    target_date: date,
    assignment: SlotAssignment,
    desired_format: str,
    used_slugs: set[str],
    used_keywords: set[str],
    buffer_texts: list[str],
    thumbnail_color: int,
) -> ReelPlan:
    # Prefer exact format match first, then any unused format not yet used today
    ordered = [c for c in CURATED_REEL_BANK if c["format"] == desired_format] + [
        c for c in CURATED_REEL_BANK if c["format"] != desired_format
    ]
    for cand in ordered:
        if is_topic_duplicate(
            cand["slug"], cand["topic"], cand["keywords"], used_slugs, used_keywords, buffer_texts
        ):
            continue
        short_date = target_date.strftime("%b%d").lower()
        reel_name = f"{short_date}_{cand['slug'][:28]}"
        return ReelPlan(
            reel_name=reel_name,
            slug=cand["slug"],
            topic=cand["topic"],
            format=cand["format"],
            slot=assignment.slot,
            scheduled_at=assignment.scheduled_at,
            channels=list(assignment.channels),
            keywords=list(cand["keywords"]),
            thumbnail_title=cand["thumbnail_title"],
            thumbnail_highlight=cand["thumbnail_highlight"],
            thumbnail_color=thumbnail_color,
            scenes=[dict(sc) for sc in cand["scenes"]],
            caption=cand["caption"],
            hashtags=list(cand["hashtags"]),
        )
    raise RuntimeError(
        "Exhausted curated offline curriculum bank! Configure GEMINI_API_KEY, ANTHROPIC_API_KEY, "
        "or OPENAI_API_KEY to generate fresh topics via LLM."
    )


def choose_slot_formats(num_slots: int, ranked_formats: list[str]) -> list[str]:
    """Choose distinct formats across slots, favoring top-performing formats (phrase_list > quiz > reveal)."""
    order = [f for f in ranked_formats if f in ("phrase_list", "quiz", "reveal")]
    for fallback in ("phrase_list", "quiz", "reveal"):
        if fallback not in order:
            order.append(fallback)
    # Noon = top format (phrase_list), Evening = #2 format (quiz), etc., never adjacent duplicates
    chosen: list[str] = []
    for idx in range(num_slots):
        chosen.append(order[idx % len(order)])
    return chosen


def plan_avatar_bonus(
    target_date: date,
    *,
    used_slugs: set[str],
    used_keywords: set[str],
    buffer_texts: list[str],
    used_colors: set[int],
    offline: bool = False,
) -> AvatarBonusPlan | None:
    """Step 6: On Mon/Wed/Fri target days, write a 30-40s avatar mini-lesson script + thumbnail."""
    if target_date.weekday() not in AVATAR_BONUS_WEEKDAYS:
        return None

    color = next((c for c in range(6) if c not in used_colors), 5)

    if not offline and _detect_llm_provider():
        raw = call_llm_json(
            "You write 30-40 second spoken English mini-lesson scripts in PT-BR for @speakwithchuck's Gemini avatar. Output JSON only.",
            json.dumps(
                {
                    "task": "Write a 30-40s spoken mini-lesson (~80-100 words) for Professor Chuck to film himself.",
                    "avoid_topics": sorted(list(used_slugs))[:40],
                    "rules": [
                        "Natural conversational PT-BR teaching 2-3 practical English phrases.",
                        "End with a save/comment CTA + 'segue pra uma frase nova por dia'.",
                        "thumbnail_title: PT-BR, <= 6 words, NO emojis, no quotes around highlight words.",
                        "Never mention any other platform, app, or URL.",
                    ],
                    "output_schema": {
                        "slug": "avatar_snake_case",
                        "topic": "Short description",
                        "estimated_seconds": 35,
                        "thumbnail_title": "Max 6 words PT-BR",
                        "thumbnail_highlight": "1-2 words from title",
                        "script": "Exact spoken lines...",
                    },
                },
                ensure_ascii=False,
            ),
            label="plan.llm.avatar_bonus",
        )
        return AvatarBonusPlan(
            slug=str(raw["slug"]),
            topic=str(raw["topic"]),
            estimated_seconds=int(raw.get("estimated_seconds", 35)),
            thumbnail_title=str(raw["thumbnail_title"]),
            thumbnail_highlight=raw.get("thumbnail_highlight") or None,
            thumbnail_color=color,
            script=str(raw["script"]),
        )

    for cand in CURATED_AVATAR_BANK:
        if cand["slug"] not in used_slugs:
            return AvatarBonusPlan(
                slug=cand["slug"],
                topic=cand["topic"],
                estimated_seconds=cand["estimated_seconds"],
                thumbnail_title=cand["thumbnail_title"],
                thumbnail_highlight=cand["thumbnail_highlight"],
                thumbnail_color=color,
                script=cand["script"],
            )
    cand = CURATED_AVATAR_BANK[target_date.toordinal() % len(CURATED_AVATAR_BANK)]
    return AvatarBonusPlan(
        slug=f"{cand['slug']}_{target_date.isoformat()}",
        topic=cand["topic"],
        estimated_seconds=cand["estimated_seconds"],
        thumbnail_title=cand["thumbnail_title"],
        thumbnail_highlight=cand["thumbnail_highlight"],
        thumbnail_color=color,
        script=cand["script"],
    )


def plan_day(
    *,
    target_date: date,
    empty_slots: list[SlotAssignment],
    sent_posts: list[BufferPost],
    existing_buffer_posts: list[BufferPost],
    topics_used_path: Path,
    offline: bool = False,
) -> tuple[list[ReelPlan], AvatarBonusPlan | None, dict[str, Any]]:
    """Plan all needed reels for empty_slots + optional MWF avatar bonus."""
    topics_data = load_topics_used(topics_used_path)
    used_slugs, used_keywords, buffer_texts = collect_used_markers(
        topics_data, existing_buffer_posts + sent_posts
    )
    perf_summary = analyze_performance(sent_posts)
    desired_formats = choose_slot_formats(len(empty_slots), perf_summary["ranked_formats"])

    # Pick distinct thumbnail colors (0..5) seeded smoothly from date ordinal
    color_offset = target_date.toordinal() % 6
    used_colors: set[int] = set()
    planned_reels: list[ReelPlan] = []
    use_llm = (not offline) and (_detect_llm_provider() is not None)

    for idx, assignment in enumerate(empty_slots):
        fmt = desired_formats[idx]
        color = (color_offset + idx * 2) % 6
        while color in used_colors and len(used_colors) < 6:
            color = (color + 1) % 6
        used_colors.add(color)

        if use_llm:
            avoid_list = sorted(used_slugs)[:50]
            plan = _generate_reel_via_llm(
                target_date=target_date,
                slot=assignment.slot,
                desired_format=fmt,
                perf_summary=perf_summary,
                avoid_topics=avoid_list,
                thumbnail_color=color,
                channels=assignment.channels,
            )
            errors = validate_reel_plan(plan)
            if errors or is_topic_duplicate(
                plan.slug, plan.topic, plan.keywords, used_slugs, used_keywords, buffer_texts
            ):
                logger.warning("Initial LLM reel failed validation/dedup (%s); requesting revision.", errors)
                plan = _generate_reel_via_llm(
                    target_date=target_date,
                    slot=assignment.slot,
                    desired_format=fmt,
                    perf_summary=perf_summary,
                    avoid_topics=avoid_list + [plan.slug, plan.topic],
                    thumbnail_color=color,
                    channels=assignment.channels,
                )
                errors = validate_reel_plan(plan)
                if errors:
                    raise ValueError(f"LLM reel still invalid after revision: {errors}")
        else:
            plan = _pick_from_curated_bank(
                target_date=target_date,
                assignment=assignment,
                desired_format=fmt,
                used_slugs=used_slugs,
                used_keywords=used_keywords,
                buffer_texts=buffer_texts,
                thumbnail_color=color,
            )
            errors = validate_reel_plan(plan)
            if errors:
                raise ValueError(f"Curated reel '{plan.slug}' failed validation: {errors}")

        used_slugs.add(_normalize_text(plan.slug))
        used_keywords.add(_normalize_text(plan.topic))
        for kw in plan.keywords:
            used_keywords.add(_normalize_text(kw))
        planned_reels.append(plan)

    avatar_bonus = plan_avatar_bonus(
        target_date,
        used_slugs=used_slugs,
        used_keywords=used_keywords,
        buffer_texts=buffer_texts,
        used_colors=used_colors,
        offline=offline,
    )
    return planned_reels, avatar_bonus, perf_summary
