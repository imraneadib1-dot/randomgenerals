# -*- coding: utf-8 -*-
"""Can a published site be put on its owner's own domain - and only theirs?

    python check_custom_domains.py

Drives /api/sites/<id>/domain and the published-site server through the
real app, with Cloudflare's API faked (cfsaas._call), so nothing here
needs a token or touches a real zone.

WHAT IS HELD IN PLACE
  - typing a domain any way people do ends up as one clean hostname,
    and what cannot be connected is refused with a reason
  - connecting creates the Cloudflare hostname and shows the CNAME to add
  - a request whose Host is a connected domain gets that site, and only
    its published files; an unpublished site shows nothing there
  - with the feature off, an unknown Host is still the app (other
    deployments live under names this app does not know)
  - with it on, an unknown Host is not the app
  - nobody but the owner can connect, check or remove a site's domain
"""
import os
import shutil
import sys
import tempfile

WORK = tempfile.mkdtemp(prefix="domaintest-")
os.environ["DB_PATH"] = os.path.join(WORK, "test.db")
os.environ["SECRET_KEY"] = "test-only"
os.environ["OLLAMA_URL"] = "http://127.0.0.1:1"
os.environ["PIP_ENGINE_URL"] = ""
os.environ["CLOUDFLARE_API_TOKEN"] = ""
os.environ["CLOUDFLARE_ZONE_ID"] = ""
sys.path.insert(0, os.path.abspath("."))

import app as appmod                                      # noqa: E402
import cfsaas                                             # noqa: E402
import db                                                 # noqa: E402

for _limiter in (appmod.LIMIT_CHAT,):
    _limiter.rate = _limiter.burst = 10 ** 6

FAILED = []


def check(label, got, want):
    ok = got == want
    print("  %-62s %s" % (label, "ok" if ok else "FAIL   (got %r)" % (got,)))
    if not ok:
        FAILED.append("%s: got %r, wanted %r" % (label, got, want))


# ------------------------------------------------------------- fake Cloudflare
HOSTNAMES = {}          # id -> result
CF_CALLS = []


def fake_call(method, path, **kw):
    CF_CALLS.append((method, path))
    if method == "POST" and path.endswith("/custom_hostnames"):
        name = kw["json"]["hostname"]
        hid = "cf-%d" % (len(HOSTNAMES) + 1)
        HOSTNAMES[hid] = {"id": hid, "hostname": name, "status": "pending",
                          "ssl": {"status": "initializing"},
                          "ownership_verification": {"type": "txt",
                                                     "name": "_cf-custom-hostname." + name,
                                                     "value": "token-" + hid}}
        return {"success": True, "result": HOSTNAMES[hid]}
    hid = path.rsplit("/", 1)[-1]
    if method == "GET" and hid in HOSTNAMES:
        return {"success": True, "result": HOSTNAMES[hid]}
    if method == "DELETE" and hid in HOSTNAMES:
        del HOSTNAMES[hid]
        return {"success": True, "result": {"id": hid}}
    raise cfsaas.CloudflareError("not found")


cfsaas._call = fake_call
appmod._signed_in = lambda: True          # publishing needs an account; not the point here

client = appmod.app.test_client()
tid = client.post("/api/threads", json={"mode": "code"}).get_json()["id"]
OWNER = appmod.THREADS[tid]["owner_id"]
PAGE = "<!doctype html><html><body><h1>Atlas Bakery</h1></body></html>"
db.site_save("site000000000001", OWNER, tid, "Atlas Bakery", {"slug": "atlas"},
             {"index.html": PAGE, "styles.css": "h1{color:brown}", "app.py": "secret"},
             appmod.now_iso())
db.site_publish("site000000000001", "atlas-bakery", appmod.now_iso())
SITE = "/api/sites/site000000000001/domain"


def on(host, path="/"):
    return client.get(path, headers={"Host": host})


# ================================================================ 1
print("== what people type ==")
n = lambda t: cfsaas.normalise(t, "randomgenerals.com")
check("a pasted URL becomes the hostname", n("https://WWW.Atlas-Bakery.ma/menu?x=1"),
      "www.atlas-bakery.ma")
check("a trailing dot and a port are dropped", n("www.atlas.ma.:8080"), "www.atlas.ma")
check("an accented name is converted", n("café.fr"), "xn--caf-dma.fr")
for bad, why in (("", "empty"), ("bakery", "one label"), ("1.2.3.4", "an IP"),
                 ("shop.randomgenerals.com", "ours"), ("bad_name.com", "underscore"),
                 ("x.localhost", "local")):
    try:
        n(bad)
        got = "accepted"
    except ValueError:
        got = "refused"
    check("refused: %s" % why, got, "refused")

# ================================================================ 2
print("== switched off ==")
check("the card does not offer it", client.get("/api/sites/site000000000001")
      .get_json()["domains_enabled"], False)
check("connecting says it is off", client.post(SITE, json={"domain": "www.atlas.ma"})
      .status_code, 503)
check("an unknown Host is still the app", b"Atlas Bakery" in on("www.atlas.ma").data, False)
check("...served normally", on("www.atlas.ma").status_code, 200)

# ================================================================ 3
print("== connecting ==")
os.environ["CLOUDFLARE_API_TOKEN"] = "fake"
os.environ["CLOUDFLARE_ZONE_ID"] = "zone"
r = client.post(SITE, json={"domain": "https://www.atlas.ma/"})
check("connect answers 200", r.status_code, 200)
cd = r.get_json()["custom_domain"]
check("the domain is stored clean", cd["domain"], "www.atlas.ma")
check("it is waiting for DNS", cd["status"], "waiting")
check("the CNAME to add points at connect.<domain>",
      [(x["type"], x["value"]) for x in cd["records"]][0], ("CNAME", "connect.randomgenerals.com"))
check("a Cloudflare hostname was made", [h["hostname"] for h in HOSTNAMES.values()],
      ["www.atlas.ma"])
check("a second domain for the same site is refused",
      client.post(SITE, json={"domain": "atlas.ma"}).status_code, 409)

stranger = appmod.app.test_client()
stranger.post("/api/threads", json={"mode": "code"})
check("someone else cannot check it", stranger.get(SITE).status_code, 404)
check("...or remove it", stranger.delete(SITE).status_code, 404)

# ================================================================ 4
print("== serving it ==")
r = on("www.atlas.ma")
check("the domain serves the site", (r.status_code, b"Atlas Bakery" in r.data), (200, True))
check("its own files too", on("www.atlas.ma", "/styles.css").data, b"h1{color:brown}")
check("but not the backend", on("WWW.Atlas.ma:443", "/app.py").status_code, 404)
check("an unconnected domain is not the app",
      (on("www.someone-else.com").status_code, b"isn't a published site" in on("www.someone-else.com").data),
      (404, True))
check("the app's own name is still the app", on("randomgenerals.com", "/app").status_code, 200)
check("localhost is still the app", on("localhost:5000", "/app").status_code, 200)
check("a POST from the domain's pages is refused here",
      client.post("/api/feedback", json={}, headers={"Origin": "https://www.atlas.ma"}).status_code, 403)

HOSTNAMES["cf-1"].update(status="active", ssl={"status": "active"})
r = client.get(SITE + "?check=1")
check("once Cloudflare says active, it is live", r.get_json()["custom_domain"]["status"], "live")
check("...and the DNS steps are gone", len(r.get_json()["custom_domain"]["records"]), 1)

db.site_unpublish("site000000000001")
check("unpublished, the domain shows nothing", on("www.atlas.ma").status_code, 404)
db.site_publish("site000000000001", "atlas-bakery", appmod.now_iso())

# ================================================================ 5
print("== removing it ==")
r = client.delete(SITE)
check("remove answers 200", r.status_code, 200)
check("the card shows no domain", r.get_json()["custom_domain"], None)
check("the Cloudflare hostname is gone", HOSTNAMES, {})
check("the domain no longer serves the site", on("www.atlas.ma").status_code, 404)
check("it can be connected again", client.post(SITE, json={"domain": "www.atlas.ma"}).status_code, 200)

print()
shutil.rmtree(WORK, ignore_errors=True)
if FAILED:
    print("%d FAILED:" % len(FAILED))
    for f in FAILED:
        print("  - " + f)
    sys.exit(1)
print("all ok")
