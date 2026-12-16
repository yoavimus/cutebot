# M13 kickoff prompt: one conversation, Opus 5.5

Paste the block below into a fresh Claude Code conversation started in `~/Projects/cutebot`,
with `/model` set to Opus 5.5. It needs nothing from this chat.

One conversation, because the tickets share `telegram.py`, `main.py`, `render.py` and the
API router, and two conversations in one checkout would fight over the branch.
M13.6 (onboarding, CUT-94) is not in this run: it gets its own plan after this ships.

```
You are implementing CuteBot M13, part 1: CUT-87 (text carousel), then CUT-89, CUT-90, CUT-91,
CUT-92 and CUT-93 (the mini app), then the close-out. Do not check in with me. When a ticket is
green, start the next one immediately. Stop only at the gate below, or when you're truly blocked.

READ FIRST, in this order:
1. CLAUDE.md and docs/DEV_GUIDELINES.md. These are the project rules: the approval gate is
   load-bearing, LLM output is structured, DB changes need a migration, and lint, types and
   tests must pass before you move on.
2. docs/issues/yoav_notes_10_12_2026_findings.md (§1 mini app, §2 carousel). These are the
   approved decisions.
3. Linear (MCP, team "CuteBot"): the epic CUT-88 and the tickets CUT-87, CUT-89, CUT-90, CUT-91,
   CUT-92 and CUT-93. The tickets carry the exact contract and the agent notes. Where a ticket and
   the findings doc differ, the ticket wins (it is newer).
4. Code:
   - app/main.py (routes, lifespan, /media) and app/config.py
   - app/models.py, app/schemas.py, app/llm.py, app/render.py
   - app/pipeline/review.py, queue.py and publish.py
   - app/publishers/instagram.py
   - app/stock.py, app/anchors.py, app/prefs.py, app/drive.py, app/distill.py, app/brands.py
   - app/notifier/telegram.py: process_callback, _console_callback, _cmd_queue, _cmd_schedule,
     _set_mode, _handle_upload, _cmd_drive, _cmd_sync, _cmd_distill
   - tests/test_telegram.py (_FakeNotifier) and tests/conftest.py (the LLM stubs)

ORDER:
1. CUT-87: carousel spike first (scripts/render_slides.py). If text on the photos is unreadable,
   record why, skip the rest of CUT-87, and go on to CUT-89. Otherwise: migration 0013, the
   carousel_text call, rendering, the card toggle, then carousel publishing with resume.
2. CUT-89: app shell, initData auth, Today tab, menu button.
3. CUT-90: Calendar tab.
4. CUT-91: Library tab.
5. CUT-92: Brand tab.
6. CUT-93: desktop login.
7. Close-out (on epic CUT-88):
   - docs/ROADMAP.md: add an "M13 part 1 — Mini app + text carousel" row to the shipped table.
     M13 stays in "Next" with only onboarding (CUT-94) left. Remove "Carousels" from Next and
     keep a one-line note that multi-image carousels reuse the CUT-87 publish path.
   - docs/PRODUCT_SPEC.md: the mini app as the owner surface next to the chat, the /api auth,
     and the text-carousel post format.
   - The CLAUDE.md shipped summary line.
   - docs/SCRIPTS_REFERENCE.md: every new script, route, setting and callback prefix.
   - Move docs/plans/M13_KICKOFF.md to docs/archive/.

ENVIRONMENT
- `source .venv/bin/activate` (uv, Python 3.12). The gate is
  `.venv/bin/ruff check . && .venv/bin/mypy app && .venv/bin/pytest`. Global `uvx ruff` noise is
  not a gate.
- Tests are fully offline: no paid LLM calls, no real Telegram, no Instagram, no Google. The API
  tests build a validly signed initData from a test bot token.
- Boot check: export APP_ENV=development, TELEGRAM_BOT_TOKEN= and a NEW scratch SQLite
  DATABASE_URL, then run `timeout 15 .venv/bin/uvicorn app.main:app --port 8002` in the
  background and curl /health and /app.
- UI check for each tab: telegram-web-app.js reads `#tgWebAppData=<signed initData>` from the
  URL, so `http://127.0.0.1:8002/app#tgWebAppData=…`, signed with the boot's test token, opens
  the app in a normal browser. If Playwright works here, screenshot each tab at 390px and 1280px
  and look at the screenshots. Otherwise, exercise every endpoint with curl. Never add an auth
  bypass for development.
- Migrations on scratch Postgres only (recipe in
  ~/.claude/projects/-home-yoav-Projects-cutebot/memory/alembic-sqlite-alter-column-incompatible.md).
- Long commands run in the background. Never sleep in the foreground.

FORBIDDEN IN BASH. Each one hits a human gate and, with nobody at the keyboard, hangs you for
hours: `rm` (any form, outside /tmp/claude-1000/), `kill`/`pkill`, `git push`, `railway` (any
subcommand), `alembic upgrade` against a real DB, `dropdb`. Instead: use a fresh scratch file
name rather than deleting; use `mkdir -p ~/trash && mv <path> ~/trash/<name>-$(date +%F-%H%M%S)`
for real files; use `timeout 15 …` rather than kill; commit on the branch and report. A command
the guard hook refuses means change your approach; never retry it verbatim.

WORKING RULES
- Run `git checkout m13-miniapp`. Never branch, rebase, or create a worktree.
- Every non-trivial branch, loop or parser gets an offline test. Both auth paths (initData and
  the login widget plus its cookie) get tests for tampering and expiry.
- Logic that the API needs and that today lives inside a telegram.py handler moves into a
  module function that both callers use. Never copy it. The existing chat tests must stay green
  unchanged, apart from new buttons.
- The chat keeps working exactly as it does: cards, verdicts, /console and the slash menu.
- Commit at least once per ticket and once for the close-out. Subject: one imperative line of
  72 characters or fewer, with no trailers.
- In Linear, set each ticket In Progress when you start it, then Done with a short comment
  (what shipped, commit hash) when it's green. Leave the epic CUT-88 open, with a comment saying
  part 1 is committed and the PR is pending. Never create tickets.
- If a ticket is wrong against the code, take the smallest change that keeps its intent, add a
  `# ponytail:` comment, and list it under deviations.
- Do not edit brand.md or .env. Do not touch Railway.

GATE (stop and leave it for me): never push, never merge. The person orchestrating pushes and
opens the PR. Commit and stop.

FINAL MESSAGE: Research / Plan / Changes / Reflect sections, plus:
- each ticket's status and commit hashes, and the carousel spike verdict
- deviations from the tickets
- deploy notes for the PR: migration 0013, new dependencies, new settings (cookie secret,
  public base URL), BotFather /setdomain, the menu button
- non-obvious findings, saved to project or global memory, with the file names listed
```
