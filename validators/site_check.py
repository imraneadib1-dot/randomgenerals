# -*- coding: utf-8 -*-
"""Checks on a generated web page that need no model - they are facts
about the HTML, and a parser answers them every time.

    from validators.site_check import check_page, check_project
    errors = check_page(html)                      # one page
    errors = check_project(files)                  # every .html in a project

Each finding is {"code", "message", "where"}: `code` is stable (for the
eval report), `message` is a sentence the reviewer agent can act on, and
`where` is a short piece of the page so it can find the spot. The
reviewer is told every one of these and must fix them all
(agents/team.py); tests/run_eval.py counts them per site.

  broken_anchor     href="#x" with no element id="x"
  head_in_body      <title>, <meta> or <base> inside <body>
  missing_alt       <img> without an alt attribute
  duplicate_id      the same id twice
  repeated_word     "the the" in the visible text
  empty_section     a <section> with no text, image or video in it
  lorem_ipsum       placeholder Latin left in
  missing_viewport  no <meta name="viewport">
  empty_heading     an <h1>-<h6> with nothing in it
  empty_link        an <a> or <button> with no text and no aria-label
  asset_unresolved  a src/href still pointing at asset:<id> (an asset
                    the build never got)
  no_h1             a page with no <h1>
  multiple_h1       more than one <h1>
"""
from __future__ import annotations

import re
from html.parser import HTMLParser

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
        "param", "source", "track", "wbr"}
HEAD_ONLY = {"title", "meta", "base"}
MEDIA = {"img", "video", "picture", "svg", "iframe", "canvas", "audio", "object", "embed"}
HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
LOREM = re.compile(r"\blorem\s+ipsum\b|\bdolor\s+sit\s+amet\b|\bconsectetur\s+adipiscing\b", re.I)
REPEATED = re.compile(r"\b([A-Za-z]{2,})\s+\1\b", re.I)
# Repeats that are real English.
REPEAT_OK = {"that", "had", "is", "can", "bye", "no", "yeah", "so", "very", "ha", "knock", "tut", "chop", "wow"}


class _Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.ids: dict[str, int] = {}
        self.anchors: list[tuple[str, str]] = []      # (target, context)
        self.findings: list[dict] = []
        self.in_body = False
        self.viewport = False
        self.h1 = 0
        self.text_chunks: list[str] = []
        # per open <section>/<h*>/<a>/<button>: what it has seen
        self.frames: list[dict] = []
        self.raw_skip = 0                             # inside <script>/<style>

    def add(self, code, message, where=""):
        self.findings.append({"code": code, "message": message, "where": where[:160]})

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        here = "<%s%s>" % (tag, "".join(' %s="%s"' % (k, v[:40]) for k, v in list(a.items())[:3]))
        if tag == "body":
            self.in_body = True
        if tag in ("script", "style"):
            self.raw_skip += 1
        if tag in HEAD_ONLY and self.in_body:
            self.add("head_in_body", "<%s> belongs in <head>, but it is inside <body>. Move it into "
                                     "<head>." % tag, here)
        if tag == "meta" and a.get("name", "").lower() == "viewport":
            self.viewport = True
        if a.get("id"):
            self.ids[a["id"]] = self.ids.get(a["id"], 0) + 1
        if tag == "a" and a.get("href", "").startswith("#") and len(a["href"]) > 1:
            self.anchors.append((a["href"][1:], here))
        if tag == "img" and "alt" not in a:
            self.add("missing_alt", "An image has no alt attribute. Describe it in alt (or alt=\"\" if "
                                    "it is only decoration).", here)
        for attr in ("src", "href", "poster"):
            if a.get(attr, "").startswith("asset:"):
                self.add("asset_unresolved", "%s still points at %s - that asset was never made. Use an "
                                             "existing asset or a placeholder." % (tag, a[attr]), here)
        if tag == "h1":
            self.h1 += 1
        for f in self.frames:
            if tag in MEDIA:
                f["media"] = True
        if tag in {"section", "a", "button"} | HEADINGS:
            self.frames.append({"tag": tag, "text": "", "media": False, "here": here,
                                "label": a.get("aria-label", "") or a.get("title", "")})
        if tag not in VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID and self.stack and self.stack[-1] == tag:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.raw_skip:
            self.raw_skip -= 1
        for i in range(len(self.frames) - 1, -1, -1):
            if self.frames[i]["tag"] == tag:
                f = self.frames.pop(i)
                text = re.sub(r"\s+", " ", f["text"]).strip()
                if tag == "section" and not text and not f["media"]:
                    self.add("empty_section", "A <section> has no text, image or video in it. Give it its "
                                              "real content or remove it.", f["here"])
                elif tag in HEADINGS and not text and not f["media"]:
                    self.add("empty_heading", "An <%s> is empty. Write its heading." % tag, f["here"])
                elif tag in ("a", "button") and not text and not f["media"] and not f["label"]:
                    self.add("empty_link", "A <%s> has no text and no aria-label, so it says nothing to a "
                                           "screen reader. Label it." % tag, f["here"])
                break
        if tag in self.stack:
            while self.stack and self.stack.pop() != tag:
                pass

    def handle_data(self, data):
        if self.raw_skip:
            return
        for f in self.frames:
            f["text"] += data
        self.text_chunks.append(data)


def check_page(html: str, name: str = "index.html") -> list[dict]:
    p = _Page()
    try:
        p.feed(html or "")
        p.close()
    except Exception as e:                       # noqa: BLE001 - a page too broken to parse is a finding
        return [{"code": "unparseable", "message": "%s could not be parsed: %s" % (name, e), "where": ""}]
    out = list(p.findings)
    for target, here in p.anchors:
        if target not in p.ids:
            out.append({"code": "broken_anchor", "message": "A link goes to #%s, but nothing on the page "
                                                             "has id=\"%s\". Add the id or fix the link." % (target, target),
                        "where": here})
    for ident, n in p.ids.items():
        if n > 1:
            out.append({"code": "duplicate_id", "message": "id=\"%s\" is used %d times; an id must be "
                                                            "unique." % (ident, n), "where": 'id="%s"' % ident})
    # Within one run of text only: the title and the h1 both saying the
    # brand ("<title>Crumb</title> ... <h1>Crumb Bakery") is not a typo.
    for chunk in p.text_chunks:
        chunk = re.sub(r"\s+", " ", chunk)
        for m in REPEATED.finditer(chunk):
            if m.group(1).lower() not in REPEAT_OK:
                out.append({"code": "repeated_word", "message": "\"%s\" is repeated in the text." % m.group(0),
                            "where": chunk[max(0, m.start() - 40):m.end() + 40].strip()})
    for m in LOREM.finditer(html or ""):
        out.append({"code": "lorem_ipsum", "message": "Placeholder Latin (lorem ipsum) is left in. Write "
                                                       "real copy.", "where": (html or "")[max(0, m.start() - 40):m.end() + 40]})
        break
    # Two documents glued into one file (a continuation that started a new
    # page): no edit fixes that - the page is written again.
    doubled = [t for t in ("html", "head", "body", "title")
               if len(re.findall(r"<%s[\s>]" % t, html or "", re.I)) > 1]
    if doubled:
        out.append({"code": "duplicate_document", "message": "The file holds more than one page (%s appear "
                                                             "twice) - it must be ONE document. Write it again."
                    % ", ".join("<%s>" % t for t in doubled), "where": ""})
    if not p.viewport:
        out.append({"code": "missing_viewport", "message": "There is no <meta name=\"viewport\" "
                                                            "content=\"width=device-width, initial-scale=1\"> in <head>, "
                                                            "so phones render the desktop layout.", "where": "<head>"})
    if p.h1 == 0:
        out.append({"code": "no_h1", "message": "The page has no <h1>.", "where": ""})
    elif p.h1 > 1:
        out.append({"code": "multiple_h1", "message": "The page has %d <h1> elements; keep one." % p.h1,
                    "where": ""})
    for f in out:
        f["file"] = name
    return out


def check_project(files: dict[str, str]) -> list[dict]:
    """Every page of a project (backend and contract files skipped)."""
    out = []
    for name, body in files.items():
        if name.endswith((".html", ".htm")) and not name.startswith(("backend/", "contract/")):
            out += check_page(body, name)
    return out


CODES = ["broken_anchor", "head_in_body", "missing_alt", "duplicate_id", "repeated_word", "empty_section",
         "lorem_ipsum", "missing_viewport", "empty_heading", "empty_link", "asset_unresolved", "no_h1",
         "multiple_h1", "unparseable", "duplicate_document", "missing_section", "brand_missing"]


def as_issues(files: dict[str, str], contract: dict | None = None) -> list[dict]:
    """check_project in the orchestrator's issue shape - what the website
    agents' reviewer is handed (agents/orchestrator.py extra_checks)."""
    out = [{"path": f["file"], "issue": f["message"], "code": f["code"], "where": f["where"],
            "fix": "rewrite" if f["code"] in REWRITE else "edit"}
           for f in check_project(files)]
    out += spec_issues(files, contract or {})
    return out


# Findings no find/replace can fix: the page goes back to the builder.
REWRITE = {"duplicate_document", "unparseable"}


def spec_issues(files: dict[str, str], contract: dict) -> list[dict]:
    """The page against the planner's spec: every planned section is
    there (by its id), and the brand is named. What caught a page that
    had turned into a different business's site half-way."""
    spec = (contract or {}).get("spec") or {}
    out = []
    for name, html in files.items():
        if not name.endswith(".html") or name.startswith(("backend/", "contract/")):
            continue
        ids = set(re.findall(r"""\bid\s*=\s*["']([^"']+)["']""", html or ""))
        missing = [s.get("id") for s in spec.get("sections") or []
                   if isinstance(s, dict) and s.get("id") and s["id"] not in ids]
        if missing:
            out.append({"path": name, "code": "missing_section", "fix": "edit", "where": "",
                        "issue": "The plan's section%s %s %s missing - add %s with id=\"...\" as the spec says."
                                 % ("s" if len(missing) > 1 else "", ", ".join("#" + m for m in missing),
                                    "are" if len(missing) > 1 else "is", "them" if len(missing) > 1 else "it")})
        brand = str(spec.get("brand") or "").strip()
        if brand and brand.lower() not in (html or "").lower():
            out.append({"path": name, "code": "brand_missing", "fix": "rewrite", "where": "",
                        "issue": "The page never names %s - it may have been written for another business. "
                                 "Write it again from the spec." % brand})
    return out
