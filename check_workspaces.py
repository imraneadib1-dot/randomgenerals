# -*- coding: utf-8 -*-
"""The three-agent builder, end to end through the app - with a fake model.

    python check_workspaces.py

check_orchestrator.py holds the rules with stub agents. This drives the
REAL agents (agents/team.py: their prompts, their parsing, their
continuation) and the real routes, persistence and charging, with only
the model call faked at _builder_llm - so it costs nothing and runs
anywhere:

  - POST /api/workspaces starts a run that keeps going without the request
  - each agent asks its own model first (AGENT_<NAME>_MODEL)
  - the project, its events and per-agent usage are saved; ?after=
    replays exactly what was missed
  - a run is charged per agent, after the fact
  - a hand edit is kept, marked as the person's, and announced to the
    agent the next time it works on that file
  - only the owner can see, edit or revise a workspace
"""
import json
import os
import shutil
import sys
import tempfile
import time

WORK = tempfile.mkdtemp(prefix="wstest-")
os.environ["DB_PATH"] = os.path.join(WORK, "test.db")
os.environ["SECRET_KEY"] = "test-only"
os.environ["OLLAMA_URL"] = "http://127.0.0.1:1"
os.environ["PIP_ENGINE_URL"] = ""
os.environ["AGENT_BACKEND_MODEL"] = "openrouter:deepseek/test-model"
sys.path.insert(0, os.path.abspath("."))

import app as appmod                                      # noqa: E402
import db                                                 # noqa: E402

for _limiter in (appmod.LIMIT_CHAT,):
    _limiter.rate = _limiter.burst = 10 ** 6
appmod.websearch.search = lambda q, n=5: [{"title": "Ref", "url": "https://example.com", "snippet": "nice"}]

FAILED = []


def check(label, got, want):
    ok = got == want
    print("  %-64s %s" % (label, "ok" if ok else "FAIL   (got %r)" % (got,)))
    if not ok:
        FAILED.append("%s: got %r, wanted %r" % (label, got, want))


CONTRACT = {
    "spec": {"brand": "Crumb", "tone": "warm", "audience": "locals", "summary": "A bakery",
             "palette": {"accent": "#a0522d"}, "fonts": {"display": "Fraunces", "body": "Inter"},
             "sections": [{"id": "hero", "heading": "Crumb Bakery"}, {"id": "contact", "heading": "Write to us"}],
             "assets": []},
    "api": {"endpoints": [{"method": "POST", "path": "/api/messages", "summary": "save a message",
                           "request": {"type": "object", "properties": {"name": {"type": "string"},
                                                                        "message": {"type": "string"}}},
                           "response": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
                           "errors": [{"status": 400, "body": {"error": "string"}, "when": "missing"}]}]},
    "data_models": {"entities": [{"name": "Message", "fields": [{"name": "id", "type": "integer"}]}]},
    "design_tokens": {"colors": {"accent": "#a0522d"}, "fonts": {"display": "Fraunces", "body": "Inter"},
                      "spacing": {"md": "16px"}},
    "file_tree": {"files": [
        {"path": "backend/storage.py", "owner": "backend", "purpose": "SQLite"},
        {"path": "backend/app.py", "owner": "backend", "purpose": "routes"},
        {"path": "index.html", "owner": "frontend", "purpose": "the page"},
    ]},
}
BODIES = {
    "backend/storage.py": "import sqlite3\n\ndef save(name: str, message: str) -> int:\n    \"\"\"Store one message.\"\"\"\n    return 1\n",
    "backend/app.py": "from flask import Flask, request\nfrom storage import save\napp = Flask(__name__)\n\n"
                      "@app.post('/api/messages')\ndef messages():\n    data = request.get_json(silent=True) or {}\n"
                      "    return {'ok': True}\n\nif __name__ == '__main__':\n    app.run()\n",
    "index.html": '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Crumb</title><style>:root { --accent: #a0522d; } body { font-family: Inter, sans-serif; }</style></head><body><main><section id="hero"><h1>Crumb Bakery</h1><p>Bread at dawn.</p></section><section id="contact"><h2>Write to us</h2><form id="contact-form"><label for="n">Name</label><input id="n" name="name"><button>Send</button></form></section></main><script>document.getElementById("contact-form").addEventListener("submit", async (e) => { e.preventDefault(); await fetch("/api/messages", {method: "POST", body: "{}"}); });</script></body></html>',
}
CALLS = []


def fake_builder_llm(usage, use_gemma=False, prefer=None):
    def llm(key, label, messages, max_tokens, effort, small):
        CALLS.append({"label": label, "prefer": prefer, "messages": messages})
        yield ("wait", key, label, 3)                 # a rate-limit wait, as the real one yields
        if label == "contract":
            text = json.dumps(CONTRACT)
        elif label == "review":
            text = '{"edits": [], "done": true}'
        elif label.startswith("change"):
            text = '{"approve": true, "why": "fine"}'
        else:
            path = label.split(" ")[0]
            body = BODIES.get(path, "x" * 100)
            if any("bigger heading" in m["content"] for m in messages if m["role"] == "user"):
                body = body.replace("Crumb Bakery</h1>", "Crumb Bakery, bigger</h1>")
            text = "```\n" + body + "\n```"
        usage["tokens"] = usage.get("tokens", 0) + len(text) // 4
        usage["last_model"] = "%s:%s" % prefer if prefer else "fallback:model"
        return text, "stop"
    return llm


appmod._builder_llm = fake_builder_llm
client = appmod.app.test_client()
client.post("/api/threads", json={"mode": "code"})       # a session, and its credits


def wait_for(ws_id, seconds=30):
    end = time.time() + seconds
    while time.time() < end:
        with appmod.ACTIVE_WORKSPACES_LOCK:
            running = ws_id in appmod.ACTIVE_WORKSPACES
        if not running:
            return db.workspace_get(ws_id)["state"]
        time.sleep(0.1)
    return "timeout"


def balance():
    return client.get("/api/credits").get_json()["balance"]


# ================================================================ 1
print("== a build ==")
before = balance()
r = client.post("/api/workspaces", json={"request": "Build a landing page with a contact form that saves messages."})
check("starting answers with the workspace", (r.status_code, r.get_json()["url"].startswith("/workspace/")),
      (200, True))
WS = r.get_json()["id"]
check("the run finishes on its own", wait_for(WS), "done")
view = client.get("/api/workspaces/%s" % WS).get_json()
check("every file in the tree was written", sorted(f for f in view["files"] if not f.startswith("contract/")),
      sorted(BODIES))
check("files are tagged with the agent that wrote them",
      {p: view["authors"][p] for p in ("backend/app.py", "index.html", "contract/api.json")},
      {"backend/app.py": "backend", "index.html": "frontend", "contract/api.json": "architect"})
check("every agent ends done", view["status"], {"architect": "done", "backend": "done", "frontend": "done", "reviewer": "done"})
check("no mismatches left", view["issues"], [])
prefs = {c["label"]: c["prefer"] for c in CALLS}
check("the architect asked its own model first",
      prefs["contract"], appmod._agent_model("architect"))
check("AGENT_BACKEND_MODEL is honoured", prefs["backend/app.py"], ("openrouter", "deepseek/test-model"))
check("the frontend asked its own model first", prefs["index.html"], appmod._agent_model("frontend"))
contract_prompt = next(c for c in CALLS if c["label"] == "contract")["messages"][1]["content"]
check("the architect saw the web research", "https://example.com" in contract_prompt, True)
js_prompt = next(c for c in CALLS if c["label"] == "index.html")["messages"][1]["content"]
check("the frontend was given the API contract and the tokens",
      ("/api/messages" in js_prompt, "design-tokens" in js_prompt), (True, True))

events = client.get("/api/workspaces/%s/events?after=0" % WS).get_json()["events"]
kinds = [e["type"] for e in events]
check("the run left a trail of events",
      all(k in kinds for k in ("run", "agent", "contract", "file", "usage", "review", "charge")), True)
check("model waits are shown as progress",
      any(e["type"] == "progress" and "waiting" in e["text"] for e in events), True)
mid = events[len(events) // 2]["id"]
replay = client.get("/api/workspaces/%s/events?after=%d" % (WS, mid)).get_json()["events"]
check("?after= replays exactly what came later", [e["id"] for e in replay],
      [e["id"] for e in events if e["id"] > mid])
check("...and nothing once caught up",
      client.get("/api/workspaces/%s/events?after=%d" % (WS, events[-1]["id"])).get_json()["events"], [])

charge = next(e for e in events if e["type"] == "charge")
check("it was charged per agent", sorted(charge["per_agent"]), ["architect", "backend", "frontend", "reviewer"])
check("the balance went down by the charge", before - balance(), charge["credits"])
rows = db.agent_usage_for(WS)
check("usage is logged per agent per run", sorted(r["agent"] for r in rows), ["architect", "backend", "frontend", "reviewer"])
check("...with the model each used",
      next(r["models"] for r in rows if r["agent"] == "backend"), "openrouter:deepseek/test-model")

# ================================================================ 2
print("== hand edits and revisions ==")
edited = BODIES["index.html"].replace("<p>Bread at dawn.</p>", "<p>Bread at dawn. Fresh daily</p>")
r = client.put("/api/workspaces/%s/files" % WS, json={"path": "index.html", "body": edited})
check("a hand edit is saved", r.status_code, 200)
view = client.get("/api/workspaces/%s" % WS).get_json()
check("...as written, and marked as yours", (view["files"]["index.html"], view["authors"]["index.html"]),
      (edited, "you"))
check("the contract cannot be edited by hand",
      client.put("/api/workspaces/%s/files" % WS, json={"path": "contract/api.json", "body": "{}"}).status_code, 403)
CALLS.clear()
r = client.post("/api/workspaces/%s/revise" % WS, json={"path": "index.html",
                                                         "instruction": "bigger heading please"})
check("a revision starts", r.status_code, 200)
check("...and finishes", wait_for(WS), "done")
revise_prompt = next(c for c in CALLS if c["label"] == "index.html")["messages"][1]["content"]
check("the agent was told the file was edited by hand", "index.html was edited by hand" in revise_prompt, True)
check("...and shown the hand-edited version", "Fresh daily" in revise_prompt, True)
view = client.get("/api/workspaces/%s" % WS).get_json()
check("the revision is the frontend's", view["authors"]["index.html"], "frontend")
check("asking the wrong agent is refused",
      client.post("/api/workspaces/%s/revise" % WS, json={"path": "index.html", "agent": "backend",
                                                           "instruction": "x y z"}).status_code, 400)

# ================================================================ 3
print("== whose it is ==")
stranger = appmod.app.test_client()
stranger.post("/api/threads", json={"mode": "code"})
check("someone else cannot see it", stranger.get("/api/workspaces/%s" % WS).status_code, 404)
check("...or its events", stranger.get("/api/workspaces/%s/events" % WS).status_code, 404)
check("...or edit it", stranger.put("/api/workspaces/%s/files" % WS,
                                    json={"path": "index.html", "body": "x"}).status_code, 404)
check("...or download it", stranger.get("/api/workspaces/%s/zip" % WS).status_code, 404)
z = client.get("/api/workspaces/%s/zip" % WS)
check("the owner downloads a zip", (z.status_code, z.mimetype), (200, "application/zip"))

db.workspace_create("lostws0000000001", appmod.THREADS[next(iter(appmod.THREADS))]["owner_id"],
                    "x", "x", {"state": "running", "status": {"backend": "working"}}, appmod.now_iso())
db.workspace_save("lostws0000000001", {"state": "running", "status": {"backend": "working"}}, appmod.now_iso())
v = client.get("/api/workspaces/lostws0000000001").get_json()
check("a run the server lost reads as interrupted", (v["state"], v["status"]["backend"]),
      ("interrupted", "error"))

# ================================================================ 4
print("== a build that fails ==")


CALLS_MADE = []


def failing_builder_llm(usage, use_gemma=False, prefer=None):
    # As in the live failure: a call or two answers (and is paid for, by
    # us), then the provider's daily limit stops the rest.
    def llm(key, label, messages, max_tokens, effort, small):
        yield ("tick",)
        CALLS_MADE.append(label)
        if len(CALLS_MADE) == 1:
            usage["tokens"] = usage.get("tokens", 0) + 800
            usage["last_model"] = "fake:model"
            return "this is not a contract", "stop"
        raise RuntimeError("Groq's free daily limit is used up for now")
    return llm


appmod._builder_llm = failing_builder_llm
before = balance()
r = client.post("/api/workspaces", json={"request": "Build a page that will never get a contract."})
FAILWS = r.get_json()["id"]
check("it ends failed", wait_for(FAILWS), "failed")
charge = [e for e in client.get("/api/workspaces/%s/events?after=0" % FAILWS).get_json()["events"]
          if e["type"] == "charge"][0]
check("a failed build costs the person nothing", (charge["credits"], before - balance()), (0, 0))
check("...though what it spent is still logged",
      sum(r["tokens_out"] for r in db.agent_usage_for(FAILWS)) > 0, True)

# A run charged before failed runs were free: refunded once, at start.
owner = db.workspace_get(FAILWS)["owner_id"]
db.workspace_event_add(FAILWS, {"type": "run", "run": "old1", "state": "failed"}, appmod.now_iso())
db.workspace_event_add(FAILWS, {"type": "charge", "run": "old1", "credits": 40}, appmod.now_iso())
db.workspace_event_add(WS, {"type": "charge", "run": "fine1", "credits": 30}, appmod.now_iso())
db.workspace_event_add(WS, {"type": "run", "run": "fine1", "state": "done"}, appmod.now_iso())
before = balance()
appmod._refund_unfinished_runs()
check("a failed run that was charged is refunded", balance() - before, 40)
appmod._refund_unfinished_runs()
check("...once, however often the server starts", balance() - before, 40)

print()
shutil.rmtree(WORK, ignore_errors=True)
if FAILED:
    print("%d FAILED:" % len(FAILED))
    for f in FAILED:
        print("  - " + f)
    sys.exit(1)
print("all ok")
