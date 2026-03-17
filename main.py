"""Kyle Rise Car Park Payment Portal — FastAPI Backend"""
import os
import sqlite3
import time
import hmac
import hashlib
import uuid
from datetime import datetime, timezone
from pathlib import Path

import stripe
import uvicorn
from fastapi import FastAPI, Request, HTTPException, Form, Body, Query
from pydantic import BaseModel
from typing import Optional
import json
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse

# ── Config ─────────────────────────────────────────────────────────
STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "sk_test_REDACTED")
STRIPE_PUBLISHABLE_KEY = os.getenv("STRIPE_PUBLISHABLE_KEY", "pk_test_REDACTED")
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "")
BASE_URL = os.getenv("BASE_URL", "https://payments.kylerise.info")
DB_PATH = os.getenv("DB_PATH", "/root/kyle-rise-payments/payments.db")

stripe.api_key = STRIPE_SECRET_KEY


# ── Request Models ─────────────────────────────────────────────────
class EntryRequest(BaseModel):
    plate: str
    bollard_id: str = ""
    site: str = "KRS01"

class ExitRequest(BaseModel):
    plate: str
    site: str = "KRS01"

class BlacklistRequest(BaseModel):
    plate: str
    reason: str = ""
    added_by: str = "api"

# ── Tariff ─────────────────────────────────────────────────────────
def calculate_price_pence(hours: int) -> int:
    """Calculate parking price in pence."""
    if hours < 1:
        raise ValueError("Minimum 1 hour")
    if hours > 24:
        raise ValueError("Maximum 24 hours")
    if hours <= 8:
        return hours * 60  # £0.60/hr
    if hours <= 12:
        return 500  # £5.00 flat
    # Over 12: £5.00 + £1.00 per additional hour
    return 500 + (hours - 12) * 100

TARIFF = []
for h in range(1, 25):
    p = calculate_price_pence(h)
    TARIFF.append({"hours": h, "pence": p, "display": f"£{p/100:.2f}"})

# ── Database ───────────────────────────────────────────────────────
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn

def init_db():
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reg_number TEXT NOT NULL,
            duration_hours INTEGER NOT NULL,
            amount_pence INTEGER NOT NULL,
            stripe_session_id TEXT UNIQUE,
            stripe_payment_intent TEXT,
            sign_id TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            paid_at TEXT
        )
    """)
    conn.commit()
    conn.close()

# ── App ────────────────────────────────────────────────────────────
app = FastAPI(title="Kyle Rise Payments", docs_url=None, redoc_url=None)

@app.on_event("startup")
def startup():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    init_db()
    init_sessions_db()
    init_additional_tables()

# ── Health ─────────────────────────────────────────────────────────
@app.get("/health")
def health():
    return {"status": "ok", "service": "kyle-rise-payments"}

# ── Landing Page ───────────────────────────────────────────────────
@app.get("/", response_class=HTMLResponse)
def landing(request: Request, sign: str = ""):
    return LANDING_HTML.replace("{{SIGN_ID}}", sign or "")

# ── Create Checkout ────────────────────────────────────────────────
@app.post("/api/checkout")
def create_checkout(
    reg_number: str = Form(...),
    duration_hours: int = Form(...),
    sign_id: str = Form(""),
):
    # Validate reg
    reg = reg_number.upper().strip().replace(" ", "")
    if len(reg) < 2 or len(reg) > 8:
        raise HTTPException(400, "Invalid registration number")

    # Format nicely (e.g. AB12 CDE)
    if len(reg) >= 5:
        reg_formatted = reg[:-3] + " " + reg[-3:]
    else:
        reg_formatted = reg

    try:
        amount = calculate_price_pence(duration_hours)
    except ValueError as e:
        raise HTTPException(400, str(e))

    # Duration label
    if duration_hours == 1:
        dur_label = "1 hour"
    else:
        dur_label = f"{duration_hours} hours"

    now = datetime.now(timezone.utc).isoformat()

    # Create Stripe Checkout Session
    try:
        session = stripe.checkout.Session.create(
            payment_method_types=["card"],
            line_items=[{
                "price_data": {
                    "currency": "gbp",
                    "unit_amount": amount,
                    "product_data": {
                        "name": f"Kyle Rise Car Park — {dur_label}",
                        "description": f"Vehicle: {reg_formatted}",
                    },
                },
                "quantity": 1,
            }],
            mode="payment",
            success_url=f"{BASE_URL}/success?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{BASE_URL}/cancel",
            metadata={
                "reg_number": reg_formatted,
                "duration_hours": str(duration_hours),
                "sign_id": sign_id,
            },
        )
    except Exception as e:
        error_msg = getattr(e, 'user_message', None) or str(e)
        raise HTTPException(502, f"Payment service error: {error_msg}")

    # Record in DB
    db = get_db()
    db.execute(
        """INSERT INTO payments (reg_number, duration_hours, amount_pence,
           stripe_session_id, sign_id, status, created_at)
           VALUES (?, ?, ?, ?, ?, 'pending', ?)""",
        (reg_formatted, duration_hours, amount, session.id, sign_id or None, now),
    )
    db.commit()
    db.close()

    return RedirectResponse(session.url, status_code=303)

# ── Success Page ───────────────────────────────────────────────────
@app.get("/success", response_class=HTMLResponse)
def success_page(session_id: str = ""):
    if not session_id:
        return RedirectResponse("/")

    try:
        session = stripe.checkout.Session.retrieve(session_id)
    except Exception:
        return RedirectResponse("/")

    # Update DB
    now = datetime.now(timezone.utc).isoformat()
    db = get_db()
    db.execute(
        """UPDATE payments SET status='paid', paid_at=?,
           stripe_payment_intent=? WHERE stripe_session_id=?""",
        (now, session.payment_intent, session_id),
    )
    db.commit()

    # Get payment details
    row = db.execute(
        "SELECT * FROM payments WHERE stripe_session_id=?", (session_id,)
    ).fetchone()
    db.close()

    if row:
        reg = row["reg_number"]
        hours = row["duration_hours"]
        amount = row["amount_pence"]
        dur_label = f"{hours} hour{'s' if hours != 1 else ''}"
        amount_display = f"£{amount/100:.2f}"
    else:
        reg = session.metadata.get("reg_number", "N/A")
        hours = int(session.metadata.get("duration_hours", 0))
        dur_label = f"{hours} hour{'s' if hours != 1 else ''}"
        amount_display = f"£{session.amount_total/100:.2f}" if session.amount_total else "N/A"

    return SUCCESS_HTML.replace(
        "{{REG}}", reg
    ).replace(
        "{{DURATION}}", dur_label
    ).replace(
        "{{AMOUNT}}", amount_display
    ).replace(
        "{{TIME}}", datetime.now(timezone.utc).strftime("%d %b %Y at %H:%M")
    )

# ── Cancel Page ────────────────────────────────────────────────────
@app.get("/cancel", response_class=HTMLResponse)
def cancel_page():
    return CANCEL_HTML

# ── Stripe Webhook ─────────────────────────────────────────────────
@app.post("/api/webhooks/stripe")
async def stripe_webhook(request: Request):
    payload = await request.body()
    sig = request.headers.get("stripe-signature", "")

    if STRIPE_WEBHOOK_SECRET:
        try:
            event = stripe.Webhook.construct_event(
                payload, sig, STRIPE_WEBHOOK_SECRET
            )
        except (ValueError, Exception):
            raise HTTPException(400, "Invalid signature")
    else:
        
        event = json.loads(payload)

    event_type = event.get("type", "") if isinstance(event, dict) else event.type

    if event_type == "checkout.session.completed":
        data = event.get("data", {}).get("object", {}) if isinstance(event, dict) else event.data.object
        session_id = data.get("id") if isinstance(data, dict) else data.id
        payment_intent = data.get("payment_intent") if isinstance(data, dict) else data.payment_intent

        now = datetime.now(timezone.utc).isoformat()
        db = get_db()
        db.execute(
            """UPDATE payments SET status='paid', paid_at=?,
               stripe_payment_intent=? WHERE stripe_session_id=?""",
            (now, payment_intent, session_id),
        )
        db.commit()
        db.close()

    return {"received": True}

# ── Admin: List Payments ───────────────────────────────────────────
@app.get("/api/payments")
def list_payments(limit: int = 50, status: str = ""):
    db = get_db()
    if status:
        rows = db.execute(
            "SELECT * FROM payments WHERE status=? ORDER BY created_at DESC LIMIT ?",
            (status, limit),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM payments ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
    db.close()
    return [dict(r) for r in rows]



# ── Parking Sessions ───────────────────────────────────────────────

def init_sessions_db():
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS parking_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            plate TEXT NOT NULL,
            entry_time TEXT NOT NULL,
            exit_time TEXT,
            duration_minutes INTEGER,
            amount_pence INTEGER,
            status TEXT NOT NULL DEFAULT 'active',
            payment_id INTEGER REFERENCES payments(id),
            bollard_id TEXT,
            site TEXT DEFAULT 'KRS01',
            created_at TEXT NOT NULL,
            updated_at TEXT
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_sessions_plate_status 
        ON parking_sessions(plate, status)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS blacklist (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            plate TEXT NOT NULL UNIQUE,
            reason TEXT,
            added_by TEXT,
            created_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS site_config (
            site TEXT PRIMARY KEY,
            capacity INTEGER DEFAULT 100,
            current_count INTEGER DEFAULT 0,
            grace_minutes INTEGER DEFAULT 15,
            updated_at TEXT
        )
    """)
    # Insert default site config if not exists
    conn.execute("""
        INSERT OR IGNORE INTO site_config (site, capacity, current_count, grace_minutes, updated_at)
        VALUES ('KRS01', 100, 0, 15, datetime('now'))
    """)
    conn.commit()
    conn.close()


def calculate_session_price(minutes: int) -> int:
    """Calculate price in pence based on duration in minutes."""
    if minutes <= 0:
        return 0
    hours = max(1, -(-minutes // 60))  # Ceiling division
    if hours <= 8:
        return hours * 60  # £0.60/hr
    if hours <= 12:
        return 500  # £5.00 flat
    # Over 12: £5.00 + £1.00 per additional hour
    return 500 + (hours - 12) * 100


# ── Session Endpoints ──────────────────────────────────────────────

@app.post("/api/sessions/entry")
async def create_entry_session(request: Request):
    """Record a vehicle entry. Called by SentryFlow on plate detection."""
    body = await request.json()
    plate = body.get("plate", "").upper().strip().replace(" ", "")
    bollard_id = body.get("bollard_id", "")
    site = body.get("site", "KRS01")
    
    if not plate or len(plate) < 2:
        raise HTTPException(400, "Invalid plate")
    
    # Format plate
    if len(plate) >= 5:
        plate_fmt = plate[:-3] + " " + plate[-3:]
    else:
        plate_fmt = plate
    
    db = get_db()
    
    # Check blacklist
    bl = db.execute("SELECT * FROM blacklist WHERE plate=?", (plate,)).fetchone()
    if bl:
        db.close()
        return JSONResponse({"status": "denied", "reason": "blacklisted", 
                           "detail": bl["reason"] or "Vehicle is blacklisted"}, status_code=403)
    
    # Check capacity
    site_cfg = db.execute("SELECT * FROM site_config WHERE site=?", (site,)).fetchone()
    if site_cfg and site_cfg["current_count"] >= site_cfg["capacity"]:
        db.close()
        return JSONResponse({"status": "denied", "reason": "full",
                           "detail": "Car park is full"}, status_code=403)
    
    # Check for existing active session (re-entry without exit)
    existing = db.execute(
        "SELECT * FROM parking_sessions WHERE plate=? AND status='active' ORDER BY entry_time DESC LIMIT 1",
        (plate,)
    ).fetchone()
    
    now = datetime.now(timezone.utc).isoformat()
    
    if existing:
        # Already has active session — just acknowledge
        db.close()
        return {"status": "ok", "action": "existing_session", "plate": plate_fmt,
                "session_id": existing["id"], "entry_time": existing["entry_time"]}
    
    # Create new session
    db.execute(
        """INSERT INTO parking_sessions (plate, entry_time, status, bollard_id, site, created_at, updated_at)
           VALUES (?, ?, 'active', ?, ?, ?, ?)""",
        (plate_fmt, now, bollard_id, site, now, now)
    )
    # Increment count
    db.execute(
        "UPDATE site_config SET current_count = current_count + 1, updated_at = ? WHERE site = ?",
        (now, site)
    )
    db.commit()
    session_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    db.close()
    
    return {"status": "ok", "action": "created", "plate": plate_fmt,
            "session_id": session_id, "entry_time": now}


@app.post("/api/sessions/exit")
async def process_exit(request: Request):
    """Check if vehicle can exit. Called by SentryFlow on exit plate detection."""
    body = await request.json()
    plate = body.get("plate", "").upper().strip().replace(" ", "")
    site = body.get("site", "KRS01")
    
    if not plate or len(plate) < 2:
        raise HTTPException(400, "Invalid plate")
    
    if len(plate) >= 5:
        plate_fmt = plate[:-3] + " " + plate[-3:]
    else:
        plate_fmt = plate
    
    db = get_db()
    
    # Find active session
    session = db.execute(
        "SELECT * FROM parking_sessions WHERE plate=? AND status='active' ORDER BY entry_time DESC LIMIT 1",
        (plate,)
    ).fetchone()
    
    if not session:
        # Try with formatted plate
        session = db.execute(
            "SELECT * FROM parking_sessions WHERE plate=? AND status='active' ORDER BY entry_time DESC LIMIT 1",
            (plate_fmt,)
        ).fetchone()
    
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    
    # Get grace period
    site_cfg = db.execute("SELECT * FROM site_config WHERE site=?", (site,)).fetchone()
    grace_minutes = site_cfg["grace_minutes"] if site_cfg else 15
    
    if not session:
        # No entry recorded — allow exit (could be pre-existing vehicle)
        db.close()
        return {"status": "ok", "action": "no_session", "plate": plate_fmt,
                "can_exit": True, "reason": "No entry recorded — free exit"}
    
    entry_time = datetime.fromisoformat(session["entry_time"].replace("Z", "+00:00"))
    duration = now - entry_time
    duration_minutes = int(duration.total_seconds() / 60)
    amount = calculate_session_price(duration_minutes)
    
    # Check grace period (free if under grace)
    if duration_minutes <= grace_minutes:
        db.execute(
            """UPDATE parking_sessions SET exit_time=?, duration_minutes=?, amount_pence=0,
               status='completed_grace', updated_at=? WHERE id=?""",
            (now_iso, duration_minutes, now_iso, session["id"])
        )
        db.execute(
            "UPDATE site_config SET current_count = MAX(0, current_count - 1), updated_at=? WHERE site=?",
            (now_iso, site)
        )
        db.commit()
        db.close()
        return {"status": "ok", "action": "grace_period", "plate": plate_fmt,
                "can_exit": True, "duration_minutes": duration_minutes,
                "reason": f"Within {grace_minutes}min grace period"}
    
    # Check if paid
    payment = db.execute(
        """SELECT * FROM payments WHERE reg_number=? AND status='paid' 
           AND created_at >= ? ORDER BY created_at DESC LIMIT 1""",
        (plate_fmt, session["entry_time"])
    ).fetchone()
    
    if not payment:
        # Also try without space
        payment = db.execute(
            """SELECT * FROM payments WHERE REPLACE(reg_number, ' ', '')=? AND status='paid'
               AND created_at >= ? ORDER BY created_at DESC LIMIT 1""",
            (plate, session["entry_time"])
        ).fetchone()
    
    if payment:
        # Paid — allow exit
        db.execute(
            """UPDATE parking_sessions SET exit_time=?, duration_minutes=?, amount_pence=?,
               status='completed_paid', payment_id=?, updated_at=? WHERE id=?""",
            (now_iso, duration_minutes, amount, payment["id"], now_iso, session["id"])
        )
        db.execute(
            "UPDATE site_config SET current_count = MAX(0, current_count - 1), updated_at=? WHERE site=?",
            (now_iso, site)
        )
        db.commit()
        db.close()
        return {"status": "ok", "action": "paid", "plate": plate_fmt,
                "can_exit": True, "duration_minutes": duration_minutes,
                "amount_pence": payment["amount_pence"],
                "reason": "Payment confirmed"}
    
    # Not paid — deny exit
    db.execute(
        """UPDATE parking_sessions SET duration_minutes=?, amount_pence=?, updated_at=? WHERE id=?""",
        (duration_minutes, amount, now_iso, session["id"])
    )
    db.commit()
    db.close()
    
    hours_display = max(1, -(-duration_minutes // 60))
    amount_display = f"£{amount/100:.2f}"
    
    return {"status": "ok", "action": "unpaid", "plate": plate_fmt,
            "can_exit": False, "duration_minutes": duration_minutes,
            "amount_pence": amount, "amount_display": amount_display,
            "reason": f"Please pay {amount_display} at payments.kylerise.info"}


@app.get("/api/sessions/{plate}")
def get_session(plate: str):
    """Look up active session for a plate."""
    plate = plate.upper().strip().replace(" ", "")
    if len(plate) >= 5:
        plate_fmt = plate[:-3] + " " + plate[-3:]
    else:
        plate_fmt = plate
    
    db = get_db()
    session = db.execute(
        "SELECT * FROM parking_sessions WHERE (plate=? OR plate=?) AND status='active' ORDER BY entry_time DESC LIMIT 1",
        (plate, plate_fmt)
    ).fetchone()
    db.close()
    
    if not session:
        raise HTTPException(404, "No active session found")
    
    return dict(session)


@app.get("/api/sessions")
def list_sessions(status: str = "active", limit: int = 50, site: str = "KRS01"):
    """List parking sessions."""
    db = get_db()
    rows = db.execute(
        "SELECT * FROM parking_sessions WHERE status=? AND site=? ORDER BY entry_time DESC LIMIT ?",
        (status, site, limit)
    ).fetchall()
    db.close()
    return [dict(r) for r in rows]


@app.get("/api/site/{site}")
def get_site_status(site: str = "KRS01"):
    """Get site capacity and count."""
    db = get_db()
    cfg = db.execute("SELECT * FROM site_config WHERE site=?", (site,)).fetchone()
    active = db.execute(
        "SELECT COUNT(*) as count FROM parking_sessions WHERE site=? AND status='active'",
        (site,)
    ).fetchone()
    db.close()
    
    if not cfg:
        raise HTTPException(404, "Site not found")
    
    return {
        "site": site,
        "capacity": cfg["capacity"],
        "current_count": active["count"],
        "spaces_available": max(0, cfg["capacity"] - active["count"]),
        "grace_minutes": cfg["grace_minutes"]
    }


# ── Blacklist Management ───────────────────────────────────────────

@app.post("/api/blacklist")
async def add_to_blacklist(request: Request):
    """Add a plate to the blacklist."""
    body = await request.json()
    plate = body.get("plate", "").upper().strip().replace(" ", "")
    reason = body.get("reason", "")
    added_by = body.get("added_by", "api")
    
    if not plate:
        raise HTTPException(400, "Plate required")
    
    now = datetime.now(timezone.utc).isoformat()
    db = get_db()
    try:
        db.execute(
            "INSERT INTO blacklist (plate, reason, added_by, created_at) VALUES (?, ?, ?, ?)",
            (plate, reason, added_by, now)
        )
        db.commit()
    except sqlite3.IntegrityError:
        db.close()
        raise HTTPException(409, "Already blacklisted")
    db.close()
    return {"status": "ok", "plate": plate}


@app.delete("/api/blacklist/{plate}")
def remove_from_blacklist(plate: str):
    """Remove a plate from the blacklist."""
    plate = plate.upper().strip().replace(" ", "")
    db = get_db()
    db.execute("DELETE FROM blacklist WHERE plate=?", (plate,))
    db.commit()
    db.close()
    return {"status": "ok", "plate": plate}


@app.get("/api/blacklist")
def list_blacklist():
    """List all blacklisted plates."""
    db = get_db()
    rows = db.execute("SELECT * FROM blacklist ORDER BY created_at DESC").fetchall()
    db.close()
    return [dict(r) for r in rows]


# ── HTML Templates ─────────────────────────────────────────────────

LANDING_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<title>Kyle Rise Car Park — Pay for Parking</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<script src="https://cdn.tailwindcss.com"></script>
<script>
tailwind.config = {
  theme: {
    extend: {
      colors: {
        kr: {
          bg: '#030712',
          card: '#111827',
          border: '#1F2937',
          yellow: '#FACC15',
          teal: '#14B8A6',
          gray: '#9CA3AF',
          text: '#F9FAFB',
        }
      },
      fontFamily: { inter: ['Inter', 'sans-serif'] }
    }
  }
}
</script>
<style>
  body { font-family: 'Inter', sans-serif; background: #030712; }
  .tariff-btn { transition: all 0.15s ease; }
  .tariff-btn.selected { background: #14B8A6; border-color: #14B8A6; color: white; }
  .tariff-btn:not(.selected):hover { border-color: #FACC15; background: rgba(250,204,21,0.05); }
  input:focus { outline: none; box-shadow: 0 0 0 2px #14B8A6; }
  .pulse { animation: pulse-glow 2s infinite; }
  @keyframes pulse-glow { 0%,100% { box-shadow: 0 0 0 0 rgba(20,184,166,0.4); } 50% { box-shadow: 0 0 0 8px rgba(20,184,166,0); } }
</style>
</head>
<body class="min-h-screen text-kr-text">

<!-- Header -->
<header class="sticky top-0 z-50 bg-kr-bg/95 backdrop-blur-sm border-b border-kr-border">
  <div class="max-w-lg mx-auto px-4 py-3 flex items-center gap-3">
    <div class="w-10 h-10 rounded-lg bg-kr-yellow flex items-center justify-center">
      <span class="text-kr-bg font-extrabold text-lg">KR</span>
    </div>
    <div>
      <div class="font-bold text-base leading-tight">Kyle Rise</div>
      <div class="text-xs text-kr-gray">Car Park • Ayr</div>
    </div>
  </div>
</header>

<main class="max-w-lg mx-auto px-4 py-6 pb-32">

  <!-- Welcome -->
  <div class="text-center mb-8">
    <h1 class="text-2xl font-bold mb-1">Pay for Parking</h1>
    <p class="text-kr-gray text-sm">Enter your vehicle details and select duration</p>
  </div>

  <form id="payForm" action="/api/checkout" method="POST">
    <input type="hidden" name="sign_id" value="{{SIGN_ID}}">

    <!-- Registration Input -->
    <div class="mb-6">
      <label class="block text-sm font-semibold mb-2 text-kr-gray">Vehicle Registration</label>
      <input
        type="text"
        name="reg_number"
        id="regInput"
        required
        maxlength="8"
        autocomplete="off"
        autocapitalize="characters"
        spellcheck="false"
        placeholder="AB12 CDE"
        class="w-full bg-kr-card border-2 border-kr-border rounded-xl px-4 py-4 text-center text-2xl font-bold tracking-[0.2em] uppercase text-kr-yellow placeholder:text-gray-600 placeholder:tracking-[0.15em]"
      >
      <p id="regError" class="text-red-400 text-xs mt-1 hidden">Please enter a valid UK registration</p>
    </div>

    <!-- Duration Selection -->
    <div class="mb-6">
      <label class="block text-sm font-semibold mb-3 text-kr-gray">Select Duration</label>
      <input type="hidden" name="duration_hours" id="durationInput" required>
      <div class="grid grid-cols-4 gap-2" id="tariffGrid">
        <button type="button" class="tariff-btn rounded-xl border-2 border-kr-border bg-kr-card p-3 text-center" data-hours="1" data-price="60">
          <div class="font-bold text-base">1hr</div>
          <div class="text-xs text-kr-gray">£0.60</div>
        </button>
        <button type="button" class="tariff-btn rounded-xl border-2 border-kr-border bg-kr-card p-3 text-center" data-hours="2" data-price="120">
          <div class="font-bold text-base">2hr</div>
          <div class="text-xs text-kr-gray">£1.20</div>
        </button>
        <button type="button" class="tariff-btn rounded-xl border-2 border-kr-border bg-kr-card p-3 text-center" data-hours="3" data-price="180">
          <div class="font-bold text-base">3hr</div>
          <div class="text-xs text-kr-gray">£1.80</div>
        </button>
        <button type="button" class="tariff-btn rounded-xl border-2 border-kr-border bg-kr-card p-3 text-center" data-hours="4" data-price="240">
          <div class="font-bold text-base">4hr</div>
          <div class="text-xs text-kr-gray">£2.40</div>
        </button>
        <button type="button" class="tariff-btn rounded-xl border-2 border-kr-border bg-kr-card p-3 text-center" data-hours="5" data-price="300">
          <div class="font-bold text-base">5hr</div>
          <div class="text-xs text-kr-gray">£3.00</div>
        </button>
        <button type="button" class="tariff-btn rounded-xl border-2 border-kr-border bg-kr-card p-3 text-center" data-hours="6" data-price="360">
          <div class="font-bold text-base">6hr</div>
          <div class="text-xs text-kr-gray">£3.60</div>
        </button>
        <button type="button" class="tariff-btn rounded-xl border-2 border-kr-border bg-kr-card p-3 text-center" data-hours="7" data-price="420">
          <div class="font-bold text-base">7hr</div>
          <div class="text-xs text-kr-gray">£4.20</div>
        </button>
        <button type="button" class="tariff-btn rounded-xl border-2 border-kr-border bg-kr-card p-3 text-center" data-hours="8" data-price="480">
          <div class="font-bold text-base">8hr</div>
          <div class="text-xs text-kr-gray">£4.80</div>
        </button>
      </div>

      <!-- Extended parking -->
      <div class="mt-3 grid grid-cols-2 gap-2">
        <button type="button" class="tariff-btn rounded-xl border-2 border-kr-border bg-kr-card p-3 text-center" data-hours="12" data-price="500">
          <div class="font-bold text-base">Up to 12hr</div>
          <div class="text-xs text-kr-yellow font-semibold">£5.00</div>
        </button>
        <button type="button" class="tariff-btn rounded-xl border-2 border-kr-border bg-kr-card p-3 text-center" data-hours="24" data-price="1700">
          <div class="font-bold text-base">All Day (24hr)</div>
          <div class="text-xs text-kr-gray">£17.00</div>
        </button>
      </div>
    </div>

    <!-- Price Summary (shown when duration selected) -->
    <div id="summary" class="hidden mb-6 bg-kr-card border border-kr-border rounded-xl p-4">
      <div class="flex justify-between items-center">
        <div>
          <div class="text-sm text-kr-gray">Total to pay</div>
          <div id="summaryDuration" class="text-sm text-kr-gray"></div>
        </div>
        <div id="summaryPrice" class="text-3xl font-extrabold text-kr-yellow"></div>
      </div>
    </div>

    <!-- Pay Button -->
    <button
      type="submit"
      id="payBtn"
      disabled
      class="w-full bg-kr-teal disabled:bg-gray-700 disabled:text-gray-500 text-white font-bold text-lg rounded-xl py-4 transition-all pulse disabled:shadow-none"
    >
      Pay Now
    </button>

    <p class="text-center text-xs text-kr-gray mt-3">
      Secure payment via Stripe • Card, Apple Pay & Google Pay accepted
    </p>
  </form>

  <!-- Tariff Info -->
  <div class="mt-8 bg-kr-card border border-kr-border rounded-xl p-4">
    <h3 class="font-semibold text-sm mb-2 text-kr-gray">Parking Tariff</h3>
    <div class="text-xs text-kr-gray space-y-1">
      <p>• £0.60 per hour (1-8 hours)</p>
      <p>• Up to 12 hours: £5.00 flat</p>
      <p>• Over 12 hours: £5.00 + £1.00/additional hour</p>
    </div>
  </div>

  <div class="mt-4 text-center">
    <p class="text-xs text-gray-600">Kyle Rise Car Park • Carrick Street, Ayr, KA7 1RZ</p>
    <p class="text-xs text-gray-600 mt-1">Need help? Call <a href="tel:03455481716" class="text-kr-teal">0345 548 1716</a></p>
  </div>

</main>

<script>
// Registration input formatting
const regInput = document.getElementById('regInput');
const regError = document.getElementById('regError');
regInput.addEventListener('input', function() {
  let v = this.value.toUpperCase().replace(/[^A-Z0-9]/g, '');
  if (v.length > 7) v = v.substring(0, 7);
  // Auto-format: add space before last 3 chars
  if (v.length >= 5) {
    this.value = v.substring(0, v.length - 3) + ' ' + v.substring(v.length - 3);
  } else {
    this.value = v;
  }
  validateForm();
});

// Duration selection
let selectedHours = 0;
let selectedPrice = 0;
document.querySelectorAll('.tariff-btn').forEach(btn => {
  btn.addEventListener('click', function() {
    document.querySelectorAll('.tariff-btn').forEach(b => b.classList.remove('selected'));
    this.classList.add('selected');
    selectedHours = parseInt(this.dataset.hours);
    selectedPrice = parseInt(this.dataset.price);
    document.getElementById('durationInput').value = selectedHours;

    const summary = document.getElementById('summary');
    summary.classList.remove('hidden');
    document.getElementById('summaryPrice').textContent = '£' + (selectedPrice / 100).toFixed(2);
    const durText = selectedHours === 1 ? '1 hour' : selectedHours + ' hours';
    document.getElementById('summaryDuration').textContent = durText;

    validateForm();
  });
});

function validateForm() {
  const reg = regInput.value.replace(/\\s/g, '');
  const valid = reg.length >= 2 && reg.length <= 7 && selectedHours > 0;
  document.getElementById('payBtn').disabled = !valid;

  if (reg.length > 0 && reg.length < 2) {
    regError.classList.remove('hidden');
  } else {
    regError.classList.add('hidden');
  }
}

// Form submission — show loading state
document.getElementById('payForm').addEventListener('submit', function() {
  const btn = document.getElementById('payBtn');
  btn.disabled = true;
  btn.innerHTML = '<svg class="animate-spin inline h-5 w-5 mr-2" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24"><circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle><path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z"></path></svg>Redirecting to payment...';
});
</script>
</body>
</html>"""

SUCCESS_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<title>Payment Successful — Kyle Rise Car Park</title>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<script src="https://cdn.tailwindcss.com"></script>
<script>
tailwind.config = {
  theme: {
    extend: {
      colors: {
        kr: { bg: '#030712', card: '#111827', border: '#1F2937', yellow: '#FACC15', teal: '#14B8A6', gray: '#9CA3AF', text: '#F9FAFB' }
      },
      fontFamily: { inter: ['Inter', 'sans-serif'] }
    }
  }
}
</script>
<style>body { font-family: 'Inter', sans-serif; background: #030712; }</style>
</head>
<body class="min-h-screen text-kr-text">

<header class="bg-kr-bg border-b border-kr-border">
  <div class="max-w-lg mx-auto px-4 py-3 flex items-center gap-3">
    <div class="w-10 h-10 rounded-lg bg-kr-yellow flex items-center justify-center">
      <span class="text-kr-bg font-extrabold text-lg">KR</span>
    </div>
    <div>
      <div class="font-bold text-base leading-tight">Kyle Rise</div>
      <div class="text-xs text-kr-gray">Car Park • Ayr</div>
    </div>
  </div>
</header>

<main class="max-w-lg mx-auto px-4 py-8">

  <!-- Success Icon -->
  <div class="text-center mb-6">
    <div class="w-20 h-20 mx-auto rounded-full bg-emerald-500/20 flex items-center justify-center mb-4">
      <svg class="w-10 h-10 text-emerald-400" fill="none" stroke="currentColor" stroke-width="3" viewBox="0 0 24 24">
        <path stroke-linecap="round" stroke-linejoin="round" d="M5 13l4 4L19 7"></path>
      </svg>
    </div>
    <h1 class="text-2xl font-bold text-emerald-400">Payment Successful</h1>
    <p class="text-kr-gray text-sm mt-1">Thank you for parking with Kyle Rise</p>
  </div>

  <!-- Receipt Card -->
  <div class="bg-kr-card border border-kr-border rounded-2xl overflow-hidden mb-6">
    <div class="bg-emerald-500/10 px-5 py-3 border-b border-kr-border">
      <div class="text-sm font-semibold text-emerald-400">Parking Receipt</div>
    </div>
    <div class="p-5 space-y-4">
      <div class="flex justify-between">
        <span class="text-kr-gray text-sm">Vehicle</span>
        <span class="font-bold text-lg text-kr-yellow tracking-wider">{{REG}}</span>
      </div>
      <div class="flex justify-between">
        <span class="text-kr-gray text-sm">Duration</span>
        <span class="font-semibold">{{DURATION}}</span>
      </div>
      <div class="flex justify-between">
        <span class="text-kr-gray text-sm">Amount Paid</span>
        <span class="font-bold text-xl text-kr-yellow">{{AMOUNT}}</span>
      </div>
      <div class="border-t border-kr-border pt-3">
        <div class="flex justify-between">
          <span class="text-kr-gray text-sm">Paid at</span>
          <span class="text-sm">{{TIME}}</span>
        </div>
        <div class="flex justify-between mt-1">
          <span class="text-kr-gray text-sm">Location</span>
          <span class="text-sm">Kyle Rise, Ayr</span>
        </div>
      </div>
    </div>
  </div>

  <!-- Note -->
  <div class="bg-blue-500/10 border border-blue-500/20 rounded-xl p-4 mb-6">
    <p class="text-sm text-blue-300">
      <strong>Keep this page</strong> as proof of payment. A receipt has also been sent via Stripe.
    </p>
  </div>

  <a href="/" class="block w-full text-center bg-kr-card border border-kr-border text-kr-text font-semibold rounded-xl py-3 hover:bg-kr-border transition-colors">
    Buy Another Ticket
  </a>

  <div class="mt-6 text-center">
    <p class="text-xs text-gray-600">Kyle Rise Car Park • Carrick Street, Ayr, KA7 1RZ</p>
    <p class="text-xs text-gray-600 mt-1">Need help? Call <a href="tel:03455481716" class="text-kr-teal">0345 548 1716</a></p>
  </div>

</main>
</body>
</html>"""

CANCEL_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<title>Payment Cancelled — Kyle Rise Car Park</title>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<script src="https://cdn.tailwindcss.com"></script>
<script>
tailwind.config = {
  theme: {
    extend: {
      colors: {
        kr: { bg: '#030712', card: '#111827', border: '#1F2937', yellow: '#FACC15', teal: '#14B8A6', gray: '#9CA3AF', text: '#F9FAFB' }
      },
      fontFamily: { inter: ['Inter', 'sans-serif'] }
    }
  }
}
</script>
<style>body { font-family: 'Inter', sans-serif; background: #030712; }</style>
</head>
<body class="min-h-screen text-kr-text">

<header class="bg-kr-bg border-b border-kr-border">
  <div class="max-w-lg mx-auto px-4 py-3 flex items-center gap-3">
    <div class="w-10 h-10 rounded-lg bg-kr-yellow flex items-center justify-center">
      <span class="text-kr-bg font-extrabold text-lg">KR</span>
    </div>
    <div>
      <div class="font-bold text-base leading-tight">Kyle Rise</div>
      <div class="text-xs text-kr-gray">Car Park • Ayr</div>
    </div>
  </div>
</header>

<main class="max-w-lg mx-auto px-4 py-8">

  <div class="text-center mb-6">
    <div class="w-20 h-20 mx-auto rounded-full bg-amber-500/20 flex items-center justify-center mb-4">
      <svg class="w-10 h-10 text-amber-400" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24">
        <path stroke-linecap="round" stroke-linejoin="round" d="M6 18L18 6M6 6l12 12"></path>
      </svg>
    </div>
    <h1 class="text-2xl font-bold text-amber-400">Payment Cancelled</h1>
    <p class="text-kr-gray text-sm mt-2">Your payment was not processed. No charge has been made.</p>
  </div>

  <a href="/" class="block w-full text-center bg-kr-teal text-white font-bold rounded-xl py-4 hover:bg-teal-600 transition-colors">
    Try Again
  </a>

  <div class="mt-8 text-center">
    <p class="text-xs text-gray-600">Kyle Rise Car Park • Carrick Street, Ayr, KA7 1RZ</p>
    <p class="text-xs text-gray-600 mt-1">Need help? Call <a href="tel:03455481716" class="text-kr-teal">0345 548 1716</a></p>
  </div>

</main>
</body>
</html>"""

# ── Dashboard Stats ────────────────────────────────────────────────
@app.get("/api/stats/{site}")
def get_site_stats(site: str = "KRS01"):
    """Extended stats for dashboard."""
    db = get_db()
    today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    
    active = db.execute(
        "SELECT COUNT(*) as c FROM parking_sessions WHERE site=? AND status='active'", (site,)
    ).fetchone()["c"]
    
    entries_today = db.execute(
        "SELECT COUNT(*) as c FROM parking_sessions WHERE site=? AND entry_time LIKE ?", (site, f'{today}%')
    ).fetchone()["c"]
    
    exits_today = db.execute(
        "SELECT COUNT(*) as c FROM parking_sessions WHERE site=? AND exit_time LIKE ?", (site, f'{today}%')
    ).fetchone()["c"]
    
    revenue_today = db.execute(
        "SELECT COALESCE(SUM(amount_pence), 0) as r FROM payments WHERE status='completed' AND paid_at LIKE ?", (f'{today}%',)
    ).fetchone()["r"]
    
    avg_stay = db.execute(
        "SELECT AVG(duration_minutes) as a FROM parking_sessions WHERE site=? AND status='completed' AND exit_time LIKE ?", (site, f'{today}%')
    ).fetchone()["a"]
    
    peak = db.execute(
        "SELECT MAX(c) as p FROM (SELECT COUNT(*) as c FROM parking_sessions WHERE site=? AND entry_time LIKE ? GROUP BY substr(entry_time, 1, 13))", (site, f'{today}%')
    ).fetchone()["p"]
    
    cfg = db.execute("SELECT * FROM site_config WHERE site=?", (site,)).fetchone()
    
    db.close()
    return {
        "site": site,
        "capacity": cfg["capacity"] if cfg else 100,
        "current_count": active,
        "spaces_available": max(0, (cfg["capacity"] if cfg else 100) - active),
        "entries_today": entries_today,
        "exits_today": exits_today,
        "revenue_today_pence": revenue_today,
        "avg_stay_minutes": round(avg_stay) if avg_stay else None,
        "peak_occupancy": peak or 0,
    }


# ── Recent Events (for dashboard feed) ────────────────────────────
@app.get("/api/events/{site}")
def get_recent_events(site: str = "KRS01", limit: int = 50):
    """Recent entry/exit events for dashboard."""
    db = get_db()
    rows = db.execute(
        """SELECT id, plate, entry_time, exit_time, duration_minutes, status, bollard_id, site
        FROM parking_sessions WHERE site=? ORDER BY id DESC LIMIT ?""",
        (site, limit)
    ).fetchall()
    db.close()
    
    events = []
    for r in rows:
        r = dict(r)
        events.append({
            "type": "entry",
            "plate": r["plate"],
            "timestamp": r["entry_time"],
            "source": r["bollard_id"] or "unknown",
            "session_id": r["id"],
            "status": r["status"],
        })
        if r["exit_time"]:
            events.append({
                "type": "exit",
                "plate": r["plate"],
                "timestamp": r["exit_time"],
                "source": r["bollard_id"] or "unknown",
                "session_id": r["id"],
                "duration_minutes": r["duration_minutes"],
                "status": r["status"],
            })
    
    events.sort(key=lambda e: e["timestamp"] or "", reverse=True)
    return events[:limit]


# ══════════════════════════════════════════════════════════════════
# ADDITIONAL FEATURES — Staff, Residents, Register Interest, Admin
# ══════════════════════════════════════════════════════════════════

def init_additional_tables():
    """Create tables for register interest, staff passes, resident passes, and retailers."""
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS register_interest (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company_name TEXT NOT NULL,
            contact_name TEXT NOT NULL,
            email TEXT NOT NULL,
            phone TEXT NOT NULL,
            location TEXT NOT NULL,
            num_spaces INTEGER,
            message TEXT,
            created_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS retailers (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            contact TEXT,
            discount_code TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS staff_passes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            retailer_id TEXT NOT NULL REFERENCES retailers(id),
            staff_name TEXT NOT NULL,
            reg_number TEXT NOT NULL,
            pass_type TEXT NOT NULL,
            amount_pence INTEGER NOT NULL,
            stripe_session_id TEXT,
            stripe_payment_intent TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            paid_at TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS resident_passes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            resident_name TEXT NOT NULL,
            reg_number TEXT NOT NULL,
            address TEXT NOT NULL,
            amount_pence INTEGER NOT NULL DEFAULT 8500,
            stripe_session_id TEXT,
            stripe_payment_intent TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            paid_at TEXT
        )
    """)
    conn.commit()
    conn.close()


KR_HEAD = """<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<script src="https://cdn.tailwindcss.com"></script>
<script>
tailwind.config = {
  theme: {
    extend: {
      colors: {
        kr: { bg: '#030712', card: '#111827', border: '#1F2937', yellow: '#FACC15', teal: '#14B8A6', gray: '#9CA3AF', text: '#F9FAFB' }
      },
      fontFamily: { inter: ['Inter', 'sans-serif'] }
    }
  }
}
</script>
<style>body { font-family: 'Inter', sans-serif; background: #030712; } input:focus,select:focus,textarea:focus { outline: none; box-shadow: 0 0 0 2px #14B8A6; }</style>"""

KR_HEADER = """<header class="sticky top-0 z-50 bg-kr-bg/95 backdrop-blur-sm border-b border-kr-border">
  <div class="max-w-lg mx-auto px-4 py-3 flex items-center gap-3">
    <div class="w-10 h-10 rounded-lg bg-kr-yellow flex items-center justify-center">
      <span class="text-kr-bg font-extrabold text-lg">KR</span>
    </div>
    <div>
      <div class="font-bold text-base leading-tight">Kyle Rise</div>
      <div class="text-xs text-kr-gray">Car Park &bull; Ayr</div>
    </div>
  </div>
</header>"""

KR_FOOTER = """<div class="mt-8 text-center pb-8">
  <p class="text-xs text-gray-600">Kyle Rise Car Park &bull; Carrick Street, Ayr, KA7 1RZ</p>
  <p class="text-xs text-gray-600 mt-1">Need help? Call <a href="tel:03455481716" class="text-kr-teal">0345 548 1716</a></p>
  <p class="text-xs text-gray-600 mt-1"><a href="/terms" class="text-kr-teal hover:underline">Terms &amp; Conditions</a> &bull; <a href="/terms#refunds" class="text-kr-teal hover:underline">Refund Policy</a></p>
</div>"""

KR_ADMIN_HEADER = """<header class="sticky top-0 z-50 bg-kr-bg/95 backdrop-blur-sm border-b border-kr-border">
  <div class="max-w-6xl mx-auto px-4 py-3 flex items-center gap-3">
    <div class="w-10 h-10 rounded-lg bg-kr-yellow flex items-center justify-center">
      <span class="text-kr-bg font-extrabold text-lg">KR</span>
    </div>
    <div>
      <div class="font-bold text-base leading-tight">Kyle Rise Admin</div>
      <div class="text-xs text-kr-gray">Retailer Management</div>
    </div>
  </div>
</header>"""


# ── Register Interest ──────────────────────────────────────────────

@app.get("/register-interest", response_class=HTMLResponse)
def register_interest_page():
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
{KR_HEAD}
<title>Register Interest &mdash; Kyle Rise Car Park</title>
</head>
<body class="min-h-screen text-kr-text">
{KR_HEADER}
<main class="max-w-lg mx-auto px-4 py-6 pb-16">
  <div class="text-center mb-8">
    <h1 class="text-2xl font-bold mb-1">Register Your Interest</h1>
    <p class="text-kr-gray text-sm">Interested in professional car park management? Tell us about your site.</p>
  </div>
  <form action="/api/register-interest" method="POST" class="space-y-4">
    <div>
      <label class="block text-sm font-semibold mb-1 text-kr-gray">Company Name</label>
      <input type="text" name="company_name" required class="w-full bg-kr-card border-2 border-kr-border rounded-xl px-4 py-3 text-kr-text" placeholder="Your company name">
    </div>
    <div>
      <label class="block text-sm font-semibold mb-1 text-kr-gray">Contact Name</label>
      <input type="text" name="contact_name" required class="w-full bg-kr-card border-2 border-kr-border rounded-xl px-4 py-3 text-kr-text" placeholder="Full name">
    </div>
    <div>
      <label class="block text-sm font-semibold mb-1 text-kr-gray">Email</label>
      <input type="email" name="email" required class="w-full bg-kr-card border-2 border-kr-border rounded-xl px-4 py-3 text-kr-text" placeholder="you@company.com">
    </div>
    <div>
      <label class="block text-sm font-semibold mb-1 text-kr-gray">Phone</label>
      <input type="tel" name="phone" required class="w-full bg-kr-card border-2 border-kr-border rounded-xl px-4 py-3 text-kr-text" placeholder="07xxx xxxxxx">
    </div>
    <div>
      <label class="block text-sm font-semibold mb-1 text-kr-gray">Car Park Location / Address</label>
      <input type="text" name="location" required class="w-full bg-kr-card border-2 border-kr-border rounded-xl px-4 py-3 text-kr-text" placeholder="Address of car park">
    </div>
    <div>
      <label class="block text-sm font-semibold mb-1 text-kr-gray">Number of Spaces</label>
      <input type="number" name="num_spaces" min="1" class="w-full bg-kr-card border-2 border-kr-border rounded-xl px-4 py-3 text-kr-text" placeholder="e.g. 50">
    </div>
    <div>
      <label class="block text-sm font-semibold mb-1 text-kr-gray">Message (optional)</label>
      <textarea name="message" rows="3" class="w-full bg-kr-card border-2 border-kr-border rounded-xl px-4 py-3 text-kr-text" placeholder="Anything else you'd like us to know"></textarea>
    </div>
    <button type="submit" class="w-full bg-kr-teal text-white font-bold text-lg rounded-xl py-4 hover:bg-teal-600 transition-colors">Submit Interest</button>
  </form>
  {KR_FOOTER}
</main>
</body>
</html>"""


@app.post("/api/register-interest", response_class=HTMLResponse)
def submit_register_interest(
    company_name: str = Form(...),
    contact_name: str = Form(...),
    email: str = Form(...),
    phone: str = Form(...),
    location: str = Form(...),
    num_spaces: int = Form(None),
    message: str = Form(""),
):
    now = datetime.now(timezone.utc).isoformat()
    db = get_db()
    db.execute(
        """INSERT INTO register_interest (company_name, contact_name, email, phone, location, num_spaces, message, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (company_name.strip(), contact_name.strip(), email.strip(), phone.strip(),
         location.strip(), num_spaces, message.strip(), now),
    )
    db.commit()
    db.close()

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
{KR_HEAD}
<title>Thank You &mdash; Kyle Rise Car Park</title>
</head>
<body class="min-h-screen text-kr-text">
{KR_HEADER}
<main class="max-w-lg mx-auto px-4 py-8">
  <div class="text-center mb-6">
    <div class="w-20 h-20 mx-auto rounded-full bg-emerald-500/20 flex items-center justify-center mb-4">
      <svg class="w-10 h-10 text-emerald-400" fill="none" stroke="currentColor" stroke-width="3" viewBox="0 0 24 24">
        <path stroke-linecap="round" stroke-linejoin="round" d="M5 13l4 4L19 7"></path>
      </svg>
    </div>
    <h1 class="text-2xl font-bold text-emerald-400">Thank You!</h1>
    <p class="text-kr-gray text-sm mt-2">We've received your interest, <strong class="text-kr-text">{contact_name.strip()}</strong>.</p>
    <p class="text-kr-gray text-sm mt-1">Our team will be in touch about <strong class="text-kr-text">{company_name.strip()}</strong> shortly.</p>
  </div>
  <a href="/register-interest" class="block w-full text-center bg-kr-card border border-kr-border text-kr-text font-semibold rounded-xl py-3 hover:bg-kr-border transition-colors">Submit Another</a>
  {KR_FOOTER}
</main>
</body>
</html>"""


# ── Staff Parking ──────────────────────────────────────────────────

STAFF_RATES = {
    "3day": {"label": "3 Days / Week", "pence": 1100, "display": "£11.00", "desc": "Weekly pass — park any 3 days per week"},
    "5day": {"label": "5 Days / Week", "pence": 1800, "display": "£18.00", "desc": "Weekly pass — park any 5 days per week"},
    "7day": {"label": "7 Days / Week", "pence": 2500, "display": "£25.00", "desc": "Weekly pass — park every day of the week"},
    "12month": {"label": "12 Days / Month", "pence": 4000, "display": "£40.00", "desc": "Monthly pass — park any 12 days in the month"},
    "20month": {"label": "20 Days / Month", "pence": 6800, "display": "£68.00", "desc": "Monthly pass — 5 days a week for the full month"},
    "7month": {"label": "Calendar Month", "pence": 9600, "display": "£96.00", "desc": "Monthly pass — unlimited parking, every day for the full calendar month"},
}


@app.get("/staff", response_class=HTMLResponse)
def staff_parking_page(retailer: str = Query(None)):
    if not retailer:
        return _staff_error_page("Missing retailer ID. Please scan the QR code provided by your employer.")

    db = get_db()
    row = db.execute("SELECT * FROM retailers WHERE id=?", (retailer,)).fetchone()
    db.close()

    if not row:
        return _staff_error_page("Invalid retailer ID. The QR code may be out of date. Please contact your manager.")

    retailer_name = row["name"]

    weekly_keys = ["3day", "5day", "7day"]
    monthly_keys = ["12month", "20month", "7month"]

    weekly_buttons = ""
    for key in weekly_keys:
        rate = STAFF_RATES[key]
        weekly_buttons += f"""
        <label class="rate-opt block cursor-pointer rounded-xl border-2 border-kr-border bg-kr-card p-4 transition-all hover:border-kr-yellow">
          <input type="radio" name="pass_type" value="{key}" class="hidden peer" required>
          <div class="flex justify-between items-center">
            <span class="font-semibold">{rate['label']}</span>
            <span class="text-xl font-bold text-kr-yellow">{rate['display']}</span>
          </div>
          <div class="text-xs text-kr-gray mt-1">{rate['desc']}</div>
        </label>"""

    monthly_buttons = ""
    for key in monthly_keys:
        rate = STAFF_RATES[key]
        monthly_buttons += f"""
        <label class="rate-opt block cursor-pointer rounded-xl border-2 border-kr-border bg-kr-card p-4 transition-all hover:border-kr-yellow">
          <input type="radio" name="pass_type" value="{key}" class="hidden peer" required>
          <div class="flex justify-between items-center">
            <span class="font-semibold">{rate['label']}</span>
            <span class="text-xl font-bold text-kr-yellow">{rate['display']}</span>
          </div>
          <div class="text-xs text-kr-gray mt-1">{rate['desc']}</div>
        </label>"""

    rate_buttons = f"""
      <div class="mb-4">
        <div class="text-xs font-bold text-kr-teal uppercase tracking-widest mb-2">Weekly Passes</div>
        <div class="space-y-3">{weekly_buttons}</div>
      </div>
      <div>
        <div class="text-xs font-bold text-kr-yellow uppercase tracking-widest mb-2">Monthly Passes</div>
        <div class="space-y-3">{monthly_buttons}</div>
      </div>"""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
{KR_HEAD}
<title>Staff Parking &mdash; Kyle Rise Car Park</title>
<style>
  .rate-opt:has(input:checked) {{ border-color: #14B8A6; background: rgba(20,184,166,0.08); }}
</style>
</head>
<body class="min-h-screen text-kr-text">
{KR_HEADER}
<main class="max-w-lg mx-auto px-4 py-6 pb-16">
  <div class="text-center mb-6">
    <div class="inline-block bg-kr-teal/10 text-kr-teal text-xs font-semibold px-3 py-1 rounded-full mb-3">Staff Parking</div>
    <h1 class="text-2xl font-bold mb-1">{retailer_name}</h1>
    <p class="text-kr-gray text-sm">Purchase your monthly staff parking pass</p>
  </div>
  <form action="/api/staff-checkout" method="POST" id="staffForm" class="space-y-4">
    <input type="hidden" name="retailer_id" value="{retailer}">
    <div>
      <label class="block text-sm font-semibold mb-1 text-kr-gray">Your Name</label>
      <input type="text" name="staff_name" required class="w-full bg-kr-card border-2 border-kr-border rounded-xl px-4 py-3 text-kr-text" placeholder="Full name">
    </div>
    <div>
      <label class="block text-sm font-semibold mb-1 text-kr-gray">Vehicle Registration</label>
      <input type="text" name="reg_number" required maxlength="8" autocapitalize="characters" spellcheck="false"
        class="w-full bg-kr-card border-2 border-kr-border rounded-xl px-4 py-3 text-center text-xl font-bold tracking-[0.15em] uppercase text-kr-yellow placeholder:text-gray-600"
        placeholder="AB12 CDE">
    </div>
    <div>
      <label class="block text-sm font-semibold mb-3 text-kr-gray">Select Pass Type</label>
      {rate_buttons}
    </div>
    <button type="submit" class="w-full bg-kr-teal text-white font-bold text-lg rounded-xl py-4 hover:bg-teal-600 transition-colors mt-2">Pay Now</button>
    <p class="text-center text-xs text-kr-gray">Secure payment via Stripe</p>
  </form>
  {KR_FOOTER}
</main>
</body>
</html>"""


def _staff_error_page(message: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
{KR_HEAD}
<title>Error &mdash; Kyle Rise Car Park</title>
</head>
<body class="min-h-screen text-kr-text">
{KR_HEADER}
<main class="max-w-lg mx-auto px-4 py-8">
  <div class="text-center mb-6">
    <div class="w-20 h-20 mx-auto rounded-full bg-red-500/20 flex items-center justify-center mb-4">
      <svg class="w-10 h-10 text-red-400" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24">
        <path stroke-linecap="round" stroke-linejoin="round" d="M12 9v2m0 4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z"></path>
      </svg>
    </div>
    <h1 class="text-2xl font-bold text-red-400">Invalid Link</h1>
    <p class="text-kr-gray text-sm mt-2">{message}</p>
  </div>
  <a href="/" class="block w-full text-center bg-kr-card border border-kr-border text-kr-text font-semibold rounded-xl py-3 hover:bg-kr-border transition-colors">Go to Home</a>
  {KR_FOOTER}
</main>
</body>
</html>"""


@app.post("/api/staff-checkout")
def staff_checkout(
    retailer_id: str = Form(...),
    staff_name: str = Form(...),
    reg_number: str = Form(...),
    pass_type: str = Form(...),
):
    db = get_db()
    retailer = db.execute("SELECT * FROM retailers WHERE id=?", (retailer_id,)).fetchone()
    if not retailer:
        db.close()
        raise HTTPException(400, "Invalid retailer")

    if pass_type not in STAFF_RATES:
        db.close()
        raise HTTPException(400, "Invalid pass type")

    rate = STAFF_RATES[pass_type]
    reg = reg_number.upper().strip().replace(" ", "")
    if len(reg) >= 5:
        reg_formatted = reg[:-3] + " " + reg[-3:]
    else:
        reg_formatted = reg

    now = datetime.now(timezone.utc).isoformat()

    try:
        session = stripe.checkout.Session.create(
            payment_method_types=["card"],
            line_items=[{
                "price_data": {
                    "currency": "gbp",
                    "unit_amount": rate["pence"],
                    "product_data": {
                        "name": f"Staff Parking Pass — {rate['label']}",
                        "description": f"Vehicle: {reg_formatted} | {retailer['name']}",
                    },
                },
                "quantity": 1,
            }],
            mode="payment",
            success_url=f"{BASE_URL}/staff/success?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{BASE_URL}/staff?retailer={retailer_id}",
            metadata={
                "type": "staff_pass",
                "retailer_id": retailer_id,
                "staff_name": staff_name.strip(),
                "reg_number": reg_formatted,
                "pass_type": pass_type,
            },
        )
    except Exception as e:
        db.close()
        error_msg = getattr(e, 'user_message', None) or str(e)
        raise HTTPException(502, f"Payment service error: {error_msg}")

    db.execute(
        """INSERT INTO staff_passes (retailer_id, staff_name, reg_number, pass_type, amount_pence,
           stripe_session_id, status, created_at)
           VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)""",
        (retailer_id, staff_name.strip(), reg_formatted, pass_type, rate["pence"], session.id, now),
    )
    db.commit()
    db.close()
    return RedirectResponse(session.url, status_code=303)


@app.get("/staff/success", response_class=HTMLResponse)
def staff_success(session_id: str = ""):
    if not session_id:
        return RedirectResponse("/")

    try:
        session = stripe.checkout.Session.retrieve(session_id)
    except Exception:
        return RedirectResponse("/")

    now = datetime.now(timezone.utc).isoformat()
    db = get_db()
    db.execute(
        """UPDATE staff_passes SET status='paid', paid_at=?, stripe_payment_intent=?
           WHERE stripe_session_id=?""",
        (now, session.payment_intent, session_id),
    )
    db.commit()

    row = db.execute("SELECT * FROM staff_passes WHERE stripe_session_id=?", (session_id,)).fetchone()
    db.close()

    if row:
        name = row["staff_name"]
        reg = row["reg_number"]
        pass_label = STAFF_RATES.get(row["pass_type"], {}).get("label", row["pass_type"])
        amount = f"£{row['amount_pence']/100:.2f}"
    else:
        meta = session.metadata or {}
        name = meta.get("staff_name", "N/A")
        reg = meta.get("reg_number", "N/A")
        pass_label = meta.get("pass_type", "N/A")
        amount = f"£{session.amount_total/100:.2f}" if session.amount_total else "N/A"

    time_str = datetime.now(timezone.utc).strftime("%d %b %Y at %H:%M")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
{KR_HEAD}
<title>Staff Pass Confirmed &mdash; Kyle Rise Car Park</title>
</head>
<body class="min-h-screen text-kr-text">
{KR_HEADER}
<main class="max-w-lg mx-auto px-4 py-8">
  <div class="text-center mb-6">
    <div class="w-20 h-20 mx-auto rounded-full bg-emerald-500/20 flex items-center justify-center mb-4">
      <svg class="w-10 h-10 text-emerald-400" fill="none" stroke="currentColor" stroke-width="3" viewBox="0 0 24 24">
        <path stroke-linecap="round" stroke-linejoin="round" d="M5 13l4 4L19 7"></path>
      </svg>
    </div>
    <h1 class="text-2xl font-bold text-emerald-400">Staff Pass Confirmed</h1>
    <p class="text-kr-gray text-sm mt-1">Your parking pass is now active</p>
  </div>
  <div class="bg-kr-card border border-kr-border rounded-2xl overflow-hidden mb-6">
    <div class="bg-emerald-500/10 px-5 py-3 border-b border-kr-border">
      <div class="text-sm font-semibold text-emerald-400">Staff Parking Pass</div>
    </div>
    <div class="p-5 space-y-3">
      <div class="flex justify-between"><span class="text-kr-gray text-sm">Name</span><span class="font-semibold">{name}</span></div>
      <div class="flex justify-between"><span class="text-kr-gray text-sm">Vehicle</span><span class="font-bold text-kr-yellow tracking-wider">{reg}</span></div>
      <div class="flex justify-between"><span class="text-kr-gray text-sm">Pass Type</span><span class="font-semibold">{pass_label}</span></div>
      <div class="flex justify-between"><span class="text-kr-gray text-sm">Amount Paid</span><span class="font-bold text-xl text-kr-yellow">{amount}</span></div>
      <div class="border-t border-kr-border pt-3">
        <div class="flex justify-between"><span class="text-kr-gray text-sm">Purchased</span><span class="text-sm">{time_str}</span></div>
      </div>
    </div>
  </div>
  <div class="bg-blue-500/10 border border-blue-500/20 rounded-xl p-4 mb-6">
    <p class="text-sm text-blue-300"><strong>Keep this page</strong> as proof of your staff parking pass.</p>
  </div>
  {KR_FOOTER}
</main>
</body>
</html>"""


# ── Residents Parking ──────────────────────────────────────────────

RESIDENT_MONTHLY_PENCE = 8500

@app.get("/residents", response_class=HTMLResponse)
def residents_page():
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
{KR_HEAD}
<title>Residents Parking &mdash; Kyle Rise Car Park</title>
</head>
<body class="min-h-screen text-kr-text">
{KR_HEADER}
<main class="max-w-lg mx-auto px-4 py-6 pb-16">
  <div class="text-center mb-6">
    <div class="inline-block bg-kr-yellow/10 text-kr-yellow text-xs font-semibold px-3 py-1 rounded-full mb-3">Residents</div>
    <h1 class="text-2xl font-bold mb-1">Residents Parking Pass</h1>
    <p class="text-kr-gray text-sm">Monthly pass for Kyle Rise residents</p>
  </div>
  <div class="bg-kr-card border border-kr-border rounded-xl p-4 mb-6 text-center">
    <div class="text-kr-gray text-sm">Monthly Pass</div>
    <div class="text-4xl font-extrabold text-kr-yellow mt-1">&pound;85.00</div>
    <div class="text-xs text-kr-gray mt-1">Unlimited 24/7 parking access</div>
  </div>
  <form action="/api/residents-checkout" method="POST" class="space-y-4">
    <div>
      <label class="block text-sm font-semibold mb-1 text-kr-gray">Resident Name</label>
      <input type="text" name="resident_name" required class="w-full bg-kr-card border-2 border-kr-border rounded-xl px-4 py-3 text-kr-text" placeholder="Full name">
    </div>
    <div>
      <label class="block text-sm font-semibold mb-1 text-kr-gray">Vehicle Registration</label>
      <input type="text" name="reg_number" required maxlength="8" autocapitalize="characters" spellcheck="false"
        class="w-full bg-kr-card border-2 border-kr-border rounded-xl px-4 py-3 text-center text-xl font-bold tracking-[0.15em] uppercase text-kr-yellow placeholder:text-gray-600"
        placeholder="AB12 CDE">
    </div>
    <div>
      <label class="block text-sm font-semibold mb-1 text-kr-gray">Address / Flat Number</label>
      <input type="text" name="address" required class="w-full bg-kr-card border-2 border-kr-border rounded-xl px-4 py-3 text-kr-text" placeholder="e.g. Flat 4, Kyle Rise">
    </div>
    <button type="submit" class="w-full bg-kr-teal text-white font-bold text-lg rounded-xl py-4 hover:bg-teal-600 transition-colors mt-2">Pay &pound;85.00</button>
    <p class="text-center text-xs text-kr-gray">Secure payment via Stripe</p>
  </form>
  {KR_FOOTER}
</main>
</body>
</html>"""


@app.post("/api/residents-checkout")
def residents_checkout(
    resident_name: str = Form(...),
    reg_number: str = Form(...),
    address: str = Form(...),
):
    reg = reg_number.upper().strip().replace(" ", "")
    if len(reg) < 2 or len(reg) > 8:
        raise HTTPException(400, "Invalid registration number")
    if len(reg) >= 5:
        reg_formatted = reg[:-3] + " " + reg[-3:]
    else:
        reg_formatted = reg

    now = datetime.now(timezone.utc).isoformat()

    try:
        session = stripe.checkout.Session.create(
            payment_method_types=["card"],
            line_items=[{
                "price_data": {
                    "currency": "gbp",
                    "unit_amount": RESIDENT_MONTHLY_PENCE,
                    "product_data": {
                        "name": "Residents Monthly Parking Pass",
                        "description": f"Vehicle: {reg_formatted} | {address.strip()}",
                    },
                },
                "quantity": 1,
            }],
            mode="payment",
            success_url=f"{BASE_URL}/residents/success?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{BASE_URL}/residents",
            metadata={
                "type": "resident_pass",
                "resident_name": resident_name.strip(),
                "reg_number": reg_formatted,
                "address": address.strip(),
            },
        )
    except Exception as e:
        error_msg = getattr(e, 'user_message', None) or str(e)
        raise HTTPException(502, f"Payment service error: {error_msg}")

    db = get_db()
    db.execute(
        """INSERT INTO resident_passes (resident_name, reg_number, address, amount_pence,
           stripe_session_id, status, created_at)
           VALUES (?, ?, ?, ?, ?, 'pending', ?)""",
        (resident_name.strip(), reg_formatted, address.strip(), RESIDENT_MONTHLY_PENCE, session.id, now),
    )
    db.commit()
    db.close()
    return RedirectResponse(session.url, status_code=303)


@app.get("/residents/success", response_class=HTMLResponse)
def residents_success(session_id: str = ""):
    if not session_id:
        return RedirectResponse("/")

    try:
        session = stripe.checkout.Session.retrieve(session_id)
    except Exception:
        return RedirectResponse("/")

    now = datetime.now(timezone.utc).isoformat()
    db = get_db()
    db.execute(
        """UPDATE resident_passes SET status='paid', paid_at=?, stripe_payment_intent=?
           WHERE stripe_session_id=?""",
        (now, session.payment_intent, session_id),
    )
    db.commit()

    row = db.execute("SELECT * FROM resident_passes WHERE stripe_session_id=?", (session_id,)).fetchone()
    db.close()

    if row:
        name = row["resident_name"]
        reg = row["reg_number"]
        addr = row["address"]
        amount = f"£{row['amount_pence']/100:.2f}"
    else:
        meta = session.metadata or {}
        name = meta.get("resident_name", "N/A")
        reg = meta.get("reg_number", "N/A")
        addr = meta.get("address", "N/A")
        amount = f"£{session.amount_total/100:.2f}" if session.amount_total else "N/A"

    time_str = datetime.now(timezone.utc).strftime("%d %b %Y at %H:%M")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
{KR_HEAD}
<title>Residents Pass Confirmed &mdash; Kyle Rise Car Park</title>
</head>
<body class="min-h-screen text-kr-text">
{KR_HEADER}
<main class="max-w-lg mx-auto px-4 py-8">
  <div class="text-center mb-6">
    <div class="w-20 h-20 mx-auto rounded-full bg-emerald-500/20 flex items-center justify-center mb-4">
      <svg class="w-10 h-10 text-emerald-400" fill="none" stroke="currentColor" stroke-width="3" viewBox="0 0 24 24">
        <path stroke-linecap="round" stroke-linejoin="round" d="M5 13l4 4L19 7"></path>
      </svg>
    </div>
    <h1 class="text-2xl font-bold text-emerald-400">Residents Pass Confirmed</h1>
    <p class="text-kr-gray text-sm mt-1">Your monthly parking pass is now active</p>
  </div>
  <div class="bg-kr-card border border-kr-border rounded-2xl overflow-hidden mb-6">
    <div class="bg-emerald-500/10 px-5 py-3 border-b border-kr-border">
      <div class="text-sm font-semibold text-emerald-400">Residents Parking Pass</div>
    </div>
    <div class="p-5 space-y-3">
      <div class="flex justify-between"><span class="text-kr-gray text-sm">Name</span><span class="font-semibold">{name}</span></div>
      <div class="flex justify-between"><span class="text-kr-gray text-sm">Vehicle</span><span class="font-bold text-kr-yellow tracking-wider">{reg}</span></div>
      <div class="flex justify-between"><span class="text-kr-gray text-sm">Address</span><span class="font-semibold text-right">{addr}</span></div>
      <div class="flex justify-between"><span class="text-kr-gray text-sm">Amount Paid</span><span class="font-bold text-xl text-kr-yellow">{amount}</span></div>
      <div class="border-t border-kr-border pt-3">
        <div class="flex justify-between"><span class="text-kr-gray text-sm">Purchased</span><span class="text-sm">{time_str}</span></div>
      </div>
    </div>
  </div>
  <div class="bg-blue-500/10 border border-blue-500/20 rounded-xl p-4 mb-6">
    <p class="text-sm text-blue-300"><strong>Keep this page</strong> as proof of your residents parking pass.</p>
  </div>
  {KR_FOOTER}
</main>
</body>
</html>"""


# ── Admin Back Office ──────────────────────────────────────────────

ADMIN_PASSWORD = "KRAdmin2026!"


def _check_admin_cookie(request: Request) -> bool:
    return request.cookies.get("kr_admin") == "authenticated"


@app.get("/admin/retailers", response_class=HTMLResponse)
def admin_login_or_dashboard(request: Request):
    if not _check_admin_cookie(request):
        return _admin_login_page()
    return _admin_dashboard(request)


@app.post("/admin/login", response_class=HTMLResponse)
def admin_login(password: str = Form(...)):
    if password != ADMIN_PASSWORD:
        return _admin_login_page(error="Invalid password")
    response = RedirectResponse("/admin/retailers", status_code=303)
    response.set_cookie("kr_admin", "authenticated", httponly=True, max_age=86400)
    return response


@app.get("/admin/logout")
def admin_logout():
    response = RedirectResponse("/admin/retailers", status_code=303)
    response.delete_cookie("kr_admin")
    return response


def _admin_login_page(error: str = "") -> str:
    error_html = f'<p class="text-red-400 text-sm mb-4 text-center">{error}</p>' if error else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
{KR_HEAD}
<title>Admin Login &mdash; Kyle Rise</title>
</head>
<body class="min-h-screen text-kr-text flex items-center justify-center">
<div class="w-full max-w-sm px-4">
  <div class="text-center mb-8">
    <div class="w-14 h-14 mx-auto rounded-lg bg-kr-yellow flex items-center justify-center mb-4">
      <span class="text-kr-bg font-extrabold text-xl">KR</span>
    </div>
    <h1 class="text-xl font-bold">Admin Login</h1>
    <p class="text-kr-gray text-sm">Retailer Management Portal</p>
  </div>
  {error_html}
  <form action="/admin/login" method="POST" class="space-y-4">
    <input type="password" name="password" required placeholder="Enter admin password"
      class="w-full bg-kr-card border-2 border-kr-border rounded-xl px-4 py-3 text-kr-text text-center">
    <button type="submit" class="w-full bg-kr-teal text-white font-bold rounded-xl py-3 hover:bg-teal-600 transition-colors">Sign In</button>
  </form>
</div>
</body>
</html>"""


def _admin_dashboard(request: Request) -> str:
    db = get_db()
    retailers = db.execute("SELECT * FROM retailers ORDER BY name").fetchall()
    staff_passes = db.execute(
        "SELECT sp.*, r.name as retailer_name FROM staff_passes sp LEFT JOIN retailers r ON sp.retailer_id=r.id ORDER BY sp.created_at DESC LIMIT 100"
    ).fetchall()
    resident_passes = db.execute("SELECT * FROM resident_passes ORDER BY created_at DESC LIMIT 100").fetchall()
    interests = db.execute("SELECT * FROM register_interest ORDER BY created_at DESC LIMIT 100").fetchall()
    db.close()

    retailer_rows = ""
    for r in retailers:
        r = dict(r)
        qr_url = f"{BASE_URL}/staff?retailer={r['id']}"
        retailer_rows += f"""<tr class="border-b border-kr-border hover:bg-kr-card/50">
          <td class="px-4 py-3 font-semibold">{r['name']}</td>
          <td class="px-4 py-3 text-sm text-kr-gray">{r['contact'] or '-'}</td>
          <td class="px-4 py-3 text-sm text-kr-gray">{r['discount_code'] or '-'}</td>
          <td class="px-4 py-3 text-xs font-mono text-kr-gray">{r['id'][:8]}...</td>
          <td class="px-4 py-3">
            <div class="flex gap-2">
              <a href="https://api.qrserver.com/v1/create-qr-code/?size=300x300&data={qr_url}" target="_blank"
                class="text-xs bg-kr-teal/20 text-kr-teal px-2 py-1 rounded hover:bg-kr-teal/30">QR Code</a>
              <button onclick="editRetailer('{r['id']}','{r['name']}','{r['contact'] or ''}','{r['discount_code'] or ''}')"
                class="text-xs bg-kr-yellow/20 text-kr-yellow px-2 py-1 rounded hover:bg-kr-yellow/30">Edit</button>
              <form action="/admin/retailers/delete" method="POST" class="inline" onsubmit="return confirm('Delete {r['name']}?')">
                <input type="hidden" name="retailer_id" value="{r['id']}">
                <button type="submit" class="text-xs bg-red-500/20 text-red-400 px-2 py-1 rounded hover:bg-red-500/30">Delete</button>
              </form>
            </div>
          </td>
        </tr>"""

    if not retailer_rows:
        retailer_rows = '<tr><td colspan="5" class="px-4 py-6 text-center text-kr-gray">No retailers yet. Add one above.</td></tr>'

    staff_rows = ""
    for sp in staff_passes:
        sp = dict(sp)
        status_badge = '<span class="text-emerald-400">Paid</span>' if sp['status'] == 'paid' else f'<span class="text-amber-400">{sp["status"]}</span>'
        rate = STAFF_RATES.get(sp['pass_type'], {})
        staff_rows += f"""<tr class="border-b border-kr-border">
          <td class="px-4 py-2 text-sm">{sp.get('retailer_name', sp['retailer_id'][:8])}</td>
          <td class="px-4 py-2 text-sm font-semibold">{sp['staff_name']}</td>
          <td class="px-4 py-2 text-sm font-mono text-kr-yellow">{sp['reg_number']}</td>
          <td class="px-4 py-2 text-sm">{rate.get('label', sp['pass_type'])}</td>
          <td class="px-4 py-2 text-sm">{status_badge}</td>
          <td class="px-4 py-2 text-xs text-kr-gray">{sp['created_at'][:10]}</td>
        </tr>"""

    if not staff_rows:
        staff_rows = '<tr><td colspan="6" class="px-4 py-6 text-center text-kr-gray">No staff passes yet.</td></tr>'

    resident_rows = ""
    for rp in resident_passes:
        rp = dict(rp)
        status_badge = '<span class="text-emerald-400">Paid</span>' if rp['status'] == 'paid' else f'<span class="text-amber-400">{rp["status"]}</span>'
        resident_rows += f"""<tr class="border-b border-kr-border">
          <td class="px-4 py-2 text-sm font-semibold">{rp['resident_name']}</td>
          <td class="px-4 py-2 text-sm font-mono text-kr-yellow">{rp['reg_number']}</td>
          <td class="px-4 py-2 text-sm">{rp['address']}</td>
          <td class="px-4 py-2 text-sm">{status_badge}</td>
          <td class="px-4 py-2 text-xs text-kr-gray">{rp['created_at'][:10]}</td>
        </tr>"""

    if not resident_rows:
        resident_rows = '<tr><td colspan="5" class="px-4 py-6 text-center text-kr-gray">No resident passes yet.</td></tr>'

    interest_rows = ""
    for i in interests:
        i = dict(i)
        interest_rows += f"""<tr class="border-b border-kr-border">
          <td class="px-4 py-2 text-sm font-semibold">{i['company_name']}</td>
          <td class="px-4 py-2 text-sm">{i['contact_name']}</td>
          <td class="px-4 py-2 text-sm text-kr-teal">{i['email']}</td>
          <td class="px-4 py-2 text-sm">{i['phone']}</td>
          <td class="px-4 py-2 text-sm">{i['location']}</td>
          <td class="px-4 py-2 text-sm">{i['num_spaces'] or '-'}</td>
          <td class="px-4 py-2 text-xs text-kr-gray">{i['created_at'][:10]}</td>
        </tr>"""

    if not interest_rows:
        interest_rows = '<tr><td colspan="7" class="px-4 py-6 text-center text-kr-gray">No submissions yet.</td></tr>'

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
{KR_HEAD}
<title>Admin &mdash; Kyle Rise Retailer Management</title>
<style>
  .tab-btn {{ cursor:pointer; padding: 0.5rem 1rem; border-radius: 0.5rem; font-size: 0.875rem; font-weight: 600; transition: all 0.15s; }}
  .tab-btn.active {{ background: #14B8A6; color: white; }}
  .tab-btn:not(.active) {{ background: #111827; color: #9CA3AF; }}
  .tab-btn:not(.active):hover {{ background: #1F2937; }}
  .tab-panel {{ display: none; }}
  .tab-panel.active {{ display: block; }}
</style>
</head>
<body class="min-h-screen text-kr-text">
{KR_ADMIN_HEADER}
<main class="max-w-6xl mx-auto px-4 py-6 pb-16">

  <div class="flex justify-between items-center mb-6">
    <h1 class="text-xl font-bold">Retailer Management</h1>
    <a href="/admin/logout" class="text-xs text-kr-gray hover:text-red-400 transition-colors">Logout</a>
  </div>

  <div class="flex flex-wrap gap-2 mb-6">
    <button class="tab-btn active" onclick="switchTab('retailers')">Retailers</button>
    <button class="tab-btn" onclick="switchTab('staff')">Staff Passes</button>
    <button class="tab-btn" onclick="switchTab('residents')">Resident Passes</button>
    <button class="tab-btn" onclick="switchTab('interest')">Register Interest</button>
  </div>

  <div id="tab-retailers" class="tab-panel active">
    <div class="bg-kr-card border border-kr-border rounded-xl p-4 mb-6">
      <h2 class="font-semibold text-sm mb-3 text-kr-gray" id="retailerFormTitle">Add New Retailer</h2>
      <form action="/admin/retailers/add" method="POST" id="retailerForm" class="flex flex-wrap gap-3 items-end">
        <input type="hidden" name="retailer_id" id="editRetailerId" value="">
        <div class="flex-1 min-w-[150px]">
          <label class="block text-xs text-kr-gray mb-1">Name</label>
          <input type="text" name="name" id="retailerName" required class="w-full bg-kr-bg border border-kr-border rounded-lg px-3 py-2 text-sm text-kr-text">
        </div>
        <div class="flex-1 min-w-[150px]">
          <label class="block text-xs text-kr-gray mb-1">Contact</label>
          <input type="text" name="contact" id="retailerContact" class="w-full bg-kr-bg border border-kr-border rounded-lg px-3 py-2 text-sm text-kr-text">
        </div>
        <div class="flex-1 min-w-[120px]">
          <label class="block text-xs text-kr-gray mb-1">Discount Code</label>
          <input type="text" name="discount_code" id="retailerDiscount" class="w-full bg-kr-bg border border-kr-border rounded-lg px-3 py-2 text-sm text-kr-text">
        </div>
        <button type="submit" id="retailerSubmitBtn" class="bg-kr-teal text-white font-semibold text-sm rounded-lg px-4 py-2 hover:bg-teal-600">Add Retailer</button>
        <button type="button" id="cancelEditBtn" class="hidden bg-kr-border text-kr-gray font-semibold text-sm rounded-lg px-4 py-2 hover:bg-gray-600" onclick="cancelEdit()">Cancel</button>
      </form>
    </div>
    <div class="overflow-x-auto bg-kr-card border border-kr-border rounded-xl">
      <table class="w-full text-left">
        <thead><tr class="border-b border-kr-border text-xs text-kr-gray uppercase">
          <th class="px-4 py-3">Name</th><th class="px-4 py-3">Contact</th><th class="px-4 py-3">Discount</th><th class="px-4 py-3">ID</th><th class="px-4 py-3">Actions</th>
        </tr></thead>
        <tbody>{retailer_rows}</tbody>
      </table>
    </div>
  </div>

  <div id="tab-staff" class="tab-panel">
    <div class="overflow-x-auto bg-kr-card border border-kr-border rounded-xl">
      <table class="w-full text-left">
        <thead><tr class="border-b border-kr-border text-xs text-kr-gray uppercase">
          <th class="px-4 py-3">Retailer</th><th class="px-4 py-3">Name</th><th class="px-4 py-3">Vehicle</th><th class="px-4 py-3">Pass</th><th class="px-4 py-3">Status</th><th class="px-4 py-3">Date</th>
        </tr></thead>
        <tbody>{staff_rows}</tbody>
      </table>
    </div>
  </div>

  <div id="tab-residents" class="tab-panel">
    <div class="overflow-x-auto bg-kr-card border border-kr-border rounded-xl">
      <table class="w-full text-left">
        <thead><tr class="border-b border-kr-border text-xs text-kr-gray uppercase">
          <th class="px-4 py-3">Name</th><th class="px-4 py-3">Vehicle</th><th class="px-4 py-3">Address</th><th class="px-4 py-3">Status</th><th class="px-4 py-3">Date</th>
        </tr></thead>
        <tbody>{resident_rows}</tbody>
      </table>
    </div>
  </div>

  <div id="tab-interest" class="tab-panel">
    <div class="overflow-x-auto bg-kr-card border border-kr-border rounded-xl">
      <table class="w-full text-left">
        <thead><tr class="border-b border-kr-border text-xs text-kr-gray uppercase">
          <th class="px-4 py-3">Company</th><th class="px-4 py-3">Contact</th><th class="px-4 py-3">Email</th><th class="px-4 py-3">Phone</th><th class="px-4 py-3">Location</th><th class="px-4 py-3">Spaces</th><th class="px-4 py-3">Date</th>
        </tr></thead>
        <tbody>{interest_rows}</tbody>
      </table>
    </div>
  </div>

</main>

<script>
function switchTab(name) {{
  document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
  document.getElementById('tab-' + name).classList.add('active');
  event.target.classList.add('active');
}}

function editRetailer(id, name, contact, discount) {{
  document.getElementById('editRetailerId').value = id;
  document.getElementById('retailerName').value = name;
  document.getElementById('retailerContact').value = contact;
  document.getElementById('retailerDiscount').value = discount;
  document.getElementById('retailerFormTitle').textContent = 'Edit Retailer';
  document.getElementById('retailerSubmitBtn').textContent = 'Update Retailer';
  document.getElementById('retailerForm').action = '/admin/retailers/edit';
  document.getElementById('cancelEditBtn').classList.remove('hidden');
}}

function cancelEdit() {{
  document.getElementById('editRetailerId').value = '';
  document.getElementById('retailerName').value = '';
  document.getElementById('retailerContact').value = '';
  document.getElementById('retailerDiscount').value = '';
  document.getElementById('retailerFormTitle').textContent = 'Add New Retailer';
  document.getElementById('retailerSubmitBtn').textContent = 'Add Retailer';
  document.getElementById('retailerForm').action = '/admin/retailers/add';
  document.getElementById('cancelEditBtn').classList.add('hidden');
}}
</script>
</body>
</html>"""


@app.post("/admin/retailers/add")
def admin_add_retailer(
    request: Request,
    name: str = Form(...),
    contact: str = Form(""),
    discount_code: str = Form(""),
):
    if not _check_admin_cookie(request):
        return RedirectResponse("/admin/retailers", status_code=303)

    retailer_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    db = get_db()
    db.execute(
        "INSERT INTO retailers (id, name, contact, discount_code, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        (retailer_id, name.strip(), contact.strip(), discount_code.strip(), now, now),
    )
    db.commit()
    db.close()
    return RedirectResponse("/admin/retailers", status_code=303)


@app.post("/admin/retailers/edit")
def admin_edit_retailer(
    request: Request,
    retailer_id: str = Form(...),
    name: str = Form(...),
    contact: str = Form(""),
    discount_code: str = Form(""),
):
    if not _check_admin_cookie(request):
        return RedirectResponse("/admin/retailers", status_code=303)

    now = datetime.now(timezone.utc).isoformat()
    db = get_db()
    db.execute(
        "UPDATE retailers SET name=?, contact=?, discount_code=?, updated_at=? WHERE id=?",
        (name.strip(), contact.strip(), discount_code.strip(), now, retailer_id),
    )
    db.commit()
    db.close()
    return RedirectResponse("/admin/retailers", status_code=303)


@app.post("/admin/retailers/delete")
def admin_delete_retailer(
    request: Request,
    retailer_id: str = Form(...),
):
    if not _check_admin_cookie(request):
        return RedirectResponse("/admin/retailers", status_code=303)

    db = get_db()
    db.execute("DELETE FROM retailers WHERE id=?", (retailer_id,))
    db.commit()
    db.close()
    return RedirectResponse("/admin/retailers", status_code=303)


# ── Terms & Conditions ─────────────────────────────────────────────

@app.get("/terms", response_class=HTMLResponse)
def terms_page():
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
{KR_HEAD}
<title>Terms &amp; Conditions &mdash; Kyle Rise Car Park</title>
<style>
  .terms h2 {{ font-size: 1.25rem; font-weight: 700; color: #FACC15; margin-top: 2rem; margin-bottom: 0.75rem; }}
  .terms h3 {{ font-size: 1.05rem; font-weight: 600; color: #14B8A6; margin-top: 1.5rem; margin-bottom: 0.5rem; }}
  .terms p, .terms li {{ color: #9CA3AF; font-size: 0.9rem; line-height: 1.7; }}
  .terms ul {{ list-style-type: disc; padding-left: 1.5rem; }}
  .terms li {{ margin-bottom: 0.35rem; }}
  .terms .highlight {{ background: rgba(20,184,166,0.08); border: 1px solid rgba(20,184,166,0.2); border-radius: 0.75rem; padding: 1rem 1.25rem; margin: 1rem 0; }}
  .terms .warning {{ background: rgba(239,68,68,0.08); border: 1px solid rgba(239,68,68,0.2); border-radius: 0.75rem; padding: 1rem 1.25rem; margin: 1rem 0; }}
</style>
</head>
<body class="min-h-screen text-kr-text">
{KR_HEADER}
<main class="max-w-2xl mx-auto px-4 py-8 pb-16 terms">

  <div class="text-center mb-8">
    <h1 class="text-2xl font-bold mb-1">Terms &amp; Conditions</h1>
    <p class="text-kr-gray text-sm">Parking Passes &amp; Season Tickets</p>
    <p class="text-xs text-kr-gray mt-1">Last updated: March 2026</p>
  </div>

  <h2>1. Definitions</h2>
  <p>In these terms:</p>
  <ul>
    <li><strong class="text-kr-text">"We", "Us", "Our"</strong> refers to The Kyle Rise Ltd, trading as Kyle Rise Car Park.</li>
    <li><strong class="text-kr-text">"Pass"</strong> refers to any weekly pass, monthly pass, residents pass or season ticket purchased through this portal.</li>
    <li><strong class="text-kr-text">"Pass Holder"</strong> refers to the individual or vehicle registered to a pass.</li>
    <li><strong class="text-kr-text">"Car Park"</strong> refers to Kyle Rise Car Park, Carrick Street, Ayr, KA7 1RZ.</li>
  </ul>

  <h2>2. Pass Terms</h2>
  <h3>2.1 Weekly Passes</h3>
  <p>Weekly passes entitle the registered vehicle to park on the specified number of days per week (3, 5, or 7 days) for one week from the date of purchase. Weekly passes are valid from the date of purchase and expire at midnight 7 days later.</p>

  <h3>2.2 Monthly Passes</h3>
  <p>Monthly passes entitle the registered vehicle to park for the specified number of days within a calendar month, or unlimited days for the Calendar Month option. Monthly passes are valid from the date of purchase and expire at midnight on the last day of the calendar month.</p>

  <h3>2.3 Residents Passes</h3>
  <p>Residents passes provide unlimited 24/7 parking access for one calendar month from the date of purchase. Residents passes are available only to those who reside in the immediate vicinity of Kyle Rise Car Park.</p>

  <h3>2.4 General Pass Conditions</h3>
  <ul>
    <li>Passes are valid for <strong class="text-kr-text">one vehicle only</strong>, as identified by the registration number provided at purchase.</li>
    <li>Passes are <strong class="text-kr-text">non-transferable</strong> and may not be shared, resold, or assigned to another person or vehicle.</li>
    <li>The vehicle registration must be entered accurately. We are not responsible for enforcement action taken due to incorrectly entered registrations.</li>
    <li>A pass does not guarantee the availability of a parking space. The car park operates on a first-come, first-served basis.</li>
    <li>Pass holders must comply with all signage, speed limits, and directions within the car park at all times.</li>
    <li>Vehicles must be parked wholly within a marked bay.</li>
    <li>The car park speed limit is <strong class="text-kr-text">5 mph</strong>.</li>
  </ul>

  <h2>3. ANPR &amp; Enforcement</h2>
  <p>Kyle Rise Car Park uses Automatic Number Plate Recognition (ANPR) technology to monitor vehicle entry and exit. Pass holders are identified by their registered vehicle number plate — there is no physical permit to display.</p>
  <div class="highlight">
    <p><strong class="text-kr-text">Important:</strong> If you change your vehicle, you must purchase a new pass with the correct registration number. Your old pass cannot be transferred to a new vehicle.</p>
  </div>

  <h2 id="refunds">4. Refund Policy</h2>
  <h3>4.1 Cooling-Off Period</h3>
  <p>You may request a full refund within <strong class="text-kr-text">14 days</strong> of purchase, provided the pass has not been used (i.e. the registered vehicle has not entered the car park during the pass period). To request a refund, contact us on <strong class="text-kr-text">0345 548 1716</strong> or email <strong class="text-kr-text">info@kylerise.info</strong>.</p>

  <h3>4.2 Used Passes</h3>
  <p>Once a pass has been used (the registered vehicle has entered the car park), no refund will be issued. Partial refunds are not available for unused days within a pass period.</p>

  <h3>4.3 Cancelled Passes</h3>
  <p>If your pass is cancelled due to a breach of these terms (see Section 5), no refund will be issued.</p>

  <h3>4.4 Processing</h3>
  <p>Approved refunds will be returned to the original payment method within 5–10 business days.</p>

  <h2 id="cancellation">5. Cancellation &amp; Revocation</h2>
  <div class="warning">
    <p><strong class="text-red-400">⚠️ We reserve the right to cancel any pass immediately and without refund if the pass holder engages in any of the following:</strong></p>
  </div>

  <h3>5.1 Antisocial Behaviour</h3>
  <ul>
    <li>Aggressive, threatening, or abusive behaviour towards staff, other users, or members of the public</li>
    <li>Excessive noise, including loud music from vehicles, particularly between 22:00 and 07:00</li>
    <li>Loitering, congregating in groups in a manner that causes intimidation or obstruction</li>
    <li>Reckless or dangerous driving, including speeding, drifting, or racing within the car park</li>
    <li>Consumption of alcohol or illegal substances on the premises</li>
    <li>Any criminal activity</li>
  </ul>

  <h3>5.2 Littering &amp; Property Damage</h3>
  <ul>
    <li>Dropping, leaving, or dumping litter, rubbish, or waste anywhere within the car park</li>
    <li>Fly-tipping or disposing of household or commercial waste</li>
    <li>Damage to car park infrastructure, signage, barriers, lighting, CCTV cameras, or payment equipment</li>
    <li>Graffiti or vandalism of any kind</li>
    <li>Spillage of oil, fuel, or other substances without reporting to management</li>
  </ul>

  <h3>5.3 Misuse of Passes</h3>
  <ul>
    <li>Sharing, lending, or selling a pass to another person</li>
    <li>Using a pass with a vehicle other than the one registered</li>
    <li>Attempting to circumvent ANPR, barriers, or payment systems</li>
    <li>Providing false information during purchase</li>
  </ul>

  <h3>5.4 Enforcement Process</h3>
  <p>Where a breach is identified:</p>
  <ul>
    <li><strong class="text-kr-text">First offence:</strong> A written warning may be issued (at our discretion).</li>
    <li><strong class="text-kr-text">Serious or repeated offence:</strong> The pass will be cancelled immediately with no refund.</li>
    <li><strong class="text-kr-text">Criminal matters:</strong> Will be reported to Police Scotland. CCTV evidence will be provided.</li>
  </ul>
  <p class="mt-2">The car park is monitored by <strong class="text-kr-text">24/7 CCTV</strong> and subject to regular patrols by both our management team and Police Scotland.</p>

  <h2>6. Liability</h2>
  <ul>
    <li>Vehicles are parked at the owner's risk. We accept no liability for loss of or damage to vehicles, their contents, or personal property.</li>
    <li>We are not liable for any consequential loss arising from the car park being full, closed, or access being restricted.</li>
    <li>We accept no liability for damage caused by other car park users or third parties.</li>
  </ul>

  <h2>7. Data &amp; Privacy</h2>
  <p>We collect and process personal data (name, vehicle registration, address for residents) for the purposes of administering parking passes and enforcing car park terms. ANPR data is processed for legitimate business purposes. Data is retained in accordance with our privacy policy and applicable data protection legislation.</p>

  <h2>8. Changes to Terms</h2>
  <p>We reserve the right to amend these terms at any time. The latest version will always be available on this page. Continued use of a pass after changes are published constitutes acceptance of the updated terms.</p>

  <h2>9. Contact</h2>
  <div class="highlight">
    <p><strong class="text-kr-text">Kyle Rise Car Park</strong><br>
    The Kyle Rise Ltd<br>
    Carrick Street, Ayr, KA7 1RZ<br><br>
    📞 <a href="tel:03455481716" class="text-kr-teal">0345 548 1716</a><br>
    ✉️ <a href="mailto:info@kylerise.info" class="text-kr-teal">info@kylerise.info</a></p>
  </div>

  <div class="mt-8 pt-6 border-t border-kr-border text-center">
    <a href="/" class="text-kr-teal hover:underline text-sm">← Back to Parking</a>
  </div>

  {KR_FOOTER}
</main>
</body>
</html>"""


# ── Error Handlers ─────────────────────────────────────────────────

from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.exceptions import RequestValidationError

def _error_page(code: int, title: str, message: str) -> HTMLResponse:
    icons = {
        404: '<path stroke-linecap="round" stroke-linejoin="round" d="M21 21l-6-6m2-5a7 7 0 11-14 0 7 7 0 0114 0z"></path>',
        405: '<path stroke-linecap="round" stroke-linejoin="round" d="M18.364 18.364A9 9 0 005.636 5.636m12.728 12.728A9 9 0 015.636 5.636m12.728 12.728L5.636 5.636"></path>',
        422: '<path stroke-linecap="round" stroke-linejoin="round" d="M12 9v2m0 4h.01m-6.938 4h13.856c1.54 0 2.502-1.667 1.732-3L13.732 4c-.77-1.333-2.694-1.333-3.464 0L3.34 16c-.77 1.333.192 3 1.732 3z"></path>',
        500: '<path stroke-linecap="round" stroke-linejoin="round" d="M12 8v4m0 4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z"></path>',
    }
    icon = icons.get(code, icons[500])
    return HTMLResponse(
        status_code=code,
        content=f"""<!DOCTYPE html>
<html lang="en">
<head>
{KR_HEAD}
<title>{code} — Kyle Rise Car Park</title>
</head>
<body class="min-h-screen text-kr-text flex items-center justify-center">
<main class="max-w-md mx-auto px-4 text-center">
  <div class="w-24 h-24 mx-auto rounded-full bg-kr-card border border-kr-border flex items-center justify-center mb-6">
    <svg class="w-12 h-12 text-kr-yellow" fill="none" stroke="currentColor" stroke-width="1.5" viewBox="0 0 24 24">{icon}</svg>
  </div>
  <div class="text-6xl font-extrabold text-kr-yellow mb-2">{code}</div>
  <h1 class="text-xl font-bold mb-2">{title}</h1>
  <p class="text-kr-gray text-sm mb-8">{message}</p>
  <div class="flex flex-col sm:flex-row gap-3 justify-center">
    <a href="/" class="px-6 py-3 bg-kr-teal text-white font-semibold rounded-xl hover:bg-teal-600 transition-colors">Pay for Parking</a>
    <a href="/residents" class="px-6 py-3 bg-kr-card border border-kr-border text-kr-text font-semibold rounded-xl hover:bg-kr-border transition-colors">Residents Pass</a>
    <a href="/register-interest" class="px-6 py-3 bg-kr-card border border-kr-border text-kr-text font-semibold rounded-xl hover:bg-kr-border transition-colors">Business Enquiry</a>
  </div>
  <p class="text-xs text-gray-600 mt-8">Kyle Rise Car Park &bull; <a href="tel:03455481716" class="text-kr-teal">0345 548 1716</a></p>
</main>
</body>
</html>""")


@app.exception_handler(StarletteHTTPException)
async def custom_http_exception(request: Request, exc: StarletteHTTPException):
    messages = {
        404: ("Page Not Found", "The page you're looking for doesn't exist. You might have followed an old link or typed the address incorrectly."),
        405: ("Method Not Allowed", "This action isn't supported. Please use the navigation links below."),
        500: ("Server Error", "Something went wrong on our end. Please try again in a moment."),
    }
    title, msg = messages.get(exc.status_code, (str(exc.detail), "An unexpected error occurred."))
    return _error_page(exc.status_code, title, msg)


@app.exception_handler(RequestValidationError)
async def validation_exception(request: Request, exc: RequestValidationError):
    return _error_page(422, "Invalid Request", "The information submitted was incomplete or invalid. Please go back and try again.")


# ── Run ────────────────────────────────────────────────────────────
if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=3100)

