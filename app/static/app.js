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

// ─────────────────────────────── shell ───────────────────────────────

const TABS = {
  today: renderToday,
  calendar: async () => view.replaceChildren(h("div", { class: "empty" }, "בקרוב")),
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
