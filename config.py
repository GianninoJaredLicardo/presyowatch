import os
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = os.path.abspath(os.path.dirname(__file__))


def _normalize_base_url(value):
    """'presyowatch.onrender.com/' -> 'https://presyowatch.onrender.com'.
    Without a scheme, phones treat the QR code as plain text instead of a link."""
    value = (value or "").strip().strip('"\'').rstrip("/")
    if value and "://" not in value:
        local = value.split(":")[0] in ("localhost", "127.0.0.1") or value.startswith("192.168.")
        value = ("http://" if local else "https://") + value
    return value


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY") or "presyowatch-dev-secret-change-me"

    # Firebase service account, either as a file path (local) or as the full JSON
    # text (hosting platforms, where the key file isn't uploaded). If neither is set,
    # Google Application Default Credentials are used (e.g. on Cloud Run).
    FIREBASE_CREDENTIALS = os.environ.get("FIREBASE_CREDENTIALS")
    FIREBASE_CREDENTIALS_JSON = os.environ.get("FIREBASE_CREDENTIALS_JSON")

    # Public address that QR codes point to, e.g. https://presyowatch.example.com
    # Leave empty while testing: QR codes then use this computer's Wi-Fi address,
    # so phones on the same Wi-Fi can open them.
    PUBLIC_BASE_URL = _normalize_base_url(os.environ.get("PUBLIC_BASE_URL", ""))

    # Over HTTPS, only send the login cookie over encrypted connections.
    SESSION_COOKIE_SECURE = PUBLIC_BASE_URL.startswith("https://")
    REMEMBER_COOKIE_SECURE = SESSION_COOKIE_SECURE
    SESSION_COOKIE_SAMESITE = "Lax"
    REMEMBER_COOKIE_HTTPONLY = True

    # Xendit payments for LGU subscriptions (https://dashboard.xendit.co → Settings → API keys).
    # TESTING ONLY: only xnd_development_... keys are accepted, so no real money is ever charged.
    # Takes priority over PayMongo when both are set.
    XENDIT_SECRET_KEY = os.environ.get("XENDIT_SECRET_KEY", "").strip()
    XENDIT_CALLBACK_TOKEN = os.environ.get("XENDIT_CALLBACK_TOKEN", "").strip()
    XENDIT_METHODS = os.environ.get("XENDIT_METHODS", "")  # e.g. "GCASH,PAYMAYA,CREDIT_CARD"; empty = all enabled

    # PayMongo payments for LGU subscriptions (https://dashboard.paymongo.com/developers).
    # Without a secret key, payments are simulated. Use sk_test_... keys while testing.
    PAYMONGO_SECRET_KEY = os.environ.get("PAYMONGO_SECRET_KEY", "").strip()
    PAYMONGO_WEBHOOK_SECRET = os.environ.get("PAYMONGO_WEBHOOK_SECRET", "").strip()
    PAYMONGO_METHODS = os.environ.get("PAYMONGO_METHODS", "card,gcash,paymaya")

    UPLOAD_FOLDER = os.path.join(BASE_DIR, "static", "uploads")
    EXPORT_FOLDER = os.path.join(BASE_DIR, "exports")
    MAX_CONTENT_LENGTH = 5 * 1024 * 1024  # 5 MB max photo upload

    # Business rule: flag a report as a possible price spike / gouging
    # when it exceeds the recent market average (or DTI SRP) by this ratio.
    SPIKE_THRESHOLD_PERCENT = 20.0

    # Number of days considered "recent" when computing the rolling
    # market average used for spike detection.
    RECENT_WINDOW_DAYS = 14


# LGU subscription plans. Each billing period is a tier with its own limits and features.
#   limits: None = unlimited.  access: features this tier can use (see PLAN_FEATURES for labels).
# Everything not listed in PLAN_FEATURES (dashboard, report verification, price-spike alerts,
# vendor management, flagged vendors, SRP single-price edits, price comparison) is in every plan.
PLANS = {
    "monthly": {
        "name": "Basic", "billing": "Monthly", "price": 999, "days": 30, "period": "month",
        "tagline": "For a single market office getting started",
        "limits": {"markets": 80, "exports": 100, "log_days": 7},
        "access": set(),
    },
    "quarterly": {
        "name": "Standard", "billing": "Quarterly", "price": 2499, "days": 91, "period": "quarter",
        "tagline": "For LGUs that coordinate with DTI",
        "limits": {"markets": 150, "exports": 300, "log_days": 30},
        "access": {"excel_export", "share_dti", "escalate_dti", "srp_upload", "qr_zip"},
    },
    "annual": {
        "name": "Premium", "billing": "Annual", "price": 8999, "days": 365, "period": "year",
        "tagline": "Everything, with no limits",
        "limits": {"markets": None, "exports": None, "log_days": None},
        "access": {"excel_export", "share_dti", "escalate_dti", "srp_upload", "qr_zip", "custom_threshold"},
    },
}

# Rows of the plan comparison table: (key, label, kind). kind "limit" reads PLANS[..]["limits"][key],
# kind "feature" checks PLANS[..]["access"], kind "all" is included in every plan.
PLAN_FEATURES = [
    ("core", "Price monitoring dashboard, report verification and price-spike alerts", "all"),
    ("vendors", "Vendor management, flagged vendors and price comparison", "all"),
    ("markets", "Markets for QR codes and market reports", "limit"),
    ("exports", "Report downloads per billing period", "limit"),
    ("excel_export", "Excel (.xlsx) reports (PDF and CSV are in every plan)", "feature"),
    ("share_dti", "Share reports with DTI", "feature"),
    ("escalate_dti", "Escalate price spikes to DTI", "feature"),
    ("srp_upload", "Update SRP baselines from Excel/CSV", "feature"),
    ("qr_zip", "Download all market QR codes at once (.zip)", "feature"),
    ("custom_threshold", "Custom price-spike threshold", "feature"),
    ("log_days", "System log history", "limit"),
]

# One-time fee a vendor pays to apply for the Verified badge (test payments only).
# After it is paid, the LGU (or an administrator) reviews the store and approves the badge.
VENDOR_BADGE_FEE = float(os.environ.get("VENDOR_BADGE_FEE") or 299)
