# -*- coding: utf-8 -*-
"""Do the website agents stay in sync? (agents/orchestrator.py)

    python check_orchestrator.py

Runs the orchestrator with STUB agents - plain Python that writes known
files on cue - so every rule can be checked without a model:

  - nothing starts until the planner's plan is valid (one-file page,
    real sections, well-formed assets), and a bad one is sent back once
  - each agent can write only the files the contract gives it; the
    backend is skipped when the site has no server side
  - builder and backend really run at the same time
  - the reviewer's find/replace edits are applied only when the find
    text is in the file exactly once; a missing or cut-off file goes back
    to its owner; at most 3 rounds, and what is left is reported
  - a contract change goes through the planner and the others are told
  - an agent that fails (or hangs) is retried once, then marked failed
  - assets are made alongside the build and put into the page, with a
    placeholder for any that could not be made
  - a stopped build resumes without redoing what was finished
  - every model call is counted against the agent that made it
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
    print("  %-66s %s" % (label, "ok" if ok else "FAIL   (got %r)" % (got,)))
    if not ok:
        FAILED.append("%s: got %r, wanted %r" % (label, got, want))


def contract(extra_endpoints=(), backend=True, assets=()):
    files = [{"path": "index.html", "owner": "frontend", "purpose": "the page"}]
    if backend:
        files.insert(0, {"path": "backend/app.py", "owner": "backend", "purpose": "server"})
    return {
        "spec": {"brand": "Crumb", "tone": "warm", "audience": "locals", "summary": "A bakery.",
                 "palette": {"accent": "#a0522d", "surface": "#f5efe6", "muted": "#6b5b4b"},
                 "fonts": {"display": "Fraunces", "body": "Inter"},
                 "sections": [{"id": "hero", "heading": "Bread at dawn"}, {"id": "contact", "heading": "Write to us"}],
                 "assets": list(assets)},
        "api": {"endpoints": ([{"method": "POST", "path": "/api/messages", "request": {}, "response": {}}]
                              if backend else []) + list(extra_endpoints)},
        "data_models": {"entities": []},
        "design_tokens": {"colors": {"accent": "#a0522d"}, "fonts": {}, "spacing": {}},
        "file_tree": {"files": files},
    }


BACKEND = ("from flask import Flask\napp = Flask(__name__)\n\n@app.post('/api/messages')\ndef save():\n"
           "    return {}\n")


def page(call="/api/messages", extra=""):
    return ("<!doctype html><html><head></head><body><section id=\"hero\"><h1>Bread</h1>%s</section>"
            "<script>fetch('%s', {method: 'POST', body: '{}'})</script></body></html>" % (extra, call))


class Planner:
    def __init__(self, first=None, fixed=None, approve=True):
        self.first, self.fixed, self.approve = first, fixed, approve
        self.fix_calls = 0
        self.designs = 0

    def design(self, ctx):
        self.designs += 1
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


class Backend:
    def __init__(self, fail=0, hang=False, change=None):
        self.fail, self.hang, self.change = fail, hang, change
        self.attempts = 0
        self.decision = None
        self.started = None

    def build(self, ctx, resume=False):
        self.attempts += 1
        self.started = time.time()
        if self.hang and self.attempts == 1:
            time.sleep(1.5)
            ctx.write("backend/app.py", "LATE")   # must raise: this attempt was cancelled
        if self.attempts <= self.fail:
            raise RuntimeError("model fell over")
        ctx.llm([{"role": "user", "content": "build"}])
        if self.change:
            time.sleep(0.05)
            self.decision = ctx.ask_contract_change("Need a list endpoint", self.change)
        time.sleep(0.2)
        ctx.write("backend/app.py", BACKEND)

    def fix(self, ctx, issues):
        ctx.write("backend/app.py", BACKEND)

    def revise(self, ctx, path, instruction):
        ctx.write(path, BACKEND + "# " + instruction + "\n")


class Builder:
    def __init__(self, body=None, sneaky=False, write=True):
        self.body = body or page()
        self.sneaky, self.write = sneaky, write
        self.sneak_error = None
        self.started = None
        self.notes = []
        self.builds = 0
        self.fixes = 0

    def build(self, ctx, resume=False):
        self.builds += 1
        self.started = time.time()
        ctx.llm([{"role": "user", "content": "build"}])
        if self.sneaky:
            try:
                ctx.write("backend/app.py", "hacked")
            except orc.OwnershipError as e:
                self.sneak_error = str(e)
        time.sleep(0.2)
        if self.write:
            ctx.write("index.html", self.body)
        self.notes = ctx.notes()

    def fix(self, ctx, issues):
        self.fixes += 1
        ctx.write("index.html", page())

    def revise(self, ctx, path, instruction):
        ctx.write(path, page(extra="<p>%s</p>" % instruction))


class Reviewer:
    """Fixes a wrong API path with an edit - or, told to, sends edits
    that cannot apply."""
    def __init__(self, bad_edits=False):
        self.calls = 0
        self.seen_rejected = []
        self.bad_edits = bad_edits
        self.seen_findings = []

    def review(self, ctx, findings, rejected):
        self.calls += 1
        self.seen_rejected.append(list(rejected))
        self.seen_findings.append([f["issue"] for f in findings])
        if self.bad_edits:
            return {"edits": [{"file": "index.html", "find": "not in the page", "replace": "x"}], "done": False}
        html = ctx.read("index.html") or ""
        if "/api/contact" in html:
            return {"edits": [{"file": "index.html", "find": "fetch('/api/contact'", "replace": "fetch('/api/messages'",
                               "why": "the contract's endpoint"}], "done": False}
        return {"edits": [], "done": True}


def llm_for(agent):
    def call(messages, max_tokens, effort, label):
        return "ok", "stop", {"in": 100, "out": 40, "model": "stub-" + agent}
    return call


def run(planner=None, backend=None, builder=None, reviewer=None, timeout=30, assets=None, extra_checks=None,
        project=None, resume=False):
    events = []
    lock = threading.Lock()

    def emit(e):
        with lock:
            events.append(e)
    agents = {"architect": planner or Planner(), "backend": backend or Backend(),
              "frontend": builder or Builder(), "reviewer": reviewer or Reviewer()}
    o = orc.Orchestrator(project or orc.Project("a bakery page with a contact form"), agents, llm_for,
                         emit, timeout=timeout, assets=assets, extra_checks=extra_checks)
    return o, o.run(resume=resume), events, agents


# ================================================================ 1
print("== the plan ==")
check("a good plan passes", orc.validate_contract(contract()), [])
check("a plan without a backend passes", orc.validate_contract(contract(backend=False)), [])
bad = contract()
bad["file_tree"]["files"].append({"path": "backend/x.py", "owner": "frontend"})
bad["api"]["endpoints"].append({"method": "FETCH", "path": "messages"})
problems = orc.validate_contract(bad)
check("an owner across the line is refused", any("backend/x.py" in p for p in problems), True)
check("a bad method is refused", any("method" in p for p in problems), True)
check("a path outside /api/ is refused", any("/api/" in p for p in problems), True)
loose = contract()
loose["file_tree"]["files"].append({"path": "css/styles.css", "owner": "frontend"})
check("CSS in its own file is sent back (the page is one file)",
      any("one file" in p for p in orc.validate_contract(loose)), True)
nosec = contract()
nosec["spec"]["sections"] = []
check("a plan with no sections is sent back", any("sections" in p for p in orc.validate_contract(nosec)), True)
badasset = contract(assets=[{"id": "Hero Photo", "kind": "gif"}])
check("a malformed asset is sent back", any("assets" in p for p in orc.validate_contract(badasset)), True)
wrapped = contract()
wrapped["file_tree"]["files"] = [{"path": "frontend/index.html", "owner": "frontend"}]
check("a page under frontend/ is sent back", any("project root" in p for p in orc.validate_contract(wrapped)), True)

# ================================================================ 2
print("== a clean run ==")
o, p, events, agents = run()
check("the run ends done", p.state, "done")
check("every agent ends done", sorted(set(p.status.values())), ["done"])
check("the contract is in the project as files",
      sorted(k for k in p.files if k.startswith("contract/")), sorted(orc.CONTRACT_FILES.values()))
check("each file is tagged with its writer",
      (p.authors["backend/app.py"], p.authors["index.html"], p.authors["contract/api.json"]),
      ("backend", "frontend", "architect"))
contract_at = next(e["t"] for e in events if e["type"] == "contract")
first_builder = min(e["t"] for e in events if e["type"] == "agent" and e["agent"] in orc.BUILDERS
                    and e["status"] == "working")
check("nothing builds before the plan exists", first_builder >= contract_at, True)
check("builder and backend ran at the same time",
      abs(agents["backend"].started - agents["frontend"].started) < 0.15, True)
check("calls are counted per agent",
      {a: u["calls"] for a, u in p.usage.items()}, {"architect": 1, "backend": 1, "frontend": 1})
check("the reviewer looked once and said done", agents["reviewer"].calls, 1)

static_page = "<!doctype html><html><head></head><body><section id=\"hero\"><h1>Bread</h1></section></body></html>"
o, p, events, agents = run(planner=Planner(first=contract(backend=False)), builder=Builder(body=static_page))
check("no API: the backend is skipped, not run", (p.status["backend"], agents["backend"].attempts), ("skipped", 0))
check("...and the run is still done", p.state, "done")

# ================================================================ 3
print("== ownership ==")
o, p, events, agents = run(builder=Builder(sneaky=True))
check("the builder cannot write the backend's file", "belongs to backend" in (agents["frontend"].sneak_error or ""), True)
check("...and the backend's file is untouched", p.files["backend/app.py"], BACKEND)
for who, path in (("frontend", "contract/api.json"), ("frontend", "secret.html")):
    try:
        o.write(who, path, "x")
        got = "written"
    except orc.OwnershipError:
        got = "refused"
    check("%s cannot write %s" % (who, path), got, "refused")

# ================================================================ 4
print("== the reviewer ==")
o, p, events, agents = run(builder=Builder(body=page(call="/api/contact")))
reviews = [e for e in events if e["type"] == "review" and not e.get("final")]
check("round 1: the checks' finding reached the reviewer",
      any("/api/contact" in f for f in agents["reviewer"].seen_findings[0]), True)
check("...its edit was applied", "fetch('/api/messages'" in p.files["index.html"], True)
check("...and the run is done after it", (p.state, reviews[0]["applied"]), ("done", 1))
check("the edit is logged as the reviewer's", any(e["kind"] == "edits" and e["from"] == "reviewer" for e in p.log), True)

o, p, events, agents = run(builder=Builder(body=page(call="/api/contact")), reviewer=Reviewer(bad_edits=True))
check("an edit whose find text is not there is rejected", "fetch('/api/contact'" in p.files["index.html"], True)
check("...the reviewer is shown why, next round",
      "not once" in (agents["reviewer"].seen_rejected[1][0]["why"] if len(agents["reviewer"].seen_rejected) > 1 else ""),
      True)
check("...it stops after %d rounds and reports what is left" % orc.MAX_FIX_ROUNDS,
      (agents["reviewer"].calls, p.state), (orc.MAX_FIX_ROUNDS, "done_with_issues"))

e_once = orc.Orchestrator(orc.Project("x", {"files": {"index.html": "<a><a>"}, "contract": contract()}),
                          {}, llm_for, lambda e: None)
check("a find text that appears twice is rejected, not guessed",
      e_once.apply_edits([{"file": "index.html", "find": "<a>", "replace": "<b>"}])[0], 0)

o, p, events, agents = run(builder=Builder(write=False))
check("a page never written goes back to the builder, not to edits", agents["frontend"].fixes, 1)
check("...and the run ends done once it is written", p.state, "done")

o, p, events, agents = run(extra_checks=lambda files, c: [{"path": "index.html", "issue": "An image has no alt",
                                                            "code": "missing_alt"}])
check("site_check findings (extra_checks) reach the reviewer",
      "An image has no alt" in agents["reviewer"].seen_findings[0], True)

# ================================================================ 5
print("== contract changes ==")
listing = {"method": "GET", "path": "/api/messages", "response": {"type": "array"}}
o, p, events, agents = run(backend=Backend(change={"api": {"endpoints": [listing]}}))
check("the backend's request was approved", agents["backend"].decision, (True, "Added."))
check("the contract is now version 2", p.contract_version, 2)
check("the builder was told", any("contract changed" in n for n in agents["frontend"].notes), True)
o, p, events, agents = run(planner=Planner(approve=False), backend=Backend(change={"api": {"endpoints": [listing]}}))
check("a rejected request leaves the contract alone", (agents["backend"].decision[0], p.contract_version), (False, 1))

# ================================================================ 6
print("== failures ==")
o, p, events, agents = run(backend=Backend(fail=1))
check("one failure is retried, and the run is clean", (agents["backend"].attempts, p.state), (2, "done"))
o, p, events, agents = run(backend=Backend(fail=2))
check("two failures: the backend is marked failed", p.status["backend"], "error")
check("...the builder finished anyway", (p.status["frontend"], "index.html" in p.files), ("done", True))
check("...and the missing backend is reported, not hidden",
      any("no backend route" in i["issue"] or "never written" in i["issue"] for i in p.issues), True)
o, p, events, agents = run(backend=Backend(hang=True), timeout=1)
time.sleep(0.8)
check("a hung attempt is abandoned and retried", agents["backend"].attempts, 2)
check("...its late write is refused", p.files["backend/app.py"], BACKEND)
o, p, events, agents = run(planner=Planner(first={"spec": {}}, fixed={"spec": {}}))
check("no valid plan: nothing is built", (p.state, p.status["backend"], "index.html" in p.files),
      ("failed", "error", False))
planner = Planner(first={"spec": {}})
o, p, events, agents = run(planner=planner)
check("a bad plan is sent back once and the fix is used", (planner.fix_calls, p.state), (1, "done"))

# ================================================================ 7
print("== assets ==")
spec_assets = [{"id": "hero-photo", "kind": "image", "prompt": "bread", "alt": "Loaves"},
               {"id": "oven-loop", "kind": "video", "prompt": "oven", "alt": "The oven"}]
asked = []


def make_assets(items, emit):
    asked.extend(a["id"] for a in items)
    return {"hero-photo": {"url": "https://cdn.example/hero.png", "connector": "images", "cost_usd": 0}}


body = page(extra='<img src="asset:hero-photo" alt="Loaves"><video autoplay muted src="asset:oven-loop"></video>')
o, p, events, agents = run(planner=Planner(first=contract(assets=spec_assets)), builder=Builder(body=body),
                           assets=make_assets)
html = p.files["index.html"]
check("every planned asset was asked for", asked, ["hero-photo", "oven-loop"])
check("a made asset is in the page", 'src="https://cdn.example/hero.png"' in html, True)
check("one that was not made is a placeholder, and the video an image", ("asset:" in html, "<video" in html,
                                                                         "data:image/svg+xml" in html), (False, False, True))


def broken_assets(items, emit):
    raise RuntimeError("connector exploded")


o, p, events, agents = run(planner=Planner(first=contract(assets=spec_assets)), builder=Builder(body=body),
                           assets=broken_assets)
check("a connector that crashes gives placeholders, not a failed build",
      (p.state, "asset:" in p.files["index.html"]), ("done", False))

# ================================================================ 8
print("== resuming ==")
o, p, events, agents = run(backend=Backend(fail=2))
stopped = orc.Project("again", json.loads(json.dumps(p.to_dict())))
planner2, builder2, backend2 = Planner(), Builder(), Backend()
o, p, events, agents = run(planner=planner2, builder=builder2, backend=backend2, project=stopped, resume=True)
check("resuming keeps the plan (no new design)", planner2.designs, 0)
check("...writes what was missing", "backend/app.py" in p.files and p.files["backend/app.py"] == BACKEND, True)
check("...and ends done", p.state, "done")

# ================================================================ 9
print("== hand edits and revisions ==")
o, p, events, agents = run()
p.human_edits["index.html"] = "2026-11-29T10:00:00"
ctx = orc.AgentContext(o, "frontend")
ctx._seen_edits = {}
check("a hand edit is announced to the agent", any("index.html was edited by hand" in n for n in ctx.notes()), True)
check("...once", ctx.notes(), [])
o.revise("frontend", "index.html", "make the heading bigger")
check("a revision is written by the owner", "make the heading bigger" in p.files["index.html"], True)

# ================================================================ 10
print("== static checks caught in live runs ==")
cut = {"index.html": "<html><body><nav class=\"{\"contract_change_request\": {}}", "backend/app.py": BACKEND}
found = orc.static_check(cut, contract())
check("a page cut off part-way is a rewrite for its owner",
      [(i["code"], i.get("fix")) for i in found if i["path"] == "index.html"][:1], [("incomplete_page", "rewrite")])
rel = {"backend/app.py": "from flask import Flask\nfrom .storage import save\napp = Flask(__name__)\n"}
check("a relative import in the backend is a mismatch",
      any("relative import" in i["issue"] for i in orc.static_check(rel, contract())), True)
leaky = {"backend/app.py": "import os\nfrom flask import Flask, send_from_directory\napp = Flask(__name__)\n"
                           "@app.route('/<path:filename>')\ndef s(filename):\n"
                           "    return send_from_directory(ROOT, os.path.normpath(filename))\n"}
found = [i["issue"] for i in orc.static_check(leaky, contract())]
check("normpath before send_from_directory is a mismatch", any("normpath" in i for i in found), True)
check("a catch-all that serves backend/ is a mismatch", any("source" in i for i in found), True)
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
check("a continuation that is not code is asked again, not joined in",
      agent_team.write_file(ctx, "index.html", msgs), "<html><body><nav class=\"site-navigation\"></nav></body></html>")
check("...and continuations are not offered the change protocol",
      agent_team.CHANGE_PROTOCOL in ctx.asked[1][0]["content"], False)
ctx = FakeCtx([("```html\n<!doctype html><html><head><title>Atlas Bakery</title>", "length"),
               ("<!doctype html><html><head><title>Adventure Tours</title></head><body></body></html>", "stop"),
               ("</head><body><h1>Atlas Bakery</h1></body></html>", "stop")])
check("a continuation that starts a NEW page is refused, and asked again",
      agent_team.write_file(ctx, "index.html", msgs).count("<title>"), 1)
ctx = FakeCtx([("```html\n<!doctype html><html><head><title>Atlas Bakery</title>", "length"),
               ("<html><head><title>Adventure Tours</title>", "stop"), ("<!doctype html><html>", "stop")])
try:
    agent_team.write_file(ctx, "index.html", msgs)
    got = "saved"
except RuntimeError:
    got = "failed (and the orchestrator retries)"
check("...twice: the attempt fails rather than saving two pages in one", got,
      "failed (and the orchestrator retries)")
check("the prompts are read from prompts/*.md",
      all(agent_team.load_prompt(n).startswith("Reasoning:") for n in ("planner", "builder", "backend", "reviewer")),
      True)
check("planner and reviewer reason high, the builder medium",
      [agent_team.load_prompt(n).splitlines()[0] for n in ("planner", "reviewer", "builder")],
      ["Reasoning: high", "Reasoning: high", "Reasoning: medium"])

print()
if FAILED:
    print("%d FAILED:" % len(FAILED))
    for f in FAILED:
        print("  - " + f)
    sys.exit(1)
print("all ok")
