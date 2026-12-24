"use strict";
// CuteBot mini app (M13): vanilla JS, no build step. Data from /api, auth from Telegram.

const tg = window.Telegram && window.Telegram.WebApp;
const initData = (tg && tg.initData) || "";
if (tg) { tg.ready(); tg.expand(); }

const $ = (sel) => document.querySelector(sel);
const view = $("#view");
let me = null;

function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid);
  return el;
}

// replaceChildren would print a null as "null": drop the empty slots first.
const show = (...kids) => view.replaceChildren(...kids.flat().filter((k) => k != null && k !== false));

function toast(text) {
  const t = $("#toast");
  t.textContent = text;
  t.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { t.hidden = true; }, 2600);
}

class Unauthorized extends Error {}

async function api(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  if (initData) headers.Authorization = "tma " + initData;
  let body = opts.body;
  if (body && !(body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(body);
  }
  const r = await fetch(path, { ...opts, body, headers, credentials: "same-origin" });
  if (r.status === 401) throw new Unauthorized();
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || r.statusText);
  return data;
}

// An <img> can't send the Authorization header: /api images go through fetch → blob URL.
function authImg(url, attrs) {
  const img = h("img", { loading: "lazy", ...attrs });
  fetch(url, { headers: initData ? { Authorization: "tma " + initData } : {}, credentials: "same-origin" })
    .then((r) => (r.ok ? r.blob() : null))
    .then((b) => { if (b) img.src = URL.createObjectURL(b); });
  return img;
}

function confirmBox(text) {
  if (tg && tg.showConfirm && initData) return new Promise((res) => tg.showConfirm(text, res));
  return Promise.resolve(window.confirm(text));
}

// busy: label shown while a slow call (a model call, a Drive sync) runs, so a tap never looks dead
async function act(btn, fn, busy) {
  const label = btn.textContent;
  btn.disabled = true;
  if (busy) btn.textContent = busy;
  try { return await fn(); }
  catch (e) { if (e instanceof Unauthorized) showLogin(); else toast("⚠️ " + e.message); }
  finally { btn.disabled = false; if (busy && btn.isConnected) btn.textContent = label; }
}

// ─────────────────────────────── Today ───────────────────────────────

const VERDICT_LABEL = {
  approved: "✅ אושר — בתור", kept: "📚 נשמר ללמידה", rejected: "❌ נדחה", failed: "⚠️ נכשל",
};

let learning = false;

function postCard(p) {
  const card = h("article", { class: "card", "data-id": p.id });
  const body = h("div", { class: "body" });
  const controls = h("div");
  card.append(h("img", { class: "photo", src: p.image_url, loading: "lazy", alt: "" }), body);
  if (p.anchor) body.append(h("div", { class: "anchor" }, p.anchor));
  const he = h("div", { class: "cap", dir: "rtl" }, p.caption_he);
  const en = h("div", { class: "cap en", dir: "ltr" }, p.caption_en);
  body.append(he, en, controls);

  const done = (post, extra) => {
    controls.replaceChildren(h("div", { class: "status" }, extra || VERDICT_LABEL[post.status] || post.status));
    refreshBadge();
  };

  const verdict = (btn, decision, reason) => act(btn, async () => {
    const r = await api(`/api/posts/${p.id}/verdict`, { method: "POST", body: { decision, reason } });
    if (decision === "almost") {
      const retry = h("button", { class: "primary", onclick: (e) => act(e.target, async () => {
        const n = await api(`/api/posts/${p.id}/retry`, { method: "POST" });
        toast("🔁 נוצרה הצעה חדשה");
        card.before(postCard(n.post));
        controls.replaceChildren(h("div", { class: "status" }, `🔁 → #${n.post.id}`));
        refreshBadge();
      }, "⏳ כותב גרסה חדשה…") }, "🔁 נסה שוב");
      controls.replaceChildren(h("div", { class: "status" }, "🤏 כמעט"), h("div", { class: "row" }, retry));
      refreshBadge();
    } else done(r.post);
  });

  const chips = (decision) => {
    const row = h("div", { class: "row chips" });
    for (const [key, label] of Object.entries(me.reasons)) {
      row.append(h("button", { onclick: (e) => verdict(e.target, decision, key) }, label));
    }
    if (decision === "reject") {
      row.append(h("button", { class: "danger", onclick: (e) => verdict(e.target, "reject", me.ban_reason) }, "🚫 חסום תמונה"));
    }
    row.append(h("button", { onclick: (e) => verdict(e.target, decision, null) }, "דלג"));
    row.append(h("button", { onclick: () => controls.replaceChildren(main) }, "‹"));
    controls.replaceChildren(h("div", { class: "hint" }, decision === "reject" ? "למה לדחות?" : "מה לא עובד?"), row);
  };

  const editor = () => {
    const lang = h("select", {}, h("option", { value: "he" }, "עברית"), h("option", { value: "en" }, "English"));
    const area = h("textarea", { dir: "rtl" });
    area.value = p.caption_he;
    lang.onchange = () => {
      area.value = lang.value === "he" ? p.caption_he : p.caption_en;
      area.dir = lang.value === "he" ? "rtl" : "ltr";
    };
    const save = h("button", { class: "primary", onclick: (e) => act(e.target, async () => {
      const r = await api(`/api/posts/${p.id}/edit`, { method: "POST", body: { lang: lang.value, text: area.value } });
      Object.assign(p, r.post);
      he.textContent = r.post.caption_he;
      en.textContent = r.post.caption_en;
      done(r.post, "✅ אושר (נערך)");
    }) }, "שמור ואשר");
    controls.replaceChildren(lang, area, h("div", { class: "row chips" }, save,
      h("button", { onclick: () => controls.replaceChildren(main) }, "ביטול")));
  };

  let main;
  if (p.status === "kept") {
    main = learning
      ? h("div", { class: "hint" }, "🎓 מצב למידה — כדי לפרסם, עברו למצב חי בלשונית המותג")
      : h("div", { class: "row" }, h("button", { class: "primary", onclick: (e) => verdict(e.target, "approve") }, "📤 פרסם בכל זאת"));
  } else if (p.status === "failed") {
    main = h("div", {}, h("div", { class: "status" }, "⚠️ הפרסום נכשל"), h("div", { class: "row" },
      h("button", { class: "primary", onclick: (e) => act(e.target, async () => {
        const r = await api(`/api/posts/${p.id}/requeue`, { method: "POST" });
        done(r.post, `↩︎ חזר לתור (מקום ${r.post.queue_position})`);
      }) }, "↩︎ החזר לתור")));
  } else {
    main = h("div", { class: "row" },
      h("button", { title: "אשר", onclick: (e) => verdict(e.target, "approve") }, "✅"),
      h("button", { title: "שמור ללמידה", onclick: (e) => verdict(e.target, "keep") }, "📚"),
      h("button", { title: "ערוך", onclick: editor }, "✏️"),
      h("button", { title: "כמעט", onclick: () => chips("almost") }, "🤏"),
      h("button", { title: "דחה", onclick: () => chips("reject") }, "❌"));
  }
  controls.append(main);
  return card;
}

async function refreshBadge() {
  try {
    const t = await api("/api/today");
    const b = $("#badge");
    b.textContent = t.suggested.length;
    b.hidden = !t.suggested.length;
  } catch (e) { /* the tab itself reports errors */ }
}

async function renderToday() {
  const t = await api("/api/today");
  const out = [];
  if (t.failed.length) out.push(h("h2", {}, "⚠️ נכשלו"), ...t.failed.map(postCard));
  out.push(h("h2", {}, `ממתינים לאישור (${t.suggested.length})`));
  if (!t.suggested.length) out.push(h("div", { class: "empty" }, "אין הצעות פתוחות 🎉"));
  out.push(...t.suggested.map(postCard));
  learning = t.learning;
  if (t.kept.length) out.push(h("h2", {}, "📚 נשמרו ללמידה"), ...t.kept.map(postCard));
  show(...out);
  const b = $("#badge");
  b.textContent = t.suggested.length;
  b.hidden = !t.suggested.length;
}

// ─────────────────────────────── Calendar ───────────────────────────────

const DAY_FMT = new Intl.DateTimeFormat("he-IL", { weekday: "long", day: "numeric", month: "long" });
const TIME_FMT = new Intl.DateTimeFormat("he-IL", { hour: "2-digit", minute: "2-digit" });
const firstLine = (t) => (t || "").split("\n").find((l) => l.trim()) || "";

async function renderCalendar() {
  const c = await api("/api/calendar");
  const out = [];
  if (c.learning) out.push(h("div", { class: "banner" }, "🎓 מצב למידה — שום דבר לא מתפרסם. אפשר לסדר את התור, אבל לא לפרסם."));
  const byDay = new Map();
  const later = [];
  const add = (date, row) => { if (!byDay.has(date)) byDay.set(date, []); byDay.get(date).push(row); };
  const last = c.queue.length - 1;
  c.queue.forEach((p, i) => {
    const btn = (label, title, fn, hide) => hide ? null : h("button", { title, onclick: (e) => act(e.target, fn) }, label);
    const row = h("div", { class: "li" },
      authImg(p.thumb_url, { alt: "" }),
      h("div", { class: "grow" },
        h("div", { class: "hint" }, p.slot ? TIME_FMT.format(new Date(p.slot)) : `#${p.id} · מקום ${p.queue_position}`),
        h("div", { class: "t", dir: "rtl" }, firstLine(p.caption_he)),
        p.anchor ? h("div", { class: "anchor" }, p.anchor) : null),
      btn("↑", "מוקדם יותר", async () => { await api(`/api/posts/${p.id}/move`, { method: "POST", body: { direction: "up" } }); go("calendar"); }, i === 0),
      btn("↓", "מאוחר יותר", async () => { await api(`/api/posts/${p.id}/move`, { method: "POST", body: { direction: "down" } }); go("calendar"); }, i === last),
      btn("▶", "פרסם עכשיו", async () => {
        if (!(await confirmBox(`לפרסם את #${p.id} עכשיו?`))) return;
        const r = await api(`/api/posts/${p.id}/publish-now`, { method: "POST" });
        toast(r.post.status === "published" ? "✅ פורסם" : "⚠️ הפרסום נכשל");
        go("calendar");
      }, c.learning),
      btn("✕", "הוצא מהתור", async () => {
        if (!(await confirmBox(`להוציא את #${p.id} מהתור?`))) return;
        await api(`/api/posts/${p.id}/unqueue`, { method: "POST" });
        toast("❌ הוצא מהתור");
        go("calendar");
      }));
    if (p.slot) add(p.slot.slice(0, 10), [p.slot, row]); else later.push(row);
  });
  for (const d of c.dated) {
    const icon = d.kind === "holiday" ? "🎉" : "📅";
    add(d.date, ["", h("div", { class: "li" }, h("div", { class: "grow" }, h("div", {}, d.label.startsWith("📅") || d.label.startsWith("🕎") ? d.label : `${icon} ${d.label}`)))]);
  }
  const days = [...byDay.keys()].sort();
  if (!days.length && !later.length) out.push(h("div", { class: "empty" }, "התור ריק — אשרו הצעות בלשונית היום."));
  for (const day of days) {
    const rows = byDay.get(day).sort((a, b) => (a[0] || "").localeCompare(b[0] || "")).map((r) => r[1]);
    out.push(h("div", { class: "day" }, DAY_FMT.format(new Date(day + "T12:00:00"))), h("div", { class: "list" }, rows));
  }
  if (later.length) out.push(h("div", { class: "day" }, c.learning ? "בתור (מושהה)" : "בהמשך"), h("div", { class: "list" }, later));
  if (c.failed.length) {
    out.push(h("div", { class: "day" }, "⚠️ נכשלו"), h("div", { class: "list" }, c.failed.map((p) =>
      h("div", { class: "li" }, authImg(p.thumb_url, { alt: "" }),
        h("div", { class: "grow" }, h("div", { class: "t" }, firstLine(p.caption_he))),
        h("button", { class: "primary", onclick: (e) => act(e.target, async () => {
          await api(`/api/posts/${p.id}/requeue`, { method: "POST" }); toast("↩︎ חזר לתור"); go("calendar");
        }) }, "↩︎")))));
  }
  show(...out);
}

// ─────────────────────────────── Library ───────────────────────────────

const FILTERS = [["", "הכל"], ["unused", "לא בשימוש"], ["used", "בשימוש"], ["banned", "חסומות"], ["drive", "מדרייב"]];
const lib = { filter: "", page: 0, selecting: false, picked: new Set() };

function modal(...kids) {
  const back = h("div", { class: "modal", onclick: (e) => { if (e.target === back) back.remove(); } },
    h("div", { class: "sheet" }, ...kids, h("button", { onclick: () => back.remove() }, "סגור")));
  document.body.append(back);
  return back;
}

async function stockAction(action, hashes) {
  const r = await api("/api/stock/action", { method: "POST", body: { action, hashes } });
  const bad = Object.values(r.results).filter((v) => v !== "ok");
  toast(bad.length ? `⚠️ ${bad.length} לא בוצעו (${bad.join(", ")})` : "✅ בוצע");
}

function photoSheet(it) {
  const when = it.last_used ? new Date(it.last_used).toLocaleDateString("he-IL") : null;
  const sheet = modal(
    h("img", { class: "big", src: it.image_url, alt: "" }),
    h("div", { class: "hint", dir: "ltr" }, it.name, " · ", it.source),
    it.description ? h("p", { dir: "ltr" }, it.description) : null,
    h("p", {}, it.used ? `שימשה ${it.used} פעמים${when ? `, לאחרונה ${when}` : ""}` : "עוד לא שימשה"),
    h("div", { class: "row chips" },
      it.banned
        ? h("button", { onclick: (e) => act(e.target, async () => { await stockAction("unban", [it.hash]); sheet.remove(); go("library"); }) }, "♻️ שחרר חסימה")
        : h("button", { onclick: (e) => act(e.target, async () => { await stockAction("ban", [it.hash]); sheet.remove(); go("library"); }) }, "🚫 חסום"),
      h("button", { class: "danger", onclick: (e) => act(e.target, async () => {
        if (!(await confirmBox("להעביר לפח?"))) return;
        await stockAction("delete", [it.hash]); sheet.remove(); go("library");
      }) }, "🗑 מחק")));
}

async function renderLibrary() {
  const q = new URLSearchParams({ page: lib.page });
  if (lib.filter) q.set("filter", lib.filter);
  const [st, dr, an] = await Promise.all([api("/api/stock?" + q), api("/api/drive"), api("/api/anchors")]);
  const c = st.counts;

  // Photos
  const chips = h("div", { class: "row chips" }, FILTERS.map(([key, label]) =>
    h("button", { class: lib.filter === key ? "primary" : "", onclick: () => { lib.filter = key; lib.page = 0; lib.picked.clear(); go("library"); } }, label)));
  const grid = h("div", { class: "grid" }, st.items.map((it) => {
    const cell = h("div", { class: "cell" + (it.banned ? " banned" : "") + (lib.picked.has(it.hash) ? " picked" : "") },
      authImg(it.thumb_url, { alt: it.name }));
    cell.onclick = () => {
      if (!lib.selecting) return photoSheet(it);
      lib.picked.has(it.hash) ? lib.picked.delete(it.hash) : lib.picked.add(it.hash);
      cell.classList.toggle("picked");
      bar.querySelector(".n").textContent = lib.picked.size;
    };
    return cell;
  }));
  const bar = h("div", { class: "row chips" },
    h("button", { onclick: () => { lib.selecting = !lib.selecting; lib.picked.clear(); go("library"); } }, lib.selecting ? "ביטול בחירה" : "☑️ בחירה"),
    lib.selecting ? [
      h("span", { class: "hint" }, "נבחרו ", h("b", { class: "n" }, lib.picked.size)),
      h("button", { onclick: (e) => act(e.target, async () => { await stockAction("ban", [...lib.picked]); lib.picked.clear(); go("library"); }) }, "🚫 חסום"),
      h("button", { class: "danger", onclick: (e) => act(e.target, async () => {
        if (!lib.picked.size || !(await confirmBox(`להעביר ${lib.picked.size} תמונות לפח?`))) return;
        await stockAction("delete", [...lib.picked]); lib.picked.clear(); go("library");
      }) }, "🗑 מחק"),
    ] : null);
  const file = h("input", { type: "file", accept: "image/*,.heic,.heif", multiple: true, hidden: true });
  file.onchange = () => act(upBtn, async () => {
    if (!file.files.length) return;
    const fd = new FormData();
    for (const f of file.files) fd.append("files", f, f.name);
    upBtn.textContent = "⏳ מעלה…";
    const r = await api("/api/stock/upload", { method: "POST", body: fd });
    toast(r.summary);
    go("library");
  });
  const upBtn = h("button", { class: "primary", onclick: () => file.click() }, "⬆️ העלאת תמונות");
  const nav = st.pages > 1 ? h("div", { class: "row chips" },
    st.page > 0 ? h("button", { onclick: () => { lib.page = st.page - 1; go("library"); } }, "› הקודם") : null,
    h("span", { class: "hint" }, `עמוד ${st.page + 1}/${st.pages}`),
    st.page < st.pages - 1 ? h("button", { onclick: () => { lib.page = st.page + 1; go("library"); } }, "הבא ‹") : null) : null;

  // Drive
  const driveBox = h("div", { class: "card" }, h("div", { class: "body" },
    !dr.enabled ? h("div", { class: "hint" }, "Google Drive לא מוגדר בשרת.") : [
      dr.folder_id
        ? h("div", {}, "📁 תיקייה מקושרת · סנכרון אחרון: ", dr.synced_at ? new Date(dr.synced_at).toLocaleString("he-IL") : "עוד לא")
        : h("div", { class: "hint" }, "שתפו תיקייה עם ", h("span", { dir: "ltr" }, dr.share_with), " כעורך, והדביקו כאן את הקישור."),
      (() => {
        const link = h("input", { type: "url", dir: "ltr", placeholder: "https://drive.google.com/drive/folders/…" });
        return h("div", { class: "row chips" }, link,
          h("button", { onclick: (e) => act(e.target, async () => {
            const r = await api("/api/drive", { method: "POST", body: { link: link.value } });
            toast(r.message); if (r.ok) go("library");
          }) }, "קשר"),
          dr.folder_id ? h("button", { class: "primary", onclick: (e) => act(e.target, async () => {
            const r = await api("/api/drive/sync", { method: "POST" }); toast(r.message); go("library");
          }, "⏳ מסנכרן…") }, "🔄 סנכרן עכשיו") : null);
      })(),
    ]));

  // Ideas & dates
  const text = h("input", { type: "text", placeholder: "רעיון לפוסט, או אירוע עם תאריך" });
  const when = h("input", { type: "date", dir: "ltr" });
  const anchorRows = an.anchors.map((a) => h("div", { class: "li" },
    h("div", { class: "grow" },
      h("div", { class: "t" }, a.kind === "idea" ? `💡 ${a.text}` : a.label),
      h("div", { class: "hint" },
        a.kind === "date" ? "כל שנה" : `נשארו ${a.left}`,
        a.posts.length ? " · פוסטים: " + a.posts.map((p) => `#${p.id} (${p.status})`).join(", ") : "")),
    h("button", { class: "danger", onclick: (e) => act(e.target, async () => {
      await api(`/api/anchors/${a.id}`, { method: "DELETE" }); toast("🗑 נמחק"); go("library");
    }) }, "🗑")));

  show(
    h("h2", {}, "📷 תמונות ", h("span", { class: "hint" }, `${c.unused} לא בשימוש · ${c.used} בשימוש · ${c.banned} חסומות`)),
    h("div", { class: "row chips" }, upBtn, file), chips, bar,
    st.items.length ? grid : h("div", { class: "empty" }, "אין תמונות כאן."),
    nav,
    h("h2", {}, "📁 Google Drive"), driveBox,
    h("h2", {}, "💡 רעיונות ותאריכים"),
    h("div", { class: "list" }, anchorRows.length ? anchorRows : h("div", { class: "li hint" }, "אין עדיין.")),
    h("div", { class: "card" }, h("div", { class: "body" }, text, h("div", { class: "row chips" }, when,
      h("button", { class: "primary", onclick: (e) => act(e.target, async () => {
        const body = { text: text.value };
        if (when.value) body.date = when.value;
        const r = await api("/api/anchors", { method: "POST", body });
        toast("✅ " + r.label); go("library");
      }) }, "הוסף")),
      h("div", { class: "hint" }, "בלי תאריך — רעיון שיופיע בפוסט הבא. עם תאריך — אירוע שנתי שהיומן ישאל עליו."))));
}

// ─────────────────────────────── Brand ───────────────────────────────

function diffView(diff) {
  return h("pre", { class: "diff", dir: "auto" }, diff.split("\n").filter((l) => !l.startsWith("---") && !l.startsWith("+++")).map((l) =>
    h("div", { class: l.startsWith("+") ? "add" : l.startsWith("-") ? "del" : l.startsWith("@@") ? "hunk" : "" }, l || " ")));
}

async function renderBrand() {
  const [b, st, ins] = await Promise.all([api("/api/brand"), api("/api/settings"), api("/api/insight")]);

  // Brand text + distill
  const area = h("textarea", { class: "brandtext", dir: "auto" });
  area.value = b.text;
  const proposalBox = h("div");
  const save = h("button", { class: "primary", onclick: (e) => act(e.target, async () => {
    await api("/api/brand", { method: "PUT", body: { text: area.value } }); toast("✅ נשמר");
  }) }, "שמור");
  const distillBtn = h("button", { onclick: (e) => act(e.target, async () => {
    if (!(await confirmBox("להציע עדכון לטקסט המותג לפי המשוב האחרון? (קריאה בתשלום למודל)"))) return;
    e.target.textContent = "⏳ חושב…";  // after the confirm, so not via act's busy label
    let r;
    try { r = await api("/api/brand/distill", { method: "POST" }); }
    finally { e.target.textContent = "✨ הצע עדכון (distill)"; }
    if (r.message) return toast(r.message);
    const answer = (action) => (ev) => act(ev.target, async () => {
      const a = await api(`/api/brand/distill/${r.token}/${action}`, { method: "POST" });
      toast(a.message); area.value = a.text; proposalBox.replaceChildren();
    });
    proposalBox.replaceChildren(h("div", { class: "card" }, h("div", { class: "body" },
      h("p", { dir: "ltr" }, r.rationale), diffView(r.diff),
      h("div", { class: "row chips" },
        h("button", { class: "primary", onclick: answer("apply") }, "✅ קבל"),
        h("button", { onclick: answer("discard") }, "❌ בטל")))));
  }) }, "✨ הצע עדכון (distill)");

  // Settings
  const times = h("input", { type: "text", dir: "ltr", value: st.post_times });
  const gen = h("input", { type: "text", dir: "ltr", value: st.generate.match(/^(\d+) (\d+) \* \* \*$/) ? (() => { const m = st.generate.split(" "); return `${m[1].padStart(2, "0")}:${m[0].padStart(2, "0")}`; })() : st.generate });
  const expire = h("select", {}, ["3", "7", "14", "never"].map((v) => h("option", { value: v, selected: v === st.expire }, v === "never" ? "אף פעם" : `${v} ימים`)));
  const cal = h("input", { type: "checkbox", checked: st.calendar });
  const field = (label, input, hint) => h("label", { class: "field" }, h("span", {}, label), input, hint ? h("span", { class: "hint" }, hint) : null);
  const saveSettings = h("button", { class: "primary", onclick: (e) => act(e.target, async () => {
    await api("/api/settings", { method: "PUT", body: { post_times: times.value, generate: gen.value, expire: expire.value, calendar: cal.checked } });
    toast("✅ ההגדרות נשמרו");
  }) }, "שמור הגדרות");
  const live = st.mode === "live";
  const modeBtn = h("button", { class: live ? "" : "primary", onclick: (e) => act(e.target, async () => {
    const want = live ? "learning" : "live";
    const q = want === "live" ? "לעבור למצב חי? ✅ יפרסם לאינסטגרם בזמנים שנקבעו." : "לעבור למצב למידה? שום דבר לא יתפרסם.";
    if (!(await confirmBox(q))) return;
    await api("/api/settings", { method: "PUT", body: { mode: want } });
    toast(want === "live" ? "🚀 מצב חי" : "🎓 מצב למידה"); go("brand");
  }) }, live ? "🎓 עבור למצב למידה" : "🚀 עבור למצב חי");

  // Insight
  const pct = (k) => `${Math.round(ins.rates[k] * 100)}%`;
  const stats = h("div", { class: "stats" },
    h("div", {}, h("b", {}, `$${ins.cost_this_month.toFixed(2)}`), h("span", { class: "hint" }, "החודש")),
    h("div", {}, h("b", {}, `$${ins.cost_last_month.toFixed(2)}`), h("span", { class: "hint" }, "חודש שעבר")),
    h("div", {}, h("b", {}, pct("approve")), h("span", { class: "hint" }, `✅ אושרו (${ins.counts.approve})`)),
    h("div", {}, h("b", {}, pct("keep")), h("span", { class: "hint" }, `📚 נשמרו (${ins.counts.keep})`)),
    h("div", {}, h("b", {}, pct("almost")), h("span", { class: "hint" }, `🤏 כמעט (${ins.counts.almost})`)),
    h("div", {}, h("b", {}, pct("reject")), h("span", { class: "hint" }, `❌ נדחו (${ins.counts.reject})`)));

  show(
    h("div", { class: "cols" },
      h("section", {},
        h("h2", {}, "✍️ טקסט המותג"),
        h("div", { class: "card" }, h("div", { class: "body" }, area, h("div", { class: "row chips" }, save, distillBtn))),
        proposalBox),
      h("section", {},
        h("h2", {}, "⚙️ הגדרות"),
        h("div", { class: "card" }, h("div", { class: "body" },
          st.mode === "learning" ? h("div", { class: "banner" }, "🎓 מצב למידה — שום דבר לא מתפרסם") : h("div", {}, "🚀 מצב חי"),
          !st.publishing_live ? h("div", { class: "hint" }, "🔴 הפרסום לאינסטגרם כבוי בשרת (dry-run)") : null,
          h("div", { class: "row chips" }, modeBtn),
          field("זמני פרסום", times, `HH:MM מופרדים בפסיק · ${st.tz}`),
          field("שעת יצירת הצעות", gen, "HH:MM או ביטוי cron"),
          field("תפוגת הצעות שלא נבדקו", expire),
          h("label", { class: "field check" }, cal, h("span", {}, "📅 לוח חגים ותאריכי מותג")),
          h("div", { class: "row chips" }, saveSettings))),
        h("h2", {}, `📊 ${ins.days} ימים אחרונים`),
        h("div", { class: "card" }, h("div", { class: "body" }, stats,
          ins.top_reasons.length ? h("div", { class: "hint" }, "סיבות חוזרות: " + ins.top_reasons.map((r) => `${r.label} ×${r.n}`).join(" · ")) : null)),
        logoutLink())));
}

function logoutLink() {
  if (initData) return null;  // inside Telegram there is no session to end
  return h("div", { class: "row chips" }, h("button", { class: "danger", onclick: (e) => act(e.target, async () => {
    await api("/api/logout", { method: "POST" });
    location.reload();
  }) }, "התנתקות"));
}

// ─────────────────────────────── shell ───────────────────────────────

const TABS = {
  today: renderToday,
  calendar: renderCalendar,
  library: renderLibrary,
  brand: renderBrand,
};

// Outside Telegram (no initData): the Telegram Login Widget, then a session cookie.
async function showLogin() {
  $("#tabs").hidden = true;
  if (initData) return show(h("div", { class: "empty" }, "החשבון הזה לא מחובר למותג ב-CuteBot."));
  const box = h("div", { class: "login" });
  show(h("div", { class: "empty" }, h("h2", {}, "CuteBot"), h("p", {}, "התחברו עם טלגרם כדי לנהל את המותג."), box));
  const { bot } = await api("/api/login").catch(() => ({}));
  if (!bot) return box.append(h("p", { class: "hint" }, "ההתחברות לא זמינה כרגע."));
  window.onTelegramAuth = (user) => api("/api/login", { method: "POST", body: user })
    .then(() => location.reload())
    .catch(() => toast("⚠️ החשבון הזה לא מחובר למותג."));
  const s = document.createElement("script");
  s.async = true;
  s.src = "https://telegram.org/js/telegram-widget.js?22";
  s.dataset.telegramLogin = bot;
  s.dataset.size = "large";
  s.dataset.onauth = "onTelegramAuth(user)";
  box.append(s);
}

async function go(tab) {
  for (const b of document.querySelectorAll("#tabs button")) b.classList.toggle("on", b.dataset.tab === tab);
  view.classList.toggle("wide", tab === "library" || tab === "brand");
  show(h("div", { class: "empty" }, "…"));
  try { await TABS[tab](); }
  catch (e) {
    if (e instanceof Unauthorized) showLogin();
    else show(h("div", { class: "empty" }, "⚠️ " + e.message));
  }
}

async function boot() {
  try { me = await api("/api/me"); }
  catch (e) { if (e instanceof Unauthorized) return showLogin(); throw e; }
  for (const b of document.querySelectorAll("#tabs button")) b.onclick = () => go(b.dataset.tab);
  go("today");  // the hash belongs to Telegram (#tgWebAppData=…), so no hash routing
}

boot();
