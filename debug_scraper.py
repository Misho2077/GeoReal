"""
debug_scraper.py — deep DOM inspection for myhome.ge
Run: python debug_scraper.py
Saves: debug_screenshot.png + debug_dom.txt
"""
import io, sys
if sys.platform == "win32":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

from playwright.sync_api import sync_playwright

URL = "https://www.myhome.ge/en/s/Apartments-for-sale-in-Tbilisi?AdTypeID=1&PrTypeID=1&cities=1"

def main():
    print("="*60)
    print("Deep DOM inspection — myhome.ge")
    print("="*60)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            args=["--no-sandbox","--disable-dev-shm-usage","--window-size=1440,900"]
        )
        page = browser.new_page(
            viewport={"width":1440,"height":900},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )

        # Inject stealth
        page.add_init_script("""
            Object.defineProperty(navigator,'webdriver',{get:()=>undefined});
            window.chrome={runtime:{}};
        """)

        print(f"\nLoading: {URL}")
        resp = page.goto(URL, wait_until="networkidle", timeout=60000)
        print(f"HTTP status: {resp.status if resp else 'unknown'}")

        page.wait_for_timeout(5000)

        # Accept cookies
        try:
            page.click("button:has-text('Accept')", timeout=3000)
            page.wait_for_timeout(1000)
            print("Clicked Accept cookies")
        except:
            pass

        # Scroll slowly
        print("Scrolling...")
        for i in range(1, 8):
            page.evaluate(f"window.scrollTo(0, document.body.scrollHeight * {i}/7)")
            page.wait_for_timeout(1200)
        page.evaluate("window.scrollTo(0, 0)")
        page.wait_for_timeout(2000)

        title    = page.title()
        body_len = page.evaluate("document.body.innerHTML.length")
        print(f"\nPage title: {title}")
        print(f"Body HTML: {body_len:,} chars")

        # ── All hrefs containing listing patterns ────────────────────────────
        links = page.evaluate("""() => {
            return Array.from(document.querySelectorAll('a[href]'))
                .map(a => a.href)
                .filter(h => h && (
                    h.includes('/pr/') || h.includes('/en/p/') ||
                    h.includes('announce') || h.includes('listing')
                ))
                .slice(0, 20)
        }""")
        print(f"\nListing-style links found: {len(links)}")
        for l in links[:10]:
            print(f"  {l}")

        # ── Try every possible selector ───────────────────────────────────────
        sel_results = page.evaluate("""() => {
            const tests = [
                '[data-id]',
                '[data-announce-id]',
                '[data-listing-id]',
                '.statement-card',
                '.listing-card',
                '.real-estate-card',
                '.announcement',
                '.card',
                'article',
                '[class*="card"]',
                '[class*="listing"]',
                '[class*="announce"]',
                '[class*="property"]',
                '[class*="estate"]',
                '[class*="item"]',
                'a[href*="/pr/"]',
                'a[href*="/en/p/"]',
                'li[class]',
                'div[class*="row"] > div[class]',
            ];
            const out = {};
            for (const s of tests) {
                const n = document.querySelectorAll(s).length;
                if (n > 0) out[s] = n;
            }
            return out;
        }""")
        print(f"\nSelectors with results:")
        if sel_results:
            for sel, cnt in sorted(sel_results.items(), key=lambda x: -x[1]):
                print(f"  {sel:45} -> {cnt}")
        else:
            print("  NONE FOUND — page may be blocked or JS not rendered")

        # ── Dump ALL class names used on the page ─────────────────────────────
        classes = page.evaluate("""() => {
            const cls = new Set();
            document.querySelectorAll('[class]').forEach(el => {
                (el.getAttribute('class')||'').split(' ').forEach(c => {
                    if (c.trim()) cls.add(c.trim());
                });
            });
            return [...cls].sort();
        }""")
        print(f"\nAll CSS classes on page ({len(classes)} total):")
        # Show classes that look like listing-related ones
        listing_classes = [c for c in classes if any(k in c.lower() for k in
            ['card','list','item','announc','estate','flat','property','realty',
             'home','apart','state','prod'])]
        print(f"  Listing-related classes ({len(listing_classes)}):")
        for c in listing_classes[:40]:
            print(f"    .{c}")

        # ── First 500 chars of visible text ───────────────────────────────────
        text = page.evaluate("document.body.innerText.substring(0, 800)")
        print(f"\nPage text preview:\n{text}")

        # ── Full HTML of first potential card ─────────────────────────────────
        first_card_html = page.evaluate("""() => {
            // Find first element that looks like a card
            const candidates = [
                '[data-id]','[data-announce-id]','article',
                '[class*="card"]','[class*="listing"]'
            ];
            for (const sel of candidates) {
                const el = document.querySelector(sel);
                if (el) return { sel, html: el.outerHTML.substring(0, 2000) };
            }
            return null;
        }""")
        if first_card_html:
            print(f"\nFirst card HTML (selector: {first_card_html['sel']}):")
            print(first_card_html['html'])
        else:
            print("\nNo card found with any selector")

        # Save screenshot + HTML dump
        page.screenshot(path="debug_screenshot.png", full_page=False)
        print("\nScreenshot saved: debug_screenshot.png")

        full_html = page.content()
        with open("debug_dom.txt", "w", encoding="utf-8") as f:
            f.write(full_html[:100000])
        print("First 100KB of HTML saved: debug_dom.txt")

        browser.close()

if __name__ == "__main__":
    main()
