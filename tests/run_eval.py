# -*- coding: utf-8 -*-
"""Build the 15 test sites with the REAL agents and models, check each,
and write a report.

    python3 tests/run_eval.py --label before                 # all 15
    python3 tests/run_eval.py --label after --only saas,cafe
    python3 tests/run_eval.py --compare tests/reports/before.json tests/reports/after.json

For every site in tests/site_prompts.json: the whole three-agent run
(agents/orchestrator.py), then validators/site_check.py on every page and
the orchestrator's own static check. Recorded per site: pass/fail for
each check, the issues left, how many review rounds ran, build time,
tokens per agent, and what connectors spent. Reports go to
tests/reports/<label>.json and .md.

SPENDS REAL MODEL BUDGET. Every build is ~25k tokens, and the free Groq
tier the site's own users depend on allows ~200k a day. --budget-tokens
(default 120000) stops the run before the next build once that many have
been used, and a report that stopped part-way is finished later by
running the same label again: sites already in the report are skipped.

Uses a throwaway database - nothing is saved to the app's own, and no
one's credits are charged.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
REPORTS = os.path.join(ROOT, "tests", "reports")


def build_one(site: dict, appmod, orc, team, site_check) -> dict:
    project = orc.Project(site["request"])
    seen = {"rounds": 0, "cost": 0.0, "assets": 0}

    def emit(e):
        if e["type"] == "review" and not e.get("final"):
            seen["rounds"] = max(seen["rounds"], int(e.get("round") or 0))
        if e["type"] == "asset" and e.get("status") == "done":
            seen["assets"] += 1
            seen["cost"] += float(e.get("cost_usd") or 0)

    # As the app runs it: the HTML checks feed the reviewer (when this
    # version has one), and assets come from the free connectors only -
    # an eval never spends money or waits for an approval.
    extra = getattr(site_check, "as_issues", None)
    assets = None
    if hasattr(appmod, "_workspace_assets"):
        free = [c["name"] for c in appmod.plugins.listing() if not c["paid"] and c["available"]]
        assets = appmod._workspace_assets("eval", "eval", {"connectors": free, "budget_usd": 0})
    try:
        o = orc.Orchestrator(project, team.team(search=appmod.websearch.search), appmod._agent_llm_for(emit),
                             emit, extra_checks=extra, assets=assets)
    except TypeError:                            # the version before the reviewer and assets
        o = orc.Orchestrator(project, team.team(search=appmod.websearch.search), appmod._agent_llm_for(emit), emit)
    t0 = time.time()
    try:
        o.run()
        error = None
    except Exception as e:                       # noqa: BLE001 - a crash is a result too
        error = "%s: %s" % (type(e).__name__, e)
    seconds = round(time.time() - t0, 1)
    findings = site_check.check_project(project.files)
    if hasattr(site_check, "spec_issues"):                 # the page against the plan, too
        findings += [{"code": i["code"], "message": i["issue"], "where": "", "file": i["path"]}
                     for i in site_check.spec_issues(project.files, project.contract)]
    found = {f["code"] for f in findings}
    usage = project.usage
    return {
        "id": site["id"], "kind": site["kind"], "state": project.state, "error": error,
        "seconds": seconds, "review_rounds": seen["rounds"],
        "checks": {code: code not in found for code in site_check.CODES},
        "findings": findings[:40],
        "issues_left": project.issues,
        "files": sorted(project.files),
        "page_chars": sum(len(b) for n, b in project.files.items() if n.endswith(".html")),
        "tokens": sum(int(u.get("in", 0)) + int(u.get("out", 0)) for u in usage.values()),
        "usage": usage, "connector_cost_usd": round(seen["cost"], 4), "assets": seen["assets"],
        "agents": dict(project.status),
    }


def summary(results: list[dict], codes: list[str]) -> dict:
    n = len(results) or 1
    return {
        "sites": len(results),
        "finished": sum(1 for r in results if r["state"] in ("done", "done_with_issues")),
        "clean": sum(1 for r in results if not r["findings"] and not r["issues_left"]),
        "check_pass_rate": {c: round(sum(1 for r in results if r["checks"].get(c)) / n, 2) for c in codes},
        "avg_findings": round(sum(len(r["findings"]) for r in results) / n, 2),
        "avg_issues_left": round(sum(len(r["issues_left"]) for r in results) / n, 2),
        "avg_review_rounds": round(sum(r["review_rounds"] for r in results) / n, 2),
        "avg_seconds": round(sum(r["seconds"] for r in results) / n, 1),
        "avg_tokens": int(sum(r["tokens"] for r in results) / n),
        "connector_cost_usd": round(sum(r["connector_cost_usd"] for r in results), 4),
    }


def write(label: str, results: list[dict], codes: list[str]) -> str:
    os.makedirs(REPORTS, exist_ok=True)
    s = summary(results, codes)
    with open(os.path.join(REPORTS, label + ".json"), "w", encoding="utf-8") as f:
        json.dump({"label": label, "summary": s, "results": results}, f, indent=1)
    lines = ["# Site eval: %s" % label, "",
             "%d sites, %d finished, %d with nothing to flag. Average: %s findings, %s issues left, "
             "%s review rounds, %ss, %s tokens. Connectors spent $%s." % (
                 s["sites"], s["finished"], s["clean"], s["avg_findings"], s["avg_issues_left"],
                 s["avg_review_rounds"], s["avg_seconds"], s["avg_tokens"], s["connector_cost_usd"]),
             "", "| site | state | findings | issues left | rounds | seconds | tokens | cost $ |",
             "|---|---|---|---|---|---|---|---|"]
    for r in results:
        lines.append("| %s | %s | %s | %d | %d | %s | %d | %s |" % (
            r["id"], r["state"], ", ".join(sorted({f["code"] for f in r["findings"]})) or "-",
            len(r["issues_left"]), r["review_rounds"], r["seconds"], r["tokens"], r["connector_cost_usd"]))
    lines += ["", "Pass rate per check:", ""] + ["- %s: %d%%" % (c, v * 100)
                                                for c, v in s["check_pass_rate"].items()]
    path = os.path.join(REPORTS, label + ".md")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return path


def compare(a_path: str, b_path: str) -> None:
    a, b = (json.load(open(p, encoding="utf-8")) for p in (a_path, b_path))
    sa, sb = a["summary"], b["summary"]
    print("%-28s %12s %12s" % ("", a["label"], b["label"]))
    for k in ("sites", "finished", "clean", "avg_findings", "avg_issues_left", "avg_review_rounds",
              "avg_seconds", "avg_tokens", "connector_cost_usd"):
        print("%-28s %12s %12s" % (k, sa.get(k), sb.get(k)))
    print("\npass rate per check:")
    for c in sorted(set(sa["check_pass_rate"]) | set(sb["check_pass_rate"])):
        print("  %-26s %11s%% %11s%%" % (c, int(100 * sa["check_pass_rate"].get(c, 0)),
                                        int(100 * sb["check_pass_rate"].get(c, 0))))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="run")
    ap.add_argument("--only", default="")
    ap.add_argument("--budget-tokens", type=int, default=120000)
    ap.add_argument("--compare", nargs=2)
    args = ap.parse_args()
    if args.compare:
        compare(*args.compare)
        return

    os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="eval-"), "eval.db")
    os.environ.setdefault("OLLAMA_URL", "http://127.0.0.1:1")
    os.chdir(ROOT)
    import app as appmod                                   # noqa: E402
    from agents import orchestrator as orc                 # noqa: E402
    from agents import team                                # noqa: E402
    from validators import site_check                      # noqa: E402

    sites = json.load(open(os.path.join(ROOT, "tests", "site_prompts.json"), encoding="utf-8"))
    if args.only:
        wanted = set(args.only.split(","))
        sites = [s for s in sites if s["id"] in wanted]
    path = os.path.join(REPORTS, args.label + ".json")
    results = json.load(open(path, encoding="utf-8"))["results"] if os.path.exists(path) else []
    done = {r["id"] for r in results}
    spent = 0
    for site in sites:
        if site["id"] in done:
            continue
        if spent >= args.budget_tokens:
            print("Token budget reached (%d) - stopping; run the same label again later to finish." % spent)
            break
        print("building %-14s ..." % site["id"], end=" ", flush=True)
        r = build_one(site, appmod, orc, team, site_check)
        spent += r["tokens"]
        results.append(r)
        print("%s in %ss, %d findings, %d issues left, %d tokens" % (
            r["state"], r["seconds"], len(r["findings"]), len(r["issues_left"]), r["tokens"]), flush=True)
        write(args.label, results, site_check.CODES)
    print("report:", write(args.label, results, site_check.CODES))


if __name__ == "__main__":
    main()
