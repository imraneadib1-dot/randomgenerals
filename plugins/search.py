# -*- coding: utf-8 -*-
"""Web search as a connector (websearch.py: Parallel first, then the free
sources) - what the planner reads for reference sites."""
from __future__ import annotations

import websearch
from plugins.base import Connector, Tool


class WebSearch(Connector):
    name = "web-search"
    description = "Search the web (Parallel, with free fallbacks) - for reference sites and real facts."

    def tools(self):
        return [Tool("search", "Search the web.", {
            "type": "object", "required": ["query"],
            "properties": {"query": {"type": "string"},
                           "max_results": {"type": "integer", "minimum": 1, "maximum": 10}}}, kind="search")]

    def execute(self, tool, args, timeout=30):
        q = str(args.get("query") or "").strip()
        if not q:
            return {"ok": False, "error": "no query"}
        try:
            results = websearch.search(q, int(args.get("max_results") or 5)) or []
        except Exception as e:                  # noqa: BLE001
            return {"ok": False, "error": str(e)}
        return {"ok": True, "results": results, "cost_usd": 0.0}


CONNECTOR = WebSearch()
