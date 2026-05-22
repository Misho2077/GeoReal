"""
scraper.py — GeoReal Multi-Site Scraper v3
Fixes: correct selectors per site, real image extraction,
       working URLs, auto-runs without manual trigger.
"""

import io
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

if sys.platform == "win32":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

# ── Paths ─────────────────────────────────────────────────────────────────────
DATA_DIR      = Path(__file__).parent / "data"
LISTINGS_FILE = DATA_DIR / "listings.json"
DATA_DIR.mkdir(exist_ok=True)

# ── Constants ──────────────────────────────────────────────────────────────────
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

STEALTH_JS = """
    Object.defineProperty(navigator,'webdriver',{get:()=>undefined});
    Object.defineProperty(navigator,'plugins',{get:()=>[1,2,3,4,5]});
    Object.defineProperty(navigator,'languages',{get:()=>['en-US','en','ka']});
    window.chrome={runtime:{}};
"""

TBILISI_DISTRICTS = [
    "Saburtalo","Vake","Vera","Mtatsminda","Isani","Didube","Gldani",
    "Nadzaladevi","Chughureti","Samgori","Old Tbilisi","Ortachala",
    "Varketili","Temqa","Nutsubidze","Didi Dighomi","Digomi","Lisi","Ponichala",
]

DISTRICT_GEO = {
    "saburtalo":"Saburtalo","საბურთალო":"Saburtalo",
    "vake":"Vake","ვაკე":"Vake",
    "vera":"Vera","ვერა":"Vera",
    "mtatsminda":"Mtatsminda","მთაწმინდა":"Mtatsminda",
    "isani":"Isani","ისანი":"Isani",
    "didube":"Didube","დიდუბე":"Didube",
    "gldani":"Gldani","გლდანი":"Gldani",
    "nadzaladevi":"Nadzaladevi","ნაძალადევი":"Nadzaladevi",
    "chughureti":"Chughureti","ჩუღურეთი":"Chughureti",
    "samgori":"Samgori","სამგორი":"Samgori",
    "old tbilisi":"Old Tbilisi","abanotubani":"Old Tbilisi",
    "avlabari":"Old Tbilisi","ავლაბარი":"Old Tbilisi",
    "ortachala":"Ortachala","ორთაჭალა":"Ortachala",
    "varketili":"Varketili","ვარკეთილი":"Varketili",
    "temqa":"Temqa","თემქა":"Temqa","temka":"Temqa",
    "nutsubidze":"Nutsubidze","ნუცუბიძე":"Nutsubidze",
    "dighomi":"Didi Dighomi","დიღომი":"Didi Dighomi",
    "digomi":"Digomi","დიგომი":"Digomi",
    "lisi":"Lisi","ლისი":"Lisi",
    "ponichala":"Ponichala","პონიჭალა":"Ponichala",
}

SOURCES = {
    # URL targets apartments FOR SALE only, sorted by date descending
    "myhome": {
        "label": "MyHome.ge",
        "color": "#f97316",
        # AdTypeID=1 = For Sale, PrTypeID=1 = Apartment, cities=1 = Tbilisi
        "url":   "https://www.myhome.ge/en/s/Apartments-for-sale-in-Tbilisi?AdTypeID=1&PrTypeID=1&cities=1",
    },
    "ssge": {
        "label": "SS.ge",
        "color": "#3b82f6",
        # For Sale apartments, ordered by newest, USD currency
        "url":   "https://ss.ge/en/real-estate/l/Apartment/For-Sale?orderBy=3&currencyId=2",
    },
    "livo": {
        "label": "Livo.ge",
        "color": "#8b5cf6",
        "url":   "https://livo.ge/en/apartments/for-sale?city=1",
    },
    "place": {
        "label": "Place.ge",
        "color": "#10b981",
        "url":   "https://place.ge/en/flats/buy/",
    },
    "binebi": {
        "label": "Binebi.ge",
        "color": "#ec4899",
        "url":   "https://binebi.ge/en/apartments/?deal_type=sell",
    },
}

# ── Helpers ────────────────────────────────────────────────────────────────────

def normalize_district(text: str) -> str:
    if not text:
        return "Tbilisi"
    t = text.lower()
    for key, name in DISTRICT_GEO.items():
        if key in t:
            return name
    first = text.split("\n")[0].split(",")[0].strip()
    return first[:60] or "Tbilisi"

def clean_price(raw: str):
    if not raw:
        return "", "GEL"
    cur = "GEL"
    if "$" in raw or "usd" in raw.lower():
        cur = "USD"
    elif "€" in raw or "eur" in raw.lower():
        cur = "EUR"
    digits = re.sub(r"[^\d]", "", raw)
    if digits and 1000 <= int(digits) <= 9_999_999:
        return digits, cur
    return "", cur

def is_good_image(url: str) -> bool:
    if not url or not isinstance(url, str):
        return False
    url = url.strip()
    if not url.startswith("http"):
        return False
    bad = ["placeholder","no-photo","nophoto","blank","1x1",
           "pixel","data:image","noimage","default","logo",
           "icon","sprite","loading","lazy-placeholder"]
    ul = url.lower()
    return not any(b in ul for b in bad) and len(url) > 30

def make_id(url: str) -> str:
    import hashlib
    return hashlib.md5(url.strip().encode()).hexdigest()[:14]

def load_existing() -> dict:
    if not LISTINGS_FILE.exists():
        return {}
    try:
        return {i["url"]: i for i in json.loads(LISTINGS_FILE.read_text(encoding="utf-8")) if "url" in i}
    except Exception:
        return {}

def save_all(items: dict):
    ordered = sorted(items.values(), key=lambda x: x.get("scraped_at",""), reverse=True)
    LISTINGS_FILE.write_text(json.dumps(ordered, ensure_ascii=False, indent=2), encoding="utf-8")

def is_new(scraped_at: str, hours: int = 24) -> bool:
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(scraped_at)).total_seconds() < hours*3600
    except Exception:
        return False

# ── Browser setup ──────────────────────────────────────────────────────────────

def make_browser(pw):
    return pw.chromium.launch(
        headless=True,
        args=["--no-sandbox","--disable-setuid-sandbox",
              "--disable-blink-features=AutomationControlled",
              "--disable-dev-shm-usage","--window-size=1440,900"],
    )

def make_context(browser):
    ctx = browser.new_context(
        viewport={"width":1440,"height":900},
        user_agent=USER_AGENT,
        locale="en-US",
        timezone_id="Asia/Tbilisi",
    )
    ctx.add_init_script(STEALTH_JS)
    return ctx

def scroll_and_wait(page, steps=8):
    """Scroll incrementally to trigger lazy loading."""
    for i in range(1, steps+1):
        page.evaluate(f"window.scrollTo(0, document.body.scrollHeight * {i}/{steps})")
        page.wait_for_timeout(800)
    page.evaluate("window.scrollTo(0, 0)")
    page.wait_for_timeout(500)

def force_images(page):
    """Force all lazy images to load."""
    page.evaluate(r"""() => {
        const attrs = ['data-src','data-lazy-src','data-lazy','data-original',
                       'data-image','data-img-src','data-echo','data-bg',
                       'data-background-image','data-flickity-lazyload'];
        document.querySelectorAll('img').forEach(img => {
            for (const a of attrs) {
                const v = img.getAttribute(a);
                if (v && v.startsWith('http')) { img.src = v; break; }
            }
        });
        // Trigger intersection observer
        window.dispatchEvent(new Event('scroll'));
        window.dispatchEvent(new Event('lazyload'));
        document.dispatchEvent(new CustomEvent('lazyload'));
    }""")
    page.wait_for_timeout(1500)

# ══════════════════════════════════════════════════════════════════════════════
# MYHOME.GE — specific extractor
# ══════════════════════════════════════════════════════════════════════════════

def scrape_myhome(page) -> list:
    url = SOURCES["myhome"]["url"]
    print(f"[MyHome.ge] Loading {url}", flush=True)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(4000)
    except Exception as e:
        print(f"[MyHome.ge] Load error: {e}", flush=True)
        return []

    # ── Close any blocking modals / popups ────────────────────────────────────
    for selector in [
        "button:has-text('Accept')",         # cookie banner
        "button:has-text('Close')",
        "[aria-label='Close']",
        ".modal-close",
        "button.close",
        "[class*='close']",
        "[class*='modal'] button",
        # myhome "Sign in for a better experience" modal
        "button:has-text('Don')",
        "[class*='dialog'] button",
        "button[class*='dismiss']",
        # Generic X button near top-right of modal
        "div[role='dialog'] button",
    ]:
        try:
            page.click(selector, timeout=1500)
            page.wait_for_timeout(500)
        except Exception:
            pass

    # Also try pressing Escape to dismiss any modal
    try:
        page.keyboard.press("Escape")
        page.wait_for_timeout(500)
    except Exception:
        pass

    scroll_and_wait(page, steps=6)
    force_images(page)

    results = page.evaluate(r"""() => {
        const out   = [];
        const seen  = new Set();

        // ── Find all listing links (/pr/ pattern) ───────────────────────────
        const links = Array.from(document.querySelectorAll('a[href*="/pr/"]'))
            .filter(a => {
                const h = a.href || '';
                return /\/pr\/\d+/.test(h);
            });

        console.log('Listing links found:', links.length);

        // ── Walk up from each link to find its card container ───────────────
        links.forEach(link => {
            const href = link.href;
            if (seen.has(href)) return;
            seen.add(href);

            // Walk up max 8 levels to find a card with reasonable size
            let card = link;
            for (let i = 0; i < 8; i++) {
                const parent = card.parentElement;
                if (!parent || parent === document.body) break;
                const r = parent.getBoundingClientRect();
                // Card must be at least 200x150px
                if (r.width > 200 && r.height > 150) {
                    card = parent;
                    break;
                }
                card = parent;
            }

            // ── Extract image ────────────────────────────────────────────────
            let img = '';
            card.querySelectorAll('img').forEach(el => {
                if (img) return;
                const attrs = [
                    el.src,
                    el.getAttribute('data-src'),
                    el.getAttribute('data-lazy-src'),
                    el.getAttribute('data-original'),
                    el.getAttribute('data-flickity-lazyload'),
                    el.getAttribute('data-img'),
                ];
                for (const a of attrs) {
                    if (a && a.startsWith('http') && a.length > 30
                        && !a.includes('placeholder') && !a.includes('1x1')
                        && !a.includes('no-photo') && !a.includes('data:image')) {
                        img = a; break;
                    }
                }
            });
            // background-image fallback
            if (!img) {
                card.querySelectorAll('[style*="background"]').forEach(el => {
                    if (img) return;
                    const m = (el.getAttribute('style')||'').match(/url\(["']?([^"')]+)["']?\)/);
                    if (m && m[1].startsWith('http') && !m[1].includes('placeholder')) img = m[1];
                });
            }

            // ── Extract ALL text from card ───────────────────────────────────
            const fullText = card.innerText || '';
            const lines    = fullText.split('\n').map(l => l.trim()).filter(Boolean);

            // ── Price: look for number with ₾ or $ ───────────────────────────
            let price_raw = '';
            // Pattern: digits with commas/spaces followed by ₾ or $
            const priceMatch = fullText.match(/([\d\s,]+)\s*₾|([\d\s,]+)\s*\$|\$\s*([\d\s,]+)/);
            if (priceMatch) price_raw = priceMatch[0].trim();

            // ── Title: first non-empty line or link text ─────────────────────
            let title = link.innerText.trim() || link.getAttribute('title') || '';
            if (!title || title.length < 5) {
                // Try heading elements
                const h = card.querySelector('h1,h2,h3,h4,[class*="title"],[class*="name"]');
                if (h) title = h.innerText.trim();
            }
            if (!title) title = lines[0] || '';

            // ── Location: scan lines for known districts ─────────────────────
            const DISTRICTS = [
                'Saburtalo','Vake','Vera','Mtatsminda','Isani','Didube',
                'Gldani','Nadzaladevi','Chughureti','Samgori','Ortachala',
                'Old Tbilisi','Avlabari','Varketili','Temqa','Nutsubidze',
                'Didi Dighomi','Digomi','Lisi','Ponichala','Lisi Lake',
                'Didi Digomi',
            ];
            let location = '';
            for (const line of lines) {
                for (const d of DISTRICTS) {
                    if (line.toLowerCase().includes(d.toLowerCase())) {
                        location = d; break;
                    }
                }
                if (location) break;
            }

            // ── Rooms & area from text ───────────────────────────────────────
            const roomMatch = fullText.match(/(\d+)\s*[Rr]oom/);
            const areaMatch = fullText.match(/([\d.]+)\s*m[²2]/);

            out.push({
                url:       href,
                image:     img,
                price_raw: price_raw,
                location:  location,
                title:     title.substring(0, 200),
                rooms_raw: roomMatch ? roomMatch[1] : '',
                area_raw:  areaMatch ? areaMatch[0] : '',
            });
        });

        return out;
    }""")

    print(f"[MyHome.ge] Raw extracted: {len(results)} items", flush=True)
    listings = build_listings(results, "myhome", "https://www.myhome.ge")
    print(f"[MyHome.ge] Valid listings: {len(listings)}", flush=True)
    for l in listings[:3]:
        img_ok = "[img]" if l.get("image") else "[no img]"
        print(f"  {img_ok} ${l.get('price','')} | {l.get('district','')} | {l.get('title','')[:50]}", flush=True)
    return listings


# ══════════════════════════════════════════════════════════════════════════════
# SS.GE
# ══════════════════════════════════════════════════════════════════════════════

def scrape_ssge(page) -> list:
    url = SOURCES["ssge"]["url"]
    print(f"[SS.ge] Loading {url}", flush=True)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(4000)
    except Exception as e:
        print(f"[SS.ge] Load error: {e}", flush=True)
        return []

    for sel in ["button:has-text('Accept')", "[aria-label='Close']",
                "div[role='dialog'] button"]:
        try: page.click(sel, timeout=1500)
        except: pass
    try: page.keyboard.press("Escape")
    except: pass

    scroll_and_wait(page, steps=6)
    force_images(page)

    results = page.evaluate(r"""() => {
        const out  = [];
        const seen = new Set();
        const DISTRICTS = ['Saburtalo','Vake','Vera','Mtatsminda','Isani','Didube',
            'Gldani','Nadzaladevi','Chughureti','Samgori','Ortachala','Old Tbilisi',
            'Avlabari','Varketili','Temqa','Nutsubidze','Didi Dighomi','Lisi'];

        const links = Array.from(document.querySelectorAll('a[href*="/real-estate/"]'))
            .filter(a => /\/real-estate\/[^/]+\/\d+/.test(a.href));

        console.log('SS.ge links:', links.length);

        links.forEach(link => {
            const href = link.href;
            if (seen.has(href)) return;
            seen.add(href);

            let card = link;
            for (let i = 0; i < 8; i++) {
                const p = card.parentElement;
                if (!p || p === document.body) break;
                const r = p.getBoundingClientRect();
                if (r.width > 200 && r.height > 100) { card = p; break; }
                card = p;
            }

            let img = '';
            card.querySelectorAll('img').forEach(el => {
                if (img) return;
                for (const a of [el.src, el.getAttribute('data-src'),
                                  el.getAttribute('data-lazy-src'), el.getAttribute('data-original')]) {
                    if (a && a.startsWith('http') && a.length > 30
                        && !a.includes('placeholder') && !a.includes('no-photo')) { img = a; break; }
                }
            });

            const fullText = card.innerText || '';
            const usdMatch = fullText.match(/\$\s*([\d\s,]+)/);
            const gelMatch = fullText.match(/([\d\s,]+)\s*₾/);
            const price_raw = usdMatch ? usdMatch[0] : (gelMatch ? gelMatch[0] : '');

            let title = link.innerText.trim();
            if (!title || title.length < 5) {
                const h = card.querySelector('h2,h3,[class*="title"]');
                title = h ? h.innerText.trim() : fullText.split('\n')[0].trim();
            }

            let location = '';
            for (const d of DISTRICTS) {
                if (fullText.toLowerCase().includes(d.toLowerCase())) { location = d; break; }
            }

            const roomMatch = fullText.match(/(\d+)\s*[Rr]oom/);
            const areaMatch = fullText.match(/([\d.]+)\s*m[²2]/);

            out.push({ url: href, image: img, price_raw, location,
                title: title.substring(0,200),
                rooms_raw: roomMatch ? roomMatch[1] : '',
                area_raw:  areaMatch ? areaMatch[0] : '' });
        });
        return out;
    }""")

    listings = build_listings(results, "ssge", "https://ss.ge")
    print(f"[SS.ge] {len(listings)} valid listings", flush=True)
    for l in listings[:2]:
        print(f"  {'[img]' if l.get('image') else '[no img]'} ${l.get('price','')} | {l.get('district','')} | {l.get('title','')[:50]}", flush=True)
    return listings


# ══════════════════════════════════════════════════════════════════════════════
# LIVO.GE
# ══════════════════════════════════════════════════════════════════════════════

def scrape_livo(page) -> list:
    url = SOURCES["livo"]["url"]
    print(f"[Livo.ge] Loading {url}", flush=True)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(4000)
    except Exception as e:
        print(f"[Livo.ge] Load error: {e}", flush=True)
        return []

    for sel in ["button:has-text('Accept')", "[aria-label='Close']",
                "div[role='dialog'] button", ".modal button"]:
        try: page.click(sel, timeout=1500)
        except: pass
    try: page.keyboard.press("Escape")
    except: pass

    scroll_and_wait(page, steps=6)
    force_images(page)

    results = page.evaluate(r"""() => {
        const out  = [];
        const seen = new Set();
        const DISTRICTS = ['Saburtalo','Vake','Vera','Mtatsminda','Isani','Didube',
            'Gldani','Nadzaladevi','Chughureti','Samgori','Ortachala',
            'Avlabari','Varketili','Temqa','Nutsubidze','Didi Dighomi','Lisi'];

        const links = Array.from(document.querySelectorAll(
            'a[href*="/en/apartments/"], a[href*="/en/flat/"], a[href*="/listing/"]'
        )).filter(a => a.href.length > 30 && a.href !== window.location.href);

        console.log('Livo links:', links.length);

        links.forEach(link => {
            const href = link.href;
            if (seen.has(href)) return;
            seen.add(href);

            let card = link;
            for (let i = 0; i < 8; i++) {
                const p = card.parentElement;
                if (!p || p === document.body) break;
                const r = p.getBoundingClientRect();
                if (r.width > 200 && r.height > 100) { card = p; break; }
                card = p;
            }

            let img = '';
            card.querySelectorAll('img').forEach(el => {
                if (img) return;
                for (const a of [el.src, el.getAttribute('data-src'), el.getAttribute('data-lazy-src')]) {
                    if (a && a.startsWith('http') && a.length > 30 && !a.includes('placeholder')) { img = a; break; }
                }
            });

            const fullText = card.innerText || '';
            const usdMatch = fullText.match(/\$\s*([\d\s,]+)/);
            const gelMatch = fullText.match(/([\d\s,]+)\s*₾/);
            const price_raw = usdMatch ? usdMatch[0] : (gelMatch ? gelMatch[0] : '');

            let title = link.innerText.trim();
            if (!title || title.length < 5) {
                const h = card.querySelector('h2,h3,[class*="title"]');
                title = h ? h.innerText.trim() : fullText.split('\n')[0].trim();
            }

            let location = '';
            for (const d of DISTRICTS) {
                if (fullText.toLowerCase().includes(d.toLowerCase())) { location = d; break; }
            }

            const roomMatch = fullText.match(/(\d+)\s*[Rr]oom/);
            const areaMatch = fullText.match(/([\d.]+)\s*m[²2]/);

            out.push({ url: href, image: img, price_raw, location,
                title: title.substring(0,200),
                rooms_raw: roomMatch ? roomMatch[1] : '',
                area_raw:  areaMatch ? areaMatch[0] : '' });
        });
        return out;
    }""")

    listings = build_listings(results, "livo", "https://livo.ge")
    print(f"[Livo.ge] {len(listings)} valid listings", flush=True)
    return listings


# ══════════════════════════════════════════════════════════════════════════════
# PLACE.GE
# ══════════════════════════════════════════════════════════════════════════════

def scrape_place(page) -> list:
    url = SOURCES["place"]["url"]
    print(f"[Place.ge] Loading {url}", flush=True)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(4000)
    except Exception as e:
        print(f"[Place.ge] Load error: {e}", flush=True)
        return []

    for sel in ["button:has-text('Accept')", "[aria-label='Close']",
                "div[role='dialog'] button"]:
        try: page.click(sel, timeout=1500)
        except: pass
    try: page.keyboard.press("Escape")
    except: pass

    scroll_and_wait(page, steps=6)
    force_images(page)

    results = page.evaluate(r"""() => {
        const out  = [];
        const seen = new Set();
        const DISTRICTS = ['Saburtalo','Vake','Vera','Mtatsminda','Isani','Didube',
            'Gldani','Nadzaladevi','Chughureti','Samgori','Ortachala',
            'Avlabari','Varketili','Temqa','Nutsubidze','Didi Dighomi','Lisi'];

        const links = Array.from(document.querySelectorAll(
            'a[href*="/flats/"], a[href*="/flat/"], a[href*="/en/property/"]'
        )).filter(a => {
            const h = a.href || '';
            return h.length > 25 && h !== window.location.href
                && !/\/(buy|rent|buy\/)$/.test(h) && !h.endsWith('/flats/');
        });

        console.log('Place links:', links.length);

        links.forEach(link => {
            const href = link.href;
            if (seen.has(href)) return;
            seen.add(href);

            let card = link;
            for (let i = 0; i < 8; i++) {
                const p = card.parentElement;
                if (!p || p === document.body) break;
                const r = p.getBoundingClientRect();
                if (r.width > 200 && r.height > 100) { card = p; break; }
                card = p;
            }

            let img = '';
            card.querySelectorAll('img').forEach(el => {
                if (img) return;
                for (const a of [el.src, el.getAttribute('data-src'), el.getAttribute('data-lazy')]) {
                    if (a && a.startsWith('http') && a.length > 30 && !a.includes('placeholder')) { img = a; break; }
                }
            });

            const fullText = card.innerText || '';
            const usdMatch = fullText.match(/\$\s*([\d\s,]+)/);
            const gelMatch = fullText.match(/([\d\s,]+)\s*₾/);
            const price_raw = usdMatch ? usdMatch[0] : (gelMatch ? gelMatch[0] : '');

            let title = link.innerText.trim();
            if (!title || title.length < 5) {
                const h = card.querySelector('h2,h3,[class*="title"]');
                title = h ? h.innerText.trim() : fullText.split('\n')[0].trim();
            }

            let location = '';
            for (const d of DISTRICTS) {
                if (fullText.toLowerCase().includes(d.toLowerCase())) { location = d; break; }
            }

            const roomMatch = fullText.match(/(\d+)\s*[Rr]oom/);
            const areaMatch = fullText.match(/([\d.]+)\s*m[²2]/);

            out.push({ url: href, image: img, price_raw, location,
                title: title.substring(0,200),
                rooms_raw: roomMatch ? roomMatch[1] : '',
                area_raw:  areaMatch ? areaMatch[0] : '' });
        });
        return out;
    }""")

    listings = build_listings(results, "place", "https://place.ge")
    print(f"[Place.ge] {len(listings)} valid listings", flush=True)
    return listings


# ══════════════════════════════════════════════════════════════════════════════
# BINEBI.GE
# ══════════════════════════════════════════════════════════════════════════════

def scrape_binebi(page) -> list:
    url = SOURCES["binebi"]["url"]
    print(f"[Binebi.ge] Loading {url}", flush=True)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(4000)
    except Exception as e:
        print(f"[Binebi.ge] Load error: {e}", flush=True)
        return []

    for sel in ["button:has-text('Accept')", "[aria-label='Close']",
                "div[role='dialog'] button", ".cookie-banner button"]:
        try: page.click(sel, timeout=1500)
        except: pass
    try: page.keyboard.press("Escape")
    except: pass

    scroll_and_wait(page, steps=6)
    force_images(page)

    results = page.evaluate(r"""() => {
        const out  = [];
        const seen = new Set();
        const DISTRICTS = ['Saburtalo','Vake','Vera','Mtatsminda','Isani','Didube',
            'Gldani','Nadzaladevi','Chughureti','Samgori','Ortachala',
            'Avlabari','Varketili','Temqa','Nutsubidze','Didi Dighomi','Lisi'];

        const links = Array.from(document.querySelectorAll(
            'a[href*="/en/apartments/"], a[href*="/listing/"], a[href*="/property/"]'
        )).filter(a => {
            const h = a.href || '';
            return h.length > 25 && h !== window.location.href
                && !h.endsWith('/apartments/') && !h.includes('deal_type=sell');
        });

        console.log('Binebi links:', links.length);

        links.forEach(link => {
            const href = link.href;
            if (seen.has(href)) return;
            seen.add(href);

            let card = link;
            for (let i = 0; i < 8; i++) {
                const p = card.parentElement;
                if (!p || p === document.body) break;
                const r = p.getBoundingClientRect();
                if (r.width > 200 && r.height > 100) { card = p; break; }
                card = p;
            }

            let img = '';
            card.querySelectorAll('img').forEach(el => {
                if (img) return;
                for (const a of [el.src, el.getAttribute('data-src'),
                                  el.getAttribute('data-lazy'), el.getAttribute('data-original')]) {
                    if (a && a.startsWith('http') && a.length > 30 && !a.includes('placeholder')) { img = a; break; }
                }
            });

            const fullText = card.innerText || '';
            const usdMatch = fullText.match(/\$\s*([\d\s,]+)/);
            const gelMatch = fullText.match(/([\d\s,]+)\s*₾/);
            const price_raw = usdMatch ? usdMatch[0] : (gelMatch ? gelMatch[0] : '');

            let title = link.innerText.trim();
            if (!title || title.length < 5) {
                const h = card.querySelector('h2,h3,[class*="title"]');
                title = h ? h.innerText.trim() : fullText.split('\n')[0].trim();
            }

            let location = '';
            for (const d of DISTRICTS) {
                if (fullText.toLowerCase().includes(d.toLowerCase())) { location = d; break; }
            }

            const roomMatch = fullText.match(/(\d+)\s*[Rr]oom/);
            const areaMatch = fullText.match(/([\d.]+)\s*m[²2]/);

            out.push({ url: href, image: img, price_raw, location,
                title: title.substring(0,200),
                rooms_raw: roomMatch ? roomMatch[1] : '',
                area_raw:  areaMatch ? areaMatch[0] : '' });
        });
        return out;
    }""")

    listings = build_listings(results, "binebi", "https://binebi.ge")
    print(f"[Binebi.ge] {len(listings)} valid listings", flush=True)
    return listings


def build_listings(raw: list, source: str, base_url: str) -> list:
    """Normalise raw scraped dicts into unified listing schema."""
    src_meta = SOURCES[source]
    now_iso  = datetime.now(timezone.utc).isoformat()
    out = []
    seen_urls = set()

    for item in raw:
        url = (item.get("url") or "").strip()
        if not url or not url.startswith("http"):
            continue
        # Fix common broken URL patterns like "error.page_title"
        if "error" in url.lower() or "undefined" in url.lower():
            continue
        if url in seen_urls:
            continue
        seen_urls.add(url)

        price_str, currency = clean_price(item.get("price_raw",""))
        if not price_str:
            continue  # skip listings with no price

        image = item.get("image","").strip()
        if not is_good_image(image):
            image = ""

        district = normalize_district(item.get("location","") or item.get("title",""))

        rooms = None
        rm = re.search(r"(\d+)", item.get("rooms_raw","") or "")
        if rm:
            rooms = int(rm.group(1))

        area = None
        am = re.search(r"([\d.]+)", item.get("area_raw","") or "")
        if am:
            try:
                area = float(am.group(1))
                if area > 999 or area < 5:
                    area = None
            except Exception:
                area = None

        price_per_m2 = None
        if price_str and area:
            try:
                price_per_m2 = round(int(price_str) / area)
            except Exception:
                pass

        title = (item.get("title","") or "").strip()
        if not title or len(title) < 3:
            title = f"Apartment in {district}"

        out.append({
            "id":           make_id(url),
            "url":          url,
            "title":        title[:200],
            "price":        price_str,
            "currency":     currency,
            "image":        image,
            "district":     district,
            "rooms":        rooms,
            "area":         area,
            "price_per_m2": price_per_m2,
            "source":       source,
            "source_label": src_meta["label"],
            "source_color": src_meta["color"],
            "scraped_at":   now_iso,
            "is_new":       True,
            "price_history": [],
            "also_on":      [],
        })

    return out

# ══════════════════════════════════════════════════════════════════════════════
# PRICE HISTORY
# ══════════════════════════════════════════════════════════════════════════════

def update_price_history(existing: dict, new_item: dict) -> dict:
    """
    If a listing's price changed, record the old price in price_history.
    Returns the updated item with price_dropped / price_raised flags.
    """
    old = existing.get(new_item["url"])
    if not old:
        return new_item

    # Carry forward price history
    new_item["price_history"] = old.get("price_history", [])
    new_item["also_on"]       = old.get("also_on", [])

    old_price = old.get("price","")
    new_price = new_item.get("price","")

    if old_price and new_price and old_price != new_price:
        try:
            op = int(old_price)
            np = int(new_price)
            if op != np:
                # Record the change
                new_item["price_history"].append({
                    "price":    old_price,
                    "currency": old.get("currency","GEL"),
                    "date":     old.get("scraped_at",""),
                })
                # Keep last 20 price points
                new_item["price_history"] = new_item["price_history"][-20:]

                diff     = np - op
                pct      = round(abs(diff) / op * 100, 1)
                new_item["price_dropped"] = diff < 0
                new_item["price_raised"]  = diff > 0
                new_item["price_change"]  = diff
                new_item["price_change_pct"] = pct
                flag = "DOWN" if diff < 0 else "UP"
                print(
                    f"  [price {flag}] {old.get('title','')[:40]} "
                    f"{old_price} -> {new_price} ({flag} {pct}%)",
                    flush=True,
                )
        except Exception:
            pass

    return new_item

# ══════════════════════════════════════════════════════════════════════════════
# DUPLICATE DETECTION
# ══════════════════════════════════════════════════════════════════════════════

def dup_key(l: dict) -> str:
    try:
        price = round(int(l.get("price") or 0) / 500) * 500
        area  = round(float(l.get("area") or 0))
        dist  = (l.get("district") or "").lower()
        rooms = l.get("rooms") or 0
        return f"{dist}|{price}|{area}|{rooms}"
    except Exception:
        return ""

def merge_duplicates(listings: list) -> list:
    seen: dict = {}
    for l in listings:
        key = dup_key(l)
        if not key:
            seen[l["url"]] = l
            continue
        if key in seen:
            primary = seen[key]
            also_on = primary.setdefault("also_on", [])
            if l["source"] not in [x["source"] for x in also_on]:
                also_on.append({
                    "source":       l["source"],
                    "source_label": l["source_label"],
                    "source_color": l["source_color"],
                    "url":          l["url"],
                })
            if not primary.get("image") and l.get("image"):
                primary["image"] = l["image"]
        else:
            seen[key] = dict(l)
    return list(seen.values())

# ══════════════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════════════

SCRAPERS = {
    "myhome": scrape_myhome,
    "ssge":   scrape_ssge,
    "livo":   scrape_livo,
    "place":  scrape_place,
    "binebi": scrape_binebi,
}

def main():
    target       = sys.argv[1] if len(sys.argv) > 1 else "all"
    sites_to_run = SCRAPERS if target == "all" else {k:v for k,v in SCRAPERS.items() if k==target}

    if not sites_to_run:
        print(f"Unknown site. Choose: {', '.join(SCRAPERS)} or all", flush=True)
        sys.exit(1)

    all_fresh: list[dict] = []

    # ── Scrape all sites ──────────────────────────────────────────────────────
    with sync_playwright() as pw:
        browser = make_browser(pw)
        ctx     = make_context(browser)

        for site_key, scraper_fn in sites_to_run.items():
            page = ctx.new_page()
            try:
                fresh = scraper_fn(page)
                all_fresh.extend(fresh)
            except Exception as e:
                print(f"[{site_key}] Fatal: {e}", flush=True)
            finally:
                page.close()

        browser.close()

    if not all_fresh:
        print("[scraper] No listings scraped — exiting", flush=True)
        return

    # ── Use SQLite if available, JSON fallback ────────────────────────────────
    try:
        from database import (
            get_db, upsert_listing, update_neighborhood_stats,
            get_neighborhood_avg, mark_offline_listings,
        )
        from scoring import enrich_listing
        USE_DB = True
    except ImportError:
        USE_DB = False
        print("[scraper] database.py not found — using JSON fallback", flush=True)

    if USE_DB:
        _save_to_sqlite(all_fresh)
    else:
        _save_to_json(all_fresh)


def _save_to_sqlite(all_fresh: list[dict]):
    """Save scraped listings to SQLite with scoring and deduplication."""
    from database import (
        get_db, upsert_listing, update_neighborhood_stats,
        get_neighborhood_avg, mark_offline_listings,
    )
    from scoring import enrich_listing

    # Step 1: dedup fresh batch before saving
    deduped_fresh = merge_duplicates(all_fresh)
    print(f"[scraper] {len(all_fresh)} scraped -> {len(deduped_fresh)} after dedup", flush=True)

    # Step 2: update neighborhood stats first (needed for deal score)
    update_neighborhood_stats()

    # Step 3: enrich + upsert each listing
    new_count   = 0
    price_drops = []
    new_listings = []
    freshly_scraped_urls = set()

    db = get_db()

    for item in deduped_fresh:
        freshly_scraped_urls.add(item["url"])

        # Get neighbourhood avg for scoring
        avg_ppm2 = get_neighborhood_avg(item.get("district",""))

        # Enrich with deal score, fake score, rental yield
        item = enrich_listing(item, neighborhood_avg=avg_ppm2)

        # Check if this is a new listing
        existing_row = db.execute(
            "SELECT id, price FROM listings WHERE url = ?",
            [item["url"]]
        ).fetchone()

        is_brand_new = existing_row is None
        if is_brand_new:
            new_count += 1
            new_listings.append(item)

        # Upsert (also detects price changes internally)
        saved = upsert_listing(item)
        if saved.get("price_dropped"):
            price_drops.append(saved)

    # Step 4: mark listings not seen in this scrape as offline
    # Only do this for full-site scrapes, not single-site runs
    target = sys.argv[1] if len(sys.argv) > 1 else "all"
    if target == "all":
        mark_offline_listings(freshly_scraped_urls)

    print(
        f"[scraper] Done — {len(deduped_fresh)} unique, "
        f"{new_count} new, {len(price_drops)} price drops",
        flush=True,
    )

    # Step 5: send Telegram alerts
    _send_telegram_alerts(new_listings, price_drops)


def _save_to_json(all_fresh: list[dict]):
    """JSON fallback when database.py is not available."""
    existing = load_existing()
    for item in existing.values():
        item["is_new"] = is_new(item.get("scraped_at",""))

    price_drops  = []
    new_listings = []
    for item in all_fresh:
        item = update_price_history(existing, item)
        if item["url"] not in existing:
            new_listings.append(item)
        existing[item["url"]] = item
        if item.get("price_dropped"):
            price_drops.append(item)

    deduped   = merge_duplicates(list(existing.values()))
    deduped_d = {l["url"]: l for l in deduped}
    save_all(deduped_d)
    print(f"[scraper] Done (JSON) — {len(deduped)} unique, {len(new_listings)} new", flush=True)
    _send_telegram_alerts(new_listings, price_drops)


def _send_telegram_alerts(new_listings: list, price_drops: list):
    """Send Telegram notifications for new listings and price drops."""
    try:
        from telegram_bot import notify_all_matching
        from database import get_all_active_alerts
        alerts = get_all_active_alerts()
    except ImportError:
        # JSON fallback for alerts
        try:
            from telegram_bot import notify_all_matching
            alerts_file = DATA_DIR / "alerts.json"
            if not alerts_file.exists():
                return
            alerts = json.loads(alerts_file.read_text(encoding="utf-8"))
        except Exception:
            return

    try:
        if new_listings:
            sent = notify_all_matching(new_listings, [a for a in alerts if a.get("notify_new", 1)])
            if sent:
                print(f"[telegram] {sent} new listing alert(s) sent", flush=True)
        if price_drops:
            sent = notify_all_matching(price_drops, [a for a in alerts if a.get("notify_price_drops", 1)])
            if sent:
                print(f"[telegram] {sent} price drop alert(s) sent", flush=True)
    except Exception as e:
        print(f"[telegram] Error: {e}", flush=True)


if __name__ == "__main__":
    main()

