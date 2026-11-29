# -*- coding: utf-8 -*-
"""Do the three website agents stay in sync? (agents/orchestrator.py)

    python check_orchestrator.py

Runs the orchestrator with STUB agents - plain Python that writes known
files on cue - so every rule can be checked without a model:

  - nothing starts until the architect's contract is valid, and a bad
    one is sent back to be fixed once
  - each agent can write only the files the contract gives it
  - backend and frontend really run at the same time
  - a mismatch goes to the agent that owns the file, at most 3 rounds,
    and what is left is reported
  - a contract change goes through the architect, bumps the version,
    and the other agent is told
  - an agent that fails (or hangs) is retried once, then marked failed,
    and the other one finishes regardless
  - every model call is counted against the agent that made it
  - hand edits are announced to the agent that owns the file
"""
import json
import sys
import threading
import time

sys.path.insert(0, ".")
from agents import orchestrator as orc                    # noqa: E402

FAILED = []


def check(label, got, want):
    ok = got == want
    print("  %-64s %s" % (label, "ok" if ok else "FAIL   (got %r)" % (got,)))
    if not ok:
        FAILED.append("%s: got %r, wanted %r" % (label, got, want))


def contract(extra_endpoints=()):
    return {
        "spec": {"pages": ["home"], "features": ["contact form"], "audience": "locals",
                 "style": "warm", "references": []},
        "api": {"endpoints": [
            {"method": "POST", "path": "/api/messages",
             "request": {"type": "object", "properties": {"name": {"type": "string"}}},
             "response": {"type": "object"}, "errors": [{"status": 400, "when": "missing name"}]},
        ] + list(extra_endpoints)},
        "data_models": {"entities": [{"name": "Message", "fields": [{"name": "name", "type": "string"}]}]},
        "design_tokens": {"colors": {"accent": "#a0522d"}, "fonts": {"body": "Inter"}, "spacing": {"md": "16px"}},
        "file_tree": {"files": [
            {"path": "backend/app.py", "owner": "backend", "purpose": "server"},
            {"path": "index.html", "owner": "frontend", "purpose": "page"},
            {"path": "js/app.js", "owner": "frontend", "purpose": "form"},
        ]},
    }


BACKEND = "from flask import Flask\napp = Flask(__name__)\n\n@app.post('/api/messages')\ndef save():\n    return {}\n"
GOOD_JS = "fetch('/api/messages', {method: 'POST', body: '{}'})"
BAD_JS = "fetch('/api/contact', {method: 'POST', body: '{}'})"


class Architect:
    def __init__(self, first=None, fixed=None, approve=True, extra=None):
        self.first, self.fixed, self.approve, self.extra = first, fixed, approve, extra or []
        self.fix_calls = 0

    def design(self, ctx):
        ctx.llm([{"role": "user", "content": "design"}], label="design")
        return self.first if self.first is not None else contract()

    def fix_contract(self, ctx, c, problems):
        self.fix_calls += 1
        return self.fixed if self.fixed is not None else contract()

    def review_change(self, ctx, current, agent, reason, change):
        if not self.approve:
            return False, None, "Not needed: use the existing endpoint."
        new = json.loads(json.dumps(current))
        new["api"]["endpoints"] += change.get("api", {}).get("endpoints", [])
        return True, new, "Added."

    def review(self, ctx, static_issues):
        return list(self.extra)


class Backend:
    def __init__(self, fail=0, hang=False, change=None):
        self.fail, self.hang, self.change = fail, hang, change
        self.attempts = 0
        self.decision = None
        self.started = None

    def build(self, ctx):
        self.attempts += 1
        self.started = time.time()
        if self.hang and self.attempts == 1:
            time.sleep(1.5)                       # past the 1s timeout; abandoned
            ctx.write("backend/app.py", "LATE")   # must raise: this attempt was cancelled
        if self.attempts <= self.fail:
            raise RuntimeError("model fell over")
        ctx.llm([{"role": "user", "content": "build"}])
        if self.change:
            time.sleep(0.05)          # mid-build: the frontend is already working from v1
            self.decision = ctx.ask_contract_change("Need a list endpoint", self.change)
        time.sleep(0.2)
        ctx.write("backend/app.py", BACKEND)

    def fix(self, ctx, issues):
        ctx.write("backend/app.py", BACKEND)

    def revise(self, ctx, path, instruction):
        ctx.write(path, BACKEND + "# " + instruction + "\n")


class Frontend:
    def __init__(self, js=GOOD_JS, fixes_to=GOOD_JS, sneaky=False):
        self.js, self.fixes_to, self.sneaky = js, fixes_to, sneaky
        self.fixes = 0
        self.sneak_error = None
        self.started = None
        self.notes = []

    def build(self, ctx):
        self.started = time.time()
        ctx.llm([{"role": "user", "content": "build"}])
        if self.sneaky:
            try:
                ctx.write("backend/app.py", "hacked")
            except orc.OwnershipError as e:
                self.sneak_error = str(e)
        time.sleep(0.2)
        ctx.write("index.html", "<html><body><script src='js/app.js'></script></body></html>")
        ctx.write("js/app.js", self.js)
        self.notes = ctx.notes()

    def fix(self, ctx, issues):
        self.fixes += 1
        self.notes += ctx.notes()
        ctx.write("js/app.js", self.fixes_to)

    def revise(self, ctx, path, instruction):
        ctx.write(path, "<html><body>%s</body></html>" % instruction)


def llm_for(agent):
    def call(messages, max_tokens, effort, label):
        return "ok", "stop", {"in": 100, "out": 40, "model": "stub-" + agent}
    return call


def run(architect=None, backend=None, frontend=None, timeout=30):
    events = []
    lock = threading.Lock()

    def emit(e):
        with lock:
            events.append(e)
    agents = {"architect": architect or Architect(), "backend": backend or Backend(),
              "frontend": frontend or Frontend()}
    o = orc.Orchestrator(orc.Project("a landing page with a contact form"), agents, llm_for,
                         emit, timeout=timeout)
    return o, o.run(), events, agents


# ================================================================ 1
print("== the contract ==")
check("a good contract passes", orc.validate_contract(contract()), [])
bad = contract()
bad["file_tree"]["files"].append({"path": "backend/x.py", "owner": "frontend"})
bad["api"]["endpoints"].append({"method": "FETCH", "path": "messages"})
problems = orc.validate_contract(bad)
check("an owner across the line is refused", any("backend/x.py" in p for p in problems), True)
check("a bad method is refused", any("method" in p for p in problems), True)
check("a path outside /api/ is refused", any("/api/" in p for p in problems), True)
check("an unsafe path is refused",
      any("safe" in p for p in orc.validate_contract(dict(contract(), file_tree={
          "files": [{"path": "../etc/passwd", "owner": "frontend"}, {"path": "a.html", "owner": "frontend"}]}))),
      True)

# ================================================================ 2
print("== a clean run ==")
o, p, events, agents = run()
check("the run ends done", p.state, "done")
check("every agent ends done", sorted(set(p.status.values())), ["done"])
check("the contract is in the project as files",
      sorted(k for k in p.files if k.startswith("contract/")),
      sorted(orc.CONTRACT_FILES.values()))
check("contract files are the architect's", p.authors.get("contract/api.json"), "architect")
check("each file is tagged with its writer",
      (p.authors["backend/app.py"], p.authors["js/app.js"]), ("backend", "frontend"))
contract_at = next(e["t"] for e in events if e["type"] == "contract")
first_builder = min(e["t"] for e in events if e["type"] == "agent" and e["agent"] in orc.BUILDERS
                    and e["status"] == "working")
check("nothing builds before the contract exists", first_builder >= contract_at, True)
check("backend and frontend ran at the same time",
      abs(agents["backend"].started - agents["frontend"].started) < 0.15, True)
check("calls are counted per agent",
      {a: (u["calls"], u["in"], u["out"]) for a, u in p.usage.items()},
      {"architect": (1, 100, 40), "backend": (1, 100, 40), "frontend": (1, 100, 40)})
check("the final event carries the usage", events[-1]["usage"]["backend"]["models"], ["stub-backend"])

# ================================================================ 3
print("== ownership ==")
o, p, events, agents = run(frontend=Frontend(sneaky=True))
check("the frontend cannot write the backend's file",
      "belongs to backend" in (agents["frontend"].sneak_error or ""), True)
check("...and the backend's file is untouched", p.files["backend/app.py"], BACKEND)
try:
    o.write("frontend", "contract/api.json", "{}")
    got = "written"
except orc.OwnershipError:
    got = "refused"
check("no builder can write the contract", got, "refused")
try:
    o.write("frontend", "secret.html", "x")
    got = "written"
except orc.OwnershipError:
    got = "refused"
check("a file outside the tree is refused", got, "refused")

# ================================================================ 4
print("== a mismatch goes back to its owner ==")
o, p, events, agents = run(frontend=Frontend(js=BAD_JS, fixes_to=GOOD_JS))
reviews = [e for e in events if e["type"] == "review"]
check("round 1 finds the call that is not in the contract",
      [i["path"] for i in reviews[0]["issues"]], ["js/app.js"])
check("...it went to the frontend, once", agents["frontend"].fixes, 1)
check("round 2 is clean, and the run is done", (len(reviews), p.state), (2, "done"))

o, p, events, agents = run(frontend=Frontend(js=BAD_JS, fixes_to=BAD_JS))
check("a mismatch nobody fixes stops after 3 rounds", agents["frontend"].fixes, orc.MAX_FIX_ROUNDS)
check("...and is reported", (p.state, [i["path"] for i in p.issues]), ("done_with_issues", ["js/app.js"]))

o, p, events, agents = run(architect=Architect(extra=[{"path": "backend/app.py",
                                                      "issue": "returns {} but the contract says {ok}"}]))
check("the architect's own review findings are sent too",
      any(e.get("kind") == "fix_request" and e["to"] == "backend" for e in p.log), True)

# ================================================================ 5
print("== contract changes ==")
listing = {"method": "GET", "path": "/api/messages", "response": {"type": "array"}}
o, p, events, agents = run(backend=Backend(change={"api": {"endpoints": [listing]}}))
check("the backend's request was approved", agents["backend"].decision, (True, "Added."))
check("the contract is now version 2", p.contract_version, 2)
check("the new endpoint is in contract/api.json",
      "GET" in [e["method"] for e in json.loads(p.files["contract/api.json"])["endpoints"]], True)
check("the frontend was told", any("contract changed" in n for n in agents["frontend"].notes), True)
check("the request and the decision are in the log",
      [e["kind"] for e in p.log if e["kind"].startswith("change")], ["change_request", "change_decision"])
o, p, events, agents = run(architect=Architect(approve=False),
                           backend=Backend(change={"api": {"endpoints": [listing]}}))
check("a rejected request leaves the contract alone", (agents["backend"].decision[0], p.contract_version),
      (False, 1))

# ================================================================ 6
print("== failures ==")
o, p, events, agents = run(backend=Backend(fail=1))
check("one failure is retried, and the run is clean", (agents["backend"].attempts, p.state), (2, "done"))
o, p, events, agents = run(backend=Backend(fail=2))
check("two failures: the backend is marked failed", p.status["backend"], "error")
check("...the frontend finished anyway", (p.status["frontend"], "js/app.js" in p.files), ("done", True))
check("...and the missing backend is reported, not hidden",
      any("no backend route" in i["issue"] or "never written" in i["issue"] for i in p.issues), True)
o, p, events, agents = run(backend=Backend(hang=True), timeout=1)
time.sleep(0.8)                                   # let the abandoned attempt wake up and try
check("a hung attempt is abandoned and retried", agents["backend"].attempts, 2)
check("...its late write is refused", p.files["backend/app.py"], BACKEND)
o, p, events, agents = run(architect=Architect(first={"spec": {}}, fixed={"spec": {}}))
check("no valid contract: nothing is built",
      (p.state, p.status["backend"], "index.html" in p.files), ("failed", "error", False))
arch = Architect(first={"spec": {}})
o, p, events, agents = run(architect=arch)
check("a bad contract is sent back once and the fix is used", (arch.fix_calls, p.state), (1, "done"))

# ================================================================ 7
print("== hand edits and revisions ==")
o, p, events, agents = run()
p.human_edits["js/app.js"] = "2026-11-29T10:00:00"
fe = agents["frontend"]
ctx = orc.AgentContext(o, "frontend")
ctx._seen_edits = {}
check("a hand edit is announced to the agent",
      any("js/app.js was edited by hand" in n for n in ctx.notes()), True)
check("...once", ctx.notes(), [])
o.revise("frontend", "index.html", "make the heading bigger")
check("a revision is written by the owner", p.files["index.html"],
      "<html><body>make the heading bigger</body></html>")
check("...and logged", p.log[-1]["kind"] if p.log else None, "revise_request")

# ================================================================ 8
print("== caught in live runs ==")
cut = {"index.html": "<html><body><nav class=\"{\"contract_change_request\": {}}",
       "js/app.js": GOOD_JS, "backend/app.py": BACKEND}
check("a page cut off part-way is a mismatch for its owner",
      any(i["path"] == "index.html" and "incomplete" in i["issue"] for i in orc.static_check(cut, contract())),
      True)
wrapped = contract()
wrapped["file_tree"]["files"] = [{"path": "backend/app.py", "owner": "backend"},
                                 {"path": "frontend/index.html", "owner": "frontend"},
                                 {"path": "frontend/js/app.js", "owner": "frontend"}]
problems = orc.validate_contract(wrapped)
check("pages under frontend/ are sent back to the architect",
      (any("project root" in p for p in problems), any("frontend/" in p for p in problems)), (True, True))
rel = {"backend/app.py": "from flask import Flask\nfrom .storage import save\napp = Flask(__name__)\n"}
check("a relative import in the backend is a mismatch",
      any("relative import" in i["issue"] for i in orc.static_check(rel, contract())), True)
leaky = {"backend/app.py": "import os\nfrom flask import Flask, send_from_directory\napp = Flask(__name__)\n"
                            "@app.route('/<path:filename>')\ndef s(filename):\n"
                            "    return send_from_directory(ROOT, os.path.normpath(filename))\n"}
found = [i["issue"] for i in orc.static_check(leaky, contract())]
check("normpath before send_from_directory is a mismatch (Windows 404s)", any("normpath" in i for i in found), True)
check("a catch-all that serves backend/ is a mismatch", any("source" in i for i in found), True)
safe = {"backend/app.py": "from flask import Flask, send_from_directory, abort\napp = Flask(__name__)\n"
                          "@app.get('/<path:name>')\ndef s(name):\n"
                          "    if name.split('/')[0] in ('backend', 'contract'): abort(404)\n"
                          "    return send_from_directory(ROOT, name)\n"}
check("the prescribed static route passes",
      [i for i in orc.static_check(safe, contract()) if "normpath" in i["issue"] or "source" in i["issue"]], [])
nested = ("fetch('/api/messages', {method: 'POST', body: JSON.stringify({\n"
          "  name: document.getElementById('name').value})});\nfetch('/api/messages');")
check("a POST whose body has nested calls is still a POST",
      orc.frontend_calls({"js/app.js": nested}), [("POST", "/api/messages", "js/app.js"),
                                                  ("GET", "/api/messages", "js/app.js")])
from agents import team as agent_team                      # noqa: E402


class FakeCtx:
    def __init__(self, replies):
        self.replies = list(replies)
        self.asked = []

    def llm(self, messages, max_tokens, effort, label):
        self.asked.append(messages)
        return self.replies.pop(0)

    def progress(self, text):
        pass


msgs = [{"role": "system", "content": "SYS\n\n" + agent_team.CHANGE_PROTOCOL}, {"role": "user", "content": "go"}]
ctx = FakeCtx([("```html\n<html><body><nav class=\"site-navigation\">", "length"),
               ('{"contract_change_request": {"reason": "no context"}}', "stop"),
               ("</nav></body></html>", "stop")])
body = agent_team.write_file(ctx, "index.html", msgs)
check("a continuation that is not code is asked again, not joined in", body,
      "<html><body><nav class=\"site-navigation\"></nav></body></html>")
check("...and continuations are not offered the change protocol",
      agent_team.CHANGE_PROTOCOL in ctx.asked[1][0]["content"], False)
ctx = FakeCtx([("```html\n<html><body>", "length"), ("Sorry, I can't.", "stop"), ("Sorry.", "stop")])
try:
    agent_team.write_file(ctx, "index.html", msgs)
    got = "saved"
except RuntimeError:
    got = "failed (and the orchestrator retries)"
check("twice not code: the attempt fails rather than saving a broken file", got,
      "failed (and the orchestrator retries)")

print()
if FAILED:
    print("%d FAILED:" % len(FAILED))
    for f in FAILED:
        print("  - " + f)
    sys.exit(1)
print("all ok")
