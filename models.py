from datetime import date, datetime, timezone

from flask import abort
from flask_login import UserMixin
from google.cloud.firestore_v1 import transactional
from google.cloud.firestore_v1.base_query import FieldFilter
from werkzeug.security import generate_password_hash, check_password_hash

from extensions import get_db
from utils import read_cache


@transactional
def _bump_counter(transaction, ref):
    snap = ref.get(transaction=transaction)
    value = (snap.get("value") if snap.exists else 0) + 1
    transaction.set(ref, {"value": value})
    return value


def _to_firestore(value):
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    return value


class Model:
    """
    Minimal Firestore document mapper. Each subclass is one collection; the
    document ID is the integer primary key (as a string), allocated from a
    per-collection counter so URLs and displayed IDs stay short and readable.

    Only equality filters (and range filters on a single field) are sent to
    Firestore, so no composite indexes are needed. Sorting and cross-field
    filtering happen in Python.
    """

    collection = ""
    id_field = ""
    defaults = {}  # field name -> default value (or zero-arg callable)
    date_fields = ()  # stored in Firestore as ISO-8601 strings

    def __init__(self, **kwargs):
        setattr(self, self.id_field, kwargs.pop(self.id_field, None))
        for name, default in self.defaults.items():
            if name in kwargs:
                value = kwargs.pop(name)
            else:
                value = default() if callable(default) else default
            setattr(self, name, value)
        if kwargs:
            raise TypeError(f"Unknown fields for {type(self).__name__}: {', '.join(kwargs)}")

    # ---- serialization -------------------------------------------------
    def to_dict(self):
        data = {self.id_field: getattr(self, self.id_field)}
        for name in self.defaults:
            data[name] = _to_firestore(getattr(self, name))
        return data

    @classmethod
    def _from_snapshot(cls, snap):
        data = snap.to_dict()
        # Ignore fields this version doesn't know (e.g. left by an older/newer deploy) instead of
        # failing to load the document, which would break every page that reads it.
        known = cls.defaults.keys() | {cls.id_field}
        data = {k: v for k, v in data.items() if k in known}
        for name in cls.date_fields:
            if isinstance(data.get(name), str):
                data[name] = date.fromisoformat(data[name])
        for name, value in data.items():
            if isinstance(value, datetime) and value.tzinfo is not None:
                data[name] = value.astimezone(timezone.utc).replace(tzinfo=None)
        return cls(**data)

    # ---- persistence ---------------------------------------------------
    @classmethod
    def _col(cls):
        return get_db().collection(cls.collection)

    def save(self):
        if getattr(self, self.id_field) is None:
            db = get_db()
            counter = db.collection("counters").document(self.collection)
            setattr(self, self.id_field, _bump_counter(db.transaction(), counter))
        try:
            self._col().document(str(getattr(self, self.id_field))).set(self.to_dict())
        finally:
            read_cache.invalidate(self.collection)
        return self

    def delete(self):
        try:
            self._col().document(str(getattr(self, self.id_field))).delete()
        finally:
            read_cache.invalidate(self.collection)

    # ---- read cache (see utils/read_cache.py) --------------------------
    def _clone(self):
        """Copy handed to callers, so changing a result never changes the cached one."""
        new = object.__new__(type(self))
        new.__dict__.update({k: (v.copy() if isinstance(v, (list, dict)) else v) for k, v in self.__dict__.items()})
        return new

    @classmethod
    def _cached(cls, key, load):
        """Return a cached query result, or run load() and cache it. Results are Model objects,
        lists of them, None or ints; objects are cloned on the way out."""
        hit, value = read_cache.get(cls.collection, key)
        if not hit:
            gen = read_cache.generation(cls.collection)
            value = load()
            read_cache.put(cls.collection, key, value, gen)
        if isinstance(value, list):
            return [o._clone() for o in value]
        if isinstance(value, Model):
            return value._clone()
        return value

    # ---- querying ------------------------------------------------------
    @classmethod
    def _query(cls, conditions, equals):
        query = cls._col()
        for field, op, value in conditions:
            query = query.where(filter=FieldFilter(field, op, _to_firestore(value)))
        for field, value in equals.items():
            query = query.where(filter=FieldFilter(field, "==", _to_firestore(value)))
        return query

    @classmethod
    def find(cls, *conditions, **equals):
        """conditions: (field, op, value) tuples; equals: field=value equality filters."""
        key = repr(("find", conditions, sorted(equals.items())))
        return cls._cached(key, lambda: [cls._from_snapshot(s) for s in cls._query(conditions, equals).stream()])

    @classmethod
    def all(cls):
        return cls.find()

    @classmethod
    def first(cls, **equals):
        def load():
            for snap in cls._query((), equals).limit(1).stream():
                return cls._from_snapshot(snap)
            return None
        return cls._cached(repr(("first", sorted(equals.items()))), load)

    @classmethod
    def count(cls, **equals):
        def load():
            result = cls._query((), equals).count(alias="n").get()
            return int(result[0][0].value)
        return cls._cached(repr(("count", sorted(equals.items()))), load)

    @classmethod
    def get(cls, id_):
        def load():
            snap = cls._col().document(str(id_)).get()
            return cls._from_snapshot(snap) if snap.exists else None
        return cls._cached(repr(("get", str(id_))), load)

    @classmethod
    def get_or_404(cls, id_):
        obj = cls.get(id_)
        if obj is None:
            abort(404)
        return obj

    @classmethod
    def index(cls):
        """All documents of this collection keyed by their integer ID."""
        return {getattr(o, cls.id_field): o for o in cls.all()}


class User(UserMixin, Model):
    collection = "users"
    id_field = "user_id"
    defaults = {
        "full_name": None,               # "First Middle Last", kept for display
        "first_name": None,
        "middle_name": None,             # "N/A" when the person has no middle name
        "last_name": None,
        "email": None,
        "password_hash": None,
        "role": "resident",             # resident | vendor | lgu_staff | dti_da | admin
        "city": None,                    # Cebu City | Lapu-Lapu City
        "contact_number": None,
        "is_verified_vendor": False,
        "subscription_status": "trial",  # active | inactive | trial
        "is_active_flag": True,
        "disabled_at": None,             # set when an administrator disables the account
        "created_at": datetime.utcnow,
        "address": None,
        "business_name": None,
        "business_address": None,
        "market_id": None,
        "vendor_status": "active",       # pending | active | suspended (vendors only)
        "vendor_verified_at": None,
        "badge_paid_at": None,           # vendor paid the Verified badge fee; waiting for LGU review
        "badge_payment_id": None,
        # Vendor QR code. The LGU can revoke it (printed copies stop working); issuing a new one
        # bumps qr_version, so codes printed before the revoke stay dead.
        "qr_version": 0,
        "qr_revoked_at": None,
        "qr_revoked_reason": None,
        "qr_revoked_by": None,
        # Legacy whole-vendor overpricing flag. Unused now (flags are per listing) but kept so
        # existing user documents that still have these fields keep loading.
        "is_price_flagged": False,
        "price_flag_reason": None,
        "price_flagged_at": None,
        "org_name": None,
        "division": None,
        "contact_person": None,
        "profile_pic": None,
        "cover_photo": None,             # vendor's store photo, shown on their profile and public page             # NEW — path to profile picture
        "application_status": None,      # pending | approved | rejected (LGU / DTI-DA sign-ups only)
        # Resident "Recent Activity" feed: items before activity_cleared_at are hidden ("Clear all"),
        # plus individually dismissed item keys (capped; emptied on every "Clear all").
        "activity_cleared_at": None,
        "hidden_activity": list,
    }

    # Flask-Login requires get_id(); primary key column name differs from "id"
    def get_id(self):
        return str(self.user_id)

    @property
    def is_active(self):
        return self.is_active_flag

    def set_password(self, raw_password):
        self.password_hash = generate_password_hash(raw_password)

    def check_password(self, raw_password):
        return check_password_hash(self.password_hash, raw_password)

    def inactive_reason(self):
        """Why this account can't sign in: (message, flash category). None if it is active."""
        if self.is_active_flag:
            return None
        disabled = ("Your account has been disabled by the PresyoWatch administrator. "
                    "Please contact the administrator if you think this is a mistake.", "danger")
        if self.disabled_at:
            return disabled
        if self.role == "vendor" and self.vendor_status == "suspended":
            return "Your vendor account has been suspended. Please contact your LGU.", "danger"
        if self.role not in ("lgu_staff", "dti_da"):
            return disabled  # only staff sign-ups wait for approval; anyone else inactive was disabled
        if self.application_status == "rejected":
            return "Your access request was not approved. Please contact the PresyoWatch administrator.", "danger"
        return "Your account is pending administrator approval.", "warning"

    def is_lgu_or_agency(self):
        return self.role in ("lgu_staff", "dti_da", "admin")


class Market(Model):
    collection = "markets"
    id_field = "market_id"
    defaults = {
        "market_name": None,
        "city": None,
        "address": None,       # for text-based markets
        "latitude": None,
        "longitude": None,
    }


class Product(Model):
    collection = "products"
    id_field = "product_id"
    defaults = {
        "product_name": None,
        "unit": "kg",
        "category": "General",
    }


class DtiSrp(Model):
    collection = "dti_srp"
    id_field = "srp_id"
    defaults = {
        "product_id": None,
        "srp_price": None,
        "bulletin_date": None,
        "source": "DTI SRP Bulletin",
    }
    date_fields = ("bulletin_date",)


class PriceReport(Model):
    collection = "price_reports"
    id_field = "report_id"
    defaults = {
        "user_id": None,
        "product_id": None,
        "market_id": None,
        "commodity_name": None,        # text commodity name
        "market_name": None,            # text market name
        "price": None,
        "photo_path": None,
        "report_date": None,
        "status": "pending",            # pending | verified | rejected | flagged
        "is_spike": False,
        "spike_percent": None,
        "verified_by": None,
        "verified_at": None,
        "created_at": datetime.utcnow,
        "verification_notes": None,
        "vendor_name": None,
        "vendor_id": None,               # the reported stall (consumer reports), so LGU decisions reach the vendor
        "listing_id": None,              # the reported item at that stall
        "vendor_action": None,           # what the LGU decision did to the vendor (shown on the report)
    }
    date_fields = ("report_date",)

    @property
    def needs_review(self):
        """Still waiting for an LGU decision: pending, or auto-flagged by spike detection
        (status "flagged" but no LGU officer has decided it yet)."""
        return self.status == "pending" or (self.status == "flagged" and not self.verified_by)


class Alert(Model):
    collection = "alerts"
    id_field = "alert_id"
    defaults = {
        "report_id": None,
        "message": None,
        "severity": "medium",           # low | medium | high
        "status": "open",               # open | acknowledged | escalated | resolved
        "product_name": None,
        "market_name": None,
        "vendor_name": None,             # the stall whose price spiked (or the source, e.g. LGU price monitoring)
        "vendor_id": None,               # set when the spike is from a registered vendor
        "enforcement": None,             # what the LGU did about it (warned / flagged / suspended / dismissed)
        "reported_price": None,
        "baseline": None,
        "spike_percent": None,
        "is_resolved": False,
        "resolved_by": None,
        "created_at": datetime.utcnow,
        "resolved_at": None,
        # DTI case handling, once an LGU escalates the alert
        "escalated_at": None,
        "dti_status": None,             # None | new | investigating | closed
        "dti_notes": None,
        "dti_outcome": None,            # notice_issued | price_justified | vendor_complied | no_violation | other
        "dti_handled_by": None,
        "dti_updated_at": None,
    }


class DtiNotice(Model):
    """Notice of price violation issued by DTI to a vendor (Price Act, RA 7581)."""
    collection = "dti_notices"
    id_field = "notice_id"
    defaults = {
        "vendor_id": None,
        "listing_id": None,
        "product_id": None,
        "product_name": None,
        "price": None,                  # vendor's price when the notice was issued
        "srp": None,
        "alert_id": None,               # the escalated case it came from, if any
        "message": None,
        "status": "issued",             # issued | complied | closed
        "issued_by": None,
        "created_at": datetime.utcnow,
        "complied_at": None,
    }


class ReportExport(Model):
    collection = "report_exports"
    id_field = "export_id"
    defaults = {
        "generated_by": None,
        "file_type": None,              # pdf | csv
        "file_path": None,
        "date_from": None,
        "date_to": None,
        "created_at": datetime.utcnow,
        "title": None,
        "market_id": None,
        "size_bytes": 0,
        "shared_with_agency": False,
    }
    date_fields = ("date_from", "date_to")


class Listing(Model):
    collection = "listings"
    id_field = "listing_id"
    defaults = {
        "vendor_id": None,
        "name": None,
        "category": "General",
        "unit": "kg",
        "price": None,
        "prev_price": None,
        "stock_status": "in_stock",     # in_stock | low_stock | out_of_stock
        "product_id": None,             # optional link to a tracked commodity
        "lgu_warning": None,            # overpricing notice sent by the LGU from Flagged Vendors
        "lgu_warned_at": None,          # a later updated_at (vendor changed the price) clears it
        "is_price_flagged": False,      # this commodity is flagged by the LGU for overpricing (shown to shoppers)
        "price_flag_reason": None,
        "price_flagged_at": None,
        "updated_at": datetime.utcnow,
        "created_at": datetime.utcnow,
    }


class Review(Model):
    collection = "reviews"
    id_field = "review_id"
    defaults = {
        "vendor_id": None,
        "user_id": None,
        "user_name": None,
        "rating": 5,
        "comment": None,
        "reply": None,
        "is_flagged": False,
        "created_at": datetime.utcnow,
    }


class PriceAlertRule(Model):
    collection = "price_alert_rules"
    id_field = "rule_id"
    defaults = {
        "user_id": None,
        "product_id": None,
        "direction": "above",           # above | below
        "threshold": None,
        "is_triggered": False,
        "triggered_price": None,
        "triggered_at": None,
        "created_at": datetime.utcnow,
    }


class ScanEvent(Model):
    collection = "scan_events"
    id_field = "scan_id"
    defaults = {"vendor_id": None, "created_at": datetime.utcnow}


class Subscription(Model):
    collection = "subscriptions"
    id_field = "sub_id"
    defaults = {
        "user_id": None,
        "plan": "quarterly",            # monthly | quarterly | annual
        "status": "active",             # active | cancelled
        "started_at": datetime.utcnow,
        "renews_at": None,
        "payment_type": None,           # card | gcash | maya | bank
        "payment_label": None,
        "payment_last4": None,
        "payment_expiry": None,
        "qr_generated": 0,
    }


class BillingRecord(Model):
    collection = "billing_records"
    id_field = "record_id"
    defaults = {
        "user_id": None,
        "description": None,
        "amount": None,
        "status": "paid",
        "created_at": datetime.utcnow,
    }


@transactional
def _claim_pending(transaction, ref, updates):
    snap = ref.get(transaction=transaction)
    if not snap.exists or snap.get("status") != "pending":
        return False
    transaction.update(ref, {"status": "paid", **updates})
    return True


class Payment(Model):
    """One checkout (Xendit, PayMongo or the simulated QR): an LGU subscription renewal or plan change,
    or a vendor's Verified badge fee."""
    collection = "payments"
    id_field = "payment_id"
    defaults = {
        "user_id": None,
        "purpose": "renew",           # renew | plan | vendor_badge
        "plan": None,
        "amount": None,
        "checkout_id": None,            # Xendit invoice id or PayMongo checkout session id
        "provider": "paymongo",         # xendit | paymongo | simulated (QR test checkout)
        "sim_token": None,              # secret in the simulated checkout's QR code
        "status": "pending",          # pending | paid | cancelled
        "method": None,
        "method_label": None,
        "last4": None,
        "paymongo_payment_id": None,
        "created_at": datetime.utcnow,
        "paid_at": None,
    }

    def claim(self, **updates):
        """Marks a pending payment paid. True only for the one caller that did it,
        so the return page and the webhook can't both apply the same payment."""
        db = get_db()
        updates["paid_at"] = datetime.utcnow()
        try:
            ok = _claim_pending(db.transaction(), self._col().document(str(self.payment_id)), updates)
        finally:
            read_cache.invalidate(self.collection)
        if ok:
            self.status = "paid"
            for k, v in updates.items():
                setattr(self, k, v)
        return ok


class AuditLog(Model):
    collection = "audit_logs"
    id_field = "log_id"
    defaults = {
        "user_id": None,
        "user_name": None,
        "action": None,
        "detail": None,
        "created_at": datetime.utcnow,
    }

class Notification(Model):
    collection = "notifications"
    id_field = "notification_id"
    defaults = {
        "user_id": None,
        "title": None,
        "message": None,
        "link": None,                   # in-app path opened when the notification is tapped
        "icon": "bell",                 # FontAwesome icon name
        "tone": "info",                 # info | good | warn | bad
        "is_read": False,
        "created_at": datetime.utcnow,
    }
