# CuteBot — Product Spec (source of truth)

> This document is the **single source of truth** for CuteBot's scope, architecture,
> and roadmap. Code and other docs defer to it. Keep it current; when scope changes,
> change it here first.

## 1. Problem & product

Small brands need a steady, on-brand social presence but can't staff a copywriter or
a daily posting habit. CuteBot is an **autonomous background pipeline** that drafts
on-brand posts, gets a one-tap human approval, queues the approved ones, and
publishes them on a fixed schedule — learning from every approve/reject.

**Co-equal principles:**
- **Human-in-the-loop, always.** Nothing publishes without explicit approval.
- **The human owns schedule & quality.** CuteBot proposes; the human disposes.
- **It learns.** Every decision is feedback that improves future generations.
- **Transparent.** Every post says — cutely — that CuteBot wrote it. AI disclosure is
  non-negotiable (see §7).
- **Hebrew-first, bilingual.** Every post is written in Hebrew (primary) and English;
  excellent Hebrew is a hard requirement. Language preferences are config-driven and
  will be changeable later.

> Untriaged ideas do not live in this spec — drop them in the **Backlog** section of
> `ROADMAP.md`; they graduate into milestones from there.

## 2. The four-stage cycle

| Stage | Trigger | Module | Output |
|-------|---------|--------|--------|
| 1. Generate | `GENERATION_CRON` (default 9am daily) | `app/pipeline/generate.py` | N `Post` rows, status `suggested` — each starts from a stock image, then a caption written to match it; up to half are anchored (M12): the post is about an owner idea or date, on the photo that fits it best |
| 2. Review | immediately after generation | `app/pipeline/review.py` + `app/notifier/` (+ the mini app, M13) | each post DM'd with Approve / Keep / Fix / Almost / Reject (and 📑 Carousel); the same verdicts in the mini app's Today tab; `Feedback` row on decision |
| 3. Queue | on Approve | `app/pipeline/queue.py` | post moves to status `approved`, ordered in queue |
| 4. Publish | each slot in `POSTING_SLOTS` | `app/pipeline/publish.py` + `app/publishers/` | front-of-queue post → all networks; status `published` |

### Post lifecycle (status state machine)

```
suggested ──approve──▶ approved ──slot reached──▶ publishing ──ok──▶ published
    │  │                 ▲  │                           │
    │  └──keep──▶ kept ──┘  └──anchor date passed──┐    └──error──▶ failed
    ├──reject / almost──▶ rejected                 │
    └──older than expire_days / date passed──▶ expired ◀┘
```

Every verdict writes a `Feedback` row (the training signal). `kept` (M9) is a terminal
"good post, learning only" status — never queued, never published; promoting it goes
through the normal approve transition, so the approval gate keeps one door. `almost` is a
*decision*, not a status: the post ends `rejected` and a retry is a new `suggested` post
on the same image (`Post.retry_of`). In **learning mode** (`/mode learning`) ✅ is
recorded as Keep and publishing is refused at the review/publish doors, not only by
pausing jobs. `expired` (M12) is terminal and is not a verdict: the daily job expires
`suggested` posts older than the brand's `expire_days` (default 7, `never` in `/schedule`),
and a post whose anchor date has passed is expired from the queue with a DM. No `Feedback`
row is written, its photo returns to the pool, and a tap on its old card answers "Expired".

### Anchors (M12)

An anchor is what a post must be about. `/idea <text>`, or a photo/album sent with a
caption (tied to that photo), makes an `idea`; `/date YYYY-MM-DD <text>` stores a yearly
brand `date`; a ✅ on a calendar card makes a `holiday` anchor for one occurrence. The
calendar is opt-in (`/schedule`): the daily job asks a week before each Israeli holiday
(`pyluach`, festivals only, Israel rules) and each brand date — `✅ 1 · ✅ 2 · ❌ · 🚫 never`,
each event once a year. Each batch takes the due anchors (dated ones 3–10 days ahead, then
ideas, oldest first), at most `ceil(size / 2)`; each gets the photo it came with or the photo
whose stored vision description the model picks (`stock.pick_for_anchor`); an anchor no
photo fits waits and the generation DM names it. The caption prompt gets an `<anchor>`
block (unanchored prompts are unchanged) and the review card a `💡 …` / `🕎 … · Dec 25`
line. An anchor is spent when `uses_left` of its posts are approved or kept, counted like
image refs (a rejected post gives it back, a 🔁 retry keeps it). A dated post publishes
only from 3 days before its date to the date (`SCHEDULE_TZ`). `/stock` lists the anchors
with a 🗑 each.

### Text carousel (CUT-87)

A post can go out as a **text carousel**: 3–6 slides of the same photo (cropped to 4:5,
1080×1350), each carrying one or two Hebrew lines on a dark band at the bottom with an
`n/N` marker (`render.render_slide`: bundled Heebo, `python-bidi`). The card's `📑 Carousel`
button makes one text call (`llm.carousel_text` → `CarouselText`: slides ≤ 70 chars, a
Hebrew and an English hook), stores it on `Post.carousel`, sets `Post.format =
text_carousel` and sends the slides as an album; `🖼 Single` switches back. The captions are
never touched. A carousel's caption is the two hooks plus the disclaimer. Slides are
rendered on request at `GET /media/slide/{post_id}/{n}` (approved/publishing/published posts
only); Instagram gets one `is_carousel_item` container per slide (`Post.ig_children`,
committed one by one so a resume reuses them), then a `CAROUSEL` container, then publish.

### Mini app (M13)

The owner's second surface next to the chat: a Telegram Mini App at `/app` (static page in
`app/static/`, vanilla JS, Hebrew-first RTL, Telegram theme colours), opened from the bot's
menu button. The chat keeps the suggestion cards, one-tap verdicts and alerts; the app
covers the console:

- **Today** — open suggestions and failed posts; ✅ 📚 ✏️ 🤏 🔁 ❌ with the chat's reason chips.
- **Calendar** — the next 14 days: the queue with each post's projected slot
  (`queue.project`, which replays the posting tick), dated anchors, holidays (calendar on),
  failed posts; ↑ ↓ ▶ ✕ per post.
- **Library** — photo grid with filters, multi-select ban/delete, upload from the phone, the
  Drive link and sync, ideas & dates.
- **Brand** — brand text editor, `/distill` proposal as a diff (accept/discard whole),
  settings (post times, generation time, expiry, calendar, learning/live), 30-day insight.

`/api/*` (`app/api.py`) is a thin JSON layer over the same module functions the chat calls.
**Auth:** inside Telegram, `Authorization: tma <initData>` (HMAC with the bot token, ≤ 24 h
old); on a desktop browser the Telegram Login Widget posts to `/api/login`, which sets a
30-day HttpOnly/Secure/SameSite=Lax cookie signed with `APP_COOKIE_SECRET`
(`app/webauth.py`). Either way the Telegram user id must be a brand's owner chat, else 401.

## 3. Architecture

A **single in-process FastAPI app** hosts both the HTTP surface (health, Telegram
webhook) and the **APScheduler** jobs (generation + posting slots). No Redis, no
external worker in v1 — the scheduler runs in the app process.

```
                ┌──────────────────────── FastAPI app ───────────────────────┐
                │                                                             │
  cron 9am ────▶│  generate.py ──▶ llm.py (LiteLLM→Claude) ──▶ Post(suggested)│
                │       │                                                     │
                │       ▼                                                     │
                │  review.py ──▶ notifier/telegram.py ──DM──▶  📱 you         │
                │                         ▲  Approve/Reject callback          │
   webhook ─────▶  /telegram/webhook ─────┘                                   │
                │       │                                                     │
                │       ▼                                                     │
                │  queue.py (Post: approved, ordered)                         │
                │       │                                                     │
  cron slots ──▶│  publish.py ──▶ publishers/{instagram,tiktok,x}.py ──▶ 🌐  │
                └─────────────────────────────────────────────────────────────┘
                                   │
                              PostgreSQL (async SQLAlchemy)
```

### Key design decisions
- **Single LLM agent, provider-agnostic.** All model calls go through `app/llm.py`,
  which wraps LiteLLM. Model is set by `DEFAULT_LLM_MODEL` (default `anthropic/claude-opus-5-5`,
  chosen by the native-Hebrew eval — DEV_GUIDELINES "Model decision"). Switching
  providers is a one-env-var change.
- **Notifier is an interface.** `app/notifier/base.py` defines `Notifier`; Telegram is
  the first adapter. Discord/Slack are drop-in future adapters.
- **Publishers are interfaces.** `app/publishers/base.py` defines `Publisher`; each
  network is an adapter. **Instagram is live** (Graph API, since 2026-10-05); TikTok
  and X are still logging stubs.
- **Structured data over parsing.** The LLM returns structured post objects (Hebrew +
  English caption + visual concept + rationale), validated by a Pydantic schema — never
  free-text parsing.
- **Bilingual, Hebrew-first — stored as separate fields.** Generation produces
  `caption_he` (primary) and `caption_en`, never one merged blob. Hebrew quality is a
  hard gate. The language set is config-driven (default `he` primary + `en`); changing
  the primary/preferences is deferred to the roadmap, but the seam exists from day one.
- **AI disclosure, enforced in code.** Every post carries a short, cute disclaimer that
  CuteBot wrote it. It is appended automatically — at review *and* at publish — from a
  configurable template, never left to the model to remember, so the guarantee can't
  regress. (See §7.)
- **Image-first generation — visuals come from an owner-provided stock library, no image
  generation (v1).** CuteBot does not synthesize images. The owner supplies a stock of
  images; generation is **image-first**: it picks an image from the stock and then writes
  the caption to match *that* image — never the reverse (we do not write a caption and
  then hunt for a fitting image). Captioning is **vision-based** — the chosen image is
  passed to Claude (multimodal), so the caption is grounded in what the model actually
  sees. `visual_concept` describes the chosen image and grounds the caption. AI image generation is **deferred for the foreseeable future** (roadmap
  §8.B). The publish path therefore attaches an existing file, never a generated one.
- **Stock library: the folder is the store, `stock_images` is the record (M11).** Files live
  under `STOCK_IMAGES_DIR/<stock_prefix>/` on the Railway volume; `image_ref` stays an opaque
  key, so moving to object storage later is contained in `app/stock.py`. Three ways in, all
  through `stock.register` (SHA-256 duplicate skip, HEIC/HEIF converted to JPEG): a Telegram
  photo, file (the original, up to Telegram's 20 MB bot limit) or album (one reply per album);
  a shared **Google Drive folder** (`app/drive.py`: one service account, the owner shares a
  folder and sends `/drive <link>`; pulled nightly after generation and on `/sync`); or a file
  dropped on the volume (`manual`). Write-back: a published image's Drive file moves to
  `posted/`, a banned one to `banned/` (re-parenting only, so the owner can drag it back).
  `/stock › Browse` pages ten thumbnails with used-count and 🚫 ban / 🗑 delete; delete moves
  the file to `stock/.trash/`, emptied after 30 days. The home card warns above 80 % volume use.

## 4. Data model (`app/models.py`)

- **Brand** (M10) — `id, name, telegram_chat_id (unique), brand_text, brand_text_prev,
  stock_prefix, drive_folder_id, drive_synced_at, created_at, updated_at` — the tenant
  (the two `drive_*` columns are M11: the linked Google Drive folder and its last sync). Post, Batch, Feedback, BannedImage and
  Setting each carry a NOT NULL `brand_id`; a Telegram chat resolves to its brand
  (`app/brands.py`) and unknown chats are ignored. One bot, one schedule per process until M13.
- **Post** — `id, brand_id, image_ref, caption_he, caption_en, visual_concept, rationale, status,
  created_at, decided_at, published_at, queue_position, source_batch_id, retry_of, anchor_id,
  format, carousel, ig_container_id, ig_media_id, ig_children, tokens_in, tokens_out,
  cost_usd` (`format` = `single|text_carousel` and `carousel` = `{slides, hook_he, hook_en}`
  since CUT-87; the last three null when the provider reported no usage or the model has no price). `image_ref` is
  chosen **first** — it points at the selected stock image (a path/key into the owner's
  stock library) — and `caption_he` (primary) / `caption_en` / `visual_concept` are then
  written to match it. The AI-disclosure line is **not** stored per row; it's composed
  from the configured template at review/publish time so one edit updates every post.
  Image *generation* is out of scope (see §3, §8.B).
- **Feedback** — `id, post_id, decision (approve|reject|almost), reason, edit_lang,
  edit_before, edit_after, created_at` — the training signal. `reason` is the one-tap
  reject chip; the `edit_*` triple records an owner correction (✏️ Fix), the strongest
  signal. `app/learning.py` turns this table into the context fed to every caption.
- **Batch** — `id, brand_id, created_at, brand_snapshot, model, size, cost_usd` — provenance
  for a generation run; `cost_usd` sums its posts.
- **BannedImage** — `brand_id, image_ref, banned_at` (key: brand + image) — stock images retired from future batches
  (🚫 Ban image); the file stays on disk.
- **StockImage** (`stock_images`, M11) — `brand_id, image_ref` (key), `source`
  (`telegram|app|drive|manual`), `source_id` (Telegram or Drive file id), `sha256`, `imported_at`,
  `deleted_at`, `description`, `described_at` — provenance of one stock file; index on
  (`brand_id`, `sha256`) for the duplicate skip. `description` (M12) is one vision sentence,
  written when a Telegram upload is imported and by the nightly `describe-stock` job (≤ 50
  per run), used to match anchors to photos. A ban stays a `BannedImage`; used-count and last-used are computed from posts.
- **Anchor** (`anchors`, M12) — `id, brand_id, kind (idea|date|holiday), text, event_date,
  image_ref, uses_left, created_at, deleted_at` — what a post must be about (§2 Anchors);
  `Post.anchor_id` links a post to it. Soft-deleted from `/stock`.
- **Setting** (`settings`) — `brand_id, key, value, updated_at` — runtime preferences the bot can
  change: `mode` (`live`|`learning`), `generation_cron`, `posting_slots`, `expire_days`
  (M12: `3`…`never`, default 7), `calendar` (`on`|`off`, default off),
  `calendar_never:<event>` and `calendar_asked:<event>` (year last asked). A missing row
  falls back to the env default (`app/prefs.py`).

## 5. Stack

- Python 3.12, FastAPI, async SQLAlchemy 2.x, Pydantic v2 / pydantic-settings
- APScheduler (in-process)
- LiteLLM (Claude default)
- httpx (Telegram Bot API + publisher HTTP)
- PostgreSQL (SQLite for local/test)
- ruff + mypy + pytest

## 6. Configuration

All via env (`app/config.py`, `pydantic-settings`). See `env.example`. Brand
guidelines live on the brand row (`brands.brand_text`, previous version in
`brand_text_prev`) and are injected into the generation prompt verbatim; `BRAND_FILE`
(default `brand.md`; template `brand.example.md`) only seeds row 1 at boot, and
`scripts/brand_sync.py` pushes/pulls between file and row. `/distill` can propose
revisions from accumulated feedback, applied only after an explicit ✅. The owner-provided stock images live in a
configured directory (`STOCK_IMAGES_DIR`); generation picks an image from this library
first (setting `image_ref`), then writes the caption to match it (see §3).

Language is config-driven: `PRIMARY_LANGUAGE` (default `he`) and `SECONDARY_LANGUAGES`
(default `en`). The AI-disclosure line is a configurable bilingual template
(`POST_DISCLAIMER`, cute by default) appended to every post; it is the single source for
disclosure wording.

## 7. Security & safety

- **No secrets in code or logs.** All credentials via env.
- **Approval gate is load-bearing.** The publish path must only ever act on posts in
  `approved` status; never auto-approve.
- **Webhook authenticity.** The Telegram webhook validates the secret token before
  acting on a callback.
- **Mini app auth is a trust boundary.** Every `/api` call proves a Telegram identity
  (signed `initData` or the signed session cookie) that maps to a brand's owner chat; a
  blank bot token or cookie secret refuses everything, and production refuses to boot
  without `APP_COOKIE_SECRET`.
- **Idempotent publishing.** A post moves to `publishing` before network calls so a
  retry/crash can't double-post; success → `published`, failure → `failed`.
- **AI disclosure is mandatory.** Every post shown for review and every post published
  carries the CuteBot disclaimer. It is appended in code from a configurable template,
  not generated by the model, so it can never silently go missing.

## 8. Roadmap (post-v1)

> Delivery sequencing (the path to v1 and the order of the items below) lives in
> **`ROADMAP.md`**. This section defines the items; that doc schedules them.

Items defined at v1 (2026-07), with status:

- **A. Learning loop** — **shipped (M8)**: `app/learning.py` feeds approved examples,
  owner corrections, reject hints and recent posts into every caption; `/distill`
  proposes brand-text revisions from the same evidence.
- **B. Image generation** — *deferred for the foreseeable future.* v1 is image-first off
  the owner's stock library (§3). This item would reintroduce a text-first path: generate
  a caption, then synthesize a matching image from `visual_concept` (e.g. an image model)
  instead of selecting from stock. A widened variant (generated scenes from a brand
  design) sits in the ROADMAP backlog.
- **C. Inline editing** — **shipped (M8)**: ✏️ Fix in Telegram; the edit is stored on
  `Feedback` as the strongest training signal.
- **D. More review channels** — Telegram stays the review channel; WhatsApp only as an
  owner notification channel if a beta brand needs it. Discord/Slack only if asked for.
- **E. Real publishers** — **Instagram shipped (M7)**; Instagram-only until a brand asks
  for another network (X is pay-per-use and cheap; the work is per-network captions).
  The single-image **text carousel** shipped with M13 part 1 (§2); multi-image carousels
  reuse its `CAROUSEL` publish path.
- **H. Instagram DM assistant** (added 2026-10-14) — replies to customer DMs/comments
  from a brand DM-guidelines section: auto-answer only with a cited guideline, otherwise
  draft to the owner for ✅/✏️/❌ within Meta's 24h window, escalate when a human is
  needed. Same human-in-the-loop principle as posts.
- **F. Analytics feedback** — pull post performance back in as a generation signal.
- **G. Multi-brand / multi-tenant** — scope everything by `brand_id`.

## 9. Out of scope

A web dashboard beyond the owner's mini app (§2), payment, per-post scheduling beyond fixed daily slots, and AI image
generation (§3, §8.B). Multi-tenant and analytics are roadmap items (§8.F/G), not v1.
