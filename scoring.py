"""
scoring.py — Deal Score, Fake Detection, Rental Yield
Used by scraper.py and migrate.py.
No external dependencies.
"""

from datetime import datetime, timezone
from typing import Optional


# ── Rental yield benchmarks by district (Tbilisi 2024 data) ──────────────────
RENTAL_BENCHMARKS = {
    "Saburtalo":    {"monthly_usd_per_m2": 8.5,  "yield_pct": 7.2},
    "Vake":         {"monthly_usd_per_m2": 11.0, "yield_pct": 6.8},
    "Vera":         {"monthly_usd_per_m2": 10.0, "yield_pct": 7.0},
    "Mtatsminda":   {"monthly_usd_per_m2": 9.5,  "yield_pct": 6.5},
    "Isani":        {"monthly_usd_per_m2": 6.5,  "yield_pct": 8.1},
    "Didube":       {"monthly_usd_per_m2": 6.0,  "yield_pct": 7.8},
    "Gldani":       {"monthly_usd_per_m2": 5.0,  "yield_pct": 8.8},
    "Nadzaladevi":  {"monthly_usd_per_m2": 5.5,  "yield_pct": 8.4},
    "Chughureti":   {"monthly_usd_per_m2": 7.0,  "yield_pct": 7.5},
    "Samgori":      {"monthly_usd_per_m2": 5.0,  "yield_pct": 8.6},
    "Old Tbilisi":  {"monthly_usd_per_m2": 10.5, "yield_pct": 7.2},
    "Ortachala":    {"monthly_usd_per_m2": 5.5,  "yield_pct": 8.0},
    "Varketili":    {"monthly_usd_per_m2": 4.5,  "yield_pct": 9.0},
    "Nutsubidze":   {"monthly_usd_per_m2": 7.5,  "yield_pct": 7.3},
    "Didi Dighomi": {"monthly_usd_per_m2": 7.0,  "yield_pct": 7.6},
    "Temqa":        {"monthly_usd_per_m2": 5.5,  "yield_pct": 8.3},
    "Lisi":         {"monthly_usd_per_m2": 8.0,  "yield_pct": 6.9},
    "Digomi":       {"monthly_usd_per_m2": 7.0,  "yield_pct": 7.4},
}
DEFAULT_BENCHMARK = {"monthly_usd_per_m2": 7.0, "yield_pct": 7.5}


# ══════════════════════════════════════════════════════════════════════════════
# DEAL SCORE  (0–100)
# ══════════════════════════════════════════════════════════════════════════════

def calculate_deal_score(
    price_per_m2:     Optional[float],
    neighborhood_avg: Optional[float],
    scraped_at:       Optional[str]  = None,
    has_image:        bool           = False,
    also_on_count:    int            = 0,
    is_fake_flagged:  bool           = False,
) -> Optional[int]:
    """
    Returns 0–100. Higher = better deal.
    Returns None if there's not enough data to score.
    """
    if not price_per_m2 or price_per_m2 <= 0:
        return None

    if is_fake_flagged:
        return 10  # always low score for flagged listings

    score = 50.0  # neutral baseline

    # ── Price vs neighbourhood average (biggest factor, ±35 pts) ─────────────
    if neighborhood_avg and neighborhood_avg > 0:
        discount = (neighborhood_avg - price_per_m2) / neighborhood_avg
        # discount > 0 means cheaper than average (good)
        # discount < 0 means more expensive (bad)
        score += discount * 100
        score  = max(score, 5)   # floor — even overpriced listings get some score

    # ── Recency bonus (up to +15 pts) ─────────────────────────────────────────
    if scraped_at:
        try:
            ts    = datetime.fromisoformat(scraped_at.replace("Z", "+00:00"))
            hours = (datetime.now(timezone.utc) - ts).total_seconds() / 3600
            if hours < 2:    score += 15
            elif hours < 6:  score += 10
            elif hours < 12: score += 5
            elif hours < 24: score += 2
        except Exception:
            pass

    # ── Data quality bonus (up to +10 pts) ────────────────────────────────────
    if has_image:      score += 5
    if also_on_count:  score += min(also_on_count * 3, 10)  # multi-site = confirmed

    return max(0, min(100, round(score)))


def score_label(score: Optional[int]) -> str:
    if score is None:       return ""
    if score >= 80:         return "Great Deal"
    if score >= 65:         return "Good Value"
    if score >= 50:         return "Fair"
    if score >= 35:         return "Above Average"
    return "Overpriced"


def score_color(score: Optional[int]) -> str:
    if score is None:  return "#64748b"
    if score >= 80:    return "#22c55e"   # green
    if score >= 65:    return "#84cc16"   # lime
    if score >= 50:    return "#f59e0b"   # amber
    if score >= 35:    return "#f97316"   # orange
    return "#ef4444"                       # red


# ══════════════════════════════════════════════════════════════════════════════
# FAKE / SUSPICIOUS DETECTION
# ══════════════════════════════════════════════════════════════════════════════

SUSPICIOUS_PHRASES = [
    "urgent", "must sell", "owner abroad", "quick sale",
    "price negotiable", "direct owner", "no agents",
    "will not last", "below market",
]

def compute_fake_score(
    listing:          dict,
    neighborhood_avg: Optional[float] = None,
) -> float:
    """
    Returns 0.0–1.0 probability of being a fake/bait listing.
    > 0.5 = flag it.
    """
    flags = 0.0

    price    = listing.get("price_per_m2") or 0
    price_usd = listing.get("price_usd") or listing.get("price") or 0

    # Bait price — suspiciously cheap vs neighbourhood
    if neighborhood_avg and price > 0:
        ratio = price / neighborhood_avg
        if ratio < 0.45:   flags += 3.0   # very suspicious
        elif ratio < 0.60: flags += 1.5

    # No photo
    if not listing.get("image"):
        flags += 0.8

    # Round price (e.g. exactly $50,000)
    try:
        if price_usd and int(price_usd) % 5000 == 0:
            flags += 0.3
    except Exception:
        pass

    # Suspicious words in title
    title_lower = (listing.get("title") or "").lower()
    for phrase in SUSPICIOUS_PHRASES:
        if phrase in title_lower:
            flags += 0.7
            break

    # Only on one low-trust site
    also_on = listing.get("also_on")
    if isinstance(also_on, str):
        import json
        try: also_on = json.loads(also_on)
        except: also_on = []
    source = listing.get("source","")
    if not also_on and source in ("livo", "binebi"):
        flags += 0.5

    return min(1.0, flags / 6.0)


# ══════════════════════════════════════════════════════════════════════════════
# RENTAL YIELD ESTIMATE
# ══════════════════════════════════════════════════════════════════════════════

def estimate_rental(listing: dict) -> Optional[dict]:
    """
    Returns rental estimate dict or None if not enough data.
    """
    area      = listing.get("area")
    price_usd = listing.get("price_usd") or listing.get("price")
    district  = listing.get("district","")

    if not area or not price_usd:
        return None

    try:
        area      = float(area)
        price_usd = int(price_usd)
        if area < 15 or price_usd < 5000:
            return None
    except Exception:
        return None

    bench   = RENTAL_BENCHMARKS.get(district, DEFAULT_BENCHMARK)
    monthly = round(area * bench["monthly_usd_per_m2"])
    annual  = monthly * 12

    # Adjust for currency
    cur = listing.get("currency","GEL")
    if cur == "GEL":
        price_usd = round(price_usd / 2.7)
    elif cur == "EUR":
        price_usd = round(price_usd * 1.08)

    if price_usd <= 0:
        return None

    gross_yield = round((annual / price_usd) * 100, 1)
    payback     = round(price_usd / annual, 1)

    return {
        "monthly_rental": monthly,
        "annual_rental":  annual,
        "gross_yield":    gross_yield,
        "payback_years":  payback,
        "currency":       "USD",
        "district":       district,
    }


# ══════════════════════════════════════════════════════════════════════════════
# APPLY ALL SCORES TO A LISTING DICT
# ══════════════════════════════════════════════════════════════════════════════

def enrich_listing(listing: dict, neighborhood_avg: Optional[float] = None) -> dict:
    """
    Add deal_score, fake_score, rental estimate to a listing dict.
    Called by scraper before saving.
    """
    # Deal score
    listing["deal_score"] = calculate_deal_score(
        price_per_m2=listing.get("price_per_m2"),
        neighborhood_avg=neighborhood_avg,
        scraped_at=listing.get("scraped_at"),
        has_image=bool(listing.get("image")),
        also_on_count=len(listing.get("also_on") or []),
    )

    # Fake score
    fake  = compute_fake_score(listing, neighborhood_avg)
    listing["fake_score"]      = round(fake, 2)
    listing["is_fake_flagged"] = 1 if fake >= 0.5 else 0

    # Rental yield (embedded in listing for fast display)
    rental = estimate_rental(listing)
    if rental:
        listing["rental_monthly"] = rental["monthly_rental"]
        listing["rental_yield"]   = rental["gross_yield"]
        listing["payback_years"]  = rental["payback_years"]

    return listing
