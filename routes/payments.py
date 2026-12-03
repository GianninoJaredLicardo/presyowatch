"""Payment webhooks (Xendit, PayMongo): confirm payments even if the user closes the browser before returning."""
from flask import Blueprint, current_app, request

from models import Payment
from utils import paymongo
from utils.csrf import csrf_exempt

bp = Blueprint("payments", __name__)


@bp.route("/paymongo/webhook", methods=["POST"])
@csrf_exempt
def paymongo_webhook():
    if not paymongo.verify_webhook(request.get_data(), request.headers.get("Paymongo-Signature")):
        return {"error": "invalid signature"}, 401

    attrs = ((request.get_json(silent=True) or {}).get("data") or {}).get("attributes") or {}
    if attrs.get("type") == "checkout_session.payment.paid":
        checkout_id = (attrs.get("data") or {}).get("id")
        payment = Payment.first(checkout_id=checkout_id) if checkout_id else None
        if payment:
            from routes.lgu import finalize_payment
            try:
                finalize_payment(payment)  # re-checks with PayMongo; never trusts the event body alone
            except paymongo.PayMongoError:
                current_app.logger.exception("PayMongo webhook: could not confirm checkout %s", checkout_id)
                return {"error": "retry later"}, 500  # PayMongo retries failed deliveries
    return {"received": True}, 200


@bp.route("/xendit/webhook", methods=["POST"])
@csrf_exempt
def xendit_webhook():
    """Xendit invoice callback. Set its URL in Xendit → Settings → Webhooks → Invoices paid."""
    from utils import xendit
    if not xendit.verify_webhook(request.headers.get("x-callback-token")):
        return {"error": "invalid callback token"}, 401
    body = request.get_json(silent=True) or {}
    invoice_id = body.get("id")
    payment = Payment.first(checkout_id=invoice_id) if invoice_id else None
    if payment and body.get("status") in ("PAID", "SETTLED"):
        from routes.lgu import finalize_payment
        try:
            finalize_payment(payment)  # re-checks with Xendit; never trusts the callback body alone
        except xendit.XenditError:
            current_app.logger.exception("Xendit webhook: could not confirm invoice %s", invoice_id)
            return {"error": "retry later"}, 500  # Xendit retries failed callbacks
    return {"received": True}, 200


# ---- simulated QR payment (test checkout, no real money) ------------------------------------
@bp.route("/sim/<token>", methods=["GET", "POST"])
def sim_pay(token):
    """Opened by scanning a test-payment QR (LGU subscription or vendor badge fee). No login needed on the phone."""
    from flask import render_template
    from config import PLANS
    from models import User
    from routes.lgu import complete_sim_payment, sim_expired
    if len(token) < 16:
        return render_template("sim_pay.html", state="invalid"), 404
    payment = Payment.first(sim_token=token)
    if payment is None or payment.provider != "simulated":
        return render_template("sim_pay.html", state="invalid"), 404
    payer = User.get(payment.user_id)
    if payment.purpose == "vendor_badge":
        name = (payer.business_name or payer.full_name) if payer else "Vendor"
        item, kind = "Verified badge (one-time fee)", "Verification fee"
    else:
        name = (payer.org_name or payer.full_name) if payer else "LGU"
        plan = PLANS.get(payment.plan, {})
        item = f"{plan.get('name', '')} Plan ({plan.get('days', '')} days)"
        kind = "Renewal" if payment.purpose == "renew" else "Plan change"
    ctx = {"payment": payment, "office": name, "item": item, "kind": kind}
    if request.method == "POST" and payment.status == "pending":
        if complete_sim_payment(payment):
            return render_template("sim_pay.html", state="paid", just_paid=True, **ctx)
    if payment.status == "paid":
        return render_template("sim_pay.html", state="paid", **ctx)
    if payment.status == "cancelled":
        return render_template("sim_pay.html", state="cancelled", **ctx)
    if sim_expired(payment):
        return render_template("sim_pay.html", state="expired", **ctx)
    return render_template("sim_pay.html", state="pending", **ctx)
