"""
Xendit (https://www.xendit.co) payments for LGU subscriptions, using hosted Invoices.

Flow (no card data ever touches this server):
1. create_checkout() creates an invoice and returns Xendit's payment page URL.
2. The user pays there (GCash, Maya, cards, online banking...), then Xendit sends them back.
3. The payment is confirmed by asking Xendit directly (fetch_paid_details), on the return
   page, on the next visit to the subscription page, or from the invoice webhook.

Turned on by setting XENDIT_SECRET_KEY (xnd_development_... for test mode).
"""
import hmac

import requests
from flask import current_app

API = "https://api.xendit.co"
CHANNEL_LABELS = {
    "GCASH": "GCash", "PAYMAYA": "Maya", "GRABPAY": "GrabPay", "SHOPEEPAY": "ShopeePay",
    "CREDIT_CARD": "Card", "QRPH": "QR Ph", "DD_BPI": "BPI Online", "DD_UBP": "UnionBank Online",
    "DD_RCBC": "RCBC Online", "DD_CHINABANK": "Chinabank Online", "7ELEVEN": "7-Eleven", "CEBUANA": "Cebuana",
}


class XenditError(Exception):
    """Message is safe to show to the user."""


def enabled():
    """Testing only: just Xendit test keys (xnd_development_...) turn this on; live keys are ignored."""
    key = current_app.config.get("XENDIT_SECRET_KEY") or ""
    if key and not key.startswith("xnd_development_"):
        current_app.logger.warning("XENDIT_SECRET_KEY is not a test key (xnd_development_...); online payments stay off.")
        return False
    return bool(key)


def _request(method, path, **kwargs):
    try:
        resp = requests.request(method, API + path, auth=(current_app.config["XENDIT_SECRET_KEY"], ""),
                                timeout=20, **kwargs)
    except requests.RequestException:
        raise XenditError("Couldn't reach Xendit. Please check your connection and try again.")
    try:
        body = resp.json() if resp.content else {}
    except ValueError:
        body = {}
    if resp.status_code >= 400:
        current_app.logger.error("Xendit %s %s failed (%s): %s", method, path, resp.status_code, body)
        raise XenditError(f"Xendit refused the request: {body.get('message') or resp.status_code}")
    return body


def create_checkout(*, amount_php, item_name, description, reference, success_url, cancel_url,
                    email=None, name=None, metadata=None):
    """Returns (invoice_id, invoice_url)."""
    payload = {
        "external_id": reference,
        "amount": round(float(amount_php), 2),
        "currency": "PHP",
        "description": description,
        "invoice_duration": 86400,  # the payment page stays open for 24 hours
        "success_redirect_url": success_url,
        "failure_redirect_url": cancel_url,
        "items": [{"name": item_name, "quantity": 1, "price": round(float(amount_php), 2)}],
        "metadata": {k: str(v) for k, v in (metadata or {}).items()},
    }
    if email:
        payload["payer_email"] = email
        payload["customer"] = {"email": email, **({"given_names": name} if name else {})}
    methods = [m.strip().upper() for m in (current_app.config.get("XENDIT_METHODS") or "").split(",") if m.strip()]
    if methods:
        payload["payment_methods"] = methods  # otherwise every method enabled on the Xendit account
    data = _request("POST", "/v2/invoices", json=payload)
    return data["id"], data["invoice_url"]


def fetch_paid_details(invoice_id):
    """None while unpaid; otherwise {"method", "label", "last4", "payment_id"}."""
    data = _request("GET", f"/v2/invoices/{invoice_id}")
    if data.get("status") not in ("PAID", "SETTLED"):
        return None
    channel = (data.get("payment_channel") or data.get("payment_method") or "").upper()
    return {
        "method": channel.lower() or None,
        "label": CHANNEL_LABELS.get(channel, channel.replace("_", " ").title() or "Xendit"),
        "last4": None,
        "payment_id": data.get("payment_id") or data.get("id"),
    }


def verify_webhook(token):
    """Xendit sends the account's Callback Verification Token in the x-callback-token header."""
    expected = current_app.config.get("XENDIT_CALLBACK_TOKEN")
    return bool(expected and token and hmac.compare_digest(token, expected))
