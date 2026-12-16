# CuteBot — Scripts Reference

> **Shell**: zsh on WSL2 (Linux). `&&` chaining works; `curl` is real curl.
> **Project root**: `/home/yoav/Projects/cutebot`
> Keep this file in sync — every reusable command/script lives here.

## Environment

Per the global standard: **`uv` with a pinned interpreter (Python 3.12)**. The
machine's default `python3` is 3.14, which fails to build some 3.12-only wheels — `uv`
provisions 3.12 for you.

```bash
# Install uv once (if missing): curl -LsSf https://astral.sh/uv/install.sh | sh
uv python pin 3.12                  # writes .python-version (already committed)
uv venv                             # create .venv on Python 3.12 (auto-installs it)
source .venv/bin/activate           # prompt shows (.venv)
uv pip install -r requirements.txt  # install deps
cp env.example .env                 # then fill in secrets
```

## Run the app (API + in-process scheduler)

```bash
# Local: bind 127.0.0.1, port 8002 (8000/8001 taken by other projects)
uvicorn app.main:app --reload --host 127.0.0.1 --port 8002
```

Health check:

```bash
curl -s http://127.0.0.1:8002/health        # -> {"status":"ok"}
```

Scheduler jobs: `generation` (cron; afterwards each brand with a linked Drive folder is synced,
logged as `Drive sync brand N: X new of Y listed`), `posting-HHMM` (slots; each first expires
queued posts past their anchor date, with a DM), `trash-purge` (03:30 daily, empties
`stock/.trash/` entries older than 30 days), `describe-stock` (03:45 daily, M12: a vision
description for up to 50 undescribed photos per brand), `daily` (08:00, M12: expire suggestions
older than `expire_days` and past-dated posts, one DM each; then, when the calendar is on, one
ask card per holiday / brand date 7 days ahead). All times in SCHEDULE_TZ. The home card warns above 80 % stock-volume usage.

## Trigger pipeline stages manually (no waiting for cron)

Dev-only endpoints (enabled when `APP_ENV=development`; all return 404 in prod):

```bash
# See pipeline state at a glance — replaces raw sqlite3 queries
curl -s http://127.0.0.1:8002/dev/status | jq
curl -s 'http://127.0.0.1:8002/dev/status?status=approved' | jq

# Generate a batch now; returns post objects with truncated captions
curl -s -X POST http://127.0.0.1:8002/dev/generate | jq

# Drain one post from the queue; returns the published post's state
curl -s -X POST http://127.0.0.1:8002/dev/publish-next | jq

# Full cycle in one call: generate → auto-approve → publish (dev only, never prod)
curl -s -X POST http://127.0.0.1:8002/dev/run-cycle | jq

# Requeue a specific FAILED post
curl -s -X POST http://127.0.0.1:8002/dev/requeue/42 | jq
```

## Public media route (M7 — Instagram Graph fetches images here)

```bash
# Not dev-gated — Graph is an anonymous fetcher. Always returns JPEG (Pillow
# conversion), 404s outside stock_images_dir.
curl -s -o out.jpg -w '%{http_code} %{content_type}\n' http://127.0.0.1:8002/media/<image_ref>
# Text-carousel slide n (1-based, CUT-87), rendered on request at 1080x1350; 404 unless the
# post is approved/publishing/published and has slide n.
curl -s -o slide.jpg -w '%{http_code}\n' http://127.0.0.1:8002/media/slide/<post_id>/<n>
```

## Text-carousel spike (CUT-87)

```bash
# Render a post's carousel slides into a folder to judge them by eye. Stored slide text
# wins; otherwise the Hebrew caption is packed into slides (free), or --llm makes the real
# carousel_text call (paid, not saved). Reads DATABASE_URL and STOCK_IMAGES_DIR.
python -m scripts.render_slides 41 42 43 --out /tmp/slides [--llm]
```

## Mini app (M13)

```bash
# The page (static, no build step) and its assets:
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8002/app     # app/static/index.html
#   /app/static/app.js · /app/static/app.css
# Open it in a normal browser as the owner: sign initData with the boot's bot token for the
# owner's user id (tests/test_api.py::init_data shows how), then
#   http://127.0.0.1:8002/app#tgWebAppData=<urlencoded initData>&tgWebAppVersion=8.0
# Without initData the page shows the Telegram Login Widget (needs BotFather /setdomain).
```

Every `/api` route needs `Authorization: tma <initData>` (Mini App, ≤ 24 h old) or the
`cutebot_session` cookie from `POST /api/login` (desktop, 30 days, signed with
`APP_COOKIE_SECRET`); the Telegram user must be a brand's owner chat, else 401.

| Route | Does |
|-------|------|
| `GET /api/me` | brand name + the reason chips |
| `GET /api/today` | open suggestions (newest first) + failed posts |
| `POST /api/posts/{id}/verdict` `{decision, reason?}` | `review.handle_decision`; `reason: ban_image` (reject only) also bans the photo |
| `POST /api/posts/{id}/edit` `{lang, text}` | `review.apply_edit` (suggested → approved) |
| `POST /api/posts/{id}/retry` | `review.retry` of an 🤏 Almost post |
| `POST /api/posts/{id}/requeue` | `queue.requeue` of a failed post |
| `GET /api/calendar` | next 14 days: queue with projected `slot`, dated anchors, holidays (calendar on), failed |
| `POST /api/posts/{id}/move` `{direction: up\|down}` | swap `queue_position` with the neighbour |
| `POST /api/posts/{id}/publish-now` | `publish.publish_by_id`; 409 in learning mode |
| `POST /api/posts/{id}/unqueue` | reject, like `/queue`'s ❌ Drop |
| `GET /api/stock?filter=unused\|used\|banned\|drive&page=n` | 30-photo grid page + counts |
| `GET /api/stock/thumb/{hash}` | 320 px thumbnail |
| `POST /api/stock/action` `{action: ban\|unban\|delete, hashes}` | per photo `ok` / `missing` / `in use` |
| `POST /api/stock/upload` (multipart `files`) | same path as a chat upload (`stock.save_upload`), source `app`; ≤ 30 MB a file |
| `GET /api/drive` · `POST /api/drive` `{link}` · `POST /api/drive/sync` | status · `/drive <link>` · `/sync` |
| `GET /api/anchors` · `POST /api/anchors` `{text, date?}` · `DELETE /api/anchors/{id}` | ideas & dates with the posts they hold · `/idea` or `/date` · delete |
| `GET /api/brand` · `PUT /api/brand` `{text}` | brand text (old one kept in `brand_text_prev`) |
| `POST /api/brand/distill` · `POST /api/brand/distill/{token}/apply\|discard` | `/distill` proposal (paid) · its answer |
| `GET /api/settings` · `PUT /api/settings` | post times, generate time, expiry, calendar, mode — through `/schedule`'s and `/mode`'s setters |
| `GET /api/insight` | cost this/last month, 30-day verdict rates, top 3 reasons |
| `GET /api/login` · `POST /api/login` · `POST /api/logout` | bot username for the widget · widget payload → cookie · clear it |

At boot in production with `PUBLIC_BASE_URL` set, the bot's default menu button
(`setChatMenuButton`) opens `<PUBLIC_BASE_URL>/app`.

## Telegram review channel

```bash
# Long-polling (no public URL needed) — runs the bot loop locally:
python -m app.notifier.telegram poll

# Webhook mode (needs TELEGRAM_WEBHOOK_BASE set to a public HTTPS URL):
python -m app.notifier.telegram set-webhook
python -m app.notifier.telegram delete-webhook
```

### Bot commands (owner-gated; work in dev and prod — M6, M9)

One table (`_COMMANDS` in `app/notifier/telegram.py`) drives both the native "/" menu and
the grouped `/help`. Output is HTML; values are escaped.

```
Pipeline
/console                pin the home card (mode, DRY-RUN warning, waiting / queued + next post,
                        unused photos, learning line, updated HH:MM) with a button grid; every tap
                        runs a command and rewrites the card in place (Home · Queue N · Pending N /
                        Generate · Stock N · Schedule / Mode · Status · Help — publish from a
                        /queue ▶ row, not the grid). Generate asks 1 · 3 · 5 first.
/status                 mode header, counts by status, queue depth, stock, learning verdicts, 30-day LLM cost, last 5 published
/queue                  approved posts in order, first 10 rows (+N more) — ▶ Post now / ❌ Drop per row
/pending [resend]       list undecided suggestions (10 rows, newest first) with a 🔁 Resend newest 5
                        button; "resend" (typed or the button) re-DMs them, older cards stay open
/generate [n]           generate n suggestions now (default BATCH_SIZE, capped at 10) + DM for review
/postnow [id]           publish front-of-queue, or a specific APPROVED post (refused in learning mode / on kept)
/requeue <id>           move a FAILED post back into the queue (typed only — not in the menu)
Library
/idea [text]            M12: add an idea a coming post will be about; bare /idea lists the ideas waiting
/date YYYY-MM-DD <text> M12: a yearly brand date; with the calendar on, the bot asks a week before
/stock [unban <file>]   unused / used / banned counts, "N images · N ideas · N dates" + the Anchors list
                        (🗑 per anchor, first 10); 🖼 Browse button (+ 🔄 Sync Drive once a folder is linked); first 10 banned rows have ♻️ Unban buttons
/drive                  the service-account address to share a folder with (as Editor) + the linked folder and last sync
/drive <link|id>        verify the bot can list the folder, then link it (brands.drive_folder_id); unseen folder -> clear refusal
/sync                   import the linked folder's new images now (top level only; known Drive id or sha256 skipped)
Settings
/schedule               generation cron + slots (SCHEDULE_TZ) with next-run times, plus edit buttons:
                        ✖ per slot, ＋ Add slot / ⏰ Generate (hour grid 07–22), ⌛ expire 3 · 7 · 14 · never,
                        📅 Calendar on/off, ↺ Reset — whole hours only
/schedule post 12:00,18:00      1–6 HH:MM slots, applied without a restart
/schedule generate 09:00        daily at, or a raw cron: "0 9 * * 1-5"
/schedule expire 7|never        M12: unreviewed suggestions expire after N days (settings key expire_days, default 7)
/schedule calendar on|off       M12: holiday + /date ask cards a week ahead (settings key calendar, default off)
/schedule reset                 back to the env defaults (slots + generation only)
/mode [learning|live]   bare /mode shows a confirm keyboard; learning: ✅ = 📚 Keep, slots paused, /postnow refused
/distill                propose a brand-text revision from recent feedback (✅ Apply / ❌ Discard)
/brand                  show the current brand text (typed only, not in the menu)
/help                   grouped list (also /start)
(photo DM)              save the compressed photo into the stock library (stock.register: SHA-256 duplicate skip)
(file DM)               image document = the original, full quality; HEIC/HEIF -> JPEG; >20 MB -> "use Drive"
(album)                 each file saved on arrival; ONE reply "Saved N photos, M duplicates skipped" after 2 s quiet
(caption)               M12: a photo/file/album sent with a caption also saves an idea tied to that photo;
                        a Telegram upload is described (one vision call) on import
```

**Slash menu** — registered with `setMyCommands` at startup, scoped to the owner chat
(`scope: {type: chat, chat_id}`); if Telegram rejects the scoped call it falls back to the
default scope so the menu never disappears. Labels are one or two plain words (≤ 16 chars). The menu lists only
`/console`, `/status`, `/generate`, `/idea`, `/date`, `/help`; everything else is on the console card and typeable. After changing labels, restart so the app re-registers them.

**Console card** — `_CONSOLE_GRID` + `_CardWriter` in `app/notifier/telegram.py`: a tap on
the pinned card runs the same handler as the typed command with a notifier whose
`send_message` edits the card (`editMessageText`) and keeps the grid under the output; when the
command brings its own buttons (`/mode`, `/queue`, `/stock`) the card shows only those plus a
"‹ Menu" row that redraws the home card; grid labels carry live counts. Taps
on an ordinary DM (a `/queue` list) reply with a new message as before. The card is one
message, so Telegram's 4096-char limit applies; `/stock` and `/queue` already cap their rows.

**Card keyboard** (M9.1): `✅ Approve · 📚 Keep · ✏️ Fix` / `🤏 Almost · ❌ Reject`. An anchored post's
card starts with its anchor line (`💡 idea` / `🕎 Chanuka / חנוכה · Dec 25`, M12). A tap on an
expired card toasts "Expired" and changes nothing.

| Callback data | Does |
|---|---|
| `approve:<id>` | approve (publish) — in learning mode behaves as Keep; also 📤 Publish after all on a kept card |
| `keep:<id>` | 📚 approved for learning only — never queued, never published |
| `reject:<id>` → `reason:<id>:<chip\|skip\|ban_image>` | reject, optional reason chip; `ban_image` retires the photo |
| `almost:<id>` → `almostr:<id>:<chip\|skip>` | 🤏 right direction, flawed; post ends `rejected`, Feedback `almost` |
| `retry:<id>` | 🔁 re-caption an Almost'd post's image as a new card (`Post.retry_of`) |
| `fix:<id>` | ForceReply prompt for the corrected caption |
| `car:<id>` | 📑 Carousel / 🖼 Single (CUT-87): the first switch writes the slides (one paid text call) and sends them as an album; the card shows the hooks |
| `postnow:<id>` / `drop:<id>` | `/queue` row buttons → `publish_by_id` / reject (owner-gated) |
| `stk:p:<page>` | Stock › Browse: sends the page's 10 thumbnails (320 px, `n · used k×, last d Mon`) + one control message |
| `stk:b:<h>` / `stk:d:<h>` | control row 🚫 ban / 🗑 delete (`<h>` = 10-char hash of the ref); delete moves the file to `stock/.trash/<brand id>/` and sets `deleted_at`; refused while a suggested/approved/publishing post uses it. `stk:n` = inert ✖ |
| `con:sync` | Stock sub-menu 🔄 Sync Drive (only when a folder is linked) = `/sync` |
| `unban:<ref>` | `/stock` row button; refs over Telegram's 64-byte callback cap show the typed command instead |
| `con:<cmd>` · `gen:<1\|3\|5>` · `pend:resend` | console card taps (owner-gated); long ones show "⏳ …" in the card first |
| `sch:view` · `sch:pick:add\|gen` · `sch:add:<H>` · `sch:del:<HHMM>` · `sch:gen:<H>` · `sch:exp:<3\|7\|14\|never>` · `sch:cal:on\|off` · `sch:reset` | `/schedule` edit buttons; each replays through `_cmd_schedule` (owner-gated) |
| `anc:del:<id>` | M12: `/stock` 🗑 on an anchor (soft delete, `deleted_at`), then the list redraws |
| `cal:<1\|2\|no\|never>:<key>:<yyyymmdd>` | M12: calendar ask card. ✅ 1/2 adds a `holiday` anchor (`uses_left` 1/2) once; ❌ skips; 🚫 stores `calendar_never:<key>`. `<key>` = `h:<pyluach name>` or `d:<anchor id>` |
| `mode:learning` / `mode:live` | `/mode` confirm keyboard (owner-gated; `mode:cancel` still toasts for old cards) |
| `distill:apply\|discard:<token>` | `/distill` proposal (owner-gated) |

Rejecting a post (❌) offers one-tap reason chips (voice/hebrew/image/boring/skip) —
stored on `Feedback.reason`, the learning-loop signal — plus **🚫 Ban image**, which also
retires the photo from future batches (`banned_images` table; the file stays on disk so
`/media` keeps serving). Images used by approved/kept/published posts are never recycled;
a short batch DMs a low-stock warning, which also names any due idea no photo fits (M12).

**✏️ Fix** (M8.2) sits next to Approve/Reject (and on approved cards). Tap → the bot
asks you to *reply* with the corrected Hebrew caption (prefix `en:` to fix the English
instead). The reply approves a suggested post (an approved one keeps its queue spot),
re-renders the card as `✅ Approved (edited)`, and writes a `Feedback` row with
`edit_lang`/`edit_before`/`edit_after` — the strongest learning signal, fed back into
generation by `app/learning.py`. Published/rejected posts refuse edits. No pending-edit
state: the post id travels in the prompt text.

**/distill** (M8.4, on demand only): one LLM call reads the brand row's text + the learning context
(approved posts, edits, reject reasons) and DMs a unified diff + rationale. Nothing is
written until ✅ Apply (owner-only), which moves the old text to `brand_text_prev` and
writes the row. Proposals live in memory — after a restart the buttons answer "expired,
run /distill again"; Apply also refuses if the row's text changed since the proposal.

## Brand text sync (M10)

```bash
# The DB row is the source of truth; BRAND_FILE (brand.md) only seeds it at first boot.
python -m scripts.brand_sync push   # BRAND_FILE -> row (old text kept in brand_text_prev)
python -m scripts.brand_sync pull   # row -> BRAND_FILE, byte-for-byte
# On Railway run it where BRAND_FILE (/data/brand.md) and DATABASE_URL are set.
```

## Model eval (Hebrew quality bake-off)

```bash
# Same images + brand file across candidate models, side-by-side Markdown for review.
# Keys come from .env; a candidate without its provider key yields the offline stub.
# Candidates are <litellm id>[@<reasoning effort>] (effort applies to OpenAI models).
# Each model header shows elapsed time + cost of that post (usage x LiteLLM's price
# table); the file header totals cost per candidate. Output lands in eval/ (gitignored).
python -m scripts.eval_models                          # default candidate list
python -m scripts.eval_models --models anthropic/claude-sonnet-5-5,openai/gpt-6.1-sol@high
python -m scripts.eval_models --images 5 --out eval/eval_results.md

# Learning A/B (M8): same model twice, without and with the real LearningContext built
# from DATABASE_URL (point it at a prod snapshot for real feedback; read-only). The
# header records examples/edits/recent/hint counts. ~$0.60 per 10-image pair on Opus.
python -m scripts.eval_models --models anthropic/claude-opus-5-5 --images 10 --out eval/eval_plain.md
python -m scripts.eval_models --models anthropic/claude-opus-5-5 --images 10 --learning --out eval/eval_learning.md

# Render the results as a side-by-side HTML page (local, no upload; images load from
# stock/ by relative path).
python -m scripts.eval_to_html                          # eval/eval_results.md -> eval/eval_results.html
# --embed inlines downscaled images as data URIs → one self-contained file you can
# send to anyone (no stock/ folder needed on their end).
python -m scripts.eval_to_html --embed --out eval/eval_comparison_shareable.html
```

Standing task — re-run after each provider release, review natively, record the
decision in `DEV_GUIDELINES.md` ("Model decision"); if the winner changes, update
`PRODUCT_SPEC.md` §3 + `../CLAUDE.md` + `../env.example` + the config default together.
A model id LiteLLM doesn't price yet shows `cost ?` — bump `litellm` in requirements.txt.

## Quality gates

```bash
ruff check .          # lint
ruff check . --fix    # lint + autofix
mypy app              # type check
pytest                # tests (offline only — live tests skipped automatically)
pytest -v             # verbose
pytest -m live        # live integration tests (requires ANTHROPIC_API_KEY in env)
```

## Deploy to Railway (v1)

**One-time setup** (done once per service):

1. Provision a Postgres plugin → sets `${{Postgres.DATABASE_URL}}` reference var.
2. Add a persistent volume (e.g. `/data`) and create dirs on it:

   ```bash
   # SSH into the container once (railway run) or use the Railway shell:
   mkdir -p /data/stock
   # upload brand.md + stock images into /data/ (photos DM'd to the bot land there too)
   ```

3. Set Railway service variables (Settings → Variables):

   ```
   APP_ENV=production
   HOST=0.0.0.0
   DATABASE_URL=${{Postgres.DATABASE_URL}}
   ANTHROPIC_API_KEY=<key>
   DEFAULT_LLM_MODEL=anthropic/claude-opus-5-5   # eval winner — DEV_GUIDELINES "Model decision"
   # LLM_MAX_TOKENS / LLM_REASONING_EFFORT / LEARNING_* have sane defaults — see env.example
   TELEGRAM_BOT_TOKEN=<token>
   TELEGRAM_CHAT_ID=<chat_id>
   TELEGRAM_WEBHOOK_BASE=https://<your-service>.up.railway.app
   TELEGRAM_WEBHOOK_SECRET=<random-string>
   STOCK_IMAGES_DIR=/data/stock
   BRAND_FILE=/data/brand.md
   GOOGLE_SERVICE_ACCOUNT_JSON=<service-account key JSON, one line>   # M11.3 Drive sync; blank = off
   # Schedule (change + redeploy to adjust):
   GENERATION_CRON=0 9 * * *   # when to generate suggestions (cron, in SCHEDULE_TZ)
   POSTING_SLOTS=12:00,18:00   # when to publish approved posts (HH:MM in SCHEDULE_TZ)
   SCHEDULE_TZ=Asia/Jerusalem  # IANA timezone for both (default; DST-safe)
   # Instagram (M7) — leave unset to keep the logging stub active:
   INSTAGRAM_ACCESS_TOKEN=<long-lived token — see docs/INSTAGRAM_RUNBOOK.md>
   INSTAGRAM_IG_USER_ID=<IG Business account id>
   PUBLIC_BASE_URL=https://<your-service>.up.railway.app   # usually = TELEGRAM_WEBHOOK_BASE
   # Mini app (M13): boot refuses production without it; PUBLIC_BASE_URL also sets the
   # bot's menu button to <PUBLIC_BASE_URL>/app. Desktop login also needs BotFather
   # /setdomain → the PUBLIC_BASE_URL domain.
   APP_COOKIE_SECRET=<python -c "import secrets; print(secrets.token_hex(32))">
   ```

4. Set healthcheck path to `/health` in Railway service settings.

**Start command** (set in Railway or via `Procfile`):

```
alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port $PORT
```

**Deploy:**

```bash
railway up       # deploy from local branch
railway logs     # stream deploy logs — confirm "alembic upgrade head" ran + "CuteBot started"
```

**Smoke test:**

```bash
# Health
curl https://<service>.up.railway.app/health  # -> {"status":"ok"}

# Webhook registered automatically on boot — confirm:
curl "https://api.telegram.org/bot<TOKEN>/getWebhookInfo"
# -> url should show your Railway URL; pending_update_count should be 0

# Dev routes must be 404 in prod:
curl -X POST https://<service>.up.railway.app/dev/generate  # -> 404

# End-to-end: wait for generation cron (or temporarily set GENERATION_CRON=* * * * *)
# -> Telegram DM arrives → Approve → at posting slot stub-publishes once
# Restart mid-publish → recover_orphaned logs the sweep, no double-post
```

**Drift check (before/after schema changes):**

```bash
railway run alembic check  # no drift expected against models.py
```

## Database

```bash
# Tables are created on app startup (dev, via init_db()/create_all). For prod,
# Alembic owns the schema — add a migration before introducing new columns
# (see DEV_GUIDELINES: refactor responsibly).

# Generate a migration from model changes (autogenerate diffs against the DB at
# DATABASE_URL):
alembic revision --autogenerate -m "describe the change"

# Apply pending migrations:
alembic upgrade head

# Check for drift between models and the latest migration (dry-run, no DB write):
alembic check
```
