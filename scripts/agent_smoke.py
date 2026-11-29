# -*- coding: utf-8 -*-
"""Try the website agents against the REAL models, one at a time.

    python3 scripts/agent_smoke.py architect          "a bakery landing page with a contact form"
    python3 scripts/agent_smoke.py architect,backend  "..."
    python3 scripts/agent_smoke.py all                "..."   (the whole orchestrated run)

Uses the keys in .env and a throwaway database (nothing is saved to the
app's own), prints what each agent produced, what it cost in tokens and
which model answered, and writes the project to /tmp/agent-smoke/.
For checking a model change before it reaches people.
"""
import json
import os
import sys
import tempfile
import time

os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="smoke-"), "smoke.db")
os.environ.setdefault("OLLAMA_URL", "http://127.0.0.1:1")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import app as appmod                                       # noqa: E402
from agents import orchestrator as orc                     # noqa: E402
from agents import team as agent_team                      # noqa: E402

which = sys.argv[1] if len(sys.argv) > 1 else "architect"
ask = sys.argv[2] if len(sys.argv) > 2 else "Build a landing page with a contact form that saves messages."
OUT = os.path.join(tempfile.gettempdir(), "agent-smoke")


def emit(e):
    if e["type"] in ("agent", "progress", "contract", "file", "review", "run", "message"):
        who = e.get("agent") or e.get("from") or ""
        what = e.get("text") or e.get("detail") or e.get("path") or e.get("summary") or e.get("note") or e.get("state")
        if e["type"] == "review":
            what = "%d issue(s): %s" % (len(e["issues"]), "; ".join(i["issue"][:90] for i in e["issues"][:4]))
        print("  [%-9s] %-8s %s" % (who, e["type"], str(what)[:150]), flush=True)


project = orc.Project(ask)
o = orc.Orchestrator(project, agent_team.team(search=appmod.websearch.search),
                     appmod._agent_llm_for(emit), emit, extra_checks=appmod.site_check.as_issues)
for a in orc.AGENTS:
    print("%-9s asks %s first" % (a, appmod._agent_model(a)))
t0 = time.time()

if which == "all":
    o.run()
else:
    steps = which.split(",")
    if "architect" in steps or not project.contract:
        ok, res = o._attempt("architect", lambda ctx: agent_team.Architect(appmod.websearch.search).design(ctx))
        problems = orc.validate_contract(res) if ok else [res]
        print("contract problems:", problems or "none")
        if ok and problems:
            res = agent_team.Architect().fix_contract(orc.AgentContext(o, "architect"), res, problems)
            problems = orc.validate_contract(res)
            print("after one fix:", problems or "none")
        if problems:
            sys.exit(1)
        o._set_contract(res, "smoke")
    for agent in ("backend", "frontend"):
        if agent in steps:
            ok, res = o._attempt(agent, lambda ctx, a=agent: o.agents[a].build(ctx))
            print("%s: %s" % (agent, "ok" if ok else res))
    if "backend" in steps and "frontend" in steps:
        print("static check:", json.dumps(orc.static_check(project.files, project.contract), indent=1)[:2000])

print("\n%.0fs. Files:" % (time.time() - t0))
for path, body in sorted(project.files.items()):
    print("  %-28s %6d chars  by %s" % (path, len(body), project.authors.get(path)))
print("Usage:", json.dumps(project.usage))
for path, body in project.files.items():
    dest = os.path.join(OUT, path)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "w", encoding="utf-8") as f:
        f.write(body)
print("Written to", OUT)
