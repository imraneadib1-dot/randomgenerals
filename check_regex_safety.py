# -*- coding: utf-8 -*-
"""No check on generated code may take seconds - or forever.

    python check_regex_safety.py

On 2026-11-29 the live server froze twice: a regex in sitebuilder's
review, `(?:[ \\t]+.*\\n)*?[ \\t]+.*CREATE TABLE`, backtracked through every
way of splitting every indented line of a generated backend. 8 lines took
11 seconds, a real file never finished, and the regex held the GIL, so
the whole app stopped answering. These checks time the code that reads
generated files on large, hostile inputs - each must finish in well under
a second - and fail on any new regex of the same shape.
"""
import re
import sys
import threading
import time

sys.path.insert(0, ".")
import sitebuilder                                        # noqa: E402
from agents import orchestrator as orc                    # noqa: E402
from validators import site_check                         # noqa: E402

FAILED = []


def timed(label, fn, limit=1.0):
    """Run fn in a thread; fail (without hanging) if it outlasts `limit`."""
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("r", fn()), daemon=True)
    t0 = time.time()
    t.start()
    t.join(limit * 5)
    dt = time.time() - t0
    ok = not t.is_alive() and dt < limit
    print("  %-62s %s" % (label, "ok (%.3fs)" % dt if ok else "FAIL (%.1fs%s)" % (dt, ", still running" if t.is_alive() else "")))
    if not ok:
        FAILED.append(label)
    return out.get("r")


indented = "".join("        value_%d = compute(%d, 'x' * %d)  \n" % (i, i, i) for i in range(600))
backend = ("from flask import Flask\napp = Flask(__name__)\n\ndef init_db():\n" + indented
           + "\n\ndef other():\n    pass\n\nCREATE TABLE late (id)\n\nif __name__ == '__main__':\n    app.run()\n")
page = "<!doctype html><html><head></head><body>" + ("<section id=\"s\">" + "word " * 300 + "</section>") * 200 + "</body>"

print("== the reviews of generated code, on big hostile inputs ==")
timed("sitebuilder._table_creator, 600 indented lines", lambda: sitebuilder._table_creator(backend))
timed("sitebuilder.check_connections, the same backend",
      lambda: sitebuilder.check_connections({"app.py": backend, "index.html": page}, {"forms": []}, False))
timed("sitebuilder.check_files", lambda: sitebuilder.check_files({"app.py": backend, "index.html": page,
                                                                  "styles.css": "a{}" * 5000, "script.js": "x;" * 5000},
                                                                 sitebuilder.normalise_plan({}, "a bakery")))
timed("orchestrator.static_check", lambda: orc.static_check({"backend/app.py": backend, "index.html": page},
                                                            {"api": {"endpoints": []}, "file_tree": {"files": []}}))
timed("site_check.check_page on a 300 KB page", lambda: site_check.check_page(page))
timed("sitebuilder._fenced on 200 KB of fences", lambda: sitebuilder._fenced("```html\n" + "x\n```\n```css\n" * 20000))
timed("sitebuilder.join_continuation, long overlap search",
      lambda: sitebuilder.join_continuation("ab" * 20000, "ab" * 20000))

print("== no regex with the shape that froze the server ==")
# A repeated group whose body starts with a whitespace run and then .* -
# the indent can be split between the two in many ways, per repetition.
shape = re.compile(r"\((?:\?:)?\[ ?\\t\]\+\.\*")
hits = []
for path in ("app.py", "sitebuilder.py", "agents/orchestrator.py", "agents/team.py", "validators/site_check.py",
             "moderation.py", "pip_identity.py"):
    for i, line in enumerate(open(path, encoding="utf-8").read().splitlines(), 1):
        # Only lines that hand a pattern to the regex engine (docs may quote one).
        if shape.search(line) and re.search(r"\bre\.(compile|search|match|fullmatch|findall|finditer|sub|split)\(", line):
            hits.append("%s:%d" % (path, i))
print("  %-62s %s" % ("none found", "ok" if not hits else "FAIL %s" % hits))
if hits:
    FAILED.append("dangerous regex shape")

print()
if FAILED:
    print("%d FAILED" % len(FAILED))
    sys.exit(1)
print("all ok")
