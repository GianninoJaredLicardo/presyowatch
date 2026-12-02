"""
Update SRP baselines from an Excel/CSV price list (LGU SRP Baselines page).

Reuses the forgiving listing importer to find the commodity and price columns,
matches each row to a registered commodity, and records a new SRP for every
price that changed. Commodities that aren't registered yet are added.
"""
import re
from datetime import date

from models import DtiSrp, Product
from utils.csv_import import parse_listing_file
from utils.helpers import latest_srp_by_product

_PAREN = re.compile(r"\(([^)]*)\)")


def _key(s):
    return " ".join(re.sub(r"[^a-z0-9ñ ]+", " ", (s or "").lower()).split())


def _keys_for(name):
    """'Red Onion (Sibuyas Pula)' -> {'red onion sibuyas pula', 'red onion', 'sibuyas pula'}"""
    keys = {_key(name)}
    base = _PAREN.sub(" ", name)
    keys.add(_key(base))
    for inner in _PAREN.findall(name):
        keys.add(_key(inner))
    return {k for k in keys if k}


def build_matcher(products):
    exact, loose = {}, {}
    for p in products:
        exact[_key(p.product_name)] = p
        for k in _keys_for(p.product_name):
            loose.setdefault(k, []).append(p)

    def match(name):
        k = _key(name)
        if k in exact:
            return exact[k], None
        hits = {p.product_id: p for kk in _keys_for(name) for p in loose.get(kk, [])}
        if len(hits) == 1:
            return next(iter(hits.values())), None
        if not hits:
            # "Garlic" -> "Garlic (Bawang) Local", "Garlic (Bawang) Imported": a name that starts registered ones
            hits = {p.product_id: p for kk, ps in loose.items() if kk.startswith(k + " ") for p in ps}
        if len(hits) == 1:
            return next(iter(hits.values())), None
        if len(hits) > 1:
            names = sorted(p.product_name for p in hits.values())
            return None, "matches more than one commodity (" + ", ".join(names[:3]) + ("…" if len(names) > 3 else "") + ")"
        return None, None
    return match


def apply_srp_file(raw, filename, source_label):
    """Returns a summary dict. Raises ValueError with a user-facing message if the file can't be read."""
    rows, skipped, _info = parse_listing_file(raw, filename, default_category="Other")
    products = Product.all()
    match = build_matcher(products)
    current = latest_srp_by_product()
    today = date.today()

    updated, added, unchanged, ambiguous, seen = [], [], 0, [], set()
    for r in rows:
        name, price = r["name"].strip(), round(float(r["price"]), 2)
        p, problem = match(name)
        if problem:
            ambiguous.append(f"{name} {problem}")
            continue
        if p is None:
            p = Product(product_name=name, unit=(r.get("unit") or "kg"),
                        category=(r.get("category") or "Other")).save()
            products.append(p)
            match = build_matcher(products)
            added.append(p.product_name)
        if p.product_id in seen:
            continue  # the same commodity twice in one file: the first row wins
        seen.add(p.product_id)
        old = current.get(p.product_id)
        if old is not None and round(float(old.srp_price), 2) == price:
            unchanged += 1
            continue
        DtiSrp(product_id=p.product_id, srp_price=price, bulletin_date=today, source=source_label).save()
        updated.append({"id": p.product_id, "name": p.product_name, "old": float(old.srp_price) if old else None, "new": price})
    # A blank price means "no change" (e.g. untouched rows of the downloaded template), not a problem.
    skipped = [s for s in skipped if not s.endswith("has no price")]
    return {"updated": updated, "added": added, "unchanged": unchanged, "ambiguous": ambiguous, "skipped": skipped}
