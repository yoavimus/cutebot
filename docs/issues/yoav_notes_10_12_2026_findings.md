# Owner notes 2026-12-10 — decisions

Source: `docs/issues/yoav notes 10_12_2026.txt` (3 items). Approved 2026-12-13.
Tickets: CUT-86 (§3, client), CUT-87 (§2). §1 is part of M13.

---

## 1. Manage CuteBot from a Telegram Mini App — part of M13

A web page that opens full-screen inside Telegram, served by the existing FastAPI app at `/app`.
Login comes free: Telegram signs every launch (`initData`, HMAC with the bot token), and the server
maps the user to the brand the same way the chat does. The same page also opens at a normal URL
on the desktop, with login through the Telegram Login Widget.

The chat stays for new suggestion cards, approve/reject from a notification, and alerts. The app
replaces the *console*: everything that today is a command, a long list, or a chain of buttons.

### Functionality

| Area | Today | In the app |
|------|-------|------------|
| Review | one card per post in chat, `/pending` resends 5 | a stack of open suggestions: swipe or tap ✅ 📚 ✏️ 🤏 🔁 ❌, edit the caption inline (Hebrew, RTL) instead of replying |
| Queue | `/queue` text list, ▶ / ❌ per row, `/postnow`, `/requeue` | a week calendar of approved posts in their slots; drag to reorder, tap for post now / unqueue; failed posts show a retry button |
| Library | `/stock` browser pages, ban/delete, `/drive`, `/sync` | photo grid with filters (unused · used · banned · from Drive), multi-select ban/delete, upload from the phone, Drive link + sync status |
| Ideas & dates | `/idea`, `/date`, calendar opt-in | one list: ideas, brand dates, upcoming holidays, each with the post it produced |
| Brand | `/brand` shows text, `/distill` proposes | an editor for the brand text with the `/distill` proposal as a side-by-side diff, accept per paragraph |
| Settings | `/schedule …` syntax, `/mode` | plain form: post times, generate time, expiry days, calendar toggle, learning/live switch |
| Insight (new) | `/status` counts + cost line | cost this month, approve/keep/reject rates, which reasons repeat (later: M15 IG metrics) |
| Onboarding (M13) | planned as a chat wizard | first-run screens of the same app: name → voice → photos → connect Instagram → schedule |

### Organisation

Bottom tab bar, 4 tabs:

1. **Today** — what needs me? Open suggestions + anything failed. Badge = count.
2. **Calendar** — what's going out and when? Queue + dated anchors + holidays on one timeline.
3. **Library** — what does it have to work with? Photos, ideas, dates.
4. **Brand** — how does it sound and behave? Brand text, distill, settings, costs.

Telegram supplies the theme colours, back button and main button, so the app looks native in
light and dark. Hebrew-first: `dir="rtl"` throughout.

### Build

- **Backend:** a `/api/*` JSON router over the functions the console already calls (`app/pipeline`,
  `stock`, `anchors`, `prefs`). The only new logic is `initData` validation — a trust boundary,
  tested, rejected when older than 24 h.
- **Frontend:** one static page, no build step, served from `app/static/`.
- **Order inside M13:** (a) Today + Calendar — 3 d; then the onboarding screens; (b) Library — 2 d;
  (c) Brand + settings — 2 d; (d) desktop URL with Login Widget — ½ d.

---

## 2. Single-image text carousel — CUT-87

A post with 3–6 swipeable slides, all the same photo, each carrying 1–2 lines of Hebrew on the
image. The caption below is short: a Hebrew hook line, an English hook line, the disclaimer —
never the full text.

1. **Generation** — the caption call returns one more structured field, `slides: list[str]`
   (3–6 items, each ≤ ~70 chars, Hebrew only); for carousel posts `caption_he` / `caption_en`
   shrink to one hook line each. Same single vision call.
2. **Rendering** — Pillow draws each line on the photo: a dark gradient band at the bottom,
   bundled Hebrew font (Heebo or Noto Sans Hebrew, OFL), `python-bidi` for right-to-left order,
   a small `n/N` marker. Rendered at serve time like `prepare_ig_image` (`GET /media/<post>/slide/<n>`),
   nothing stored. Optional: a slightly different crop per slide.
3. **Review** — the card gets a `📑 Carousel` button: it renders the slides and sends them as a
   Telegram album above the card (albums can't carry buttons). The owner picks per post.
4. **Publish** — one child container per slide (`is_carousel_item=true`), one `CAROUSEL` container,
   then publish. The container-resume / idempotency markers extend to it (child ids in a JSON column).

**Storage:** one migration — `posts.slides` (JSON, nullable) + `posts.format` (`single` |
`text_carousel`). The multi-image carousel in ROADMAP reuses step 4.

**Size:** ~2 d, after a half-day spike on the renderer (Hebrew line breaking and font size on busy
photos): render 10 real posts, judge them in Telegram.

---

## 3. Runtime LLM through the Claude subscription server — CUT-86

The server is built and run by a separate project. CuteBot only connects to it. Own brand only:
switch `DEFAULT_LLM_MODEL` back to the API key before M13 brings in an outside brand.

**Contract CuteBot expects:** `POST /run`, `Authorization: Bearer <token>`, body
`{prompt, system?, model?, schema?, files?: [{name, b64}]}`; response = Claude Code's
`--output-format json` object (`structured_output`, `is_error`, `usage`). Images are sent as
`files`, and the prompt says "Read <name>".

**CuteBot change:** one branch in `app/llm.py` `_complete` — model ids starting `claude-cli/` go to
the server instead of LiteLLM. Env: `CLAUDE_RUNNER_URL`, `CLAUDE_RUNNER_TOKEN`. When the server
returns 503 or times out, the call falls back to LiteLLM with the API key. Cost per post records
`0` with a `via=cli` marker, so M16 limits aren't fooled. Calls take a few seconds longer.

**Size:** ~½ d, once the server project provides a URL and token.
