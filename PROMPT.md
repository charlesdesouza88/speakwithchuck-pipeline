# Build: @speakwithchuck daily Reels pipeline

You are taking over an automated content pipeline for **@speakwithchuck ("Professor Chuck")**: short animated English lessons for Brazilian learners, posted to Instagram Reels and TikTok. The hooks and captions are in Portuguese (PT-BR), and the content taught is English.

Everything needed to render videos is in this folder:

```
kit/render2.py        # renders a 9:16 animated reel (video + synthesized music + SFX) from a JSON spec
kit/thumb.py          # renders the thumbnail/cover PNG and bakes it into the first frames of the video
kit/assets/face.png   # Chuck's avatar (relaxed closed-mouth smile). Always use it on thumbnails.
examples/spec_*.json  # real specs that were posted
examples/*.png        # real thumbnails, which show the expected look
```

Your job: turn this into a reliable daily pipeline that writes, renders, checks, hosts and schedules the reels. Build it in a git repo, with every step runnable both by hand and by a scheduler.

---

## 1. Posting schedule (America/Sao_Paulo, UTC-3)

| Platform | Slots per day |
|---|---|
| Instagram Reels | 12:00 and 19:00 |
| TikTok | 19:00 (the same reel as Instagram 19:00) |

- Each day has **2 reels**: the noon reel goes to Instagram only, and the evening reel goes to Instagram and TikTok.
- The noon and evening reels must cover **different topics** and should use **different formats**, for example a phrase list at noon and a quiz or reveal in the evening.
- Scheduling tool: **Buffer** (free plan, which allows max **10 queued posts per channel**). Because of that cap, the job runs **daily and fills only the day after tomorrow** (today + 2). Never schedule further ahead.
- **Catch-up mode:** if posting stopped for some days, Chuck may ask for extra posts on one day (for example 5 in a day at 12:00, 13:45, 15:30, 17:15 and 19:00). Support a `--slots` override.

### Buffer IDs
- Organization: `6b06dbcefcfcd9b982ecdeca`
- Instagram channel (speakwithchuck): `6b06e93d8541f09ecb9d41b6`
- TikTok channel (speakwithchuck): `6b06e9738541f09ecb9d4330`

The previous automation reached Buffer through **Zapier's Buffer app** ("Add to Queue" action, plus the "New Queue Item", "New Draft Item" and "New Sent Item" triggers). Use Buffer's official API if your account has access. Otherwise, call a Zapier webhook or Zap that wraps the same actions. Verify which option works before building on it, and keep the integration behind one small module (`buffer_client`) so it can be swapped.

Fields the post needs:
- Video attachment (a **public URL** to the MP4).
- Text = caption + hashtags.
- Scheduled time, as ISO 8601 with `-03:00`.
- Scheduling type `direct` (auto-publish, not a reminder).
- Instagram also needs post type **reels** and **share to feed = true**.
- Method: create as a **scheduled draft** (Buffer "schedule_draft"), so Chuck approves it in Buffer → Drafts. If that fails, save a plain draft and log the intended time.

---

## 2. Daily job (runs once a day)

**Step 0: check what's there.** Read the Buffer queue **and** the drafts for both channels. For the target day (today + 2), find which slots are empty (IG 12:00, IG 19:00, TikTok 19:00). Fill only the empty ones. If all are filled, exit quietly.

**Step 1: learn.** Read sent posts for both channels with their stats (likes, comments, views). Favor the topics and formats that performed best. **Never repeat a topic** that was already posted, queued or drafted. Keep a `topics_used.json` (or a DB table) as the source of truth.

What has performed best so far:

| Reel | Likes | Comments |
|---|---|---|
| Alternatives to "How are you?" (phrase list) | 50 | 6 |
| Thanksgiving thanks phrases | 23 | 3 |
| Ways to say tired; pronunciation (comfortable/vegetable/Wednesday) | 15 each | 2 each |
| Make vs do quiz | 12 | 2 |

So "Pare de dizer só…" phrase lists perform best, followed by quizzes.

Topics already used (do not repeat): "I'm agree"; ways to say tired; actually vs atualmente; false friends (pretend/push/parents; library/college/exquisite; realize/eventually/lunch); "What are you up to this weekend?"; make vs do; pronunciation of comfortable/vegetable/Wednesday; alternatives to How are you / OK / Bye / Very good / I don't know / Yes; Thanksgiving thanks phrases; Black Friday shopping phrases; 3 common Brazilian mistakes (I have 30 years / I'm with hunger / I'm with cold); say vs tell; in vs on (time words).

**Step 2: write** each needed reel:
- On-screen hook (PT-BR), the cards (see the spec format below) and an end card.
- **Thumbnail title**: PT-BR, max ~6 words, punchy, plus the word(s) to highlight.
- **Caption**: PT-BR, emojis OK. It ends by inviting a comment or save, plus "segue pra uma frase nova por dia".
- **Hashtags**: 4–6, always including `#professorchuck`. Common ones: #inglês #aprenderingles #inglesparabrasileiros #speakwithchuck #vocabulario #gramatica #quizdeingles #falsoscognatos #pronuncia.
- Never mention the name or URL of any other platform or product.
- Append everything to a running **content log** (Markdown file or doc) under a heading with the date.

**Step 3: render** (section 3).

**Step 4: QA** (section 4).

**Step 5: host and schedule.** Upload the final MP4 to a public host (S3, Cloudflare R2, Cloudinary or similar, with a public GET URL). Then create the Buffer posts: noon reel → Instagram at `<date>T12:00:00-03:00`; evening reel → Instagram **and** TikTok at `<date>T19:00:00-03:00`.

**Step 6: avatar bonus.** On Monday, Wednesday and Friday target days, also write a 30–40 s **avatar mini-lesson script**: the exact lines Chuck's Gemini avatar will speak, plus a thumbnail title. Put it in the content log marked "optional — film to replace the 19:00 reel", and render its thumbnail PNG. **Never** substitute TTS or a generic avatar. Chuck films these himself.

**Step 7: notify** Chuck only when drafts were added: one line per draft (day, time, topic), the thumbnails attached, and "Approve them in Buffer → Drafts." Keep it short. Use email, Telegram or whatever channel he picks.

---

## 3. Rendering (use the kit as-is)

Requirements: Python 3, Pillow, numpy, ffmpeg, and the **Inter** font family (OTF files: Inter-Black, Inter-Bold, Inter-SemiBold…).

**Fix first:** `render2.py` has hardcoded paths. Make them env vars with sensible defaults:
- `OUT = "/home/claude/reels/out"` → `REELS_OUT`
- `FD = "/usr/share/fonts/opentype/inter/"` → `INTER_FONT_DIR`

Leave everything else alone. In particular, **do not change `REEL_SPEED` (0.85)**. It was Chuck's choice, and it makes the final video about 18% longer than the spec durations.

### Spec format
```json
{"reel_name": [{"type": "...", "args": [...], "dur": seconds}, ...]}
```
| type | args | typical dur |
|---|---|---|
| `hook` | `[text, highlight_or_null]` | 2.6 |
| `phrase` | `[english, short_pt_cue, sub_or_null]` | 3.2 |
| `reveal` | `[word, wrong_guess, right_answer, example]` | 4.6 |
| `quiz` | `[prompt_label, answer, rest_of_sentence]` (shows `____ rest`, then the answer) | 4.8 |
| `rule` | `[[[BIG, small], [BIG, small]]]` (exactly 2 rows) | 4.0 |
| `end` | `[text, sub]` | 3.0 |

Rules:
- Hook first, end card last.
- **15–30 s total of spec time**, which comes out to about 18–35 s rendered.
- PT cues under ~25 characters. **No emojis in rendered text** (Inter can't draw them).

Render with `python3 kit/render2.py spec.json`, which writes `<OUT>/<reel_name>.mp4`.

### Thumbnail and cover (required for every reel)
```
python3 kit/thumb.py make "<thumbnail title>" "<highlight or ->" - thumbs/<name>.png <color 0-5>
python3 kit/thumb.py cover thumbs/<name>.png out/<name>.mp4 out/<name>_cover.mp4
```
- Arguments for `make`, in order: the title, the highlight word(s) or `-`, the face source, the output path, the color.
- Passing `-` as the face source uses `kit/assets/face.png`. Always use it.
- **Use a different color (0–5) for each reel.**
- `cover` puts the thumbnail in the first 4 frames so Instagram and TikTok pick it as the cover. **Upload the `_cover.mp4`**, not the raw render.

---

## 4. QA gate (must pass before upload)
- `ffprobe`: duration 15–40 s, 1080×1920, 30 fps, H.264 + AAC.
- Extract the thumbnail plus 2–3 frames (for example 0.05 s, ~5 s, ~13 s) into a contact sheet. Check that no text is clipped or overflowing, that the highlight renders, and that the face is present.
- Ideally, an LLM vision check on the contact sheet, with a pass/fail and a reason.
- If QA fails, fix the spec (shorter text, fewer words) and re-render. Do not upload a failing reel.

---

## 5. Deliverables
1. A repo with `pipeline/` modules: `plan` (topic selection + copywriting via LLM), `render`, `qa`, `host`, `buffer_client`, `log`, `notify`.
2. A CLI: `python -m pipeline run --date YYYY-MM-DD [--slots 12:00,19:00] [--dry-run]`.
3. A daily scheduler: cron or a GitHub Actions workflow running at ~08:40 São Paulo time, with secrets in env vars or the secret store, never in code.
4. A Dockerfile with ffmpeg + Inter fonts so rendering is reproducible.
5. A README covering setup, required secrets (LLM key, storage keys, Buffer/Zapier credentials), how to do a catch-up day, and how to approve drafts.
6. A dry run that renders one noon reel and one evening reel for tomorrow + 1 and prints the Buffer payloads without posting.

## 6. Guardrails
- Never post without Chuck's approval. Create drafts; he approves in Buffer.
- Respect the 10-post Buffer cap; only ever fill today + 2.
- Idempotent: re-running a day must not create duplicates (check the queue and drafts first).
- If any external call fails twice, stop and notify Chuck with the error. Do not keep retrying.
