# -*- coding: utf-8 -*-
"""Finds every connector, and runs them safely.

Adding a connector is adding ONE file to plugins/ that defines CONNECTOR
(or CONNECTORS) - nothing to register anywhere. Remote MCP servers need no
file at all: list them in connectors.json at the project root (see
plugins/mcp.py and CONNECTORS.md).

run() is how everything calls a connector: a time limit, no exception
ever escapes, and a paid call is refused unless it was approved and fits
the build's spending limit - so a connector that fails or hangs gives the
build a placeholder, not a crash.
"""
from __future__ import annotations

import importlib
import logging
import os
import pkgutil
import threading
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout

from plugins.base import Connector

log = logging.getLogger("plugins")
_SKIP = {"base", "registry", "mcp"}
_lock = threading.Lock()
_cache: dict[str, Connector] | None = None
CONFIG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "connectors.json")


def discover(refresh: bool = False) -> dict[str, Connector]:
    """{name: connector} - every plugins/*.py with CONNECTOR(S), plus the
    MCP servers in connectors.json. Cached; refresh=True re-reads."""
    global _cache
    with _lock:
        if _cache is not None and not refresh:
            return dict(_cache)
        found: dict[str, Connector] = {}
        pkg_dir = os.path.dirname(os.path.abspath(__file__))
        for info in pkgutil.iter_modules([pkg_dir]):
            if info.name in _SKIP or info.name.startswith("_"):
                continue
            try:
                mod = importlib.import_module("plugins." + info.name)
            except Exception as e:              # noqa: BLE001 - one broken file must not hide the rest
                log.warning("connector %s did not load: %s", info.name, e)
                continue
            items = list(getattr(mod, "CONNECTORS", []) or [])
            if getattr(mod, "CONNECTOR", None) is not None:
                items.append(mod.CONNECTOR)
            for c in items:
                if isinstance(c, Connector) and c.name:
                    found[c.name] = c
        try:
            from plugins import mcp
            for c in mcp.from_config(CONFIG):
                found.setdefault(c.name, c)
        except Exception as e:                  # noqa: BLE001
            log.warning("connectors.json could not be read: %s", e)
        _cache = found
        return dict(found)


def get(name: str) -> Connector | None:
    return discover().get(name)


def listing() -> list[dict]:
    """What the Connectors panel shows - no keys, no secrets."""
    return [c.describe() for c in sorted(discover().values(), key=lambda c: (c.paid, c.name))]


def for_kind(kind: str, enabled: set[str] | None = None) -> list[tuple[Connector, str]]:
    """Usable (connector, tool) pairs that make `kind`, free ones first."""
    out = []
    for c in discover().values():
        if enabled is not None and c.name not in enabled:
            continue
        if not c.available()[0]:
            continue
        for t in c.tools():
            if t.kind == kind:
                out.append((c, t.name))
    return sorted(out, key=lambda ct: (ct[0].paid, ct[0].name))


def run(name: str, tool: str, args: dict, timeout: float = 240, approved: bool = False) -> dict:
    """Call one tool. Never raises; a time limit always applies."""
    c = get(name)
    if c is None:
        return {"ok": False, "error": "no connector called %s" % name}
    if c.needs_approval and not approved:
        return {"ok": False, "error": "%s needs the person's approval first" % name}
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="connector-" + name)
    fut = pool.submit(c.execute, tool, args, timeout)
    try:
        out = fut.result(timeout=timeout + 15)
    except FuturesTimeout:
        out = {"ok": False, "error": "%s took longer than %ds" % (name, timeout)}
    except Exception as e:                      # noqa: BLE001
        out = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    finally:
        pool.shutdown(wait=False)
    if not isinstance(out, dict):
        out = {"ok": False, "error": "%s answered nothing usable" % name}
    out.setdefault("cost_usd", 0.0)
    out["connector"], out["tool"] = name, tool
    return out
