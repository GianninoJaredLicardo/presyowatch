import io
import csv
from datetime import date, datetime, timedelta

from flask import Blueprint, abort, render_template, request, redirect, url_for, flash, Response
from flask_login import current_user

from config import VENDOR_BADGE_FEE
from models import BillingRecord, DtiNotice, Listing, Market, Payment, Product, Review, ScanEvent, User
from utils.helpers import log_action, refresh_rules_for_product, role_required, vendor_stats
from utils import file_store
from utils.commodities import CATEGORIES
from utils.compare import my_position
from utils.csv_import import parse_listing_file
from utils.notifications import notify, notify_role, settle_dti_notices
from utils.qr_generator import generate_qr_bytes, is_local_network_url, public_base_url, vendor_qr_url
from utils import payment_gateway as gateway
from utils.spike_detection import create_report

bp = Blueprint("vendor", __name__)
vendor_only = role_required("vendor")



def _my_listings():
    return sorted(Listing.find(vendor_id=current_user.user_id), key=lambda l: l.name.lower())


def _own_listing(listing_id):
    listing = Listing.get_or_404(listing_id)
    if listing.vendor_id != current_user.user_id:
        abort(403)
    return listing


def _apply_price(listing, new_price):
    if new_price == listing.price:
        return None
    listing.prev_price = listing.price
    listing.price = new_price
    listing.updated_at = datetime.utcnow()
    listing.save()
    settle_dti_notices({listing.listing_id: listing})
    if listing.product_id:
        refresh_rules_for_product(listing.product_id)
    if listing.product_id and current_user.market_id:
        report, is_spike = create_report(
            current_user.user_id, listing.product_id, current_user.market_id, new_price,
            date.today(), vendor_name=current_user.business_name or current_user.full_name,
            vendor_id=current_user.user_id, listing_id=listing.listing_id,
        )
        return is_spike
    return False


def _weekly_scans():
    since = datetime.utcnow() - timedelta(days=7)
    return sum(1 for s in ScanEvent.find(vendor_id=current_user.user_id) if s.created_at >= since)


@bp.route("/dashboard")
@vendor_only
def dashboard():
    listings = _my_listings()
    by_id = {l.listing_id: l for l in listings}
    settle_dti_notices(by_id)  # notices whose price is back within SRP are marked complied
    dti_notices = [n for n in DtiNotice.find(vendor_id=current_user.user_id, status="issued") if n.listing_id in by_id]
    reviews = sorted(Review.find(vendor_id=current_user.user_id), key=lambda r: r.created_at, reverse=True)
    return render_template(
        "vendor_dashboard.html",
        listings=listings,
        dti_notices=dti_notices,
        my_compare=my_position(current_user.user_id, limit=5),
        flagged_items=[l for l in listings if l.is_price_flagged],
        # LGU price warnings from Flagged Vendors; one clears once the vendor updates that listing.
        warnings=[l for l in listings if l.lgu_warned_at and l.lgu_warned_at >= (l.updated_at or l.lgu_warned_at)],
        stats=vendor_stats(current_user.user_id),
        scans=_weekly_scans(),
        reviews=reviews[:2],
        market=Market.get(current_user.market_id) if current_user.market_id else None,
        badge_fee=VENDOR_BADGE_FEE,
    )


@bp.route("/listings")
@vendor_only
def listings():
    q = request.args.get("q", "").strip().lower()
    items = [l for l in _my_listings() if not q or q in l.name.lower()]
    return render_template("vendor_listings.html", listings=items, q=request.args.get("q", ""))


# ---- CSV TEMPLATE DOWNLOAD ----
@bp.route("/listings/template")
@vendor_only
def download_template():
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Item Name", "Category", "Price", "Unit"])
    writer.writerow(["Premium Rice", "Rice & Corn", "52.00", "kg"])
    writer.writerow(["Red Onion (Sibuyas Pula)", "Spices", "120.00", "kg"])
    
    response = Response(output.getvalue(), mimetype="text/csv")
    response.headers["Content-Disposition"] = "attachment; filename=presyowatch_listing_template.csv"
    return response


# ---- CSV IMPORT ----
@bp.route("/listings/import", methods=["POST"])
@vendor_only
def import_listings():
    file = request.files.get("csv_file")
    if not file or not file.filename:
        flash("Please choose a CSV or Excel file to import.", "danger")
        return redirect(url_for("vendor.listings"))
    if not file.filename.lower().endswith((".csv", ".tsv", ".txt", ".xlsx", ".xlsm", ".xls")):
        flash(f"\"{file.filename}\" isn't a supported file. Please upload a CSV or Excel (.xlsx) file.", "danger")
        return redirect(url_for("vendor.listings"))

    try:
        rows, skipped, _cols = parse_listing_file(file.stream.read(), file.filename)
    except ValueError as e:
        flash(f"Couldn't import \"{file.filename}\". {e}", "danger")
        return redirect(url_for("vendor.listings"))
    except Exception:
        flash(f"Couldn't read \"{file.filename}\". Please check that the file isn't damaged and try again.", "danger")
        return redirect(url_for("vendor.listings"))

    imported = 0
    try:
        for r in rows:
            r["stock_status"] = "in_stock"  # stock is no longer tracked
            Listing(vendor_id=current_user.user_id, updated_at=datetime.utcnow(), **r).save()
            imported += 1
    except Exception:
        flash(f"Something went wrong while saving. Only {imported} of {len(rows)} "
              f"{_plural(len(rows), 'product')} were added. Please try again.", "danger")
        return redirect(url_for("vendor.listings"))

    log_action(current_user, "listings_imported", f"{file.filename}: added {imported}, skipped {len(skipped)}")
    flash(f"{imported} {_plural(imported, 'product')} added to your listings from \"{file.filename}\".", "success")
    if skipped:
        shown = "; ".join(skipped[:3]) + (f"; and {len(skipped) - 3} more" if len(skipped) > 3 else "")
        flash(f"{len(skipped)} {_plural(len(skipped), 'row')} {'was' if len(skipped) == 1 else 'were'} "
              f"not added because of missing or invalid details: {shown}.", "warning")

    return redirect(url_for("vendor.listings"))


def _plural(n, word):
    return word if n == 1 else word + "s"


@bp.route("/listings/new", methods=["GET", "POST"])
@bp.route("/listings/<int:listing_id>/edit", methods=["GET", "POST"])
@vendor_only
def listing_form(listing_id=None):
    listing = _own_listing(listing_id) if listing_id else None
    products = sorted(Product.all(), key=lambda p: p.product_name.lower())

    if request.method == "POST":
        price = request.form.get("price", type=float)
        category = request.form.get("category", "").strip()[:50]
        unit = request.form.get("unit", "kg").strip()[:20] or "kg"
        choice = request.form.get("product_choice", "")

        # Item: one of the registered commodities, or typed in ("new") when it isn't listed.
        product = Product.get(int(choice)) if choice.isdigit() else None
        if product is not None:
            name = product.product_name
        elif choice == "new":
            name = request.form.get("name", "").strip()[:100]
            product = next((p for p in products if p.product_name.lower() == name.lower()), None) if name else None
            if product is None and name:
                product = Product(product_name=name, unit=unit, category=category or "Other").save()
        else:
            name = ""

        if not category or not name or price is None or not price > 0:
            flash("Choose a category and an item, and enter a valid price.", "danger")
            return redirect(request.url)
        product_id = product.product_id if product else None

        if listing is None:
            listing = Listing(vendor_id=current_user.user_id, price=price)
            listing.save()
            new_price = None
        else:
            new_price = price

        listing.name = name
        listing.category = category
        listing.unit = unit
        listing.stock_status = "in_stock"  # stock is no longer tracked
        listing.product_id = product_id
        listing.updated_at = datetime.utcnow()
        listing.save()

        if new_price is not None:
            _apply_price(listing, new_price)
        elif product_id and current_user.market_id:
            create_report(
                current_user.user_id, product_id, current_user.market_id, price,
                date.today(), vendor_name=current_user.business_name or current_user.full_name,
                vendor_id=current_user.user_id, listing_id=listing.listing_id,
            )

        if product_id and new_price is None:
            refresh_rules_for_product(product_id)
        log_action(current_user, "listing_saved", name)
        flash(f"{name} saved.", "success")
        return redirect(url_for("vendor.listings"))

    # Registered categories (the common list first), each with its registered items.
    def label(c):
        c = (c or "").strip()
        if c.lower() in ("", "other", "others", "general", "misc"):
            return "Other"
        return c if c in CATEGORIES else c.title()

    counts = {}
    for p in products:
        counts[label(p.category)] = counts.get(label(p.category), 0) + 1
    counts.setdefault("Other", 0)
    order = {c: i for i, c in enumerate(CATEGORIES)}
    category_options = [{"name": c, "count": n} for c, n in
                        sorted(counts.items(), key=lambda kv: (order.get(kv[0], 98 if kv[0] != "Other" else 99), kv[0].lower()))]
    product_options = [{"id": p.product_id, "name": p.product_name, "unit": p.unit or "kg", "category": label(p.category)}
                       for p in products]

    selected_category, selected_item = "", None
    if listing:
        linked = Product.get(listing.product_id) if listing.product_id else None
        if linked:
            selected_category, selected_item = label(linked.category), linked.product_id
        else:
            cat = label(listing.category)
            selected_category, selected_item = (cat if cat in counts else "Other"), "new"
    return render_template("listing_form.html", listing=listing, category_options=category_options,
                           product_options=product_options, selected_category=selected_category,
                           selected_item=selected_item)


@bp.route("/listings/<int:listing_id>/delete", methods=["POST"])
@vendor_only
def delete_listing(listing_id):
    listing = _own_listing(listing_id)
    listing.delete()
    flash(f"'{listing.name}' removed.", "info")
    return redirect(url_for("vendor.listings"))


@bp.route("/prices")
@vendor_only
def prices():
    return render_template("vendor_prices.html", listings=_my_listings())


@bp.route("/prices/<int:listing_id>/update", methods=["POST"])
@vendor_only
def update_price(listing_id):
    listing = _own_listing(listing_id)
    price = request.form.get("price", type=float)
    if price is None or not price > 0:
        flash("Enter a valid price.", "danger")
    else:
        spike = _apply_price(listing, price)
        flash(f"{listing.name} updated to ₱{price:,.2f}.", "success")
        if spike:
            flash("That price is far above the market baseline and was flagged for LGU review.", "warning")
    return redirect(request.referrer or url_for("vendor.prices"))


@bp.route("/prices/bulk", methods=["GET", "POST"])
@vendor_only
def bulk_prices():
    items = _my_listings()
    if request.method == "POST":
        changed = flagged = 0
        for l in items:
            price = request.form.get(f"price_{l.listing_id}", type=float)
            if price is not None and price > 0 and price != l.price:
                changed += 1
                flagged += bool(_apply_price(l, price))
        flash(
            f"{changed} price(s) updated." + (f" {flagged} flagged for LGU review." if flagged else ""),
            "warning" if flagged else "success",
        )
        return redirect(url_for("vendor.prices"))
    return render_template("vendor_bulk.html", listings=items)


@bp.route("/feedback")
@vendor_only
def feedback():
    reviews = sorted(Review.find(vendor_id=current_user.user_id), key=lambda r: r.created_at, reverse=True)
    return render_template(
        "vendor_feedback.html",
        reviews=reviews,
        stats=vendor_stats(current_user.user_id),
        market=Market.get(current_user.market_id) if current_user.market_id else None,
    )


@bp.route("/reviews/<int:review_id>/reply", methods=["POST"])
@vendor_only
def reply_review(review_id):
    review = Review.get_or_404(review_id)
    if review.vendor_id == current_user.user_id:
        had_reply = bool(review.reply)
        review.reply = request.form.get("reply", "").strip()[:500] or None
        review.save()
        if review.reply and not had_reply:
            notify(review.user_id, f"{current_user.business_name or current_user.full_name} replied to your review",
                   review.reply[:160], link=f"/vendor/{current_user.user_id}", icon="reply")
        flash("Reply posted.", "success")
    return redirect(url_for("vendor.feedback"))


@bp.route("/reviews/<int:review_id>/flag", methods=["POST"])
@vendor_only
def flag_review(review_id):
    review = Review.get_or_404(review_id)
    if review.vendor_id == current_user.user_id:
        review.is_flagged = True
        review.save()
        flash("Review flagged for LGU moderation.", "info")
    return redirect(url_for("vendor.feedback"))


@bp.route("/profile/cover", methods=["POST"])
@vendor_only
def upload_cover():
    photo = request.files.get("cover_photo")
    if not photo or not photo.filename:
        flash("Please choose a photo of your store.", "danger")
        return redirect(url_for("vendor.profile"))
    try:
        ref = file_store.save_photo(photo, owner_id=current_user.user_id, kind="store_cover", max_side=1600)
    except file_store.InvalidImage:
        flash("That file isn't a valid image. Please choose a JPG or PNG photo.", "danger")
        return redirect(url_for("vendor.profile"))
    old = current_user.cover_photo
    current_user.cover_photo = ref
    current_user.save()
    if file_store.is_stored(old):
        file_store.delete(old)  # don't keep replaced photos around
    log_action(current_user, "cover_photo_updated")
    flash("Store photo updated. Shoppers will see it on your stall page.", "success")
    return redirect(url_for("vendor.profile"))


@bp.route("/profile/cover/remove", methods=["POST"])
@vendor_only
def remove_cover():
    old = current_user.cover_photo
    current_user.cover_photo = None
    current_user.save()
    if file_store.is_stored(old):
        file_store.delete(old)
    flash("Store photo removed.", "info")
    return redirect(url_for("vendor.profile"))


@bp.route("/profile")
@vendor_only
def profile():
    return render_template(
        "vendor_profile.html",
        scans=_weekly_scans(),
        market=Market.get(current_user.market_id) if current_user.market_id else None,
        qr_target=vendor_qr_url(public_base_url(), current_user.user_id, current_user.qr_version or 0),
        qr_local_only=is_local_network_url(public_base_url()),
    )


# ---- Verified badge: pay the fee, then the LGU reviews ------------------------------------------
def badge_state(user):
    """verified | review (fee paid, waiting for the LGU) | unpaid"""
    if user.is_verified_vendor:
        return "verified"
    return "review" if user.badge_paid_at else "unpaid"


def apply_badge_payment(payment, details):
    """The fee is paid: record it and put the store in the LGU's review list."""
    vendor = User.get(payment.user_id)
    if vendor is None:
        return
    now = datetime.utcnow()
    vendor.badge_paid_at, vendor.badge_payment_id = now, payment.payment_id
    vendor.save()
    via = f" via {details['label']} (test)" if details else ""
    BillingRecord(user_id=vendor.user_id, description=f"Verified badge fee — {now:%b %Y}{via}",
                  amount=payment.amount).save()
    name = vendor.business_name or vendor.full_name
    log_action(vendor, "badge_fee_paid", f"₱{float(payment.amount):,.2f}{via}")
    notify(vendor.user_id, "Verification fee received",
           "Thank you! Your LGU will now review your store and approve your Verified badge.",
           link="/vendor/verification", icon="receipt", tone="good")
    notify_role("lgu_staff", f"Badge request: {name}",
                f"{name} paid the verification fee and is waiting for your review.",
                link="/lgu/manage?tab=vendors&status=review", icon="certificate", tone="info")


@bp.route("/verification")
@vendor_only
def verification():
    from routes.lgu import SIM_MINUTES, finalize_payment, sim_expired
    if gateway.active() and not current_user.badge_paid_at:
        # Pick up a payment finished after the vendor left the payment page.
        for p in Payment.find(user_id=current_user.user_id, status="pending"):
            if p.purpose == "vendor_badge" and p.provider != "simulated" and p.checkout_id:
                try:
                    finalize_payment(p)
                except gateway.ERRORS:
                    pass
    sim = None
    pid = request.args.get("pay", type=int)
    p = Payment.get(pid) if pid else None
    if (p and p.user_id == current_user.user_id and p.provider == "simulated" and p.purpose == "vendor_badge"
            and p.status == "pending" and not sim_expired(p)):
        p.seconds_left = max(0, int((p.created_at + timedelta(minutes=SIM_MINUTES) - datetime.utcnow()).total_seconds()))
        sim = p
    u = User.get(current_user.user_id)
    receipt = Payment.get(u.badge_payment_id) if u.badge_payment_id else None
    return render_template("vendor_verification.html", u=u, state=badge_state(u), fee=VENDOR_BADGE_FEE,
                           sim=sim, sim_minutes=SIM_MINUTES, receipt=receipt,
                           gateway_label=gateway.label(gateway.active()) if gateway.active() else None,
                           market=Market.get(u.market_id) if u.market_id else None)


@bp.route("/verification/pay", methods=["POST"])
@vendor_only
def pay_badge_fee():
    import secrets
    state = badge_state(current_user)
    if state != "unpaid":
        flash("You're already verified." if state == "verified" else "Your fee is already paid — your LGU is reviewing your store.", "info")
        return redirect(url_for("vendor.verification"))
    provider = gateway.active()
    if not provider:  # simulated QR checkout (test only)
        for old in Payment.find(user_id=current_user.user_id, status="pending"):
            if old.provider == "simulated":
                old.status = "cancelled"
                old.save()
        payment = Payment(user_id=current_user.user_id, purpose="vendor_badge", amount=VENDOR_BADGE_FEE,
                          provider="simulated", sim_token=secrets.token_urlsafe(18)).save()
        return redirect(url_for("vendor.verification", pay=payment.payment_id), code=303)

    payment = Payment(user_id=current_user.user_id, purpose="vendor_badge", amount=VENDOR_BADGE_FEE,
                      provider=provider).save()
    try:
        checkout_id, checkout_url = gateway.module(provider).create_checkout(
            amount_php=VENDOR_BADGE_FEE, item_name="PresyoWatch Verified badge",
            description="One-time verification fee for a Verified vendor badge",
            reference=f"PW-{payment.payment_id}",
            success_url=url_for("vendor.badge_payment_done", payment_id=payment.payment_id, _external=True),
            cancel_url=url_for("vendor.badge_payment_cancelled", payment_id=payment.payment_id, _external=True),
            email=current_user.email, name=current_user.business_name or current_user.full_name,
            metadata={"payment_id": payment.payment_id, "user_id": current_user.user_id},
        )
    except gateway.ERRORS as e:
        payment.delete()
        flash(f"Couldn't start the payment. {e}", "danger")
        return redirect(url_for("vendor.verification"))
    payment.checkout_id = checkout_id
    payment.save()
    return redirect(checkout_url, code=303)


def _own_badge_payment(payment_id, simulated=True):
    payment = Payment.get_or_404(payment_id)
    if (payment.user_id != current_user.user_id or payment.purpose != "vendor_badge"
            or (simulated and payment.provider != "simulated")):
        abort(404)
    return payment


@bp.route("/verification/payments/<int:payment_id>/qr.png")
@vendor_only
def badge_payment_qr(payment_id):
    payment = _own_badge_payment(payment_id)
    url = public_base_url().rstrip("/") + url_for("payments.sim_pay", token=payment.sim_token)
    return Response(generate_qr_bytes(url), mimetype="image/png", headers={"Cache-Control": "no-store"})


@bp.route("/verification/payments/<int:payment_id>/status")
@vendor_only
def badge_payment_status(payment_id):
    from routes.lgu import sim_expired
    payment = _own_badge_payment(payment_id)
    status = payment.status
    if status == "pending" and sim_expired(payment):
        status = "expired"
    return {"status": status}


@bp.route("/verification/payments/<int:payment_id>/simulate", methods=["POST"])
@vendor_only
def badge_payment_simulate(payment_id):
    """'Simulate scan' button: pay without a phone (for demos)."""
    from routes.lgu import complete_sim_payment
    payment = _own_badge_payment(payment_id)
    if not complete_sim_payment(payment):
        flash("This QR code has expired. Please start the payment again.", "warning")
        return redirect(url_for("vendor.verification"))
    return redirect(url_for("vendor.badge_payment_done", payment_id=payment_id))


@bp.route("/verification/payments/<int:payment_id>/cancel", methods=["POST"])
@vendor_only
def badge_payment_cancel(payment_id):
    payment = _own_badge_payment(payment_id)
    if payment.status == "pending":
        payment.status = "cancelled"
        payment.save()
        flash("Payment cancelled. You weren't charged.", "info")
    return redirect(url_for("vendor.verification"))


@bp.route("/verification/payments/<int:payment_id>/done")
@vendor_only
def badge_payment_done(payment_id):
    from routes.lgu import finalize_payment
    payment = _own_badge_payment(payment_id, simulated=False)
    try:
        paid = finalize_payment(payment)
    except gateway.ERRORS as e:
        flash(f"We couldn't confirm your payment yet. {e} If you were charged, it will be applied automatically.", "warning")
        return redirect(url_for("vendor.verification"))
    if paid:
        flash("Payment received — thank you! Your LGU will now review your store for the Verified badge.", "success")
    else:
        flash("Your payment hasn't been confirmed yet. If you completed it, refresh this page in a minute.", "info")
    return redirect(url_for("vendor.verification"))


@bp.route("/verification/payments/<int:payment_id>/cancelled")
@vendor_only
def badge_payment_cancelled(payment_id):
    flash("Payment cancelled. You weren't charged.", "info")
    return redirect(url_for("vendor.verification"))

