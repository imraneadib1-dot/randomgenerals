# -*- coding: utf-8 -*-
"""Does the agent workspace page work - in a real browser?

    python check_workspace_browser.py

Starts the app on a spare port with a temp database and a FAKE builder
model (agents answer from fixed files, a little slowly, so the page can
be watched mid-run), then check_workspace_browser.js drives a headless
Edge/Chrome through playwright-core: start a build from /workspace, watch
the agents finish, open files in Monaco, try the contact form in the
sandboxed preview against the contract, save a hand edit. Screenshots
land in the temp folder it prints.

Skips (exit 0) when node, playwright-core or a browser is missing. Monaco
comes from cdn.jsdelivr.net, so the editor checks need the network.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = tempfile.mkdtemp(prefix="wsbrowser-")
os.environ["DB_PATH"] = os.path.join(WORK, "test.db")
os.environ["SECRET_KEY"] = "test-only"
os.environ["OLLAMA_URL"] = "http://127.0.0.1:1"
os.environ["PIP_ENGINE_URL"] = ""
sys.path.insert(0, HERE)

import app as appmod                                      # noqa: E402

for _limiter in (appmod.LIMIT_CHAT,):
    _limiter.rate = _limiter.burst = 10 ** 6
appmod.websearch.search = lambda q, n=5: []

CONTRACT = {
    "spec": {"title": "Crumb Bakery", "summary": "Bread at dawn", "audience": "neighbours",
             "pages": [{"path": "index.html"}], "features": ["contact form"], "style": "warm", "references": []},
    "api": {"endpoints": [{"method": "POST", "path": "/api/messages", "summary": "save a message",
                           "request": {"type": "object", "required": ["name", "message"],
                                       "properties": {"name": {"type": "string"}, "message": {"type": "string"}}},
                           "response": {"type": "object", "properties": {"id": {"type": "integer"},
                                                                         "name": {"type": "string"}}},
                           "errors": [{"status": 400, "body": {"error": "string"}, "when": "missing"}]}]},
    "data_models": {"entities": [{"name": "Message", "fields": [{"name": "id", "type": "integer"}]}]},
    "design_tokens": {"colors": {"accent": "#a0522d"}, "fonts": {"display": "Fraunces", "body": "Inter"},
                      "spacing": {"md": "16px"}},
    "file_tree": {"files": [
        {"path": "backend/app.py", "owner": "backend", "purpose": "routes"},
        {"path": "index.html", "owner": "frontend", "purpose": "the page"},
        {"path": "css/styles.css", "owner": "frontend", "purpose": "styles"},
        {"path": "js/app.js", "owner": "frontend", "purpose": "the form"},
    ]},
}
BODIES = {
    "backend/app.py": "from flask import Flask, request\napp = Flask(__name__)\n\n"
                      "@app.post('/api/messages')\ndef messages():\n    return {'id': 1}, 201\n\n"
                      "if __name__ == '__main__':\n    app.run()\n",
    "index.html": "<!doctype html><html><head><link rel=\"stylesheet\" href=\"css/styles.css\"></head><body>"
                  "<h1>Crumb Bakery</h1><form id=\"contact\"><input name=\"name\" id=\"name\">"
                  "<textarea name=\"message\" id=\"message\"></textarea><button>Send</button></form>"
                  "<p id=\"status\"></p><script src=\"js/app.js\"></script></body></html>",
    "css/styles.css": ":root { --accent: #a0522d; }\nbody { font-family: system-ui; padding: 24px; }\n"
                      "h1 { color: var(--accent); }\n",
    "js/app.js": "document.getElementById('contact').addEventListener('submit', async (e) => {\n"
                 "  e.preventDefault();\n"
                 "  const res = await fetch('/api/messages', {method: 'POST', body: JSON.stringify({\n"
                 "    name: document.getElementById('name').value, message: document.getElementById('message').value})});\n"
                 "  const data = await res.json();\n"
                 "  document.getElementById('status').textContent = res.ok ? 'Sent #' + data.id : data.error;\n"
                 "});\n",
}


def fake_builder_llm(usage, use_gemma=False, prefer=None):
    def llm(key, label, messages, max_tokens, effort, small):
        yield ("tick",)
        time.sleep(0.6)                      # slow enough to watch "working"
        if label == "contract":
            text = json.dumps(CONTRACT)
        elif label == "integration review":
            text = '{"mismatches": []}'
        else:
            text = "```\n" + BODIES.get(label.split(" ")[0], "x" * 100) + "\n```"
        usage["tokens"] = usage.get("tokens", 0) + len(text) // 4
        usage["last_model"] = "fake:model"
        return text, "stop"
    return llm


appmod._builder_llm = fake_builder_llm


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


port = free_port()
threading.Thread(target=lambda: appmod.app.run(host="127.0.0.1", port=port, debug=False,
                                                use_reloader=False, threaded=True), daemon=True).start()
for _ in range(50):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
        break
    except OSError:
        time.sleep(0.2)

shots = os.path.join(tempfile.gettempdir(), "workspace-shots")
os.makedirs(shots, exist_ok=True)
print("== the workspace in a browser ==  (screenshots: %s)" % shots)
code = subprocess.call(["node", os.path.join(HERE, "check_workspace_browser.js"),
                        "http://127.0.0.1:%d" % port, shots], cwd=HERE, shell=(os.name == "nt"))
shutil.rmtree(WORK, ignore_errors=True)
sys.exit(code)
