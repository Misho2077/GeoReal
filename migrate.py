"""
migrate.py — One-time migration from JSON files to SQLite
Run ONCE: python migrate.py
Safe to run multiple times (upserts, won't duplicate).
"""

import io
import json
import sys
from pathlib import Path

if sys.platform == "win32":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"

def load_json(filename: str) -> list:
    f = DATA_DIR / filename
    if not f.exists():
        print(f"  [skip] {filename} not found")
        return []
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception as e:
        print(f"  [error] reading {filename}: {e}")
        return []

def main():
    from database import get_db, upsert_listing, _ensure_schema
    from scoring import calculate_deal_score

    db = get_db()
    print("SQLite database ready:", DATA_DIR / "georeal.db")

    # ── Migrate listings ──────────────────────────────────────────────────────
    listings = load_json("listings.json")
    print(f"\nMigrating {len(listings)} listings...")

    ok = 0
    skip = 0
    for l in listings:
        if not l.get("url") or not l.get("id"):
            skip += 1
            continue
        try:
            # Clean up fields from old JSON schema
            item = {
                "id":           l.get("id",""),
                "url":          l.get("url",""),
                "title":        (l.get("title") or "Apartment")[:200],
                "price":        int(l["price"]) if l.get("price") else None,
                "currency":     l.get("currency","GEL"),
                "price_per_m2": l.get("price_per_m2"),
                "district":     l.get("district","Tbilisi"),
                "area":         l.get("area"),
                "rooms":        l.get("rooms"),
                "image":        l.get("image",""),
                "source":       l.get("source",""),
                "source_label": l.get("source_label",""),
                "source_color": l.get("source_color",""),
                "status":       "offline" if l.get("status") == "offline" else "active",
                "is_new":       1 if l.get("is_new") else 0,
                "scraped_at":   l.get("scraped_at",""),
                "also_on":      json.dumps(l.get("also_on",[])),
                "raw_address":  l.get("address",""),
            }

            # Compute price_usd
            if item["price"]:
                cur = item["currency"]
                if cur == "USD": item["price_usd"] = item["price"]
                elif cur == "GEL": item["price_usd"] = round(item["price"] / 2.7)
                elif cur == "EUR": item["price_usd"] = round(item["price"] * 1.08)

            db["listings"].upsert(item, pk="id", alter=True)
            ok += 1
        except Exception as e:
            print(f"  [error] listing {l.get('url','?')[:60]}: {e}")
            skip += 1

    print(f"  Listings: {ok} migrated, {skip} skipped")

    # ── Migrate users ─────────────────────────────────────────────────────────
    users = load_json("users.json")
    print(f"\nMigrating {len(users)} users...")
    for u in users:
        if not u.get("id") or not u.get("email"):
            continue
        try:
            db["users"].upsert({
                "id":           u["id"],
                "email":        u["email"].lower(),
                "name":         u.get("name",""),
                "password_hash": u.get("password",""),
                "plan":         u.get("plan","free"),
                "created_at":   u.get("created_at",""),
            }, pk="id")
        except Exception as e:
            print(f"  [error] user {u.get('email')}: {e}")
    print(f"  Users: {len(users)} processed")

    # ── Migrate auth tokens ───────────────────────────────────────────────────
    tokens = load_json("tokens.json")
    print(f"\nMigrating {len(tokens)} auth tokens...")
    for t in tokens:
        if not t.get("token") or not t.get("user_id"):
            continue
        try:
            db["auth_tokens"].upsert({
                "token":      t["token"],
                "user_id":    t["user_id"],
                "created_at": t.get("created", ""),
            }, pk="token")
        except Exception as e:
            print(f"  [error] token: {e}")
    print(f"  Tokens: {len(tokens)} processed")

    # ── Migrate alerts ────────────────────────────────────────────────────────
    alerts = load_json("alerts.json")
    print(f"\nMigrating {len(alerts)} alerts...")
    for a in alerts:
        if not a.get("id"):
            continue
        try:
            db["alerts"].upsert({
                "id":               a["id"],
                "user_id":          a.get("user_id",""),
                "name":             a.get("name","Alert"),
                "district":         a.get("district"),
                "min_price":        a.get("min_price"),
                "max_price":        a.get("max_price"),
                "currency":         a.get("currency","USD"),
                "sources":          json.dumps(a.get("sources",[])),
                "notify_new":       1,
                "notify_price_drops": 1,
                "is_active":        1 if a.get("is_active", True) else 0,
                "hit_count":        a.get("hit_count", 0),
                "created_at":       a.get("created_at",""),
            }, pk="id")
        except Exception as e:
            print(f"  [error] alert {a.get('name')}: {e}")
    print(f"  Alerts: {len(alerts)} processed")

    # ── Migrate telegram users ────────────────────────────────────────────────
    tg_users = load_json("telegram_users.json")
    print(f"\nMigrating {len(tg_users)} Telegram links...")
    for t in tg_users:
        uid  = t.get("user_id")
        chat = t.get("chat_id")
        if uid and chat:
            try:
                db.execute(
                    "UPDATE users SET telegram_chat_id = ? WHERE id = ?",
                    [chat, uid]
                )
            except Exception as e:
                print(f"  [error] telegram link {uid}: {e}")
    print(f"  Telegram: {len(tg_users)} processed")

    # ── Compute neighborhood stats ────────────────────────────────────────────
    print("\nComputing neighborhood stats...")
    from database import update_neighborhood_stats
    update_neighborhood_stats()
    print("  Done")

    # ── Compute deal scores ───────────────────────────────────────────────────
    print("\nComputing deal scores for all listings...")
    scored = 0
    rows = db.execute(
        "SELECT id, price_per_m2, district, scraped_at, image, also_on FROM listings WHERE status='active'"
    ).fetchall()
    for row in rows:
        lid, ppm2, district, scraped_at, image, also_on = row
        try:
            avg = db.execute(
                "SELECT avg_price_m2 FROM neighborhood_stats WHERE district = ?",
                [district]
            ).fetchone()
            avg_ppm2 = avg[0] if avg else None
            score = calculate_deal_score(
                price_per_m2=ppm2,
                neighborhood_avg=avg_ppm2,
                scraped_at=scraped_at,
                has_image=bool(image),
                also_on_count=len(json.loads(also_on or "[]")),
            )
            if score is not None:
                db.execute("UPDATE listings SET deal_score = ? WHERE id = ?", [score, lid])
                scored += 1
        except Exception:
            pass
    print(f"  Scored {scored} listings")

    print(f"\nMigration complete!")
    print(f"  Database: {DATA_DIR / 'georeal.db'}")
    total = db.execute("SELECT COUNT(*) FROM listings").fetchone()[0]
    print(f"  Total listings in DB: {total}")

if __name__ == "__main__":
    main()
