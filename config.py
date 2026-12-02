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


# LGU subscription plans (payments are simulated; no real gateway is connected).
PLANS = {
    "monthly": {
        "name": "Monthly", "price": 999, "days": 30, "period": "month", "markets": 5,
        "features": ["Full price monitoring", "Up to 5 markets", "PDF/CSV export",
                     "Vendor management", "Unlimited reports", "Automated alerts", "LGU dashboard"],
        "excluded": ["Priority support", "Custom branding"],
    },
    "quarterly": {
        "name": "Quarterly", "price": 2499, "days": 91, "period": "quarter", "markets": 10,
        "features": ["Full price monitoring", "Up to 10 markets", "PDF/CSV export",
                     "Vendor management", "Unlimited reports", "Automated alerts",
                     "LGU dashboard", "Priority support"],
        "excluded": ["Custom branding"],
    },
    "annual": {
        "name": "Annual", "price": 8999, "days": 365, "period": "year", "markets": None,
        "features": ["Full price monitoring", "Unlimited markets", "PDF/CSV export",
                     "Vendor management", "Unlimited reports", "Automated alerts",
                     "LGU dashboard", "Priority support", "Custom branding"],
        "excluded": [],
    },
}
