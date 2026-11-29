# -*- coding: utf-8 -*-
"""Switch on custom domains for published sites (cfsaas.py). Run once,
on the server, after Cloudflare for SaaS is enabled on the zone:

    python3 scripts/setup_custom_domains.py

It reads CLOUDFLARE_API_TOKEN and CLOUDFLARE_ZONE_ID from .env, then:
  1. checks the token can see the zone
  2. makes sure connect.<PUBLISH_DOMAIN> exists as a PROXIED CNAME to the
     tunnel (<tunnel id>.cfargotunnel.com, read from /etc/cloudflared/
     config.yml or CLOUDFLARE_TUNNEL_ID) - the address customers point at
  3. sets it as the zone's custom-hostname fallback origin, which is where
     Cloudflare sends their traffic
Safe to run again: each step leaves alone what is already right.

The tunnel must also send unknown hostnames to the app - the last
ingress rule in /etc/cloudflared/config.yml is `service: http://localhost:5001`,
not http_status:404 - or a connected domain reaches Cloudflare and stops there.
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv                                  # noqa: E402

load_dotenv()
import cfsaas                                                   # noqa: E402

PUBLISH_DOMAIN = (os.environ.get("PUBLISH_DOMAIN") or "randomgenerals.com").strip().lower()


def tunnel_id() -> str:
    tid = (os.environ.get("CLOUDFLARE_TUNNEL_ID") or "").strip()
    if tid:
        return tid
    for path in ("/etc/cloudflared/config.yml", os.path.expanduser("~/.cloudflared/config.yml"),
                 "cloudflared-config.yml"):
        try:
            m = re.search(r"^tunnel:\s*([0-9a-f-]{36})", open(path, encoding="utf-8").read(), re.M)
        except OSError:
            continue
        if m:
            return m.group(1)
    sys.exit("No tunnel id found - set CLOUDFLARE_TUNNEL_ID in .env.")


def main():
    if not cfsaas.configured():
        sys.exit("Set CLOUDFLARE_API_TOKEN and CLOUDFLARE_ZONE_ID in .env first.")
    zone = cfsaas._zone()
    name = cfsaas._call("GET", "/zones/%s" % zone)["result"]["name"]
    print("1. token works on zone %s" % name)
    if name != PUBLISH_DOMAIN:
        sys.exit("   ...but PUBLISH_DOMAIN is %s - wrong zone id?" % PUBLISH_DOMAIN)

    target = cfsaas.target(PUBLISH_DOMAIN)
    origin = "%s.cfargotunnel.com" % tunnel_id()
    found = cfsaas._call("GET", "/zones/%s/dns_records" % zone, params={"name": target})["result"]
    record = {"type": "CNAME", "name": target, "content": origin, "proxied": True, "ttl": 1,
              "comment": "Custom domains for published sites (cfsaas.py)"}
    if not found:
        cfsaas._call("POST", "/zones/%s/dns_records" % zone, json=record)
        print("2. created %s -> %s (proxied)" % (target, origin))
    elif found[0].get("content") != origin or not found[0].get("proxied"):
        cfsaas._call("PUT", "/zones/%s/dns_records/%s" % (zone, found[0]["id"]), json=record)
        print("2. fixed %s -> %s (proxied)" % (target, origin))
    else:
        print("2. %s -> %s already" % (target, origin))

    try:
        current = cfsaas._call("GET", "/zones/%s/custom_hostnames/fallback_origin" % zone)["result"]
    except cfsaas.CloudflareError:
        current = {}
    if current.get("origin") == target and current.get("status") == "active":
        print("3. fallback origin is %s (active)" % target)
    else:
        try:
            res = cfsaas._call("PUT", "/zones/%s/custom_hostnames/fallback_origin" % zone,
                               json={"origin": target})["result"]
        except cfsaas.CloudflareError as e:
            sys.exit("3. Cloudflare refused the fallback origin: %s\n   Is Cloudflare for SaaS "
                     "enabled? Dashboard > %s > SSL/TLS > Custom Hostnames." % (e, name))
        print("3. fallback origin set to %s (%s - it turns active in a minute or two)"
              % (target, res.get("status")))
    print("\nDone. Customers point a CNAME at %s." % target)


if __name__ == "__main__":
    main()
