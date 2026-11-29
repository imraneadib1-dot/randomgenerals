# -*- coding: utf-8 -*-
"""Does validators/site_check.py find what it says it finds - and only that?

    python check_site_check.py
"""
import sys

sys.path.insert(0, ".")
from validators.site_check import check_page                # noqa: E402

FAILED = []


def check(label, got, want):
    ok = got == want
    print("  %-60s %s" % (label, "ok" if ok else "FAIL   (got %r)" % (got,)))
    if not ok:
        FAILED.append(label)


def codes(html):
    return sorted({f["code"] for f in check_page(html)})


GOOD = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Atlas Bakery</title>
<style>body{margin:0}</style></head><body>
<header><nav><a href="#menu">Menu</a> <a href="#contact">Order a cake</a></nav></header>
<main><section id="hero"><h1>Bread worth waking up for</h1><p>Baked at five, gone by noon.</p>
<img src="hero.jpg" alt="Sourdough loaves cooling on a rack"></section>
<section id="menu"><h2>This week's loaves</h2><p>Country sourdough, rye, and that that we call the cranberry one.</p></section>
<section id="contact"><h2>Order a cake</h2><button aria-label="Close"><svg></svg></button>
<form><label for="n">Name</label><input id="n"></form></section></main>
<footer><p>Rue Atlas 12</p></footer><script>if (a < b) { document.title = "the the"; }</script></body></html>"""

print("== a clean page ==")
check("a good page has no findings", codes(GOOD), [])

print("== each problem ==")
cases = {
    "broken_anchor": GOOD.replace('href="#menu"', 'href="#prices"'),
    "head_in_body": GOOD.replace("<main>", "<main><meta name=\"description\" content=\"x\">"),
    "missing_alt": GOOD.replace(' alt="Sourdough loaves cooling on a rack"', ""),
    "duplicate_id": GOOD.replace('<section id="menu">', '<section id="hero">').replace('href="#menu"', 'href="#hero"'),
    "repeated_word": GOOD.replace("Baked at five", "Baked at at five"),
    "empty_section": GOOD.replace("</main>", '<section id="team"> </section></main>'),
    "lorem_ipsum": GOOD.replace("Baked at five, gone by noon.", "Lorem ipsum dolor sit amet."),
    "missing_viewport": GOOD.replace('<meta name="viewport" content="width=device-width, initial-scale=1">', ""),
    "empty_heading": GOOD.replace("<h2>This week's loaves</h2>", "<h2></h2>"),
    "empty_link": GOOD.replace(">Order a cake</a>", "></a>"),
    "asset_unresolved": GOOD.replace('src="hero.jpg"', 'src="asset:hero"'),
    "no_h1": GOOD.replace("<h1>", "<h2>").replace("</h1>", "</h2>"),
    "multiple_h1": GOOD.replace("<h2>This week's loaves</h2>", "<h1>This week's loaves</h1>"),
}
for code, html in cases.items():
    check(code + " is found, and nothing else", codes(html), [code])

print("== what it must not flag ==")
check("words in a script are not 'text'", any(f["code"] == "repeated_word" for f in check_page(GOOD)), False)
check("'that that' is English", any("that that" in f["message"] for f in check_page(GOOD)), False)
check("the title and the h1 both naming the brand is not a repeat",
      codes(GOOD.replace("<h1>Bread worth", "<h1>Atlas Bakery: bread worth")), [])
check("an icon button with an aria-label is labelled", "empty_link" in codes(GOOD), False)
check("a section holding only an image is not empty",
      codes(GOOD.replace("</main>", '<section id="g"><img src="a.jpg" alt="x"></section></main>')), [])
f = check_page(cases["broken_anchor"])[0]
check("a finding says what to do and where", ("#prices" in f["message"], "prices" in f["where"]), (True, True))

print("== caught in a live run ==")
glued = GOOD.replace("</body></html>", "") + "<!doctype html><html><head><title>Adventure Tours</title></head><body><h2>Tours</h2></body></html>"
check("two documents glued into one file are found", "duplicate_document" in codes(glued), True)
from validators.site_check import as_issues                 # noqa: E402
spec = {"spec": {"brand": "Atlas Bakery", "sections": [{"id": "menu"}, {"id": "contact"}, {"id": "visit"}]}}
found = {i["code"]: i for i in as_issues({"index.html": GOOD}, spec)}
check("a planned section missing from the page is found", "#visit" in found.get("missing_section", {}).get("issue", ""), True)
check("...as an edit", found["missing_section"]["fix"], "edit")
wrong = {i["code"]: i for i in as_issues({"index.html": GOOD.replace("Atlas", "Adventure")},
                                         {"spec": {"brand": "Atlas Bakery", "sections": []}})}
check("a page that never names the brand goes back to be rewritten", wrong.get("brand_missing", {}).get("fix"), "rewrite")
check("two documents go back to be rewritten", {i["code"]: i["fix"] for i in as_issues({"index.html": glued})}
      .get("duplicate_document"), "rewrite")

print()
if FAILED:
    print("%d FAILED" % len(FAILED))
    sys.exit(1)
print("all ok")
