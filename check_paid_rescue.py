# -*- coding: utf-8 -*-
"""When every Groq model is full, does Claude (pip 2) answer instead of
the "busy, send that again" error - and only while its daily ceiling
allows?

    python check_paid_rescue.py
"""
import os
import sys
import tempfile

os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="rescue-"), "t.db")
os.environ["SECRET_KEY"] = "test-only"
os.environ["OLLAMA_URL"] = "http://127.0.0.1:1"
os.environ["PIP_ENGINE_URL"] = ""
sys.path.insert(0, os.path.abspath("."))

import app as appmod                                      # noqa: E402
import providers                                          # noqa: E402

FAILED = []


def check(label, got, want):
    ok = got == want
    print("  %-62s %s" % (label, "ok" if ok else "FAIL   (got %r)" % (got,)))
    if not ok:
        FAILED.append(label)


# Groq is the only channel, as on the live server, and Claude is set up.
appmod._groq_only = lambda: True
appmod._groq_model_for = lambda mode: "openai/gpt-oss-120b"
appmod._groq_fallbacks = lambda m: [("groq", "openai/gpt-oss-20b")]
appmod.anthropic_api.configured = lambda: True
appmod.anthropic_api.model_id = lambda: "claude-haiku-5-5"
under_ceiling = [True]
appmod.anthropic_api.ready = lambda: under_ceiling[0]

print("== chat ==")
chain = appmod._failover_chain("groq", "chat")
check("Claude is the last one asked when Groq is full", chain[-1], ("anthropic", "claude-haiku-5-5"))
check("...after every Groq model", [p for p, _ in chain[:-1]], ["groq"])
under_ceiling[0] = False
check("past the day's spending ceiling it is not asked",
      ("anthropic", "claude-haiku-5-5") in appmod._failover_chain("groq", "chat"), False)
under_ceiling[0] = True
check("Claude is not its own rescue", ("anthropic", "claude-haiku-5-5") in appmod._failover_chain("anthropic", "chat"),
      False)

print("== website builds ==")
asked = []


def groq_out_for_the_day(model, messages, tools, opts, timeout):
    asked.append(("groq", model))
    raise providers.RateLimited("1200")             # Groq says: come back in 20 minutes


def claude_answers(model, messages, tools, opts, timeout):
    asked.append(("anthropic", model))
    return {"content": "```html\n<p>built</p>\n```", "finish_reason": "stop"}, None


appmod.PROVIDER_TURNS["groq"] = groq_out_for_the_day
appmod.PROVIDER_TURNS["anthropic"] = claude_answers
appmod.google_api.site_model = lambda: None
appmod._deepseek_model_for = lambda *a, **k: None
appmod.groq_api.configured = lambda: True
appmod.groq_api.models = lambda: ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
usage = {}
gen = appmod._builder_llm(usage)("index.html", "Writing index.html",
                                 [{"role": "user", "content": "x"}], 1000, "low", False)
try:
    while True:
        next(gen)
except StopIteration as stop:
    result = stop.value
except RuntimeError as e:
    result = ("raised", str(e))
check("a build Groq refuses for the day is finished by Claude", result,
      ("```html\n<p>built</p>\n```", "stop"))
check("...after trying Groq first", asked[0][0], "groq")
check("...and the usage says who answered", usage.get("last_model"), "anthropic:claude-haiku-5-5")

print()
if FAILED:
    print("%d FAILED" % len(FAILED))
    sys.exit(1)
print("all ok")
