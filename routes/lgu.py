import io
import os
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from functools import wraps

from flask import (
    Blueprint, Response, render_template, redirect, url_for, flash, request, send_file, abort, current_app
)
from flask_login import current_user

from config import PLANS, Config
from models import (
    Alert, AuditLog, BillingRecord, DtiSrp, Listing, Market, PriceReport, Product, ReportExport,
    Payment, Subscription, User,
)
from utils.helpers import get_settings, latest_srp_by_product, log_action, refresh_rules_for_product, role_required, save_settings
from utils import file_store, payment_gateway as gateway, plans
from utils.notifications import notify, notify_role
from utils.qr_generator import generate_qr_bytes, is_local_network_url, market_price_search_url, public_base_url
from utils.report_generator import build_csv_report, build_pdf_report, build_xlsx_report

bp = Blueprint("lgu", __name__)
lgu_only = role_required("lgu_staff", "admin")  # DTI staff use their own portal (routes/dti.py)

# LGU actions (vendor management, subscription). Monitoring and enforcement are the LGU's job,
# so only LGU staff may act; DTI/DA and the site admin can view the flagged list but not act on it.
LGU_ACTION_ROLES = ("lgu_staff",)


def lgu_admin_only(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated or current_user.role not in LGU_ACTION_ROLES:
            abort(403)
        return f(*args, **kwargs)
    return wrapper

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _users_for(reports):
    return {uid: User.get(uid) for uid in {r.user_id for r in reports}}


MARKET_WIDE_SOURCES = ("LGU price monitoring", "DA Bantay Presyo (prevailing retail price)")


def _open_alerts():
    """Open overpricing alerts. Spike detection is about vendors who overprice, so alerts from
    market-wide prices (DA / LGU monitoring, created before this rule) are left out."""
    return sorted(
        (a for a in Alert.all() if a.status not in ("resolved", "dismissed", None)
         and not (not a.vendor_id and a.vendor_name in MARKET_WIDE_SOURCES)),
        key=lambda a: a.created_at, reverse=True,
    )


# ---- home ---------------------------------------------------------------
@bp.route("/dashboard")
@lgu_only
def dashboard():
    open_alerts = _open_alerts()
    vendors = User.find(role="vendor")
    sub = _subscription()

    since = datetime.utcnow() - timedelta(hours=24)
    recent_reports = [r for r in PriceReport.all() if r.created_at >= since]
    events = []
    if recent_reports:
        newest = max(r.created_at for r in recent_reports)
        events.append((f"{len(recent_reports)} new price report{'s' if len(recent_reports) != 1 else ''} submitted", newest))
    for v in sorted((v for v in vendors if v.vendor_verified_at), key=lambda v: v.vendor_verified_at, reverse=True)[:2]:
        events.append((f"Vendor badge approved: {v.business_name or v.full_name}", v.vendor_verified_at))
    pending_vendors = [v for v in vendors if v.vendor_status == "pending"]
    if pending_vendors:
        events.append((
            f"New vendor registration pending: {len(pending_vendors)} vendor{'s' if len(pending_vendors) != 1 else ''}",
            max(v.created_at for v in pending_vendors),
        ))
    events.sort(key=lambda e: e[1], reverse=True)

    return render_template(
        "lgu_dashboard.html",
        plan=PLANS[sub.plan], sub=sub,
        pending_count=PriceReport.count(status="pending")
        + sum(1 for r in PriceReport.find(status="flagged") if r.needs_review),
        alert_count=len(open_alerts),
        vendor_count=len(vendors),
        verified_count=PriceReport.count(status="verified"),
        spikes=open_alerts,  
        events=events[:5],
    )


# ---- verification -----------------------------------------------------------
@bp.route("/queue")
@lgu_only
def verification_queue():
    status = request.args.get("status", "pending")
    if status not in ("all", "pending", "verified", "rejected", "flagged"):
        status = "pending"
    if status == "all":
        reports = PriceReport.all()
    elif status == "pending":  # everything still waiting for a decision, incl. auto-flagged price spikes
        reports = PriceReport.find(status="pending") + [r for r in PriceReport.find(status="flagged") if r.needs_review]
    else:
        reports = PriceReport.find(status=status)
    reports.sort(key=lambda r: r.created_at, reverse=True)
    reports = reports[:100]

    products, markets, users = Product.index(), Market.index(), _users_for(reports)
    rows = [
        (r, products[r.product_id], markets[r.market_id], users[r.user_id])
        for r in reports
        if r.product_id in products and r.market_id in markets and users.get(r.user_id)
    ]
    return render_template("verification_queue.html", rows=rows, status=status, deciders=_deciders(r for r, *_ in rows))


@bp.route("/reports/<int:report_id>")
@lgu_only
def report_detail(report_id):
    report = PriceReport.get_or_404(report_id)
    return render_template(
        "report_detail.html", report=report, product=Product.get_or_404(report.product_id),
        market=Market.get_or_404(report.market_id), reporter=User.get_or_404(report.user_id),
        alerts=Alert.find(report_id=report_id), deciders=_deciders([report]),
    )


def _notify_report_reviewed(report, status):
    """Acknowledge the shopper who reported the price (the vendor is notified separately)."""
    reporter = User.get(report.user_id)
    if reporter is None or reporter.role not in ("resident", "vendor"):
        return
    if report.vendor_id and report.vendor_id == reporter.user_id:
        return  # the vendor's own posted price: they already got the warning
    product = Product.get(report.product_id)
    item = f"{product.product_name if product else 'the item'} at ₱{float(report.price):,.2f}"
    where = f" from {report.vendor_name}" if report.vendor_name else ""
    if status == "verified":
        title, icon, tone = "Thanks! Your price report was confirmed", "circle-check", "good"
        message = (f"Your LGU confirmed your report on {item}{where}. The item is now flagged as overpriced "
                   "for shoppers and the vendor has been warned.")
    elif status == "rejected":
        title, icon, tone = "Your price report was reviewed", "circle-info", "info"
        message = f"Your LGU checked your report on {item}{where} and found no overpricing. Thank you for reporting."
    else:
        title, icon, tone = "Your price report was flagged for follow-up", "flag", "warn"
        message = f"Your LGU is following up on your report on {item}{where}."
    if report.verification_notes:
        message += f" LGU note: {report.verification_notes}"
    link = url_for("resident.dashboard") if reporter.role == "resident" else url_for("vendor.prices")
    notify(reporter.user_id, title, message, link=link, icon=icon, tone=tone)


def _report_target(report):
    """The vendor and listing a price report is about. Older reports only stored the store name."""
    vendor = User.get(report.vendor_id) if report.vendor_id else None
    if vendor is None and report.vendor_name:
        name = report.vendor_name.strip().lower()
        vendor = next((v for v in User.find(role="vendor")
                       if name in ((v.business_name or "").strip().lower(), (v.full_name or "").strip().lower())
                       and (not v.market_id or v.market_id == report.market_id)), None)
    if vendor is None or vendor.role != "vendor":
        return None, None
    listing = Listing.get(report.listing_id) if report.listing_id else None
    if listing is None or listing.vendor_id != vendor.user_id:
        listing = next((l for l in Listing.find(vendor_id=vendor.user_id) if l.product_id == report.product_id), None)
    return vendor, listing


def _srp_text(product_id, market_id=None):
    """Short '(market average ₱X)' note for messages to vendors. The market average is the basis."""
    from utils.spike_detection import get_recent_average
    market = Market.get(market_id) if market_id else None
    if not product_id or market is None:
        return ""
    avg = get_recent_average(product_id, market.city, Config.RECENT_WINDOW_DAYS)
    return f" (market average ₱{avg:,.2f})" if avg else ""


def _act_on_vendor(report, status, note):
    """What an LGU decision on a shopper's report does to the vendor. Returns a short summary, or None."""
    vendor, listing = _report_target(report)
    if vendor is None:
        return None
    by_shopper = report.user_id != vendor.user_id  # vs. the vendor's own posted price
    product = Product.get(report.product_id)
    item = listing.name if listing else (product.product_name if product else "an item")
    price = f"₱{float(report.price):,.2f}"
    lgu_note = f" LGU note: {note}" if note else ""
    link = url_for("vendor.listing_form", listing_id=listing.listing_id) if listing else "/vendor/listings"
    now = datetime.utcnow()

    if status == "approve":  # Verify queue approval: flag the item as overpriced AND warn the vendor
        if listing:
            listing.is_price_flagged = True
            listing.price_flag_reason = f"{item} at {price} is above the market price" + (f". LGU note: {note}" if note else "")
            listing.price_flagged_at = now
            listing.lgu_warning = (f"Your price for {item}, {price}, was confirmed as overpriced by your LGU"
                                   f"{_srp_text(report.product_id, report.market_id)}. Please lower it." + lgu_note)
            listing.lgu_warned_at = now
            listing.save()
        notify(vendor.user_id, f"Price warning: {item} flagged as overpriced",
               (f"Your LGU confirmed a shopper's report on your price for {item}, {price}" if by_shopper
                else f"Your LGU confirmed that your posted price for {item}, {price}, is a price spike")
               + f"{_srp_text(report.product_id, report.market_id)}. "
               + ("Shoppers now see an overpricing notice on this item. " if listing else "")
               + "Lower the price, then ask your LGU to remove the flag." + lgu_note,
               link=link, icon="triangle-exclamation", tone="bad")
        action = f"{item} flagged as overpriced and {vendor.business_name or vendor.full_name} warned"
        log_action(current_user, "listing_flagged", f"{vendor.business_name or vendor.full_name} · {item} {price} (report #{report.report_id})")
    elif status == "verified":  # spike enforcement "Warn vendor": formal price warning only
        warning = ((f"A shopper's report on your price for {item}, {price}, was verified by your LGU" if by_shopper
                    else f"Your LGU reviewed your posted price for {item}, {price}, which was detected as a price spike")
                   + f"{_srp_text(report.product_id, report.market_id)}. "
                   "Please review and adjust your price." + lgu_note)
        if listing:
            listing.lgu_warning, listing.lgu_warned_at = warning, now
            listing.save()
        notify(vendor.user_id, "Price warning from your LGU", warning, link=link, icon="triangle-exclamation", tone="bad")
        action = f"Warning sent to {vendor.business_name or vendor.full_name}"
        log_action(current_user, "vendor_warned", f"{vendor.business_name or vendor.full_name} · {item} {price} (report #{report.report_id})")
    elif status == "flagged":  # overpricing: the item is publicly flagged
        if listing:
            listing.is_price_flagged = True
            listing.price_flag_reason = f"{item} at {price} is above the market price" + (f". LGU note: {note}" if note else "")
            listing.price_flagged_at = now
            listing.save()
        notify(vendor.user_id, f"{item} was flagged for overpricing",
               f"Your LGU flagged your price for {item}, {price}, "
               + ("after a shopper's report" if by_shopper else "after it was detected as a price spike")
               + f"{_srp_text(report.product_id, report.market_id)}. "
               + ("Shoppers now see an overpricing notice on this item. " if listing else "")
               + "Lower the price, then ask your LGU to remove the flag." + lgu_note,
               link=link, icon="flag", tone="bad")
        action = f"{item} flagged for overpricing on {vendor.business_name or vendor.full_name}'s stall"
        log_action(current_user, "listing_flagged", f"{vendor.business_name or vendor.full_name} · {item} {price} (report #{report.report_id})")
    else:  # rejected: no action, just let the vendor know
        notify(vendor.user_id, f"Report on {item} dismissed" if by_shopper else f"Price on {item} reviewed",
               f"Your LGU reviewed {'a shopper' + chr(39) + 's report on ' if by_shopper else ''}your price for {item} ({price}) "
               "and found no problem. No action needed." + lgu_note,
               link="/vendor/listings", icon="circle-check", tone="good")
        action = f"{vendor.business_name or vendor.full_name} notified, no action taken"
    return action


REVIEWED = {"verified": "approved", "rejected": "rejected", "flagged": "flagged"}


def _deciders(reports):
    """{user_id: name} of the LGU staff who decided these reports."""
    ids = {r.verified_by for r in reports if not r.needs_review and r.verified_by}
    users = {i: User.get(i) for i in ids}
    return {i: (u.org_name or u.full_name) for i, u in users.items() if u}


def _review_report(report_id, status, label):
    report = PriceReport.get_or_404(report_id)
    dest = request.form.get("next", "")
    if not report.needs_review:  # already decided (e.g. a double click or a second LGU officer)
        flash(f"Report #{report_id} was already {REVIEWED.get(report.status, report.status)}. Each report is decided once.", "info")
        return redirect(dest if dest.startswith("/lgu/") else url_for("lgu.verification_queue"))
    report.status = status
    report.verified_by = current_user.user_id
    report.verified_at = datetime.utcnow()
    report.verification_notes = request.form.get("notes", "").strip()[:500] or None
    report.vendor_action = _act_on_vendor(report, "approve" if status == "verified" else status, report.verification_notes)
    report.save()
    _notify_report_reviewed(report, status)
    if status == "verified":
        refresh_rules_for_product(report.product_id)
    log_action(current_user, f"report_{status}", f"Report #{report_id}")
    flash(f"Report #{report_id} {label}." + (f" {report.vendor_action}." if report.vendor_action else ""),
          "success" if status == "verified" else "info")
    dest = request.form.get("next", "")
    return redirect(dest if dest.startswith("/lgu/") else url_for("lgu.verification_queue"))


@bp.route("/reports/<int:report_id>/verify", methods=["POST"])
@lgu_only
def verify_report(report_id):
    return _review_report(report_id, "verified", "approved")


@bp.route("/reports/<int:report_id>/reject", methods=["POST"])
@lgu_only
def reject_report(report_id):
    return _review_report(report_id, "rejected", "rejected")


@bp.route("/reports/<int:report_id>/flag", methods=["POST"])
@lgu_only
def flag_report(report_id):
    return _review_report(report_id, "flagged", "flagged for follow-up")


# ---- stats --------------------------------------------------------------------
@bp.route("/stats")
@lgu_only
def stats():
    days = request.args.get("days", 7, type=int)
    if days not in (7, 30, 90):
        days = 7
    today = date.today()
    since = today - timedelta(days=days - 1)
    prev_since = since - timedelta(days=days)

    reports = PriceReport.find(("report_date", ">=", since))
    prev_reports = PriceReport.find(("report_date", ">=", prev_since), ("report_date", "<", since))
    products, markets = Product.index(), Market.index()
    vendors = User.find(role="vendor")
    threshold = get_settings()["spike_threshold"]

    by_weekday, spikes_by_weekday = Counter(), Counter()
    for r in reports:
        by_weekday[r.report_date.weekday()] += 1
        if r.is_spike:
            spikes_by_weekday[r.report_date.weekday()] += 1

    def bars(counter):
        top = max(counter.values(), default=0) or 1
        return [{"label": WEEKDAYS[i], "value": counter.get(i, 0), "pct": round(100 * counter.get(i, 0) / top)}
                for i in range(7)]

    prices, prev_prices, categories = defaultdict(list), defaultdict(list), Counter()
    for r in reports:
        if r.product_id in products:
            prices[r.product_id].append(float(r.price))
            categories[products[r.product_id].category or "General"] += 1
    for r in prev_reports:
        prev_prices[r.product_id].append(float(r.price))

    summary = []
    for pid, vals in prices.items():
        avg = sum(vals) / len(vals)
        change = None
        if prev_prices.get(pid):
            prev_avg = sum(prev_prices[pid]) / len(prev_prices[pid])
            change = round(100 * (avg - prev_avg) / prev_avg, 1) if prev_avg else None
        summary.append({"name": products[pid].product_name, "avg": avg, "lo": min(vals), "hi": max(vals),
                        "change": change, "n": len(vals)})
    summary.sort(key=lambda s: -s["n"])

    total_cat = sum(categories.values()) or 1
    by_category = [{"name": k, "pct": round(100 * v / total_cat)} for k, v in categories.most_common(5)]

    market_counts = Counter(r.market_id for r in reports)
    vendors_per_market = Counter(v.market_id for v in vendors)
    top_total = max(market_counts.values(), default=0) or 1
    top_markets = [
        {"name": markets[mid].market_name, "reports": n, "vendors": vendors_per_market.get(mid, 0),
         "pct": round(100 * n / top_total)}
        for mid, n in market_counts.most_common(3) if mid in markets
    ]

    verified_v = sum(1 for v in vendors if v.is_verified_vendor)
    pending_v = sum(1 for v in vendors if not v.is_verified_vendor and v.vendor_status == "pending")
    badge = {"verified": verified_v, "pending": pending_v, "unverified": len(vendors) - verified_v - pending_v}
    badge_total = len(vendors) or 1

    major = sum(1 for r in reports if r.is_spike or (r.spike_percent or 0) >= threshold)
    minor = sum(1 for r in reports if not (r.is_spike or (r.spike_percent or 0) >= threshold)
                and (r.spike_percent or 0) >= 5)
    fair = len(reports) - major - minor
    n = len(reports) or 1
    compliance = {
        "fair": round(100 * fair / n), "minor": round(100 * minor / n), "major": round(100 * major / n),
        "has_data": bool(reports),
    }

    return render_template(
        "lgu_stats.html", days=days,
        totals={"reports": len(reports), "spikes": sum(1 for r in reports if r.is_spike),
                "vendors": sum(1 for v in vendors if v.is_active_flag),
                "verified": sum(1 for r in reports if r.status == "verified")},
        report_bars=bars(by_weekday), spike_bars=bars(spikes_by_weekday),
        summary=summary[:8], by_category=by_category, top_markets=top_markets,
        badge=badge, badge_pct={k: round(100 * v / badge_total) for k, v in badge.items()},
        compliance=compliance, threshold=threshold,
    )


# ---- SRP baselines (Module 2) --------------------------------------------------
# LGU staff keep the SRP baseline up to date: one price at a time, or a whole Excel/CSV price list.
@bp.route("/srp-management", methods=["GET", "POST"])
@lgu_only
def srp_management():
    if request.method == "POST":
        product_id = request.form.get("product_id", type=int)
        srp_price = request.form.get("srp_price", type=float)
        product = Product.get(product_id) if product_id else None
        if product and srp_price and srp_price > 0:
            DtiSrp(product_id=product_id, srp_price=round(srp_price, 2), bulletin_date=date.today(),
                   source=f"Updated by {current_user.org_name or current_user.full_name}").save()
            log_action(current_user, "srp_updated", f"Updated SRP for {product.product_name} to ₱{srp_price:,.2f}")
            flash(f"SRP for {product.product_name} updated to ₱{srp_price:,.2f}.", "success")
            return redirect(url_for("lgu.srp_management", hl=product_id))
        flash("Please choose a commodity and enter a valid SRP price.", "danger")
        return redirect(url_for("lgu.srp_management"))

    products = sorted(Product.all(), key=lambda p: p.product_name.lower())
    latest_srps = latest_srp_by_product()
    logs = sorted([l for l in AuditLog.all() if l.action in ("srp_updated", "srp_imported")],
                  key=lambda l: l.created_at, reverse=True)[:10]
    highlight = {int(x) for x in (request.args.get("hl") or "").split(",") if x.isdigit()}
    return render_template("lgu_srp_management.html", products=products, latest_srps=latest_srps, logs=logs,
                           highlight=highlight, with_srp=sum(1 for p in products if p.product_id in latest_srps))


@bp.route("/srp-management/import", methods=["POST"])
@lgu_only
def import_srp():
    from utils.srp_import import apply_srp_file
    if not plans.allows("srp_upload"):
        return plans.upgrade_redirect("srp_upload", url_for("lgu.srp_management"))
    file = request.files.get("srp_file")
    if not file or not file.filename:
        flash("Please choose an Excel or CSV file.", "danger")
        return redirect(url_for("lgu.srp_management"))
    if not file.filename.lower().endswith((".csv", ".tsv", ".txt", ".xlsx", ".xlsm", ".xls")):
        flash(f"\"{file.filename}\" isn't supported. Please upload an Excel (.xlsx) or CSV file.", "danger")
        return redirect(url_for("lgu.srp_management"))
    who = current_user.org_name or current_user.full_name
    try:
        result = apply_srp_file(file.stream.read(), file.filename, f"{who} price list ({file.filename})"[:120])
    except ValueError as e:
        flash(f"Couldn't import \"{file.filename}\". {e}", "danger")
        return redirect(url_for("lgu.srp_management"))
    except Exception:
        current_app.logger.exception("SRP import failed")
        flash(f"Couldn't read \"{file.filename}\". Please check the file and try again.", "danger")
        return redirect(url_for("lgu.srp_management"))

    n, new, same = len(result["updated"]), len(result["added"]), result["unchanged"]
    log_action(current_user, "srp_imported",
               f"{file.filename}: {n} SRP{'s' if n != 1 else ''} updated, {new} new commodit{'ies' if new != 1 else 'y'}, {same} unchanged")
    if n:
        flash(f"{n} SRP{'s' if n != 1 else ''} updated from \"{file.filename}\""
              + (f", including {new} new commodit{'ies' if new != 1 else 'y'}" if new else "")
              + (f". {same} already matched." if same else "."), "success")
    else:
        flash(f"No changes: every price in \"{file.filename}\" already matches the SRP baseline.", "info")
    problems = result["ambiguous"] + result["skipped"]
    if problems:
        shown = "; ".join(problems[:3]) + (f"; and {len(problems) - 3} more" if len(problems) > 3 else "")
        flash(f"{len(problems)} row{'s were' if len(problems) != 1 else ' was'} not used: {shown}.", "warning")
    return redirect(url_for("lgu.srp_management", hl=",".join(str(u["id"]) for u in result["updated"][:200]) or None))


@bp.route("/srp-management/template.csv")
@lgu_only
def srp_template():
    """Current SRP baseline as a CSV: edit the prices in Excel and upload it back."""
    import csv as _csv
    latest = latest_srp_by_product()
    out = io.StringIO()
    w = _csv.writer(out)
    w.writerow(["Commodity", "Category", "Unit", "SRP"])
    for p in sorted(Product.all(), key=lambda p: ((p.category or "").lower(), p.product_name.lower())):
        s = latest.get(p.product_id)
        w.writerow([p.product_name, p.category or "", p.unit or "", f"{float(s.srp_price):.2f}" if s else ""])
    return Response("﻿" + out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=presyowatch-srp-baseline-{date.today():%Y-%m-%d}.csv"})


# ---- market prices from Excel / CSV ------------------------------------------
def _upload_markets():
    covered = plans.allowed_market_ids()
    return [m for m in sorted(Market.all(), key=lambda m: m.market_name.lower())
            if covered is None or m.market_id in covered]


@bp.route("/prices")
@lgu_only
def price_upload():
    from flask import session
    from utils.price_import import SOURCE
    last = session.pop("price_upload", None)
    new_ids = set(last["ids"]) if last else set()
    recent = sorted((r for r in PriceReport.find(vendor_name=SOURCE)), key=lambda r: (r.created_at, r.report_id), reverse=True)[:60]
    products, markets = Product.index(), Market.index()
    logs = sorted(AuditLog.find(action="prices_uploaded"), key=lambda l: l.created_at, reverse=True)[:8]
    return render_template("lgu_price_upload.html", markets=_upload_markets(), all_markets=Market.count(),
                           recent=recent, products=products, market_index=markets, last=last, new_ids=new_ids,
                           logs=logs, today=date.today())


@bp.route("/prices/upload", methods=["POST"])
@lgu_only
def upload_prices():
    from flask import session
    from utils.price_import import apply_price_file
    back = url_for("lgu.price_upload")
    file = request.files.get("price_file")
    if not file or not file.filename:
        flash("Please choose an Excel or CSV file.", "danger")
        return redirect(back)
    if not file.filename.lower().endswith((".csv", ".tsv", ".txt", ".xlsx", ".xlsm", ".xls")):
        flash(f"\"{file.filename}\" isn't supported. Please upload an Excel (.xlsx) or CSV file.", "danger")
        return redirect(back)
    market_id = request.form.get("market_id", type=int)
    try:
        day = datetime.strptime(request.form.get("price_date") or "", "%Y-%m-%d").date()
    except ValueError:
        day = date.today()
    if day > date.today():
        flash("The monitoring date can't be in the future.", "danger")
        return redirect(back)
    try:
        result = apply_price_file(file.stream.read(), file.filename, current_user, default_market_id=market_id,
                                  default_date=day, allowed_markets=plans.allowed_market_ids())
    except ValueError as e:
        flash(f"Couldn't import \"{file.filename}\". {e}", "danger")
        return redirect(back)
    except Exception:
        current_app.logger.exception("Price upload failed")
        flash(f"Couldn't read \"{file.filename}\". Please check the file and try again.", "danger")
        return redirect(back)

    n, dup, problems = len(result["saved"]), result["duplicates"], result["problems"]
    log_action(current_user, "prices_uploaded",
               f"{file.filename}: {n} price{'s' if n != 1 else ''} added, {dup} already on file, {len(problems)} not used")
    session["price_upload"] = {
        "file": file.filename[:80], "saved": n, "duplicates": dup,
        "problems": [p[:140] for p in problems[:12]], "problem_count": len(problems),
        "ids": [x["id"] for x in result["saved"][:60]],
    }
    if n:
        flash(f"{n} price{'s' if n != 1 else ''} from \"{file.filename}\" are now live in PresyoWatch.", "success")
    elif dup:
        flash(f"Nothing new: every price in \"{file.filename}\" is already on file.", "info")
    else:
        flash(f"No prices could be added from \"{file.filename}\". See the details below.", "warning")
    return redirect(back)


@bp.route("/prices/template.csv")
@lgu_only
def price_template():
    """Blank price-monitoring sheet: every registered commodity, ready for prices."""
    import csv as _csv
    out = io.StringIO()
    w = _csv.writer(out)
    w.writerow(["Commodity", "Category", "Unit", "Market", "Date", "Price"])
    for p in sorted(Product.all(), key=lambda p: ((p.category or "").lower(), p.product_name.lower())):
        w.writerow([p.product_name, p.category or "", p.unit or "", "", "", ""])
    return Response("﻿" + out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=presyowatch-market-prices-{date.today():%Y-%m-%d}.csv"})


# ---- flagged vendors --------------------------------------------------------
@bp.route("/flagged-vendors")
@lgu_only
def flagged_vendors():
    listings = Listing.all()
    vendors = {v.user_id: v for v in User.find(role="vendor")}
    products = Product.index()
    
    # Basis: the market average of each item per city over the recent window (not the DTI SRP).
    # A listing shows here when it is above that average by the price-spike threshold.
    markets = Market.index()
    since = date.today() - timedelta(days=Config.RECENT_WINDOW_DAYS)
    prices = defaultdict(list)
    for r in PriceReport.find(("report_date", ">=", since)):
        m = markets.get(r.market_id)
        if m is not None and r.price:
            prices[(r.product_id, m.city)].append(float(r.price))
    averages = {k: sum(v) / len(v) for k, v in prices.items()}
    threshold = get_settings()["spike_threshold"]

    flagged = []
    for l in listings:
        vendor = vendors.get(l.vendor_id)
        city = markets[vendor.market_id].city if vendor and vendor.market_id in markets else None
        avg = averages.get((l.product_id, city)) if l.product_id else None
        if avg and l.price:
            srp_price = round(avg, 2)  # the market average (kept under the old name for the template)
            # Keep flagged items listed even after the price drops, so the LGU can unflag them.
            if float(l.price) >= srp_price * (1 + threshold / 100) or l.is_price_flagged:
                vendor = vendors.get(l.vendor_id)
                product = products.get(l.product_id)
                deviation = float(l.price) - srp_price
                flagged.append({
                    "vendor_name": (vendor.business_name or vendor.full_name) if vendor else "Unknown Vendor",
                    "product_name": product.product_name if product else l.name,
                    "vendor_price": float(l.price),
                    "standard_price": srp_price,
                    "deviation": deviation,
                    "vendor_id": l.vendor_id,
                    "listing_id": l.listing_id,
                    "vendor_status": vendor.vendor_status if vendor else None,
                    "is_price_flagged": bool(l.is_price_flagged),
                    "prev_price": float(l.prev_price) if l.prev_price else None,
                    "warned_at": l.lgu_warned_at if _warning_active(l) else None,
                })
    
    flagged.sort(key=lambda x: x["deviation"], reverse=True)
    return render_template("lgu_flagged_vendors.html", flagged=flagged,
                           can_act=current_user.role in LGU_ACTION_ROLES)


def _warning_active(listing):
    """A warning stays active until the vendor next updates the listing."""
    return bool(listing.lgu_warned_at and listing.lgu_warned_at >= (listing.updated_at or listing.lgu_warned_at))


@bp.route("/flagged-vendors/<int:listing_id>/flag", methods=["POST"])
@lgu_admin_only
def flag_listing(listing_id):
    """Publicly flag one commodity listing for overpricing. The vendor's other items are not affected."""
    listing = Listing.get_or_404(listing_id)
    vendor = User.get(listing.vendor_id)
    note = request.form.get("note", "").strip()[:300]
    listing.is_price_flagged = True
    listing.price_flag_reason = (f"{listing.name} at ₱{float(listing.price):,.2f} is above the market price"
                                 + (f". LGU note: {note}" if note else ""))
    listing.price_flagged_at = datetime.utcnow()
    listing.save()
    name = (vendor.business_name or vendor.full_name) if vendor else f"Vendor #{listing.vendor_id}"
    notify(listing.vendor_id, f"{listing.name} was flagged for overpricing",
           f"{listing.price_flag_reason}. Shoppers now see an overpricing notice on this item. "
           "Lower the price, then ask your LGU to remove the flag.",
           link=url_for("vendor.listing_form", listing_id=listing.listing_id), icon="flag", tone="bad")
    log_action(current_user, "listing_flagged", f"{name} · {listing.price_flag_reason}")
    flash(f"{listing.name} from {name} is now flagged for overpricing.", "success")
    return redirect(url_for("lgu.flagged_vendors"))


@bp.route("/flagged-vendors/<int:listing_id>/unflag", methods=["POST"])
@lgu_admin_only
def unflag_listing(listing_id):
    listing = Listing.get_or_404(listing_id)
    vendor = User.get(listing.vendor_id)
    listing.is_price_flagged = False
    listing.price_flag_reason = None
    listing.price_flagged_at = None
    listing.save()
    name = (vendor.business_name or vendor.full_name) if vendor else f"Vendor #{listing.vendor_id}"
    notify(listing.vendor_id, f"Overpricing flag removed from {listing.name}",
           f"Your LGU removed the overpricing flag from {listing.name}.",
           link="/vendor/listings", icon="circle-check", tone="good")
    log_action(current_user, "listing_unflagged", f"{name} · {listing.name}")
    flash(f"Overpricing flag removed from {listing.name} ({name}).", "success")
    return redirect(request.referrer or url_for("lgu.flagged_vendors"))


@bp.route("/flagged-vendors/<int:listing_id>/warn", methods=["POST"])
@lgu_admin_only
def warn_vendor(listing_id):
    listing = Listing.get_or_404(listing_id)
    vendor = User.get(listing.vendor_id)
    vmarket = vendor.market_id if vendor else None
    avg_text = _srp_text(listing.product_id, vmarket)
    note = request.form.get("note", "").strip()[:300]
    listing.lgu_warning = (f"Your price for {listing.name}, ₱{float(listing.price):,.2f}, is above the "
                           f"market price{avg_text}. Please review and adjust it." + (f" LGU note: {note}" if note else ""))
    listing.lgu_warned_at = datetime.utcnow()
    listing.save()
    notify(listing.vendor_id, "Price warning from your LGU", listing.lgu_warning,
           link=url_for("vendor.listing_form", listing_id=listing.listing_id),
           icon="triangle-exclamation", tone="bad")
    name = (vendor.business_name or vendor.full_name) if vendor else f"Vendor #{listing.vendor_id}"
    log_action(current_user, "vendor_warned", f"{name} · {listing.name} ₱{float(listing.price):,.2f}")
    flash(f"Warning sent to {name} about {listing.name}.", "success")
    return redirect(url_for("lgu.flagged_vendors"))


# ---- subscription -------------------------------------------------
def _subscription(user=None):
    user = user or current_user
    sub = Subscription.first(user_id=user.user_id)
    if sub is None:
        now = datetime.utcnow()
        sub = Subscription(
            user_id=user.user_id, plan="quarterly", started_at=now,
            renews_at=now + timedelta(days=PLANS["quarterly"]["days"]),
        ).save()
        BillingRecord(user_id=user.user_id,
                      description=f"Quarterly Plan — {now:%b %Y}",
                      amount=PLANS["quarterly"]["price"]).save()
    return sub


def _apply_subscription(user, purpose, plan_key, paid_with=None):
    """Extends (renew) or switches (plan) the subscription after a payment."""
    plan = PLANS[plan_key]
    sub = _subscription(user)
    now = datetime.utcnow()
    if purpose == "renew":
        sub.plan = plan_key
        sub.renews_at = max(now, sub.renews_at or now) + timedelta(days=plan["days"])
    else:
        sub.plan, sub.started_at = plan_key, now
        sub.renews_at = now + timedelta(days=plan["days"])
    sub.status = "active"
    if paid_with:
        sub.payment_type, sub.payment_label = paid_with["method"], paid_with["label"]
        sub.payment_last4, sub.payment_expiry = paid_with.get("last4"), None
    sub.save()
    user.subscription_status = "active"
    user.save()
    via = f" via {paid_with['label']} (test)" if paid_with else ""
    BillingRecord(user_id=user.user_id, description=f"{plan['name']} Plan — {now:%b %Y}{via}",
                  amount=plan["price"]).save()
    log_action(user, "subscription_renewed" if purpose == "renew" else "plan_changed", plan["name"] + via)


def apply_payment(payment, details):
    """Gives the customer what they paid for (called once, right after the payment is claimed)."""
    if payment.purpose == "vendor_badge":
        from routes.vendor import apply_badge_payment
        apply_badge_payment(payment, details)
    else:
        _apply_subscription(User.get(payment.user_id), payment.purpose, payment.plan, paid_with=details)


def finalize_payment(payment):
    """Asks the payment provider whether this checkout was paid and, if so, applies it exactly once.
    True when paid (now or earlier), False while still unpaid."""
    if payment.status == "paid":
        return True
    if payment.provider == "simulated":
        return False  # paid only when the QR is scanned and confirmed (complete_sim_payment)
    details = gateway.module(payment.provider).fetch_paid_details(payment.checkout_id)
    if not details:
        return False
    if payment.claim(method=details["method"], method_label=details["label"], last4=details["last4"],
                     paymongo_payment_id=details["payment_id"]):
        apply_payment(payment, details)
    return True


SIM_MINUTES = 10  # how long a simulated QR stays valid
SIM_LABEL = "QR Ph"


def sim_expired(payment):
    return payment.created_at < datetime.utcnow() - timedelta(minutes=SIM_MINUTES)


def complete_sim_payment(payment):
    """Marks a simulated QR payment paid and applies it (once). Returns True if it is paid."""
    if payment.status == "paid":
        return True
    if payment.status != "pending" or sim_expired(payment):
        return False
    details = {"method": "qr", "label": SIM_LABEL, "last4": None, "payment_id": f"SIM-{payment.payment_id}"}
    if payment.claim(method="qr", method_label=SIM_LABEL, paymongo_payment_id=details["payment_id"]):
        apply_payment(payment, details)
    return True


def _start_sim_payment(purpose, plan_key):
    """No payment provider configured: open the simulated QR checkout on the subscription page."""
    import secrets
    plan = PLANS[plan_key]
    for old in Payment.find(user_id=current_user.user_id, status="pending"):
        if old.provider == "simulated":  # only one open QR at a time
            old.status = "cancelled"
            old.save()
    payment = Payment(user_id=current_user.user_id, purpose=purpose, plan=plan_key, amount=plan["price"],
                      provider="simulated", sim_token=secrets.token_urlsafe(18)).save()
    return redirect(url_for("lgu.subscription", pay=payment.payment_id), code=303)


def _own_sim_payment(payment_id):
    payment = Payment.get_or_404(payment_id)
    if payment.user_id != current_user.user_id or payment.provider != "simulated":
        abort(404)
    return payment


@bp.route("/subscription/payments/<int:payment_id>/qr.png")
@lgu_admin_only
def sim_payment_qr(payment_id):
    payment = _own_sim_payment(payment_id)
    url = public_base_url().rstrip("/") + url_for("payments.sim_pay", token=payment.sim_token)
    return Response(generate_qr_bytes(url), mimetype="image/png", headers={"Cache-Control": "no-store"})


@bp.route("/subscription/payments/<int:payment_id>/status")
@lgu_admin_only
def sim_payment_status(payment_id):
    payment = _own_sim_payment(payment_id)
    status = payment.status
    if status == "pending" and sim_expired(payment):
        status = "expired"
    return {"status": status}


@bp.route("/subscription/payments/<int:payment_id>/simulate", methods=["POST"])
@lgu_admin_only
def sim_payment_simulate(payment_id):
    """'Simulate scan' button: pay without a phone (for demos)."""
    payment = _own_sim_payment(payment_id)
    if not complete_sim_payment(payment):
        flash("This QR code has expired. Please start the payment again.", "warning")
        return redirect(url_for("lgu.subscription"))
    return redirect(url_for("lgu.payment_return", payment_id=payment_id))


@bp.route("/subscription/payments/<int:payment_id>/cancel", methods=["POST"])
@lgu_admin_only
def sim_payment_cancel(payment_id):
    payment = _own_sim_payment(payment_id)
    if payment.status == "pending":
        payment.status = "cancelled"
        payment.save()
        flash("Payment cancelled. You weren't charged.", "info")
    return redirect(url_for("lgu.subscription"))


def _start_checkout(purpose, plan_key):
    plan = PLANS[plan_key]
    provider = gateway.active()
    payment = Payment(user_id=current_user.user_id, purpose=purpose, plan=plan_key, amount=plan["price"],
                      provider=provider).save()
    action = "Renewal" if purpose == "renew" else "Plan change"
    try:
        checkout_id, checkout_url = gateway.module(provider).create_checkout(
            amount_php=plan["price"],
            item_name=f"PresyoWatch {plan['name']} Plan",
            description=f"{action}: {plan['name']} plan, {plan['days']} days of LGU price monitoring",
            reference=f"PW-{payment.payment_id}",
            success_url=url_for("lgu.payment_return", payment_id=payment.payment_id, _external=True),
            cancel_url=url_for("lgu.payment_cancelled", payment_id=payment.payment_id, _external=True),
            email=current_user.email, name=current_user.full_name,
            metadata={"payment_id": payment.payment_id, "user_id": current_user.user_id},
        )
    except gateway.ERRORS as e:
        payment.delete()
        flash(f"Couldn't start the payment. {e}", "danger")
        return redirect(url_for("lgu.subscription"))
    payment.checkout_id = checkout_id
    payment.save()
    return redirect(checkout_url, code=303)


@bp.route("/subscription")
@lgu_admin_only
def subscription():
    now = datetime.utcnow()
    if gateway.active():
        # Pick up payments finished after the user left the payment page (e.g. a slow GCash confirmation).
        for p in Payment.find(user_id=current_user.user_id, status="pending"):
            if p.provider != "simulated" and p.checkout_id and p.created_at >= now - timedelta(days=1):
                try:
                    if finalize_payment(p):
                        flash(f"Payment received — your {PLANS[p.plan]['name']} plan is active.", "success")
                except gateway.ERRORS:
                    pass
    sub = _subscription()
    plan = PLANS[sub.plan]
    total = plan["days"] * 86400
    left = max(0, (sub.renews_at - now).total_seconds())
    elapsed_pct = max(0, min(100, round(100 * (1 - left / total)))) if total else 100

    # Usage against this plan's limits (None = unlimited)
    market_limit, export_limit = plan["limits"]["markets"], plan["limits"]["exports"]
    markets_total = Market.count()
    usage = [
        {"label": "Markets covered", "value": min(markets_total, market_limit) if market_limit else markets_total,
         "limit": market_limit, "note": f"{markets_total} markets in the system" if market_limit and markets_total > market_limit else ""},
        {"label": "Report downloads this period", "value": plans.exports_used(), "limit": export_limit, "note": ""},
        {"label": "QR codes downloaded", "value": sub.qr_generated or 0, "limit": None, "note": ""},
        {"label": "Price reports in the system", "value": PriceReport.count(), "limit": None, "note": ""},
    ]
    for u in usage:
        u["pct"] = min(100, round(100 * u["value"] / u["limit"])) if u["limit"] else 0
        u["full"] = bool(u["limit"]) and u["value"] >= u["limit"]

    history = sorted(BillingRecord.find(user_id=current_user.user_id), key=lambda b: b.created_at, reverse=True)[:6]
    return render_template(
        "lgu_subscription.html", sub=sub, plan=plan, plans=PLANS, days_left=max(0, (sub.renews_at - now).days),
        elapsed_pct=elapsed_pct, usage=usage, history=history, paymongo_enabled=bool(gateway.active()), gateway_label=gateway.label(gateway.active()),
        sim=_open_sim_payment(), sim_minutes=SIM_MINUTES, rows=plans.comparison_rows(),
    )


def _open_sim_payment():
    """The simulated QR checkout to show as a pop-up (?pay=<id>), if it is still open."""
    pid = request.args.get("pay", type=int)
    p = Payment.get(pid) if pid else None
    if p is None or p.user_id != current_user.user_id or p.provider != "simulated" or p.status != "pending" or sim_expired(p):
        return None
    p.plan_info = PLANS[p.plan]
    p.seconds_left = max(0, int((p.created_at + timedelta(minutes=SIM_MINUTES) - datetime.utcnow()).total_seconds()))
    return p


@bp.route("/subscription/renew", methods=["POST"])
@lgu_admin_only
def renew_subscription():
    sub = _subscription()
    if gateway.active():
        return _start_checkout("renew", sub.plan)
    return _start_sim_payment("renew", sub.plan)


@bp.route("/subscription/plan", methods=["POST"])
@lgu_admin_only
def change_plan():
    key = request.form.get("plan")
    if key not in PLANS:
        abort(400)
    if gateway.active():
        return _start_checkout("plan", key)
    return _start_sim_payment("plan", key)


@bp.route("/subscription/payments/<int:payment_id>/done")
@lgu_admin_only
def payment_return(payment_id):
    payment = Payment.get_or_404(payment_id)
    if payment.user_id != current_user.user_id:
        abort(403)
    plan = PLANS[payment.plan]
    try:
        paid = finalize_payment(payment)
    except gateway.ERRORS as e:
        flash(f"We couldn't confirm your payment yet. {e} If you were charged, it will be applied automatically.",
              "warning")
        return redirect(url_for("lgu.subscription"))
    if paid:
        what = "renewed" if payment.purpose == "renew" else "activated"
        flash(f"Payment received — thank you! Your {plan['name']} plan has been {what}.", "success")
    else:
        flash(f"Your payment hasn't been confirmed by {gateway.label(payment.provider)} yet. If you completed it, refresh this page "
              "in a minute; it will be applied automatically.", "info")
    return redirect(url_for("lgu.subscription"))


@bp.route("/subscription/payments/<int:payment_id>/cancelled")
@lgu_admin_only
def payment_cancelled(payment_id):
    flash("Payment cancelled. You weren't charged.", "info")
    return redirect(url_for("lgu.subscription"))


@bp.route("/subscription/payment", methods=["POST"])
@lgu_admin_only
def update_payment():
    if gateway.active():
        abort(404)  # the method is chosen on the provider's payment page instead
    kind = request.form.get("payment_type")
    labels = {"card": "Card", "gcash": "GCash", "maya": "Maya", "bank": "Bank Transfer"}
    if kind not in labels:
        abort(400)
    last4 = request.form.get("last4", "").strip()
    expiry = request.form.get("expiry", "").strip()
    if kind == "card" and not (len(last4) == 4 and last4.isdigit()):
        flash("Enter the last 4 digits of the card.", "danger")
        return redirect(url_for("lgu.subscription"))
    sub = _subscription()
    sub.payment_type, sub.payment_label = kind, labels[kind]
    sub.payment_last4 = last4 if kind == "card" else None
    sub.payment_expiry = expiry[:5] if kind == "card" else None
    sub.save()
    log_action(current_user, "payment_method_changed", labels[kind])
    flash("Payment method updated. Only the card's last 4 digits are stored.", "success")
    return redirect(url_for("lgu.subscription"))


@bp.route("/subscription/cancel", methods=["POST"])
@lgu_admin_only
def cancel_subscription():
    sub = _subscription()
    sub.status = "cancelled"
    sub.save()
    current_user.subscription_status = "inactive"
    current_user.save()
    log_action(current_user, "subscription_cancelled")
    flash("Subscription cancelled. Renew any time to reactivate.", "info")
    return redirect(url_for("lgu.subscription"))


# ---- manage ------------------------------------------------------
@bp.route("/manage")
@lgu_admin_only
def manage():
    tab = request.args.get("tab", "vendors")
    if tab == "reports":
        return _manage_reports()
    return _manage_vendors()


def _manage_vendors():
    status = request.args.get("status", "all")
    q = request.args.get("q", "").strip().lower()
    markets = Market.index()
    vendors = User.find(role="vendor")

    def keep(v):
        if q and q not in (v.business_name or "").lower() and q not in v.full_name.lower():
            return False
        return {
            "all": True, "verified": v.is_verified_vendor,
            "active": v.vendor_status == "active", "pending": v.vendor_status == "pending",
            "suspended": v.vendor_status == "suspended",
            "review": bool(v.badge_paid_at) and not v.is_verified_vendor,
            "qr_revoked": bool(v.qr_revoked_at),
        }.get(status, True)

    vendors = sorted((v for v in vendors if keep(v)), key=lambda v: (v.business_name or v.full_name).lower())
    flagged_items = Counter(l.vendor_id for l in Listing.find(is_price_flagged=True))
    return render_template("lgu_manage_vendors.html", vendors=vendors, markets=markets, status=status,
                           q=request.args.get("q", ""), flagged_items=flagged_items,
                           qr_reasons=QR_REVOKE_REASONS)


def _gather_export_rows(date_from, date_to, market_id):
    reports = PriceReport.find(("report_date", ">=", date_from), ("report_date", "<=", date_to))
    reports.sort(key=lambda r: r.report_date)
    products, markets, users = Product.index(), Market.index(), _users_for(reports)
    rows = []
    for r in reports:
        product, market, user = products.get(r.product_id), markets.get(r.market_id), users.get(r.user_id)
        if product is None or market is None or user is None:
            continue
        if market_id and r.market_id != market_id:
            continue
        rows.append({
            "product": product.product_name, "unit": product.unit, "city": market.city,
            "market": market.market_name, "price": float(r.price), "status": r.status,
            "is_spike": r.is_spike, "report_date": r.report_date, "reporter": user.full_name,
        })
    return rows


def _manage_reports():
    today = date.today()
    exports = ReportExport.find(generated_by=current_user.user_id)
    if current_user.role == "dti_da":
        exports += [e for e in ReportExport.find(shared_with_agency=True)
                    if e.generated_by != current_user.user_id]
    exports.sort(key=lambda e: e.created_at, reverse=True)
    return render_template(
        "lgu_manage_reports.html", alerts=_open_alerts()[:20], markets=sorted(Market.all(), key=lambda m: m.market_name),
        exports=exports[:10], today=today, exports_left=plans.exports_left(),
    )


def _vendor_action(vendor_id, message, notice=None, action=None, detail=None, **changes):
    vendor = User.get_or_404(vendor_id)
    if vendor.role != "vendor":
        abort(404)
    for k, v in changes.items():
        setattr(vendor, k, v)
    vendor.save()
    if notice:
        title, body, link, icon, tone = notice
        notify(vendor.user_id, title, body, link=link, icon=icon, tone=tone)
    name = vendor.business_name or vendor.full_name
    log_action(current_user, action or "vendor_" + message.split()[0].lower(), f"{name}: {detail}" if detail else name)
    flash(f"{vendor.business_name or vendor.full_name}: {message}.", "success")
    return redirect(request.referrer or url_for("lgu.manage"))


@bp.route("/vendors/<int:vendor_id>/suspend", methods=["POST"])
@lgu_admin_only
def suspend_vendor(vendor_id):
    return _vendor_action(vendor_id, "suspended", vendor_status="suspended", is_active_flag=False,
                          notice=("Your vendor account was suspended",
                                  "Your LGU suspended your stall on PresyoWatch. Contact your LGU office for details.",
                                  None, "ban", "bad"))


@bp.route("/vendors/<int:vendor_id>/reactivate", methods=["POST"])
@lgu_admin_only
def reactivate_vendor(vendor_id):
    return _vendor_action(vendor_id, "reactivated", vendor_status="active", is_active_flag=True,
                          notice=("Your vendor account is active again",
                                  "Your LGU reactivated your stall. Your listings are visible to shoppers again.",
                                  "/vendor/dashboard", "circle-check", "good"))


@bp.route("/vendors/<int:vendor_id>/approve", methods=["POST"])
@lgu_admin_only
def approve_vendor(vendor_id):
    vendor = User.get_or_404(vendor_id)
    if vendor.role == "vendor" and not vendor.is_verified_vendor and not vendor.badge_paid_at:
        flash(f"{vendor.business_name or vendor.full_name} hasn't paid the verification fee yet. "
              "The badge can be approved once it is paid.", "warning")
        return redirect(request.referrer or url_for("lgu.manage"))
    return _vendor_action(vendor_id, "badge approved", vendor_status="active", is_active_flag=True,
                          is_verified_vendor=True, vendor_verified_at=datetime.utcnow(),
                          notice=("You're now a Verified vendor",
                                  "Your LGU approved your Verified badge. Shoppers will see it on your stall page.",
                                  "/vendor/profile", "certificate", "good"))


QR_REVOKE_REASONS = ("Code copied or misused by another stall", "Stall closed or moved",
                     "Prices on the stall page are misleading", "Vendor asked for a new code")


@bp.route("/vendors/<int:vendor_id>/qr/revoke", methods=["POST"])
@lgu_admin_only
def revoke_vendor_qr(vendor_id):
    if current_user.role != "lgu_staff":
        abort(403)
    vendor = User.get_or_404(vendor_id)
    if vendor.role != "vendor":
        abort(404)
    if vendor.qr_revoked_at:
        flash("That QR code is already revoked.", "info")
        return redirect(request.referrer or url_for("lgu.manage"))
    reason = (request.form.get("other") or "").strip() if request.form.get("reason") == "other" else request.form.get("reason", "")
    reason = reason.strip()[:200] or "Revoked by the LGU"
    return _vendor_action(vendor_id, "QR code revoked", qr_revoked_at=datetime.utcnow(), qr_revoked_reason=reason,
                          qr_revoked_by=current_user.user_id, action="vendor_qr_revoked", detail=reason,
                          notice=("Your stall QR code was revoked",
                                  f"Your LGU revoked your QR code: {reason}. Shoppers who scan it see that it's no longer valid. "
                                  "Contact your LGU office to get a new one.", "/vendor/profile", "qrcode", "bad"))


@bp.route("/vendors/<int:vendor_id>/qr/reissue", methods=["POST"])
@lgu_admin_only
def reissue_vendor_qr(vendor_id):
    if current_user.role != "lgu_staff":
        abort(403)
    vendor = User.get_or_404(vendor_id)
    if vendor.role != "vendor":
        abort(404)
    return _vendor_action(vendor_id, "new QR code issued", qr_version=(vendor.qr_version or 0) + 1,
                          qr_revoked_at=None, qr_revoked_reason=None, qr_revoked_by=None, action="vendor_qr_reissued",
                          notice=("You have a new stall QR code",
                                  "Your LGU issued you a new QR code. Download and print it from your profile. "
                                  "Your old printed QR code no longer works.", "/vendor/profile", "qrcode", "good"))


def _alert_action(alert_id, status, label):
    alert = Alert.get_or_404(alert_id)
    alert.status = status
    if status == "escalated" and not alert.dti_status:
        alert.escalated_at, alert.dti_status = datetime.utcnow(), "new"  # appears in DTI's Cases
        notify_role("dti_da", f"New case: {alert.product_name}",
                    f"{current_user.org_name or current_user.full_name} escalated a price spike"
                    + (f" by {alert.vendor_name}" if alert.vendor_id and alert.vendor_name else "")
                    + f" at {alert.market_name or 'a market'}" + (f" (₱{float(alert.reported_price):,.2f})" if alert.reported_price else "") + ".",
                    link="/dti/cases", icon="inbox", tone="warn")
    
    if status == "resolved":
        alert.is_resolved = True
        alert.resolved_by = current_user.user_id
        alert.resolved_at = datetime.utcnow()
        
    alert.save()
    log_action(current_user, f"alert_{status}", f"Alert #{alert_id}: {alert.product_name}")
    flash(f"Alert {label}.", "success")
    return redirect(request.referrer or url_for("lgu.dashboard"))


ENFORCE = {
    "warn": "Price warning sent to the vendor",
    "flag": "Item flagged for overpricing",
    "suspend": "Vendor's stall suspended",
    "dismiss": "Dismissed: price justified, no violation",
}


ENFORCE_ROLES = ("lgu_staff", "dti_da")  # LGU monitors the markets; DTI enforces price laws
DTI_OUTCOME = {"warn": "notice_issued", "flag": "notice_issued", "suspend": "other", "dismiss": "price_justified"}


@bp.route("/alerts/<int:alert_id>/enforce", methods=["POST"])
def enforce_alert(alert_id):
    """LGU or DTI enforcement on a price spike: act on the vendor directly, then close the alert."""
    if not current_user.is_authenticated or current_user.role not in ENFORCE_ROLES:
        abort(403)
    alert = Alert.get_or_404(alert_id)
    action = request.form.get("action")
    back = redirect(request.referrer or url_for("lgu.dashboard"))
    if action not in ENFORCE:
        abort(400)
    if alert.status == "resolved":
        flash(f"This alert was already handled: {alert.enforcement or 'resolved'}.", "info")
        return back
    report = PriceReport.get(alert.report_id) if alert.report_id else None
    vendor = User.get(alert.vendor_id) if alert.vendor_id else None
    if vendor is None and report is not None and action != "dismiss":
        vendor, _ = _report_target(report)
    if action != "dismiss" and (vendor is None or vendor.role != "vendor"):
        flash("This spike is a market-wide price with no single vendor to act on. Mark it reviewed instead.", "warning")
        return back

    note = request.form.get("note", "").strip()[:300] or None
    now = datetime.utcnow()
    name = (vendor.business_name or vendor.full_name) if vendor else None
    if action in ("warn", "flag"):
        if report is not None:
            if report.vendor_id is None and vendor is not None:
                report.vendor_id = vendor.user_id
            summary = _act_on_vendor(report, "verified" if action == "warn" else "flagged", note)
        else:
            summary = None
        if not summary:
            notify(vendor.user_id, "Price warning from your LGU",
                   f"Your price for {alert.product_name} (₱{float(alert.reported_price or 0):,.2f}) was detected as a price spike. "
                   "Please review and adjust it." + (f" LGU note: {note}" if note else ""),
                   link="/vendor/listings", icon="triangle-exclamation", tone="bad")
    elif action == "suspend":
        vendor.vendor_status, vendor.is_active_flag = "suspended", False
        vendor.save()
        notify(vendor.user_id, "Your vendor account was suspended",
               f"Your LGU suspended your stall after a price spike on {alert.product_name} "
               f"(₱{float(alert.reported_price or 0):,.2f}, {float(alert.spike_percent or 0):.0f}% above normal). "
               "Contact your LGU office." + (f" LGU note: {note}" if note else ""), icon="ban", tone="bad")
        log_action(current_user, "vendor_suspended", f"{name} · price spike alert #{alert_id}")

    if report is not None and report.needs_review:  # the spike's report is decided too, so it leaves the queue
        report.status = "flagged" if action == "flag" else "verified"
        report.verified_by, report.verified_at = current_user.user_id, now
        report.verification_notes = note
        report.vendor_action = ENFORCE[action] + (f" ({name})" if name else "")
        report.save()

    alert.status, alert.is_resolved = "resolved", True
    alert.resolved_by, alert.resolved_at = current_user.user_id, now
    alert.enforcement = ENFORCE[action] + (f" ({name})" if name else "")
    if current_user.role == "dti_da":  # a DTI case: close it with the matching outcome
        from utils.helpers import localtime
        alert.dti_status = "closed"
        alert.dti_outcome = DTI_OUTCOME[action]
        alert.dti_handled_by, alert.dti_updated_at = current_user.user_id, now
        stamp = f"[{localtime(now, '%b %d, %Y')}] {alert.enforcement}" + (f": {note}" if note else "")
        alert.dti_notes = f"{alert.dti_notes}\n{stamp}" if alert.dti_notes else stamp
    alert.save()
    log_action(current_user, f"alert_{action}", f"Alert #{alert_id}: {alert.product_name} · {alert.enforcement}")
    flash(f"{alert.product_name} spike: {alert.enforcement}.", "success")
    return back


@bp.route("/alerts/<int:alert_id>/acknowledge", methods=["POST"])
@lgu_only
def acknowledge_alert(alert_id):
    return _alert_action(alert_id, "acknowledged", "acknowledged")


@bp.route("/alerts/<int:alert_id>/resolve", methods=["POST"])
@lgu_only
def resolve_alert(alert_id):
    return _alert_action(alert_id, "resolved", "marked as resolved")


@bp.route("/alerts/<int:alert_id>/escalate", methods=["POST"])
@lgu_only
def escalate_alert(alert_id):
    if not plans.allows("escalate_dti"):
        return plans.upgrade_redirect("escalate_dti", request.referrer)
    return _alert_action(alert_id, "escalated", "escalated to DTI/DA")


# ---- report generation ------------------------------------------------------------
@bp.route("/reports/generate", methods=["POST"])
@lgu_only
def generate_report():
    today = date.today()
    period = request.form.get("period", "weekly")
    try:
        if period == "custom":
            date_from = date.fromisoformat(request.form.get("date_from", ""))
            date_to = date.fromisoformat(request.form.get("date_to", ""))
        else:
            date_to = today
            date_from = today - timedelta(days={"daily": 0, "weekly": 6, "monthly": 29}.get(period, 6))
    except ValueError:
        flash("Please choose a valid date range.", "danger")
        return redirect(url_for("lgu.manage", tab="reports"))
    if date_from > date_to:
        flash("The start date must be before the end date.", "danger")
        return redirect(url_for("lgu.manage", tab="reports"))

    market_id = request.form.get("market_id", type=int)
    market = Market.get(market_id) if market_id else None
    file_type = request.form.get("file_type", "pdf")
    back = url_for("lgu.manage", tab="reports")
    if file_type == "xlsx" and not plans.allows("excel_export"):
        return plans.upgrade_redirect("excel_export", back)
    if request.form.get("auto_send") and not plans.allows("share_dti"):
        return plans.upgrade_redirect("share_dti", back)
    covered = plans.allowed_market_ids()
    if market and covered is not None and market.market_id not in covered:
        return plans.upgrade_redirect("markets", back)
    if plans.exports_left() == 0:
        flash(f"You've used all {plans.limit('exports')} report downloads for this billing period on the "
              f"{plans.plan()['name']} plan. They reset when your plan renews, or upgrade for more.", "warning")
        return redirect(back)
    rows = _gather_export_rows(date_from, date_to, market.market_id if market else None)

    if file_type == "csv":
        data = build_csv_report(rows, date_from, date_to)
    elif file_type == "xlsx":
        data = build_xlsx_report(rows, date_from, date_to)
    else:
        file_type = "pdf"
        data = build_pdf_report(rows, date_from, date_to, city_filter=market.market_name if market else "All Markets")

    mimetypes = {"pdf": "application/pdf", "csv": "text/csv",
                 "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}
    stored = file_store.save_bytes(data, mimetypes[file_type], owner_id=current_user.user_id, kind="report_export")

    title = f"{period.capitalize()} Report {date_from:%b %d}-{date_to:%d}" if date_from.month == date_to.month \
        else f"{period.capitalize()} Report {date_from:%b %d}-{date_to:%b %d}"
    share = bool(request.form.get("auto_send"))
    ReportExport(
        generated_by=current_user.user_id, file_type=file_type, file_path=stored, title=title,
        date_from=date_from, date_to=date_to, market_id=market.market_id if market else None,
        size_bytes=len(data), shared_with_agency=share,
    ).save()
    log_action(current_user, "report_generated", f"{title} ({file_type})" + (" — shared with DTI/DA" if share else ""))
    if share:
        notify_role("dti_da", "LGU shared a report", f"{current_user.org_name or current_user.full_name}: {title} ({file_type.upper()})",
                    link="/dti/reports", icon="file-lines", tone="info")
    flash(f"'{title}' generated" + (" and shared with DTI/DA." if share else "."), "success")
    return redirect(url_for("lgu.manage", tab="reports"))


@bp.route("/reports/<int:export_id>/download")
@lgu_only
def download_report(export_id):
    export = ReportExport.get_or_404(export_id)
    allowed = export.generated_by == current_user.user_id or current_user.role == "admin" or (
        current_user.role == "dti_da" and export.shared_with_agency)
    if not allowed:
        abort(404)
    mimetypes = {"pdf": "application/pdf", "csv": "text/csv",
                 "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}
    name = f"{export.title or 'presyowatch-report'}.{export.file_type}"
    if file_store.is_stored(export.file_path):
        data, _meta = file_store.load(export.file_path)
        if data is None:
            abort(404)
        return send_file(io.BytesIO(data), mimetype=mimetypes.get(export.file_type), as_attachment=True,
                         download_name=name)
    # Reports generated before exports moved to Firestore were saved on disk.
    path = os.path.join(current_app.config["EXPORT_FOLDER"], os.path.basename(export.file_path or ""))
    if not os.path.exists(path):
        abort(404)
    return send_file(path, mimetype=mimetypes.get(export.file_type), as_attachment=True, download_name=name)


# ---- QR codes -----------------------------------------------------------------------
@bp.route("/qr-codes")
@lgu_only
def qr_codes():
    markets = sorted(Market.all(), key=lambda m: m.market_name.lower())
    base = public_base_url()
    return render_template("lgu_qr_codes.html", markets=markets, qr_base=base,
                           qr_local_only=is_local_network_url(base), covered=plans.allowed_market_ids())


@bp.route("/qr/<int:market_id>/download")
@lgu_only
def download_qr(market_id):
    market = Market.get_or_404(market_id)
    covered = plans.allowed_market_ids()
    if covered is not None and market_id not in covered:
        return plans.upgrade_redirect("markets", url_for("lgu.qr_codes"))
    png = generate_qr_bytes(market_price_search_url(public_base_url(), market_id))
    _bump_qr(1)
    return send_file(io.BytesIO(png), mimetype="image/png", as_attachment=True,
                     download_name=f"qr-{market.market_name.replace(' ', '-').lower()}.png")


@bp.route("/qr/download-all")
@lgu_only
def download_all_qr():
    if not plans.allows("qr_zip"):
        return plans.upgrade_redirect("qr_zip", url_for("lgu.qr_codes"))
    buf = io.BytesIO()
    covered = plans.allowed_market_ids()
    markets = [m for m in Market.all() if covered is None or m.market_id in covered]
    with zipfile.ZipFile(buf, "w") as zf:
        for m in markets:
            zf.writestr(f"qr-{m.market_name.replace(' ', '-').lower()}.png",
                        generate_qr_bytes(market_price_search_url(public_base_url(), m.market_id)))
    buf.seek(0)
    _bump_qr(len(markets))
    return send_file(buf, mimetype="application/zip", as_attachment=True, download_name="presyowatch-market-qr-codes.zip")


def _bump_qr(n):
    sub = _subscription()
    sub.qr_generated += n
    sub.save()


# ---- profile, settings, logs -------------------------------------------------------------
@bp.route("/profile")
@lgu_only
def profile():
    sub = _subscription()
    return render_template("lgu_profile.html", plan=PLANS[sub.plan], sub=sub, settings=get_settings(),
                           days_left=max(0, (sub.renews_at - datetime.utcnow()).days))


@bp.route("/settings", methods=["POST"])
@lgu_only
def save_system_settings():
    threshold = request.form.get("spike_threshold", type=float)
    current = get_settings()["spike_threshold"]
    if threshold is not None and threshold != current and not plans.allows("custom_threshold"):
        return plans.upgrade_redirect("custom_threshold", url_for("lgu.profile"))
    if threshold is None:
        threshold = current
    if not 1 <= threshold <= 200:
        flash("Spike threshold must be between 1 and 200.", "danger")
        return redirect(url_for("lgu.profile"))
    save_settings(
        spike_threshold=threshold,
        email_notifications=bool(request.form.get("email_notifications")),
        sms_alerts=bool(request.form.get("sms_alerts")),
    )
    log_action(current_user, "settings_changed", f"Spike threshold {threshold:g}%")
    flash("System settings saved.", "success")
    return redirect(url_for("lgu.profile"))


@bp.route("/logs")
@lgu_only
def logs():
    days = plans.limit("log_days")
    since = datetime.utcnow() - timedelta(days=days) if days else None
    entries = sorted((l for l in AuditLog.all() if since is None or l.created_at >= since),
                     key=lambda l: l.created_at, reverse=True)[:100]
    return render_template("lgu_logs.html", entries=entries, log_days=days, plan=plans.plan())