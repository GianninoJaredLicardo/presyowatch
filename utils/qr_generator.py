"""
QR Code generation utility.

Two use cases from the capstone scope:
1. Consumer-facing QR: links to the public price-search page for a specific
   market so shoppers can scan a poster at the market entrance and instantly
   see current verified prices.
2. LGU verification QR: encodes a report_id so an LGU field officer can scan
   a vendor's printed slip / sticker and jump straight to that report's
   verification page.
"""
import io
import ipaddress
import socket
from urllib.parse import urlsplit, urlunsplit

import qrcode
from flask import current_app, request

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}


def _lan_ip():
    """This computer's address on the local network (no traffic is actually sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def _is_ip(host):
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def public_base_url():
    """Base URL that phones scanning a QR code can actually open.

    1. On the live site, the public address the page was opened with. That address is
       known to reach this app, so a mistyped/old PUBLIC_BASE_URL can't break QR codes.
    2. Otherwise (testing on this computer) PUBLIC_BASE_URL, when set.
    3. Otherwise the local address — "localhost"/"127.0.0.1" only works on this computer,
       so it is swapped for the computer's Wi-Fi address.
    """
    parts = urlsplit(request.url_root)
    host = (parts.hostname or "").lower()
    is_public_domain = (host not in LOCAL_HOSTS and "." in host and not _is_ip(host)
                        and not host.endswith((".local", ".internal")))
    if is_public_domain:
        # Public sites are served over https; behind a proxy the request may look like http.
        return urlunsplit(parts._replace(scheme="https", path="/", query="", fragment=""))
    configured = current_app.config.get("PUBLIC_BASE_URL")
    if configured:
        return configured.rstrip("/") + "/"
    if host in LOCAL_HOSTS:
        ip = _lan_ip()
        if ip:
            netloc = f"{ip}:{parts.port}" if parts.port else ip
            parts = parts._replace(netloc=netloc)
    return urlunsplit(parts)


def is_local_network_url(url):
    """True when the URL only works for devices on the same network (e.g. 192.168.x.x)."""
    host = urlsplit(url).hostname or ""
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return host.lower() in LOCAL_HOSTS or host.endswith(".local")


def generate_qr_bytes(data: str) -> bytes:
    """Return PNG bytes for a QR code encoding `data`."""
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=2,
    )
    qr.add_data(data)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#0f5132", back_color="white")

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf.getvalue()


def market_price_search_url(base_url: str, market_id: int) -> str:
    return f"{base_url.rstrip('/')}/prices/search?market_id={market_id}"


def vendor_qr_url(base_url: str, vendor_id: int, version: int = 0) -> str:
    """version > 0 after the LGU issued a new QR code; older printed codes no longer match."""
    url = f"{base_url.rstrip('/')}/vendor/{vendor_id}?src=qr"
    return f"{url}&k={version}" if version else url


def report_verification_url(base_url: str, report_id: int) -> str:
    return f"{base_url.rstrip('/')}/lgu/reports/{report_id}"


# ---- Printable vendor QR card -------------------------------------------------------------------
GREEN, GREEN_DARK, INK, MUTED, CREAM = (31, 122, 69), (15, 81, 50), (29, 42, 31), (107, 116, 102), (243, 245, 240)


def _font(size):
    from PIL import ImageFont
    return ImageFont.load_default(size=size)


def _wrap(draw, text, font, max_width, max_lines=2):
    words, lines, cur = (text or "").split(), [], ""
    for w in words:
        trial = f"{cur} {w}".strip()
        if draw.textlength(trial, font=font) <= max_width or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        while lines[-1] and draw.textlength(lines[-1] + "…", font=font) > max_width:
            lines[-1] = lines[-1][:-1]
        lines[-1] += "…"
    return lines


def vendor_qr_card(url, store_name, market_name=None, verified=False):
    """A printable card (PNG) for the vendor's stall: title, QR code and instructions."""
    from PIL import Image, ImageDraw

    W, H = 1000, 1500
    img = Image.new("RGB", (W, H), CREAM)
    d = ImageDraw.Draw(img)
    cx = W // 2

    def text(y, s, size, fill, bold=False):
        f = _font(size)
        d.text((cx, y), s, font=f, fill=fill, anchor="mt", stroke_width=2 if bold else 0, stroke_fill=fill)
        return f

    # Card body
    d.rounded_rectangle((40, 40, W - 40, H - 40), radius=48, fill="white", outline=(222, 229, 214), width=3)
    # Header band
    d.rounded_rectangle((40, 40, W - 40, 250), radius=48, fill=GREEN)
    d.rectangle((40, 200, W - 40, 250), fill=GREEN)
    # Simple logo mark: a price tag inside a circle
    d.ellipse((cx - 205, 85, cx - 135, 155), fill="white")
    d.polygon([(cx - 190, 105), (cx - 162, 105), (cx - 148, 120), (cx - 162, 135), (cx - 190, 135)], fill=GREEN)
    d.ellipse((cx - 184, 116, cx - 176, 124), fill="white")
    d.text((cx - 115, 120), "PresyoWatch", font=_font(60), fill="white", anchor="lm", stroke_width=2, stroke_fill="white")
    text(185, "Verified market prices", 32, (214, 236, 222))

    # Title: the store name
    y = 300
    f = _font(76)
    for line in _wrap(d, store_name or "Vendor", f, W - 180):
        d.text((cx, y), line, font=f, fill=INK, anchor="mt", stroke_width=2, stroke_fill=INK)
        y += 92
    if market_name:
        text(y + 4, market_name, 36, MUTED)
        y += 56
    if verified:
        label = "LGU Verified Vendor"
        fv = _font(32)
        tw = d.textlength(label, font=fv)
        bx0, bx1 = cx - tw / 2 - 58, cx + tw / 2 + 26
        d.rounded_rectangle((bx0, y + 14, bx1, y + 70), radius=28, fill=(229, 238, 251))
        ccx = bx0 + 34
        d.ellipse((ccx - 16, y + 26, ccx + 16, y + 58), fill=(47, 98, 196))
        d.line([(ccx - 8, y + 42), (ccx - 2, y + 49), (ccx + 9, y + 35)], fill="white", width=5)
        d.text((ccx + 26, y + 42), label, font=fv, fill=(47, 98, 196), anchor="lm", stroke_width=1, stroke_fill=(47, 98, 196))
        y += 84

    # Call to action
    y += 26
    text(y, "SCAN TO SEE OUR PRICES", 40, GREEN, bold=True)
    y += 70

    # QR code in a framed panel
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=16, border=2)
    qr.add_data(url)
    qr.make(fit=True)
    q = qr.make_image(fill_color=GREEN_DARK, back_color="white").convert("RGB")
    pad = 26
    side = max(380, min(600, H - 260 - y - 2 * pad))  # leave room for the instructions and footer
    q = q.resize((side, side), Image.NEAREST)
    d.rounded_rectangle((cx - side // 2 - pad, y, cx + side // 2 + pad, y + side + 2 * pad), radius=36,
                        fill="white", outline=GREEN, width=6)
    img.paste(q, (cx - side // 2, y + pad))
    y += side + 2 * pad + 40

    # Instructions + footer
    text(y, "Open your phone camera and point it at the code", 30, MUTED)
    d.line((140, H - 150, W - 140, H - 150), fill=(228, 233, 222), width=2)
    host = urlsplit(url).netloc or "PresyoWatch"
    text(H - 125, f"Live prices, reviews and more on {host}", 26, MUTED)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
