"""What an LGU account may do on its subscription plan (tiers and limits live in config.PLANS)."""
from datetime import datetime, timedelta

from flask import flash, redirect, url_for
from flask_login import current_user

from config import PLAN_FEATURES, PLANS
from models import Market, ReportExport, Subscription

FEATURE_LABELS = {k: label for k, label, _ in PLAN_FEATURES}


def plan_key(user=None):
    """The user's plan key. Admins aren't limited (treated as the top plan)."""
    user = user or current_user
    if getattr(user, "role", None) == "admin":
        return "annual"
    sub = Subscription.first(user_id=user.user_id)
    return sub.plan if sub and sub.plan in PLANS else "quarterly"


def plan(user=None):
    return PLANS[plan_key(user)]


def allows(feature, user=None):
    return feature in plan(user)["access"]


def limit(key, user=None):
    """Numeric limit for this plan, or None when unlimited."""
    return plan(user)["limits"].get(key)


def plans_with(feature):
    """Names of the plans that include a feature, e.g. 'Standard and Premium'."""
    names = [p["name"] for p in PLANS.values() if feature in p["access"]]
    return " and ".join(names) if len(names) <= 2 else ", ".join(names[:-1]) + " and " + names[-1]


def upgrade_redirect(feature, back):
    """Refuse a locked feature with a clear message pointing at the Plan page."""
    flash(f"{FEATURE_LABELS.get(feature, 'This feature')} is available on the {plans_with(feature)} "
          f"plan{'s' if ' and ' in plans_with(feature) else ''}. Upgrade on the Plan page to use it.", "warning")
    return redirect(back or url_for("lgu.subscription"))


def allowed_market_ids(user=None):
    """Markets this plan covers (the first N by name), or None for all markets."""
    n = limit("markets", user)
    if n is None:
        return None
    return {m.market_id for m in sorted(Market.all(), key=lambda m: m.market_name.lower())[:n]}


def billing_cycle_start(user=None):
    user = user or current_user
    sub = Subscription.first(user_id=user.user_id)
    if sub is None or sub.renews_at is None:
        return datetime.utcnow() - timedelta(days=30)
    now = datetime.utcnow()
    start = sub.renews_at - timedelta(days=PLANS[plan_key(user)]["days"])
    if sub.started_at and sub.started_at > start:
        start = sub.started_at
    if start > now:  # e.g. switched to a shorter plan mid-cycle: count from when this plan started
        start = min(sub.started_at or now, now) if sub.started_at and sub.started_at <= now else now - timedelta(days=PLANS[plan_key(user)]["days"])
    return start


def exports_used(user=None):
    user = user or current_user
    start = billing_cycle_start(user)
    return sum(1 for e in ReportExport.find(generated_by=user.user_id) if e.created_at and e.created_at >= start)


def exports_left(user=None):
    n = limit("exports", user)
    return None if n is None else max(0, n - exports_used(user))


def comparison_rows():
    """[(label, {plan_key: cell})] for the plan comparison table. cell: True/False or a text value."""
    rows = []
    for key, label, kind in PLAN_FEATURES:
        cells = {}
        for pk, p in PLANS.items():
            if kind == "all":
                cells[pk] = True
            elif kind == "feature":
                cells[pk] = key in p["access"]
            else:
                v = p["limits"].get(key)
                if key == "log_days":
                    cells[pk] = "Full history" if v is None else f"Last {v} days"
                else:
                    cells[pk] = "Unlimited" if v is None else f"Up to {v}"
        rows.append((key, label, cells))
    return rows
