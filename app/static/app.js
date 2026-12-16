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

async function act(btn, fn) {
  btn.disabled = true;
  try { return await fn(); }
  catch (e) { if (e instanceof Unauthorized) showLogin(); else toast("⚠️ " + e.message); }
  finally { btn.disabled = false; }
}

// ─────────────────────────────── Today ───────────────────────────────

const VERDICT_LABEL = {
  approved: "✅ אושר — בתור", kept: "📚 נשמר ללמידה", rejected: "❌ נדחה", failed: "⚠️ נכשל",
};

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
      }) }, "🔁 נסה שוב");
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
  if (p.status === "failed") {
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
  view.replaceChildren(...out);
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
  view.replaceChildren(...out);
}

// ─────────────────────────────── shell ───────────────────────────────

const TABS = {
  today: renderToday,
  calendar: renderCalendar,
  library: async () => view.replaceChildren(h("div", { class: "empty" }, "בקרוב")),
  brand: async () => view.replaceChildren(h("div", { class: "empty" }, "בקרוב")),
};

function showLogin() {
  $("#tabs").hidden = true;
  view.replaceChildren(h("div", { class: "empty" }, "פתחו את CuteBot מתוך טלגרם."));
}

async function go(tab) {
  for (const b of document.querySelectorAll("#tabs button")) b.classList.toggle("on", b.dataset.tab === tab);
  view.classList.toggle("wide", tab === "library" || tab === "brand");
  view.replaceChildren(h("div", { class: "empty" }, "…"));
  try { await TABS[tab](); }
  catch (e) {
    if (e instanceof Unauthorized) showLogin();
    else view.replaceChildren(h("div", { class: "empty" }, "⚠️ " + e.message));
  }
}

async function boot() {
  try { me = await api("/api/me"); }
  catch (e) { if (e instanceof Unauthorized) return showLogin(); throw e; }
  for (const b of document.querySelectorAll("#tabs button")) b.onclick = () => go(b.dataset.tab);
  go("today");  // the hash belongs to Telegram (#tgWebAppData=…), so no hash routing
}

boot();
