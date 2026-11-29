# -*- coding: utf-8 -*-
"""Custom domains for published sites, through Cloudflare for SaaS.

A published site lives at <slug>.randomgenerals.com. Its owner can also
put it on a domain they own - www.atlasbakery.ma - by adding ONE DNS
record at their registrar:

    CNAME  www.atlasbakery.ma  ->  connect.randomgenerals.com

and connecting the domain on the site's card. This module is the
Cloudflare side of that: each connected domain is a "custom hostname" on
the randomgenerals.com zone. Cloudflare then
  - accepts traffic for it at the edge, and issues and renews its HTTPS
    certificate (validated over HTTP once the CNAME points here), and
  - sends it to the zone's FALLBACK ORIGIN, connect.randomgenerals.com,
    which is the same tunnel as the app. The request keeps its own Host,
    so the app knows which site was asked for (see _serve_published_site).

Set up once with scripts/setup_custom_domains.py. Needs, in .env:

    CLOUDFLARE_API_TOKEN   Zone > SSL and Certificates: Edit, Zone > DNS: Edit
                           (DNS only for the setup script), on randomgenerals.com
    CLOUDFLARE_ZONE_ID     the zone's id (Overview page, right-hand column)
    CUSTOM_DOMAIN_TARGET   optional; default connect.<PUBLISH_DOMAIN>
    CUSTOM_DOMAIN_MAX      optional; default 100 - Cloudflare's free allowance
                           of custom hostnames; each one past it is billed

Without the token and zone id the feature is simply off: the card does
not offer it and nothing here is called.
"""
import os
import re

import requests

API = "https://api.cloudflare.com/client/v4"
TIMEOUT = 20


class CloudflareError(RuntimeError):
    """Cloudflare refused or could not be reached. The message is safe to
    show: it is Cloudflare's own error text, or ours."""


def _token() -> str:
    return (os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip()


def _zone() -> str:
    return (os.environ.get("CLOUDFLARE_ZONE_ID") or "").strip()


def configured() -> bool:
    return bool(_token() and _zone())


def target(publish_domain: str) -> str:
    """The hostname a customer's CNAME points at."""
    return ((os.environ.get("CUSTOM_DOMAIN_TARGET") or "").strip().lower()
            or "connect." + publish_domain)


def max_hostnames() -> int:
    try:
        return max(0, int(os.environ.get("CUSTOM_DOMAIN_MAX") or 100))
    except ValueError:
        return 100


def _call(method: str, path: str, **kw) -> dict:
    try:
        r = requests.request(method, API + path, timeout=TIMEOUT, headers={
            "Authorization": "Bearer " + _token(), "Content-Type": "application/json"}, **kw)
    except requests.RequestException as e:
        raise CloudflareError("Could not reach Cloudflare - try again in a minute.") from e
    try:
        data = r.json()
    except ValueError:
        data = {}
    if not r.ok or not data.get("success", False):
        errors = "; ".join(str(e.get("message") or e) for e in (data.get("errors") or []))
        raise CloudflareError(errors or "Cloudflare answered %d." % r.status_code)
    return data


# ---- custom hostnames ------------------------------------------------------
def create(hostname: str) -> dict:
    return _call("POST", "/zones/%s/custom_hostnames" % _zone(), json={
        "hostname": hostname,
        # HTTP validation: Cloudflare proves control and issues the
        # certificate itself once the CNAME points here - no TXT record
        # for the customer to copy in the usual case.
        "ssl": {"method": "http", "type": "dv", "settings": {"min_tls_version": "1.2"}},
    })["result"]


def get(hostname_id: str) -> dict:
    return _call("GET", "/zones/%s/custom_hostnames/%s" % (_zone(), hostname_id))["result"]


def find(hostname: str) -> dict | None:
    found = _call("GET", "/zones/%s/custom_hostnames" % _zone(),
                  params={"hostname": hostname})["result"] or []
    return next((h for h in found if h.get("hostname") == hostname), None)


def delete(hostname_id: str) -> None:
    try:
        _call("DELETE", "/zones/%s/custom_hostnames/%s" % (_zone(), hostname_id))
    except CloudflareError as e:
        if "not found" not in str(e).lower():     # already gone is gone
            raise


def summary(result: dict, publish_domain: str) -> dict:
    """What the card shows: one status word, and the DNS records still to
    add. -> {"status", "live", "records": [{type, name, value, why}], "problems"}"""
    hostname = result.get("hostname") or ""
    ssl = result.get("ssl") or {}
    host_status = result.get("status") or "pending"
    ssl_status = ssl.get("status") or "initializing"
    live = host_status == "active" and ssl_status == "active"
    records = [{"type": "CNAME", "name": hostname, "value": target(publish_domain),
                "why": "Points your domain at your site."}]
    ov = result.get("ownership_verification") or {}
    if not live and ov.get("type") == "txt" and ov.get("name"):
        records.append({"type": "TXT", "name": ov["name"], "value": ov.get("value") or "",
                        "why": "Only if it stays waiting: proves the domain is yours "
                               "before the CNAME is in place."})
    for rec in ssl.get("validation_records") or []:
        if rec.get("txt_name") and not live:
            records.append({"type": "TXT", "name": rec["txt_name"],
                            "value": rec.get("txt_value") or "",
                            "why": "Lets Cloudflare issue the HTTPS certificate."})
    problems = [str(p) for p in (result.get("verification_errors") or [])]
    problems += [str(e.get("message") or e) for e in (ssl.get("validation_errors") or [])]
    if live:
        status = "live"
    elif host_status in ("moved", "deleted", "blocked"):
        status = "error"
    elif host_status == "active":
        status = "certificate"            # domain proven; HTTPS on its way
    else:
        status = "waiting"                # waiting for the DNS record
    return {"status": status, "live": live, "host_status": host_status,
            "ssl_status": ssl_status, "records": records, "problems": problems[:3]}


# ---- what people type --------------------------------------------------------
_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")


def normalise(text: str, publish_domain: str) -> str:
    """'https://WWW.Atlas-Bakery.ma/menu' -> 'www.atlas-bakery.ma'.
    Raises ValueError, with a sentence for the person, when it is not a
    domain this can connect."""
    s = (text or "").strip().lower()
    s = re.sub(r"^[a-z][a-z0-9+.-]*://", "", s)
    s = s.split("/")[0].split("?")[0].split("#")[0].split("@")[-1]
    s = s.split(":")[0].strip(".")
    if not s:
        raise ValueError("Type a domain, like www.yourname.com.")
    try:
        s = s.encode("idna").decode("ascii")       # accents and Arabic script
    except UnicodeError:
        raise ValueError("That doesn't look like a domain.")
    labels = s.split(".")
    if (len(s) > 253 or len(labels) < 2 or not all(_LABEL.match(x) for x in labels)
            or labels[-1].isdigit()):
        raise ValueError("That doesn't look like a domain - try something like www.yourname.com.")
    if s == publish_domain or s.endswith("." + publish_domain):
        raise ValueError("That's already one of ours - your site lives there by itself.")
    if s.endswith((".localhost", ".local", ".internal", ".test", ".invalid", ".example")):
        raise ValueError("That domain can't be reached from the internet.")
    return s
