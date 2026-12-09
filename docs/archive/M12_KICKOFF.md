# M12 kickoff prompt: one conversation, Opus 5.5

Paste the block below into a fresh Claude Code conversation started in `~/Projects/cutebot`,
with `/model` set to Opus 5.5. It doesn't need this chat: everything comes from the repo, the
plan and Linear.

It's one conversation because the tickets share `models.py`, `telegram.py`, `stock.py` and the
migration, so they can't run in parallel. A second conversation would only pay off for a model
switch, and implementation runs on Opus.

```
You are implementing CuteBot milestone M12 (Anchors): tickets CUT-82, CUT-83, CUT-84 and CUT-85,
then the M12 close-out, without checking in with me. Work until all of them are done or truly
blocked, then stop with a summary. When one ticket is green, start the next one immediately;
the only stops are the gates below.

READ FIRST, in this order:
1. CLAUDE.md and docs/DEV_GUIDELINES.md. These are the project rules: the approval gate is
   load-bearing, LLM output is structured, DB changes need a migration, and lint, types and
   tests must pass before you move on.
2. docs/archive/M12_PLAN.md. This is the approved plan, including the answered **feedback** notes
   at the bottom, which are final and not open for debate. Read all of it.
3. Linear (MCP, team "CuteBot"): the epic CUT-81 and the tickets CUT-82, CUT-83, CUT-84 and
   CUT-85. The tickets carry the exact contract.
4. Code:
   - app/models.py, app/prefs.py, app/config.py (SCHEDULE_TZ), app/scheduler.py
   - app/stock.py (_pools, select_images, register)
   - app/pipeline/generate.py, review.py, queue.py and publish.py (peek_next,
     catch_up_missed_slot)
   - app/llm.py (_USER_TEMPLATE, caption_image) and app/learning.py
   - the /stock, /schedule and photo-upload parts of app/notifier/telegram.py
   - tests/test_telegram.py (_FakeNotifier) and tests/test_drive.py
   Also run: git log --oneline main..m12-anchors

ORDER:
1. CUT-82 (M12.0): expire unreviewed suggestions after `expire_days`.
2. CUT-83 (M12.1): the anchors table with migration 0012, /idea, photo captions as ideas, the
   <anchor> prompt block, the card line, the /stock anchors list.
3. CUT-84 (M12.2): photo descriptions, the anchor-steered photo pick, batch composition with
   at most half anchored.
4. CUT-85 (M12.3): the calendar setting, pyluach holidays, the ask card, /date, and the queue
   date windows and expiry. All date comparisons are in SCHEDULE_TZ. pyluach is a new
   dependency: put it in requirements.txt AND pyproject.toml, then run
   `uv pip install -r requirements.txt`. Check its holiday API and Israel option against its
   docs or source before using it; don't guess.
5. Close-out (on epic CUT-81):
   - docs/ROADMAP.md: add the M12 row to the shipped table and remove it from "Next". While
     you're there, fix the stale "PR open; deploy pending" text on the M10 and M11 rows (both
     shipped: M10 on 2026-10-21, M11 merged on 2026-10-29).
   - docs/PRODUCT_SPEC.md: anchors in the pipeline and the data model, and the `expired` status
     in the state machine.
   - The CLAUDE.md shipped summary line (M0–M12).
   - Check docs/SCRIPTS_REFERENCE.md against every new command, callback prefix, settings key
     and job.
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
- Run `git checkout m12-anchors`. Never branch from main, rebase, or create a worktree or
  another branch.
- Every non-trivial branch, loop or parser gets an offline test. The plan's Tests section is
  the minimum.
- Existing commands, the console card and the slash menu must look the same, except where the
  plan adds rows or buttons.
- Commit at least once per ticket and once for the close-out. Subject: one imperative line
  of 72 characters or fewer, with no trailers.
- In Linear, set each ticket In Progress when you start it, then Done with a short comment
  (what shipped, commit hash) when it's green. Leave the epic CUT-81 open with a comment saying the close-out is committed and the PR is pending. Never
  create tickets.
- If the plan is wrong against the code, take the smallest change that keeps its intent, add a
  `# ponytail:` comment, and list it under deviations.
- Do not edit brand.md or .env. Do not touch Railway.

GATE (stop and leave it for me): never push, never merge. The person orchestrating pushes and
opens the PR. Commit and stop.

FINAL MESSAGE: Research / Plan / Changes / Reflect sections, plus:
- each ticket's status and commit hashes
- deviations from the plan
- deploy notes for the PR: migration 0012, the new dependency, new settings keys, new jobs
- non-obvious findings, saved to project or global memory, with the file names listed
```
