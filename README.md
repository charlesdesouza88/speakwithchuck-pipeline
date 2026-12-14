# @speakwithchuck Daily Reels Pipeline

Automated daily content pipeline for **@speakwithchuck ("Professor Chuck")**: writes, renders, QA-checks, hosts, and creates scheduled Buffer drafts for short 9:16 animated English lessons (hooks & captions in PT-BR, English taught on screen).

---

## Posting Schedule (`America/Sao_Paulo`, UTC-3)

| Slot | Instagram Reels (`6b06e93d8541f09ecb9d41b6`) | TikTok (`6b06e9738541f09ecb9d4330`) |
|---|---|---|
| **12:00** | Noon reel (e.g. phrase list) | — |
| **19:00** | Evening reel (different topic & format, e.g. quiz/reveal) | Same reel as IG 19:00 |

- **Buffer free-plan cap (10 queued posts/channel):** the daily job fills **only today + 2** (day after tomorrow) and refuses dates beyond `today + 2`.
- **Approval guardrail:** posts are **never** published automatically. Every post is created as a **scheduled draft** (`schedule_draft`) — falling back to a plain `draft` (with intended time logged) if `schedule_draft` fails.
- **Idempotency:** Step 0 inspects both Buffer's queue and drafts and fills only empty slots. Re-running a completed day exits quietly with zero duplicates.
- **Retry guardrail:** any external call (LLM, host upload, Buffer API, notifications) is tried at most **2 times**; on a second failure the pipeline stops immediately and notifies Chuck.
- **Mon / Wed / Fri Avatar Bonus:** writes a 30–40 s spoken mini-lesson script in `content_log.md` marked *"optional — film to replace the 19:00 reel"* and renders its thumbnail PNG (never substitutes TTS or a generic avatar).

---

## Repository Layout

```text
kit/
  render2.py         # 9:16 animated video + synth music/SFX renderer (uses REELS_OUT, INTER_FONT_DIR, REEL_SPEED=0.85)
  thumb.py           # Thumbnail PNG generator + 4-frame cover baker
  assets/face.png    # Professor Chuck's avatar (always used via `-`)
pipeline/
  config.py          # Timezone, Buffer IDs, paths, retry_twice guardrail
  buffer_client.py   # Swappable Buffer client (GraphQL API, Zapier webhooks, dry-run)
  plan.py            # Performance learning, topic dedup, LLM copywriting, spec validator, MWF avatar bonus
  render.py          # Subprocess wrapper for kit/render2.py and kit/thumb.py
  qa.py              # ffprobe checks, contact sheet extraction, programmatic & LLM vision QA, auto-repair
  host.py            # Public MP4 uploader (S3 / Cloudflare R2 or Cloudinary) + HTTP 200 verification
  log.py             # Running Markdown content_log.md + data/topics_used.json persistence
  notify.py          # Short Telegram or SMTP Email notification with thumbnail attachments
  runner.py          # Steps 0-7 orchestrator
  cli.py             # CLI (`python -m pipeline ...`)
data/
  topics_used.json   # Source of truth for all previously posted/queued/drafted topics
examples/            # Real reference specs & thumbnails
fonts/inter/         # Static Inter OTF fonts (Black, Bold, SemiBold, Medium, Regular, ExtraBold)
tests/               # Automated unit tests
.github/workflows/
  daily-reels.yml    # Scheduled daily run at 08:40 America/Sao_Paulo (11:40 UTC)
Dockerfile           # Reproducible image with Python 3.12, ffmpeg, and Inter OTF fonts
```

---

## Setup

### Option 1: Local Python (macOS / Linux)

Requirements: Python 3.11+, `ffmpeg` + `ffprobe`, and static **Inter** OTF fonts (`fonts/inter/` is included, or set `INTER_FONT_DIR`).

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env with your secrets (never commit .env)
```

### Option 2: Docker (recommended for reproducible rendering)

```bash
docker build -t speakwithchuck-pipeline .

# Dry run for today + 2:
docker run --rm -v "$(pwd)/out:/app/out" -v "$(pwd)/thumbs:/app/thumbs" -v "$(pwd)/work:/app/work" \
  speakwithchuck-pipeline run --dry-run

# Live run with env file:
docker run --rm --env-file .env \
  -v "$(pwd)/data:/app/data" -v "$(pwd)/content_log.md:/app/content_log.md" \
  speakwithchuck-pipeline run
```

---

## Required Secrets & Environment Variables

Store secrets in `.env` locally or in **GitHub Repository Settings → Secrets and variables → Actions** (never in code).

| Group | Variables | Notes |
|---|---|---|
| **LLM (Copywriting & QA Vision)** | `GEMINI_API_KEY` *(or `ANTHROPIC_API_KEY` / `OPENAI_API_KEY`)* | Optional: `LLM_PROVIDER`, `LLM_MODEL`, `QA_VISION_MODEL`. Omit for offline curated bank in `--dry-run`. |
| **Buffer (choose A or B)** | **A (Official GraphQL API):** `BUFFER_API_KEY`<br>**B (Zapier Webhook):** `ZAPIER_BUFFER_CREATE_WEBHOOK`, `ZAPIER_BUFFER_READ_WEBHOOK` *(optional)*, `ZAPIER_WEBHOOK_SECRET` *(optional)* | Pre-configured defaults: `BUFFER_ORG_ID=6b06dbcefcfcd9b982ecdeca`, `BUFFER_IG_CHANNEL_ID=6b06e93d8541f09ecb9d41b6`, `BUFFER_TT_CHANNEL_ID=6b06e9738541f09ecb9d4330`. |
| **Public MP4 Host (choose A or B)** | **A (S3 / Cloudflare R2):** `S3_BUCKET`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_PUBLIC_BASE_URL` *(+ `S3_ENDPOINT_URL`, `S3_REGION=auto` for R2)*<br>**B (Cloudinary):** `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, `CLOUDINARY_API_SECRET` | Buffer requires a direct public HTTPS GET URL for `_cover.mp4`. |
| **Notifications (choose A or B)** | **A (Telegram):** `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`<br>**B (SMTP Email):** `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `NOTIFY_EMAIL_FROM`, `NOTIFY_EMAIL_TO` | Notifies Chuck only when drafts were added (with thumbnail PNGs attached) or on double failure. |

### Buffer Integration Note (Verified)

Both paths live behind [`pipeline/buffer_client.py`](pipeline/buffer_client.py):

1. **Zapier's Buffer app (`BufferCLIAPI`)** is verified connected for organization `6b06dbcefcfcd9b982ecdeca` (IG `6b06e93d8541f09ecb9d41b6` and TikTok `6b06e9738541f09ecb9d4330`), supporting `"Add to Queue"` with `method: "schedule_draft"` (fallback `"draft"`), `attachment: "video"`, `scheduling_type: "direct"`, and IG `ig_post_type: "reels"` + `ig_share_to_feed: true`. Point `ZAPIER_BUFFER_CREATE_WEBHOOK` to a Zapier Catch Hook → Buffer "Add to Queue" Zap mapping those exact JSON keys.
2. **Buffer Official GraphQL API (`https://api.buffer.com`)**: if your Buffer account has a personal API key (`BUFFER_API_KEY`), set it and `buffer_client` automatically uses `posts` + `createPost` with `saveToDraft: true`.

---

## Usage

### Daily Run (default: fills `today + 2` at `12:00,19:00`)

```bash
python -m pipeline run
```

### Dry Run (renders, runs full QA, prints Buffer payloads without uploading or posting)

```bash
python -m pipeline run --date 2026-12-15 --dry-run
```

### Catch-Up Day Mode (`--slots`)

If posting stopped for a few days and Chuck wants 5 posts in one day:

```bash
python -m pipeline run \
  --date 2026-12-15 \
  --slots 12:00,13:45,15:30,17:15,19:00
```

You can also trigger this directly from GitHub Actions via **Actions → Daily @speakwithchuck Reels Pipeline → Run workflow**, filling in `date` and `slots`.

### Running Individual Steps by Hand

Every pipeline stage can be invoked independently:

```bash
# Step 0: Check Buffer queue/drafts and empty slots
python -m pipeline check --date 2026-12-15 --dry-run

# Steps 1-2: Plan topics, specs, captions, and MWF avatar script
python -m pipeline plan --date 2026-12-15 --dry-run -o plan.json

# Step 3: Render MP4 + thumbnail + cover-baked MP4 from any spec JSON
python -m pipeline render \
  --spec examples/spec_dec14_yes.json \
  --title "Pare de dizer só Yes" \
  --highlight "Yes" \
  --color 2

# Step 4: Run ffprobe + contact-sheet QA gate
python -m pipeline qa --video out/dec14_yes_cover.mp4 --thumb thumbs/dec14_yes.png

# Step 5a: Upload _cover.mp4 to public storage
python -m pipeline host --file out/dec14_yes_cover.mp4

# Step 5b: Create a single Buffer scheduled draft
python -m pipeline schedule \
  --channel instagram \
  --date 2026-12-15 \
  --slot 12:00 \
  --video-url https://your-cdn/reels/dec14_yes_cover.mp4 \
  --caption-file caption.txt

# Bonus: 1-command avatar intro polish (buzz cleanup + muted-viewer hook pill + stitch + cover + QA)
python -m pipeline polish-avatar \
  --intro my_avatar_intro.mp4 \
  --spec examples/spec_superlatives_quiz.json \
  --title "Superlativos em inglês: Teste rápido" \
  --highlight "Superlativos" \
  --color 2
```

---

## Scheduler Setup

- **GitHub Actions (included):** [`.github/workflows/daily-reels.yml`](.github/workflows/daily-reels.yml) runs automatically every day at `40 11 * * *` UTC (**08:40 America/Sao_Paulo**), commits updated `data/topics_used.json` and `content_log.md`, and uploads thumbnails + QA contact sheets as workflow artifacts.
- **Local / VPS Cron:** see [`crontab.example`](crontab.example).

---

## How Chuck Approves Drafts in Buffer

1. When the daily job adds drafts, Chuck receives a short Telegram or email message listing each slot + topic with the thumbnail PNGs attached:
   > *- 2026-12-15 12:00 (IG): Alternatives to Thank you*
   > *- 2026-12-15 19:00 (IG + TikTok): For vs Since (time expressions) quiz*
   > *Approve them in Buffer → Drafts.*
2. Open **Buffer → Publishing → Drafts** for Instagram (`@speakwithchuck`) and TikTok (`@speakwithchuck`).
3. Preview each scheduled draft (the baked cover frame appears automatically as the thumbnail; verify caption & scheduled `-03:00` time).
4. Click **Approve** / **Add to Queue** (if a draft fell back to plain draft, set the intended time shown in the notification/content log).
5. On **Monday, Wednesday, or Friday**, optionally check `content_log.md` for the 30–40 s **Avatar Mini-Lesson** script + pre-rendered thumbnail PNG to film with Chuck's Gemini avatar and swap in for the 19:00 reel.

---

## Running Tests

```bash
pytest -v
```
