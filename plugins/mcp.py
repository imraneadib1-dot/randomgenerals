# -*- coding: utf-8 -*-
"""Any remote MCP server as a connector, from connectors.json - no code.

    {"mcp_servers": [
      {"name": "my-images", "url": "https://example.com/mcp",
       "token_env": "MY_IMAGES_TOKEN",           (optional: the env var holding its bearer token)
       "description": "...", "kinds": {"make_image": "image"},   (optional: which tool makes what)
       "paid": false, "needs_approval": false, "enabled": true,
       "usd_per_call": 0}
    ]}

The token is read from the environment at call time and never written
anywhere else. Tools are listed from the server itself (mcp_client.py
speaks the protocol); one that is down is "not available", not an error.
"""
from __future__ import annotations

import json
import os
import re

import mcp_client
from plugins.base import Connector, Tool

_URL_IN_TEXT = re.compile(r"https?://\S+\.(?:png|jpe?g|webp|gif|mp4|webm|glb)\b", re.I)


class MCPConnector(Connector):
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.name = str(cfg["name"])
        self.description = str(cfg.get("description") or "MCP server at %s" % cfg.get("url"))
        self.paid = bool(cfg.get("paid"))
        self.needs_approval = bool(cfg.get("needs_approval", self.paid))
        self.default_on = bool(cfg.get("default_on", not self.paid))
        self._tools: list[Tool] | None = None

    def _token(self):
        env = self.cfg.get("token_env")
        return (os.environ.get(env) or "").strip() if env else None

    def _session(self):
        return mcp_client.session_for("plugin:" + self.name, self.cfg["url"], self._token())

    def available(self):
        if self.cfg.get("token_env") and not self._token():
            return False, "Set %s on the server." % self.cfg["token_env"]
        try:
            return (True, "") if self.tools() else (False, "The server lists no tools.")
        except Exception as e:                  # noqa: BLE001
            return False, "Not reachable: %s" % e

    def tools(self):
        if self._tools is None:
            kinds = self.cfg.get("kinds") or {}
            listed = self._session().list_tools() or []
            self._tools = [Tool(t.get("name", ""), (t.get("description") or "")[:300],
                                t.get("inputSchema") or {"type": "object", "properties": {}},
                                kind=kinds.get(t.get("name"), "other")) for t in listed if t.get("name")]
        return self._tools

    def estimate(self, tool, args):
        return float(self.cfg.get("usd_per_call") or 0)

    def execute(self, tool, args, timeout=180):
        try:
            result = self._session().call_tool(tool, args)
        except Exception as e:                  # noqa: BLE001
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
        text = mcp_client.result_text(result)
        if result.get("isError"):
            return {"ok": False, "error": text[:300]}
        url = _URL_IN_TEXT.search(text or "")
        out = {"ok": True, "text": text[:4000], "cost_usd": self.estimate(tool, args)}
        if url:
            out["url"] = url.group(0)
        return out


def from_config(path: str) -> list[MCPConnector]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    return [MCPConnector(s) for s in cfg.get("mcp_servers") or []
            if isinstance(s, dict) and s.get("name") and s.get("url") and s.get("enabled", True)]
