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

**feedback** - you think this is the best option? is it better thanjust making a quick web dashboard?
**→ (On "The mini app replaces the console".) A mini app *is* a web dashboard: the same HTML and the same `/api`. The only differences are where it opens and how you log in. Inside Telegram, login is free (`initData`) and the app opens from the chat you're already in. A plain web dashboard needs its own login and a URL you have to go to. Where a web dashboard wins is the desktop: a big screen for the photo grid and the brand editor. So I'd build one app and open it both ways: as a mini app on the phone, and at a normal URL on the desktop through the Telegram Login Widget (no passwords; about half a day). I added that to Build as phase (d). Building only a web dashboard would lose the in-chat launch and add a login for no gain.**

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
  (d) the same app on the desktop at a normal URL, login through the Telegram Login Widget — ½ d.
  (a) alone already retires most of the console. M13 onboarding then adds screens to the same app.

**Decided:** folded into M13 (the onboarding wizard is the hardest UX in the roadmap, and a form
beats a chat for it).
**feedback** - yes fold into m13
**→ (On "fold into M13 or its own milestone".) Done. The M13 row in `docs/ROADMAP.md` now says "Mini app" and has been re-sized to about 2–3 weeks. Sequencing: phase (a) comes first in M13, then the onboarding screens, then (b)–(d).**

---

## 2. Single-image carousel ("text slides" on the same photo)

**What the owner sees:** a post with 3–6 swipeable slides, all the same photo, each carrying
1–2 lines of Hebrew on the image; the Instagram caption below is short: a Hebrew hook line, an
English hook line, the disclaimer — never the full text.


### How it works

1. **Generation** — the caption call returns one more structured field, `slides: list[str]`
   (3–6 items, each ≤ ~70 chars, Hebrew only), and for carousel posts `caption_he` / `caption_en`
   shrink to one hook line each. Same single vision call, no extra cost worth counting.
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

**Decided:** slides Hebrew only; disclaimer only in the caption; the caption is a hook, not the text.
**feedback** - hebrew only,disclaimer in the caption, the caption will not have full text
**→ (On "slide text Hebrew-only or bilingual; disclaimer where".) Adopted, and the "What the owner sees" and Generation sections are updated. One call I made myself: the caption keeps a one-line English hook, because bilingual captions are a locked decision in the ROADMAP. Say if carousel captions should be Hebrew only too.**

---

## 3. Run Claude on your subscription from a server

**Accepted (2026-12-10):** own brand only, back to the API key before M13 brings in outside
brands, and the calls share the weekly allowance you code with.

**feedback** - ok, fine by me. no need to display these again
**→ (On the terms and weekly-allowance section.) Collapsed to the one line above and saved as a decision, so I won't raise it again. The only time it comes back is as a single checklist item in the M13 plan: switch `DEFAULT_LLM_MODEL` back to the API key.**

**feedback** - im moving this item to a different project, the other project will set up the server, this project just has to connect to it.
**→ (On §3 "The setup".) Agreed. The server, the runner and the box setup now belong to the server project; the setup section below is reference only. The code I already wrote (`~/Projects/claude-runner`: runner, tests, README with the box steps) can be that project's starting point, or it can discard it. CuteBot's whole part is the client: the `claude-cli/` branch in `app/llm.py`, two env vars (`CLAUDE_RUNNER_URL`, `CLAUDE_RUNNER_TOKEN`), and a fallback to the API key. The only thing CuteBot needs from the server project is the request contract written under "CuteBot side" below. CUT-86 is narrowed to match.**

### The setup (owned by the server project — reference only)

```
Hetzner VPS (smallest shared-CPU box is enough; Claude runs remotely, the box only waits)
├── Claude Code installed, logged in once with `claude setup-token` (long-lived token)
├── Tailscale — ssh only from your devices; the runner is public HTTPS via Tailscale Funnel + bearer token (Railway can't join a tailnet)
├── tmux + ssh / Claude Code Remote Control — an interactive Claude terminal from laptop or phone
└── claude-runner — ~60-line HTTP service: POST /run {prompt, files?, model?, json?}
    → runs `claude -p --output-format json` in a scratch dir → returns the result
```

**feedback** - why did you pick hetzner? are there no good alternatives to try?
**→ (On "Hetzner VPS (smallest shared-CPU box)".) I picked it because your friend runs this exact setup there and it's the cheapest reputable always-on Linux box, roughly €4–5 a month for the smallest one. The box only waits on Claude, so the cheapest box is enough. The alternatives:**
- **DigitalOcean, Vultr or Linode: the same kind of box, about $6 a month or more, with nicer dashboards. No real advantage.**
- **Oracle Cloud's free tier: free and fairly powerful, but sign-up and free capacity are known to be unreliable and idle boxes can be reclaimed. Fine for an experiment, not for something CuteBot depends on.**
- **A Railway service inside the CuteBot project: no new provider, and CuteBot reaches it over Railway's private network, so no Tailscale. But it's a container, not a machine: the files are wiped on redeploy unless you add a volume, and an interactive terminal through `railway ssh` is clunky. That fails your "general purpose" requirement.**
- **Your own PC or WSL: free, but only up while the laptop is on, so the nightly jobs would fail.**

**My pick stays Hetzner for a general-purpose box. If this were only for CuteBot, the Railway service would win.**

- **Interactive use** (your "remote Claude terminal"): ssh in, `tmux attach`, `claude`. Or
  `/remote-control` inside it to drive it from the phone app. Projects you clone there work like
  on your laptop.
- **Programmatic use** (CuteBot and anything later): any project calls `claude-runner` with a
  bearer token (Funnel URL). One service, many callers — that's the generalisation.
- **Images:** the runner writes uploaded files into the scratch dir; Claude Code reads images
  from disk, so the vision captioning works the same.

### CuteBot side

**Contract it needs from the server** (what `~/Projects/claude-runner` implements): `POST /run`,
`Authorization: Bearer <token>`, body `{prompt, system?, model?, schema?, files?: [{name, b64}]}`,
response = Claude Code's `--output-format json` object (`structured_output`, `is_error`, `usage`).
Images are sent as `files`, and the prompt says "Read <name>".

`app/llm.py` is the single seam: add one branch in `_complete` — model ids starting `claude-cli/`
go to the runner instead of LiteLLM. Everything above it (schemas, retries, stubs) is unchanged.
Costs per post record `0` (subscription) with a `via=cli` marker so the M16 limits work isn't
fooled.

Trade-offs: each call takes a few seconds longer (Claude Code start-up) — irrelevant for
scheduled batches, noticeable on `/generate`. One more box to keep alive; if it's down, fall
back to the API key automatically (the runner returns 503 → `_complete` retries via LiteLLM).

**Size (CuteBot only):** `llm.py` branch + env vars + fallback ~half a day, once the server project gives a URL and token.

**Decided:** go ahead, own brand only; a fresh box of your own.
**feedback** - fresh box of course! and its ok to move forward
**→ (On "go ahead? friend's box or fresh?".) Approved. The next step is a short plan and a ticket. Your part comes first and takes about 20 minutes: (1) create a Hetzner account and the smallest Ubuntu server; (2) create a Tailscale account and install it on the laptop; (3) send me the server's IP. I'll write the setup commands for the box, the `claude-runner` and the `llm.py` branch. The only interactive step on the box is the login (`claude setup-token`), and you'll do that over ssh.**
