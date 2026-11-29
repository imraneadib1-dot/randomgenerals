# -*- coding: utf-8 -*-
"""Many people building at once: does every build still finish - and
finish as its own?

    python check_workspace_load.py

Twelve separate visitors start a three-agent build in the same instant,
against a server allowed three runs at a time (WORKSPACE_MAX_RUNS=3), with
a fake model that takes a moment per call. Checked:

  - nobody is turned away: every start answers 200, the overflow queues
  - never more than WORKSPACE_MAX_RUNS run at once
  - every build finishes, with all three agents done
  - every project holds only its own work - no file, contract or event
    from someone else's build leaks into it
  - the queue reports places in line, and keeps moving after a restart
  - one person cannot take more than WORKSPACE_PER_USER slots
"""
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time

WORK = tempfile.mkdtemp(prefix="wsload-")
os.environ["DB_PATH"] = os.path.join(WORK, "test.db")
os.environ["SECRET_KEY"] = "test-only"
os.environ["OLLAMA_URL"] = "http://127.0.0.1:1"
os.environ["PIP_ENGINE_URL"] = ""
os.environ["WORKSPACE_MAX_RUNS"] = "3"
sys.path.insert(0, os.path.abspath("."))

import app as appmod                                      # noqa: E402
import db                                                 # noqa: E402

for _limiter in (appmod.LIMIT_CHAT,):
    _limiter.rate = _limiter.burst = 10 ** 6
appmod.websearch.search = lambda q, n=5: []

FAILED = []


def check(label, got, want):
    ok = got == want
    print("  %-64s %s" % (label, "ok" if ok else "FAIL   (got %r)" % (got,)))
    if not ok:
        FAILED.append("%s: got %r, wanted %r" % (label, got, want))


def contract_for(tag):
    return {
        "spec": {"brand": tag, "summary": tag, "audience": "x", "sections": [{"id": "hero", "heading": tag}],
                 "assets": []},
        "api": {"endpoints": [{"method": "POST", "path": "/api/messages", "request": {}, "response": {}}]},
        "data_models": {"entities": []},
        "design_tokens": {"colors": {}, "fonts": {}, "spacing": {}},
        "file_tree": {"files": [{"path": "backend/app.py", "owner": "backend"},
                                {"path": "index.html", "owner": "frontend"}]},
    }


def fake_builder_llm(usage, use_gemma=False, prefer=None):
    def llm(key, label, messages, max_tokens, effort, small):
        yield ("tick",)
        time.sleep(0.25)
        # Every reply carries the tag of the build that asked for it, so a
        # reply landing in the wrong project would show.
        tag = re.search(r"SITE-\d+", " ".join(m["content"] for m in messages)).group(0)
        if label == "contract":
            text = json.dumps(contract_for(tag))
        elif label == "review":
            text = '{"edits": [], "done": true}'
        elif label.startswith("backend/"):
            text = ("```\nfrom flask import Flask\napp = Flask(__name__)\n# %s\n"
                    "@app.post('/api/messages')\ndef m():\n    return {}\n```" % tag)
        elif label.startswith("index.html"):
            text = ("```\n<!doctype html><html><head><meta name=\"viewport\" content=\"width=device-width\"></head>"
                    "<body><section id=\"hero\"><h1>%s</h1></section><script>fetch('/api/messages', "
                    "{method: 'POST', body: '{}'});</script></body></html>\n```" % tag)
        else:
            text = "```\n// %s\n```" % tag
        usage["tokens"] = usage.get("tokens", 0) + len(text) // 4
        usage["last_model"] = "fake:model"
        return text, "stop"
    return llm


appmod._builder_llm = fake_builder_llm

# How many runs are going at any moment.
peak = [0]
stop = threading.Event()


def watch():
    while not stop.is_set():
        with appmod.ACTIVE_WORKSPACES_LOCK:
            peak[0] = max(peak[0], len(appmod.ACTIVE_WORKSPACES))
        time.sleep(0.005)


threading.Thread(target=watch, daemon=True).start()

# ================================================================ 1
N = 12
print("== %d people start a build in the same instant (3 slots) ==" % N)
clients = [appmod.app.test_client() for _ in range(N)]
for c in clients:
    c.post("/api/threads", json={"mode": "code"})          # each its own visitor, with credits
results = [None] * N
go = threading.Barrier(N)


def start(i):
    go.wait()
    r = clients[i].post("/api/workspaces", json={"request": "Build a landing page for SITE-%02d" % i})
    results[i] = (r.status_code, r.get_json())


threads = [threading.Thread(target=start, args=(i,)) for i in range(N)]
for t in threads:
    t.start()
for t in threads:
    t.join()
check("nobody is turned away", sorted({s for s, _ in results}), [200])
positions = [b.get("queue_position") or 0 for _, b in results]
check("the overflow waits in line", sum(1 for p in positions if p > 0) >= N - 3, True)
ids = [b["id"] for _, b in results]

waiting = [i for i, p in enumerate(positions) if p > 0]
if waiting:
    i = waiting[-1]
    v = clients[i].get("/api/workspaces/%s" % ids[i]).get_json()
    check("a queued build can see its place in line", v["state"] in ("queued", "running", "done"), True)

end = time.time() + 120
while time.time() < end:
    states = [db.workspace_get(w)["state"] for w in ids]
    if all(s not in ("queued", "running") for s in states):
        break
    time.sleep(0.2)
stop.set()
check("every build finishes", sorted(set(states)), ["done"])
check("never more than 3 run at once", peak[0] <= 3, True)
check("...and the slots were actually used", peak[0], 3)

leaks = []
for i, w in enumerate(ids):
    tag = "SITE-%02d" % i
    p = db.workspace_get(w)["project"]
    if p["status"] != {"architect": "done", "backend": "done", "frontend": "done", "reviewer": "done"}:
        leaks.append("%s: status %s" % (tag, p["status"]))
    text = json.dumps(p["files"])
    others = set(re.findall(r"SITE-\d+", text)) - {tag}
    if others or tag not in p["files"].get("index.html", ""):
        leaks.append("%s holds %s" % (tag, sorted(others) or "nothing of its own"))
    events = json.dumps(db.workspace_events_after(w, 0))
    if set(re.findall(r"SITE-\d+", events)) - {tag}:
        leaks.append("%s's events mention another build" % tag)
check("every project holds only its own work, all agents done", leaks, [])

# ================================================================ 2
print("== fairness and restarts ==")
c = clients[1]
db.workspace_save(ids[1], dict(db.workspace_get(ids[1])["project"], state="queued",
                               queued={"kind": "build", "args": {}}), appmod.now_iso())
r = c.post("/api/workspaces", json={"request": "Build another one SITE-99"})
check("one person cannot hold two slots", r.status_code, 409)
# A restart: the line is in the table, nothing is running in memory.
check("a queued build after a restart is picked up when its page asks",
      c.get("/api/workspaces/%s/events?after=0" % ids[1]).get_json()["state"] in ("running", "done"), True)
end = time.time() + 30
while time.time() < end and db.workspace_get(ids[1])["state"] in ("queued", "running"):
    time.sleep(0.2)
check("...and finishes", db.workspace_get(ids[1])["state"], "done")
db.workspace_save(ids[2], dict(db.workspace_get(ids[2])["project"], state="running"), appmod.now_iso())
r = clients[2].post("/api/workspaces", json={"request": "Build a new site SITE-98"})
check("a run lost in a restart does not lock its owner out", r.status_code, 200)

print()
shutil.rmtree(WORK, ignore_errors=True)
if FAILED:
    print("%d FAILED:" % len(FAILED))
    for f in FAILED:
        print("  - " + f)
    sys.exit(1)
print("all ok")
