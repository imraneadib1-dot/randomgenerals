/* ----------------------------------------------------------------
   HTML preview
   ----------------------------------------------------------------
   Renders a generated page in a sandboxed iframe.

   srcdoc plus a sandbox that grants scripts but NOT same-origin. That
   combination is what makes this safe to offer: the page runs, so a
   generated site with tabs or a menu actually works, but it is in an
   opaque origin - it cannot read this document, cannot touch cookies or
   localStorage, and cannot call the API with the visitor's session.

   allow-scripts together with allow-same-origin would undo all of that,
   which is why they are never both listed.
   ---------------------------------------------------------------- */
export function isPreviewable(lang, content) {
  if (!content) return false;
  const l = (lang || "").toLowerCase();
  if (l !== "html" && l !== "htm") return false;
  // A fragment is not a page. Previewing one shows a bare line of text
  // on white and looks broken, so the button only appears for something
  // that is actually a document.
  return /<html[\s>]|<!doctype html/i.test(content);
}

const VOID_TAGS = new Set(["area", "base", "br", "col", "embed", "hr", "img", "input",
  "link", "meta", "param", "source", "track", "wbr"]);
const RAW_TEXT = new Set(["script", "style", "textarea", "title"]);

/** A page cut off part-way, made renderable: a tag cut in half at the
 *  very end is dropped, an open comment is closed, and every element
 *  still open is closed in order. Used for the PREVIEW only - the code
 *  itself is kept exactly as the model wrote it. A complete document
 *  comes back untouched. */
export function closeOpenTags(html) {
  let s = String(html || "");
  if (/<\/html>\s*$/i.test(s)) return s;
  s = s.replace(/<\/?[a-zA-Z][^<>]*$/, "");     // "<div class="hero" - cut mid-tag
  const stack = [];
  const re = /<!--[\s\S]*?(-->|$)|<(\/?)([a-zA-Z][\w-]*)\b[^>]*?(\/?)>/g;
  let m;
  while ((m = re.exec(s))) {
    if (!m[3]) {                                   // a comment
      if (m[1] !== "-->") { s += "-->"; break; }   // ...cut off inside it
      continue;
    }
    const name = m[3].toLowerCase();
    if (m[2]) {
      const i = stack.lastIndexOf(name);
      if (i !== -1) stack.length = i;
      continue;
    }
    if (VOID_TAGS.has(name) || m[4]) continue;
    stack.push(name);
    if (RAW_TEXT.has(name)) {
      // Its content is not markup: jump to its end tag, or stop here
      // when the cut came inside it.
      const end = s.toLowerCase().indexOf("</" + name, re.lastIndex);
      if (end === -1) break;
      re.lastIndex = end;
    }
  }
  return s + stack.reverse().map((n) => `</${n}>`).join("");
}

export function downloadBlob(content, filename, mime) {
  const blob = new Blob([content], { type: mime });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  // Revoked on a timer rather than immediately: Chrome cancels an
  // in-flight download if the blob URL is released too early.
  setTimeout(() => URL.revokeObjectURL(a.href), 10000);
}

export function downloadHtml(content) {
  downloadBlob(content, "page.html", "text/html");
}

/** A filename from the note's own first heading, so a folder of these
 *  is readable without opening them. */
export function noteFilename(md) {
  const heading = (md.match(/^\s*#{1,3}\s+(.+)$/m) || [])[1];
  const firstLine = (md.trim().split("\n")[0] || "").replace(/[#*_`>]/g, "");
  const base = (heading || firstLine || "note")
    .replace(/\$+[^$]*\$+/g, "")
    .replace(/[\\/:*?"<>|]/g, "")
    .trim()
    .slice(0, 60)
    .replace(/\s+/g, "-")
    .toLowerCase();
  return (base || "note") + ".md";
}

export function openPreview(content) {
  const existing = document.getElementById("htmlPreview");
  if (existing) existing.remove();

  const wrap = document.createElement("div");
  wrap.className = "html-preview";
  wrap.id = "htmlPreview";

  const bar = document.createElement("div");
  bar.className = "html-preview-bar";

  const title = document.createElement("span");
  title.textContent = "Preview";
  bar.appendChild(title);

  const spacer = document.createElement("span");
  spacer.style.flex = "1";
  bar.appendChild(spacer);

  const openBtn = document.createElement("button");
  openBtn.className = "copy-btn";
  openBtn.textContent = "Open in tab";
  openBtn.onclick = () => {
    const blob = new Blob([content], { type: "text/html" });
    window.open(URL.createObjectURL(blob), "_blank", "noopener");
  };
  bar.appendChild(openBtn);

  const closeBtn = document.createElement("button");
  closeBtn.className = "copy-btn";
  closeBtn.textContent = "Close";
  closeBtn.onclick = () => wrap.remove();
  bar.appendChild(closeBtn);

  const frame = document.createElement("iframe");
  frame.className = "html-preview-frame";
  frame.setAttribute("sandbox", "allow-scripts allow-forms allow-popups");
  frame.setAttribute("referrerpolicy", "no-referrer");
  frame.srcdoc = content;

  wrap.appendChild(bar);
  wrap.appendChild(frame);
  document.body.appendChild(wrap);

  const onKey = (e) => {
    if (e.key === "Escape") {
      wrap.remove();
      document.removeEventListener("keydown", onKey);
    }
  };
  document.addEventListener("keydown", onKey);
}

/** Top-level statements this module's section used to run as the
 *  script loaded - listeners, immediate calls - in the same order.
 *  Called from app.js once every module has been evaluated. */
export function mountPreview() {
  // nothing ran at load in this section
}
