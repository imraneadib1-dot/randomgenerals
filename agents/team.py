# -*- coding: utf-8 -*-
"""The agents of the website builder, as the orchestrator runs them
(agents/orchestrator.py says how they stay in sync).

  Planner   (key "architect")  request + web research -> the spec (brand,
            tone, palette, fonts, every section's content, every link's
            destination, the assets to make) and the contract; rules on
            contract change requests
  Builder   (key "frontend")   the whole page as ONE index.html
  Backend   (key "backend")    backend/*.py, only when the site needs a
            server: a Flask app implementing contract/api.json
  Reviewer  (key "reviewer")   the checks' findings + the spec + the page
            -> small find/replace edits, never a rewrite

Each is a model call with its own system prompt, read from prompts/
(planner.md, builder.md, backend.md, reviewer.md) on every call - so the
prompts can be edited without touching code or restarting anything. The
copies below are only what runs when a file is missing. Which model each
agent uses is app.py's business (AGENT_<NAME>_MODEL). What an agent may
touch is the orchestrator's: an agent only reads through its context and
writes through ctx.write, which refuses any file the contract does not
give it.
"""
from __future__ import annotations

import copy
import json
import os
import re

import sitebuilder
from agents.orchestrator import CONTRACT_FILES, owner_for_path

MAX_PARTS = sitebuilder.MAX_CONTINUATIONS     # continuations per file
CONTEXT_CHARS = 14000                         # how much of a file goes into a prompt
PAGE_CHARS = 60000                            # how much of the page the reviewer reads
PROMPTS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "prompts")

QUALITY = """QUALITY BAR - this is a real product, not a demo:
- Complete, working code. No placeholders in code, no TODO or "implement later" stubs, no lorem ipsum, no "..." elisions.
- Clean structure and short comments where the code is not obvious.
- Handle errors and empty states; validate input; never trust the client.
- Accessible (labels, alt text, focus states, contrast) and responsive from 360px to wide screens."""

CHANGE_PROTOCOL = """THE CONTRACT IS LAW. You may not change it. If it truly cannot work as written (a missing field or endpoint you cannot do without), reply with ONLY this JSON object instead of the file:
{"contract_change_request": {"reason": "one sentence", "change": {"api": {"endpoints": [ ...new or replaced endpoints... ]}, "data_models": {"entities": [...]}}}}
The planner decides. Ask only when there is no way to build the file from the contract as it is."""

# What runs when a prompts/*.md file is missing - short on purpose; the
# files are the real prompts.
_FALLBACK = {
    "planner": "Reasoning: high\n\nYou are the PLANNER of a website team. Turn the request into one JSON "
               "object with spec (brand, tone, audience, summary, palette, fonts, sections with id/purpose/"
               "heading/content/cta, links, assets with id/kind/prompt/alt/section, placeholders), api "
               "(endpoints), data_models, design_tokens and file_tree (index.html for the frontend; backend/"
               "app.py and backend/storage.py only if the site stores data). Never invent contact details, "
               "prices or claims: use [placeholders].",
    "builder": "Reasoning: medium\n\nYou are the BUILDER of a website team. Write the complete index.html "
               "(CSS in <style>, JS in <script>) exactly as the spec says: its sections, copy, palette and "
               "fonts; semantic HTML; one h1; working anchors; alt text; mobile first; assets as "
               "src=\"asset:<id>\". Reply with the file in one ```html block.",
    "backend": "Reasoning: medium\n\nYou are the BACKEND ENGINEER. Write a Flask app in backend/ that "
               "implements contract/api.json exactly, with SQLite storage. Reply with the file in one "
               "```python block.",
    "reviewer": "Reasoning: high\n\nYou are the REVIEWER. Fix every problem the automatic checks found, and "
                "anything that breaks the spec, with small find/replace edits. Reply with ONE JSON object: "
                "{\"edits\": [{\"file\": \"index.html\", \"find\": \"...\", \"replace\": \"...\", \"why\": "
                "\"...\"}], \"done\": false}",
}


def load_prompt(name: str) -> str:
    """prompts/<name>.md, read fresh every time."""
    try:
        with open(os.path.join(PROMPTS_DIR, name + ".md"), encoding="utf-8") as f:
            text = f.read().strip()
        return text or _FALLBACK[name]
    except OSError:
        return _FALLBACK[name]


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
            if not _not_code(more) and not _restarts_document(name, body, more):
                break
            if attempt == 2:
                # Better a failed attempt (the orchestrator retries the
                # agent) than a file saved with prose or JSON inside it.
                raise RuntimeError("the model would not continue %s with code" % name)
        body = sitebuilder.join_continuation(body, more)
    if len(body.strip()) < 40:
        raise RuntimeError("the model did not write %s" % name)
    return body


def _restarts_document(name: str, so_far: str, more: str) -> bool:
    """A page's continuation that begins a NEW page. In a live run the
    continuation went to a model whose request had been trimmed to fit a
    free per-minute budget - the trimmed part was the plan - and it wrote
    a whole site for "Adventure Tours" after the bakery's <head>."""
    if not name.endswith(".html"):
        return False
    starts = re.compile(r"<!doctype|<html[\s>]|<head[\s>]|<title[\s>]", re.I)
    return bool(starts.search(so_far or "") and starts.search(more or ""))


def _not_code(text: str) -> bool:
    """A continuation that is a request, an apology or empty, not code."""
    head = (text or "").strip()[:300].lower()
    return (not head or "contract_change_request" in head
            or head.startswith(("i'm sorry", "i am sorry", "sorry", "i cannot", "i can't",
                                "unfortunately", "as an ai")))


# ================================================================ planner
class Architect:
    """The Planner. Kept under its old key so saved workspaces still read."""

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
            {"role": "system", "content": load_prompt("planner")},
            {"role": "user", "content": "Request: " + ctx.request
             + ("\n\nWeb research (pick 2-3 real references from it for spec.references):\n" + research
                if research else "\n\n(No web research available - leave references empty.)")
             + "\n\nReply with the JSON object only."},
        ], 8000, "high", "contract")
        return _json(text) or {}

    def fix_contract(self, ctx, contract: dict, problems: list[str]) -> dict:
        text, _ = ctx.llm([
            {"role": "system", "content": load_prompt("planner")},
            {"role": "user", "content": "Your plan has problems:\n- " + "\n- ".join(problems)
             + "\n\nThe plan:\n" + json.dumps(contract)[:14000]
             + "\n\nReply with the corrected plan: ONE JSON object, same shape, nothing else."},
        ], 8000, "high", "contract fix")
        return _json(text) or contract

    def review_change(self, ctx, current: dict, agent: str, reason: str, change: dict):
        text, _ = ctx.llm([
            {"role": "system", "content": load_prompt("planner")},
            {"role": "user", "content": "The %s asks to change the contract.\nReason: %s\nChange: %s\n\n"
             "Current api.json:\n%s\n\nApprove only if the site truly needs it and it does not break what "
             "the others are building. Reply with ONE JSON object: {\"approve\": true|false, \"why\": \"one sentence\"}"
             % (agent, reason, json.dumps(change)[:3000], json.dumps(current.get("api"))[:6000])},
        ], 800, "low", "change request")
        verdict = _json(text) or {}
        if not verdict.get("approve"):
            return False, None, str(verdict.get("why") or "Not approved.")
        return True, merge_change(current, change), str(verdict.get("why") or "Approved.")


# ================================================================ builders
class _Builder:
    role = ""
    prompt = ""
    effort = "medium"
    max_tokens = 7000

    def _brief(self, ctx, name: str) -> str:
        c = ctx.contract
        return ("SPEC:\n" + json.dumps(c.get("spec"), indent=1, ensure_ascii=False)[:12000]
                + "\n\ncontract/api.json:\n" + json.dumps(c.get("api"), indent=1)[:8000]
                + "\n\ncontract/data-models.json:\n" + json.dumps(c.get("data_models"), indent=1)[:3000])

    def _others(self, ctx, name: str) -> str:
        """The files this agent already wrote, cut to fit."""
        mine = [f["path"] for f in ctx.my_files()]
        return "\n\n".join("### %s (already written)\n%s" % (p, _clip(ctx.read(p) or "", 6000))
                           for p in mine if p != name and ctx.read(p))

    def _ask(self, ctx, name: str, task: str, notes: list[str]) -> list[dict]:
        return [
            {"role": "system", "content": load_prompt(self.prompt) + "\n\n" + QUALITY + "\n\n" + CHANGE_PROTOCOL},
            {"role": "user", "content": "Request: " + ctx.request + "\n\n" + self._brief(ctx, name)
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
            out = write_file(ctx, name, self._ask(ctx, name, task, notes), self.max_tokens, self.effort, name)
            if isinstance(out, dict):
                req = out["contract_change_request"]
                ctx.progress("Asking the planner to change the contract")
                ok, why = ctx.ask_contract_change(str(req.get("reason") or ""), req.get("change") or {})
                notes = ctx.notes() + ["Your contract change request was %s: %s Write the file now, "
                                       "from the contract as it stands." % ("approved" if ok else "rejected", why)]
                continue
            ctx.write(name, out)
            return
        raise RuntimeError("%s kept asking for contract changes instead of writing %s" % (self.role, name))

    def build(self, ctx, resume: bool = False) -> None:
        for f in sorted(ctx.my_files(), key=lambda f: self.order(f["path"])):
            have = ctx.read(f["path"])
            # Resuming: a file already written (and, for a page, complete)
            # is kept as it is.
            if resume and have and (not f["path"].endswith(".html") or "</html>" in have[-400:].lower()):
                ctx.progress("Keeping %s from before" % f["path"])
                continue
            ctx.progress("Writing " + f["path"])
            self._write_one(ctx, f["path"], "Write %s - %s" % (f["path"], f.get("purpose") or ""))

    def order(self, path: str):
        return path

    def fix(self, ctx, issues: list[dict]) -> None:
        by_path: dict[str, list[str]] = {}
        for it in issues:
            by_path.setdefault(it["path"], []).append(it["issue"])
        for path, problems in by_path.items():
            ctx.progress("Rewriting " + path)
            current = ctx.read(path)
            self._write_one(ctx, path, "Write %s again, complete. The checks found:\n- %s\n\n%s"
                            "Keep everything that was already right."
                            % (path, "\n- ".join(problems),
                               ("What is there now:\n%s\n\n" % _clip(current)) if current else ""))

    def revise(self, ctx, path: str, instruction: str) -> None:
        ctx.progress("Revising " + path)
        self._write_one(ctx, path, "Revise %s as the person asks: %s\n\nCurrent %s:\n%s\n\n"
                        "Rewrite the whole file with the change made and everything else kept."
                        % (path, instruction, path, _clip(ctx.read(path) or "", PAGE_CHARS)))


class Backend(_Builder):
    role = "backend"
    prompt = "backend"
    effort = "medium"

    def order(self, path):
        return (0 if "storage" in path or "db" in path else 2 if path.endswith("app.py") else 1, path)


class Frontend(_Builder):
    """The Builder: the whole page in one file."""
    role = "builder"
    prompt = "builder"
    effort = "medium"
    max_tokens = 14000

    def order(self, path):
        return (0 if path == "index.html" else 1, path)

    def _extra(self, ctx, name):
        c = ctx.contract
        assets = [{"id": a.get("id"), "kind": a.get("kind"), "alt": a.get("alt"), "section": a.get("section")}
                  for a in (c.get("spec") or {}).get("assets") or [] if isinstance(a, dict)]
        return ("\n\ncontract/design-tokens.json:\n" + json.dumps(c.get("design_tokens"), indent=1)[:3000]
                + "\n\nASSETS (use as src=\"asset:<id>\"):\n" + json.dumps(assets, indent=1)[:3000])


# ================================================================ reviewer
class Reviewer:
    def review(self, ctx, findings: list[dict], rejected: list[dict]) -> dict:
        """The checks' findings + the spec + the page -> find/replace
        edits. -> {"edits": [...], "done": bool}"""
        files = ctx.files()
        pages = {n: b for n, b in files.items() if n.endswith(".html") and owner_for_path(n) == "frontend"}
        if not pages:
            return {"edits": [], "done": True}
        ctx.progress("Reviewing the page against the spec and the checks")
        c = ctx.contract
        found = "\n".join("- [%s] %s%s" % (f.get("path"), f.get("issue"),
                                            (" (at: %s)" % f["where"]) if f.get("where") else "")
                          for f in findings) or "- none"
        bounced = "\n".join("- %s: %s" % (r.get("why"), r.get("find")) for r in rejected or [])
        page_text = "\n\n".join("### %s\n```html\n%s\n```" % (n, _clip(b, PAGE_CHARS)) for n, b in pages.items())
        backend = files.get("backend/app.py")
        text, _ = ctx.llm([
            {"role": "system", "content": load_prompt("reviewer")},
            {"role": "user", "content": "SPEC:\n" + json.dumps(c.get("spec"), ensure_ascii=False)[:9000]
             + "\n\ncontract/api.json:\n" + json.dumps(c.get("api"))[:5000]
             + "\n\nAUTOMATIC CHECKS (fix every one):\n" + found
             + ("\n\nREJECTED LAST ROUND (the find text was not in the file exactly once - copy it exactly):\n"
                + bounced if bounced else "")
             + ("\n\nbackend/app.py (for the API's real paths and messages):\n" + _clip(backend, 6000)
                if backend else "")
             + "\n\nTHE PAGE:\n" + page_text
             + "\n\nReply with the JSON object only."},
        ], 6000, "high", "review")
        obj = _json(text) or {}
        edits = [e for e in obj.get("edits") or [] if isinstance(e, dict) and e.get("find")]
        return {"edits": edits[:30], "done": bool(obj.get("done")) and not edits}


README = """# {title}

Built at RandomGenerals by a team of agents: a planner wrote the spec and
the contract (contract/), a builder wrote the page (index.html), a backend
engineer wrote the server (backend/, when the site needs one) and a
reviewer checked the page and fixed what it found.

## Run it

If there is a backend/ folder:

    python -m venv .venv
    .venv/bin/pip install flask          (Windows: .venv\\Scripts\\pip install flask)
    .venv/bin/python backend/app.py      (Windows: .venv\\Scripts\\python backend\\app.py)

Then open http://localhost:8000. Data is stored in SQLite under backend/data
(set STORAGE_DIR to change it). Without a backend, open index.html directly.

## The contract

contract/spec.json is the plan - sections, copy, palette, fonts, assets;
contract/api.json is every endpoint the page calls; contract/data-models.json
the data; contract/design-tokens.json the colours, fonts and spacing;
contract/file-tree.json who wrote which file.
"""


def team(search=None) -> dict:
    return {"architect": Architect(search), "backend": Backend(), "frontend": Frontend(),
            "reviewer": Reviewer()}


__all__ = ["Architect", "Backend", "Frontend", "Reviewer", "team", "merge_change", "load_prompt",
           "owner_for_path", "CONTRACT_FILES"]
