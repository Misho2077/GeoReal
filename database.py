"""
database.py — SQLite database layer for GeoEstate
Uses Python built-in sqlite3 only. Zero external dependencies.
"""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# ── Paths ─────────────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).parent
DB_PATH  = BASE_DIR / "data" / "georeal.db"
DB_PATH.parent.mkdir(exist_ok=True)

# ── Connection factory ────────────────────────────────────────────────────────

def _conn() -> sqlite3.Connection:
    """Open a connection with row_factory so rows behave like dicts."""
    con = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")   # safe for concurrent reads
    con.execute("PRAGMA foreign_keys=ON")
    return con

def get_db():
    """Return a live connection. Call _ensure_schema once at startup."""
    return _conn()

# ── Schema ────────────────────────────────────────────────────────────────────

def _ensure_schema(con: sqlite3.Connection):
    con.executescript("""
    CREATE TABLE IF NOT EXISTS listings (
        id              TEXT PRIMARY KEY,
        url             TEXT UNIQUE NOT NULL,
        title           TEXT,
        price           INTEGER,
        currency        TEXT DEFAULT 'GEL',
        price_usd       INTEGER,
        price_per_m2    INTEGER,
        deal_score      INTEGER,
        district        TEXT,
        area            REAL,
        rooms           INTEGER,
        floor           TEXT,
        image           TEXT,
        source          TEXT,
        source_label    TEXT,
        source_color    TEXT,
        status          TEXT DEFAULT 'active',
        is_new          INTEGER DEFAULT 1,
        is_fake_flagged INTEGER DEFAULT 0,
        fake_score      REAL DEFAULT 0,
        rental_monthly  INTEGER,
        rental_yield    REAL,
        payback_years   REAL,
        scraped_at      TEXT,
        went_offline    TEXT,
        also_on         TEXT DEFAULT '[]',
        raw_address     TEXT
    );

    CREATE TABLE IF NOT EXISTS price_events (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        listing_id   TEXT NOT NULL,
        old_price    INTEGER,
        new_price    INTEGER,
        old_currency TEXT,
        new_currency TEXT,
        change_amt   INTEGER,
        change_pct   REAL,
        direction    TEXT,
        detected_at  TEXT
    );

    CREATE TABLE IF NOT EXISTS users (
        id               TEXT PRIMARY KEY,
        email            TEXT UNIQUE NOT NULL,
        name             TEXT,
        password_hash    TEXT,
        plan             TEXT DEFAULT 'free',
        telegram_chat_id TEXT,
        created_at       TEXT,
        last_active      TEXT
    );

    CREATE TABLE IF NOT EXISTS auth_tokens (
        token      TEXT PRIMARY KEY,
        user_id    TEXT NOT NULL,
        created_at TEXT
    );

    CREATE TABLE IF NOT EXISTS alerts (
        id                  TEXT PRIMARY KEY,
        user_id             TEXT NOT NULL,
        name                TEXT,
        district            TEXT,
        min_price           INTEGER,
        max_price           INTEGER,
        min_area            REAL,
        min_rooms           INTEGER,
        currency            TEXT DEFAULT 'USD',
        sources             TEXT DEFAULT '[]',
        min_deal_score      INTEGER,
        notify_price_drops  INTEGER DEFAULT 1,
        notify_new          INTEGER DEFAULT 1,
        is_active           INTEGER DEFAULT 1,
        hit_count           INTEGER DEFAULT 0,
        last_hit            TEXT,
        created_at          TEXT
    );

    CREATE TABLE IF NOT EXISTS saved_listings (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id    TEXT NOT NULL,
        listing_id TEXT NOT NULL,
        saved_at   TEXT,
        notes      TEXT,
        UNIQUE(user_id, listing_id)
    );

    CREATE TABLE IF NOT EXISTS neighborhood_stats (
        district      TEXT PRIMARY KEY,
        avg_price_m2  INTEGER,
        listing_count INTEGER,
        new_today     INTEGER,
        updated_at    TEXT
    );

    CREATE INDEX IF NOT EXISTS idx_listings_district    ON listings(district);
    CREATE INDEX IF NOT EXISTS idx_listings_price       ON listings(price_usd);
    CREATE INDEX IF NOT EXISTS idx_listings_source      ON listings(source);
    CREATE INDEX IF NOT EXISTS idx_listings_scraped     ON listings(scraped_at DESC);
    CREATE INDEX IF NOT EXISTS idx_listings_status      ON listings(status);
    CREATE INDEX IF NOT EXISTS idx_listings_deal_score  ON listings(deal_score DESC);
    CREATE INDEX IF NOT EXISTS idx_price_events_listing ON price_events(listing_id);
    CREATE INDEX IF NOT EXISTS idx_alerts_user          ON alerts(user_id);
    CREATE INDEX IF NOT EXISTS idx_saved_user           ON saved_listings(user_id);
    """)
    con.commit()

# ── Init (call once at startup) ───────────────────────────────────────────────

def init_db():
    con = _conn()
    _ensure_schema(con)
    con.close()

# ── Row helper ────────────────────────────────────────────────────────────────

def _row_to_dict(row) -> dict:
    if row is None:
        return None
    d = dict(row)
    for field in ("also_on", "sources"):
        if isinstance(d.get(field), str):
            try:    d[field] = json.loads(d[field])
            except: d[field] = []
    return d

def _rows_to_list(rows) -> list:
    return [_row_to_dict(r) for r in rows]

# ══════════════════════════════════════════════════════════════════════════════
# LISTINGS
# ══════════════════════════════════════════════════════════════════════════════

def upsert_listing(listing: dict) -> dict:
    con = _conn()
    try:
        # Check for existing price to detect changes
        row = con.execute(
            "SELECT price, currency FROM listings WHERE url = ?",
            [listing["url"]]
        ).fetchone()

        listing = dict(listing)

        # Detect price change
        if row and row[0] and listing.get("price"):
            old_p = int(row[0])
            new_p = int(listing["price"])
            if old_p != new_p and old_p > 0:
                change    = new_p - old_p
                pct       = round(abs(change) / old_p * 100, 1)
                direction = "down" if change < 0 else "up"
                con.execute("""
                    INSERT INTO price_events
                    (listing_id, old_price, new_price, old_currency,
                     new_currency, change_amt, change_pct, direction, detected_at)
                    VALUES (?,?,?,?,?,?,?,?,?)
                """, [listing["id"], old_p, new_p, row[1],
                      listing.get("currency","GEL"), change, pct, direction,
                      datetime.now(timezone.utc).isoformat()])
                listing["price_dropped"] = direction == "down"
                listing["price_raised"]  = direction == "up"
                listing["price_change_pct"] = pct

        # Compute price_usd
        price = listing.get("price")
        cur   = listing.get("currency", "GEL")
        if price:
            p = int(price)
            if cur == "USD":   listing["price_usd"] = p
            elif cur == "GEL": listing["price_usd"] = round(p / 2.7)
            elif cur == "EUR": listing["price_usd"] = round(p * 1.08)

        # Serialise list fields
        if isinstance(listing.get("also_on"), list):
            listing["also_on"] = json.dumps(listing["also_on"])

        # Build column list from what we have (ignore unknown fields)
        COLS = [
            "id","url","title","price","currency","price_usd","price_per_m2",
            "deal_score","district","area","rooms","floor","image",
            "source","source_label","source_color","status","is_new",
            "is_fake_flagged","fake_score","rental_monthly","rental_yield",
            "payback_years","scraped_at","also_on","raw_address",
        ]
        data = {k: listing[k] for k in COLS if k in listing}
        cols = list(data.keys())
        vals = list(data.values())

        placeholders = ",".join("?" * len(cols))
        updates      = ",".join(f"{c}=excluded.{c}" for c in cols if c != "id")

        con.execute(f"""
            INSERT INTO listings ({','.join(cols)}) VALUES ({placeholders})
            ON CONFLICT(id) DO UPDATE SET {updates}
        """, vals)
        con.commit()
    finally:
        con.close()
    return listing


def get_listings(
    limit:          int           = 50,
    offset:         int           = 0,
    district:       Optional[str] = None,
    source:         Optional[str] = None,
    min_price:      Optional[int] = None,
    max_price:      Optional[int] = None,
    min_deal_score: Optional[int] = None,
    status:         str           = "active",
    order_by:       str           = "scraped_at DESC",
    search:         Optional[str] = None,
    **_,
) -> list:
    where  = ["status = ?"]
    params = [status]

    if district:
        where.append("district LIKE ?")
        params.append(f"%{district}%")
    if source:
        where.append("source = ?")
        params.append(source)
    if min_price is not None:
        where.append("price_usd >= ?")
        params.append(min_price)
    if max_price is not None:
        where.append("price_usd <= ?")
        params.append(max_price)
    if min_deal_score is not None:
        where.append("deal_score >= ?")
        params.append(min_deal_score)
    if search:
        where.append("(title LIKE ? OR district LIKE ?)")
        params += [f"%{search}%", f"%{search}%"]

    # Whitelist order_by to prevent SQL injection
    safe_orders = {
        "scraped_at DESC", "scraped_at ASC",
        "deal_score DESC", "price_usd ASC",
        "price_usd DESC", "price_per_m2 ASC",
    }
    order = order_by if order_by in safe_orders else "scraped_at DESC"

    sql = f"""
        SELECT * FROM listings
        WHERE {' AND '.join(where)}
        ORDER BY {order}
        LIMIT ? OFFSET ?
    """
    params += [limit, offset]

    con = _conn()
    try:
        rows = con.execute(sql, params).fetchall()
        return _rows_to_list(rows)
    finally:
        con.close()


def get_listing_by_id(listing_id: str) -> Optional[dict]:
    con = _conn()
    try:
        row = con.execute("SELECT * FROM listings WHERE id = ?", [listing_id]).fetchone()
        return _row_to_dict(row)
    finally:
        con.close()


def get_listing_by_url(url: str) -> Optional[dict]:
    con = _conn()
    try:
        row = con.execute("SELECT * FROM listings WHERE url = ?", [url]).fetchone()
        return _row_to_dict(row)
    finally:
        con.close()


def get_price_history(listing_id: str) -> list:
    con = _conn()
    try:
        rows = con.execute(
            "SELECT * FROM price_events WHERE listing_id = ? ORDER BY detected_at ASC",
            [listing_id]
        ).fetchall()
        return _rows_to_list(rows)
    finally:
        con.close()


def mark_offline_listings(active_urls: set):
    if not active_urls:
        return
    con = _conn()
    try:
        now   = datetime.now(timezone.utc).isoformat()
        placeholders = ",".join("?" * len(active_urls))
        con.execute(f"""
            UPDATE listings
            SET status = 'offline', went_offline = ?
            WHERE status = 'active'
              AND url NOT IN ({placeholders})
        """, [now] + list(active_urls))
        con.commit()
    finally:
        con.close()


def update_neighborhood_stats():
    con = _conn()
    try:
        now  = datetime.now(timezone.utc).isoformat()
        rows = con.execute("""
            SELECT
                district,
                ROUND(AVG(price_per_m2))  as avg_pm2,
                COUNT(*)                  as cnt,
                SUM(CASE WHEN scraped_at > datetime('now','-1 day') THEN 1 ELSE 0 END) as new_today
            FROM listings
            WHERE status='active'
              AND price_per_m2 IS NOT NULL
              AND price_per_m2 > 0
              AND district IS NOT NULL
              AND district != 'Tbilisi'
            GROUP BY district
        """).fetchall()

        for row in rows:
            district, avg_pm2, cnt, new_today = row
            if not district: continue
            con.execute("""
                INSERT INTO neighborhood_stats (district, avg_price_m2, listing_count, new_today, updated_at)
                VALUES (?,?,?,?,?)
                ON CONFLICT(district) DO UPDATE SET
                    avg_price_m2=excluded.avg_price_m2,
                    listing_count=excluded.listing_count,
                    new_today=excluded.new_today,
                    updated_at=excluded.updated_at
            """, [district, int(avg_pm2) if avg_pm2 else 0, cnt, new_today, now])
        con.commit()
    finally:
        con.close()


def get_neighborhood_avg(district: str) -> Optional[int]:
    con = _conn()
    try:
        row = con.execute(
            "SELECT avg_price_m2 FROM neighborhood_stats WHERE district = ?",
            [district]
        ).fetchone()
        return row[0] if row else None
    finally:
        con.close()


def get_stats() -> dict:
    con = _conn()
    try:
        total     = con.execute("SELECT COUNT(*) FROM listings WHERE status='active'").fetchone()[0]
        new_today = con.execute("SELECT COUNT(*) FROM listings WHERE is_new=1 AND status='active'").fetchone()[0]
        drops     = con.execute(
            "SELECT COUNT(*) FROM price_events WHERE direction='down' AND detected_at > datetime('now','-1 day')"
        ).fetchone()[0]
        alerts    = con.execute("SELECT COUNT(*) FROM alerts WHERE is_active=1").fetchone()[0]
        sources   = {r[0]: r[1] for r in con.execute(
            "SELECT source, COUNT(*) FROM listings WHERE status='active' GROUP BY source"
        ).fetchall()}
        districts = [{"district": r[0], "count": r[1]} for r in con.execute("""
            SELECT district, COUNT(*) as cnt
            FROM listings WHERE status='active'
            GROUP BY district ORDER BY cnt DESC LIMIT 8
        """).fetchall()]
        return {
            "total_listings":    total,
            "new_today":         new_today,
            "price_drops_today": drops,
            "active_alerts":     alerts,
            "sources":           sources,
            "top_districts":     districts,
        }
    finally:
        con.close()

# ══════════════════════════════════════════════════════════════════════════════
# USERS & AUTH
# ══════════════════════════════════════════════════════════════════════════════

def create_user(user: dict):
    con = _conn()
    try:
        con.execute("""
            INSERT INTO users (id, email, name, password_hash, plan, created_at, last_active)
            VALUES (:id,:email,:name,:password_hash,:plan,:created_at,:last_active)
        """, user)
        con.commit()
    finally:
        con.close()

def get_user_by_email(email: str) -> Optional[dict]:
    con = _conn()
    try:
        row = con.execute("SELECT * FROM users WHERE email=?", [email.lower()]).fetchone()
        return _row_to_dict(row)
    finally:
        con.close()

def get_user_by_id(user_id: str) -> Optional[dict]:
    con = _conn()
    try:
        row = con.execute("SELECT * FROM users WHERE id=?", [user_id]).fetchone()
        return _row_to_dict(row)
    finally:
        con.close()

def update_user(user_id: str, data: dict):
    if not data: return
    con = _conn()
    try:
        fields = ", ".join(f"{k}=?" for k in data)
        con.execute(f"UPDATE users SET {fields} WHERE id=?", list(data.values()) + [user_id])
        con.commit()
    finally:
        con.close()

def save_token(token: str, user_id: str):
    con = _conn()
    try:
        con.execute("""
            INSERT INTO auth_tokens (token, user_id, created_at) VALUES (?,?,?)
            ON CONFLICT(token) DO UPDATE SET user_id=excluded.user_id
        """, [token, user_id, datetime.now(timezone.utc).isoformat()])
        con.commit()
    finally:
        con.close()

def get_user_by_token(token: str) -> Optional[dict]:
    con = _conn()
    try:
        row = con.execute(
            "SELECT user_id FROM auth_tokens WHERE token=?", [token]
        ).fetchone()
        if not row: return None
        return get_user_by_id(row[0])
    finally:
        con.close()

def delete_token(token: str):
    con = _conn()
    try:
        con.execute("DELETE FROM auth_tokens WHERE token=?", [token])
        con.commit()
    finally:
        con.close()

# ══════════════════════════════════════════════════════════════════════════════
# ALERTS
# ══════════════════════════════════════════════════════════════════════════════

def create_alert(alert: dict):
    if isinstance(alert.get("sources"), list):
        alert = dict(alert)
        alert["sources"] = json.dumps(alert["sources"])
    con = _conn()
    try:
        con.execute("""
            INSERT INTO alerts
            (id, user_id, name, district, min_price, max_price, min_area,
             currency, sources, min_deal_score, notify_new, notify_price_drops,
             is_active, hit_count, created_at)
            VALUES (:id,:user_id,:name,:district,:min_price,:max_price,:min_area,
                    :currency,:sources,:min_deal_score,:notify_new,:notify_price_drops,
                    :is_active,:hit_count,:created_at)
        """, alert)
        con.commit()
    finally:
        con.close()

def get_alerts_for_user(user_id: str) -> list:
    con = _conn()
    try:
        rows = con.execute(
            "SELECT * FROM alerts WHERE user_id=? ORDER BY created_at DESC", [user_id]
        ).fetchall()
        return _rows_to_list(rows)
    finally:
        con.close()

def get_all_active_alerts() -> list:
    con = _conn()
    try:
        rows = con.execute("SELECT * FROM alerts WHERE is_active=1").fetchall()
        return _rows_to_list(rows)
    finally:
        con.close()

def update_alert(alert_id: str, data: dict):
    if not data: return
    if isinstance(data.get("sources"), list):
        data = dict(data)
        data["sources"] = json.dumps(data["sources"])
    con = _conn()
    try:
        fields = ", ".join(f"{k}=?" for k in data)
        con.execute(f"UPDATE alerts SET {fields} WHERE id=?", list(data.values()) + [alert_id])
        con.commit()
    finally:
        con.close()

def delete_alert(alert_id: str, user_id: str):
    con = _conn()
    try:
        con.execute("DELETE FROM alerts WHERE id=? AND user_id=?", [alert_id, user_id])
        con.commit()
    finally:
        con.close()

def increment_alert_hit(alert_id: str):
    con = _conn()
    try:
        con.execute(
            "UPDATE alerts SET hit_count=hit_count+1, last_hit=? WHERE id=?",
            [datetime.now(timezone.utc).isoformat(), alert_id]
        )
        con.commit()
    finally:
        con.close()

# ══════════════════════════════════════════════════════════════════════════════
# SAVED LISTINGS
# ══════════════════════════════════════════════════════════════════════════════

def save_listing_for_user(user_id: str, listing_id: str, notes: str = "") -> bool:
    con = _conn()
    try:
        con.execute("""
            INSERT INTO saved_listings (user_id, listing_id, saved_at, notes)
            VALUES (?,?,?,?)
        """, [user_id, listing_id, datetime.now(timezone.utc).isoformat(), notes])
        con.commit()
        return True
    except sqlite3.IntegrityError:
        return False
    finally:
        con.close()

def unsave_listing(user_id: str, listing_id: str):
    con = _conn()
    try:
        con.execute("DELETE FROM saved_listings WHERE user_id=? AND listing_id=?", [user_id, listing_id])
        con.commit()
    finally:
        con.close()

def get_saved_listings(user_id: str) -> list:
    con = _conn()
    try:
        rows = con.execute("""
            SELECT l.*, sl.saved_at, sl.notes
            FROM listings l
            JOIN saved_listings sl ON l.id = sl.listing_id
            WHERE sl.user_id = ?
            ORDER BY sl.saved_at DESC
        """, [user_id]).fetchall()
        return _rows_to_list(rows)
    finally:
        con.close()

def is_listing_saved(user_id: str, listing_id: str) -> bool:
    con = _conn()
    try:
        row = con.execute(
            "SELECT 1 FROM saved_listings WHERE user_id=? AND listing_id=?",
            [user_id, listing_id]
        ).fetchone()
        return row is not None
    finally:
        con.close()

# ══════════════════════════════════════════════════════════════════════════════
# TELEGRAM
# ══════════════════════════════════════════════════════════════════════════════

def link_telegram(user_id: str, chat_id: str):
    update_user(user_id, {"telegram_chat_id": chat_id})

def unlink_telegram(user_id: str):
    update_user(user_id, {"telegram_chat_id": None})

def get_telegram_chat_id(user_id: str) -> Optional[str]:
    con = _conn()
    try:
        row = con.execute("SELECT telegram_chat_id FROM users WHERE id=?", [user_id]).fetchone()
        return row[0] if row and row[0] else None
    finally:
        con.close()

# ══════════════════════════════════════════════════════════════════════════════
# ANALYTICS
# ══════════════════════════════════════════════════════════════════════════════

def get_neighborhood_analytics() -> list:
    con = _conn()
    try:
        rows = con.execute("""
            SELECT
                district,
                ROUND(AVG(price_per_m2))  as avg_ppm2,
                ROUND(MIN(price_usd))     as min_price,
                ROUND(MAX(price_usd))     as max_price,
                ROUND(AVG(price_usd))     as avg_price,
                COUNT(*)                  as listing_count,
                SUM(CASE WHEN is_new=1 THEN 1 ELSE 0 END) as new_today,
                ROUND(AVG(deal_score))    as avg_deal_score
            FROM listings
            WHERE status='active'
              AND district IS NOT NULL
              AND district != 'Tbilisi'
              AND price_per_m2 IS NOT NULL
              AND price_per_m2 > 0
            GROUP BY district
            ORDER BY listing_count DESC
        """).fetchall()
        return _rows_to_list(rows)
    finally:
        con.close()

def get_recent_price_drops(days: int = 7) -> list:
    con = _conn()
    try:
        rows = con.execute("""
            SELECT pe.*, l.title, l.district, l.image, l.url, l.source
            FROM price_events pe
            JOIN listings l ON pe.listing_id = l.id
            WHERE pe.direction = 'down'
              AND pe.detected_at > datetime('now', ?)
            ORDER BY pe.detected_at DESC
            LIMIT 50
        """, [f"-{days} days"]).fetchall()
        return _rows_to_list(rows)
    finally:
        con.close()

# ── Init on import ─────────────────────────────────────────────────────────────
init_db()
