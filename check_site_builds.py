# -*- coding: utf-8 -*-
"""Does a website build that stops part-way keep the code it wrote?

    python check_site_builds.py

Drives website builds through the real /api/chat, /api/builds and
/api/builds/<id>/continue against a FAKE builder model, so every way a
build can stop - a timeout half-way, the model running out of room, the
browser going away - can be made to happen on cue, without a key, a
model or a network.

WHY THESE CHECKS

A build used to exist only in sitebuilder's local `files` dict until the
very end. db.site_save ran after every file and the review, so a build
that stopped part-way lost everything it had written and said "Nothing
was saved"; a closed tab left not even that. And a file continued after
running out of room was glued on as-is, so a model that began its
continuation by repeating its last line doubled it.

What holds the fix in place:
  - the code so far is in site_builds, with status 'interrupted', when
    a build is cut off half-way
  - a 'length' stop is continued, and the continuation joined without
    the text it repeats - at most MAX_CONTINUATIONS times
  - a client disconnect still runs the final save
  - Continue finishes a stopped build into a real site, once
  - only the owner can read a build
"""
import json
import os
import shutil
import sys
import tempfile

WORK = tempfile.mkdtemp(prefix="buildtest-")
os.environ["DB_PATH"] = os.path.join(WORK, "test.db")
os.environ["SECRET_KEY"] = "test-only"
os.environ["ADMIN_EMAIL"] = "owner@example.com"
# A port nothing listens on, so the boot probes fail in milliseconds.
os.environ["OLLAMA_URL"] = "http://127.0.0.1:1"
# No real channel is asked for anything: the builder's model is faked
# below, and a key left in .env must not turn this into a paid request.
os.environ["PIP_ENGINE_URL"] = ""
os.environ["OPENROUTER_API_KEY"] = ""

sys.path.insert(0, os.path.abspath("."))

import app as appmod                                      # noqa: E402
import db                                                 # noqa: E402
import sitebuilder                                        # noqa: E402

for _limiter in (appmod.LIMIT_CHAT, appmod.LIMIT_IMAGE, appmod.LIMIT_RUN,
                 appmod.LIMIT_SEARCH, appmod.LIMIT_DIAGRAM):
    _limiter.rate = _limiter.burst = 10 ** 6

FAILED = []
SEP = "\x1e"


def check(label, got, want):
    ok = got == want
    print("  %-62s %s" % (label, "ok" if ok else "FAIL   (got %r)" % (got,)))
    if not ok:
        FAILED.append("%s: got %r, wanted %r" % (label, got, want))


# ------------------------------------------------------------- fakes
# The page, stylesheet, script and backend the fake model "writes" -
# each comfortably over sitebuilder.MIN_FILE_CHARS.
PAGE = ("<!doctype html>\n<html><head><link rel=\"stylesheet\" href=\"styles.css\"></head>\n"
        "<body>\n" + "".join("<section id=\"s%d\"><h2>Section %d</h2><p>Bread, cake and coffee "
                             "from the oven down the road.</p></section>\n" % (i, i)
                             for i in range(8))
        + "<script src=\"script.js\"></script>\n</body></html>")
CSS = "".join(".rule-%d { color: #333; margin: 0 auto; padding: 1rem; }\n" % i for i in range(30))
JS = "document.querySelectorAll('section').forEach(function (s) { s.classList.add('in'); });\n" * 3
PY = ("from flask import Flask\napp = Flask(__name__)\n\n@app.get('/')\n"
      "def home():\n    return open('index.html').read()\n" * 2)
BODIES = {"index.html": PAGE, "styles.css": CSS, "script.js": JS, "app.py": PY}

CALLS = []


def fake_llm(responder):
    """A builder model. `responder(key, label, messages)` returns
    (text, finish_reason) or an exception to raise. Like the real one it
    yields a tick first - the point where a closed browser is noticed."""
    def llm(key, label, messages, max_tokens, effort, small):
        CALLS.append({"key": key, "label": label, "messages": messages})
        yield ("tick",)
        out = responder(key, label, messages)
        if isinstance(out, BaseException):
            raise out
        return out
    return llm


def answer_normally(key, label, messages):
    if key == "plan":
        return '{"name": "Crumb Bakery", "tagline": "Bread at dawn"}', "stop"
    return "```\n" + BODIES.get(key, "x" * 700) + "\n```", "stop"


def use(responder):
    CALLS.clear()
    appmod._builder_llm = lambda usage, use_gemma=False, prefer=None: fake_llm(responder)


# Nothing here is about photos or the review's fixes: no network for
# the one, and nothing for the other to fix in files this plain.
appmod.imagesearch.photos_for = lambda *a, **k: []
sitebuilder.check_files = lambda files, plan: {}
appmod.ollama_reachable = lambda: True

client = appmod.app.test_client()


def new_thread(c=client):
    return c.post("/api/threads", json={"mode": "code"}).get_json()["id"]


def ask_for_site(tid, c=client, **kw):
    return c.post("/api/chat", json={
        "thread_id": tid, "provider": "ollama", "model": "fake-model",
        "message": "build me a website for a bakery",
    }, **kw)


def events_and_text(body):
    events, text, parts = [], "", body.split(SEP)
    for i, part in enumerate(parts):
        if i % 2 == 1:
            events.append(json.loads(part))
        else:
            text += part
    return events, text


def last_build(tid):
    builds = db.builds_for(appmod.THREADS[tid]["owner_id"], tid)
    return builds[0] if builds else None


# ================================================================ 1
print("== a stream cut off half-way: the code so far is saved ==")
half_css = CSS[: len(CSS) // 2]


def cut_off_in_styles(key, label, messages):
    if key == "styles.css":
        if "(part" not in label:
            return "```css\n" + half_css, "length"      # ran out of room...
        return TimeoutError("read timed out")         # ...and the continuation never came
    return answer_normally(key, label, messages)


use(cut_off_in_styles)
tid = new_thread()
r = ask_for_site(tid)
events, text = events_and_text(r.get_data(as_text=True))
b = last_build(tid)
check("a build row exists", b is not None, True)
check("status is interrupted", b["status"], "interrupted")
check("finish_reason says it timed out", b["finish_reason"], "timeout")
check("the finished page is saved whole", b["files"].get("index.html"), PAGE)
check("the half-written stylesheet is saved as written",
      b["files"].get("styles.css"), half_css)
check("state knows which file was part-way", b["state"].get("partial"), "styles.css")
check("state knows which files are done", b["state"].get("done"), ["index.html"])
check("the plan is saved (so it can continue)", b["state"]["plan"].get("name"), "Crumb Bakery")
check("the reply says the code is saved",
      "Your code so far is saved" in text, True)
check("the reply carries the code so far", PAGE.splitlines()[2] in text, True)
check("the reply is marked an error (never charged, never replayed)",
      [e.get("kind") for e in events if e.get("event") == "reply"], ["error"])
check("the browser was sent each file for its own copy",
      sorted({e["file"] for e in events if e.get("event") == "build" and e.get("file")}),
      ["index.html", "styles.css"])
turn = appmod.THREADS[tid]["messages"][-1]
check("the saved turn has the build's card",
      turn.get("tool_displays"), [{"kind": "build", "id": b["id"]}])
stopped_id, stopped_tid = b["id"], tid

# ================================================================ 2
print("== ran out of room: continued, joined without the repeat ==")
cut = PAGE.index("Section 6</h2><p>Bread") + len("Section 6</h2><p>Bread, cake and co")
first_half = PAGE[:cut]
line_start = PAGE.rfind("\n", 0, cut) + 1
# The model begins its continuation by writing the cut line again.
second_half = PAGE[line_start:]


def page_runs_out(key, label, messages):
    if key == "index.html":
        if "(part" not in label:
            return "```html\n" + first_half, "length"
        return "```html\n" + second_half + "\n```", "stop"
    return answer_normally(key, label, messages)


use(page_runs_out)
tid = new_thread()
r = ask_for_site(tid)
r.get_data()                        # the stream runs as it is read
b = last_build(tid)
check("the build completes", b["status"], "complete")
continued = [c for c in CALLS if c["key"] == "index.html" and "(part" in c["label"]]
check("exactly one continuation was asked for", len(continued), 1)
check("it was asked in the agreed words",
      continued[0]["messages"][-1]["content"], sitebuilder.CONTINUE_ASK)
check("it was shown the code so far",
      first_half[-200:] in continued[0]["messages"][-2]["content"], True)
site = db.site_get(b["site_id"])
page = site["files"]["index.html"]
check("the cut line appears once, not twice",
      page.count("<section id=\"s6\"><h2>Section 6</h2>"), 1)
check("the joined page reads straight through",
      PAGE[line_start - 40: line_start + 120] in page, True)

print("   (sitebuilder on its own)")
sb_calls = []


def always_length(key, label, messages, max_tokens, effort, small):
    sb_calls.append(label)
    yield ("tick",)
    return "```css\n" + ".r%d { margin: 0; padding: 0; }\n" % len(sb_calls) * 20, "length"


gen = sitebuilder._write(always_length, "styles.css", "Writing styles.css",
                         [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
                         4000, "low")
partials, raised = 0, None
try:
    ev = next(gen)
    while True:
        partials += ev[0] == "partial"
        ev = next(gen)
except sitebuilder.CutOff as e:
    raised = e
check("still out of room after the limit -> CutOff", raised is not None, True)
check("1 reply + %d continuations, no more" % sitebuilder.MAX_CONTINUATIONS,
      len(sb_calls), 1 + sitebuilder.MAX_CONTINUATIONS)
check("the file was offered for saving after every reply", partials, len(sb_calls))
check("a short coincidental match is not taken as a repeat",
      sitebuilder.join_continuation("x" * 50 + "</div>\n", "</div>\n</section>"),
      "x" * 50 + "</div>\n</div>\n</section>")
check("a repeated line is cut",
      sitebuilder.join_continuation("<main>\n<p class=\"lead\">Fresh br",
                                    "<p class=\"lead\">Fresh bread daily</p>"),
      "<main>\n<p class=\"lead\">Fresh bread daily</p>")

# The live failure: gpt-oss spends most of max_tokens thinking, so the
# file comes back a few hundred characters long with finish 'length'.
# That is a file to continue, not an empty one.
short_calls = []


def thinks_then_writes(key, label, messages, max_tokens, effort, small):
    short_calls.append(label)
    yield ("tick",)
    if len(short_calls) == 1:
        return "```css\n" + CSS[:290], "length"
    return CSS[290:] + "\n```", "stop"


gen = sitebuilder._write(thinks_then_writes, "css/main.css", "Writing css/main.css",
                         [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
                         7000, "low", record=False)
try:
    while True:
        next(gen)
except StopIteration as done:
    short_result = done.value
except sitebuilder.EmptyFileError:
    short_result = None
check("a short reply cut off by length is continued, not 'not written'",
      (short_result or "").rstrip("\n"), CSS.rstrip("\n"))
check("...without a pointless second attempt",
      [l for l in short_calls if "second attempt" in l], [])
check("the file is the longest block, not a snippet before it",
      sitebuilder._fenced("```css\n:root { --a: 1; }\n```\nThe file:\n```css\n" + CSS + "```\n"),
      CSS.rstrip("\n"))
check("fences around a continuation are dropped",
      sitebuilder.join_continuation("a { color: red; }\n", "```css\nb { margin: 0; }\n```"),
      "a { color: red; }\nb { margin: 0; }")

# ================================================================ 3
print("== the browser goes away mid-build: the final save still runs ==")
use(answer_normally)
tid = new_thread()
r = ask_for_site(tid, buffered=False)
seen = ""
for chunk in r.response:
    seen += chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
    if '"file":"index.html"' in seen and '"done":true' in seen:
        break                       # the page is written; now close the tab
r.close()
b = last_build(tid)
check("status is interrupted", b["status"], "interrupted")
check("finish_reason says the client went away", b["finish_reason"], "client_disconnected")
check("the page written before it went is saved", b["files"].get("index.html"), PAGE)
check("no longer counted as running", b["id"] in appmod.ACTIVE_BUILDS, False)
turn = appmod.THREADS[tid]["messages"][-1]
check("the conversation keeps a turn for it", turn.get("kind"), "error")
check("...with the build's card", turn.get("tool_displays"), [{"kind": "build", "id": b["id"]}])
check("...and the code", PAGE.splitlines()[2] in turn.get("content", ""), True)

# ================================================================ 4
print("== Continue picks the stopped build up ==")


def rest_of_styles(key, label, messages):
    if key == "styles.css":
        return "```css\n" + CSS[len(half_css):] + "\n```", "stop"
    return answer_normally(key, label, messages)


use(rest_of_styles)
r = client.post("/api/builds/%s/continue" % stopped_id)
check("continue streams 200", r.status_code, 200)
events, text = events_and_text(r.get_data(as_text=True))
b = db.build_get(stopped_id)
check("the build is complete", b["status"], "complete")
check("counted as one continuation", b["continuations"], 1)
check("the page was not written again",
      [c["key"] for c in CALLS if c["key"] == "index.html"], [])
check("the stylesheet was continued, not restarted",
      half_css[-120:] in CALLS[[c["key"] for c in CALLS].index("styles.css")]["messages"][-2]["content"],
      True)
site = db.site_get(b["site_id"])
check("a site was saved", site is not None, True)
# (add_theme puts the plan's palette in front of it - hence "in", not ==)
check("its stylesheet is the two halves, once",
      (CSS.rstrip("\n") in site["files"]["styles.css"],
       site["files"]["styles.css"].count(".rule-14 {")), (True, 1))
check("the reply is the finished build's", text.startswith("Built **Crumb Bakery**"), True)
turn = appmod.THREADS[stopped_tid]["messages"][-1]
check("the conversation gets the finished turn", turn.get("kind"), "text")
check("...with the project card", (turn.get("tool_displays") or [{}])[0].get("kind"), "site")
r = client.post("/api/builds/%s/continue" % stopped_id)
check("a finished build cannot be continued again", r.status_code, 409)

# ================================================================ 5
print("== reading builds back ==")
r = client.get("/api/builds?chat_id=%s" % stopped_tid)
check("listed for its chat", [x["id"] for x in r.get_json()["builds"]], [stopped_id])
check("the list leaves the code out", "files" in r.get_json()["builds"][0], False)
r = client.get("/api/builds/%s" % stopped_id)
check("read back with its code", sorted(r.get_json()["files"])[:2], ["README.md", "app.py"])
stranger = appmod.app.test_client()
stranger.post("/api/threads", json={"mode": "code"})
check("another person cannot read it",
      stranger.get("/api/builds/%s" % stopped_id).status_code, 404)
check("...or continue it",
      stranger.post("/api/builds/%s/continue" % stopped_id).status_code, 404)
check("...or see it listed",
      stranger.get("/api/builds?chat_id=%s" % stopped_tid).get_json()["builds"], [])

owner = appmod.THREADS[stopped_tid]["owner_id"]
db.build_create("lostbuild0000001", owner, stopped_tid, "build", "x", {"index.html": "<p>"},
                {"mode": "build", "plan": {"name": "Lost"}}, appmod.now_iso())
r = client.get("/api/builds/lostbuild0000001")
check("a 'generating' build nobody runs reads as interrupted",
      (r.get_json()["status"], r.get_json()["finish_reason"]), ("interrupted", "server_restart"))

# ================================================================ 6
print("== other failures, and the save rhythm ==")


def empty_script(key, label, messages):
    if key == "script.js":
        return "", "stop"                            # twice: EmptyFileError
    return answer_normally(key, label, messages)


use(empty_script)
tid = new_thread()
ask_for_site(tid).get_data()
b = last_build(tid)
check("an exception ends as 'error'", b["status"], "error")
check("...naming it", b["finish_reason"], "EmptyFileError")
check("...with the files before it kept", sorted(b["state"]["done"]), ["index.html", "styles.css"])

writes = []
real_update = db.build_update
db.build_update = lambda *a, **k: writes.append(k)
rec = appmod._BuildRecorder("rhythm0000000001")
rec.on(("partial", "index.html", "a" * 100))
rec.on(("partial", "index.html", "a" * 900))
check("small changes within 2 s are not written one by one", len(writes), 0)
rec.on(("partial", "index.html", "a" * 3000))
check("2 KB waiting is written at once", len(writes), 1)
rec.on(("partial", "index.html", "a" * 3100))
rec._last -= appmod.BUILD_SAVE_SECONDS
rec.flush()
check("anything waiting is written once 2 s have passed", len(writes), 2)
db.build_update = real_update

print()
shutil.rmtree(WORK, ignore_errors=True)
if FAILED:
    print("%d FAILED:" % len(FAILED))
    for f in FAILED:
        print("  - " + f)
    sys.exit(1)
print("all ok")
