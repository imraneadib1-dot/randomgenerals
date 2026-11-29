// The agent workspace, driven in a real browser. Run by
// check_workspace_browser.py, which starts the app with a fake model:
//
//     node check_workspace_browser.js http://127.0.0.1:PORT [screenshot dir]
const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright-core");

const BASE = process.argv[2] || "http://127.0.0.1:5000";
const SHOTS = process.argv[3] || ".";
const CANDIDATES = [
  process.env.BROWSER_PATH,
  "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
  "C:/Program Files/Microsoft/Edge/Application/msedge.exe",
  "C:/Program Files/Google/Chrome/Application/chrome.exe",
  "/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser",
].filter(Boolean);

const failures = [];
function check(label, ok, detail) {
  console.log("  %s %s%s", ok ? "ok  " : "FAIL", label, ok || !detail ? "" : "   (" + detail + ")");
  if (!ok) failures.push(label);
}

(async () => {
  const exe = CANDIDATES.find((p) => fs.existsSync(p));
  if (!exe) {
    console.log("  (skipped: no Chromium-based browser found; set BROWSER_PATH)");
    process.exit(0);
  }
  const browser = await chromium.launch({ executablePath: exe, headless: true });
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  page.on("console", (m) => { if (m.type() === "error" && !/favicon|monaco|Failed to load resource/i.test(m.text())) errors.push(m.text()); });

  try {
    // ---- start a build
    await page.goto(BASE + "/workspace");
    await page.fill("textarea", "Build a landing page with a contact form that saves messages.");
    await page.click("button:has-text('Build it')");
    await page.waitForURL(/\/workspace\/[0-9a-f]+$/, { timeout: 15000 });
    check("Build it opens the new workspace", true);
    const id = page.url().split("/").pop();

    // ---- watch it
    await page.waitForSelector(".agent-status.working", { timeout: 15000 });
    check("an agent is shown working while the run goes", true);
    await page.screenshot({ path: path.join(SHOTS, "1-running.png") });
    await page.waitForSelector(".state.done", { timeout: 60000 });
    check("the run ends done", true);
    const statuses = await page.$$eval(".agent-status", (els) => els.map((e) => e.textContent));
    check("all four agents end done", statuses.join(",") === "done,done,done,done", statuses.join(","));
    const dots = await page.$$eval(".tree-file .dot", (els) => els.map((e) => e.className.replace("dot ", "")));
    check("every file has its author's dot",
      ["architect", "backend", "frontend"].every((a) => dots.includes(a)), dots.join(","));
    const usage = await page.$$eval(".agent-meta", (els) => els.length);
    check("token usage is shown per agent", usage === 4, String(usage));

    // ---- the editor
    await page.waitForSelector(".monaco-editor", { timeout: 30000 });
    check("Monaco loads", true);
    await page.click(".tree-file >> text=app.py");
    await page.waitForTimeout(300);
    const tabs = await page.$$eval(".tab .name", (els) => els.map((e) => e.textContent));
    check("files open in tabs", tabs.includes("app.py") && tabs.includes("index.html"), tabs.join(","));
    const shown = await page.evaluate(() => window.monaco.editor.getModels().find((m) => m.uri.path === "/backend/app.py").getValue());
    check("the tab shows the file", shown.includes("@app.post('/api/messages')"));
    await page.screenshot({ path: path.join(SHOTS, "2-editor.png") });

    // ---- the preview, against the contract
    await page.click(".side-tab >> text=Preview");
    await page.waitForTimeout(800);
    const frame = page.frames().find((f) => f !== page.mainFrame());
    await frame.waitForSelector("#contact", { timeout: 5000 });
    const heading = await frame.$eval("h1", (e) => getComputedStyle(e).color);
    check("the preview has the page with its CSS inlined", heading === "rgb(160, 82, 45)", heading);
    await frame.click("button");
    await frame.waitForFunction(() => document.getElementById("status").textContent !== "");
    check("an empty form is refused as the contract says",
      (await frame.$eval("#status", (e) => e.textContent)) === "name is required");
    await frame.fill("#name", "Amina");
    await frame.fill("#message", "Two baguettes please");
    await frame.click("button");
    await frame.waitForFunction(() => /^Sent/.test(document.getElementById("status").textContent));
    check("a full form is saved by the contract's stand-in", true);
    const isolated = await frame.evaluate(() => { try { return document.cookie === "" && !window.parent.document; } catch (e) { return true; } });
    check("the preview cannot reach the page around it", isolated);
    await page.screenshot({ path: path.join(SHOTS, "3-preview.png") });

    // ---- a hand edit
    await page.click(".tree-file >> text=index.html");
    await page.waitForTimeout(300);
    await page.evaluate(() => {
      const m = window.monaco.editor.getModels().find((x) => x.uri.path === "/index.html");
      m.setValue(m.getValue().replace("</main>", "<!-- my own tweak --></main>"));
    });
    await page.waitForTimeout(200);
    check("an unsaved edit is marked on its tab", (await page.$$(".tab.dirty")).length === 1);
    await page.click(".monaco-editor");
    await page.keyboard.press("Control+S");
    await page.waitForSelector(".tab.dirty", { state: "detached", timeout: 5000 });
    const saved = await page.evaluate(async (wid) => (await (await fetch("/api/workspaces/" + wid)).json()), id);
    check("Ctrl+S saves it as yours", saved.authors["index.html"] === "you"
      && saved.files["index.html"].includes("my own tweak"));
    check("...and its dot turns to yours",
      (await page.$eval(".tree-file.active .dot", (e) => e.className)).includes("you"));

    // ---- phone width
    await page.setViewportSize({ width: 390, height: 844 });
    await page.waitForTimeout(300);
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
    check("no sideways scroll at phone width", !overflow);
    await page.click(".mobile-tabs >> text=Agents");
    await page.screenshot({ path: path.join(SHOTS, "4-phone.png") });

    check("no errors in the page", errors.length === 0, errors.slice(0, 3).join(" | "));
  } catch (e) {
    check("the walkthrough finished", false, String(e).slice(0, 300));
    await page.screenshot({ path: path.join(SHOTS, "error.png") }).catch(() => {});
  }
  await browser.close();
  console.log(failures.length ? "\n%d FAILED" : "\nall ok", failures.length);
  process.exit(failures.length ? 1 : 0);
})();
