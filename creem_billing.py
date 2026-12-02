"""Creem - the payment provider, as merchant of record.

Creem is legally the seller: it takes the payment, charges and remits
VAT / sales tax, handles chargebacks, and pays out. It replaced Kelviq
(kelviq_billing.py), which stays in the code as a fallback with Paddle;
app.py uses Creem first whenever it is configured.

HOW AN ACCOUNT IS LINKED
Creem picks its own customer ids (cust_...), so the checkout carries
this app's user id twice: as `request_id` and as `metadata.user_id`.
Creem copies checkout metadata onto the subscription, so every
subscription.* event carries it. As a second key, the account remembers
creem_subscription_id and creem_customer_id from the first event, and
the webhook falls back to matching those.

Docs: https://docs.creem.io (API reference, webhooks).

CONFIGURATION
    CREEM_API_KEY          server key (x-api-key header)
    CREEM_PRODUCT_PRO      product id of the Pro subscription (prod_...)
    CREEM_WEBHOOK_SECRET   signing secret of the webhook endpoint
    CREEM_ENV              "production" (default) or "test"
    CREEM_API_BASE         optional override of the API base URL

Test mode and live mode are separate, with separate keys and products.
The webhook endpoint to register in Creem is
    https://<your domain>/api/billing/creem/webhook
"""
import hashlib
import hmac
import os

import requests


# Read at call time, never at import - see paddle_billing.py for why.
def _env(name, default=""):
    return (os.environ.get(name) or default).strip()


def api_key():
    return _env("CREEM_API_KEY")


def product_id():
    return _env("CREEM_PRODUCT_PRO")


def webhook_secret():
    return _env("CREEM_WEBHOOK_SECRET")


def environment():
    """Production unless test mode is asked for by name, or the key is a
    test key (which only works against the test API anyway)."""
    if _env("CREEM_ENV").lower() in ("test", "sandbox"):
        return "test"
    if api_key().startswith("creem_test_"):
        return "test"
    return "production"


def api_base():
    override = _env("CREEM_API_BASE")
    if override:
        return override.rstrip("/")
    return ("https://api.creem.io/v1" if environment() == "production"
            else "https://test-api.creem.io/v1")


def configured():
    """Can a checkout be started? A key and a product to sell."""
    return bool(api_key() and product_id())


def webhook_ready():
    return bool(webhook_secret())


def config_problem():
    """One sentence for whoever runs the server, or "" when all is set."""
    missing = [name for name, value in (
        ("CREEM_API_KEY", api_key()),
        ("CREEM_PRODUCT_PRO", product_id()),
        ("CREEM_WEBHOOK_SECRET", webhook_secret()),
    ) if not value]
    if missing:
        return "Creem is missing " + ", ".join(missing) + "."
    return ""


# Statuses in which the customer has Pro. "scheduled_cancel" is a
# subscription that stops at the end of the period it has been paid for.
ACTIVE_STATUSES = {"active", "trialing", "past_due", "scheduled_cancel"}


def _headers():
    return {"x-api-key": api_key(),
            "Content-Type": "application/json",
            "Accept": "application/json"}


def _call(method, path, body=None, params=None, timeout=20):
    """-> (json, error, code). error is a sentence, never an exception;
    code is Creem's machine-readable error code when it sent one."""
    try:
        r = requests.request(method, api_base() + path, json=body,
                             params=params, headers=_headers(), timeout=timeout)
    except requests.RequestException as e:
        return None, "Creem could not be reached (%s)." % e.__class__.__name__, "unreachable"
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code >= 400:
        detail, code = "", ""
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                detail = err.get("message") or ""
                code = str(err.get("code") or "")
            else:
                detail = (data.get("message") or err or data.get("detail") or "")
                code = str(data.get("code") or "")
            if isinstance(detail, (list, dict)):
                detail = str(detail)
        return None, "Creem answered %s%s" % (
            r.status_code, (": " + str(detail)) if detail else "."), (code or str(r.status_code))
    return data if isinstance(data, dict) else {}, None, ""


def _post(path, body):
    """-> (json, error)."""
    data, err, _code = _call("POST", path, body)
    return data, err


def create_checkout(user_id, email, success_url):
    """-> (checkout_url, error). Creem has no cancel URL: closing its
    checkout page simply leaves the person where they were."""
    body = {
        "product_id": product_id(),
        "request_id": str(user_id),
        "success_url": success_url,
        "metadata": {"user_id": str(user_id)},
    }
    if email:
        body["customer"] = {"email": email}
    data, err = _post("/checkouts", body)
    if err:
        return None, err
    url = data.get("checkout_url")
    if not url:
        return None, "Creem did not return a checkout link."
    return url, None


def cancel_subscription(sub_id, immediately=False):
    """-> (state, error). Creem answers with the subscription itself."""
    data, err = _post("/subscriptions/%s/cancel" % sub_id, {
        "mode": "immediate" if immediately else "scheduled",
        "onExecute": "cancel",
    })
    if err:
        return None, err
    return subscription_state(data), None


def resume_subscription(sub_id):
    """Undo a scheduled cancellation. -> (state, error)."""
    data, err = _post("/subscriptions/%s/resume" % sub_id, {})
    if err:
        return None, err
    return subscription_state(data), None


def portal_session(customer_id):
    """-> (url, error). customer_id is Creem's (cust_...)."""
    data, err = _post("/customers/billing", {"customer_id": str(customer_id)})
    if err:
        return None, err
    url = data.get("customer_portal_link")
    if not url:
        return None, "Creem did not return a portal link."
    return url, None


def verify_webhook(raw_body, signature):
    """Creem signs the raw body with HMAC-SHA256 and the endpoint's
    secret, hex, in the creem-signature header. -> (ok, reason).
    Fails closed. Several secrets may be configured (commas or spaces),
    for rotation or for two endpoints pointing here."""
    secrets = [s for s in webhook_secret().replace(",", " ").split() if s]
    if not secrets:
        return False, "no webhook secret configured"
    signature = (signature or "").strip()
    if not signature:
        return False, "missing signature header"
    body = raw_body if isinstance(raw_body, bytes) else str(raw_body).encode()
    for s in secrets:
        expected = hmac.new(s.encode(), body, hashlib.sha256).hexdigest()
        if hmac.compare_digest(signature, expected):
            return True, ""
    return False, "signature mismatch"


def _id_of(value):
    """Creem sends a related object either expanded or as its id."""
    if isinstance(value, dict):
        return str(value.get("id") or "")
    return str(value or "")


def _iso(value):
    """A timestamp as ISO 8601. Creem's event created_at is epoch
    milliseconds; app.py orders events by this, and a number read as
    text would sort wrongly."""
    if value in (None, ""):
        return ""
    if isinstance(value, (int, float)) or str(value).isdigit():
        from datetime import datetime, timezone
        n = float(value)
        if n > 1e12:          # milliseconds
            n /= 1000.0
        return datetime.fromtimestamp(n, timezone.utc).isoformat()
    return str(value)


def subscription_state(obj, occurred_at=""):
    """A Creem subscription object -> the fields app.py stores."""
    obj = obj or {}
    status = str(obj.get("status") or "").lower()
    metadata = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
    end = obj.get("current_period_end_date")
    future_end = False
    if end:
        try:
            from datetime import datetime, timezone
            future_end = datetime.fromisoformat(
                str(end).replace("Z", "+00:00")) > datetime.now(timezone.utc)
        except ValueError:
            future_end = False
    # A "canceled" subscription whose paid period is still running keeps
    # Pro until it ends; subscription.expired follows.
    active = status in ACTIVE_STATUSES or (status == "canceled" and future_end)
    return {
        "user_id": str(metadata.get("user_id") or ""),
        "subscription_id": obj.get("id"),
        "customer_id": _id_of(obj.get("customer")),
        "status": status,
        "active": active,
        "cancel_at_period_end": bool(active and (status == "scheduled_cancel"
                                                 or status == "canceled")),
        "current_period_end": end,
        "occurred_at": _iso(occurred_at or obj.get("updated_at")),
    }


def parse_event(payload):
    """subscription.* and checkout.completed -> subscription_state() +
    event_type; anything else -> None."""
    event_type = str(payload.get("eventType") or "")
    obj = payload.get("object") or {}
    created = payload.get("created_at") or ""
    if event_type == "checkout.completed":
        sub = obj.get("subscription")
        if not isinstance(sub, dict):
            return None
        state = subscription_state(sub, created)
        metadata = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
        state["user_id"] = (state["user_id"] or str(metadata.get("user_id") or "")
                            or str(obj.get("request_id") or ""))
        state["customer_id"] = state["customer_id"] or _id_of(obj.get("customer"))
    elif event_type.startswith("subscription."):
        if event_type == "subscription.expired":
            # Fires up to a day after the period ends without changing the
            # status; the paid period is over, so Pro ends.
            obj = dict(obj, status="expired")
        state = subscription_state(obj, created)
    else:
        return None
    state["event_type"] = event_type
    return state


def parse_payment(payload):
    """subscription.paid -> the dashboard's payment record, or None.
    (checkout.completed for a subscription is followed by subscription.paid
    for the same transaction, so only that one is booked.)"""
    if payload.get("eventType") != "subscription.paid":
        return None
    obj = payload.get("object") or {}
    txn = obj.get("last_transaction") if isinstance(obj.get("last_transaction"), dict) else {}
    metadata = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
    customer = obj.get("customer") if isinstance(obj.get("customer"), dict) else {}
    gross = txn.get("amount_paid")
    if not isinstance(gross, (int, float)):
        gross = txn.get("amount") if isinstance(txn.get("amount"), (int, float)) else 0
    return {
        "txn_id": str(txn.get("id") or obj.get("last_transaction_id") or payload.get("id") or ""),
        "user_id": str(metadata.get("user_id") or ""),
        "customer_id": _id_of(obj.get("customer")),
        "subscription_id": obj.get("id") or "",
        "occurred_at": _iso(payload.get("created_at")),
        "email": customer.get("email") or "",
        "currency": str(txn.get("currency") or "USD").upper(),
        # Integers in minor units already.
        "gross": int(gross),
        # A merchant of record's fee is not on the transaction; it shows
        # in the payout. Recorded as unknown (0), earnings as the gross.
        "fee": 0,
        "earnings": int(gross),
        "current_period_end": obj.get("current_period_end_date"),
        "created": _iso(txn.get("created_at") or payload.get("created_at")),
    }


# ----------------------------------------------------------------------
# AI generation: Creem's content moderation and Customer Credits.
#
# Creem requires, for AI image and video products, that every generation
# is (1) screened by its Moderation API and (2) paid for from the
# buyer's "generation" credit wallet, which Creem fills when they buy a
# product with a customerCredits feature (Pro grants a batch each
# renewal). The debit carries the moderation id, so Creem can see that
# nothing was generated without a check.
# ----------------------------------------------------------------------
GENERATION_WALLET = "generation"

_wallets = {}          # customer id -> generation account id (cca_...)


def moderate(prompt, external_id=""):
    """Screen a generation request. -> (moderation_id, None) when it may
    go ahead, else (None, (reason, kind)) where kind is "blocked" (the
    request is refused) or "error" (the check could not be made).

    Fails closed: no answer is a refusal, and "flag" is treated like
    "deny", as Creem's go-live checklist requires."""
    body = {"prompt": (prompt or "").strip()[:20000]}
    if external_id:
        body["external_id"] = str(external_id)[:200]
    data, err, _code = _call("POST", "/moderation/prompt", body, timeout=15)
    if err:
        return None, (err, "error")
    decision = str(data.get("decision") or "").lower()
    if decision != "allow" or not data.get("id"):
        return None, ("decision: %s" % (decision or "none"), "blocked")
    return str(data["id"]), None


def generation_wallet(customer_id):
    """The customer's generation wallet id, or None when they have none
    yet (Creem creates it on their first purchase). -> (id, error)."""
    if not customer_id:
        return None, None
    if customer_id in _wallets:
        return _wallets[customer_id], None
    data, err, _code = _call("GET", "/customer-credits/accounts",
                             params={"customer_id": customer_id, "limit": 100})
    if err:
        return None, err
    items = data.get("items") or data.get("data") or data.get("accounts") or []
    for acc in items if isinstance(items, list) else []:
        if (str(acc.get("name") or "").lower() == GENERATION_WALLET
                and str(acc.get("status") or "active") == "active"):
            _wallets[customer_id] = acc.get("id")
            return acc.get("id"), None
    return None, None


def _amount(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def wallet_balance(account_id):
    """-> (credits, error)."""
    data, err, _code = _call("GET", "/customer-credits/accounts/%s/balance" % account_id)
    if err:
        return None, err
    return _amount(data.get("balance")), None


def debit(account_id, amount, reference, moderation_id):
    """Spend credits for one generation. -> (transaction_id, error, code).
    code "insufficient_balance" means they have run out. The reference
    doubles as the idempotency key, so a retried request never charges
    twice."""
    data, err, code = _call("POST", "/customer-credits/accounts/%s/debit" % account_id, {
        "amount": str(int(amount)),
        "reference": reference,
        "idempotency_key": reference,
        "moderation_id": moderation_id,
    })
    if err:
        return None, err, code
    return str(data.get("id") or ""), None, ""


def reverse(transaction_id):
    """Give back a debit whose generation did not happen. -> error or None."""
    if not transaction_id:
        return None
    _data, err, _code = _call("POST", "/customer-credits/transactions/%s/reverse"
                              % transaction_id, {})
    return err
