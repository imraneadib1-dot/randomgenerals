import { state } from "./state.js";
import { getJSON } from "./api.js";
import { loadCredits } from "./credits.js";
import { chatLog, sendBtn } from "./dom.js";
import { consumeStream, finishReply, markReplyKind, showThinking } from "./chat.js";
import { addMessage, renderContent } from "./message.js";
import { closeOpenTags, downloadBlob } from "./preview.js";
import { toast } from "./toast.js";

/* ----------------------------------------------------------------
   Website builds that stopped part-way.

   The server saves a build as it is written (site_builds, see
   _BuildRecorder in app.py) and leaves a { kind: "build" } display on
   the turn of one that stopped; this draws it - the code so far, a
   Continue button that picks the build up where it stopped, and a
   Download that hands over what is there as one .html file.

   The browser keeps its own copy too. Every file the builder writes
   arrives in the stream as a { event: "build" } event and is put in
   localStorage under the build's id, so a build the server could not
   save (its database write failed) is still here to download. Storage
   can be full, blocked or wiped: every read and write is guarded, and
   nothing depends on it being there.
   ---------------------------------------------------------------- */

const KEY = "rg-build:";
const INDEX = "rg-builds";
const KEEP = 8;              // the newest few builds; each can be ~100 KB

const ICON_STOPPED =
  '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" aria-hidden="true">' +
  '<rect x="3" y="4" width="18" height="16" rx="2.5" stroke="currentColor" stroke-width="1.7"/>' +
  '<path d="M3 9h18M10 13v4M14 13v4" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/></svg>';

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

/* ---- the local copy ---------------------------------------------- */
function readLocal(id) {
  try {
    const raw = localStorage.getItem(KEY + id);
    return raw ? JSON.parse(raw) : null;
  } catch (_) {
    return null;
  }
}

function localIds() {
  try {
    const ids = JSON.parse(localStorage.getItem(INDEX) || "[]");
    return Array.isArray(ids) ? ids : [];
  } catch (_) {
    return [];
  }
}

function writeLocal(entry) {
  try {
    const ids = localIds().filter((x) => x !== entry.id);
    ids.unshift(entry.id);
    ids.slice(KEEP).forEach((old) => localStorage.removeItem(KEY + old));
    localStorage.setItem(INDEX, JSON.stringify(ids.slice(0, KEEP)));
    localStorage.setItem(KEY + entry.id, JSON.stringify(entry));
  } catch (_) { /* full or blocked: the server's copy is the real one */ }
}

function dropLocal(id) {
  try {
    localStorage.removeItem(KEY + id);
    localStorage.setItem(INDEX, JSON.stringify(localIds().filter((x) => x !== id)));
  } catch (_) { /* nothing to undo */ }
}

/** A { event: "build" } from the stream: the build's id once it starts
 *  (with its conversation), then each file's text as it is written. */
export function backupBuild(evt) {
  if (!evt || !evt.id) return;
  const entry = readLocal(evt.id) || {
    id: evt.id, thread_id: evt.thread_id || state.currentThreadId, files: {}, done: [],
  };
  if (evt.thread_id) entry.thread_id = evt.thread_id;
  if (evt.file) {
    entry.files[evt.file] = evt.body || "";
    entry.partial = evt.done ? null : evt.file;
    if (evt.done && !entry.done.includes(evt.file)) entry.done.push(evt.file);
  }
  entry.updated = Date.now();
  writeLocal(entry);
}

/* ---- one .html file from a project --------------------------------- */
const norm = (p) => String(p || "").replace(/^\.?\//, "").split(/[?#]/)[0];

/** The project's page with its own stylesheets and scripts inlined, and
 *  (when it was cut off) its open tags closed - so the download opens
 *  in a browser by itself. null when no page was written yet. */
function singlePage(files) {
  const names = Object.keys(files || {});
  const page = files["index.html"] != null ? "index.html" : names.find((n) => /\.html?$/i.test(n));
  if (!page) return null;
  const find = (p) => (files[norm(p)] != null ? files[norm(p)] : null);
  let html = closeOpenTags(files[page]);
  html = html.replace(/<link\b[^>]*href=["']([^"']+\.css)["'][^>]*>/gi,
    (tag, href) => (find(href) != null ? "<style>\n" + find(href) + "\n</style>" : tag));
  html = html.replace(/<script\b([^>]*?)\s*src=["']([^"']+\.js)["']([^>]*)>\s*<\/script>/gi,
    (tag, before, src, after) => (find(src) != null
      ? `<script${before}${after}>\n` + find(src).replace(/<\/script/gi, "<\\/script") + "\n<\/script>"
      : tag));
  return html;
}

function fileName(name) {
  const slug = String(name || "website").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
  return (slug || "website") + ".html";
}

/* ---- the card ------------------------------------------------------ */
const WHY = {
  length: "the model kept running out of room",
  client_disconnected: "the connection closed",
  timeout: "the model took too long",
  server_restart: "the server restarted",
};

/** @param {HTMLElement} msgEl @param {{id: string}} d */
export function renderBuildCard(msgEl, d) {
  if (!d || !d.id || msgEl.querySelector(`.build-card[data-build="${CSS.escape(d.id)}"]`)) return;
  const card = el("section", "site-card build-card");
  card.dataset.build = d.id;
  card.setAttribute("aria-label", "Website build that stopped");

  const head = el("div", "site-card-head");
  const icon = el("span", "site-card-icon");
  icon.innerHTML = ICON_STOPPED;
  const titles = el("div", "site-card-titles");
  const name = el("strong", "site-card-name", "Your website");
  const meta = el("span", "site-card-meta", "Loading…");
  titles.append(name, meta);
  head.append(icon, titles);
  const files = el("div", "site-card-files");
  const body = el("div", "site-card-body");
  const status = el("p", "site-card-status");
  status.setAttribute("role", "status");
  status.setAttribute("aria-live", "polite");
  card.append(head, files, body, status);
  msgEl.appendChild(card);

  let polls = 0;

  async function refresh() {
    let b = null;
    try {
      b = await getJSON(`/api/builds/${encodeURIComponent(d.id)}`);
    } catch (_) {
      b = null;       // gone, or never reached the server: the local copy
    }
    if (b && b.status === "complete") dropLocal(d.id);
    draw(b, readLocal(d.id));
    if (b && b.status === "generating" && polls++ < 120 && card.isConnected) {
      setTimeout(refresh, 5000);
    }
  }

  function draw(b, local) {
    const code = (b && b.files) || (local && local.files) || {};
    const done = (b && b.done) || (local && local.done) || [];
    const partial = b ? b.partial : local && local.partial;
    name.textContent = (b && b.name) || "Your website";
    files.replaceChildren();
    Object.keys(code).forEach((f) => {
      const chip = el("span", "site-file" + (f === partial ? " is-partial" : ""), f);
      if (f === partial) chip.title = "Cut off part-way";
      files.append(chip);
    });
    body.replaceChildren();
    const actions = el("div", "site-actions");

    if (!b && !local) {
      meta.textContent = "Not available";
      body.append(el("p", "build-card-note", "This build is no longer available."));
      return;
    }
    const total = b && b.total ? ` of ${b.total}` : "";
    if (b && b.status === "generating") {
      meta.textContent = `Writing · ${done.length}${total} files done`;
      body.append(el("p", "build-card-note", "Still being written…"));
      return;
    }
    if (b && b.status === "complete") {
      meta.textContent = `Finished · ${Object.keys(code).length} files`;
      body.append(el("p", "build-card-note",
        "Finished - the project card further down has it, ready to preview and publish."));
      return;
    }
    meta.textContent = b
      ? `Stopped · ${done.length}${total} files written` + (b.finish_reason && WHY[b.finish_reason]
        ? ` · ${WHY[b.finish_reason]}` : "")
      : `Saved in this browser · ${done.length} files written`;
    body.append(el("p", "build-card-note", Object.keys(code).length
      ? "Generation stopped. Your code so far is saved."
      : "It stopped before any code was written - send the request again."));

    if (b && b.can_continue) {
      const go = el("button", "site-btn site-btn-primary", "Continue");
      go.type = "button";
      go.addEventListener("click", () => continueBuild(d.id, go, refresh));
      actions.append(go);
    }
    const page = singlePage(code);
    const dl = el("button", "site-btn site-btn-ghost", "Download .html");
    dl.type = "button";
    dl.disabled = !page;
    if (!page) dl.title = "No page has been written yet";
    dl.addEventListener("click", () => {
      const html = singlePage(code);
      if (html) downloadBlob(html, fileName(b && b.name), "text/html");
    });
    actions.append(dl);
    body.append(actions);
  }

  refresh();
}

/* ---- Continue ------------------------------------------------------ */
async function continueBuild(id, btn, refresh) {
  if (state.activeStreamController) {
    toast("Wait for the reply in progress to finish first.");
    return;
  }
  btn.disabled = true;
  const bubble = addMessage("assistant", "", state.activeProvider, "");
  const msgEl = bubble.parentElement;
  msgEl.classList.add("streaming");
  sendBtn.classList.add("is-streaming");
  sendBtn.title = "Stop generating";
  showThinking(bubble, "Continuing the build");
  const controller = new AbortController();
  state.activeStreamController = controller;
  try {
    const res = await fetch(`/api/builds/${encodeURIComponent(id)}/continue`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
      signal: controller.signal,
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      markReplyKind(msgEl, "error");
      renderContent(bubble, data.error || "Could not continue that build.");
      return;
    }
    const text = await consumeStream(res, bubble);
    finishReply(msgEl, bubble, text, { allowRegenerate: false });
  } catch (err) {
    if (err.name === "AbortError") {
      // The server saves what was written either way; the card says so.
      if (!bubble.textContent) renderContent(bubble, "[Stopped - the code so far is saved]");
    } else {
      markReplyKind(msgEl, "error");
      renderContent(bubble, "Something went wrong reaching the server.");
    }
  } finally {
    state.activeStreamController = null;
    sendBtn.classList.remove("is-streaming");
    sendBtn.title = "Send";
    sendBtn.disabled = false;
    msgEl.classList.remove("streaming");
    btn.disabled = false;
    refresh();
    loadCredits();
  }
}

/* ---- reopening a chat ---------------------------------------------- */
/** After a conversation is drawn: any build of it that stopped and has
 *  no card on screen yet - its turn was never saved (the server went
 *  down with it), or only this browser kept a copy - gets one, so code
 *  that was written is never lost behind a reload. */
export async function restoreBuilds(threadId) {
  let builds;
  try {
    builds = (await getJSON(`/api/builds?chat_id=${encodeURIComponent(threadId)}`)).builds || [];
  } catch (_) {
    return;           // the server is unreachable; so was the thread
  }
  if (state.currentThreadId !== threadId) return;
  const shown = (id) => chatLog.querySelector(`.build-card[data-build="${CSS.escape(id)}"]`);
  const known = new Set(builds.map((b) => b.id));
  builds.filter((b) => b.status === "complete").forEach((b) => dropLocal(b.id));
  const missing = builds
    .filter((b) => (b.status === "interrupted" || b.status === "error") && !shown(b.id))
    .map((b) => b.id)
    .reverse();       // oldest first, like the conversation
  localIds()
    .map(readLocal)
    .filter((e) => e && e.thread_id === threadId && !known.has(e.id) && !shown(e.id))
    .forEach((e) => missing.push(e.id));
  missing.forEach((id) => {
    const bubble = addMessage("assistant", "", "", "");
    const msgEl = bubble.parentElement;
    markReplyKind(msgEl, "error");
    renderContent(bubble, "**Generation stopped.** Your code so far is saved.");
    renderBuildCard(msgEl, { id });
  });
}
