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

AGENTS = ("architect", "backend", "frontend")
BUILDERS = ("backend", "frontend")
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
                "seen": self.seen}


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
                 timeout: float = AGENT_TIMEOUT, extra_checks: Callable | None = None):
        self.project = project
        self.agents = agents
        self.llm_for = llm_for
        self._emit = emit
        self._save = save or (lambda d: None)
        self.timeout = timeout
        self.extra_checks = extra_checks        # (files, contract) -> [{"path", "issue"}]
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
    def run(self) -> Project:
        p = self.project
        p.state = "running"
        self.emit({"type": "run", "state": "running"})
        self.save()

        # 1. Architect: spec and contract. Nothing else starts without it.
        self.set_status("architect", "working", "Researching and writing the contract")

        def design(ctx):
            contract = self.agents["architect"].design(ctx)
            problems = validate_contract(contract)
            if problems:
                ctx.progress("Fixing the contract (%d problem%s)" % (len(problems), "" if len(problems) == 1 else "s"))
                contract = self.agents["architect"].fix_contract(ctx, contract, problems)
                problems = validate_contract(contract)
                if problems:
                    raise ValueError("invalid contract: " + "; ".join(problems[:4]))
            return contract

        ok, result = self._attempt("architect", design)
        if not ok:
            self.set_status("architect", "error", result)
            for a in BUILDERS:
                self.set_status(a, "error", "Not started - there is no contract to build from.")
            return self._finish("failed", "The architect could not produce a contract: %s" % result)
        self._set_contract(result, "First version")
        self.set_status("architect", "done", "Contract ready: %d endpoints, %d files" % (
            len(result["api"].get("endpoints") or []), len(result["file_tree"]["files"])))

        # 2. Backend and frontend, side by side.
        self._builders({a: (lambda ctx, a=a: self.agents[a].build(ctx)) for a in BUILDERS},
                       working="Writing its files", done="Wrote its files")

        # 3. Integration: review, send each mismatch to its owner, repeat.
        self._integrate()
        return self._finish("done" if not p.issues else "done_with_issues",
                            "Built." if not p.issues else
                            "Built, with %d issue%s left after %d fix rounds." % (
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

    def mismatches(self) -> list[dict]:
        """Static first - it costs nothing and never misses a missing
        route - then the architect's review, which can see what a regex
        cannot (a field named differently on each side)."""
        with self.lock:
            files = dict(self.project.files)
            contract = copy.deepcopy(self.project.contract)
        issues = static_check(files, contract)
        if self.extra_checks:
            try:
                issues += self.extra_checks(files, contract) or []
            except Exception:                   # noqa: BLE001
                pass
        try:
            reviewed = self.agents["architect"].review(AgentContext(self, "architect"), issues) or []
        except Exception as e:                  # noqa: BLE001
            self.note("architect", "orchestrator", "Review failed (%s); using the static check only." % e)
            reviewed = []
        seen, out = set(), []
        owners = self.project.owners()
        for it in issues + reviewed:
            path = it.get("path")
            if not path or (path, it.get("issue")) in seen:
                continue
            seen.add((path, it.get("issue")))
            out.append({"path": path, "owner": owners.get(path) or owner_for_path(path),
                        "issue": str(it.get("issue") or "")[:600]})
        return out

    def _integrate(self) -> None:
        p = self.project
        for rnd in range(1, MAX_FIX_ROUNDS + 1):
            self.set_status("architect", "working", "Integration review, round %d" % rnd)
            issues = self.mismatches()
            with self.lock:
                p.issues = issues
            self.emit({"type": "review", "round": rnd, "issues": issues})
            self.set_status("architect", "done", "Round %d: %s" % (
                rnd, "no mismatches" if not issues else "%d mismatch%s" % (
                    len(issues), "" if len(issues) == 1 else "es")))
            if not issues:
                return
            by_owner: dict[str, list[dict]] = {}
            for it in issues:
                if it["owner"] in BUILDERS and p.status.get(it["owner"]) != "error":
                    by_owner.setdefault(it["owner"], []).append(it)
            if not by_owner:
                return                          # nobody left who can fix them
            for owner, its in by_owner.items():
                self.note("architect", owner, "Fix these:\n" + "\n".join(
                    "- %s: %s" % (i["path"], i["issue"]) for i in its), "fix_request")
            self._builders({a: (lambda ctx, a=a, its=its: self.agents[a].fix(ctx, its))
                            for a, its in by_owner.items()},
                           working="Fixing %d mismatch%s" % (len(issues), "" if len(issues) == 1 else "es"),
                           done="Fixed what it was sent")
        with self.lock:
            p.issues = self.mismatches()
        self.emit({"type": "review", "round": MAX_FIX_ROUNDS + 1, "issues": p.issues, "final": True})

    def revise(self, agent: str, path: str, instruction: str) -> Project:
        """One file, revised by the agent that owns it, then re-checked."""
        p = self.project
        p.state = "running"
        self.emit({"type": "run", "state": "running", "revise": path})
        self.note("person", agent, "Revise %s: %s" % (path, instruction), "revise_request")
        self._builders({agent: lambda ctx: self.agents[agent].revise(ctx, path, instruction)},
                       working="Revising " + path, done="Revised " + path)
        with self.lock:
            p.issues = self.mismatches()
        self.emit({"type": "review", "round": 1, "issues": p.issues, "final": True})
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
            issues.append({"path": path, "issue": "%s is in the file tree but was never written." % path})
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
                                                  "complete." % name})
        base = name.rsplit("/", 1)[0] + "/" if "/" in name else ""
        for ref in re.findall(r"""<(?:link|script)\b[^>]*?(?:href|src)\s*=\s*["']([^"'#?]+)""", src or ""):
            if re.match(r"^(?:[a-z]+:|//)", ref, re.I):
                continue
            target = ref.lstrip("/") if ref.startswith("/") else base + ref.lstrip("./")
            if target not in files and target not in owned:
                issues.append({"path": name, "issue": "%s loads %s, which is not in the project. "
                                                      "Load one of the project's own files." % (name, ref)})
    return issues
