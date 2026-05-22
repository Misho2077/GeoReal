"""
telegram_bot.py — GeoReal Telegram Alert Bot
Sends real-time property alerts to users via Telegram.

Setup:
1. Message @BotFather on Telegram -> /newbot -> get your token
2. Set TELEGRAM_BOT_TOKEN in your environment or .env file
3. Users get their chat_id by messaging @userinfobot

Usage (standalone test):
    python telegram_bot.py test <chat_id>
"""

import io
import json
import os
import sys
import urllib.request
import urllib.parse
import urllib.error
from pathlib import Path

if sys.platform == "win32":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

# ── Load .env file from project folder ────────────────────────────────────────
# This runs before anything else so the token is always available.
def _load_env():
    env_path = Path(__file__).parent / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and val:
            os.environ.setdefault(key, val)

_load_env()

# ── Config ────────────────────────────────────────────────────────────────────

BOT_TOKEN    = os.getenv("8638379477:AAGJXQj67iPYY8UiBwJZ5xLhs3RKJcwX7XA", "") or "8638379477:AAGJXQj67iPYY8UiBwJZ5xLhs3RKJcwX7XA"
TELEGRAM_API = "https://api.telegram.org/bot"

DATA_DIR       = Path("data")
TG_USERS_FILE  = DATA_DIR / "telegram_users.json"

DATA_DIR.mkdir(exist_ok=True)
if not TG_USERS_FILE.exists():
    TG_USERS_FILE.write_text("[]", encoding="utf-8")

# ── File helpers ──────────────────────────────────────────────────────────────

def _read_tg_users() -> list:
    try:
        return json.loads(TG_USERS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []

def _write_tg_users(data: list):
    TG_USERS_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )

# ── Core Telegram API call (pure stdlib, no httpx/requests needed) ────────────

def _tg_post(method: str, payload: dict) -> dict:
    """Call a Telegram Bot API method. Returns parsed JSON response."""
    if not BOT_TOKEN:
        print("[telegram] No BOT_TOKEN set — skipping", flush=True)
        return {"ok": False, "error": "no token"}

    url  = f"{TELEGRAM_API}{BOT_TOKEN}/{method}"
    data = json.dumps(payload).encode("utf-8")
    req  = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        print(f"[telegram] HTTP {e.code}: {body}", flush=True)
        return {"ok": False, "error": body}
    except Exception as exc:
        print(f"[telegram] Error: {exc}", flush=True)
        return {"ok": False, "error": str(exc)}

# ── Send functions ─────────────────────────────────────────────────────────────

def send_message(chat_id: str, text: str) -> bool:
    """Send a plain text message."""
    res = _tg_post("sendMessage", {
        "chat_id":    chat_id,
        "text":       text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    })
    return res.get("ok", False)

def send_listing_alert(chat_id: str, listing: dict, alert_name: str) -> bool:
    """
    Send a rich listing alert message with photo.
    Falls back to text-only if no image is available.
    """
    price    = listing.get("price", "")
    currency = listing.get("currency", "GEL")
    district = listing.get("district", "Tbilisi")
    title    = listing.get("title", "New listing")[:120]
    url      = listing.get("url", "")
    source   = listing.get("source_label", listing.get("source", ""))
    image    = listing.get("image", "")
    area     = listing.get("area")
    rooms    = listing.get("rooms")

    # Format price with per-m2 if area available
    price_line = f"<b>${int(price):,}</b> {currency}" if price else "Price: N/A"
    if area and price:
        try:
            ppm2 = int(int(price) / float(area))
            price_line += f"  <i>(${ppm2:,}/m²)</i>"
        except Exception:
            pass

    details = []
    if rooms: details.append(f"{rooms} rooms")
    if area:  details.append(f"{area} m²")
    details_line = " · ".join(details) if details else ""

    caption = (
        f"🔔 <b>Alert: {alert_name}</b>\n\n"
        f"🏠 {title}\n\n"
        f"📍 {district}\n"
        f"💰 {price_line}\n"
        + (f"📐 {details_line}\n" if details_line else "")
        + f"🌐 {source}\n\n"
        f'<a href="{url}">View listing</a>'
    )

    # Try sending with photo first
    if image and image.startswith("http"):
        res = _tg_post("sendPhoto", {
            "chat_id":    chat_id,
            "photo":      image,
            "caption":    caption,
            "parse_mode": "HTML",
        })
        if res.get("ok"):
            return True
        # Photo failed (bad URL etc) — fall through to text

    # Text-only fallback
    res = _tg_post("sendMessage", {
        "chat_id":    chat_id,
        "text":       caption,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    })
    return res.get("ok", False)

def send_welcome(chat_id: str, name: str = ""):
    """Send welcome message when user registers their Telegram."""
    text = (
        f"👋 Welcome{' ' + name if name else ''} to <b>GeoReal Alerts</b>!\n\n"
        "You'll receive real-time notifications here whenever a new listing "
        "matches your alert rules.\n\n"
        "Go back to the GeoReal dashboard to set up your alerts."
    )
    send_message(chat_id, text)

# ── User management ───────────────────────────────────────────────────────────

def register_telegram_user(user_id: str, chat_id: str, username: str = "") -> bool:
    """Link a GeoReal user_id to a Telegram chat_id."""
    users = _read_tg_users()
    # Remove any existing entry for this user
    users = [u for u in users if u.get("user_id") != user_id]
    users.append({
        "user_id":  user_id,
        "chat_id":  str(chat_id),
        "username": username,
    })
    _write_tg_users(users)
    return True

def get_chat_id(user_id: str) -> str | None:
    """Return Telegram chat_id for a GeoReal user_id, or None."""
    users = _read_tg_users()
    entry = next((u for u in users if u.get("user_id") == user_id), None)
    return entry["chat_id"] if entry else None

def notify_user(user_id: str, listing: dict, alert_name: str) -> bool:
    """Send a listing alert to a user's Telegram if they have one linked."""
    chat_id = get_chat_id(user_id)
    if not chat_id:
        return False
    return send_listing_alert(chat_id, listing, alert_name)

def notify_all_matching(new_listings: list, alerts: list) -> int:
    """
    Called after every scrape. Match new listings against alerts,
    send Telegram message for each match.
    Returns count of messages sent.
    """
    if not BOT_TOKEN:
        return 0

    sent = 0
    active = [a for a in alerts if a.get("active", True)]

    for alert in active:
        for listing in new_listings:
            if _listing_matches(listing, alert):
                ok = notify_user(alert["user_id"], listing, alert["name"])
                if ok:
                    sent += 1
                    print(
                        f"[telegram] Sent alert '{alert['name']}' "
                        f"to user {alert['user_id'][:8]}...",
                        flush=True,
                    )
    return sent

def _listing_matches(listing: dict, alert: dict) -> bool:
    """Same matching logic as main.py but standalone."""
    try:
        price    = int(listing.get("price", 0) or 0)
        currency = listing.get("currency", "GEL")
        price_usd = price / 2.7 if currency == "GEL" else price
    except Exception:
        price_usd = 0

    if alert.get("max_price") and price_usd > alert["max_price"]:
        return False
    if alert.get("min_price") and price_usd < alert["min_price"]:
        return False

    dist_filter = (alert.get("district") or "").lower().strip()
    if dist_filter and dist_filter not in listing.get("district", "").lower():
        return False

    src_filter = (alert.get("source") or "").lower().strip()
    if src_filter and src_filter != listing.get("source", "").lower():
        return False

    return True

# ── CLI test ──────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] != "test":
        print("Usage: python telegram_bot.py test <chat_id>")
        sys.exit(1)

    chat_id = sys.argv[2]
    print(f"Sending test message to chat_id: {chat_id}")

    ok = send_listing_alert(chat_id, {
        "title":        "3-room apartment, Saburtalo Plaza",
        "price":        "68000",
        "currency":     "USD",
        "district":     "Saburtalo",
        "area":         87,
        "rooms":        3,
        "source_label": "MyHome.ge",
        "url":          "https://www.myhome.ge",
        "image":        "https://images.unsplash.com/photo-1545324418-cc1a3fa10c00?w=600",
    }, alert_name="Test Alert")

    print("Sent!" if ok else "Failed — check your BOT_TOKEN and chat_id")
