"""Which online payment provider the LGU subscription uses: Xendit, PayMongo, or none (simulated)."""
from utils import paymongo, xendit

PROVIDERS = {"xendit": xendit, "paymongo": paymongo}
LABELS = {"xendit": "Xendit", "paymongo": "PayMongo"}
ERRORS = (xendit.XenditError, paymongo.PayMongoError)


def active():
    """Name of the provider with a key configured (Xendit first), or None to keep payments simulated."""
    for name in ("xendit", "paymongo"):
        if PROVIDERS[name].enabled():
            return name
    return None


def module(name):
    return PROVIDERS.get(name or "paymongo", paymongo)


def label(name):
    return LABELS.get(name, "the payment page")
