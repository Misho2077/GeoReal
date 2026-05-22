"""
main.py — GeoEstate FastAPI Backend v4
SQLite-backed, scoring-aware, fully lean.
"""

import asyncio
import io
import json
import os
import re
import secrets
import subprocess
import sys
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

if sys.platform == "win32":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

# Windows asyncio fix
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

# ── Load .env ─────────────────────────────────────────────────────────────────
def _load_env():
    env_path = Path(__file__).parent / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k = k.strip(); v = v.strip().strip('"').strip("'")
        if k and v:
            os.environ.setdefault(k, v)

_load_env()

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, HTTPException, Depends, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse, FileResponse
from pydantic import BaseModel

import database as db
from scoring import estimate_rental, score_label, score_color

# ── Paths ─────────────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)

# ── Auth helpers ──────────────────────────────────────────────────────────────
import hashlib

def hash_password(pw: str) -> str:
    salt = secrets.token_hex(16)
    h    = hashlib.sha256((salt + pw).encode()).hexdigest()
    return f"{salt}:{h}"

def verify_password(pw: str, stored: str) -> bool:
    try:
        salt, h = stored.split(":", 1)
        return hashlib.sha256((salt + pw).encode()).hexdigest() == h
    except Exception:
        return False

def auth_user(authorization: str = Header(default="")) -> dict:
    token = authorization.replace("Bearer ", "").strip()
    user  = db.get_user_by_token(token)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid or missing token")
    return user

# ── SSE broker ────────────────────────────────────────────────────────────────
_sse_queues: dict[str, list[asyncio.Queue]] = {}

async def _sse_push(user_id: str, payload: dict):
    for q in _sse_queues.get(user_id, []):
        try: q.put_nowait(payload)
        except asyncio.QueueFull: pass

async def _broadcast_refresh(new_count: int = 0):
    """Push a refresh signal to all connected browsers."""
    stats   = db.get_stats()
    payload = {"type": "refresh", "new": new_count, "total": stats["total_listings"]}
    for queues in _sse_queues.values():
        for q in queues:
            try: q.put_nowait(payload)
            except asyncio.QueueFull: pass

async def _broadcast_new_listings(new_listings: list):
    """Match new listings against all active alerts and push SSE events."""
    if not new_listings:
        return
    alerts = db.get_all_active_alerts()
    for alert in alerts:
        for listing in new_listings:
            if _matches(listing, alert):
                db.increment_alert_hit(alert["id"])
                await _sse_push(alert["user_id"], {
                    "type":    "alert",
                    "alert":   alert["name"],
                    "listing": listing,
                })

async def _broadcast_price_drops(price_drops: list):
    for listing in price_drops:
        for queues in _sse_queues.values():
            for q in queues:
                try: q.put_nowait({"type": "price_drop", "listing": listing})
                except asyncio.QueueFull: pass

def _matches(listing: dict, alert: dict) -> bool:
    try:
        price_usd = listing.get("price_usd") or 0
    except Exception:
        price_usd = 0

    if alert.get("max_price") and price_usd > alert["max_price"]: return False
    if alert.get("min_price") and price_usd < alert["min_price"]: return False

    dist = (alert.get("district") or "").lower().strip()
    if dist and dist not in (listing.get("district") or "").lower(): return False

    if alert.get("min_area") and (listing.get("area") or 0) < alert["min_area"]: return False
    if alert.get("min_deal_score"):
        if (listing.get("deal_score") or 0) < alert["min_deal_score"]: return False

    sources = alert.get("sources") or []
    if isinstance(sources, str):
        try: sources = json.loads(sources)
        except: sources = []
    if sources and listing.get("source") not in sources: return False

    return True

# ── Scraper runner ────────────────────────────────────────────────────────────
_scraper_lock = asyncio.Lock()
_last_known_ids: set[str] = set()

async def run_scraper_task(site: str = "all") -> dict:
    async with _scraper_lock:
        script_dir   = BASE_DIR
        scraper_path = script_dir / "scraper.py"

        if not scraper_path.exists():
            return {"success": False, "error": f"scraper.py not found at {scraper_path}"}

        cmd = [sys.executable, str(scraper_path), site]
        print(f"[main] Launching scraper: {' '.join(cmd)}", flush=True)

        try:
            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"]       = "1"

            loop   = asyncio.get_event_loop()
            result = await loop.run_in_executor(None, lambda: subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=str(script_dir),
                timeout=480,
                env=env,
            ))
            output = (result.stdout or "") + (result.stderr or "")
            print("[scraper output]\n" + output[-3000:], flush=True)

            if result.returncode != 0:
                return {"success": False, "error": f"Exit code {result.returncode}", "log": output}

            # Detect new listings + price drops from DB
            all_listings  = db.get_listings(limit=10000, status="active")
            global _last_known_ids
            new_listings  = [l for l in all_listings if l["id"] not in _last_known_ids]
            price_drops   = [l for l in all_listings if l.get("price_dropped")]
            _last_known_ids = {l["id"] for l in all_listings}

            stats = db.get_stats()
            # Fire SSE events
            await _broadcast_refresh(len(new_listings))
            await _broadcast_new_listings(new_listings)
            await _broadcast_price_drops(price_drops)

            return {
                "success":     True,
                "total":       stats["total_listings"],
                "new":         len(new_listings),
                "price_drops": len(price_drops),
                "log":         output[-2000:],
            }

        except subprocess.TimeoutExpired:
            return {"success": False, "error": "Scraper timed out"}
        except Exception as e:
            import traceback
            return {"success": False, "error": str(e), "log": traceback.format_exc()}

# ── Scheduler ─────────────────────────────────────────────────────────────────
scheduler = AsyncIOScheduler()

@asynccontextmanager
async def lifespan(app: FastAPI):
    global _last_known_ids
    # Seed known IDs from DB on startup
    try:
        existing = db.get_listings(limit=50000, status="active")
        _last_known_ids = {l["id"] for l in existing}
        print(f"[startup] {len(_last_known_ids)} listings already in DB", flush=True)
    except Exception as e:
        print(f"[startup] DB seed error: {e}", flush=True)

    scheduler.add_job(
        lambda: asyncio.create_task(run_scraper_task("all")),
        "interval", minutes=2, id="auto_scrape", max_instances=1,
    )
    scheduler.start()
    asyncio.create_task(_startup_scrape())
    print("[scheduler] Auto-scrape every 2 minutes. First scrape in 10s.", flush=True)
    yield
    scheduler.shutdown(wait=False)

async def _startup_scrape():
    await asyncio.sleep(10)
    if not _scraper_lock.locked():
        await run_scraper_task("all")

# ── App ───────────────────────────────────────────────────────────────────────
app = FastAPI(title="GeoEstate API", version="4.0.0", lifespan=lifespan)

app.add_middleware(CORSMiddleware,
    allow_origins=["*"], allow_credentials=True,
    allow_methods=["*"], allow_headers=["*"],
)

# ── Pydantic models ───────────────────────────────────────────────────────────
class RegisterBody(BaseModel):
    name: str; email: str; password: str

class LoginBody(BaseModel):
    email: str; password: str

class AlertBody(BaseModel):
    name:              str
    district:          Optional[str]   = None
    min_price:         Optional[int]   = None
    max_price:         Optional[int]   = None
    min_area:          Optional[float] = None
    min_rooms:         Optional[int]   = None
    currency:          Optional[str]   = "USD"
    sources:           Optional[list]  = None
    min_deal_score:    Optional[int]   = None
    notify_new:        bool            = True
    notify_price_drops:bool            = True
    is_active:         bool            = True

class TelegramLinkBody(BaseModel):
    chat_id: str

class SaveNoteBody(BaseModel):
    notes: Optional[str] = ""

# ══════════════════════════════════════════════════════════════════════════════
# AUTH ROUTES
# ══════════════════════════════════════════════════════════════════════════════

@app.post("/api/auth/register")
async def register(body: RegisterBody):
    existing = db.get_user_by_email(body.email)
    if existing:
        raise HTTPException(status_code=409, detail="Email already registered")
    user = {
        "id":            str(uuid.uuid4()),
        "email":         body.email.strip().lower(),
        "name":          body.name.strip(),
        "password_hash": hash_password(body.password),
        "plan":          "free",
        "created_at":    datetime.now(timezone.utc).isoformat(),
        "last_active":   datetime.now(timezone.utc).isoformat(),
    }
    db.create_user(user)
    token = secrets.token_urlsafe(32)
    db.save_token(token, user["id"])
    return {"token": token, "user": {"id": user["id"], "name": user["name"], "email": user["email"], "plan": user["plan"]}}

@app.post("/api/auth/login")
async def login(body: LoginBody):
    user = db.get_user_by_email(body.email)
    if not user or not verify_password(body.password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    db.update_user(user["id"], {"last_active": datetime.now(timezone.utc).isoformat()})
    token = secrets.token_urlsafe(32)
    db.save_token(token, user["id"])
    return {"token": token, "user": {"id": user["id"], "name": user["name"], "email": user["email"], "plan": user["plan"]}}

@app.get("/api/auth/me")
async def me(user: dict = Depends(auth_user)):
    return {"id": user["id"], "name": user["name"], "email": user["email"], "plan": user.get("plan","free")}

@app.post("/api/auth/logout")
async def logout(authorization: str = Header(default="")):
    token = authorization.replace("Bearer ", "").strip()
    db.delete_token(token)
    return {"message": "Logged out"}

# ══════════════════════════════════════════════════════════════════════════════
# LISTINGS ROUTES
# ══════════════════════════════════════════════════════════════════════════════

@app.get("/api/listings")
async def get_listings(
    limit:          int           = 50,
    offset:         int           = 0,
    district:       Optional[str] = None,
    source:         Optional[str] = None,
    min_price:      Optional[int] = None,
    max_price:      Optional[int] = None,
    min_deal_score: Optional[int] = None,
    search:         Optional[str] = None,
    order_by:       str           = "scraped_at DESC",
):
    listings = db.get_listings(
        limit=limit, offset=offset, district=district,
        source=source, min_price=min_price, max_price=max_price,
        min_deal_score=min_deal_score, search=search, order_by=order_by,
    )
    # Enrich with rental estimate for frontend display
    for l in listings:
        rental = estimate_rental(l)
        if rental:
            l["rental_monthly"] = rental["monthly_rental"]
            l["rental_yield"]   = rental["gross_yield"]
        if l.get("deal_score") is not None:
            l["deal_score_label"] = score_label(l["deal_score"])
            l["deal_score_color"] = score_color(l["deal_score"])

    return JSONResponse({"count": len(listings), "listings": listings})

@app.get("/api/listings/{listing_id}")
async def get_listing(listing_id: str):
    l = db.get_listing_by_id(listing_id)
    if not l:
        raise HTTPException(status_code=404, detail="Not found")
    # Full price history
    l["price_history"] = db.get_price_history(listing_id)
    l["rental"]        = estimate_rental(l)
    return l

@app.get("/api/listings/{listing_id}/price-history")
async def listing_price_history(listing_id: str):
    return db.get_price_history(listing_id)

# ══════════════════════════════════════════════════════════════════════════════
# SAVED LISTINGS
# ══════════════════════════════════════════════════════════════════════════════

@app.post("/api/saved/{listing_id}")
async def save_listing(listing_id: str, body: SaveNoteBody = SaveNoteBody(), user: dict = Depends(auth_user)):
    saved = db.save_listing_for_user(user["id"], listing_id, body.notes or "")
    return {"saved": saved, "message": "Saved" if saved else "Already saved"}

@app.delete("/api/saved/{listing_id}")
async def unsave_listing(listing_id: str, user: dict = Depends(auth_user)):
    db.unsave_listing(user["id"], listing_id)
    return {"message": "Removed from saved"}

@app.get("/api/saved")
async def get_saved(user: dict = Depends(auth_user)):
    return db.get_saved_listings(user["id"])

@app.get("/api/saved/{listing_id}/check")
async def check_saved(listing_id: str, user: dict = Depends(auth_user)):
    return {"saved": db.is_listing_saved(user["id"], listing_id)}

# ══════════════════════════════════════════════════════════════════════════════
# ALERTS ROUTES
# ══════════════════════════════════════════════════════════════════════════════

@app.get("/api/alerts")
async def get_alerts(user: dict = Depends(auth_user)):
    return db.get_alerts_for_user(user["id"])

@app.post("/api/alerts", status_code=201)
async def create_alert(body: AlertBody, user: dict = Depends(auth_user)):
    alert = {
        "id":               str(uuid.uuid4()),
        "user_id":          user["id"],
        "name":             body.name,
        "district":         body.district,
        "min_price":        body.min_price,
        "max_price":        body.max_price,
        "min_area":         body.min_area,
        "currency":         body.currency or "USD",
        "sources":          json.dumps(body.sources or []),
        "min_deal_score":   body.min_deal_score,
        "notify_new":       1 if body.notify_new else 0,
        "notify_price_drops": 1 if body.notify_price_drops else 0,
        "is_active":        1 if body.is_active else 0,
        "hit_count":        0,
        "created_at":       datetime.now(timezone.utc).isoformat(),
    }
    db.create_alert(alert)
    return alert

@app.put("/api/alerts/{alert_id}")
async def update_alert(alert_id: str, body: AlertBody, user: dict = Depends(auth_user)):
    db.update_alert(alert_id, {
        "name":             body.name,
        "district":         body.district,
        "min_price":        body.min_price,
        "max_price":        body.max_price,
        "min_area":         body.min_area,
        "currency":         body.currency,
        "sources":          json.dumps(body.sources or []),
        "min_deal_score":   body.min_deal_score,
        "notify_new":       1 if body.notify_new else 0,
        "notify_price_drops": 1 if body.notify_price_drops else 0,
        "is_active":        1 if body.is_active else 0,
    })
    return {"message": "Updated"}

@app.delete("/api/alerts/{alert_id}")
async def delete_alert(alert_id: str, user: dict = Depends(auth_user)):
    db.delete_alert(alert_id, user["id"])
    return {"message": "Deleted"}

@app.patch("/api/alerts/{alert_id}/toggle")
async def toggle_alert(alert_id: str, user: dict = Depends(auth_user)):
    alerts = db.get_alerts_for_user(user["id"])
    alert  = next((a for a in alerts if a["id"] == alert_id), None)
    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found")
    new_state = 0 if alert.get("is_active") else 1
    db.update_alert(alert_id, {"is_active": new_state})
    return {"is_active": bool(new_state)}

# ══════════════════════════════════════════════════════════════════════════════
# TELEGRAM ROUTES
# ══════════════════════════════════════════════════════════════════════════════

@app.post("/api/telegram/link")
async def link_telegram(body: TelegramLinkBody, user: dict = Depends(auth_user)):
    try:
        from telegram_bot import send_welcome
        db.link_telegram(user["id"], body.chat_id)
        send_welcome(body.chat_id, user["name"])
        return {"message": "Telegram linked!"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.delete("/api/telegram/unlink")
async def unlink_telegram(user: dict = Depends(auth_user)):
    db.unlink_telegram(user["id"])
    return {"message": "Telegram unlinked"}

@app.get("/api/telegram/status")
async def telegram_status(user: dict = Depends(auth_user)):
    chat_id = db.get_telegram_chat_id(user["id"])
    return {
        "linked":    chat_id is not None,
        "chat_id":   chat_id,
        "bot_token": bool(os.getenv("TELEGRAM_BOT_TOKEN")),
    }

@app.post("/api/telegram/test")
async def telegram_test(user: dict = Depends(auth_user)):
    from telegram_bot import send_listing_alert, get_chat_id
    chat_id = db.get_telegram_chat_id(user["id"])
    if not chat_id:
        raise HTTPException(status_code=404, detail="No Telegram linked")
    ok = send_listing_alert(chat_id, {
        "title":"Test — 3BR in Saburtalo","price":"68000","currency":"USD",
        "district":"Saburtalo","area":87,"rooms":3,
        "source_label":"GeoEstate Test","url":"https://georeal.local","image":"",
        "deal_score": 84, "price_per_m2": 782,
    }, "Test Alert")
    if not ok:
        raise HTTPException(status_code=500, detail="Failed to send")
    return {"message": "Test sent!"}

# ══════════════════════════════════════════════════════════════════════════════
# SCRAPER ROUTES
# ══════════════════════════════════════════════════════════════════════════════

@app.post("/api/scraper/run")
async def trigger_scraper(site: str = "all"):
    if _scraper_lock.locked():
        raise HTTPException(status_code=409, detail="Scraper already running")
    result = await run_scraper_task(site)
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("log") or result.get("error"))
    return result

@app.get("/api/scraper/status")
async def scraper_status():
    return {"running": _scraper_lock.locked()}

# ══════════════════════════════════════════════════════════════════════════════
# STATS & ANALYTICS
# ══════════════════════════════════════════════════════════════════════════════

@app.get("/api/status")
async def status():
    stats = db.get_stats()
    return {
        "status":            "online",
        "listings_count":    stats["total_listings"],
        "new_today":         stats["new_today"],
        "price_drops_today": stats["price_drops_today"],
        "active_alerts":     stats["active_alerts"],
        "scheduler_running": scheduler.running,
        "scraper_running":   _scraper_lock.locked(),
        "sources":           stats["sources"],
        "telegram_enabled":  bool(os.getenv("TELEGRAM_BOT_TOKEN")),
    }

@app.get("/api/analytics/neighborhoods")
async def neighborhood_analytics():
    rows = db.get_db().execute("""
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
        WHERE status='active' AND district != 'Tbilisi'
          AND price_per_m2 IS NOT NULL AND price_per_m2 > 0
        GROUP BY district
        ORDER BY listing_count DESC
    """).fetchall()
    cols = ["district","avg_ppm2","min_price","max_price","avg_price",
            "listing_count","new_today","avg_deal_score"]
    return [dict(zip(cols, row)) for row in rows]

@app.get("/api/analytics/price-drops")
async def recent_price_drops(days: int = 7):
    rows = db.get_db().execute("""
        SELECT pe.*, l.title, l.district, l.image, l.url, l.source
        FROM price_events pe
        JOIN listings l ON pe.listing_id = l.id
        WHERE pe.direction = 'down'
          AND pe.detected_at > datetime('now', ? )
        ORDER BY pe.detected_at DESC
        LIMIT 50
    """, [f"-{days} days"]).fetchall()
    if not rows:
        return []
    cur = db.get_db().execute("""
        SELECT pe.*, l.title, l.district, l.image, l.url, l.source
        FROM price_events pe JOIN listings l ON pe.listing_id = l.id
        WHERE pe.direction='down' AND pe.detected_at > datetime('now',?)
        ORDER BY pe.detected_at DESC LIMIT 50
    """, [f"-{days} days"])
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]

# ══════════════════════════════════════════════════════════════════════════════
# SSE
# ══════════════════════════════════════════════════════════════════════════════

@app.get("/api/events")
async def sse_stream(token: Optional[str] = None, authorization: str = Header(default="")):
    tok  = token or authorization.replace("Bearer ", "").strip()
    user = db.get_user_by_token(tok) if tok else None
    uid  = user["id"] if user else "__anon__"

    async def stream():
        q: asyncio.Queue = asyncio.Queue(maxsize=50)
        _sse_queues.setdefault(uid, []).append(q)
        try:
            while True:
                try:
                    payload = await asyncio.wait_for(q.get(), timeout=25)
                    yield f"data: {json.dumps(payload)}\n\n"
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            if uid in _sse_queues and q in _sse_queues[uid]:
                _sse_queues[uid].remove(q)

    return StreamingResponse(stream(), media_type="text/event-stream",
        headers={"Cache-Control":"no-cache","X-Accel-Buffering":"no",
                 "Access-Control-Allow-Origin":"*"})

# ══════════════════════════════════════════════════════════════════════════════
# SERVE FRONTEND
# ══════════════════════════════════════════════════════════════════════════════

@app.get("/")
async def serve_index():
    idx = BASE_DIR / "index.html"
    return FileResponse(str(idx)) if idx.exists() else {"message": "GeoEstate API v4"}

# ══════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    import uvicorn
    if sys.platform == "win32":
        loop = asyncio.SelectorEventLoop()
        asyncio.set_event_loop(loop)
    uvicorn.run("main:app", host="127.0.0.1", port=8001, reload=False, log_level="info")
