# -*- coding: utf-8 -*-
"""The three agents of the website builder, as the orchestrator runs them
(agents/orchestrator.py says how they stay in sync).

Each is a model call with its own system prompt; which model is app.py's
business (AGENT_<NAME>_MODEL). What an agent may touch is the
orchestrator's: an agent here only ever reads through its context and
writes through ctx.write, which refuses any file the contract does not
give it.

  Architect   request + web research -> spec and contract; rules on
              contract change requests; reviews the finished project
  Backend     backend/*.py: a Flask app implementing contract/api.json
  Frontend    the pages, styles and scripts, calling the API as written

The quality bar is in the prompts - production code, commented, nothing
left as a placeholder - and the integration review holds them to it.
"""
from __future__ import annotations

import copy
import json
import re

import sitebuilder
from agents.orchestrator import CONTRACT_FILES, owner_for_path

MAX_PARTS = sitebuilder.MAX_CONTINUATIONS     # continuations per file
CONTEXT_CHARS = 14000                         # how much of a file goes into a prompt

QUALITY = """QUALITY BAR - this is a real product, not a demo:
- Complete, working code. No placeholders, no TODO or "implement later" stubs, no lorem ipsum, no "..." elisions.
- Clean structure and short comments where the code is not obvious.
- Handle errors and empty states; validate input; never trust the client.
- Accessible (labels, alt text, focus states, contrast) and responsive from 360px to wide screens."""

CHANGE_PROTOCOL = """THE CONTRACT IS LAW. You may not change it. If it truly cannot work as written (a missing field or endpoint you cannot do without), reply with ONLY this JSON object instead of the file:
{"contract_change_request": {"reason": "one sentence", "change": {"api": {"endpoints": [ ...new or replaced endpoints... ]}, "data_models": {"entities": [...]}}}}
The architect decides. Ask only when there is no way to build the file from the contract as it is."""


def _json(text: str):
    return sitebuilder._json_object(text or "")


def _clip(text: str, n: int = CONTEXT_CHARS) -> str:
    text = text or ""
    return text if len(text) <= n else text[:n] + "\n/* ...cut for length... */"


def merge_change(contract: dict, change: dict) -> dict:
    """An approved change, applied: endpoints replace by method+path,
    entities by name, file-tree entries by path, tokens by key."""
    new = copy.deepcopy(contract)
    eps = (change.get("api") or {}).get("endpoints") or []
    have = new.setdefault("api", {}).setdefault("endpoints", [])
    for ep in eps:
        if not isinstance(ep, dict):
            continue
        key = (str(ep.get("method", "")).upper(), ep.get("path"))
        have[:] = [e for e in have if (str(e.get("method", "")).upper(), e.get("path")) != key] + [ep]
    ents = (change.get("data_models") or {}).get("entities") or []
    have_e = new.setdefault("data_models", {}).setdefault("entities", [])
    for ent in ents:
        if isinstance(ent, dict):
            have_e[:] = [e for e in have_e if e.get("name") != ent.get("name")] + [ent]
    for f in (change.get("file_tree") or {}).get("files") or []:
        if isinstance(f, dict) and f.get("path"):
            files = new.setdefault("file_tree", {}).setdefault("files", [])
            files[:] = [x for x in files if x.get("path") != f["path"]] + [f]
    for group, values in (change.get("design_tokens") or {}).items():
        if isinstance(values, dict):
            new.setdefault("design_tokens", {}).setdefault(group, {}).update(values)
    return new


def write_file(ctx, name: str, messages: list[dict], max_tokens: int = 7000,
               effort: str = "low", label: str = "") -> str | dict:
    """Ask for one file, continuing it while the model runs out of room.
    -> the file, or {"contract_change_request": ...} when the agent asks
    for one instead."""
    text, finish = ctx.llm(messages, max_tokens, effort, label or name)
    if "contract_change_request" in (text or "")[:400]:
        req = _json(text)
        if isinstance(req, dict) and isinstance(req.get("contract_change_request"), dict):
            return req
    body = sitebuilder._fenced(text)
    parts = 0
    # A continuation is told nothing about contract change requests: in a
    # live run the model answered "continue the page" with one - JSON, in
    # the middle of index.html - and it was joined into the file.
    continue_system = {"role": "system", "content": messages[0]["content"].replace(
        CHANGE_PROTOCOL, "You are part-way through writing a file. Only ever output its code.")}
    while finish == "length" and parts < MAX_PARTS:
        parts += 1
        ctx.progress("%s ran long - continuing it (part %d)" % (name, parts + 1))
        for attempt in (1, 2):
            more, finish = ctx.llm([continue_system, messages[-1],
                                    {"role": "assistant", "content": "```"
                                     + sitebuilder.lang_of(name) + "\n" + body[-9000:]},
                                    {"role": "user", "content": sitebuilder.CONTINUE_ASK}],
                                   max_tokens, "low", "%s (part %d)" % (name, parts + 1))
            if not _not_code(more):
                break
            if attempt == 2:
                # Better a failed attempt (the orchestrator retries the
                # agent) than a file saved with prose or JSON inside it.
                raise RuntimeError("the model would not continue %s with code" % name)
        body = sitebuilder.join_continuation(body, more)
    if len(body.strip()) < 40:
        raise RuntimeError("the model did not write %s" % name)
    return body


def _not_code(text: str) -> bool:
    """A continuation that is a request, an apology or empty, not code."""
    head = (text or "").strip()[:300].lower()
    return (not head or "contract_change_request" in head
            or head.startswith(("i'm sorry", "i am sorry", "sorry", "i cannot", "i can't",
                                "unfortunately", "as an ai")))


# ================================================================ architect
ARCHITECT_SYSTEM = """You are the ARCHITECT of a three-agent team building a website: you, a backend engineer and a frontend engineer. You write the spec and the CONTRACT both engineers build from. They work at the same time without talking, so the contract must leave nothing to guess: every endpoint with exact paths, methods, request and response JSON schemas and errors; every entity and field; every design token; every file and who owns it.

Stack, fixed: the backend is Python + Flask (backend/app.py, plus backend/storage.py for SQLite persistence; more backend/*.py only if truly needed). The frontend is plain HTML, CSS and modern JavaScript (no build step, no framework) AT THE PROJECT ROOT, never in a frontend/ folder: index.html (more pages only if the request needs them), css/styles.css, js/app.js. All API paths start with /api/. The backend also serves the frontend files, so the frontend calls the API with relative paths like fetch('/api/messages').

Ownership: backend/* is the backend's, everything else the frontend's. Keep it to the files the site needs (usually 4-8)."""

CONTRACT_SHAPE = """Reply with ONE JSON object and nothing else:
{
 "spec": {"title": "...", "summary": "2-3 sentences", "audience": "...", "pages": [{"path": "index.html", "sections": ["hero", "..."]}],
          "features": ["..."], "style": "the design direction in 2 sentences", "references": [{"title": "...", "url": "...", "take": "what to borrow"}]},
 "api": {"endpoints": [{"method": "POST", "path": "/api/...", "summary": "...",
          "request": {JSON schema of the body, or {} for none}, "response": {JSON schema of a success body},
          "errors": [{"status": 400, "body": {"error": "string"}, "when": "..."}]}]},
 "data_models": {"entities": [{"name": "Message", "fields": [{"name": "id", "type": "integer", "required": true, "notes": "..."}]}]},
 "design_tokens": {"colors": {"bg": "#...", "surface": "#...", "text": "#...", "muted": "#...", "accent": "#...", "accent_text": "#...", "border": "#...", "error": "#...", "success": "#..."},
                   "fonts": {"display": "a Google Font", "body": "a Google Font"}, "spacing": {"xs": "4px", "sm": "8px", "md": "16px", "lg": "24px", "xl": "48px", "section": "96px"},
                   "radius": {"sm": "6px", "md": "12px"}, "shadow": {"card": "..."}},
 "file_tree": {"files": [{"path": "backend/app.py", "owner": "backend", "purpose": "..."}, {"path": "index.html", "owner": "frontend", "purpose": "..."}]}
}"""


class Architect:
    def __init__(self, search=None):
        self.search = search            # (query, n) -> [{"title","url","snippet"}]

    def _research(self, ctx) -> str:
        if not self.search:
            return ""
        ctx.progress("Searching the web for reference sites")
        lines = []
        for q in ("best %s website design examples" % ctx.request[:80], ctx.request[:120]):
            try:
                for r in self.search(q, 4) or []:
                    lines.append("- %s (%s): %s" % ((r.get("title") or "")[:90], (r.get("url") or "")[:100],
                                                     (r.get("snippet") or "")[:240]))
            except Exception:           # noqa: BLE001 - research is a bonus, not a step
                continue
        return "\n".join(lines[:8])

    def design(self, ctx) -> dict:
        research = self._research(ctx)
        ctx.progress("Writing the spec and the contract")
        text, _ = ctx.llm([
            {"role": "system", "content": ARCHITECT_SYSTEM},
            {"role": "user", "content": "Request: " + ctx.request
             + ("\n\nWeb research (pick 2-3 real references from it for spec.references):\n" + research
                if research else "\n\n(No web research available - leave references empty.)")
             + "\n\n" + CONTRACT_SHAPE},
        ], 6000, "medium", "contract")
        return _json(text) or {}

    def fix_contract(self, ctx, contract: dict, problems: list[str]) -> dict:
        text, _ = ctx.llm([
            {"role": "system", "content": ARCHITECT_SYSTEM},
            {"role": "user", "content": "Your contract has problems:\n- " + "\n- ".join(problems)
             + "\n\nThe contract:\n" + json.dumps(contract)[:12000]
             + "\n\nReply with the corrected contract: ONE JSON object, same shape, nothing else."},
        ], 6000, "low", "contract fix")
        return _json(text) or contract

    def review_change(self, ctx, current: dict, agent: str, reason: str, change: dict):
        text, _ = ctx.llm([
            {"role": "system", "content": ARCHITECT_SYSTEM},
            {"role": "user", "content": "The %s engineer asks to change the contract.\nReason: %s\nChange: %s\n\n"
             "Current api.json:\n%s\n\nApprove only if the site truly needs it and it does not break what the "
             "other engineer is building. Reply with ONE JSON object: {\"approve\": true|false, \"why\": \"one sentence\"}"
             % (agent, reason, json.dumps(change)[:3000], json.dumps(current.get("api"))[:6000])},
        ], 800, "low", "change request")
        verdict = _json(text) or {}
        if not verdict.get("approve"):
            return False, None, str(verdict.get("why") or "Not approved.")
        return True, merge_change(current, change), str(verdict.get("why") or "Approved.")

    def review(self, ctx, static_issues: list[dict]) -> list[dict]:
        """What a regex cannot see: a field named one way on each side, a
        response the page reads wrongly, a form that sends what the API
        does not accept."""
        files = ctx.files()
        backend = "\n\n".join("### %s\n%s" % (n, _clip(b, 9000)) for n, b in files.items()
                              if n.startswith("backend/") and n.endswith(".py"))
        front = "\n\n".join("### %s\n%s" % (n, _clip(b, 9000)) for n, b in files.items()
                            if n.endswith(".js") and not n.startswith(("backend/", "contract/")))
        if not backend and not front:
            return []
        ctx.progress("Reviewing the API calls against the routes and the contract")
        text, _ = ctx.llm([
            {"role": "system", "content": ARCHITECT_SYSTEM},
            {"role": "user", "content": "Integration review. contract/api.json:\n" + files.get(CONTRACT_FILES["api"], "")
             + "\n\nBACKEND:\n" + backend + "\n\nFRONTEND SCRIPTS:\n" + front
             + "\n\nAlready found (do not repeat): " + json.dumps([i["issue"] for i in static_issues])[:2000]
             + "\n\nList every real MISMATCH between the frontend's calls, the backend's routes and the contract: "
               "wrong field names, wrong JSON shapes, wrong status handling, missing validation the contract "
               "promises. Not style, not suggestions. Reply with ONE JSON object: "
               "{\"mismatches\": [{\"path\": \"the file that must change\", \"issue\": \"what is wrong and what the contract says\"}]} "
               "- an empty list if it all lines up."},
        ], 3000, "low", "integration review")
        found = (_json(text) or {}).get("mismatches") or []
        return [m for m in found if isinstance(m, dict) and m.get("path") in files][:12]


# ================================================================ builders
class _Builder:
    role = ""
    system = ""

    def _contract_brief(self, ctx) -> str:
        c = ctx.contract
        return ("SPEC:\n" + json.dumps(c.get("spec"), indent=1)[:4000]
                + "\n\ncontract/api.json:\n" + json.dumps(c.get("api"), indent=1)[:9000]
                + "\n\ncontract/data-models.json:\n" + json.dumps(c.get("data_models"), indent=1)[:3000])

    def _others(self, ctx, name: str) -> str:
        """The files this agent already wrote, cut to fit."""
        mine = [f["path"] for f in ctx.my_files()]
        return "\n\n".join("### %s (already written)\n%s" % (p, _clip(ctx.read(p) or "", 6000))
                           for p in mine if p != name and ctx.read(p))

    def _ask(self, ctx, name: str, task: str, notes: list[str]) -> list[dict]:
        return [
            {"role": "system", "content": self.system + "\n\n" + QUALITY + "\n\n" + CHANGE_PROTOCOL},
            {"role": "user", "content": "Request: " + ctx.request + "\n\n" + self._contract_brief(ctx)
             + self._extra(ctx, name) + "\n\n" + self._others(ctx, name)
             + ("\n\nNOTES:\n- " + "\n- ".join(notes) if notes else "")
             + "\n\nTASK: " + task + "\n\nReply with the complete file in a single ```"
             + sitebuilder.lang_of(name) + " block and nothing else."},
        ]

    def _extra(self, ctx, name: str) -> str:
        return ""

    def _write_one(self, ctx, name: str, task: str) -> None:
        notes = ctx.notes()
        for _ in range(2):
            out = write_file(ctx, name, self._ask(ctx, name, task, notes), label=name)
            if isinstance(out, dict):
                req = out["contract_change_request"]
                ctx.progress("Asking the architect to change the contract")
                ok, why = ctx.ask_contract_change(str(req.get("reason") or ""), req.get("change") or {})
                notes = ctx.notes() + ["Your contract change request was %s: %s Write the file now, "
                                       "from the contract as it stands." % ("approved" if ok else "rejected", why)]
                continue
            ctx.write(name, out)
            return
        raise RuntimeError("%s kept asking for contract changes instead of writing %s" % (self.role, name))

    def build(self, ctx) -> None:
        for f in sorted(ctx.my_files(), key=lambda f: self.order(f["path"])):
            ctx.progress("Writing " + f["path"])
            self._write_one(ctx, f["path"], "Write %s - %s" % (f["path"], f.get("purpose") or ""))

    def order(self, path: str):
        return path

    def fix(self, ctx, issues: list[dict]) -> None:
        by_path: dict[str, list[str]] = {}
        for it in issues:
            by_path.setdefault(it["path"], []).append(it["issue"])
        for path, problems in by_path.items():
            ctx.progress("Fixing " + path)
            current = ctx.read(path)
            self._write_one(ctx, path, "Fix %s. The integration review found:\n- %s\n\n%s"
                            "Rewrite the whole file with these fixed and everything else kept."
                            % (path, "\n- ".join(problems),
                               ("Current %s:\n%s\n\n" % (path, _clip(current))) if current else ""))

    def revise(self, ctx, path: str, instruction: str) -> None:
        ctx.progress("Revising " + path)
        self._write_one(ctx, path, "Revise %s as the person asks: %s\n\nCurrent %s:\n%s\n\n"
                        "Rewrite the whole file with the change made and everything else kept."
                        % (path, instruction, path, _clip(ctx.read(path) or "")))


class Backend(_Builder):
    role = "backend"
    system = """You are the BACKEND ENGINEER of a three-agent team. You write only backend/*.py: a Python Flask app that implements contract/api.json EXACTLY - every endpoint, path, method, request validation, response shape and error status - with SQLite persistence.

Rules:
- backend/app.py defines `app = Flask(__name__)` at module level and ends with `if __name__ == "__main__":` starting it on PORT from the environment (default 8000).
- It is run as `python backend/app.py`: import sibling modules directly (`from storage import save_message`), never with a relative import (`from .storage`).
- It also serves the frontend, with EXACTLY this (send_from_directory already refuses ../ and works on Windows; do not add os.path.normpath or your own path handling):
    ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

    @app.get("/")
    def index():
        return send_from_directory(ROOT, "index.html")

    @app.get("/<path:name>")
    def static_file(name):
        # The site's own files only - never the server code or the contract.
        if name.split("/")[0] in ("backend", "contract") or name.startswith("."):
            abort(404)
        return send_from_directory(ROOT, name)
- Persistence in SQLite at STORAGE_DIR (env, default backend/data), tables created at import time or on first use, parameterised queries only.
- Read JSON bodies with request.get_json(silent=True); return JSON errors as the contract's errors say; add a simple per-IP rate limit on write endpoints and basic security headers.
- Type hints and docstrings. Standard library + Flask only."""

    def order(self, path):
        return (0 if "storage" in path or "db" in path else 2 if path.endswith("app.py") else 1, path)


class Frontend(_Builder):
    role = "frontend"
    system = """You are the FRONTEND ENGINEER of a three-agent team. You write only the files the browser loads: HTML pages, css/*.css and js/*.js. The design follows contract/design-tokens.json exactly (as CSS custom properties) and every API call follows contract/api.json exactly - same path, method, body fields and response handling, with relative URLs like fetch('/api/messages').

Rules:
- Plain HTML, CSS and modern JavaScript, no framework, no build step. Load the two Google Fonts from the tokens.
- Design like a top studio: a strong hero, real and specific copy (never lorem ipsum), generous spacing, clear hierarchy, hover and focus states, smooth but subtle motion.
- Forms: labels, inline validation, a disabled button and spinner while sending, success and error messages from the API's responses.
- Every element the scripts touch has a stable id or data attribute."""

    def order(self, path):
        return (0 if path.endswith(".html") else 1 if path.endswith(".css") else 2, path)

    def _extra(self, ctx, name):
        tokens = json.dumps(ctx.contract.get("design_tokens"), indent=1)[:3000]
        return "\n\ncontract/design-tokens.json:\n" + tokens


README = """# {title}

Built by three agents at RandomGenerals: an architect wrote the contract
(contract/), a backend agent wrote backend/, a frontend agent wrote the rest.

## Run it

    python -m venv .venv
    .venv/bin/pip install flask          (Windows: .venv\\Scripts\\pip install flask)
    .venv/bin/python backend/app.py      (Windows: .venv\\Scripts\\python backend\\app.py)

Then open http://localhost:8000. Data is stored in SQLite under backend/data
(set STORAGE_DIR to change it).

## The contract

contract/api.json is every endpoint the page calls, with its request and
response shapes; contract/data-models.json the data; contract/design-tokens.json
the colours, fonts and spacing; contract/file-tree.json who wrote which file.
"""


def team(search=None) -> dict:
    return {"architect": Architect(search), "backend": Backend(), "frontend": Frontend()}


__all__ = ["Architect", "Backend", "Frontend", "team", "merge_change", "owner_for_path"]
