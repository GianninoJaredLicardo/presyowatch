"""
Vendor price comparison: every vendor's current price for a commodity, ranked,
with the vendor average and the DTI SRP. Used by the Compare page and the
"How my prices compare" card on the vendor dashboard.
"""
from collections import defaultdict

from models import Listing, Market, Product, User
from utils.helpers import latest_srp_by_product


def _norm(s):
    return (s or "").strip().lower()


def _collect(city=None, market_id=None):
    """Active vendors' listings grouped by commodity: {product_id: [row, ...]}."""
    products = Product.index()
    by_name = {_norm(p.product_name): p for p in products.values()}
    markets = Market.index()
    vendors = {v.user_id: v for v in User.find(role="vendor") if v.vendor_status != "suspended"}
    rows = defaultdict(list)
    for l in Listing.all():
        v = vendors.get(l.vendor_id)
        if v is None or not l.price:
            continue
        # Linked listings, or unlinked ones whose name is exactly a registered commodity.
        p = products.get(l.product_id) if l.product_id else by_name.get(_norm(l.name))
        if p is None:
            continue
        m = markets.get(v.market_id)
        if city and (m is None or m.city != city):
            continue
        if market_id and v.market_id != market_id:
            continue
        rows[p.product_id].append({
            "listing_id": l.listing_id, "vendor_id": v.user_id,
            "vendor": v.business_name or v.full_name or f"Vendor #{v.user_id}",
            "verified": bool(v.is_verified_vendor), "flagged": bool(l.is_price_flagged),
            "market": m.market_name if m else "—", "city": m.city if m else (v.city or ""),
            "price": float(l.price), "unit": l.unit or p.unit or "unit", "updated": l.updated_at,
        })
    return products, rows


def _same_unit(product, items):
    """Only compare like with like: keep the commodity's unit (or the most common one)."""
    if not items:
        return items, 0
    target = _norm(product.unit)
    keep = [r for r in items if _norm(r["unit"]) == target]
    if not keep:
        counts = defaultdict(int)
        for r in items:
            counts[_norm(r["unit"])] += 1
        target = max(counts, key=counts.get)
        keep = [r for r in items if _norm(r["unit"]) == target]
    return keep, len(items) - len(keep)


def compare_product(product_id, city=None, market_id=None):
    """Ranked vendor prices for one commodity, or None if it doesn't exist."""
    products, rows = _collect(city, market_id)
    product = products.get(product_id)
    if product is None:
        return None
    items, other_units = _same_unit(product, rows.get(product_id, []))
    items.sort(key=lambda r: (r["price"], r["vendor"].lower()))
    srp_entry = latest_srp_by_product().get(product_id)
    srp = float(srp_entry.srp_price) if srp_entry else None
    prices = [r["price"] for r in items]
    avg = sum(prices) / len(prices) if prices else None
    lo, hi = (min(prices), max(prices)) if prices else (None, None)
    for i, r in enumerate(items, 1):
        r["rank"] = i
        r["vs_avg"] = (r["price"] - avg) / avg * 100 if avg else 0
        r["above_srp"] = srp is not None and r["price"] > srp
        r["cheapest"] = r["price"] == lo
    return {
        "product": product, "unit": items[0]["unit"] if items else product.unit,
        "vendors": items, "count": len(items), "other_units": other_units,
        "avg": avg, "low": lo, "high": hi, "srp": srp,
        "savings": (hi - lo) if prices else 0,
        "above_srp": sum(1 for r in items if r["above_srp"]),
    }


def overview(city=None, market_id=None):
    """One row per commodity that vendors sell: vendor count, price range, average, SRP."""
    products, rows = _collect(city, market_id)
    srps = latest_srp_by_product()
    out = []
    for pid, items in rows.items():
        p = products[pid]
        items, _ = _same_unit(p, items)
        if not items:
            continue
        prices = [r["price"] for r in items]
        cheapest = min(items, key=lambda r: r["price"])
        srp = float(srps[pid].srp_price) if pid in srps else None
        out.append({
            "product": p, "unit": items[0]["unit"], "count": len(items),
            "low": min(prices), "high": max(prices), "avg": sum(prices) / len(prices),
            "cheapest": cheapest["vendor"], "srp": srp,
            "above_srp": sum(1 for x in prices if srp is not None and x > srp),
        })
    out.sort(key=lambda o: (-o["count"], o["product"].product_name.lower()))
    return out


def my_position(vendor_id, limit=None):
    """For a vendor's own items: their rank and price vs the other vendors' average."""
    products, rows = _collect()
    out = []
    for pid, all_items in rows.items():
        mine = [r for r in all_items if r["vendor_id"] == vendor_id]
        if not mine:
            continue
        items, _ = _same_unit(products[pid], all_items)
        me = next((r for r in items if r["vendor_id"] == vendor_id), None)
        if me is None:
            continue
        others = [r["price"] for r in items if r["vendor_id"] != vendor_id]
        ranked = sorted(r["price"] for r in items)
        out.append({
            "product": products[pid], "price": me["price"], "unit": me["unit"],
            "rank": ranked.index(me["price"]) + 1, "count": len(items),
            "others_avg": sum(others) / len(others) if others else None,
            "vs_avg": ((me["price"] - sum(others) / len(others)) / (sum(others) / len(others)) * 100) if others else None,
        })
    # Items with competition first, most expensive relative to others first.
    out.sort(key=lambda o: (o["others_avg"] is None, -(o["vs_avg"] or 0)))
    return out[:limit] if limit else out
