import { state } from "./state.js";
import { renderAttachChips } from "./attachments.js";
import { loadCredits, renderCredits } from "./credits.js";
import { chatForm, chatLog, messageInput, modelSelect, sendBtn, topbarModelChip } from "./dom.js";
import { regenerateLast, sendImagePrompt } from "./image.js";
import { explain, getJSON, postJSON } from "./api.js";
import { StreamRenderer } from "./markdown.js";
import { renderSiteCard } from "./sites.js";
import { backupBuild, renderBuildCard } from "./builds.js";
import { toast } from "./toast.js";
import { addMessage, addMessageActions, renderContent, renderMsgAttachments, renderReceipt, renderSourceChips } from "./message.js";
import { loadThreadList } from "./sidebar.js";
import { shouldAutoSearch } from "./voice.js";
import { currentPageUrl, openBrowser } from "./browser.js";
import { renderModel3dCard } from "./model3d.js";

/* ----------------------------------------------------------------
   Creating a thread in the current bay
   ---------------------------------------------------------------- */
export async function ensureThread() {
  if (state.currentThreadId) return state.currentThreadId;
  // Throws on failure - and the caller stops. This was an unguarded
  // fetch awaited by the submit handler: a 429 or a dropped connection
  // here was an unhandled rejection, the message text was already
  // cleared, and nothing on screen said why it never sent.
  // Filed in the project chosen under the input, if one was.
  const data = await postJSON("/api/threads", {
    mode: state.currentBay, project_id: state.currentProjectId || null,
  });
  state.currentThreadId = data.id;
  return state.currentThreadId;
}

// Human-readable labels for the tools the model can call. Anything not
// listed still shows, just under its raw name.
export const TOOL_LABELS = {
  web_search: ["Searching the web", "Searched the web"],
  run_python: ["Running code", "Ran code"],
  generate_image: ["Creating an image", "Created an image"],
  open_page: ["Opening a page", "Read a page"],
  make_3d_model: ["Making a 3D model", "Making a 3D model"],
};

export function toolStatusStrip(msgEl) {
  let strip = msgEl.querySelector(".tool-activity");
  if (!strip) {
    strip = document.createElement("div");
    strip.className = "tool-activity";
    msgEl.insertBefore(strip, msgEl.firstChild);
  }
  return strip;
}

export function handleToolEvent(msgEl, evt) {
  // The website builder names each step itself ("Writing styles.css",
  // "Wrote styles.css (8.1 KB)"), so its label wins over the table.
  const [running, finished] = evt.label
    ? [evt.label, evt.label]
    : TOOL_LABELS[evt.tool] || [evt.tool, evt.tool];
  const strip = toolStatusStrip(msgEl);
  const id = "tool-" + evt.tool;
  let row = strip.querySelector(`[data-tool="${CSS.escape(id)}"]`);
  if (!row) {
    row = document.createElement("div");
    row.className = "tool-row";
    row.dataset.tool = id;
    strip.appendChild(row);
  }
  row.classList.toggle("is-running", evt.status === "start");
  row.textContent = evt.status === "start"
    ? (running.endsWith("…") ? running : running + "…")
    : finished;

  if (evt.status !== "done" || !evt.display) return;
  renderToolDisplay(msgEl, evt.display);
  // The page the AI just read opens beside the chat, live.
  if (evt.display.kind === "page" && evt.display.url) {
    openBrowser(evt.display.url, { fromAI: true });
  }
}

/* What a tool produced, drawn under the reply: the sources a search
   found, the picture that was generated, the output of code that ran.
   Called live from the stream and again from openThread(), which
   re-draws whatever the server kept on the message - so a reload shows
   the same picture the stream did rather than a reply describing an
   image that is no longer there. */
export function renderToolDisplay(msgEl, d) {
  if (!d || !d.kind) return;
  if (d.kind === "sources") {
    renderSourceChips(msgEl, d.sources);
  } else if (d.kind === "image" && d.url) {
    const img = document.createElement("img");
    img.className = "tool-image";
    img.src = d.url;
    img.alt = d.prompt || "Generated image";
    img.loading = "lazy";
    msgEl.appendChild(img);
  } else if (d.kind === "site") {
    renderSiteCard(msgEl, d);
  } else if (d.kind === "build") {
    renderBuildCard(msgEl, d);
  } else if (d.kind === "model3d" && d.job_id) {
    renderModel3dCard(msgEl, d.job_id);
  } else if (d.kind === "page" && d.url) {
    let row = msgEl.querySelector(".page-opened-row");
    if (!row) {
      row = document.createElement("div");
      row.className = "page-opened-row";
      msgEl.appendChild(row);
    }
    if (row.querySelector(`[data-url="${CSS.escape(d.url)}"]`)) return;
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "page-opened";
    chip.dataset.url = d.url;
    chip.title = d.url;
    const label = document.createElement("span");
    label.textContent = "Opened ";
    const name = document.createElement("strong");
    let host = "";
    try { host = new URL(d.url).hostname.replace(/^www\./, ""); } catch (_) { /* keep blank */ }
    name.textContent = d.title || host || d.url;
    chip.append(label, name);
    chip.addEventListener("click", () => openBrowser(d.url));
    row.appendChild(chip);
  } else if (d.kind === "code") {
    const box = document.createElement("div");
    box.className = "tool-code";
    const out = (d.stdout || "") + (d.stderr ? "\n" + d.stderr : "");
    const pre = document.createElement("pre");
    pre.className = "tool-code-output";
    pre.textContent =
      (out.trim() || "(ran, printed nothing)") +
      (d.timed_out ? "\n[killed: took too long]" : "");
    box.appendChild(pre);
    msgEl.appendChild(box);
  }
}

/* Everything that arrives between U+001E separators lands here. Four
   shapes share the channel (see stream_event() in app.py): tool
   progress, "this reply is an error/refusal, not an answer", "the
   fast channel is busy, retrying in N seconds", and a website build's
   files as they are written (kept in this browser - see builds.js). */
export function handleStreamEvent(msgEl, bubble, evt) {
  if (evt.event === "build") {
    backupBuild(evt);
    return;
  }
  if (evt.event === "reply") {
    // Recorded on the element so the code that runs after the stream
    // can withhold Copy / Save / Regenerate from a sentence the server
    // wrote in place of an answer, and reloading shows it the same way.
    markReplyKind(msgEl, evt.kind);
    return;
  }
  if (evt.event === "wait") {
    if (bubble.classList.contains("is-thinking")) {
      const label = bubble.querySelector(".thinking-label");
      if (label) {
        label.textContent = `Fast channel busy — retrying in ${evt.seconds}s`;
      }
    }
    return;
  }
  if (evt.tool) handleToolEvent(msgEl, evt);
}

export function markReplyKind(msgEl, kind) {
  if (!kind || kind === "text") return;
  msgEl.dataset.kind = kind;
  msgEl.classList.add("is-" + kind);
}

export function replyKindOf(msgEl) {
  return msgEl.dataset.kind || "text";
}

/* What happens once a reply has fully arrived: either the actions row,
   or nothing - an error and a refusal are not things to copy, save or
   regenerate. Shared by send, regenerate and the lost-thread retry so
   the three cannot disagree about it. */
/** The receipt for a reply that just finished streaming. The charge is
 *  settled on the server as the stream closes and saved on the turn, so
 *  it is read back from there rather than guessed from the balance. */
export async function attachReceipt(msgEl, threadId) {
  if (!threadId || replyKindOf(msgEl) !== "text") return;
  try {
    const thread = await getJSON(`/api/threads/${threadId}`);
    const last = [...(thread.messages || [])].reverse().find((m) => m.role === "assistant");
    if (last) renderReceipt(msgEl, last);
  } catch (_) { /* a receipt is a nicety; the reply is what matters */ }
}

export function finishReply(msgEl, bubble, fullText, { allowRegenerate }) {
  if (!fullText) {
    markReplyKind(msgEl, "error");
    renderContent(bubble, "No response received. Check the channel setup.");
    fullText = "x";
  }
  const kind = replyKindOf(msgEl);
  if (kind === "text") {
    addMessageActions(msgEl, bubble, { allowRegenerate });
    return;
  }
  // An error is the one non-answer worth acting on, and the action is
  // to ask again. A refusal and a notice get nothing: there is no
  // "try again" for a question the filter declined.
  if (kind === "error" && allowRegenerate) {
    const row = document.createElement("div");
    row.className = "msg-actions";
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "msg-action-btn msg-action-retry";
    retry.textContent = "Retry";
    retry.addEventListener("click", () => regenerateLast(msgEl));
    row.appendChild(retry);
    msgEl.appendChild(row);
  }
}

/* The waiting state. Built as real elements rather than a CSS pseudo so
   the three dots can carry independent animation delays, and so the
   label can say what is being waited for. Removed by clearThinking() the
   moment the first character of the reply arrives. */
export function showThinking(bubble, label) {
  if (!bubble) return;
  bubble.classList.add("is-thinking");
  const wrap = document.createElement("span");
  wrap.className = "thinking";
  const dots = document.createElement("span");
  dots.className = "thinking-dots";
  dots.append(document.createElement("i"), document.createElement("i"),
              document.createElement("i"));
  const text = document.createElement("span");
  text.className = "thinking-label";
  text.textContent = label || "Thinking";
  wrap.append(dots, text);
  bubble.replaceChildren(wrap);
}

export function clearThinking(bubble) {
  if (!bubble || !bubble.classList.contains("is-thinking")) return;
  bubble.classList.remove("is-thinking");
  bubble.replaceChildren();
}

export async function consumeStream(res, bubble) {
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  const msgEl = bubble.parentElement;
  // Tool events travel inside the text stream wrapped in U+001E pairs
  // (see tool_event() in app.py). They have to come out before anything
  // is rendered, and a pair can straddle two network chunks - so text
  // after an unmatched separator is held back rather than shown, or the
  // user would see a flash of raw JSON before it gets stripped.
  const SEP = "";   // U+001E RECORD SEPARATOR
  let buf = "";
  let visible = "";
  // One render per frame, not one per chunk - see StreamRenderer. The
  // old loop re-rendered the whole bubble, re-highlighted every code
  // block and re-ran KaTeX on every network chunk, so a long reply cost
  // more to draw with every token it gained.
  const renderer = new StreamRenderer(bubble);
  const scroller = chatLog.parentElement;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });

    for (;;) {
      const start = buf.indexOf(SEP);
      if (start === -1) break;
      const end = buf.indexOf(SEP, start + 1);
      if (end === -1) break;              // incomplete - wait for more
      visible += buf.slice(0, start);
      let evt = null;
      try {
        evt = JSON.parse(buf.slice(start + 1, end));
      } catch (_) {
        /* a malformed event is not worth breaking the reply over */
      }
      // A "wait" event is the one kind that should leave the thinking
      // indicator up - it is what the indicator is now reporting on. A
      // build's file backup is not shown at all, so it leaves it too.
      if (evt && evt.event !== "wait" && evt.event !== "build") clearThinking(bubble);
      if (evt) handleStreamEvent(msgEl, bubble, evt);
      buf = buf.slice(end + 1);
    }

    const cut = buf.indexOf(SEP);
    const sofar = visible + (cut === -1 ? buf : buf.slice(0, cut));
    // Only once there is something to show. renderContent() would blow
    // the indicator away by itself, but the is-thinking CLASS would
    // survive - leaving the shimmer running underneath the reply and the
    // caret suppressed for the rest of the stream.
    if (sofar) clearThinking(bubble);
    // Follow the reply only if the reader was already at the bottom.
    // Forcing the scroll on every chunk yanked the page away from
    // anyone who had scrolled up to re-read something.
    const nearBottom =
      scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 80;
    renderer.update(sofar);
    if (nearBottom) scroller.scrollTop = scroller.scrollHeight;
  }
  const cut = buf.indexOf(SEP);
  visible += cut === -1 ? buf : buf.slice(0, cut);
  renderer.finish(visible);
  return visible;
}

export async function sendChatMessage(text) {
  const model = modelSelect.value;
  // Deep mode always searches first; Quick still searches for messages
  // that obviously need current info, so switching to Quick isn't a
  // privacy/accuracy cliff, just less automatic about it.
  const useWebSearch = state.currentStrength === "deep" || shouldAutoSearch(text);
  const files = state.pendingAttachments;
  state.pendingAttachments = [];
  renderAttachChips();

  const userBubble = addMessage("user", text);
  renderMsgAttachments(userBubble.parentElement, files);
  const bubble = addMessage("assistant", "", state.activeProvider, model);
  const msgEl = bubble.parentElement;
  msgEl.classList.add("streaming");
  sendBtn.classList.add("is-streaming");
  sendBtn.disabled = false;
  sendBtn.title = "Stop generating";
  topbarModelChip.textContent = model;
  // Named for what is actually happening: Deep mode searches the web
  // before it writes anything, and "Thinking" during a search is the
  // kind of small lie that makes a wait feel longer than it is.
  showThinking(bubble, useWebSearch ? "Searching the web" : "Thinking");

  const controller = new AbortController();
  state.activeStreamController = controller;

  let webResults = [];

  try {
    if (useWebSearch) {
      const status = document.createElement("div");
      status.className = "search-status";
      status.innerHTML =
        '<span class="spin-dot"></span><span>searching the web…</span>';
      msgEl.appendChild(status);
      try {
        const sres = await fetch("/api/web-search", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ query: text }),
          signal: controller.signal,
        });
        const sdata = await sres.json().catch(() => ({}));
        webResults = sdata.results || [];
      } catch (err) {
        if (err.name === "AbortError") throw err;
        webResults = [];
      }
      status.remove();
      renderSourceChips(msgEl, webResults);
    }

    const res = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        thread_id: state.currentThreadId,
        provider: state.activeProvider,
        model,
        message: text,
        web_results: webResults,
        attachments: files,
        page_url: currentPageUrl(),
        strength: state.currentStrength,
      }),
      signal: controller.signal,
    });

    if (!res.ok) {
      const data = await res.json().catch(() => ({}));

      // "Unknown thread" means the server no longer recognises this
      // conversation as ours - almost always a dropped session cookie
      // rather than a real fault. In-app browsers (the one Instagram
      // opens for a link in a bio) tear their storage down between
      // navigations, so the thread was created as one guest and the
      // message arrived as another.
      //
      // The cookie is persistent now, which should stop this at source.
      // This is the second line of defence: rather than show a stranger
      // an error they can do nothing about on their first ever message,
      // start a fresh thread and send it again. Once only - a second
      // failure is something else, and hiding it would be worse.
      if (
        res.status === 400 &&
        /unknown thread/i.test(data.error || "") &&
        !state.retriedAfterLostThread
      ) {
        state.retriedAfterLostThread = true;
        state.currentThreadId = null;
        await ensureThread();
        const retry = await fetch("/api/chat", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            thread_id: state.currentThreadId,
            provider: state.activeProvider,
            model,
            message: text,
            web_results: webResults,
            attachments: files,
            page_url: currentPageUrl(),
            strength: state.currentStrength,
          }),
          signal: controller.signal,
        });
        if (retry.ok) {
          const retried = await consumeStream(retry, bubble);
          finishReply(msgEl, bubble, retried, { allowRegenerate: true });
          return;
        }
      }

      renderContent(bubble, data.error || "Something went wrong.");
      if (data.credits) renderCredits(data.credits);
      return;
    }

    const fullText = await consumeStream(res, bubble);
    finishReply(msgEl, bubble, fullText, { allowRegenerate: true });
    attachReceipt(msgEl, state.currentThreadId);
  } catch (err) {
    if (err.name === "AbortError") {
      if (!bubble.textContent) renderContent(bubble, "[Stopped]");
      else addMessageActions(msgEl, bubble, { allowRegenerate: true });
    } else {
      markReplyKind(msgEl, "error");
      renderContent(bubble, "Something went wrong reaching the server.");
    }
  } finally {
    state.activeStreamController = null;
    sendBtn.classList.remove("is-streaming");
    sendBtn.title = "Send";
    bubble.parentElement.classList.remove("streaming");
    sendBtn.disabled = false;
    loadThreadList();
    loadCredits();
  }
}

/** Top-level statements this module's section used to run as the
 *  script loaded - listeners, immediate calls - in the same order.
 *  Called from app.js once every module has been evaluated. */
export function mountChat() {
  sendBtn.addEventListener("click", (e) => {
    if (state.activeStreamController) {
      e.preventDefault();
      state.activeStreamController.abort();
    }
  });

  chatForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (state.activeStreamController) return; // send button is in stop mode right now
    const text = messageInput.value.trim();
    if (!text || !state.activeProvider) return;
    try {
      await ensureThread();
    } catch (err) {
      // The text stays in the box; the person can try again.
      toast(explain(err, "Could not start a conversation."), { kind: "error" });
      return;
    }
    messageInput.value = "";
    messageInput.style.height = "auto";
    if (state.currentBay === "image") await sendImagePrompt(text);
    else await sendChatMessage(text);
  });

}
