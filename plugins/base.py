# -*- coding: utf-8 -*-
"""What a connector is. Every file in plugins/ that defines CONNECTOR (or
CONNECTORS, a list) is picked up by plugins/registry.py - see CONNECTORS.md.

A connector is an outside service the website agents can use: it has a
name, a description, tools (each with a JSON schema for its inputs), an
execute(tool, args) that never raises, a cost estimate, and whether it
needs the person's approval before it runs (anything that spends money).
API keys come only from the environment (or keystore.py) - never from
this code, and never sent to the browser.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Tool:
    name: str
    description: str
    input_schema: dict = field(default_factory=lambda: {"type": "object", "properties": {}})
    # What it makes, so the agents can pick a tool for an asset:
    # "image", "video", "3d", "search", or "other".
    kind: str = "other"

    def spec(self) -> dict:
        return {"name": self.name, "description": self.description,
                "input_schema": self.input_schema, "kind": self.kind}


class Connector:
    name: str = ""
    description: str = ""
    # Spends money per call: shown with a price, run only once approved,
    # and counted against the build's spending limit.
    paid: bool = False
    needs_approval: bool = False
    # On for a new build unless the person switches it off.
    default_on: bool = True

    def tools(self) -> list[Tool]:
        return []

    def available(self) -> tuple[bool, str]:
        """-> (usable now, why not). A key missing is "not available",
        with a sentence the owner can act on."""
        return True, ""

    def estimate(self, tool: str, args: dict) -> float:
        """What one call would cost, in US dollars. 0 for free."""
        return 0.0

    def execute(self, tool: str, args: dict, timeout: float = 180) -> dict:
        """-> {"ok": True, "url"|"text"|"results": ..., "cost_usd": n}
        or {"ok": False, "error": "..."}. Must not raise."""
        return {"ok": False, "error": "not implemented"}

    def describe(self) -> dict:
        ok, why = self.available()
        return {"name": self.name, "description": self.description, "paid": self.paid,
                "needs_approval": self.needs_approval, "default_on": self.default_on,
                "available": ok, "why": why, "tools": [t.spec() for t in self.tools()]}


class JobConnector(Connector):
    """A generator with the shape every media module here has:
    start(prompt, ...) -> (job_id, error), then result(job_id) ->
    (state, url, error) with state pending|done|failed."""
    module: Any = None
    tool: Tool | None = None
    poll_seconds: float = 4.0

    def tools(self) -> list[Tool]:
        return [self.tool] if self.tool else []

    def available(self) -> tuple[bool, str]:
        m = self.module
        if m is None or not m.configured():
            reason = getattr(m, "unavailable_reason", None)
            return False, reason() if callable(reason) else "Not set up on this server."
        return True, ""

    def start_args(self, args: dict) -> dict:
        return {}

    def execute(self, tool: str, args: dict, timeout: float = 240) -> dict:
        ok, why = self.available()
        if not ok:
            return {"ok": False, "error": why}
        prompt = str(args.get("prompt") or "").strip()
        if not prompt:
            return {"ok": False, "error": "no prompt"}
        try:
            job, err = self.module.start(prompt, **self.start_args(args))
        except Exception as e:                  # noqa: BLE001 - a connector never raises
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
        if not job:
            return {"ok": False, "error": err or "it would not start"}
        end = time.time() + timeout
        while time.time() < end:
            try:
                state, url, err = self.module.result(job)
            except Exception as e:              # noqa: BLE001
                state, url, err = "pending", None, str(e)
            if state == "done" and url:
                return {"ok": True, "url": url, "cost_usd": self.estimate(tool, args)}
            if state == "failed":
                return {"ok": False, "error": err or "the generation failed"}
            time.sleep(self.poll_seconds)
        return {"ok": False, "error": "timed out after %ds" % timeout}
