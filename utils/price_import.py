"""
LGU market-price upload: an Excel/CSV price-monitoring sheet becomes verified price reports.

Each row needs a commodity and a price. The market and the monitoring date come from the
row's own Market / Date columns when the file has them, otherwise from the choices on the
upload form. Uploaded prices are LGU-verified, so they show up right away in price trends,
price search, comparisons and the DTI monitor. Prices far above the recent average or SRP
still raise a price-spike alert for the LGU dashboard.
"""
import re
from datetime import date, datetime, timedelta

from config import Config
from models import Alert, Market, PriceReport, Product
from utils.csv_import import parse_listing_file
from utils.helpers import get_settings
from utils.spike_detection import evaluate_report
from utils.srp_import import _key, build_matcher

SOURCE = "LGU price monitoring"
_DATE_FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%d-%b-%Y", "%d %b %Y",
                 "%b %d, %Y", "%b %d %Y", "%B %d, %Y", "%B %d %Y", "%d %B %Y")


def parse_date(text):
    """'2026-12-03', '12/03/2026', 'Dec 3, 2026', an Excel date cell ('2026-12-03 00:00:00') or an
    Excel serial number ('46359'). None when it can't be read."""
    t = (text or "").strip()
    if not t:
        return None
    t = re.sub(r"[T ]\d{1,2}:\d{2}(:\d{2})?(\.\d+)?$", "", t).strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            pass
    if t.isdigit() and 30000 < int(t) < 80000:  # Excel serial date
        return date(1899, 12, 30) + timedelta(days=int(t))
    return None


def _market_matcher(markets):
    by_key = {_key(m.market_name): m for m in markets}

    def match(name):
        k = _key(name)
        if not k:
            return None
        if k in by_key:
            return by_key[k]
        # "Carbon" -> "Carbon Public Market"; "Taboan Public Market, Cebu City" -> "Taboan Public Market"
        hits = [m for mk, m in by_key.items() if mk.startswith(k + " ") or k.startswith(mk + " ") or f" {k} " in f" {mk} "]
        return hits[0] if len(hits) == 1 else None
    return match


def apply_price_file(raw, filename, user, default_market_id=None, default_date=None, allowed_markets=None):
    """Saves the file's prices as verified reports. Returns a summary dict.
    allowed_markets: market ids this LGU's plan covers (None = all).
    Raises ValueError with a user-facing message when the file can't be read."""
    rows, skipped, _info = parse_listing_file(raw, filename, default_category="Other")
    match_product = build_matcher(Product.all())
    markets = Market.all()
    match_market = _market_matcher(markets)
    default_market = next((m for m in markets if m.market_id == default_market_id), None)
    today = date.today()
    default_date = default_date or today
    threshold = get_settings()["spike_threshold"]
    now = datetime.utcnow()

    # Prices already on file, so uploading the same sheet twice doesn't double-count.
    existing = {(r.product_id, r.market_id, r.report_date, round(float(r.price), 2))
                for r in PriceReport.find(("report_date", ">=", today - timedelta(days=400)))}

    saved, spikes, duplicates, problems, seen = [], [], 0, [], set()
    skipped = [s for s in skipped if not s.endswith("has no price")]  # blank template rows: nothing to report
    for r in rows:
        name, price = r["name"].strip(), round(float(r["price"]), 2)
        product, why = match_product(name)
        if product is None:
            problems.append(f"{name}: {why}" if why else f"{name} isn't a registered commodity")
            continue

        if r.get("market"):
            market = match_market(r["market"])
            if market is None:
                problems.append(f"{name}: market \"{r['market']}\" not found")
                continue
        elif default_market is not None:
            market = default_market
        else:
            problems.append(f"{name}: no market (add a Market column or choose a market)")
            continue
        if allowed_markets is not None and market.market_id not in allowed_markets:
            problems.append(f"{name}: {market.market_name} isn't covered by your plan")
            continue

        day = parse_date(r.get("date")) if r.get("date") else default_date
        if day is None:
            problems.append(f"{name}: date \"{r['date']}\" couldn't be read")
            continue
        if day > today:
            problems.append(f"{name}: date {day:%b %d, %Y} is in the future")
            continue

        key = (product.product_id, market.market_id, day, price)
        if key in existing or key in seen:
            duplicates += 1
            continue
        seen.add(key)

        report = PriceReport(
            user_id=user.user_id, product_id=product.product_id, market_id=market.market_id,
            commodity_name=product.product_name, market_name=market.market_name, price=price,
            report_date=day, status="verified", verified_by=user.user_id, verified_at=now,
            verification_notes=f"Uploaded by {user.org_name or user.full_name} ({filename})"[:500],
            vendor_name=SOURCE,
        ).save()
        is_spike, pct, reason, baseline = evaluate_report(report, threshold, Config.RECENT_WINDOW_DAYS)
        report.spike_percent = pct
        if is_spike:
            report.is_spike = True
            Alert(report_id=report.report_id, message=reason, vendor_name=SOURCE, severity="high" if pct >= 50 else "medium",
                  product_name=product.product_name, market_name=market.market_name, reported_price=price,
                  baseline=round(baseline, 2), spike_percent=pct, status="open").save()
            spikes.append(f"{product.product_name} at {market.market_name} (+{pct:.0f}%)")
        report.save()
        saved.append({"id": report.report_id, "name": product.product_name, "unit": product.unit,
                      "market": market.market_name, "date": day, "price": price, "spike": is_spike})

    return {"saved": saved, "spikes": spikes, "duplicates": duplicates, "problems": problems + skipped}
