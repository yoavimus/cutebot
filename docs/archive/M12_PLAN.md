# M12 — Anchors (approved 2026-12-09, implemented 2026-12-09 on `m12-anchors`)

> Tickets: **CUT-81** (epic) · **CUT-82** M12.0 expire unreviewed · **CUT-83** M12.1 anchors + `/idea` ·
> **CUT-84** M12.2 photo descriptions + anchor-steered pick · **CUT-85** M12.3 calendar + queue windows.
> Branch `m12-anchors`. Kickoff (one Opus conversation): `docs/archive/M12_KICKOFF.md`. Notes below are answered and final.
> Source: `docs/issues/next_steps_13_10_2026.md` item 6 and the ROADMAP M12 row.

## Goal

The owner can tell CuteBot what to talk about. `/idea new winter collection arrived` (or a
photo sent with a caption) becomes an anchor, and the next batch writes a post about that idea
on a photo that fits it. When the calendar is switched on, the bot asks a week before a holiday
or brand date whether to post about it, and a ✅ becomes an anchor too.

Why now: today every post starts from a random photo, so the owner can't steer the feed toward
news, launches or dates. That's the main thing a copywriter would ask for, and M13 onboarding
will sell it.

Size: about 4.5 days, one migration (0012).

## Instagram changes the October design

The October notes designed anchors for posts with no image. You decided Instagram posts always
carry a photo and the anchor only steers it, which removes most of the limits we designed:

| October idea | M12 | Why |
|---|---|---|
| a. Anchors are consumables, shown in `/stock` | **In** | This is the natural limit: an idea is used once (or N times), then it's spent |
| b. Brand-facts stock pulled from the brand text | **Out (parked with X)** | It was the supply for posts with no photo. On IG the photo is the supply, and the learning loop already stops repeats |
| c. Themes that repeat less and less often | **Out (parked with X)** | Same reason. There are no theme posts without a photo |
| d. At most 1 in N posts without a photo | **Changed** | Every post has a photo, so the limit becomes **at most half of a batch is anchored**, which keeps photo-led posts coming |
| e. Prune by performance | Later (M15) | Needs analytics |

## Scope

**In.**
- An `anchors` table, `/idea <text>`, and a photo or album with a caption becoming an idea tied to those photos.
- Anchors in the caption prompt and on the review card.
- Anchors listed in `/stock` with a 🗑 per anchor.
- A one-time vision description per stock image, used to pick the best photo for an idea.
- Holiday prompts a week ahead, as a per-brand setting that starts off.
- `/date` for brand dates.
- Dated posts publish inside their date window.
- Unreviewed suggestions expire after a per-brand number of days (default 7, set in `/schedule`) (M12.0).

**Out.**
- Posts with no image and the text-card renderer (backlog, with X).
- Brand facts and theme cooldowns (see the table above).
- Questions the bot asks the owner, and anchors built from top-performing posts (later; the latter needs M15).
- Saving ✅ taps as standing preferences. Only 🚫 "never ask about this one" is stored; asking once a year is a single tap.

## Today and after

| | Today | After M12 |
|---|---|---|
| Steering | none: a random unused photo, captioned from what it shows | `/idea` text, a photo with a caption, or a ✅ on a holiday card becomes an anchor; the post is about it |
| Photo choice | random | random, unless the post has an anchor; then the photo whose stored description best fits it, or the photo the idea came with |
| Stock view | images only | `14 images · 3 ideas · 2 dates`, with anchors listed and a 🗑 on each |
| Dates | none | opt-in: "🕎 Hanukkah in 7 days — post about it? ✅ 1 · ✅ 2 · ❌ · 🚫 never", plus `/date 2027-03-02 our 3rd birthday` |
| Queue | first in, first out | a post tied to a date waits until 3 days before its date and is dropped (with a DM) after the date |

## Design

**Data (migration 0012).**
- New table `anchors`, with these columns:
  - `id`, `brand_id`
  - `kind`: `idea`, `date` or `holiday`
  - `text`
  - `event_date`, which can be empty
  - `image_ref`, which can be empty (set when the idea came with a photo)
  - `uses_left`, default 1
  - `created_at`
  - `deleted_at`
- New column `posts.anchor_id`, which can be empty.
- New columns on `stock_images`: `description` and `described_at`.

**When an anchor is used up.** It follows the same rule as a photo: an anchor is spent when one
of its posts is approved or kept. A rejected or Almost post gives it back, and a 🔁 retry keeps
it. So `uses_left` is checked against committed posts, the same way `stock._pools` treats image
refs, and never against how many posts were generated.

**Batch composition.** `generate_batch` takes the anchors that are due:
- dated anchors whose date is 3 to 10 days away, earliest first
- then ideas, oldest first

It uses at most `ceil(size / 2)` of them. Each one gets a photo (see below), and the remaining
slots stay random as they are today. If an idea has no usable photo, it waits for the next
batch, and the low-stock DM adds one line: "no photo fits 'winter collection' — send one with
that caption".

**Photo choice.**
1. If the idea came with a photo, use that photo.
2. Otherwise, make one text call to the model with the anchor and the stored descriptions of the
   unused photos: "return the id of the photo that fits best, or none". On 12 photos this costs
   pennies. A ponytail note marks the limit: past about 300 photos, pre-filter by keywords.

Descriptions are written by a vision call when a photo is imported (`stock.register`), and a
nightly job fills in any that are missing. Today's 12 photos are filled in on the first run.

**Prompt.** `_USER_TEMPLATE` gets an `<anchor>` block only when the post has an anchor: "This
post must be about: {text} (date: {event_date}). Connect it honestly to what the photo shows;
if they don't fit, say so in rationale." Posts with no anchor get the same prompt as today, so
there is no change in quality for unanchored posts.

**Card.** One extra line on the review card: `💡 winter collection` or `🕎 Hanukkah · Dec 25`.

**Calendar (M12.3).**
- Settings key `calendar`, which starts as `off`; `/schedule` gets a toggle for it.
- A daily job lists Israeli holidays 7 days ahead from `pyluach` (pure Python, the holiday list
  has an Israel option). It also lists the brand's `date` anchors, which repeat every year.
- Each one gets the card shown above. ✅ creates a `holiday` anchor with `uses_left` = 1 or 2.
  🚫 stores the settings key `calendar_never:<holiday key>`.
- `/date YYYY-MM-DD text` adds a brand date; it is listed in `/stock › Anchors` and can be
  deleted there.

**Queue windows.** `queue.peek_next` skips a post whose date window hasn't opened yet. A post
whose date has passed is set back to `rejected` with a DM ("Hanukkah post expired, dropped").
The window is: `event_date − 3 days` up to `event_date`.

## Tickets

| Ticket | What | Size |
|---|---|---|
| M12.0 | Expire unreviewed suggestions: the daily job sets posts still `suggested` and older than the brand's `expire_days` (settings key, default 7, `/schedule` taps 3 · 7 · 14 · never) to `expired` (new status, no migration), sends one DM with the count, and old card buttons answer "expired" | 0.5 d |
| M12.1 | Anchors, `/idea`, photo captions as ideas, `<anchor>` prompt block, card line, `/stock` anchors list, migration 0012 | 1.5 d |
| M12.2 | Photo descriptions at import plus a nightly fill-in, photo picked for each anchor, batch composition (at most half anchored) | 1 d |
| M12.3 | Calendar setting, `pyluach` holidays, the 7-day ask card, `/date`, queue date windows and expiry | 1.5 d |

One Opus conversation for all four tickets and the close-out. The tickets share files and run
in order, and implementation runs on Opus, so a second conversation would add nothing.

## Tests

- **Anchor used up:** an approved post spends the anchor, a rejected post gives it back, and a retry keeps it.
- **Batch composition:** with 5 ideas and size 4, only 2 posts are anchored, and the oldest ideas go first.
- **Photo choice:** the photo the idea came with wins; otherwise the photo the stubbed model picks; if it answers none, the idea waits.
- **Prompt:** an unanchored prompt is identical to today's (snapshot).
- **Queue:** a post before its window is skipped, a post inside it is published, and an expired one is dropped with the DM.
- **Calendar:** a frozen date returns the right holidays for an Israeli week; 🚫 stops the next year's ask.
- **Expiry:** the daily job expires `suggested` posts older than `expire_days` and leaves younger ones alone; `never` expires nothing; an expired post's photo is back in the pool; a tap on an expired card answers "expired".
- **Migration:** 0011 → 0012 → 0011 runs on the scratch Postgres (recipe in project memory).

## Risks and decisions for you

1. **Brand facts and theme cooldowns are out** (table above). Say so if you still want brand facts as a third kind of anchor.
**feedback** - why is it out? explain the reasoning shortly
**→ (On "Brand facts … are out".) Brand facts were the raw material for posts that have no photo; without them the model has nothing concrete to write about. On Instagram every post already has two sources of material: the photo and, from M12, your `/idea`. Pushing a brand fact into every caption on top of that tends to produce brochure copy ("handmade in Jaffa since 2019" on every post). Repeats are already caught by `<recent_posts>` in the learning context. Kept out; if you want facts later, they become a third anchor kind (`fact`) in the same table, about half a day of work.**
**feedback** - it seems like not much work is it better to do now and have or will it over complicate things? i am asking about the user experience side not the developer side
**→ (On brand facts, from your side as the owner.) For you, brand facts add more to keep an eye on than they give back, so I'd still leave them out for now.** What you'd get is captions that mention a concrete detail about the brand without you typing anything. What it costs you:
- **A second list to check.** The facts are pulled out of the brand text automatically. To trust them you'd want to see them in `/stock` and delete the wrong ones.
- **Outdated facts get posted.** A price, an opening hour or a product you've stopped selling stays in the list until you notice it in a draft.
- **Every post starts to sound like an ad.** A fact is pushed into every caption, so the same claims come back again and again.

`/idea` gives you the same thing when you choose to: you type the fact you want posted, when you want it. **When to add facts:** if, after a few weeks of M12, captions feel generic and you're not sending ideas. At that point they're a `fact` kind in the same anchors table, listed in `/stock` like ideas.**

2. **The 661 suggested posts have never been reviewed** (prod, today), and the last batch ran on Dec 1. Anchored posts land in the same pile, so an unreviewed idea is never spent. Proposed: a new batch drops the previous batch's posts that are still unreviewed and still `suggested`, setting them to `rejected` with reason "expired". That needs its own small ticket; do you want it in M12?
**feedback** - ok do that. when or how will the 661 post suggestion expire after the fix is done?
**→ (On "661 suggested posts".) Added as M12.0, shipped first. When:** the first generation run after the deploy. That run sets every post still `suggested` from older batches (the 661, including pending 🔁 retries) to a new status `expired`, then sends one DM: "Expired 661 unreviewed suggestions; the new batch is below". From then on, each batch expires the one before it. **Changed from my first proposal:** the status is `expired`, not `rejected`, so these posts never count as your rejections in `/status`. The learning loop only reads posts you tapped, so it doesn't see them either way. Their photos go back into the pool. Tapping a button on an old card answers "expired". The status column is a string, so this needs no migration.**
**feedback** - good, but lets expire suggestions that are more than a week old (make the week timescale easily changable)
**→ (On "expire unreviewed".) Done: suggestions expire by age instead of by batch.** The daily job (the one that already empties the trash) expires every post still `suggested` that is older than the brand's limit, which starts at 7 days. **How to change the limit:** a row in `/schedule` with `Expire after: 3 · 7 · 14 · never` taps, stored per brand like the posting slots. No Railway or env change is needed, so you can change it from your phone. **The 661:** on the first daily run after the deploy, every one of them older than 7 days expires, and you get one DM with the count. Drafts from the last week stay until they reach 7 days.**
3. **There are only 12 stock photos.** Matching ideas to photos works best with more photos; the Drive sync from M11 is the way to add them.
**feedback** - working on it
**→ (On "only 12 stock photos".) Noted; no change to the plan. Ideas that don't match any photo wait in the queue and the DM asks for a photo, so nothing breaks while the library grows.**
4. **Holiday list:** Israeli holidays only, as `pyluach` lists them. Each one is asked about separately, and 🚫 silences it for good.
**feedback** - ok good
**→ (On "Holiday list".) Kept as written.**
