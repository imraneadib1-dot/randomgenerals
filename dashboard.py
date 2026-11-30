"""The owner's dashboard: visitors, money, and requests.

    from dashboard import collect
    collect()          # one plain dict, everything the page shows

HOW THIS DIFFERS FROM stats.py

stats.py answers "what is in the database" and is careful to derive
every figure from rows the app wrote anyway. It says so in its own
docstring, and it names its blind spot: it cannot see anyone who did not
type. Someone who opened the site, read the landing page and left was
invisible.

That blind spot is exactly what was asked for here, so this module is
backed by three things stats.py did not have: a visit counter
(db.record_visit, called from app.py on every page load), a per-day
user counter (db.visitor_days), and a payments table (written by the
Paddle webhook).

VISITORS AND USERS ARE NOT THE SAME NUMBER

They are counted from different identifiers on purpose, and the page
shows both because each one is wrong in the way the other is right:

    visitors   a salted hash of address and browser, and the salt is
               destroyed nightly. Counts everybody who arrived, cannot
               follow anyone past midnight, and cannot tell a first
               visit from a hundredth. One office is one visitor.
    users      the session id the app already mints for credits and
               threads. Survives midnight, so this is the only figure
               here that can say new or returning - and it starts
               counting a person on their SECOND page load, because the
               first is where a cookie-less crawler and a real arrival
               look identical.

Neither stores anything about a person that the app was not already
storing to do its job - see the site_visitors and visitor_days comments
in db.py.

WHY MONEY IS NOT ONE NUMBER

Three different numbers get called revenue and only one of them is
income:

    gross     what customers were charged, tax included
    fee       Paddle's cut, plus payment processing
    earnings  what actually reaches the balance

The dashboard leads with earnings. Leading with gross would overstate
what the site makes by roughly Paddle's margin, and it is the figure
people quote at themselves right up until the first payout arrives
smaller than expected.

And they are grouped by currency, never summed across them. Paddle
charges in the customer's own currency; adding EUR to USD produces a
number that is not an amount of money.
"""
import datetime

import db
import realusers
from agents import router as agent_router


def _money(minor, currency="USD"):
    """Minor units -> a string a person can read. 199 -> '$1.99'."""
    symbol = {"USD": "$", "EUR": "€", "GBP": "£"}.get(currency, "")
    return "%s%.2f%s" % (symbol, (minor or 0) / 100.0,
                         "" if symbol else " " + currency)


def _billing_health():
    """Can this site take money right now? Creem is the processor now;
    Kelviq, then Paddle, are checked only where Creem is not set up."""
    try:
        import creem_billing
        if creem_billing.configured():
            problem = creem_billing.config_problem()
            env = creem_billing.environment()
            if problem:
                return {"ok": False, "provider": "Creem", "environment": env, "detail": problem}
            if env != "production":
                return {"ok": False, "provider": "Creem", "environment": env,
                        "detail": "Running against Creem test mode: no real money can arrive."}
            return {"ok": True, "provider": "Creem", "environment": env,
                    "detail": "Creem is set up for real payments."}
    except ImportError:
        pass
    try:
        import kelviq_billing
        if kelviq_billing.configured():
            problem = kelviq_billing.config_problem()
            env = kelviq_billing.environment()
            if problem:
                return {"ok": False, "provider": "Kelviq", "environment": env, "detail": problem}
            if not kelviq_billing.webhook_ready():
                return {"ok": False, "provider": "Kelviq", "environment": env,
                        "detail": "No webhook secret, so payments would succeed "
                                  "without anyone being upgraded."}
            if env != "production":
                return {"ok": False, "provider": "Kelviq", "environment": env,
                        "detail": "Running against the Kelviq sandbox: no real money can arrive."}
            return {"ok": True, "provider": "Kelviq", "environment": env,
                    "detail": "Kelviq is set up for real payments."}
    except ImportError:
        pass
    return _paddle_health()


def _paddle_health():
    """Can this site actually take money right now?

    On the dashboard because it is the question the numbers cannot
    answer. PADDLE_ENV was set to "pro" here for a while - every
    credential correct, every check passing, and checkout failing for
    everybody. A revenue chart reading zero looks identical whether
    nobody wanted to pay or nobody was able to.
    """
    try:
        import paddle_billing
    except ImportError:
        return {"ok": False, "detail": "Paddle support is not installed."}

    problem = paddle_billing.config_problem()
    if problem:
        return {"ok": False, "environment": paddle_billing.environment(),
                "detail": problem}
    if not paddle_billing.webhook_ready():
        return {"ok": False, "environment": paddle_billing.environment(),
                "detail": "No webhook secret, so payments would succeed "
                          "without anyone being upgraded."}
    if paddle_billing.environment() != "production":
        return {"ok": False, "environment": paddle_billing.environment(),
                "detail": "Running against Paddle's sandbox. Payments are "
                          "fake and no real money can arrive."}
    return {"ok": True, "environment": "production",
            "detail": "Configured for real payments."}


# Past this many days a bar per day stops being a chart and starts being
# a texture. Weeks keep the same shape readable for years.
BUCKET_AFTER_DAYS = 120


def _bucket(rows, keys):
    """Group daily rows into weeks, summing `keys`. -> the same shape.

    Only used once a range outgrows a bar per day. The label is the
    week's first day, so the axis still reads as dates rather than
    "week 34".
    """
    import datetime as _dt
    out = []
    current = None
    for row in rows:
        d = _dt.date.fromisoformat(row["day"])
        # Monday of that week, so buckets line up across every series.
        start = (d - _dt.timedelta(days=d.weekday())).isoformat()
        if current is None or current["day"] != start:
            current = {"day": start}
            for k in keys:
                current[k] = 0
            # Any day in the week having been counted makes the week
            # counted - a partial week is still real data.
            current["counted"] = False
            out.append(current)
        for k in keys:
            current[k] += row.get(k, 0)
        if row.get("counted"):
            current["counted"] = True
    return out


def _day_series(rows, start, n):
    """{day: value} -> [{"day", "value"}] for n days from start, zeros filled."""
    out = []
    for i in range(n):
        d = (start + datetime.timedelta(days=i)).isoformat()
        out.append({"day": d, "value": rows.get(d, 0)})
    return out


def _accounts(since, span_days, pro_price):
    """Signups, plans and subscription income, from the users table."""
    conn = db._connect()
    today_d = datetime.datetime.now(datetime.timezone.utc).date()
    start = datetime.date.fromisoformat(since) if since else (
        today_d - datetime.timedelta(days=span_days - 1))
    rows = dict(conn.execute(
        "select substr(created,1,10) d, count(*) from users "
        "where substr(created,1,10) >= ? group by d", (start.isoformat(),)).fetchall())
    series = _day_series(rows, start, span_days)
    if span_days > BUCKET_AFTER_DAYS:
        weekly = _bucket([{"day": r["day"], "signups": r["value"], "counted": True}
                          for r in series], ("signups",))
        series = [{"day": r["day"], "value": r["signups"]} for r in weekly]
    plans = dict(conn.execute(
        "select coalesce(nullif(plan, ''), 'free'), count(*) from users group by 1").fetchall())
    active = conn.execute(
        "select count(*) from users where plan = 'pro' and "
        "coalesce(subscription_status, '') in ('active', 'trialing', 'past_due')").fetchone()[0]
    total = sum(plans.values())
    recent = [{"email": r[0], "plan": r[1] or "free",
               "created": (r[2] or "")[:16].replace("T", " ")}
              for r in conn.execute("select email, plan, created from users "
                                    "order by created desc limit 8").fetchall()]
    return {
        "total": total,
        "free": plans.get("free", 0),
        "pro": plans.get("pro", 0),
        "paying": active,
        "conversion": round(100.0 * plans.get("pro", 0) / total, 1) if total else 0.0,
        "mrr_text": "$%.2f" % (active * pro_price),
        "pro_price_text": "$%.2f" % pro_price,
        "signups_today": rows.get(today_d.isoformat(), 0),
        "signups_window": sum(r["value"] for r in series),
        "series": series,
        "peak": max([r["value"] for r in series] or [0]) or 1,
        "recent": recent,
    }


def _models3d(since):
    """3D models: how many, how they ended, how long they took."""
    conn = db._connect()
    try:
        rows = conn.execute("select status, source, created, updated from model_jobs").fetchall()
    except Exception:                                  # noqa: BLE001 - table not there yet
        rows = []
    try:
        import model3d
        resting = model3d.resting_for()
        engine = {
            "name": model3d.DISPLAY_NAME,
            "available": model3d.available(),
            "resting": resting,
            "message": model3d.rest_message(resting) if resting else "",
            "providers": [p.name for p in model3d.configured_chain()],
            "blend": model3d.blend_available(),
        }
    except Exception:                                  # noqa: BLE001
        engine = {"name": "relo 1.0", "available": False, "resting": 0, "message": "",
                  "providers": [], "blend": False}
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    start_ts = (datetime.datetime.fromisoformat(since + "T00:00:00+00:00").timestamp()
                if since else 0)
    window = [r for r in rows if r[2] >= start_ts]
    done = [r for r in window if r[0] == "done"]
    failed = [r for r in window if r[0] == "failed"]
    times = sorted(r[3] - r[2] for r in done)

    def day(ts):
        return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).date().isoformat()
    return {
        "engine": engine,
        "total": len(rows),
        "today": sum(1 for r in rows if day(r[2]) == today),
        "window": len(window),
        "done": len(done),
        "failed": len(failed),
        "running": sum(1 for r in rows if r[0] in ("queued", "running")),
        "success_rate": (round(100.0 * len(done) / (len(done) + len(failed)))
                         if (done or failed) else None),
        "median_seconds": round(times[len(times) // 2]) if times else None,
        "from_picture": sum(1 for r in window if r[1] == "image"),
        "from_text": sum(1 for r in window if r[1] == "text"),
    }


def _dir_bytes(path):
    import os
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def _human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%.0f %s" if unit in ("B", "KB") else "%.1f %s") % (n, unit)
        n /= 1024.0


_STARTED = datetime.datetime.now(datetime.timezone.utc)


def _system():
    """Is the box healthy: disk, database, stored files, and the paid or
    rationed things the app leans on."""
    import os
    import shutil as _sh
    disk = _sh.disk_usage(".")
    db_path = os.environ.get("DB_PATH") or "app.db"
    out = {
        "disk_free": _human(disk.free),
        "disk_used_pct": round(100.0 * disk.used / disk.total) if disk.total else 0,
        "db_size": _human(os.path.getsize(db_path)) if os.path.exists(db_path) else "-",
        "uploads": _human(_dir_bytes(os.path.join("static", "uploads"))),
        "generated": _human(_dir_bytes(os.path.join("static", "generated"))),
        "models3d": _human(_dir_bytes(os.path.join("static", "models3d"))),
        "uptime_hours": round((datetime.datetime.now(datetime.timezone.utc) - _STARTED)
                              .total_seconds() / 3600, 1),
        "spend": [],
        "browser_tabs": None,
    }
    try:
        import anthropic_api
        if anthropic_api.configured():
            out["spend"].append({"name": "pip 2", "spent": round(anthropic_api.spent_today(), 2),
                                 "cap": round(anthropic_api.daily_ceiling(), 2)})
    except Exception:                                  # noqa: BLE001
        pass
    try:
        import model3d
        if "fal" in [p.name for p in model3d.configured_chain()]:
            spent = model3d._fal_spend["usd"] if model3d._fal_spend["day"] == model3d._today() else 0
            out["spend"].append({"name": "relo 1.0 (paid GPU)", "spent": round(spent, 2),
                                 "cap": model3d.FAL_DAILY_USD})
    except Exception:                                  # noqa: BLE001
        pass
    try:
        import livebrowser
        if livebrowser.available():
            out["browser_tabs"] = len(livebrowser._engine.sessions)
    except Exception:                                  # noqa: BLE001
        pass
    for item in out["spend"]:
        item["pct"] = min(100, round(100.0 * item["spent"] / item["cap"])) if item["cap"] else 0
    return out


def collect(days=None, since=None, pro_price=3.99):
    """Everything the dashboard shows, as one plain dict.

    Defaults to EVERYTHING SINCE LAUNCH rather than a rolling window.
    "How is it going" is a question about the whole life of the thing,
    and a 30-day window silently drops the beginning of it - which on a
    product this age was most of it.
    """
    launch = db.launch_day()
    visits_began = db.first_visit_day()
    if since is None and days is None:
        since = launch

    visits = db.visit_totals()
    requests_ = db.request_totals()
    payments = db.payment_totals()

    # Presentation is done here rather than in the template because the
    # same figures go out over /api/dashboard, and a caller reading the
    # JSON should not have to re-derive "what did this actually earn".
    money = []
    for currency, row in sorted(payments["by_currency"].items()):
        money.append({
            "currency": currency,
            "payments": row["count"],
            "gross": row["gross"],
            "fee": row["fee"],
            "earnings": row["earnings"],
            "gross_text": _money(row["gross"], currency),
            "fee_text": _money(row["fee"], currency),
            "earnings_text": _money(row["earnings"], currency),
        })

    # The headline figure. Only meaningful when there is one currency;
    # with several, the table below it is the honest answer and this
    # says so rather than adding them together.
    if len(money) == 1:
        headline = money[0]["earnings_text"]
    elif not money:
        headline = _money(0)
    else:
        headline = "%d currencies" % len(money)

    visit_days = db.visit_series(days, since=since)
    request_days = db.request_series(days, since=since)
    payment_days = db.payment_series(days, since=since)

    # The real span, after db._span() resolved whichever of days/since
    # was given. Everything below reports this rather than the argument.
    span_days = len(visit_days)
    bucketed = span_days > BUCKET_AFTER_DAYS
    if bucketed:
        visit_days = _bucket(visit_days, ("views", "visitors"))
        request_days = _bucket(request_days, ("messages", "credits"))
        payment_days = _bucket(payment_days, ("payments", "earnings"))

    # Asked for at the right granularity rather than passed through
    # _bucket() like the rest, because people are not a quantity that
    # adds up. Somebody who came Monday and Thursday is two daily users
    # and ONE weekly one, so a week has to be counted as a week in SQL -
    # summing its days would report that person twice.
    user_days = db.daily_user_series(days, since=since,
                                     bucket="week" if bucketed else "day")
    users_now = db.daily_user_totals()
    # Averaged over the buckets that have data behind them, not over the
    # whole span: dividing by days that were never counted would drag
    # the figure toward zero and call it a quiet week.
    live = [r for r in user_days if r["counted"]]
    average = round(sum(r["users"] for r in live) / len(live), 1) if live else 0

    # Peak values, so the template can scale bars without doing
    # arithmetic in Jinja. A zero max would divide by zero in the
    # template, so it floors at 1 - a flat empty chart, which is the
    # truth when nothing has happened yet.
    def peak(rows, key):
        return max([r[key] for r in rows] or [0]) or 1

    subs = dict(db._connect().execute(
        "select coalesce(nullif(subscription_status,''),'none'), count(*) "
        "from users group by 1").fetchall())

    return {
        "generated": datetime.datetime.now(
            datetime.timezone.utc).replace(microsecond=0).isoformat(),
        "days": span_days,
        # The day the product started, and the day it started counting
        # visitors - which are not the same day, and the gap between
        # them is a period no visitor figure can describe.
        "launch": launch,
        "since": since or (visit_days[0]["day"] if visit_days else None),
        "visits_began": visits_began,
        "bucket": "week" if bucketed else "day",
        "visitors": {
            "today": visits["visitors_today"],
            "views_today": visits["views_today"],
            "views_total": visits["views_total"],
            # Distinct browsers ever, counted from the session id rather
            # than the nightly hash - see the visitors_seen table.
            "all_time": db.visitors_all_time(),
            "series": visit_days,
            "peak_views": peak(visit_days, "views"),
            "peak_visitors": peak(visit_days, "visitors"),
            "window_views": sum(r["views"] for r in visit_days),
            "top_pages": db.top_pages(days, since=since),
            # How much of the reported span actually has visitor data
            # behind it. The template needs this to caption the chart
            # honestly rather than drawing a flat line for the days
            # before counting existed.
            "counted_days": sum(1 for r in visit_days if r.get("counted")),
        },
        # REAL PEOPLE PER DAY, which the block above cannot give: its
        # daily hash is a different value for the same person tomorrow,
        # so it can count today and can never say whether today's crowd
        # is the same one as yesterday's. This counts the session
        # identity instead - stable across days, and only recorded for a
        # browser that proved it keeps the cookie. See visitor_days.
        "users": {
            "today": users_now["today"],
            "yesterday": users_now["yesterday"],
            "new_today": users_now["new"],
            "returning_today": users_now["returning"],
            "signed_in_today": users_now["signed_in"],
            "guests_today": users_now["guests"],
            # Distinct people across the whole window, not a sum of
            # days: somebody here every day is one active user.
            "active_7": users_now["active_7"],
            "active_30": users_now["active_30"],
            "began": users_now["began"],
            "days_counted": users_now["days_counted"],
            "series": user_days,
            "peak": peak(user_days, "users"),
            "average": average,
            "counted_days": sum(1 for r in user_days if r.get("counted")),
        },
        "money": {
            "headline": headline,
            "by_currency": money,
            "payments": payments["count"],
            "series": payment_days,
            "peak": peak(payment_days, "earnings"),
            "recent": [dict(p, gross_text=_money(p["gross"], p["currency"]),
                            earnings_text=_money(p["earnings"], p["currency"]))
                       for p in db.recent_payments()],
            "subscribers": subs.get("active", 0),
            "subscriptions": subs,
            "health": _billing_health(),
        },
        "requests": {
            "total": requests_["messages_total"],
            "today": requests_["messages_today"],
            "credits": requests_["credits_total"],
            "series": request_days,
            "peak": peak(request_days, "messages"),
            "window": sum(r["messages"] for r in request_days),
        },
        # What the router has watched: per channel, over the last day,
        # how often it answered, how fast, and how often it failed -
        # and what people thought of the answers. See agents/.
        "channels": agent_router.summary(24),
        "feedback": db.feedback_summary(_iso_days_ago(30)),
        "accounts": _accounts(since or (visit_days[0]["day"] if visit_days else None),
                              span_days, pro_price),
        "models3d": _models3d(since or (visit_days[0]["day"] if visit_days else None)),
        "system": _system(),
        # People who TYPED something - see realusers.py.
        "real": realusers.collect(start=(since or (visit_days[0]["day"] if visit_days else None)),
                                  days=span_days),
        "range": "all" if (since and since == launch) else str(days or span_days),
    }


def _iso_days_ago(days):
    return (datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(days=days)).replace(microsecond=0).isoformat()
