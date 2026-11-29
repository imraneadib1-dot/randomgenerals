/* The agent workspace (templates/workspace.html).

   /workspace        start screen: say what to build, see past workspaces
   /workspace/<id>   one project, live:
     left    files, each with a dot for the agent that last wrote it
     middle  Monaco (the editor VS Code is built on) with tabs; hand
             edits saved with Ctrl/Cmd+S; "ask the agent" to revise
     right   Agents (status, what each is doing, tokens, the message
             log, the integration review) and Preview (the frontend in a
             sandboxed iframe, its API answered from contract/api.json)

   Progress comes from GET /api/workspaces/<id>/events?after=<last id>:
   asked every second while a run is going, so a closed tab or a dropped
   connection simply catches up. Generated code only ever runs inside the
   sandboxed preview iframe - never on the server, never in this page. */
(function () {
  "use strict";

  const WS = document.body.dataset.ws || "";
  const MONACO = "https://cdn.jsdelivr.net/npm/monaco-editor@0.52.2/min";
  // Keys are the agents' ids (agents/orchestrator.py); people see the roles.
  const AGENTS = ["architect", "frontend", "backend", "reviewer"];
  const WHO = { architect: "Planner", backend: "Backend", frontend: "Builder", reviewer: "Reviewer",
    you: "You", connectors: "Connectors" };
  const $app = document.getElementById("app");

  /* ---- small helpers ---------------------------------------------- */
  function h(tag, attrs, ...kids) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v == null || v === false) continue;
      if (k === "class") n.className = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else if (k === "text") n.textContent = v;
      else n.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat()) if (kid != null && kid !== false) n.append(kid);
    return n;
  }
  async function api(method, url, body) {
    const res = await fetch(url, {
      method, headers: body ? { "Content-Type": "application/json" } : {},
      body: body ? JSON.stringify(body) : undefined,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || "The server answered " + res.status);
    return data;
  }
  const langOf = (p) => ({ html: "html", css: "css", js: "javascript", json: "json", py: "python", md: "markdown" })[
    (p.split(".").pop() || "").toLowerCase()] || "plaintext";
  const darkMode = () => window.matchMedia("(prefers-color-scheme: dark)").matches;
  const k = (n) => (n >= 10000 ? Math.round(n / 1000) + "k" : n >= 1000 ? (n / 1000).toFixed(1) + "k" : String(n));

  /* ================================================================
     START SCREEN
     ================================================================ */
  async function startScreen() {
    /* The Connectors panel: what this build may use. Paid ones ask before
       spending, and only up to the limit set here. */
    const panel = h("details", { class: "connectors" }, h("summary", { text: "Connectors for this build" }));
    const budget = h("input", { type: "number", min: "0", step: "0.25", value: "0.50",
      "aria-label": "Spending limit per build in US dollars" });
    api("GET", "/api/plugins").then((data) => {
      budget.max = String(data.budget_max_usd);
      budget.value = String(data.budget_usd);
      const list = h("div", { class: "connector-list" });
      data.connectors.forEach((c) => {
        const usable = c.available && !c.locked;
        const box = h("input", { type: "checkbox", value: c.name, disabled: !usable });
        box.checked = usable && c.default_on;
        list.append(h("label", { class: "connector" + (usable ? "" : " is-off"), title: c.why || c.description },
          box, h("span", { class: "connector-name", text: c.name }),
          h("span", { class: "connector-desc", text: c.description }),
          h("span", { class: "connector-tag", text: !c.available ? "not set up"
            : c.locked ? "Pro" : c.paid ? "paid - asks first" : "free" })));
      });
      panel.append(list, h("label", { class: "connector-budget" },
        h("span", { text: "Spending limit for paid connectors, per build ($)" }), budget));
    }).catch(() => panel.append(h("p", { class: "muted", text: "Connectors could not be listed." })));
    const box = h("textarea", {
      placeholder: "Build a landing page for my bakery with a contact form that saves messages…",
      "aria-label": "What should the agents build?",
    });
    // From the chat's "Website building" button: what was typed there.
    box.value = new URLSearchParams(location.search).get("q") || "";
    const msg = h("p", { class: "muted" });
    const go = h("button", { class: "btn primary", type: "button", text: "Build it" });
    go.addEventListener("click", async () => {
      go.disabled = true;
      msg.textContent = "Starting the agents…";
      msg.className = "muted";
      try {
        const r = await api("POST", "/api/workspaces", {
          request: box.value,
          connectors: [...panel.querySelectorAll("input[type=checkbox]:checked")].map((i) => i.value),
          budget_usd: Number(budget.value) || 0,
        });
        location.href = r.url;
      } catch (e) {
        msg.textContent = e.message;
        msg.className = "error";
        go.disabled = false;
      }
    });
    const list = h("div", { class: "ws-list" });
    $app.append(h("main", { class: "start" },
      h("p", {}, h("a", { href: "/app", text: "← Back to chat" })),
      h("h1", { text: "Three agents, one website" }),
      h("p", { class: "sub", text: "An architect writes the plan and the contract, then a backend and a frontend agent build it side by side - and check each other's work." }),
      box,
      h("div", { class: "row" }, go, msg),
      panel,
      h("div", { class: "agents-legend" },
        AGENTS.map((a) => h("span", {}, h("i", { class: "dot " + a }), WHO[a]))),
      h("h2", { text: "Your workspaces", style: "font-size:16px;margin:0 0 10px" }),
      list));
    try {
      const { workspaces } = await api("GET", "/api/workspaces");
      if (!workspaces.length) list.append(h("p", { class: "muted", text: "None yet." }));
      workspaces.forEach((w) => list.append(h("a", { class: "ws-item", href: "/workspace/" + w.id },
        h("span", { text: w.title || "Untitled" }),
        h("span", { class: "state " + w.state, text: w.state.replace(/_/g, " ") }))));
    } catch (e) {
      list.append(h("p", { class: "error", text: e.message }));
    }
  }

  /* ================================================================
     THE WORKSPACE
     ================================================================ */
  const S = {
    view: null, lastEvent: 0, open: [], active: null, saved: {}, models: {},
    monaco: null, editor: null, doing: {}, log: [], polling: false, sideTab: "agents",
    approval: null, assets: {},
  };
  let refs = {};

  function layout() {
    const r = refs;
    r.title = h("div", { class: "title" });
    r.state = h("span", { class: "state" });
    r.resume = h("button", { class: "btn", type: "button", text: "Resume", hidden: true,
      title: "Carry on from where it stopped - the plan and finished files are kept",
      onclick: resumeBuild });
    r.zip = h("a", { class: "btn", href: `/api/workspaces/${WS}/zip`, download: "" },
      h("span", { class: "label", text: "Download " }), ".zip");
    r.tree = h("div", { class: "tree", role: "tree", "aria-label": "Files" });
    r.tabs = h("div", { class: "tabs", role: "tablist" });
    r.editorHost = h("div", { id: "editor" });
    r.emptyEditor = h("div", { class: "empty-editor", text: "Pick a file on the left." });
    r.askWho = h("span", { class: "who" });
    r.askInput = h("input", { placeholder: "Ask the agent to change this file…", "aria-label": "Instruction for the agent" });
    r.askBtn = h("button", { class: "btn", type: "button", text: "Ask" });
    r.saveBtn = h("button", { class: "btn", type: "button", text: "Save", title: "Save your edit (Ctrl+S)" });
    r.askMsg = h("div", { class: "msg muted" });
    r.agents = h("div");
    r.summary = h("div");
    r.issues = h("div", { class: "issues" });
    r.log = h("div", { class: "log" });
    r.frame = h("iframe", {
      id: "previewFrame", title: "Preview of the site",
      // Scripts run, but in an opaque origin: no cookies, no storage of
      // this site's, nothing of the page around it.
      sandbox: "allow-scripts allow-forms allow-modals allow-popups",
    });
    r.previewNote = h("div", { class: "preview-note",
      text: "Preview - the site's API is answered from contract/api.json (sample data, not the real backend)." });

    const sideTabs = ["agents", "preview"].map((t) => h("button", {
      class: "side-tab" + (t === S.sideTab ? " active" : ""), type: "button", text: t === "agents" ? "Agents" : "Preview",
      onclick: () => showSide(t),
    }));
    r.sideTabs = sideTabs;
    r.approval = h("div");
    r.assets = h("div", { class: "issues" });
    r.agentsBody = h("div", { class: "side-body" }, r.approval, r.agents, r.summary,
      h("div", { class: "section-title", text: "Images and videos" }), r.assets,
      h("div", { class: "section-title", text: "What the checks found" }), r.issues,
      h("div", { class: "section-title", text: "Messages" }), r.log);
    r.previewBody = h("div", { class: "side-body", hidden: true },
      h("div", { class: "preview-wrap" }, r.previewNote, r.frame));

    r.panes = {
      files: h("section", { class: "pane", "aria-label": "Files" },
        h("div", { class: "pane-head", text: "Files" }), r.tree,
        h("div", { class: "legend" }, ["architect", "frontend", "backend", "reviewer", "you"].map((a) =>
          h("span", {}, h("i", { class: "dot " + a }), WHO[a])))),
      code: h("section", { class: "pane", "aria-label": "Editor" }, r.tabs, r.emptyEditor, r.editorHost,
        h("div", { class: "ask" }, r.askWho, r.askInput, r.askBtn, r.saveBtn, r.askMsg)),
      side: h("section", { class: "pane", "aria-label": "Agents and preview" },
        h("div", { class: "side-tabs" }, sideTabs), r.agentsBody, r.previewBody),
    };
    const mobile = h("nav", { class: "mobile-tabs" }, [["files", "Files"], ["code", "Code"], ["side", "Agents"]].map(
      ([pane, label]) => h("button", { type: "button", text: label, "data-pane": pane, onclick: () => showPane(pane) })));
    r.mobile = mobile;
    $app.append(h("div", { class: "ide" },
      h("header", { class: "bar" }, h("a", { class: "btn", href: "/workspace", title: "All workspaces", text: "←" }),
        r.title, r.state, r.resume, r.zip),
      mobile,
      h("div", { class: "main" }, r.panes.files, r.panes.code, r.panes.side)));
    showPane("code");
    r.editorHost.style.display = "none";
    r.askBtn.addEventListener("click", askAgent);
    r.askInput.addEventListener("keydown", (e) => { if (e.key === "Enter") askAgent(); });
    r.saveBtn.addEventListener("click", saveActive);
  }

  function showPane(name) {
    Object.entries(refs.panes).forEach(([n, el]) => el.classList.toggle("show", n === name));
    refs.mobile.querySelectorAll("button").forEach((b) => b.classList.toggle("active", b.dataset.pane === name));
    if (S.editor) setTimeout(() => S.editor.layout(), 0);
  }
  function showSide(tab) {
    S.sideTab = tab;
    refs.sideTabs.forEach((b) => b.classList.toggle("active", b.textContent.toLowerCase() === tab));
    refs.agentsBody.hidden = tab !== "agents";
    refs.previewBody.hidden = tab !== "preview";
    if (tab === "preview") renderPreview();
  }

  // Waiting in line counts as running: nothing may be edited or asked
  // until the run is over.
  const running = () => S.view && ["running", "queued", "new"].includes(S.view.state);

  /* ---- drawing what the server says --------------------------------- */
  function render() {
    const v = S.view;
    refs.title.textContent = v.title || "Workspace";
    document.title = (v.title || "Workspace") + " — Agent workspace";
    refs.state.className = "state " + v.state;
    refs.state.textContent = v.state === "queued"
      ? (v.queue_position ? `in line · #${v.queue_position}` : "in line")
      : { running: "agents working", done: "done", done_with_issues: "done, with issues",
        failed: "failed", interrupted: "interrupted", new: "starting" }[v.state] || v.state;
    // Opened before any file existed: show the page as soon as it does.
    if (!S.active && S.monaco) {
      const first = ["index.html", "backend/app.py"].find((p) => v.files[p]);
      if (first) openFile(first);
    }
    renderTree();
    renderAgents();
    renderIssues();
    renderAsk();
    syncModels();
    if (S.sideTab === "preview") renderPreview();
  }

  function renderTree() {
    const v = S.view;
    const paths = Object.keys(v.files).sort((a, b) => {
      const da = a.includes("/") ? a.split("/")[0] : "", db = b.includes("/") ? b.split("/")[0] : "";
      return da === db ? a.localeCompare(b) : (da === "" ? -1 : db === "" ? 1 : da.localeCompare(db));
    });
    const flagged = new Set((v.issues || []).map((i) => i.path));
    refs.tree.replaceChildren();
    let folder = null;
    paths.forEach((p) => {
      const dir = p.includes("/") ? p.slice(0, p.lastIndexOf("/")) : "";
      if (dir !== folder) {
        folder = dir;
        if (dir) refs.tree.append(h("div", { class: "tree-folder", text: dir + "/" }));
      }
      const author = v.authors[p] || v.owners[p] || "";
      refs.tree.append(h("button", {
        class: "tree-file" + (p === S.active ? " active" : ""), type: "button", role: "treeitem",
        title: `${p} - written by ${WHO[author] || "?"}`, onclick: () => { openFile(p); showPane("code"); },
      }, h("i", { class: "dot " + author }), h("span", { class: "name", text: p.split("/").pop() }),
      flagged.has(p) ? h("span", { class: "flag", text: "●", title: "Has an open issue" }) : null));
    });
    if (!paths.length) refs.tree.append(h("p", { class: "muted", style: "padding:8px", text: "The architect is planning…" }));
  }

  function renderAgents() {
    const v = S.view;
    refs.agents.replaceChildren(...AGENTS.map((a) => {
      const st = (v.status || {})[a] || "waiting";
      const u = (v.usage || {})[a];
      return h("div", { class: "agent-card" },
        h("div", { class: "agent-head" }, h("i", { class: "dot " + a }), h("strong", { text: WHO[a] }),
          h("span", { class: "agent-status " + st, text: st })),
        h("p", { class: "agent-doing", text: S.doing[a] || {
          architect: "Plans the site: sections, copy, colours, fonts, images, and the API.",
          frontend: "Builds the page from the plan.",
          backend: "Builds the server, when the site needs one.",
          reviewer: "Checks the page and fixes what it finds." }[a] }),
        u ? h("p", { class: "agent-meta", text: `${u.calls} call${u.calls === 1 ? "" : "s"} · ${k(u.in)} in / ${k(u.out)} out tokens`
          + (u.models && u.models.length ? " · " + u.models.map((m) => m.split(":").pop()).join(", ") : "") }) : null);
    }));
    refs.summary.replaceChildren(...(S.summary ? [h("div", { class: "summary", text: S.summary })] : []));
    renderApproval();
    renderAssets();
    refs.resume.hidden = !["failed", "interrupted", "done_with_issues"].includes(v.state);
    refs.log.replaceChildren(...S.log.slice(-60).reverse().map((m) => h("div", { class: "log-item" },
      h("span", { class: "from" }, h("i", { class: "dot " + (m.from in WHO ? m.from : "") }), m.from + " → " + m.to),
      h("span", { text: m.text }))));
    if (!S.log.length) refs.log.append(h("p", { class: "muted", style: "margin:0", text: "Nothing yet." }));
  }

  /* A paid connector waiting for a yes: what, from whom, for how much. */
  function renderApproval() {
    const a = S.approval;
    if (!a) { refs.approval.replaceChildren(); return; }
    const yes = h("button", { class: "btn primary", type: "button", text: `Approve $${a.total_usd.toFixed(2)}` });
    const no = h("button", { class: "btn", type: "button", text: "Use placeholders" });
    const decide = async (approve) => {
      yes.disabled = no.disabled = true;
      try {
        await api("POST", `/api/workspaces/${WS}/approve`, { approve });
        S.approval = null;
        render();
      } catch (e) {
        yes.disabled = no.disabled = false;
        refs.approval.append(h("p", { class: "error", text: e.message }));
      }
    };
    yes.addEventListener("click", () => decide(true));
    no.addEventListener("click", () => decide(false));
    refs.approval.replaceChildren(h("div", { class: "approval" },
      h("strong", { text: "Paid connectors want to run" }),
      ...a.items.map((i) => h("p", { class: "muted", text: `${i.connector}: a ${i.kind} for "${i.id}" - about $${i.usd.toFixed(2)}` })),
      h("p", { class: "muted", text: `Total about $${a.total_usd.toFixed(2)} (this build's limit is $${a.budget_usd.toFixed(2)}). Without a yes in 5 minutes, placeholders are used.` }),
      h("div", { class: "row" }, yes, no)));
  }

  function renderAssets() {
    const list = Object.values(S.assets);
    const words = { working: "being made", done: "made", failed: "failed, placeholder used", placeholder: "placeholder" };
    refs.assets.replaceChildren(...list.map((x) => h("div", { class: "issue" },
      h("code", { text: x.id }), ` - ${x.kind || "asset"}: ${words[x.status] || x.status}`
        + (x.connector ? ` (${x.connector})` : "")
        + (x.cost_usd ? ` · $${Number(x.cost_usd).toFixed(2)}` : "") + (x.note ? ` - ${x.note}` : ""))));
    if (!list.length) refs.assets.append(h("p", { class: "muted", style: "margin:0", text: "None asked for yet." }));
  }

  async function resumeBuild() {
    refs.resume.disabled = true;
    try {
      await api("POST", `/api/workspaces/${WS}/resume`);
      S.view.state = "running";
      S.summary = "Picking up where it stopped.";
      render();
      poll();
    } catch (e) {
      S.summary = e.message;
      render();
    } finally {
      refs.resume.disabled = false;
    }
  }

  function renderIssues() {
    const issues = S.view.issues || [];
    refs.issues.replaceChildren(...issues.map((i) => h("div", { class: "issue" },
      h("i", { class: "dot " + (i.owner || ""), style: "display:inline-block;margin-right:6px" }),
      h("code", { text: i.path }), " - ", i.issue)));
    if (!issues.length) {
      refs.issues.append(h("p", { class: "muted", style: "margin:0", text:
        running() ? "Runs when both builders finish." : "No mismatches." }));
    }
  }

  function ownerOf(p) {
    return (S.view.owners || {})[p] || (p.startsWith("backend/") ? "backend" : p.startsWith("contract/") ? "architect" : "frontend");
  }

  function renderAsk() {
    const p = S.active;
    const owner = p ? ownerOf(p) : null;
    const canAsk = p && (owner === "backend" || owner === "frontend") && !running();
    refs.askWho.replaceChildren(...(owner ? [h("i", { class: "dot " + owner }), WHO[owner]] : []));
    refs.askInput.disabled = refs.askBtn.disabled = !canAsk;
    refs.askInput.placeholder = !p ? "Open a file to ask its agent to change it…"
      : owner === "architect" ? "The contract is the architect's - it changes through the agents."
        : running() ? "Wait for the agents to finish…" : `Ask the ${owner} agent to change ${p.split("/").pop()}…`;
    const editable = p && owner !== "architect" && !running();
    refs.saveBtn.disabled = !editable || !isDirty(p);
    if (S.editor) S.editor.updateOptions({ readOnly: !editable });
  }

  /* ---- the editor --------------------------------------------------- */
  function loadMonaco() {
    return new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = MONACO + "/vs/loader.js";
      s.onerror = () => reject(new Error("The editor could not load."));
      s.onload = () => {
        // Monaco's workers are on another origin: start each from a
        // same-origin data: URL that imports it.
        window.MonacoEnvironment = { getWorkerUrl: () => "data:text/javascript;charset=utf-8," + encodeURIComponent(
          `self.MonacoEnvironment={baseUrl:'${MONACO}/'};importScripts('${MONACO}/vs/base/worker/workerMain.js');`) };
        window.require.config({ paths: { vs: MONACO + "/vs" } });
        window.require(["vs/editor/editor.main"], () => resolve(window.monaco), reject);
      };
      document.head.append(s);
    });
  }

  function isDirty(p) {
    const m = S.models[p];
    return !!(m && S.saved[p] !== undefined && m.getValue() !== S.saved[p]);
  }

  function syncModels() {
    if (!S.monaco) return;
    for (const [p, body] of Object.entries(S.view.files)) {
      const m = S.models[p];
      if (!m) continue;
      // An agent's new version replaces the editor's - unless you are
      // in the middle of your own edit, which is never thrown away.
      if (S.saved[p] !== body && !isDirty(p)) {
        m.setValue(body);
        S.saved[p] = body;
      }
    }
    renderTabs();
  }

  function openFile(p) {
    if (!S.view.files[p]) return;
    if (!S.open.includes(p)) S.open.push(p);
    S.active = p;
    refs.emptyEditor.style.display = "none";
    refs.editorHost.style.display = "";
    if (S.monaco) {
      if (!S.models[p]) {
        S.models[p] = S.monaco.editor.createModel(S.view.files[p], langOf(p), S.monaco.Uri.parse("file:///" + p));
        S.saved[p] = S.view.files[p];
        S.models[p].onDidChangeContent(() => { renderTabs(); renderAsk(); });
      }
      S.editor.setModel(S.models[p]);
    }
    renderTree();
    renderTabs();
    renderAsk();
  }

  function closeTab(p) {
    if (isDirty(p) && !confirm(`Close ${p} without saving your edit?`)) return;
    S.open = S.open.filter((x) => x !== p);
    if (S.models[p]) { S.models[p].dispose(); delete S.models[p]; delete S.saved[p]; }
    if (S.active === p) {
      S.active = S.open[S.open.length - 1] || null;
      if (S.active) openFile(S.active);
      else { refs.editorHost.style.display = "none"; refs.emptyEditor.style.display = ""; renderTabs(); renderAsk(); renderTree(); }
    } else renderTabs();
  }

  function renderTabs() {
    refs.tabs.replaceChildren(...S.open.map((p) => h("div", {
      class: "tab" + (p === S.active ? " active" : "") + (isDirty(p) ? " dirty" : ""), role: "tab",
      "aria-selected": String(p === S.active), onclick: () => openFile(p),
    }, h("i", { class: "dot " + ((S.view.authors || {})[p] || "") }), h("span", { class: "name", text: p.split("/").pop(), title: p }),
    h("button", { class: "x", type: "button", "aria-label": "Close " + p, text: "×",
      onclick: (e) => { e.stopPropagation(); closeTab(p); } }))));
  }

  async function saveActive() {
    const p = S.active;
    if (!p || !isDirty(p) || running()) return;
    const body = S.models[p].getValue();
    refs.saveBtn.disabled = true;
    try {
      await api("PUT", `/api/workspaces/${WS}/files`, { path: p, body });
      S.saved[p] = body;
      S.view.files[p] = body;
      S.view.authors[p] = "you";
      S.view.human_edits[p] = new Date().toISOString();
      refs.askMsg.textContent = `Saved. The ${ownerOf(p)} agent will be told about your edit.`;
      refs.askMsg.className = "msg muted";
      render();
    } catch (e) {
      refs.askMsg.textContent = e.message;
      refs.askMsg.className = "msg error";
    }
    renderAsk();
  }

  async function askAgent() {
    const p = S.active;
    const text = refs.askInput.value.trim();
    if (!p || !text || running()) return;
    if (isDirty(p)) await saveActive();
    refs.askBtn.disabled = true;
    try {
      await api("POST", `/api/workspaces/${WS}/revise`, { path: p, instruction: text });
      refs.askInput.value = "";
      refs.askMsg.textContent = `The ${ownerOf(p)} agent is on it.`;
      refs.askMsg.className = "msg muted";
      S.view.state = "running";
      S.summary = "";
      render();
      poll();
    } catch (e) {
      refs.askMsg.textContent = e.message;
      refs.askMsg.className = "msg error";
      refs.askBtn.disabled = false;
    }
  }

  /* ---- the preview -------------------------------------------------- */
  /* The page with its own CSS and JS inlined, and a fetch() stand-in that
     answers /api/ the way contract/api.json says: required fields are
     checked, and replies are built from the response schema. Nothing
     the agents wrote for the server runs anywhere. */
  /* Runs INSIDE the preview iframe (its source is injected there):
     answers fetch('/api/...') from the contract's endpoints. */
  function contractServer(EPS) {
    const store = {};
    let next = 1;
    const matcher = (p) => new RegExp("^" + String(p).replace(/[.*+?^$()|[\]\\]/g, "\\$&")
      .replace(/\\\{[^}]*\\\}|<[^>]*>/g, "[^/]+") + "/?$");
    const sample = (s, body, depth) => {
      s = s || {};
      if ((depth || 0) > 4) return null;
      if (s.enum) return s.enum[0];
      const t = Array.isArray(s.type) ? s.type[0] : s.type;
      if (t === "object" || s.properties) {
        const o = {};
        for (const key of Object.keys(s.properties || {})) {
          o[key] = body && key in body ? body[key] : sample(s.properties[key], null, (depth || 0) + 1);
        }
        return o;
      }
      if (t === "array") return [sample(s.items, null, (depth || 0) + 1)];
      if (t === "integer" || t === "number") return next;
      if (t === "boolean") return true;
      if (s.format === "email") return "you@example.com";
      if (s.format === "date-time") return new Date().toISOString();
      return s.example || "Sample";
    };
    const reply = (status, obj) => Promise.resolve(new Response(JSON.stringify(obj),
      { status, headers: { "Content-Type": "application/json" } }));
    const real = window.fetch;
    window.fetch = function (u, o) {
      o = o || {};
      let path = String((u && u.url) || u).replace(/^https?:\/\/[^/]+/, "").split("?")[0];
      if (path.charAt(0) !== "/") path = "/" + path.replace(/^\.\//, "");
      if (path.indexOf("/api/") !== 0) return real.apply(this, arguments);
      const method = String(o.method || (u && u.method) || "GET").toUpperCase();
      const ep = EPS.find((e) => String(e.method).toUpperCase() === method && matcher(e.path).test(path));
      if (!ep) return reply(404, { error: "Not in contract/api.json: " + method + " " + path });
      let body = {};
      try { body = o.body ? JSON.parse(o.body) : {}; } catch (_) {
        if (o.body && o.body.forEach) o.body.forEach((v, key) => { body[key] = v; });
      }
      const missing = ((ep.request || {}).required || [])
        .filter((f) => body[f] == null || String(body[f]).trim() === "");
      if (missing.length) return reply(400, { error: missing[0] + " is required" });
      store[ep.path] = store[ep.path] || [];
      if (method === "GET") {
        const r = ep.response || {};
        return reply(200, r.type === "array" && store[ep.path].length ? store[ep.path] : sample(r, null));
      }
      const item = sample(ep.response || {}, body);
      if (item && typeof item === "object" && "id" in item) item.id = next;
      next += 1;
      store[ep.path].push(item);
      return reply(method === "POST" ? 201 : 200, item);
    };
    const tag = document.createElement("div");
    tag.textContent = "Preview · API answered from the contract";
    tag.style.cssText = "position:fixed;left:8px;bottom:8px;z-index:2147483647;font:500 11px system-ui;"
      + "padding:5px 8px;border-radius:7px;background:rgba(9,9,11,.8);color:#fafafa;pointer-events:none";
    document.addEventListener("DOMContentLoaded", () => document.body.appendChild(tag));
  }

  function previewShim(apiSpec) {
    const eps = JSON.stringify((apiSpec && apiSpec.endpoints) || []).replace(/</g, "\\u003c");
    return "<script>(" + contractServer.toString() + ")(" + eps + ");<\/script>";
  }

  let previewTimer = null;
  function renderPreview() {
    clearTimeout(previewTimer);
    previewTimer = setTimeout(() => {
      const files = Object.assign({}, S.view.files);
      for (const p of Object.keys(S.models)) files[p] = S.models[p].getValue();   // unsaved edits show too
      const page = files["index.html"] != null ? "index.html"
        : Object.keys(files).find((p) => /\.html?$/.test(p) && !p.startsWith("backend/"));
      if (!page) {
        refs.frame.srcdoc = "<p style='font:14px system-ui;color:#71717a;padding:20px'>No page yet - the frontend agent writes it.</p>";
        return;
      }
      let apiSpec = {};
      try { apiSpec = JSON.parse(files["contract/api.json"] || "{}"); } catch (_) { /* none yet */ }
      const norm = (r) => r.replace(/^\.?\//, "").split(/[?#]/)[0];
      let html = files[page];
      html = html.replace(/<link\b[^>]*href=["']([^"']+\.css)["'][^>]*>/gi,
        (tag, href) => (files[norm(href)] != null ? "<style>\n" + files[norm(href)] + "\n</style>" : tag));
      html = html.replace(/<script\b([^>]*?)\s*src=["']([^"']+\.js)["']([^>]*)>\s*<\/script>/gi,
        (tag, a, src, b) => (files[norm(src)] != null
          ? `<script${a}${b}>\n` + files[norm(src)].replace(/<\/script/gi, "<\\/script") + "\n<\/script>" : tag));
      const shim = previewShim(apiSpec);
      html = /<head[^>]*>/i.test(html) ? html.replace(/<head[^>]*>/i, (m) => m + shim) : shim + html;
      // Only when the page changed: reloading the same page would wipe
      // whatever someone was trying in it.
      if (html !== S.previewHtml) {
        S.previewHtml = html;
        refs.frame.srcdoc = html;
      }
    }, 250);
  }

  /* ---- live progress ---------------------------------------------------- */
  let refreshTimer = null;
  /* Files arrive in bursts while agents work, so a refresh waits a
     moment to take several at once - except the last one: a run that has
     finished is shown finished WITH its final files, never a moment
     before them. */
  function refreshSoon(now) {
    if (refreshTimer) {
      if (!now) return;
      clearTimeout(refreshTimer);
    }
    refreshTimer = setTimeout(async () => {
      refreshTimer = null;
      try {
        const fresh = await api("GET", "/api/workspaces/" + WS);
        fresh.queue_position = fresh.queue_position || 0;
        S.view = fresh;
        render();
      } catch (_) { /* the next poll tries again */ }
    }, now ? 0 : 1200);
  }

  function apply(e) {
    S.lastEvent = Math.max(S.lastEvent, e.id || 0);
    const v = S.view;
    switch (e.type) {
      case "agent":
        v.status[e.agent] = e.status;
        if (e.detail) S.doing[e.agent] = e.detail;
        break;
      case "progress":
        S.doing[e.agent] = e.text;
        break;
      case "approval":
        S.approval = e.status === "pending" ? e : null;
        break;
      case "asset":
        S.assets[e.id] = e;
        break;
      case "message":
        S.log.push(e);
        break;
      case "usage":
        v.usage[e.agent] = Object.assign(v.usage[e.agent] || { models: [] }, { calls: e.calls, in: e.in, out: e.out });
        if (e.model && !(v.usage[e.agent].models || []).includes(e.model)) {
          v.usage[e.agent].models = (v.usage[e.agent].models || []).concat([e.model]);
        }
        break;
      case "review":
        v.issues = e.issues || [];
        break;
      case "run":
        v.state = e.state;
        if (e.summary) S.summary = e.summary;
        else if (e.state === "running") S.summary = "";
        break;
      case "charge":
        S.summary = (S.summary ? S.summary + " " : "") + (e.credits
          ? `Used ${e.credits} credit${e.credits === 1 ? "" : "s"}.`
          : "No credits used - you only pay for a build that finishes.");
        break;
      default:
        break;
    }
    const finished = e.type === "run" && !["running", "queued", "new"].includes(e.state);
    if (finished) v.state = "running";        // shown as done once its files are in (refreshSoon)
    if (["file", "contract", "run", "review"].includes(e.type)) refreshSoon(finished);
  }

  async function poll() {
    if (S.polling) return;
    S.polling = true;
    try {
      for (;;) {
        let data;
        try {
          data = await api("GET", `/api/workspaces/${WS}/events?after=${S.lastEvent}`);
        } catch (_) {
          await new Promise((r) => setTimeout(r, 3000));      // offline for a moment: keep trying
          continue;
        }
        data.events.forEach(apply);
        const moved = data.queue_position !== S.view.queue_position || data.state !== S.view.state;
        S.view.queue_position = data.queue_position;
        if (data.state === "queued") {
          S.view.state = "queued";
          S.summary = data.queue_position > 1
            ? `Lots of people are building right now - you're #${data.queue_position} in line. It starts by itself; you can close this tab.`
            : "You're next - it starts as soon as a build finishes.";
        }
        if (data.events.length || moved) render();
        if (!["running", "new", "queued"].includes(data.state) && !data.events.length) {
          refreshSoon(true);                  // its final state comes with its final files
          break;
        }
        await new Promise((r) => setTimeout(r, data.events.length ? 600 : 1000));
      }
    } finally {
      S.polling = false;
    }
  }

  async function workspace() {
    layout();
    try {
      S.view = await api("GET", "/api/workspaces/" + WS);
    } catch (e) {
      $app.replaceChildren(h("main", { class: "start" }, h("h1", { text: "Not found" }),
        h("p", { class: "sub", text: e.message }), h("a", { href: "/workspace", text: "Your workspaces" })));
      return;
    }
    S.log = (S.view.log || []).slice();
    // Catch up on progress lines from the run so far, then follow it.
    try {
      const { events } = await api("GET", `/api/workspaces/${WS}/events?after=0`);
      events.forEach((e) => { if (e.type !== "message") apply(e); });
    } catch (_) { /* the view is enough to draw */ }
    S.lastEvent = Math.max(S.lastEvent, S.view.last_event || 0);
    render();
    const first = ["index.html", "backend/app.py"].find((p) => S.view.files[p]) || Object.keys(S.view.files)[0];
    try {
      S.monaco = await loadMonaco();
      S.editor = S.monaco.editor.create(refs.editorHost, {
        theme: darkMode() ? "vs-dark" : "vs", automaticLayout: true, minimap: { enabled: false },
        fontSize: 13, fontFamily: "JetBrains Mono, monospace", scrollBeyondLastLine: false,
        tabSize: 2, wordWrap: "on", readOnly: running(),
      });
      S.editor.addCommand(S.monaco.KeyMod.CtrlCmd | S.monaco.KeyCode.KeyS, saveActive);
      window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change",
        () => S.monaco.editor.setTheme(darkMode() ? "vs-dark" : "vs"));
    } catch (e) {
      refs.emptyEditor.textContent = e.message + " Reload to try again.";
    }
    if (first) openFile(first);
    if (running()) poll();
  }

  if (WS) workspace();
  else startScreen();
})();
