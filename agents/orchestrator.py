# -*- coding: utf-8 -*-
"""Three agents building one website, in sync.

  architect   turns the request into a SPEC and a CONTRACT, runs first,
              and nothing else starts until the contract is valid. Later
              it rules on contract change requests and reviews the
              finished project for mismatches.
  backend     writes only the files the contract gives it (backend/...),
              implementing contract/api.json exactly
  frontend    writes only its files (pages, styles, scripts), calling the
              API exactly as contract/api.json says, styled from
              contract/design-tokens.json

THE CONTRACT IS THE ONLY SOURCE OF TRUTH. It lives in the project as
contract/*.json, owned by the architect; no other agent can write it. An
agent that needs it changed sends a contract change request; the
architect approves or rejects it; an approved change bumps the contract's
version and both builders are told at their next step.

THE ORCHESTRATOR HOLDS THE PROJECT - files, who owns each, the contract,
the message log, what each agent has spent - and every write goes
through it. An agent never touches the project directly: it gets an
AgentContext, and the context checks ownership on every write.

Backend and frontend run at the same time, each in its own thread. One
that raises or runs past AGENT_TIMEOUT is retried once with a fresh
context, then marked failed - the other carries on. After both, the
integration check (static, then the architect's own review) lists
mismatches, each goes back to the agent that owns the file, and that
repeats up to MAX_FIX_ROUNDS times; whatever is left is shown, not hidden.

Nothing here knows about Flask, the database or any model. The agents
are objects with the methods below, `llm_for(agent)` makes their model
calls, and `emit(event)` is where the run's progress goes - app.py wires
those to the real models and to workspace_events; check_orchestrator.py
wires them to stubs.
"""
from __future__ import annotations

import copy
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from typing import Any, Callable

AGENTS = ("architect", "backend", "frontend", "reviewer")
BUILDERS = ("backend", "frontend")
# Shown to people as the Planner, the Backend, the Builder and the Reviewer.
LABELS = {"architect": "Planner", "backend": "Backend", "frontend": "Builder", "reviewer": "Reviewer"}
CONTRACT_FILES = {
    "api": "contract/api.json",
    "data_models": "contract/data-models.json",
    "design_tokens": "contract/design-tokens.json",
    "file_tree": "contract/file-tree.json",
    "spec": "contract/spec.json",
}
MAX_FIX_ROUNDS = 3
AGENT_TIMEOUT = 900          # seconds per attempt; builds wait out rate limits
MAX_FILES = 30
MAX_FILE_CHARS = 80000
HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")


class OwnershipError(PermissionError):
    """An agent tried to write a file the contract does not give it."""


class Cancelled(RuntimeError):
    """This attempt was abandoned (it timed out and a retry replaced it)."""


# ---------------------------------------------------------------- contract
def _safe_path(path: str) -> bool:
    return (bool(path) and not path.startswith(("/", "\\")) and ".." not in path.split("/")
            and re.fullmatch(r"[A-Za-z0-9._/-]{1,120}", path) is not None)


def owner_for_path(path: str) -> str:
    """Who may own a path at all: backend/ is the backend's, contract/ the
    architect's, everything else (what the browser loads) the frontend's.
    The file tree assigns files within these bounds; it cannot cross them."""
    if path.startswith("contract/"):
        return "architect"
    if path.startswith("backend/"):
        return "backend"
    return "frontend"


def validate_contract(c: Any) -> list[str]:
    """What is wrong with a contract, in sentences the architect can act on.
    Empty when it is usable."""
    if not isinstance(c, dict):
        return ["The contract must be one JSON object."]
    problems = []
    for key in ("spec", "api", "data_models", "design_tokens", "file_tree"):
        if not isinstance(c.get(key), dict):
            problems.append("contract.%s is missing or not an object." % key)
    if problems:
        return problems
    endpoints = c["api"].get("endpoints")
    if not isinstance(endpoints, list):
        problems.append("api.endpoints must be a list (it may be empty).")
        endpoints = []
    seen = set()
    for i, ep in enumerate(endpoints):
        if not isinstance(ep, dict):
            problems.append("api.endpoints[%d] is not an object." % i)
            continue
        method = str(ep.get("method") or "").upper()
        path = str(ep.get("path") or "")
        if method not in HTTP_METHODS:
            problems.append("api.endpoints[%d].method must be one of %s." % (i, ", ".join(HTTP_METHODS)))
        if not path.startswith("/api/"):
            problems.append("api.endpoints[%d].path must start with /api/ (got %r)." % (i, path))
        if (method, path) in seen:
            problems.append("api.endpoints has %s %s twice." % (method, path))
        seen.add((method, path))
        for part in ("request", "response"):
            if part in ep and not isinstance(ep[part], dict):
                problems.append("api.endpoints[%d].%s must be an object (a JSON schema)." % (i, part))
    files = c["file_tree"].get("files")
    if not isinstance(files, list) or not files:
        problems.append("file_tree.files must list every file to write, each with a path and an owner.")
        files = []
    if len(files) > MAX_FILES:
        problems.append("file_tree.files lists %d files; keep it to %d." % (len(files), MAX_FILES))
    paths = set()
    for i, f in enumerate(files):
        if not isinstance(f, dict):
            problems.append("file_tree.files[%d] is not an object." % i)
            continue
        path, owner = str(f.get("path") or ""), f.get("owner")
        if not _safe_path(path):
            problems.append("file_tree.files[%d].path %r is not a safe relative path." % (i, path))
            continue
        if path in paths:
            problems.append("file_tree lists %s twice." % path)
        paths.add(path)
        if owner not in BUILDERS:
            problems.append("%s: owner must be \"backend\" or \"frontend\"." % path)
        elif owner != owner_for_path(path):
            problems.append("%s: the %s cannot own it - backend files live under backend/, "
                            "contract files are the architect's, everything else is the frontend's."
                            % (path, owner))
    if endpoints and not any(str(f.get("owner")) == "backend" for f in files if isinstance(f, dict)):
        problems.append("The API has endpoints but no file is given to the backend.")
    paths_listed = [str(f.get("path", "")) for f in files if isinstance(f, dict)]
    # The page is ONE file (prompts/planner.md): its CSS and JS live inside it.
    loose = [p for p in paths_listed if owner_for_path(p) == "frontend" and not p.endswith(".html")]
    if loose:
        problems.append("The page is one file: put the CSS in a <style> and the JS in a <script> inside "
                        "index.html instead of separate files (%s)." % ", ".join(loose[:4]))
    spec = c["spec"]
    sections = spec.get("sections")
    if not isinstance(sections, list) or not sections:
        problems.append("spec.sections must list the page's sections in order, each with an id, a purpose, "
                        "a heading and its real content.")
    else:
        ids = [s.get("id") for s in sections if isinstance(s, dict)]
        if len(ids) != len(sections) or not all(isinstance(i, str) and re.fullmatch(r"[a-z][a-z0-9-]*", i or "")
                                                 for i in ids):
            problems.append("Every spec.sections entry needs an id in lowercase letters and hyphens.")
        elif len(set(ids)) != len(ids):
            problems.append("spec.sections has the same id twice.")
    assets = spec.get("assets", [])
    if not isinstance(assets, list):
        problems.append("spec.assets must be a list (it may be empty).")
    else:
        for a in assets:
            if not (isinstance(a, dict) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", str(a.get("id") or ""))
                    and a.get("kind") in ("image", "video") and str(a.get("prompt") or "").strip()):
                problems.append("Every spec.assets entry needs an id (lowercase, hyphens), a kind "
                                "(\"image\" or \"video\") and a prompt.")
                break
    # The backend serves the project root, and a published site starts at
    # its index.html: a live run put the pages under frontend/ and the
    # backend it was given served a 404 for "/".
    if "index.html" not in paths_listed:
        problems.append("file_tree must have index.html at the project root (not inside a folder) - "
                        "the backend serves the root and the site opens there.")
    wrapped = sorted({p.split("/")[0] for p in paths_listed
                      if p.split("/")[0] in ("frontend", "client", "public", "src", "static", "www")})
    if wrapped:
        problems.append("Put the frontend's files at the project root (index.html, css/, js/), "
                        "not under %s/." % wrapped[0])
    return problems


def contract_files(c: dict) -> dict[str, str]:
    return {path: json.dumps(c.get(key, {}), indent=2, ensure_ascii=False) + "\n"
            for key, path in CONTRACT_FILES.items()}


def endpoint_matcher(path: str) -> re.Pattern:
    """/api/messages/{id} or /api/messages/<id> -> a regex over real paths."""
    rx = re.sub(r"\\\{[^}]*\\\}|\\<[^>]*\\>", "[^/]+", re.escape(path.rstrip("/") or "/"))
    return re.compile("^" + rx + "/?$")


# ---------------------------------------------------------------- the project
class Project:
    """Everything one build is: plain data, saved after every change."""

    def __init__(self, request: str, data: dict | None = None):
        d = data or {}
        self.request = d.get("request", request)
        self.files: dict[str, str] = dict(d.get("files") or {})
        self.authors: dict[str, str] = dict(d.get("authors") or {})   # path -> who last wrote it
        self.contract: dict = d.get("contract") or {}
        self.contract_version: int = int(d.get("contract_version") or 0)
        self.status: dict[str, str] = dict(d.get("status") or {a: "waiting" for a in AGENTS})
        self.log: list[dict] = list(d.get("log") or [])
        self.usage: dict[str, dict] = dict(d.get("usage") or {})
        self.human_edits: dict[str, str] = dict(d.get("human_edits") or {})
        self.issues: list[dict] = list(d.get("issues") or [])
        self.state: str = d.get("state", "new")
        # What each agent has already been told (contract version, hand
        # edits), kept across runs: an edit made between two runs is news
        # to the agent at the next one.
        self.seen: dict[str, dict] = dict(d.get("seen") or {})
        # The images and videos made for this build: {asset id: {url, ...}}.
        self.assets: dict[str, dict] = dict(d.get("assets") or {})
        # What the person chose for this build: connectors on/off, spending limit.
        self.settings: dict = dict(d.get("settings") or {})
        for a in AGENTS:
            self.status.setdefault(a, "waiting")

    def owners(self) -> dict[str, str]:
        out = {p: "architect" for p in CONTRACT_FILES.values()}
        for f in (self.contract.get("file_tree") or {}).get("files") or []:
            if isinstance(f, dict) and f.get("path"):
                out[f["path"]] = f.get("owner")
        return out

    def to_dict(self) -> dict:
        return {"request": self.request, "files": self.files, "authors": self.authors,
                "contract": self.contract, "contract_version": self.contract_version,
                "status": self.status, "log": self.log[-200:], "usage": self.usage,
                "human_edits": self.human_edits, "issues": self.issues, "state": self.state,
                "seen": self.seen, "assets": self.assets, "settings": self.settings}


# ---------------------------------------------------------------- what an agent sees
class AgentContext:
    """An agent's only way into the project. Reads are open - an agent
    may need to see the other side's code - writes are checked against
    the contract's file tree, and every model call is metered."""

    def __init__(self, orch: "Orchestrator", agent: str):
        self.orch = orch
        self.agent = agent
        self.cancelled = False
        seen = orch.project.seen.get(agent) or {}
        self._seen_version = seen.get("version", orch.project.contract_version)
        self._seen_edits = dict(seen.get("edits") or {})

    def _alive(self):
        if self.cancelled:
            raise Cancelled("%s attempt abandoned" % self.agent)

    @property
    def request(self) -> str:
        return self.orch.project.request

    @property
    def contract(self) -> dict:
        with self.orch.lock:
            return copy.deepcopy(self.orch.project.contract)

    def my_files(self) -> list[dict]:
        """The file-tree entries this agent owns, in the contract's order."""
        return [f for f in (self.contract.get("file_tree") or {}).get("files") or []
                if isinstance(f, dict) and f.get("owner") == self.agent]

    def read(self, path: str) -> str | None:
        with self.orch.lock:
            return self.orch.project.files.get(path)

    def files(self) -> dict[str, str]:
        with self.orch.lock:
            return dict(self.orch.project.files)

    def write(self, path: str, body: str) -> None:
        self._alive()
        self.orch.write(self.agent, path, body)

    def progress(self, text: str) -> None:
        self._alive()
        self.orch.emit({"type": "progress", "agent": self.agent, "text": text[:200]})

    def llm(self, messages: list[dict], max_tokens: int = 6000, effort: str = "low",
            label: str = "") -> tuple[str, str | None]:
        self._alive()
        text, finish = self.orch.call_model(self.agent, messages, max_tokens, effort, label)
        self._alive()
        return text, finish

    def ask_contract_change(self, reason: str, change: dict) -> tuple[bool, str]:
        """Ask the architect to change the contract. -> (approved, note).
        `change` is a partial contract ({"api": {...}} etc.) the architect
        merges if it agrees."""
        self._alive()
        return self.orch.contract_change_request(self.agent, reason, change)

    def notes(self) -> list[str]:
        """What changed under this agent since it last asked: a new
        contract version, files the person edited by hand."""
        out = []
        p = self.orch.project
        with self.orch.lock:
            if p.contract_version != self._seen_version:
                out.append("The contract changed (now version %d). Re-read it; your files must "
                           "follow the new version." % p.contract_version)
                self._seen_version = p.contract_version
            for path, when in p.human_edits.items():
                if self._seen_edits.get(path) != when:
                    out.append("%s was edited by hand. Keep those edits: change only what "
                               "you must, around them." % path)
            self._seen_edits = dict(p.human_edits)
            p.seen[self.agent] = {"version": self._seen_version, "edits": dict(self._seen_edits)}
        return out

    def human_edited(self) -> list[str]:
        with self.orch.lock:
            return sorted(self.orch.project.human_edits)


# ---------------------------------------------------------------- the orchestrator
class Orchestrator:
    """Runs a build. `agents` = {"architect": ..., "backend": ...,
    "frontend": ...}; `llm_for(agent)` -> callable(messages, max_tokens,
    effort, label) -> (text, finish, usage {"in", "out", "model"});
    `emit(event)` receives every event; `save(project_dict)` persists."""

    def __init__(self, project: Project, agents: dict, llm_for: Callable,
                 emit: Callable[[dict], None], save: Callable[[dict], None] | None = None,
                 timeout: float = AGENT_TIMEOUT, extra_checks: Callable | None = None,
                 assets: Callable | None = None):
        self.project = project
        self.agents = agents
        self.llm_for = llm_for
        self._emit = emit
        self._save = save or (lambda d: None)
        self.timeout = timeout
        self.extra_checks = extra_checks        # (files, contract) -> [{"path", "issue"}]
        self.assets = assets                    # (spec assets, emit) -> {id: {"url", ...}}
        self.lock = threading.RLock()
        self.contract_lock = threading.Lock()   # one change request at a time

    # ---- plumbing -------------------------------------------------------
    def emit(self, event: dict) -> None:
        event = dict(event, t=round(time.time(), 3))
        try:
            self._emit(event)
        except Exception:                       # noqa: BLE001 - progress must never stop a build
            pass

    def save(self) -> None:
        with self.lock:
            snapshot = copy.deepcopy(self.project.to_dict())
        try:
            self._save(snapshot)
        except Exception:                       # noqa: BLE001
            pass

    def set_status(self, agent: str, status: str, detail: str = "") -> None:
        with self.lock:
            self.project.status[agent] = status
        self.emit({"type": "agent", "agent": agent, "status": status, "detail": detail[:300]})
        self.save()

    def note(self, sender: str, to: str, text: str, kind: str = "message") -> None:
        entry = {"from": sender, "to": to, "kind": kind, "text": text[:2000], "t": round(time.time(), 3)}
        with self.lock:
            self.project.log.append(entry)
        self.emit(dict(entry, type="message"))

    def write(self, agent: str, path: str, body: str) -> None:
        if not _safe_path(path):
            raise OwnershipError("%s is not a safe path." % path)
        with self.lock:
            owner = self.project.owners().get(path)
            if owner != agent or owner_for_path(path) != agent:
                raise OwnershipError("%s belongs to %s, not %s. Ask for a contract change if you "
                                     "need it." % (path, owner or "nobody (not in the file tree)", agent))
            self.project.files[path] = (body or "")[:MAX_FILE_CHARS]
            self.project.authors[path] = agent
        self.emit({"type": "file", "agent": agent, "path": path, "size": len(body or "")})
        self.save()

    def call_model(self, agent, messages, max_tokens, effort, label):
        text, finish, usage = self.llm_for(agent)(messages, max_tokens, effort, label or agent)
        with self.lock:
            u = self.project.usage.setdefault(agent, {"calls": 0, "in": 0, "out": 0, "models": []})
            u["calls"] += 1
            u["in"] += int(usage.get("in") or 0)
            u["out"] += int(usage.get("out") or 0)
            if usage.get("model") and usage["model"] not in u["models"]:
                u["models"].append(usage["model"])
            snapshot = dict(u)
        self.emit({"type": "usage", "agent": agent, **{k: snapshot[k] for k in ("calls", "in", "out")},
                   "model": usage.get("model")})
        return text or "", finish

    def _set_contract(self, contract: dict, note: str) -> None:
        with self.lock:
            self.project.contract = contract
            self.project.contract_version += 1
            version = self.project.contract_version
            self.project.files.update(contract_files(contract))
            for path in CONTRACT_FILES.values():
                self.project.authors[path] = "architect"
        self.emit({"type": "contract", "version": version, "note": note[:300],
                   "files": [f.get("path") for f in contract["file_tree"]["files"]]})
        self.save()

    # ---- contract change requests ------------------------------------------
    def contract_change_request(self, agent: str, reason: str, change: dict) -> tuple[bool, str]:
        self.note(agent, "architect", "%s\n%s" % (reason, json.dumps(change)[:1500]), "change_request")
        with self.contract_lock:
            current = copy.deepcopy(self.project.contract)
            try:
                approved, new_contract, why = self.agents["architect"].review_change(
                    AgentContext(self, "architect"), current, agent, reason, change)
            except Exception as e:              # noqa: BLE001
                approved, new_contract, why = False, None, "The architect could not review it: %s" % e
            if approved:
                problems = validate_contract(new_contract)
                if problems:
                    approved, why = False, "The changed contract would be invalid: " + "; ".join(problems[:3])
            if approved:
                self._set_contract(new_contract, "%s asked: %s" % (agent, reason))
            self.note("architect", agent, ("Approved: " if approved else "Rejected: ") + why,
                      "change_decision")
        return approved, why

    # ---- running one agent, with its retry --------------------------------
    def _attempt(self, agent: str, job: Callable[[AgentContext], Any]) -> tuple[bool, Any]:
        """Run `job` for `agent`, retrying once. -> (ok, result or error).
        A timed-out attempt is abandoned (its context cancelled, so its
        next step raises) - Python cannot kill the thread itself."""
        last = None
        for attempt in (1, 2):
            ctx = AgentContext(self, agent)
            pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="agent-" + agent)
            fut = pool.submit(job, ctx)
            try:
                return True, fut.result(timeout=self.timeout)
            except FuturesTimeout:
                ctx.cancelled = True
                last = "timed out after %ds" % self.timeout
            except Cancelled as e:
                last = str(e)
            except Exception as e:              # noqa: BLE001
                last = "%s: %s" % (type(e).__name__, e)
            finally:
                pool.shutdown(wait=False)
            if attempt == 1:
                self.set_status(agent, "working", "Retrying after an error (%s)" % last[:160])
        return False, last

    # ---- the run -------------------------------------------------------------
    def run(self, resume: bool = False) -> Project:
        """The whole build. With `resume`, a build that stopped picks up
        where it was: a valid contract is kept, finished files are kept,
        and only what is missing or cut off is written again."""
        p = self.project
        p.state = "running"
        self.emit({"type": "run", "state": "running", "resume": resume})
        self.save()

        # 1. Planner: spec and contract. Nothing else starts without it.
        if resume and p.contract and not validate_contract(p.contract):
            self.set_status("architect", "done", "Plan kept from before (version %d)" % p.contract_version)
        else:
            self.set_status("architect", "working", "Researching and writing the plan")

            def design(ctx):
                contract = self.agents["architect"].design(ctx)
                problems = validate_contract(contract)
                if problems:
                    ctx.progress("Fixing the plan (%d problem%s)" % (len(problems), "" if len(problems) == 1 else "s"))
                    contract = self.agents["architect"].fix_contract(ctx, contract, problems)
                    problems = validate_contract(contract)
                    if problems:
                        raise ValueError("invalid contract: " + "; ".join(problems[:4]))
                return contract

            ok, result = self._attempt("architect", design)
            if not ok:
                self.set_status("architect", "error", result)
                for a in BUILDERS + ("reviewer",):
                    self.set_status(a, "error", "Not started - there is no plan to build from.")
                return self._finish("failed", "The planner could not produce a plan: %s" % result)
            self._set_contract(result, "First version")
            self.set_status("architect", "done", "Plan ready: %d sections, %d assets, %d endpoints" % (
                len(result["spec"].get("sections") or []), len(result["spec"].get("assets") or []),
                len(result["api"].get("endpoints") or [])))

        # 2. Builder (and the backend, when the site needs one) side by
        #    side, with the assets being made at the same time.
        owners = p.owners()
        needed = [a for a in BUILDERS if any(o == a for o in owners.values())]
        for a in BUILDERS:
            if a not in needed:
                self.set_status(a, "skipped", "Not needed - this site has no server side.")
        assets_thread = None
        if self.assets and (p.contract.get("spec") or {}).get("assets") and not p.assets:
            assets_thread = threading.Thread(target=self._make_assets, name="assets")
            assets_thread.start()
        self._builders({a: (lambda ctx, a=a: self.agents[a].build(ctx, resume=resume)) for a in needed},
                       working="Writing its files", done="Wrote its files")
        if assets_thread:
            assets_thread.join()
        self._resolve_assets()

        # 3. Reviewer: the checks, then small edits, up to three rounds.
        self._review()
        return self._finish("done" if not p.issues else "done_with_issues",
                            "Built." if not p.issues else
                            "Built, with %d issue%s left after %d review rounds." % (
                                len(p.issues), "" if len(p.issues) == 1 else "s", MAX_FIX_ROUNDS))

    def _builders(self, jobs: dict[str, Callable], working: str, done: str) -> dict[str, bool]:
        """Run builder jobs side by side. -> {agent: ok}."""
        results: dict[str, bool] = {}
        for a in jobs:
            self.set_status(a, "working", working)

        def one(agent):
            ok, res = self._attempt(agent, jobs[agent])
            self.set_status(agent, "done" if ok else "error", done if ok else str(res))
            results[agent] = ok

        threads = [threading.Thread(target=one, args=(a,), name="builder-" + a) for a in jobs]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return results

    # ---- assets ------------------------------------------------------------------
    def _make_assets(self) -> None:
        """The spec's images and videos, through the connectors (app.py
        hands them in as self.assets). A failure is a placeholder, never
        a failed build."""
        spec_assets = [a for a in (self.project.contract.get("spec") or {}).get("assets") or []
                       if isinstance(a, dict) and a.get("id")]
        try:
            made = self.assets(spec_assets, self.emit) or {}
        except Exception as e:                  # noqa: BLE001
            self.note("connectors", "orchestrator", "Assets could not be made (%s); using placeholders." % e)
            made = {}
        with self.lock:
            self.project.assets = {k: v for k, v in made.items() if isinstance(v, dict)}
        self.save()

    def _resolve_assets(self) -> None:
        """asset:<id> in the builder's page -> the real file's URL, or a
        clean placeholder drawn in the page's own colours."""
        with self.lock:
            spec = self.project.contract.get("spec") or {}
            made = dict(self.project.assets)
            pages = {n: b for n, b in self.project.files.items()
                     if n.endswith(".html") and owner_for_path(n) == "frontend"}
        for name, html in pages.items():
            out = resolve_assets(html, spec, made)
            if out != html:
                with self.lock:
                    self.project.files[name] = out
                self.emit({"type": "file", "agent": "frontend", "path": name, "size": len(out), "assets": True})
        self.save()

    # ---- review --------------------------------------------------------------------
    def mismatches(self) -> list[dict]:
        """What the automatic checks find - no model involved: the
        contract against the code (static_check), the page against the
        HTML rules (validators/site_check.py, through extra_checks), and
        anything else app.py adds."""
        with self.lock:
            files = dict(self.project.files)
            contract = copy.deepcopy(self.project.contract)
        issues = static_check(files, contract)
        if self.extra_checks:
            try:
                issues += self.extra_checks(files, contract) or []
            except Exception:                   # noqa: BLE001
                pass
        seen, out = set(), []
        owners = self.project.owners()
        for it in issues:
            path = it.get("path")
            if not path or (path, it.get("issue")) in seen:
                continue
            seen.add((path, it.get("issue")))
            out.append({"path": path, "owner": owners.get(path) or owner_for_path(path),
                        "issue": str(it.get("issue") or "")[:600], "code": it.get("code", ""),
                        "where": str(it.get("where") or "")[:160], "fix": it.get("fix", "edit")})
        return out

    def apply_edits(self, edits: list[dict]) -> tuple[int, list[dict]]:
        """The reviewer's find/replace edits. Each `find` must be in its
        file exactly once - anything else is rejected (and shown to the
        reviewer next round), never guessed at. -> (applied, rejected)"""
        applied, rejected = 0, []
        owners = self.project.owners()
        for e in (edits or [])[:30]:
            if not isinstance(e, dict):
                continue
            path = str(e.get("file") or "index.html")
            find, replace = str(e.get("find") or ""), str(e.get("replace") or "")
            with self.lock:
                body = self.project.files.get(path)
            why = None
            if body is None:
                why = "there is no file %s" % path
            elif path.startswith("contract/"):
                why = "the contract is the planner's"
            elif not find:
                why = "empty find"
            elif body.count(find) != 1:
                why = "the find text appears %d times in %s, not once" % (body.count(find), path)
            if why:
                rejected.append({"file": path, "find": find[:200], "why": why})
                continue
            owner = owners.get(path) or owner_for_path(path)
            self.write(owner, path, body.replace(find, replace, 1))
            applied += 1
        return applied, rejected

    def _review(self, rounds: int = MAX_FIX_ROUNDS) -> None:
        p = self.project
        rejected: list[dict] = []
        for rnd in range(1, rounds + 1):
            issues = self.mismatches()
            # A file never written, or cut off part-way, is its owner's to
            # write again - no find/replace can supply a missing page.
            rewrites: dict[str, list[dict]] = {}
            for it in issues:
                if it["fix"] == "rewrite" and it["owner"] in BUILDERS and p.status.get(it["owner"]) != "error":
                    rewrites.setdefault(it["owner"], []).append(it)
            if rewrites:
                for owner, its in rewrites.items():
                    self.note("reviewer", owner, "Write these again:\n" + "\n".join(
                        "- %s: %s" % (i["path"], i["issue"]) for i in its), "fix_request")
                self._builders({a: (lambda ctx, a=a, its=its: self.agents[a].fix(ctx, its))
                                for a, its in rewrites.items()},
                               working="Rewriting what was missing", done="Rewrote it")
                self._resolve_assets()
                issues = self.mismatches()
            self.set_status("reviewer", "working", "Round %d: %d problem%s from the checks" % (
                rnd, len(issues), "" if len(issues) == 1 else "s"))
            ok, result = self._attempt("reviewer",
                                       lambda ctx, issues=issues, rejected=rejected:
                                       self.agents["reviewer"].review(ctx, issues, rejected))
            if not ok:
                self.set_status("reviewer", "error", str(result))
                break
            result = result or {}
            edits = result.get("edits") or []
            applied, rejected = self.apply_edits(edits)
            if applied or rejected:
                self.note("reviewer", "frontend", "Applied %d edit%s%s" % (
                    applied, "" if applied == 1 else "s",
                    "; rejected %d (find text not in the file exactly once)" % len(rejected)
                    if rejected else ""), "edits")
            left = self.mismatches()
            with self.lock:
                p.issues = left
            self.emit({"type": "review", "round": rnd, "issues": left, "applied": applied,
                       "rejected": len(rejected)})
            self.set_status("reviewer", "done", "Round %d: %d edit%s, %s" % (
                rnd, applied, "" if applied == 1 else "s",
                "nothing left to fix" if not left else "%d left" % len(left)))
            if not left and (result.get("done") or not edits):
                break
        with self.lock:
            p.issues = self.mismatches()
        self.emit({"type": "review", "round": rounds + 1, "issues": p.issues, "final": True})

    def revise(self, agent: str, path: str, instruction: str) -> Project:
        """One file, revised by the agent that owns it, then one review round."""
        p = self.project
        p.state = "running"
        self.emit({"type": "run", "state": "running", "revise": path})
        self.note("person", agent, "Revise %s: %s" % (path, instruction), "revise_request")
        self._builders({agent: lambda ctx: self.agents[agent].revise(ctx, path, instruction)},
                       working="Revising " + path, done="Revised " + path)
        self._resolve_assets()
        self._review(rounds=1)
        return self._finish("done" if not p.issues else "done_with_issues", "Revised %s." % path)

    def _finish(self, state: str, summary: str) -> Project:
        with self.lock:
            self.project.state = state
        self.emit({"type": "run", "state": state, "summary": summary,
                   "usage": self.project.usage, "issues": self.project.issues})
        self.save()
        return self.project


# ---------------------------------------------------------------- the static check
_FETCH = re.compile(r"""fetch\(\s*([`'"])([^`'"]+)\1""")
_METHOD = re.compile(r"""method\s*:\s*['"]([A-Za-z]+)['"]""")
_ROUTE = re.compile(r"""@\w+\.(route|get|post|put|patch|delete)\(\s*[rbu]?["']([^"']+)["']([^)]*)\)""")


def backend_routes(files: dict[str, str]) -> list[tuple[str, str, str]]:
    """[(METHOD, flask path, file)] from every backend Python file."""
    out = []
    for name, src in files.items():
        if not (name.startswith("backend/") and name.endswith(".py")):
            continue
        for kind, path, rest in _ROUTE.findall(src or ""):
            if kind == "route":
                methods = re.findall(r"['\"]([A-Za-z]+)['\"]", rest.split("methods", 1)[1]) \
                    if "methods" in rest else ["GET"]
            else:
                methods = [kind]
            # A blueprint prefix is not followed; contract paths are full.
            out += [(m.upper(), path, name) for m in methods]
    return out


def frontend_calls(files: dict[str, str]) -> list[tuple[str, str, str]]:
    """[(METHOD, path, file)] for every literal fetch() to /api/."""
    out = []
    for name, src in files.items():
        if not (name.endswith((".js", ".html")) and not name.startswith(("backend/", "contract/"))):
            continue
        src = src or ""
        for found in _FETCH.finditer(src):
            url = found.group(2)
            path = re.sub(r"\$\{[^}]*\}", "{x}", url.split("?")[0])
            path = re.sub(r"^https?://[^/]+", "", path)
            if not path.lstrip("./").startswith("api/"):
                continue
            # The options object can hold anything - JSON.stringify({...}),
            # getElementById(...) - so no pattern can find its end. Look
            # for `method:` in what follows, up to the next fetch.
            rest = src[found.end():found.end() + 600]
            nxt = rest.find("fetch(")
            m = _METHOD.search(rest[:nxt] if nxt != -1 else rest)
            out.append(((m.group(1) if m else "GET").upper(), "/" + path.lstrip("./"), name))
    return out


def static_check(files: dict[str, str], contract: dict) -> list[dict]:
    """Every endpoint the contract names is served by the backend with the
    same method, and every API call the frontend makes is in the
    contract. -> [{"path": file to fix, "issue": sentence}]"""
    issues = []
    endpoints = [(str(e.get("method", "")).upper(), str(e.get("path", "")))
                 for e in (contract.get("api") or {}).get("endpoints") or [] if isinstance(e, dict)]
    routes = backend_routes(files)
    owned = [f.get("path") for f in (contract.get("file_tree") or {}).get("files") or []
             if isinstance(f, dict)]
    backend_main = next((p for p in owned if p.startswith("backend/") and p.endswith("app.py")),
                        next((p for p in owned if p.startswith("backend/")), "backend/app.py"))

    def served(method, path):
        rx = endpoint_matcher(path)
        sample = re.sub(r"\{[^}]*\}|<[^>]*>", "x", path)
        for m, r, _f in routes:
            if m == method and (rx.match(re.sub(r"<[^>]*>", "x", r)) or endpoint_matcher(r).match(sample)):
                return True
        return False

    for method, path in endpoints:
        if not served(method, path):
            issues.append({"path": backend_main,
                           "issue": "contract/api.json has %s %s but no backend route answers it. "
                                    "Add it exactly as the contract describes." % (method, path)})
    for method, path, name in frontend_calls(files):
        sample = re.sub(r"\{[^}]*\}", "x", path)
        if not any(m == method and endpoint_matcher(p).match(sample) for m, p in endpoints):
            known = ", ".join("%s %s" % e for e in endpoints) or "none"
            issues.append({"path": name,
                           "issue": "%s calls %s %s, which is not in contract/api.json (it has: %s). "
                                    "Call the contract's endpoint instead." % (name, method, path, known)})
    for path in owned:
        if path and path not in files:
            issues.append({"path": path, "issue": "%s is in the file tree but was never written." % path,
                           "code": "never_written", "fix": "rewrite"})
    # Serving the site's files, as live runs got it wrong: normpath() turns
    # css/styles.css into css\styles.css on Windows, which Flask refuses
    # (every stylesheet and script 404ed); and a catch-all route that does
    # not fence off backend/ and contract/ serves the server's own source.
    for name, src in files.items():
        if not (name.startswith("backend/") and name.endswith(".py")) or "<path:" not in (src or ""):
            continue
        if re.search(r"normpath\(", src) and "send_from_directory" in src:
            issues.append({"path": name, "issue": "%s passes paths through os.path.normpath before "
                                                  "send_from_directory - on Windows that makes css/styles.css "
                                                  "into css\\styles.css and every asset 404s. Pass the path "
                                                  "straight to send_from_directory (it already refuses ../)." % name})
        if not ('"backend"' in src or "'backend'" in src) or not ('"contract"' in src or "'contract'" in src):
            issues.append({"path": name, "issue": "%s serves any path under the project root but does not refuse "
                                                  "backend/ and contract/ - GET /backend/app.py would return the "
                                                  "server's source. Return 404 for those folders." % name})
    # The project runs as `python backend/app.py`, where a relative import
    # has no package to be relative to - a live run's backend never started.
    for name, src in files.items():
        if name.startswith("backend/") and name.endswith(".py") and re.search(
                r"^\s*from\s+\.\w*\s+import\b", src or "", re.M):
            issues.append({"path": name, "issue": "%s uses a relative import (from .x import ...), which fails "
                                                  "when the app is run as `python backend/app.py`. Import sibling "
                                                  "modules directly: `from storage import ...`." % name})
    # A page that loads a stylesheet or script the project does not have,
    # or that stops part-way (a reply cut off, or something not HTML
    # joined into it - both seen in live runs).
    for name, src in files.items():
        if not name.endswith(".html") or name.startswith(("backend/", "contract/")):
            continue
        tail = (src or "").rstrip()[-400:].lower()
        if "</html>" not in tail or "contract_change_request" in (src or ""):
            issues.append({"path": name, "issue": "%s is incomplete - it does not end with </body></html> "
                                                  "(it was cut off part-way). Write the whole page again, "
                                                  "complete." % name, "code": "incomplete_page", "fix": "rewrite"})
        base = name.rsplit("/", 1)[0] + "/" if "/" in name else ""
        for ref in re.findall(r"""<(?:link|script)\b[^>]*?(?:href|src)\s*=\s*["']([^"'#?]+)""", src or ""):
            if re.match(r"^(?:[a-z]+:|//)", ref, re.I):
                continue
            target = ref.lstrip("/") if ref.startswith("/") else base + ref.lstrip("./")
            if target not in files and target not in owned:
                issues.append({"path": name, "issue": "%s loads %s, which is not in the project. "
                                                      "Load one of the project's own files." % (name, ref)})
    return issues


# ---------------------------------------------------------------- assets in the page
_ASSET_REF = re.compile(r"asset:([a-z0-9][a-z0-9-]{0,40})")


def placeholder_image(label: str, palette: dict | None = None) -> str:
    """A clean stand-in for an image that could not be made: a soft
    gradient in the page's own colours with the alt text on it, as an
    inline SVG - no request, no broken icon."""
    pal = palette or {}
    a = pal.get("accent") if re.fullmatch(r"#[0-9a-fA-F]{6}", str(pal.get("accent") or "")) else "#6366f1"
    b = pal.get("surface") if re.fullmatch(r"#[0-9a-fA-F]{6}", str(pal.get("surface") or "")) else "#e5e7eb"
    ink = pal.get("muted") if re.fullmatch(r"#[0-9a-fA-F]{6}", str(pal.get("muted") or "")) else "#6b7280"
    text = re.sub(r"[<>&\"']", "", (label or "Image")[:60])
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 800" preserveAspectRatio="xMidYMid slice">'
           '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="%s" stop-opacity=".22"/>'
           '<stop offset="1" stop-color="%s"/></linearGradient></defs><rect width="1200" height="800" fill="url(#g)"/>'
           '<text x="600" y="410" text-anchor="middle" font-family="system-ui,sans-serif" font-size="34" fill="%s">%s</text>'
           '</svg>') % (a, b, ink, text)
    from urllib.parse import quote
    return "data:image/svg+xml," + quote(svg, safe=" =:/,;()'")


def resolve_assets(html: str, spec: dict, made: dict) -> str:
    """Put the made assets into the page: every asset:<id> becomes the
    file's URL. One that was not made becomes a placeholder image; a
    <video> that has no file becomes an <img> placeholder (a video tag
    cannot show a picture source)."""
    if "asset:" not in (html or ""):
        return html
    meta = {a.get("id"): a for a in (spec or {}).get("assets") or [] if isinstance(a, dict)}
    palette = (spec or {}).get("palette") or {}

    def url_for(aid):
        got = made.get(aid) or {}
        return got.get("url") if isinstance(got, dict) and got.get("url") else None

    def drop_video(m):
        tag = m.group(0)
        ref = _ASSET_REF.search(tag)
        if not ref or url_for(ref.group(1)):
            return tag
        alt = (meta.get(ref.group(1)) or {}).get("alt") or ""
        cls = re.search(r'class="([^"]*)"', tag)
        return '<img src="%s" alt="%s"%s>' % (placeholder_image(alt, palette), alt.replace('"', ""),
                                              ' class="%s"' % cls.group(1) if cls else "")

    html = re.sub(r"<video\b[^>]*>.*?</video>", drop_video, html, flags=re.S | re.I)

    def swap(m):
        aid = m.group(1)
        return url_for(aid) or placeholder_image((meta.get(aid) or {}).get("alt") or aid, palette)

    return _ASSET_REF.sub(swap, html)
