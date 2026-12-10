# Owner notes 2026-12-10 — findings and proposals

Source: `docs/issues/yoav notes 10_12_2026.txt` (3 items). Answer with `**feedback**` lines;
nothing here is planned or ticketed yet.

**Recommended order:** 3 (Claude server, ~1 d, saves money right away, independent) → 1 (mini app,
folded into M13 beta onboarding: the `/start` wizard should *be* the mini app) → 2 (single-image
carousel, 2 d filler, reuses the IG carousel publish path that multi-image carousels need later).

---

## 1. Manage CuteBot from a Telegram Mini App

**What it is:** a web page that opens full-screen inside Telegram (a button in the chat, the menu
button, or a pinned link). Served by the existing FastAPI app at `/app`, so there is no new
service, no new domain and no login: Telegram signs every launch (`initData`, HMAC with the bot
token) and the server maps the user to the brand the same way the chat does today.

**The chat stays.** New suggestion cards, approve/reject from a notification, and alerts are
faster in chat than in any app. The mini app replaces the *console*: everything that today is a
command, a long list, or a chain of buttons.

### Functionality needed (from today's 16 commands + what's missing)

| Area | Today | In the app |
|------|-------|------------|
| Review | one card per post in chat, `/pending` resends 5 | a stack of open suggestions: swipe or tap ✅ 📚 ✏️ 🤏 🔁 ❌, edit the caption inline (Hebrew, RTL) instead of replying |
| Queue | `/queue` text list, ▶ / ❌ per row, `/postnow`, `/requeue` | a week calendar of approved posts in their slots; drag to reorder, tap for post now / unqueue; failed posts show a retry button |
| Library | `/stock` browser pages, ban/delete, `/drive`, `/sync` | photo grid with filters (unused · used · banned · from Drive), multi-select ban/delete, upload from the phone, Drive link + sync status |
| Ideas & dates | `/idea`, `/date`, calendar opt-in | one list: ideas, brand dates, upcoming holidays, each with the post it produced |
| Brand | `/brand` shows text, `/distill` proposes | an editor for the brand text with the `/distill` proposal as a side-by-side diff, accept per paragraph |
| Settings | `/schedule …` syntax, `/mode` | plain form: post times, generate time, expiry days, calendar toggle, learning/live switch |
| Insight (new) | `/status` counts + cost line | cost this month, approve/keep/reject rates, which reasons repeat (later: M15 IG metrics) |
| Onboarding (M13) | planned as a chat wizard | the same app, first-run screens: name → voice → photos → connect Instagram → schedule |

### Organisation

Bottom tab bar, 4 tabs, each answering one question the owner actually asks:

1. **Today** — "what needs me?" Open suggestions to review + anything failed. Badge = count.
2. **Calendar** — "what's going out and when?" Queue + dated anchors + holidays on one timeline.
3. **Library** — "what does it have to work with?" Photos, ideas, dates.
4. **Brand** — "how does it sound and behave?" Brand text, distill, settings, costs.

Telegram supplies the theme colours, back button and main button, so the app looks native in
light and dark with no design work. Hebrew-first: `dir="rtl"` throughout.

### Build

- **Backend:** a `/api/*` JSON router over the functions the console already calls (the console
  handlers are thin wrappers over `app/pipeline`, `stock`, `anchors`, `prefs`). The only new
  piece of logic is `initData` validation — a trust boundary, tested, rejected when older than 24 h.
- **Frontend:** one static page, no build step (Alpine.js or plain JS from a CDN-free vendored
  file), served from `app/static/`. A React/Vite app is not needed for 4 tabs of lists and forms.
- **Phasing:** (a) Today + Calendar read/act — 3 d; (b) Library — 2 d; (c) Brand + settings — 2 d.
  (a) alone already retires most of the console. M13 onboarding then adds screens to the same app.

**Decision needed:** fold into M13 (recommended: the onboarding wizard is the hardest UX in the
roadmap and a form beats a chat for it) or run as its own milestone before M13.

---

## 2. Single-image carousel ("text slides" on the same photo)

**What the owner sees:** a post with 3–6 swipeable slides, all the same photo, each carrying
1–2 lines of the text on the image; the Instagram caption below is short (hook + disclaimer).

### How it works

1. **Generation** — the caption call returns one more structured field, `slides: list[str]`
   (3–6 items, each ≤ ~70 chars, Hebrew; English stays in the caption). Same single vision call,
   no extra cost worth counting.
2. **Rendering** — Pillow draws each line on the photo: a dark gradient band at the bottom,
   bundled Hebrew font (Heebo or Noto Sans Hebrew, OFL licence), `python-bidi` for right-to-left
   order, a small `n/N` marker. Rendered at serve time like `prepare_ig_image` already does
   (`GET /media/<post>/slide/<n>`), so nothing extra is stored on the volume. Optional variation:
   a slightly different crop per slide so swiping feels like movement, not a repeated image.
3. **Review** — the card gets a `📑 Carousel` button: tapping renders the slides and sends them as
   a Telegram album above the card (albums can't carry buttons, so the card stays the control).
   Owner picks per post; no global switch until it's clear which posts work better as slides.
4. **Publish** — Instagram Graph: one child container per slide (`is_carousel_item=true`), one
   `CAROUSEL` container with the children, then publish. The existing container-resume /
   idempotency markers extend to it (store child ids in a JSON column).

**Storage:** one migration — `posts.slides` (JSON, nullable) + `posts.format` (`single` |
`text_carousel`). The multi-image carousel in ROADMAP reuses step 4 unchanged.

**Size:** ~2 d. The renderer is the only real risk (Hebrew line breaking and font size on
busy photos) — a half-day spike first: render 10 real posts, judge them in Telegram.

**Decisions needed:** slide text Hebrew-only (recommended) or bilingual; does the disclaimer also
go on the last slide or only in the caption (caption is required already; recommended: caption only).

---

## 3. Run Claude on your subscription from a server

### Read this first — terms

Anthropic allows the subscription (Pro/Max) to be used through **Claude Code itself**, including
headless `claude -p` on your own machine or server. Using the subscription's login token inside
**another product** (Agent SDK apps, proxies that turn it into an API) is against the consumer
terms, and products serving other people are expected to use API keys.

So: **fine for your own brand and your own tooling; not for beta brands.** Before M13 brings in a
paying or outside brand, CuteBot's runtime goes back to the API key. The switch is the one
env var it is today (`DEFAULT_LLM_MODEL`), so nothing is lost. Verify the current wording of the
terms before relying on this — it has been tightened before.

Second limit: CuteBot's calls then come out of the **same weekly allowance** you develop with.
A busy day of `/generate` + nightly `describe-stock` could eat into your coding time. The
`/status` cost line shows what the API costs per month today; compare it to the plan price
before deciding it's worth it.

### The setup (general purpose, not CuteBot-specific)

```
Hetzner VPS (smallest shared-CPU box is enough; Claude runs remotely, the box only waits)
├── Claude Code installed, logged in once with `claude setup-token` (long-lived token)
├── Tailscale — the box is reachable only from your devices and Railway, no public port
├── tmux + ssh / Claude Code Remote Control — an interactive Claude terminal from laptop or phone
└── claude-runner — ~60-line HTTP service: POST /run {prompt, files?, model?, json?}
    → runs `claude -p --output-format json` in a scratch dir → returns the result
```

- **Interactive use** (your "remote Claude terminal"): ssh in, `tmux attach`, `claude`. Or
  `/remote-control` inside it to drive it from the phone app. Projects you clone there work like
  on your laptop.
- **Programmatic use** (CuteBot and anything later): any project calls `claude-runner` with a
  bearer token over Tailscale. One service, many callers — that's the generalisation.
- **Images:** the runner writes uploaded files into the scratch dir; Claude Code reads images
  from disk, so the vision captioning works the same.

### CuteBot side

`app/llm.py` is the single seam: add one branch in `_complete` — model ids starting `claude-cli/`
go to the runner instead of LiteLLM. Everything above it (schemas, retries, stubs) is unchanged.
Costs per post record `0` (subscription) with a `via=cli` marker so the M16 limits work isn't
fooled.

Trade-offs: each call takes a few seconds longer (Claude Code start-up) — irrelevant for
scheduled batches, noticeable on `/generate`. One more box to keep alive; if it's down, fall
back to the API key automatically (the runner returns 503 → `_complete` retries via LiteLLM).

**Size:** server ~half a day (mostly Tailscale + token), runner + `llm.py` branch ~half a day.

**Decisions needed:** go ahead knowing it's own-brand-only (and back to API at M13)? Use your
friend's box or a fresh one (recommended: fresh — a shared box shares your token).
