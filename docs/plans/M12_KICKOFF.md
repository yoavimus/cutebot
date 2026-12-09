# M12 kickoff prompts: two conversations, split by model

Each prompt below is complete on its own. Paste it into a fresh Claude Code conversation started
in `~/Projects/cutebot`, with `/model` set as shown. Neither one needs this chat or the other
conversation's context: everything comes from the repo, the plan, and Linear.

The tickets share `models.py`, `telegram.py`, `stock.py` and the migration, so the two run **one
after another on the same branch**. Run Conversation 2 only after Conversation 1 reports done.
There is one checkout, with no worktrees and no extra branches.

| Conversation | Tickets | Model | Why |
|---|---|---|---|
| 1 | CUT-82 M12.0, CUT-83 M12.1, CUT-84 M12.2 | **Sonnet 5.5** | A new status, a table, commands, a prompt block and a photo pick, over patterns that already exist (`prefs`, `stock._pools`, `_USER_TEMPLATE`) |
| 2 | CUT-85 M12.3, plus the close-out | **Opus 5.5** | Date logic, time zones and queue ordering: mistakes here publish at the wrong time |

---

## Conversation 1: Sonnet 5.5

```
You are implementing CuteBot milestone M12 (Anchors), tickets CUT-82, CUT-83 and CUT-84, without
checking in with me. Work until all three are done or truly blocked, then stop with a summary.
When one ticket is green, start the next one immediately; the only stops are the gates below.

READ FIRST, in this order:
1. CLAUDE.md and docs/DEV_GUIDELINES.md. These are the project rules: the approval gate is
   load-bearing, LLM output is structured, DB changes need a migration, and lint, types and
   tests must pass before you move on.
2. docs/plans/M12_PLAN.md. This is the approved plan, including the answered **feedback** notes
   at the bottom, which are final and not open for debate. Read all of it.
3. Linear (MCP, team "CuteBot"): your tickets CUT-82, CUT-83, CUT-84 and the epic CUT-81. The
   tickets carry the exact contract.
4. Code: app/models.py, app/prefs.py, app/stock.py (_pools, select_images, register),
   app/pipeline/generate.py, app/pipeline/review.py, app/llm.py (_USER_TEMPLATE, caption_image),
   app/learning.py, app/scheduler.py, the /stock and /schedule and photo-upload parts of
   app/notifier/telegram.py, tests/test_telegram.py (_FakeNotifier) and tests/test_drive.py.
   Also run: git log --oneline main..m12-anchors

ORDER: CUT-82 (M12.0, expire unreviewed suggestions) → CUT-83 (M12.1, the anchors table with
migration 0012, /idea, photo captions as ideas, the <anchor> prompt block, the card line, the
/stock anchors list) → CUT-84 (M12.2, photo descriptions, the anchor-steered photo pick, batch
composition with at most half anchored).

ENVIRONMENT
- Use `source .venv/bin/activate` (uv, Python 3.12), never the system python. The gate is the
  pinned tools: `.venv/bin/ruff check . && .venv/bin/mypy app && .venv/bin/pytest`. Global
  `uvx ruff` is newer and its ASYNC240 noise is not a gate.
- Tests are fully offline. No paid LLM calls, no real Telegram sends, no Google calls.
- Boot check: export APP_ENV=development TELEGRAM_BOT_TOKEN= and a NEW scratch SQLite
  DATABASE_URL (`.../scratchpad/boot-$(date +%s).db`). Run
  `timeout 15 .venv/bin/uvicorn app.main:app --port 8002` in the background and curl /health.
- `alembic upgrade head` fails on SQLite (0002 is Postgres-only). Verify migration 0012 with
  the scratch-Postgres recipe in
  ~/.claude/projects/-home-yoav-Projects-cutebot/memory/alembic-sqlite-alter-column-incompatible.md
  (upgrade, downgrade, upgrade), and by reading it.
- Long commands (pytest, uvicorn) run in the background. Never sleep in the foreground.

FORBIDDEN IN BASH. Each one hits a human gate and, with nobody at the keyboard, hangs you for
hours: `rm` (any form, outside /tmp/claude-1000/), `kill`/`pkill`, `git push`, `railway` (any
subcommand), `alembic upgrade` against a real DB, `dropdb`. Instead: use a fresh scratch file
name rather than deleting; use `mkdir -p ~/trash && mv <path> ~/trash/<name>-$(date +%F-%H%M%S)`
for real files; use `timeout 15 …` rather than kill; commit on the branch and report. A command
the guard hook refuses means change your approach; never retry it verbatim.

WORKING RULES
- Run `git checkout m12-anchors`. Never branch from main, rebase, or create a worktree or
  another branch.
- Commit at least once per ticket. Subject: one imperative line of 72 characters or fewer, with
  no trailers.
- In Linear, set each ticket In Progress when you start it. When it's green, set it Done with
  a short comment saying what shipped and the commit hash. Never create tickets; anything you
  find outside the plan goes in the final summary.
- If the plan is wrong against the code, take the smallest change that keeps its intent, add a
  `# ponytail:` comment, and list it under deviations.
- Every non-trivial branch, loop or parser gets an offline test. The plan's Tests section is
  the minimum.
- Existing commands, the console card and the slash menu must look the same, except where the
  plan adds rows or buttons.
- Add every new command, callback prefix, settings key and job to docs/SCRIPTS_REFERENCE.md.
- Do not edit brand.md or .env. Do not touch Railway.

GATE (stop and leave it for me): never push, never merge. Commit and stop.

FINAL MESSAGE: Research / Plan / Changes / Reflect sections, plus:
- each ticket's status and commit hash
- deviations from the plan
- non-obvious findings, saved to ~/.claude/projects/-home-yoav-Projects-cutebot/memory/ (or
  to global memory, per CLAUDE.md), with the file names listed
```

---

## Conversation 2: Opus 5.5

```
You are implementing CuteBot milestone M12 (Anchors), ticket CUT-85 (M12.3 calendar and queue
date windows), then the M12 close-out, without checking in with me. Work until both are done or
truly blocked, then stop with a summary. The only stops are the gates below.

PREREQUISITE: CUT-82, CUT-83 and CUT-84 are Done in Linear, and
`git log --oneline main..m12-anchors` shows their commits, including migration 0012 (the
anchors table and posts.anchor_id). If not, stop and say what's missing. Do not implement
another conversation's ticket.

READ FIRST, in this order:
1. CLAUDE.md and docs/DEV_GUIDELINES.md, which hold the project rules.
2. docs/plans/M12_PLAN.md, the approved plan, including the answered **feedback** notes, which
   are final. Read all of it, especially Design → Calendar and Queue windows.
3. Linear (MCP, team "CuteBot"): CUT-85 and the epic CUT-81, and skim CUT-82, CUT-83 and
   CUT-84 for what has already shipped.
4. Code:
   - the M12 commits so far: `git log -p main..m12-anchors -- app/` (the anchors model,
     PostStatus.EXPIRED, prefs keys)
   - app/pipeline/queue.py and app/pipeline/publish.py (peek_next, publish_next,
     catch_up_missed_slot)
   - app/scheduler.py and SCHEDULE_TZ in app/config.py
   - the /schedule tap editor in app/notifier/telegram.py
   - tests/test_telegram.py

TICKET CUT-85 (the contract is in the ticket):
- Calendar setting `calendar` (default off), with a toggle row in /schedule.
- A daily job lists Israeli holidays 7 days ahead from `pyluach`, plus yearly `date` anchors.
  This adds a new dependency: put it in requirements.txt AND pyproject.toml, then run
  `uv pip install -r requirements.txt`. Check pyluach's holiday API and Israel option against
  its docs or source before using it; don't guess.
- One ask card per event: ✅ 1 · ✅ 2 · ❌ · 🚫 never.
- `/date YYYY-MM-DD text`.
- queue.peek_next skips posts before event_date − 3 days. A post whose date has passed goes to
  `expired`, with a DM.
- Every date comparison is done in SCHEDULE_TZ.
- Tests: a frozen date per holiday case, the 🚫 persistence, the queue window and expiry, and
  ask-once-per-year.

CLOSE-OUT (on epic CUT-81, after CUT-85 is green):
- docs/ROADMAP.md: add the M12 row to the shipped table and remove it from "Next". While you're
  there, fix the stale "PR open; deploy pending" text on the M10 and M11 rows (both shipped:
  M10 on 2026-10-21, M11 merged on 2026-10-29).
- docs/PRODUCT_SPEC.md: anchors in the pipeline and the data model, and the `expired` status in
  the state machine.
- The CLAUDE.md shipped summary line (M0–M12).
- Check docs/SCRIPTS_REFERENCE.md against every new command, callback prefix, settings key and
  job.
- Move docs/plans/M12_PLAN.md and this file to docs/archive/ and fix their internal paths.

ENVIRONMENT
- Use `source .venv/bin/activate` (uv, Python 3.12). The gate is
  `.venv/bin/ruff check . && .venv/bin/mypy app && .venv/bin/pytest`. Global `uvx ruff` noise is
  not a gate.
- Tests are fully offline: no paid LLM calls, no real Telegram, no Google.
- Boot check: export APP_ENV=development TELEGRAM_BOT_TOKEN= and a NEW scratch SQLite
  DATABASE_URL. Run `timeout 15 .venv/bin/uvicorn app.main:app --port 8002` in the background
  and curl /health.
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
- Run `git checkout m12-anchors`. No other branches, no rebase, no worktrees.
- Commit at least once for the ticket and once for the close-out. Subject: one imperative line
  of 72 characters or fewer, with no trailers.
- In Linear, set CUT-85 In Progress, then Done with a comment and the commit hash. Leave the
  epic CUT-81 open with a comment saying the close-out is committed and the PR is pending. Never
  create tickets.
- If the plan is wrong against the code, take the smallest change that keeps its intent, add a
  `# ponytail:` comment, and list it under deviations.
- Do not edit brand.md or .env. Do not touch Railway.

GATE (stop and leave it for me): never push, never merge. The person orchestrating pushes and
opens the PR. Commit and stop.

FINAL MESSAGE: Research / Plan / Changes / Reflect sections, plus:
- CUT-85 status and commit hashes
- deviations from the plan
- deploy notes for the PR: migration 0012, the new dependency, new settings keys, new jobs
- non-obvious findings, saved to project or global memory, with the file names listed
```
