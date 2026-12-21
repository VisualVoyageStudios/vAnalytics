import os
import re
import uuid
import httpx
import json
import hashlib
import hmac
import secrets
import time
import calendar
import traceback
import asyncio
import threading

from uuid import uuid4
from datetime import datetime, timedelta, date, timezone
from typing import List, Optional

from dotenv import load_dotenv
load_dotenv()

from fastapi import FastAPI, Depends, HTTPException, Query, Request, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse, JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field, field_validator

from database import engine, get_db, SessionLocal
from models.user import Base, User
from models.account import Account
from models.journal import Journal
from models.trade import Trade
from models.goal import Goal
from models.currency_snapshot import CurrencySnapshot
from models.challenge import UserChallenge
from models.journal_template import JournalTemplate
from models.cache_store import CacheStore
from models.watchlist import WatchlistItem
from models.cot import COTPosition
from models.processed_webhook import ProcessedWebhook

from schemas.user import UserRegister, UserLogin, ChangePassword
from schemas.trade import TradeCreate
from schemas.account import AccountCreate
from schemas.journal import JournalCreate
from schemas.goal import GoalCreate

from dependencies import get_current_user
from security import hash_password, verify_password, burn_password_check
from auth_token import create_access_token, create_state_token, decode_state_token

from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

from utils.cot_scheduler import start_cot_scheduler, refresh_cot_data
from utils.cftc_backfill import backfill_cot_history
from utils.fred_actuals import fetch_usd_actuals, match_event_to_metric
from apscheduler.triggers.cron import CronTrigger

from utils.deriv_sync import fetch_deriv_trades
from utils.mt4_parser import parse_mt4_report
from utils.ctrader_oauth import build_ctrader_auth_url, exchange_ctrader_code, CTRADER_CLIENT_ID
from utils.google_oauth import build_google_auth_url, exchange_google_code, GOOGLE_CLIENT_ID
from utils.crypto import encrypt_secret, decrypt_secret
from utils.paystack import (
    initialize_lifetime_payment, initialize_subscription,
    disable_subscription, refund_transaction,
    verify_paystack_signature, monthly_plan_code,
    LIFETIME_PRICE_ZAR, MONTHLY_PRICE_ZAR
)

FRONTEND_URL = os.getenv("FRONTEND_URL", "https://visualvoyagestudios.github.io/vAnalytics").rstrip("/")

# Comma-separated list of emails allowed to use admin-only endpoints
ADMIN_EMAILS = {e.strip().lower() for e in os.getenv("ADMIN_EMAILS", "").split(",") if e.strip()}


#persistent helper
def load_persistent_cache(key: str):
    db = SessionLocal()
    try:
        row = db.query(CacheStore).filter(CacheStore.key == key).first()
        if row:
            return json.loads(row.value), row.updated_at.timestamp()
        return None, 0
    except Exception as e:
        print(f"load_persistent_cache failed for {key}: {e}")
        return None, 0
    finally:
        db.close()

def save_persistent_cache(key: str, data):
    db = SessionLocal()
    try:
        row = db.query(CacheStore).filter(CacheStore.key == key).first()
        payload = json.dumps(data)
        if row:
            row.value = payload
            row.updated_at = datetime.utcnow()
        else:
            db.add(CacheStore(key=key, value=payload, updated_at=datetime.utcnow()))
        db.commit()
    except Exception as e:
        print(f"save_persistent_cache failed for {key}: {e}")
        db.rollback()
    finally:
        db.close()


Base.metadata.create_all(bind=engine)

# ── Auto-migration (only matters for databases created before a column existed;
#    on a fresh database create_all above already built everything, so these
#    statements simply fail harmlessly and are skipped) ──────────────────────
MIGRATIONS = [
    "ALTER TABLE users ADD COLUMN is_premium BOOLEAN DEFAULT FALSE",
    "ALTER TABLE users ADD COLUMN subscription_type VARCHAR DEFAULT 'free'",
    "ALTER TABLE users ADD COLUMN total_paid FLOAT DEFAULT 0",
    "ALTER TABLE users ADD COLUMN ls_subscription_id VARCHAR",
    "ALTER TABLE users ADD COLUMN ls_customer_id VARCHAR",
    "ALTER TABLE users ADD COLUMN payment_provider VARCHAR",
    "ALTER TABLE users ADD COLUMN external_subscription_id VARCHAR",
    "ALTER TABLE users ADD COLUMN external_customer_id VARCHAR",
    "ALTER TABLE users ADD COLUMN external_subscription_token VARCHAR",
    "ALTER TABLE users ADD COLUMN email_verified BOOLEAN DEFAULT FALSE",
    "ALTER TABLE users ADD COLUMN has_usable_password BOOLEAN DEFAULT TRUE",
    "ALTER TABLE users ADD COLUMN token_version INTEGER DEFAULT 0",
    "ALTER TABLE trades ADD COLUMN stop_loss FLOAT",
    "ALTER TABLE trades ADD COLUMN take_profit FLOAT",
    "ALTER TABLE journals ADD COLUMN created_at TIMESTAMP DEFAULT NOW()",
    "ALTER TABLE accounts ADD COLUMN platform VARCHAR DEFAULT 'mt5'",
    "ALTER TABLE accounts ADD COLUMN api_token VARCHAR",
    "UPDATE trades SET order_type = 'BUY' WHERE order_type = '0'",
    "UPDATE trades SET order_type = 'SELL' WHERE order_type = '1'",
    # tickets are unique per account, not globally (the old constraint let users collide)
    "ALTER TABLE trades DROP CONSTRAINT IF EXISTS trades_ticket_key",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_trades_account_ticket ON trades (account_id, ticket)",
]

with engine.connect() as conn:
    for stmt in MIGRATIONS:
        try:
            conn.execute(text(stmt))
            conn.commit()
        except Exception:
            conn.rollback()


# Interactive docs / OpenAPI schema are off in production; set ENABLE_DOCS=1 locally to use them
_docs_on = os.getenv("ENABLE_DOCS") == "1"
app = FastAPI(
    docs_url="/docs" if _docs_on else None,
    redoc_url=None,
    openapi_url="/openapi.json" if _docs_on else None,
)

# ── Client IP for rate limiting ──────────────────────────────────────
# Behind Render's proxy the socket peer is the proxy, so every user would share one
# rate-limit bucket. X-Forwarded-For lists the chain; each trusted proxy appends the
# address it saw. TRUSTED_PROXY_HOPS = how many proxies in front of us are ours, so we
# read the entry they added and ignore anything a client put at the front of the list
# (which is spoofable). 0 = trust nothing and use the socket peer.
TRUSTED_PROXY_HOPS = max(0, int(os.getenv("TRUSTED_PROXY_HOPS", "1") or 0))
_client_ip_logged = False

def _client_ip(request: Request) -> str:
    global _client_ip_logged
    peer  = request.client.host if request.client else "unknown"
    xff   = request.headers.get("x-forwarded-for", "")
    parts = [p.strip() for p in xff.split(",") if p.strip()]
    picked = parts[-TRUSTED_PROXY_HOPS] if TRUSTED_PROXY_HOPS and len(parts) >= TRUSTED_PROXY_HOPS else peer
    if not _client_ip_logged:      # one line in the logs so you can confirm the hop count is right
        _client_ip_logged = True
        print(f"client-ip check: peer={peer} x-forwarded-for={xff!r} hops={TRUSTED_PROXY_HOPS} -> {picked}", flush=True)
    return picked

limiter = Limiter(key_func=_client_ip)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    """Return validation problems as a single readable string in `detail`
    (the frontend shows `result.detail` directly in toasts)."""
    errors = exc.errors()
    msg = "Invalid input"
    if errors:
        msg = str(errors[0].get("msg", msg))
        if msg.startswith("Value error, "):
            msg = msg[len("Value error, "):]
    return JSONResponse(status_code=422, content={"detail": msg})

CORS_ORIGINS = [
    "https://vanalytics.visualvoyagerbsn.workers.dev",
    "https://voyageranalytics.netlify.app",
    "https://visualvoyagestudios.github.io",
]
# Local development origins are only allowed when you ask for them (DEV_CORS=1 in your .env)
if os.getenv("DEV_CORS") == "1":
    CORS_ORIGINS += ["http://127.0.0.1:5500", "http://localhost:5500"]
CORS_ORIGINS += [o.strip().rstrip("/") for o in os.getenv("CORS_EXTRA_ORIGINS", "").split(",") if o.strip()]

# The site authenticates with a Bearer header, never cookies, so credentialed CORS is off.
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"]
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    h = response.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("X-Frame-Options", "DENY")
    h.setdefault("Referrer-Policy", "no-referrer")
    h.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if not request.url.path.startswith(("/docs", "/openapi.json")):
        h.setdefault("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
    if request.headers.get("authorization"):
        h["Cache-Control"] = "no-store"          # never let a proxy / browser keep a user's data
    return response

## premium dependency gate
TIER_RANK = {"free": 0, "monthly": 1, "lifetime": 2}


def effective_tier(subscription_type: Optional[str], is_premium: bool) -> str:
    """Lifetime never lapses. Monthly only counts while is_premium is True
    (the Paystack webhook clears it when a subscription ends)."""
    st = subscription_type or "free"
    if st == "lifetime":
        return "lifetime"
    if st == "monthly" and is_premium:
        return "monthly"
    return "free"


def require_tier(min_tier: str):
    def dependency(current_user=Depends(get_current_user)):
        tier = effective_tier(current_user["subscription_type"], current_user["is_premium"])
        if TIER_RANK.get(tier, 0) < TIER_RANK.get(min_tier, 0):
            raise HTTPException(
                status_code=403,
                detail=f"This feature requires a {min_tier} subscription or higher."
            )
        return current_user
    return dependency


def require_admin(current_user=Depends(get_current_user)):
    if current_user["email"].lower() not in ADMIN_EMAILS:
        raise HTTPException(status_code=403, detail="Admin only")
    return current_user


# ── COT: scheduler + one-time seed on boot ───────────────────────────
cot_scheduler = start_cot_scheduler()

def _run_currency_strength_snapshot():
    db = SessionLocal()
    try:
        result = asyncio.run(_compute_currency_strength(db))
        if result:
            currency_strength_last_good["data"] = result
            save_persistent_cache("currency_strength", result)
            print("Currency strength: background snapshot refreshed", flush=True)
        else:
            print("Currency strength: snapshot stored, not enough history yet for a score", flush=True)
    except Exception as e:
        print(f"Currency strength background job failed: {e}", flush=True)
    finally:
        db.close()

cot_scheduler.add_job(
    _run_currency_strength_snapshot,
    trigger=CronTrigger(hour="*/4"),  # every 4 hours — builds real 24h-apart comparisons over time
    id="currency_strength_snapshot",
    replace_existing=True
)


def _store_cot_rows(rows) -> int:
    """Insert COT rows we don't already have. Returns how many were added."""
    db = SessionLocal()
    try:
        inserted = 0
        for row in rows:
            exists = (
                db.query(COTPosition)
                .filter(
                    COTPosition.currency == row["currency"],
                    COTPosition.report_date == row["report_date"]
                )
                .first()
            )
            if not exists:
                db.add(COTPosition(**row))
                inserted += 1
        db.commit()
        return inserted
    except Exception as e:
        print(f"COT store failed: {e}", flush=True)
        db.rollback()
        return 0
    finally:
        db.close()


def _seed_cot_worker():
    """On a fresh database, pull the last 52 weeks so percentiles/sparklines work
    immediately. Runs in a background thread so it never delays startup."""
    try:
        db = SessionLocal()
        try:
            has_data = db.query(COTPosition).first()
        finally:
            db.close()
        if has_data:
            return
        print("COT table empty — backfilling 52 weeks in the background", flush=True)
        inserted = _store_cot_rows(backfill_cot_history())
        if inserted == 0:
            refresh_cot_data()
        print(f"COT seed complete ({inserted} rows from backfill)", flush=True)
    except Exception as e:
        print(f"COT seed failed: {e}", flush=True)


@app.on_event("startup")
def seed_cot_on_boot():
    threading.Thread(target=_seed_cot_worker, daemon=True).start()


# calendar data warm-up
@app.on_event("startup")
def warm_economic_calendar_cache():
    data, ts = load_persistent_cache("economic_calendar")
    if data:
        economic_calendar_cache["data"]      = data
        economic_calendar_cache["timestamp"] = ts
        print(f"Warmed economic calendar cache from disk ({len(data)} events)")

# Currency Strength warm start-up
@app.on_event("startup")
def warm_currency_strength_cache():
    data, ts = load_persistent_cache("currency_strength")
    if data:
        currency_strength_last_good["data"] = data
        print(f"Warmed currency strength cache from disk ({len(data)} currencies)")


# ── AI Cache (TTL + size cap so unique prompts can't exhaust memory) ──
ai_cache = {}
AI_CACHE_TTL = 3600
AI_CACHE_MAX = 300

def get_cache_key(prompt: str) -> str:
    return hashlib.md5(prompt.encode()).hexdigest()

def get_cached_response(prompt: str):
    key  = get_cache_key(prompt)
    item = ai_cache.get(key)
    if item and (time.time() - item["timestamp"]) < AI_CACHE_TTL:
        print(f"Cache hit: {key[:8]}")
        return item["text"]
    return None

def set_cached_response(prompt: str, text_value: str):
    now = time.time()
    if len(ai_cache) >= AI_CACHE_MAX:
        for k in [k for k, v in ai_cache.items() if now - v["timestamp"] >= AI_CACHE_TTL]:
            ai_cache.pop(k, None)
        while len(ai_cache) >= AI_CACHE_MAX:
            ai_cache.pop(next(iter(ai_cache)))
    ai_cache[get_cache_key(prompt)] = {"text": text_value, "timestamp": now}


async def _groq_chat(prompt: str, max_tokens: int) -> str:
    """Single place that talks to Groq. Provider error details stay in the logs."""
    api_key = os.getenv("GROQ_API_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="AI is not configured")

    async with httpx.AsyncClient() as client:
        res = await client.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type":  "application/json"
            },
            json={
                "model":      "llama-3.3-70b-versatile",
                "max_tokens": max_tokens,
                "messages":   [{"role": "user", "content": prompt}]
            },
            timeout=30.0
        )

    data = res.json()
    if "choices" not in data:
        print(f"Groq error: {data}", flush=True)
        raise HTTPException(status_code=502, detail="AI provider error — try again shortly")
    return data["choices"][0]["message"]["content"]


# ── TradeImport schema

class TradeImport(BaseModel):
    ticket: str      = Field(min_length=1, max_length=64)
    symbol: str      = Field(min_length=1, max_length=32)
    order_type: str  = Field(max_length=10)
    lot_size: float  = Field(ge=0, le=1_000_000, allow_inf_nan=False)
    open_price: float  = Field(ge=0, le=1e12, allow_inf_nan=False)
    close_price: float = Field(ge=0, le=1e12, allow_inf_nan=False)
    profit: float    = Field(ge=-1e12, le=1e12, allow_inf_nan=False)
    time: int        = Field(ge=0, le=4_102_444_800)      # up to year 2100: keeps fromtimestamp() from raising
    stop_loss: Optional[float]   = Field(default=None, ge=0, le=1e12, allow_inf_nan=False)
    take_profit: Optional[float] = Field(default=None, ge=0, le=1e12, allow_inf_nan=False)

    @field_validator("order_type")
    @classmethod
    def _order_type(cls, v):
        v = v.strip().upper()
        if v not in ("BUY", "SELL"):
            raise ValueError("order_type must be BUY or SELL")
        return v

MAX_IMPORT_BATCH = 5000

# ── Currency strength snapshot history (Postgres-backed) ─────────────
# NOTE: these constants must stay at module scope, defined before any
# function that references them (including the background task below),
# or the pruning loop will crash on startup with a NameError.

SNAPSHOT_MAX_AGE_HOURS           = 72
SNAPSHOT_TARGET_LOOKBACK         = timedelta(hours=24)
SNAPSHOT_MIN_COMPARISON_AGE      = timedelta(hours=20)
SNAPSHOT_PRUNE_INTERVAL_SECONDS  = 6 * 3600

currency_strength_last_good = {"data": None}


def _closest_snapshot(db: Session, target_lookback: timedelta):
    target_time    = datetime.utcnow() - target_lookback
    min_age_cutoff = datetime.utcnow() - SNAPSHOT_MIN_COMPARISON_AGE

    older = (
        db.query(CurrencySnapshot)
        .filter(CurrencySnapshot.created_at <= target_time)
        .order_by(CurrencySnapshot.created_at.desc())
        .first()
    )
    newer = (
        db.query(CurrencySnapshot)
        .filter(CurrencySnapshot.created_at > target_time)
        .filter(CurrencySnapshot.created_at <= min_age_cutoff)
        .order_by(CurrencySnapshot.created_at.asc())
        .first()
    )

    candidates = [s for s in [older, newer] if s is not None]
    if not candidates:
        return None

    return min(candidates, key=lambda s: abs((s.created_at - target_time).total_seconds()))


async def _prune_snapshots_loop():
    while True:
        try:
            db = SessionLocal()
            cutoff = datetime.utcnow() - timedelta(hours=SNAPSHOT_MAX_AGE_HOURS)
            deleted = db.query(CurrencySnapshot).filter(CurrencySnapshot.created_at < cutoff).delete()
            db.commit()
            db.close()
            if deleted:
                print(f"Pruned {deleted} old currency snapshots")
        except Exception as e:
            print(f"Snapshot prune error: {str(e)}")

        await asyncio.sleep(SNAPSHOT_PRUNE_INTERVAL_SECONDS)


@app.on_event("startup")
async def start_background_tasks():
    asyncio.create_task(_prune_snapshots_loop())

# ─────────────────────────────────────────
#  ROOT
# ─────────────────────────────────────────

@app.get("/")
def home():
    return {"message": "Voyager Analytics API Running"}

# ─────────────────────────────────────────
#  AUTH
# ─────────────────────────────────────────

# ── Failed-login lockout (per email, on top of the per-IP rate limit) ──
# In-memory: it resets on restart and isn't shared between workers, which is fine for a
# brake on password guessing. A locked email can still sign in with Google.
LOGIN_FAIL_LIMIT  = 10
LOGIN_FAIL_WINDOW = 15 * 60
_login_failures: dict = {}
_login_lock = threading.Lock()

def _login_recent(email: str) -> list:
    cutoff = time.time() - LOGIN_FAIL_WINDOW
    return [t for t in _login_failures.get(email, []) if t > cutoff]

def _login_locked(email: str) -> bool:
    with _login_lock:
        return len(_login_recent(email)) >= LOGIN_FAIL_LIMIT

def _login_record_failure(email: str) -> None:
    with _login_lock:
        if len(_login_failures) > 10000:       # bound memory: drop expired entries first
            for k in [k for k in _login_failures if not _login_recent(k)]:
                _login_failures.pop(k, None)
            if len(_login_failures) > 10000:
                _login_failures.clear()
        _login_failures[email] = _login_recent(email) + [time.time()]

def _login_clear(email: str) -> None:
    with _login_lock:
        _login_failures.pop(email, None)


@app.post("/register")
@limiter.limit("5/minute")
def register_user(request: Request, user: UserRegister, db: Session = Depends(get_db)):
    # user.email is already stripped + lower-cased by the schema
    existing_user = db.query(User).filter(User.email == user.email).first()
    if existing_user:
        raise HTTPException(status_code=400, detail="Email already exists")
    new_user = User(
        id=str(uuid4()),
        email=user.email,
        password_hash=hash_password(user.password),
        email_verified=False,
        has_usable_password=True,
        token_version=0
    )
    db.add(new_user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=400, detail="Email already exists")
    return {"message": "User registered successfully"}


@app.post("/login")
@limiter.limit("10/minute")
def login_user(request: Request, user: UserLogin, db: Session = Depends(get_db)):
    if _login_locked(user.email):
        raise HTTPException(status_code=429, detail="Too many failed sign-in attempts. Try again in 15 minutes, or use Google sign-in.")
    db_user = db.query(User).filter(User.email == user.email).first()
    if not db_user:
        burn_password_check()  # same response time whether or not the email exists
        _login_record_failure(user.email)   # unknown emails count too, so locking doesn't reveal which exist
        raise HTTPException(status_code=401, detail="Invalid credentials")
    if not verify_password(user.password, db_user.password_hash):
        _login_record_failure(user.email)
        raise HTTPException(status_code=401, detail="Invalid credentials")
    _login_clear(user.email)
    token = create_access_token({
        "user_id": db_user.id,
        "email":   db_user.email,
        "tv":      db_user.token_version or 0
    })
    return {"token": token, "email": db_user.email}


@app.get("/auth/me")
def get_me(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == current_user["user_id"]).first()
    tier = effective_tier(user.subscription_type, bool(user.is_premium))
    # total_paid is in ZAR, so compare against the ZAR lifetime price
    remaining = (
        max(0, round(LIFETIME_PRICE_ZAR - (user.total_paid or 0), 2))
        if tier == "monthly" else None
    )
    return {
        "email": user.email,
        "is_premium": user.is_premium,
        "subscription_type": tier,   # effective tier — what the frontend uses to gate pages
        "total_paid": user.total_paid,
        "remaining_to_lifetime": remaining,
        "has_usable_password": user.has_usable_password is not False,
    }


@app.post("/auth/change-password")
@limiter.limit("5/minute")
def change_password(
    request: Request,
    payload: ChangePassword,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    user = db.query(User).filter(User.id == current_user["user_id"]).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Google-only accounts have no password they know — let them set a first one.
    if user.has_usable_password is not False:
        if not verify_password(payload.current_password, user.password_hash):
            raise HTTPException(status_code=400, detail="Current password is incorrect")

    user.password_hash        = hash_password(payload.new_password)
    user.has_usable_password  = True
    user.token_version        = (user.token_version or 0) + 1   # signs out every other session
    db.commit()

    # hand back a fresh token so *this* session keeps working
    new_token = create_access_token({
        "user_id": user.id,
        "email":   user.email,
        "tv":      user.token_version
    })
    return {"message": "Password updated", "token": new_token}


class DeleteAccountRequest(BaseModel):
    password: str = Field(default="", max_length=200)
    confirm:  str = Field(default="", max_length=20)


@app.delete("/auth/delete-account")
@limiter.limit("5/minute")
async def delete_account_user(request: Request, payload: Optional[DeleteAccountRequest] = None,
                              current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    user_id = current_user["user_id"]
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # A stolen session token alone must not be enough to destroy an account:
    # password accounts re-enter their password; Google-only accounts type DELETE.
    payload = payload or DeleteAccountRequest()
    if user.has_usable_password is not False:
        if not payload.password or not verify_password(payload.password, user.password_hash):
            raise HTTPException(status_code=400, detail="Password is incorrect")
    elif payload.confirm.strip().upper() != "DELETE":
        raise HTTPException(status_code=400, detail="Type DELETE to confirm")

    # Stop recurring billing before the account disappears
    await _safe_disable_subscription(user)

    account_ids = [a.id for a in db.query(Account).filter(Account.user_id == user_id).all()]
    if account_ids:
        db.query(Trade).filter(Trade.account_id.in_(account_ids)).delete(synchronize_session=False)
    db.query(Journal).filter(Journal.user_id == user_id).delete(synchronize_session=False)
    db.query(Account).filter(Account.user_id == user_id).delete(synchronize_session=False)
    db.query(WatchlistItem).filter(WatchlistItem.user_id == user_id).delete(synchronize_session=False)
    db.query(Goal).filter(Goal.user_id == user_id).delete(synchronize_session=False)
    db.query(UserChallenge).filter(UserChallenge.user_id == user_id).delete(synchronize_session=False)
    db.query(JournalTemplate).filter(JournalTemplate.user_id == user_id).delete(synchronize_session=False)
    db.query(User).filter(User.id == user_id).delete(synchronize_session=False)
    db.commit()
    return {"message": "Account deleted"}


#-------------
# Google Auth
#-------------

def _google_fail_redirect():
    return RedirectResponse(url=f"{FRONTEND_URL}/auth.html?error=google_failed")


_G_STATE_COOKIE = "g_state"
_COOKIE_SECURE  = not os.getenv("GOOGLE_REDIRECT_URI", "https://").startswith("http://")


@app.get("/auth/google/login")
@limiter.limit("20/minute")
def google_login(request: Request):
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=503, detail="Google sign-in is not configured yet")
    # Signed, expiring `state` ties the callback to a login we started, and its nonce is also
    # set as an httpOnly cookie so only the browser that started the sign-in can finish it
    # (stops an attacker handing a victim a link that signs them in to the attacker's account).
    nonce = secrets.token_urlsafe(24)
    resp = RedirectResponse(url=build_google_auth_url(create_state_token("google", {"n": nonce})))
    resp.set_cookie(_G_STATE_COOKIE, nonce, max_age=600, httponly=True,
                    secure=_COOKIE_SECURE, samesite="lax", path="/auth/google")
    return resp


@app.get("/auth/google/callback")
@limiter.limit("20/minute")
async def google_callback(
    request: Request,
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
    db: Session = Depends(get_db)
):
    if error or not code or not state:
        return _google_fail_redirect()
    try:
        state_payload = decode_state_token(state, "google")
    except Exception:
        return _google_fail_redirect()
    cookie_nonce = request.cookies.get(_G_STATE_COOKIE, "")
    if not cookie_nonce or not hmac.compare_digest(str(state_payload.get("n", "")), cookie_nonce):
        return _google_fail_redirect()      # this browser did not start this sign-in

    userinfo = await exchange_google_code(code)
    email = (userinfo.get("email") or "").strip().lower()

    # Only trust emails Google says it has verified
    if not email or str(userinfo.get("email_verified")).lower() != "true":
        return _google_fail_redirect()

    user = db.query(User).filter(User.email == email).first()

    if not user:
        # Google-authenticated accounts get an unusable random password
        user = User(
            id=str(uuid4()), email=email,
            password_hash=hash_password(str(uuid4())),
            email_verified=True, has_usable_password=False, token_version=0
        )
        db.add(user)
        db.commit()
        db.refresh(user)

    elif not user.email_verified:
        # This account was created through the password form, which never proves
        # email ownership. Google just proved who really owns this address, so
        # revoke whatever password / sessions whoever registered first holds.
        user.password_hash       = hash_password(str(uuid4()))
        user.has_usable_password = False
        user.email_verified      = True
        user.token_version       = (user.token_version or 0) + 1
        db.commit()
        db.refresh(user)

    token = create_access_token({
        "user_id": user.id,
        "email":   user.email,
        "tv":      user.token_version or 0
    })
    # Token goes in the URL *fragment* — fragments are never sent to servers or
    # written to server logs, and auth-callback.html strips it from history.
    resp = RedirectResponse(url=f"{FRONTEND_URL}/auth-callback.html#token={token}")
    resp.delete_cookie(_G_STATE_COOKIE, path="/auth/google")
    return resp


# ─────────────────────────────────────────
#  ACCOUNTS
# ─────────────────────────────────────────

def _account_out(a: Account) -> dict:
    """Never expose investor_password or api_token to the browser."""
    return {
        "id":             a.id,
        "broker":         a.broker,
        "account_number": a.account_number,
        "server":         a.server,
        "status":         a.status,
        "platform":       a.platform,
        "last_sync":      a.last_sync.isoformat() if a.last_sync else None,
        "created_at":     a.created_at.isoformat() if a.created_at else None,
    }


@app.post("/accounts")
@limiter.limit("30/minute")
def create_account(request: Request, account: AccountCreate, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    new_account = Account(
        id=str(uuid4()),
        user_id=current_user["user_id"],
        broker=account.broker,
        account_number=account.account_number or account.account_name,
        server=account.server or "",
        investor_password=""   # never stored — Voyager doesn't need broker passwords
    )
    db.add(new_account)
    db.commit()
    db.refresh(new_account)
    return {"message": "Account created", "id": new_account.id}


@app.get("/accounts")
def get_accounts(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    accounts = db.query(Account).filter(Account.user_id == current_user["user_id"]).all()
    return [_account_out(a) for a in accounts]


@app.delete("/accounts/{account_id}")
def delete_account(account_id: str, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    account = db.query(Account).filter(
        Account.id == account_id,
        Account.user_id == current_user["user_id"]
    ).first()
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")
    # Remove the account's trades too — otherwise their (globally unique) tickets
    # stay behind and block re-importing the same history later.
    db.query(Trade).filter(Trade.account_id == account.id).delete(synchronize_session=False)
    db.delete(account)
    db.commit()
    return {"message": "Account deleted"}

# ─────────────────────────────────────────
#  PAYMENTS (Paystack)
# ─────────────────────────────────────────

async def _safe_disable_subscription(user: User):
    """Best-effort: stop recurring billing. Never raises — failures are logged
    loudly so you can cancel the subscription by hand in the Paystack dashboard."""
    if not (user.external_subscription_id and user.external_subscription_token):
        return
    try:
        await disable_subscription(user.external_subscription_id, user.external_subscription_token)
    except Exception as e:
        print(f"PAYMENT ALERT: could not disable subscription {user.external_subscription_id} "
              f"for {user.email}: {e} — cancel it manually in Paystack", flush=True)


async def _safe_refund(reference: str, amount_zar: float, why: str):
    try:
        await refund_transaction(reference, amount_zar)
        print(f"Refunded R{amount_zar} on {reference} ({why})", flush=True)
    except Exception as e:
        print(f"PAYMENT ALERT: refund of R{amount_zar} on {reference} FAILED ({why}): {e} "
              f"— refund it manually in Paystack", flush=True)


def _claim_event(db: Session, key: str) -> bool:
    """Atomically mark a webhook event as handled. False means we've seen it before."""
    try:
        db.add(ProcessedWebhook(id=key))
        db.flush()
        return True
    except IntegrityError:
        db.rollback()
        return False


def _paystack_user(db: Session, data: dict) -> Optional[User]:
    """Find the user a Paystack event belongs to. Renewals don't carry our
    metadata, so fall back to the customer's email."""
    meta = data.get("metadata")
    user_id = meta.get("user_id") if isinstance(meta, dict) else None
    if user_id:
        user = db.query(User).filter(User.id == user_id).first()
        if user:
            return user
    customer = data.get("customer")
    email = (customer.get("email") if isinstance(customer, dict) else "") or ""
    email = email.strip().lower()
    if email:
        return db.query(User).filter(User.email == email).first()
    return None


@app.post("/payments/paystack/initialize-lifetime")
@limiter.limit("10/minute")
async def paystack_lifetime(request: Request, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == current_user["user_id"]).first()
    if effective_tier(user.subscription_type, bool(user.is_premium)) == "lifetime":
        raise HTTPException(status_code=400, detail="You already have lifetime access")
    try:
        data = await initialize_lifetime_payment(user.id, user.email)
    except (httpx.HTTPError, RuntimeError, KeyError) as e:
        print(f"Paystack init (lifetime) failed: {e}", flush=True)
        raise HTTPException(status_code=502, detail="Payment provider unavailable — please try again")
    return {"authorization_url": data["authorization_url"], "reference": data["reference"]}


@app.post("/payments/paystack/initialize-subscription")
@limiter.limit("10/minute")
async def paystack_subscription(request: Request, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == current_user["user_id"]).first()
    tier = effective_tier(user.subscription_type, bool(user.is_premium))
    if tier == "lifetime":
        raise HTTPException(status_code=400, detail="You already have lifetime access")
    if tier == "monthly":
        raise HTTPException(status_code=400, detail="You already have an active monthly plan")
    try:
        data = await initialize_subscription(user.id, user.email)
    except (httpx.HTTPError, RuntimeError, KeyError) as e:
        print(f"Paystack init (monthly) failed: {e}", flush=True)
        raise HTTPException(status_code=502, detail="Payment provider unavailable — please try again")
    return {"authorization_url": data["authorization_url"], "reference": data["reference"]}


async def _handle_charge_success(db: Session, data: dict):
    reference = data.get("reference")
    if not reference:
        return {"status": "ignored", "reason": "no reference"}
    if data.get("status") != "success":
        return {"status": "ignored", "reason": "charge not successful"}
    if (data.get("currency") or "ZAR").upper() != "ZAR":
        return {"status": "ignored", "reason": "unexpected currency"}

    amount_zar = round((data.get("amount") or 0) / 100, 2)

    # Which plan was this? First payment carries our metadata; renewals carry the plan object.
    meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    plan_kind = meta.get("plan")
    plan_obj  = data.get("plan") if isinstance(data.get("plan"), dict) else {}
    if not plan_kind and monthly_plan_code() and plan_obj.get("plan_code") == monthly_plan_code():
        plan_kind = "monthly"
    if plan_kind not in ("lifetime", "monthly"):
        return {"status": "ignored", "reason": "unrecognised plan"}

    user = _paystack_user(db, data)
    if not user:
        return {"status": "ignored", "reason": "user not found"}

    # Replay protection: the same charge must never be counted twice
    if not _claim_event(db, f"charge:{reference}"):
        return {"status": "ignored", "reason": "duplicate event"}

    # ── One-time lifetime purchase ──────────────────────────────────
    if plan_kind == "lifetime":
        if amount_zar + 0.01 < LIFETIME_PRICE_ZAR:
            db.commit()  # keep the event marked as seen
            print(f"PAYMENT ALERT: lifetime charge {reference} underpaid "
                  f"(R{amount_zar} < R{LIFETIME_PRICE_ZAR}) for {user.email}", flush=True)
            return {"status": "ignored", "reason": "underpaid"}

        user.subscription_type = "lifetime"
        user.is_premium        = True
        user.total_paid        = LIFETIME_PRICE_ZAR
        user.payment_provider  = "paystack"
        db.commit()
        # A user who was on the monthly plan must not keep being billed
        await _safe_disable_subscription(user)
        return {"status": "processed", "action": "lifetime_granted"}

    # ── Monthly subscription payment ────────────────────────────────
    if user.subscription_type == "lifetime":
        # Already lifetime: this charge is a mistake (late renewal) — stop billing and give it back
        db.commit()
        await _safe_disable_subscription(user)
        await _safe_refund(reference, amount_zar, "monthly charge on a lifetime account")
        return {"status": "processed", "action": "refunded_already_lifetime"}

    user.total_paid        = round((user.total_paid or 0) + amount_zar, 2)
    user.payment_provider  = "paystack"
    user.is_premium        = True
    user.subscription_type = "monthly"

    if user.total_paid + 0.005 >= LIFETIME_PRICE_ZAR:
        overage = round(user.total_paid - LIFETIME_PRICE_ZAR, 2)
        user.subscription_type = "lifetime"
        user.total_paid        = LIFETIME_PRICE_ZAR
        db.commit()  # save the upgrade FIRST so a failed API call can't undo it
        await _safe_disable_subscription(user)
        if overage > 0:
            await _safe_refund(reference, min(overage, amount_zar), "paid past the lifetime price")
        return {"status": "processed", "action": "converted_to_lifetime", "refunded": overage}

    db.commit()
    return {"status": "processed", "action": "payment_recorded", "total_paid": user.total_paid}


@app.post("/webhooks/paystack")
async def paystack_webhook(request: Request, db: Session = Depends(get_db)):
    body_bytes = await request.body()
    signature  = request.headers.get("x-paystack-signature", "")

    if not verify_paystack_signature(body_bytes, signature):
        raise HTTPException(status_code=401, detail="Invalid Paystack webhook signature")

    try:
        payload = json.loads(body_bytes)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    event = payload.get("event")
    data  = payload.get("data") or {}

    if event == "charge.success":
        return await _handle_charge_success(db, data)

    # A subscription was created — remember its code + token so we can cancel it later
    if event == "subscription.create":
        code = data.get("subscription_code")
        user = _paystack_user(db, data)
        if not code or not user:
            return {"status": "ignored", "reason": "no code or user"}
        if not _claim_event(db, f"sub-create:{code}"):
            return {"status": "ignored", "reason": "duplicate event"}
        user.external_subscription_id    = code
        user.external_subscription_token = data.get("email_token")
        user.payment_provider            = "paystack"
        db.commit()
        return {"status": "processed", "action": "subscription_recorded"}

    # Subscription ended / cancelled
    if event == "subscription.disable":
        code = data.get("subscription_code")
        user = db.query(User).filter(User.external_subscription_id == code).first() if code else None
        if not user:
            user = _paystack_user(db, data)
        if user and user.subscription_type == "monthly":   # lifetime users are never downgraded
            user.is_premium = False
            db.commit()
        return {"status": "processed", "action": "access_revoked"}

    return {"status": "ignored", "event": event}


# ─────────────────────────────────────────
#  WATCHLIST
# ─────────────────────────────────────────
MAX_WATCHLIST_ITEMS = 20
WATCHLIST_CATEGORIES = {"forex", "metals", "crypto", "indices", "stocks", "commodities", "energy"}

@app.get("/watchlist")
def get_watchlist(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    items = (
        db.query(WatchlistItem)
        .filter(WatchlistItem.user_id == current_user["user_id"])
        .order_by(WatchlistItem.created_at.asc())
        .all()
    )
    return [
        {
            "id":       i.id,
            "symbol":   i.symbol,
            "category": i.category,
            "label":    i.label
        }
        for i in items
    ]


@app.post("/watchlist")
@limiter.limit("30/minute")
def add_watchlist_item(request: Request, payload: dict, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    symbol   = str(payload.get("symbol") or "").strip().upper()
    category = str(payload.get("category") or "forex").strip().lower()
    label    = str(payload.get("label") or symbol).strip()

    if not symbol:
        raise HTTPException(status_code=400, detail="Symbol is required")
    if len(symbol) > 32 or len(label) > 100 or category not in WATCHLIST_CATEGORIES:
        raise HTTPException(status_code=400, detail="Invalid symbol, label or category")

    existing_count = db.query(WatchlistItem).filter(
        WatchlistItem.user_id == current_user["user_id"]
    ).count()

    if existing_count >= MAX_WATCHLIST_ITEMS:
        raise HTTPException(status_code=400, detail=f"Watchlist limit reached ({MAX_WATCHLIST_ITEMS} symbols)")

    duplicate = db.query(WatchlistItem).filter(
        WatchlistItem.user_id == current_user["user_id"],
        WatchlistItem.symbol == symbol
    ).first()

    if duplicate:
        raise HTTPException(status_code=400, detail=f"{symbol} is already on your watchlist")

    item = WatchlistItem(
        id=str(uuid4()),
        user_id=current_user["user_id"],
        symbol=symbol,
        category=category,
        label=label
    )
    db.add(item)
    db.commit()

    return {"message": "Added to watchlist", "id": item.id}


@app.delete("/watchlist/{item_id}")
def remove_watchlist_item(item_id: str, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    item = db.query(WatchlistItem).filter(
        WatchlistItem.id == item_id,
        WatchlistItem.user_id == current_user["user_id"]
    ).first()

    if not item:
        raise HTTPException(status_code=404, detail="Watchlist item not found")

    db.delete(item)
    db.commit()
    return {"message": "Removed from watchlist"}

# ─────────────────────────────────────────
#  TRADES
# ─────────────────────────────────────────

@app.post("/trades")
def create_trade(trade: TradeCreate, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    # The account must belong to the logged-in user — not just exist
    trade_account = db.query(Account).filter(
        Account.id == trade.account_id,
        Account.user_id == current_user["user_id"]
    ).first()
    if not trade_account:
        raise HTTPException(status_code=404, detail="Account not found")
    new_trade = Trade(
        id=str(uuid4()),
        account_id=trade.account_id,
        symbol=trade.symbol,
        order_type=trade.order_type,
        lot_size=trade.lot_size,
        open_price=trade.open_price,
        close_price=trade.close_price,
        profit=trade.profit,
        stop_loss=trade.stop_loss,
        take_profit=trade.take_profit
    )
    db.add(new_trade)
    db.commit()
    return {"message": "Trade created"}


@app.get("/trades")
def get_trades(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
    account_id: Optional[str] = Query(None)
):
    all_account_ids = [a.id for a in db.query(Account).filter(Account.user_id == current_user["user_id"]).all()]
    if account_id and account_id in all_account_ids:
        filter_ids = [account_id]
    else:
        filter_ids = all_account_ids
    return db.query(Trade).filter(Trade.account_id.in_(filter_ids)).all()



@app.delete("/trades/{trade_id}")
def delete_trade(trade_id: str, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    # Join through Account so users can only delete trades on their own accounts
    trade = (
        db.query(Trade)
        .join(Account, Trade.account_id == Account.id)
        .filter(Trade.id == trade_id, Account.user_id == current_user["user_id"])
        .first()
    )
    if not trade:
        raise HTTPException(status_code=404, detail="Trade not found")
    db.delete(trade)
    db.commit()
    return {"message": "Trade deleted"}


def _existing_tickets(db: Session, account_id: str) -> set:
    """Tickets already stored for THIS account. Ticket numbers are only unique per broker
    account, so checking across all users let one user block (or probe) another's imports."""
    return {t for (t,) in db.query(Trade.ticket).filter(Trade.account_id == account_id, Trade.ticket.isnot(None)).all()}


def _commit_new_trades(db: Session, new_trades: list) -> int:
    """Insert trades. If a unique-constraint clash happens anyway (two imports racing, or an
    old database still carrying the legacy global ticket constraint) fall back to row-by-row
    so one clash can't throw away the whole batch. Returns how many rows were stored."""
    try:
        db.add_all(new_trades)
        db.commit()
        return len(new_trades)
    except IntegrityError:
        db.rollback()
    stored = 0
    for t in new_trades:
        try:
            with db.begin_nested():
                db.add(t)
            stored += 1
        except IntegrityError:
            continue
    db.commit()
    return stored


@app.post("/trades/import")
@limiter.limit("30/minute")
def import_trades(request: Request, trades: List[TradeImport], current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    if len(trades) > MAX_IMPORT_BATCH:
        raise HTTPException(status_code=413, detail=f"Too many trades in one request (max {MAX_IMPORT_BATCH})")
    user_accounts = db.query(Account).filter(Account.user_id == current_user["user_id"]).all()
    if not user_accounts:
        raise HTTPException(status_code=404, detail="No account linked")
    account_id = user_accounts[0].id
    seen = _existing_tickets(db, account_id)
    new_trades = []
    for t in trades:
        if t.ticket in seen:
            continue
        seen.add(t.ticket)
        trade = Trade(
            id=str(uuid.uuid4()),
            account_id=account_id,
            symbol=t.symbol,
            order_type=t.order_type,
            lot_size=t.lot_size,
            open_price=t.open_price,
            close_price=t.close_price,
            profit=t.profit,
            ticket=t.ticket,
            stop_loss=t.stop_loss,
            take_profit=t.take_profit,
            created_at=datetime.fromtimestamp(t.time)
        )
        new_trades.append(trade)
    imported = _commit_new_trades(db, new_trades)
    return {"status": "success", "imported": imported, "skipped": len(trades) - imported}

# ─────────────────────────────────────────
#  TRADE IDEAS
# ─────────────────────────────────────────

trade_ideas_cache = {"data": None, "timestamp": 0}
TRADE_IDEAS_CACHE_TTL = 3600  # 1 hour

@app.get("/trade-ideas")
async def get_trade_ideas(current_user=Depends(get_current_user)):

    now = time.time()

    if trade_ideas_cache["data"] and (now - trade_ideas_cache["timestamp"]) < TRADE_IDEAS_CACHE_TTL:
        return trade_ideas_cache["data"]

    # fetch live policy rates
    policy_rates = await fetch_policy_rates()

    country_map = {
        "US": "USD", "XC": "EUR", "GB": "GBP",
        "JP": "JPY", "AU": "AUD", "CA": "CAD",
        "NZ": "NZD", "CH": "CHF", "ZA": "ZAR"
    }

    country_codes = ";".join(country_map.keys())
    indicators    = {
        "gdp_growth":   "NY.GDP.MKTP.KD.ZG",
        "inflation":    "FP.CPI.TOTL.ZG",
        "unemployment": "SL.UEM.TOTL.ZS"
    }

    scores = {code: 0 for code in country_map.values()}

    async with httpx.AsyncClient() as client:
        for metric, indicator in indicators.items():
            try:
                res  = await client.get(
                    f"https://api.worldbank.org/v2/country/{country_codes}/indicator/{indicator}",
                    params={"format": "json", "mrv": 1, "per_page": 20},
                    timeout=30.0
                )
                data = res.json()
                if isinstance(data, list) and len(data) > 1 and data[1]:
                    for entry in data[1]:
                        ccy   = country_map.get(entry["country"]["id"])
                        value = entry["value"]
                        if ccy and value is not None:
                            if metric == "gdp_growth":
                                scores[ccy] += 2 if value >= 3 else 1 if value >= 1.5 else 0 if value >= 0 else -1
                            elif metric == "inflation":
                                scores[ccy] += 1 if 1.5 <= value <= 3 else -1 if value > 5 else 0
                            elif metric == "unemployment":
                                scores[ccy] += 2 if value <= 4 else 1 if value <= 5.5 else 0 if value <= 7 else -1
            except Exception as e:
                print(f"Trade ideas WB fetch failed: {str(e)}")

    # add live policy rate scoring
    for ccy in scores:
        pol  = policy_rates.get(ccy, {})
        rate = pol.get("rate", 0) or 0
        if rate >= 4.0:   scores[ccy] += 2
        elif rate >= 2.0: scores[ccy] += 1
        elif rate >= 0.5: scores[ccy] += 0
        else:              scores[ccy] -= 1

    PAIRS = [
        ("EUR","USD"),("GBP","USD"),("USD","JPY"),
        ("USD","CHF"),("AUD","USD"),("USD","CAD"),
        ("NZD","USD"),("GBP","JPY"),("EUR","GBP"),
        ("EUR","JPY"),("AUD","JPY"),("GBP","CHF"),
        ("AUD","NZD"),("EUR","AUD"),("CAD","JPY"),
        ("USD","ZAR"),("EUR","ZAR")
    ]

    ideas = []
    for base, quote in PAIRS:
        base_score  = scores.get(base, 0)
        quote_score = scores.get(quote, 0)
        diff        = base_score - quote_score

        if abs(diff) < 1:
            continue

        direction  = "LONG" if diff > 0 else "SHORT"
        pair       = f"{base}{quote}"
        conviction = "High" if abs(diff) >= 4 else "Medium" if abs(diff) >= 2 else "Low"
        bias_base  = base if diff > 0 else quote
        bias_quote = quote if diff > 0 else base

        ideas.append({
            "pair":        pair,
            "direction":   direction,
            "conviction":  conviction,
            "score":       diff,
            "score_abs":   abs(diff),
            "base":        base,
            "quote":       quote,
            "base_score":  base_score,
            "quote_score": quote_score,
            "rationale":   f"{bias_base} fundamentally stronger than {bias_quote} — score differential of {abs(diff)}."
        })

    ideas.sort(key=lambda x: x["score_abs"], reverse=True)

    result = {
        "ideas":      ideas[:12],
        "scores":     scores,
        "updated_at": datetime.utcnow().isoformat()
    }

    trade_ideas_cache["data"]      = result
    trade_ideas_cache["timestamp"] = now

    return result

# ─────────────────────────────────────────
#  DATA
# ─────────────────────────────────────────

@app.delete("/data/clear")
@limiter.limit("5/minute")
def clear_data(request: Request, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    account_ids = [a.id for a in db.query(Account).filter(Account.user_id == current_user["user_id"]).all()]
    if account_ids:
        db.query(Trade).filter(Trade.account_id.in_(account_ids)).delete(synchronize_session=False)
    db.query(Journal).filter(Journal.user_id == current_user["user_id"]).delete(synchronize_session=False)
    db.commit()
    return {"message": "All data cleared"}

# ─────────────────────────────────────────
#  JOURNALS
# ─────────────────────────────────────────

@app.post("/journals")
def create_journal(journal: JournalCreate, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    # The trade being journaled must be one of this user's own trades
    owns_trade = (
        db.query(Trade.id)
        .join(Account, Trade.account_id == Account.id)
        .filter(Trade.id == journal.trade_id, Account.user_id == current_user["user_id"])
        .first()
    )
    if not owns_trade:
        raise HTTPException(status_code=404, detail="Trade not found")

    new_journal = Journal(
        id=str(uuid.uuid4()),
        user_id=current_user["user_id"],
        trade_id=journal.trade_id,
        emotion=journal.emotion,
        lesson=journal.lesson,
        mistake=journal.mistake,
        rating=journal.rating
    )
    db.add(new_journal)
    db.commit()
    return {"message": "Journal saved"}


@app.get("/journals")
def get_journals(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    return db.query(Journal).filter(Journal.user_id == current_user["user_id"]).all()


# ─────────────────────────────────────────
#  JOURNAL TEMPLATES
# ─────────────────────────────────────────

DEFAULT_TEMPLATES = {
    "lesson": [
        "Wait for confirmation before entering",
        "Stick to the trading plan",
        "Let winners run longer",
        "Cut losses faster",
        "Trade with the trend",
        "Avoid trading during high-impact news",
        "Risk management saved me here",
        "Patience paid off on this one",
    ],
    "mistake": [
        "Entered too early without confirmation",
        "Moved stop loss under pressure",
        "Overtraded after a loss",
        "Ignored the higher timeframe",
        "FOMO entry — chased the move",
        "Took revenge trade after loss",
        "Sized too large for the setup",
        "Closed too early out of fear",
    ]
}


@app.get("/journals/templates")
def get_templates(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    user_templates = db.query(JournalTemplate).filter(
        JournalTemplate.user_id == current_user["user_id"]
    ).all()

    custom = {"lesson": [], "mistake": []}
    for t in user_templates:
        if t.field in custom:
            custom[t.field].append({"id": t.id, "text": t.text})

    return {
        "defaults": DEFAULT_TEMPLATES,
        "custom":   custom
    }


@app.post("/journals/templates")
def add_template(payload: dict, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    field = payload.get("field")
    tpl_text = (payload.get("text") or "").strip()

    if field not in ("lesson", "mistake"):
        raise HTTPException(status_code=400, detail="field must be 'lesson' or 'mistake'")
    if not tpl_text:
        raise HTTPException(status_code=400, detail="text cannot be empty")
    if len(tpl_text) > 200:
        raise HTTPException(status_code=400, detail="text too long (max 200 chars)")

    template = JournalTemplate(
        id=str(uuid4()),
        user_id=current_user["user_id"],
        field=field,
        text=tpl_text
    )
    db.add(template)
    db.commit()
    return {"message": "Template saved", "id": template.id}


@app.delete("/journals/templates/{template_id}")
def delete_template(template_id: str, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    template = db.query(JournalTemplate).filter(
        JournalTemplate.id == template_id,
        JournalTemplate.user_id == current_user["user_id"]
    ).first()
    if not template:
        raise HTTPException(status_code=404, detail="Template not found")
    db.delete(template)
    db.commit()
    return {"message": "Template deleted"}


# ─────────────────────────────────────────
#  MISTAKE PATTERN DETECTION
# ─────────────────────────────────────────

mistake_pattern_cache = {}  # keyed by user_id
MISTAKE_CACHE_TTL = 3600    # 1 hour


@app.get("/journals/mistake-patterns")
@limiter.limit("20/hour")
async def get_mistake_patterns(request: Request, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    user_id = current_user["user_id"]

    # serve from cache if fresh
    cached = mistake_pattern_cache.get(user_id)
    if cached and (time.time() - cached["timestamp"]) < MISTAKE_CACHE_TTL:
        return cached["data"]

    journals = db.query(Journal).filter(
        Journal.user_id == user_id
    ).all()

    mistakes = [j.mistake for j in journals if j.mistake and j.mistake.strip()]

    if len(mistakes) < 3:
        return {
            "patterns": [],
            "insufficient_data": True,
            "entries_needed": 3 - len(mistakes)
        }

    mistakes_text = "\n".join(f"- {m}" for m in mistakes)

    prompt = (
        "You are an expert trading psychology coach. "
        "Analyse these trading mistake journal entries and identify recurring behavioural patterns. "
        "Return ONLY a valid JSON array with no markdown, no preamble:\n"
        '[{"pattern": "Short pattern name", "description": "2 sentences explaining the pattern and its impact", '
        '"frequency": "how often it appears (e.g. frequent/occasional/rare)", '
        '"advice": "One actionable sentence to address this pattern", '
        '"severity": "high/medium/low"}]\n\n'
        f"Journal entries:\n{mistakes_text}\n\n"
        "Identify 3-5 patterns maximum. Return ONLY the JSON array."
    )

    try:
        raw      = await _groq_chat(prompt, 1000)
        clean    = raw.replace("```json", "").replace("```", "").strip()
        patterns = json.loads(clean)

        result = {
            "patterns":          patterns,
            "insufficient_data": False,
            "entries_analysed":  len(mistakes)
        }

        mistake_pattern_cache[user_id] = {
            "data":      result,
            "timestamp": time.time()
        }

        return result

    except json.JSONDecodeError as e:
        print(f"Mistake pattern JSON error: {e}", flush=True)
        raise HTTPException(status_code=502, detail="Could not parse the AI response — try again")
    except HTTPException:
        raise
    except Exception as e:
        print(f"Mistake pattern error: {type(e).__name__}: {str(e)}", flush=True)
        raise HTTPException(status_code=500, detail="AI analysis failed — try again")


# ─────────────────────────────────────────
#  ANALYTICS
# ─────────────────────────────────────────

@app.get("/analytics")
def get_analytics(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
    account_id: Optional[str] = Query(None)
):
    all_account_ids = [a.id for a in db.query(Account).filter(Account.user_id == current_user["user_id"]).all()]
    filter_ids = [account_id] if account_id and account_id in all_account_ids else all_account_ids
    trades = db.query(Trade).filter(Trade.account_id.in_(filter_ids)).all()

    if not trades:
        return {
            "total_profit": 0, "win_rate": 0, "best_trade": 0,
            "worst_trade": 0, "trade_count": 0, "profit_factor": 0,
            "average_win": 0, "average_loss": 0, "expectancy": 0,
            "largest_win": 0, "largest_loss": 0, "average_trade": 0, "max_drawdown": 0
        }

    profits       = [t.profit for t in trades]
    wins          = [p for p in profits if p > 0]
    losses        = [p for p in profits if p < 0]
    gross_profit  = sum(wins)
    gross_loss    = abs(sum(losses))
    win_rate      = round((len(wins) / len(profits)) * 100, 2) if profits else 0
    loss_rate     = 100 - win_rate
    average_win   = round(sum(wins) / len(wins), 2) if wins else 0
    average_loss  = round(sum(losses) / len(losses), 2) if losses else 0
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else 0
    expectancy    = round(((win_rate / 100) * average_win) + ((loss_rate / 100) * average_loss), 2)

    equity = peak = max_drawdown = 0
    for p in profits:
        equity += p
        if equity > peak:
            peak = equity
        drawdown = peak - equity
        if drawdown > max_drawdown:
            max_drawdown = drawdown

    return {
        "trade_count":   len(profits),
        "total_profit":  round(sum(profits), 2),
        "win_rate":      win_rate,
        "best_trade":    max(profits),
        "worst_trade":   min(profits),
        "profit_factor": profit_factor,
        "average_win":   average_win,
        "average_loss":  average_loss,
        "expectancy":    expectancy,
        "largest_win":   max(profits),
        "largest_loss":  min(profits),
        "average_trade": round(sum(profits) / len(profits), 2),
        "max_drawdown":  round(max_drawdown, 2)
    }



@app.get("/analytics/heatmap")
def get_heatmap(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
    account_id: Optional[str] = Query(None)
):
    all_account_ids = [a.id for a in db.query(Account).filter(Account.user_id == current_user["user_id"]).all()]
    filter_ids = [account_id] if account_id and account_id in all_account_ids else all_account_ids
    trades = db.query(Trade).filter(Trade.account_id.in_(filter_ids)).all()
    daily_results = {}

    for trade in trades:
        day = trade.created_at.date().isoformat()
        if day not in daily_results:
            daily_results[day] = {"profit": 0, "trades": 0}
        daily_results[day]["profit"] += trade.profit
        daily_results[day]["trades"] += 1

    return sorted(
        [{"date": day, "profit": round(v["profit"], 2), "trades": v["trades"]}
         for day, v in daily_results.items()],
        key=lambda x: x["date"]
    )


@app.get("/analytics/day/{date}")
def get_day_details(date: str, current_user=Depends(require_tier("monthly")), db: Session = Depends(get_db)):

    account_ids = [a.id for a in db.query(Account).filter(Account.user_id == current_user["user_id"]).all()]
    trades      = db.query(Trade).filter(Trade.account_id.in_(account_ids)).all()
    return [
        {"symbol": t.symbol, "profit": t.profit, "ticket": t.ticket}
        for t in trades if t.created_at.date().isoformat() == date
    ]

@app.get("/analytics/monthly")
def get_monthly_performance(
    current_user=Depends(require_tier("monthly")),
    db: Session = Depends(get_db),
    account_id: Optional[str] = Query(None)
):

    all_account_ids = [a.id for a in db.query(Account).filter(Account.user_id == current_user["user_id"]).all()]
    filter_ids = [account_id] if account_id and account_id in all_account_ids else all_account_ids
    trades = db.query(Trade).filter(Trade.account_id.in_(filter_ids)).all()
    monthly_data = {}

    for trade in trades:
        month = trade.created_at.strftime("%Y-%m")
        if month not in monthly_data:
            monthly_data[month] = {"profit": 0, "trades": 0, "wins": 0}
        monthly_data[month]["profit"] += trade.profit
        monthly_data[month]["trades"] += 1
        if trade.profit > 0:
            monthly_data[month]["wins"] += 1

    return [
        {
            "month":    month,
            "profit":   round(data["profit"], 2),
            "trades":   data["trades"],
            "win_rate": round((data["wins"] / data["trades"]) * 100, 1)
        }
        for month, data in monthly_data.items()
    ]


@app.get("/analytics/sessions")
async def get_session_analysis(
    current_user=Depends(require_tier("monthly")),
    db: Session = Depends(get_db),
    account_id: Optional[str] = Query(None)
):

    all_account_ids = [a.id for a in db.query(Account).filter(Account.user_id == current_user["user_id"]).all()]
    filter_ids = [account_id] if account_id and account_id in all_account_ids else all_account_ids
    trades = db.query(Trade).filter(Trade.account_id.in_(filter_ids)).all()

    sessions = {
        "Asian":    {"start": 0,  "end": 9,  "trades": 0, "wins": 0, "profit": 0.0},
        "London":   {"start": 7,  "end": 16, "trades": 0, "wins": 0, "profit": 0.0},
        "New York": {"start": 12, "end": 21, "trades": 0, "wins": 0, "profit": 0.0},
        "Pacific":  {"start": 21, "end": 24, "trades": 0, "wins": 0, "profit": 0.0},
    }

    for trade in trades:
        hour = trade.created_at.hour
        for name, s in sessions.items():
            if s["start"] <= hour < s["end"]:
                s["trades"] += 1
                s["profit"] += trade.profit
                if trade.profit > 0:
                    s["wins"] += 1

    return [
        {
            "session":  name,
            "trades":   s["trades"],
            "wins":     s["wins"],
            "losses":   s["trades"] - s["wins"],
            "profit":   round(s["profit"], 2),
            "win_rate": round((s["wins"] / s["trades"]) * 100, 1) if s["trades"] > 0 else 0,
            "hours":    f"{s['start']:02d}:00 - {s['end']:02d}:00 UTC"
        }
        for name, s in sessions.items()
    ]


@app.get("/analytics/streaks")
async def get_streaks(
    current_user=Depends(require_tier("monthly")),
    db: Session = Depends(get_db),
    account_id: Optional[str] = Query(None)
):

    all_account_ids = [a.id for a in db.query(Account).filter(Account.user_id == current_user["user_id"]).all()]
    filter_ids = [account_id] if account_id and account_id in all_account_ids else all_account_ids
    trades = db.query(Trade).filter(Trade.account_id.in_(filter_ids)).order_by(Trade.created_at.asc()).all()

    if not trades:
        return {
            "current_streak": 0, "current_streak_type": "none",
            "best_win_streak": 0, "worst_loss_streak": 0,
            "longest_win_streak": 0, "longest_loss_streak": 0,
            "streak_history": []
        }

    streak_history = []
    current_streak = 1
    current_type   = "win" if trades[0].profit > 0 else "loss"

    for i in range(1, len(trades)):
        trade_type = "win" if trades[i].profit > 0 else "loss"
        if trade_type == current_type:
            current_streak += 1
        else:
            streak_history.append({
                "type": current_type, "length": current_streak,
                "date": trades[i - 1].created_at.date().isoformat()
            })
            current_streak = 1
            current_type   = trade_type

    streak_history.append({
        "type": current_type, "length": current_streak,
        "date": trades[-1].created_at.date().isoformat()
    })

    win_streaks  = [s["length"] for s in streak_history if s["type"] == "win"]
    loss_streaks = [s["length"] for s in streak_history if s["type"] == "loss"]
    last         = streak_history[-1]

    return {
        "current_streak":      last["length"],
        "current_streak_type": last["type"],
        "best_win_streak":     max(win_streaks)  if win_streaks  else 0,
        "worst_loss_streak":   max(loss_streaks) if loss_streaks else 0,
        "longest_win_streak":  max(win_streaks)  if win_streaks  else 0,
        "longest_loss_streak": max(loss_streaks) if loss_streaks else 0,
        "streak_history":      streak_history[-20:]
    }

# ─────────────────────────────────────────
#  RISK / REWARD
# ─────────────────────────────────────────

@app.get("/analytics/risk-reward")
def get_risk_reward(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
    account_id: Optional[str] = Query(None)
):
    all_account_ids = [a.id for a in db.query(Account).filter(Account.user_id == current_user["user_id"]).all()]
    filter_ids = [account_id] if account_id and account_id in all_account_ids else all_account_ids
    trades = db.query(Trade).filter(Trade.account_id.in_(filter_ids)).all()

    per_trade      = []
    planned_ratios = []

    for t in trades:
        entry = {
            "id": t.id, "symbol": t.symbol,
            "profit": t.profit, "planned_rr": None, "realized_rr": None
        }

        if t.stop_loss is not None and t.take_profit is not None:
            risk   = abs(t.open_price - t.stop_loss)
            reward = abs(t.take_profit - t.open_price)
            if risk > 0:
                entry["planned_rr"] = round(reward / risk, 2)
                planned_ratios.append(entry["planned_rr"])

        if t.stop_loss is not None:
            risk     = abs(t.open_price - t.stop_loss)
            realized = abs(t.close_price - t.open_price)
            if risk > 0:
                entry["realized_rr"] = round(realized / risk, 2)

        per_trade.append(entry)

    trades_with_rr   = [t for t in per_trade if t["planned_rr"] is not None]
    avg_planned      = round(sum(planned_ratios) / len(planned_ratios), 2) if planned_ratios else 0
    wins_with_rr     = [t for t in trades_with_rr if t["profit"] > 0]
    win_rate_with_rr = round((len(wins_with_rr) / len(trades_with_rr)) * 100, 1) if trades_with_rr else 0

    return {
        "trades": per_trade,
        "summary": {
            "trades_with_rr_set":   len(trades_with_rr),
            "total_trades":         len(trades),
            "average_planned_rr":   avg_planned,
            "win_rate_on_rr_trades": win_rate_with_rr
        }
    }

# ─────────────────────────────────────────
#  MT5
#  The old /mt5/account and /mt5/sync endpoints were removed: MetaTrader5 only
#  runs on Windows (never on this server), /mt5/account had no authentication,
#  and the Sync Agent + /trades/import flow replaces both.
# ─────────────────────────────────────────


# ─────────────────────────────────────────
#  DERIV SYNC
# ─────────────────────────────────────────

@app.post("/deriv/connect")
@limiter.limit("10/minute")
def connect_deriv(request: Request, payload: dict, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    api_token = (payload.get("api_token") or "").strip()
    if not api_token:
        raise HTTPException(status_code=400, detail="API token is required")
    if len(api_token) > 200:
        raise HTTPException(status_code=400, detail="API token looks invalid")

    new_account = Account(
        id=str(uuid4()),
        user_id=current_user["user_id"],
        broker="Deriv",
        account_number=str(payload.get("account_number", "Deriv Account"))[:100],
        server="", investor_password="",
        platform="deriv",
        api_token=encrypt_secret(api_token)   # encrypted at rest
    )
    db.add(new_account)
    db.commit()
    return {"message": "Deriv account connected", "id": new_account.id}


@app.post("/deriv/sync/{account_id}")
@limiter.limit("6/minute")
async def sync_deriv(request: Request, account_id: str, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    account = db.query(Account).filter(
        Account.id == account_id,
        Account.user_id == current_user["user_id"],
        Account.platform == "deriv"
    ).first()

    if not account or not account.api_token:
        raise HTTPException(status_code=404, detail="Deriv account not found or not connected")

    try:
        deriv_token = decrypt_secret(account.api_token)
    except ValueError:
        raise HTTPException(status_code=400, detail="Stored Deriv token could not be read — reconnect your Deriv account")

    try:
        transactions = await fetch_deriv_trades(deriv_token)
    except HTTPException:
        raise
    except Exception as e:
        print(f"Deriv sync failed: {e}", flush=True)
        raise HTTPException(status_code=500, detail="Deriv sync failed — please try again")

    seen = _existing_tickets(db, account.id)
    new_trades = []
    for t in transactions:
        raw_id = t.get("transaction_id") or t.get("contract_id")
        if not raw_id:
            continue
        ticket = str(raw_id)[:64]
        if ticket in seen:
            continue
        try:
            profit = float(t.get("sell_price", 0)) - float(t.get("buy_price", 0))
            buy_p, sell_p = float(t.get("buy_price", 0)), float(t.get("sell_price", 0))
        except (TypeError, ValueError):
            continue
        seen.add(ticket)

        # Deriv trades are options contracts (rise/fall, touch/no-touch etc),
        # not directional BUY/SELL forex positions — this is an approximation
        # based on outcome, not a literal position direction.
        trade = Trade(
            id=str(uuid4()),
            account_id=account.id,
            symbol=str(t.get("shortcode", t.get("underlying_symbol", "UNKNOWN")))[:32],
            order_type="BUY" if profit >= 0 else "SELL",
            lot_size=1.0,
            open_price=buy_p,
            close_price=sell_p,
            profit=round(profit, 2),
            ticket=ticket,
            created_at=datetime.fromtimestamp(t.get("sell_time", t.get("purchase_time", time.time())))
        )
        new_trades.append(trade)

    imported = _commit_new_trades(db, new_trades)
    return {"status": "success", "imported": imported}


# ─────────────────────────────────────────
#  MT4 REPORT IMPORT
# ─────────────────────────────────────────

MAX_MT4_FILE_BYTES = 5 * 1024 * 1024  # 5 MB

@app.post("/mt4/import")
@limiter.limit("10/minute")
async def import_mt4_report(
    request: Request, file: UploadFile = File(...),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    content = await file.read(MAX_MT4_FILE_BYTES + 1)   # never load more than the cap into memory
    if len(content) > MAX_MT4_FILE_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 5 MB)")
    html_content = content.decode("utf-8", errors="ignore")
    parsed       = parse_mt4_report(html_content)

    if not parsed:
        raise HTTPException(status_code=400, detail="No trades found — check this is a valid MT4 account history report")

    mt4_account = db.query(Account).filter(
        Account.user_id == current_user["user_id"],
        Account.platform == "mt4"
    ).first()

    if not mt4_account:
        mt4_account = Account(
            id=str(uuid4()), user_id=current_user["user_id"],
            broker="MT4 Import", account_number="MT4 Account",
            server="", investor_password="", platform="mt4"
        )
        db.add(mt4_account)
        db.commit()
        db.refresh(mt4_account)

    seen = _existing_tickets(db, mt4_account.id)
    new_trades = []
    for t in parsed:
        ticket = str(t["ticket"])[:64]
        if ticket in seen:
            continue
        seen.add(ticket)
        trade = Trade(
            id=str(uuid4()), account_id=mt4_account.id,
            symbol=str(t["symbol"])[:32], order_type=t["order_type"],
            lot_size=t["lot_size"], open_price=t["open_price"],
            close_price=t["close_price"], profit=t["profit"],
            ticket=ticket, created_at=datetime.fromtimestamp(t["time"])
        )
        new_trades.append(trade)

    imported = _commit_new_trades(db, new_trades)
    return {"status": "success", "imported": imported, "total_parsed": len(parsed)}


# ─────────────────────────────────────────
#  CTRADER (OAuth scaffold)
# ─────────────────────────────────────────

@app.get("/ctrader/connect")
def ctrader_connect_url(current_user=Depends(get_current_user)):
    if not CTRADER_CLIENT_ID:
        raise HTTPException(status_code=503, detail="cTrader integration is not configured yet")
    # `state` is a signed, expiring token — not the raw user id — so a forged
    # callback can't attach someone's cTrader login to another Voyager account
    state = create_state_token("ctrader", {"user_id": current_user["user_id"]})
    return {"authorization_url": build_ctrader_auth_url(state)}


@app.get("/ctrader/callback")
async def ctrader_callback(
    code: Optional[str] = None,
    state: Optional[str] = None,
    db: Session = Depends(get_db)
):
    try:
        user_id = decode_state_token(state or "", "ctrader")["user_id"]
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid or expired authorization state")

    if not code or not db.query(User.id).filter(User.id == user_id).first():
        raise HTTPException(status_code=400, detail="cTrader authorization failed")

    token_data = await exchange_ctrader_code(code)

    if "accessToken" not in token_data:
        raise HTTPException(status_code=400, detail="cTrader authorization failed")

    account = Account(
        id=str(uuid4()), user_id=user_id,
        broker="cTrader", account_number="Pending",
        server="", investor_password="",
        platform="ctrader", api_token=encrypt_secret(token_data["accessToken"])
    )
    db.add(account)
    db.commit()

    return RedirectResponse(
        url=f"{FRONTEND_URL}/dashboard/settings.html?ctrader=connected"
    )

# ─────────────────────────────────────────
#  PUBLIC PRICING (for the dedicated pricing page)
# ─────────────────────────────────────────

@app.get("/public/pricing")
def public_pricing():
    return {
        "lifetime_zar": LIFETIME_PRICE_ZAR,
        "monthly_zar":  MONTHLY_PRICE_ZAR,
    }


# ─────────────────────────────────────────
#  FUNDAMENTALS
# ─────────────────────────────────────────

@app.get("/fundamentals")
async def get_fundamentals(current_user=Depends(get_current_user)):
    country_map = {
        "US": "USD", "XC": "EUR", "GB": "GBP",
        "JP": "JPY", "AU": "AUD", "CA": "CAD",
        "NZ": "NZD", "CH": "CHF", "SA": "ZAR"
    }

    country_codes = ";".join(country_map.keys())
    indicators    = {
        "gdp_growth":   "NY.GDP.MKTP.KD.ZG",
        "inflation":    "FP.CPI.TOTL.ZG",
        "unemployment": "SL.UEM.TOTL.ZS"
    }
    results = {code: {"code": code} for code in country_map.values()}

    async with httpx.AsyncClient() as client:
        for metric, indicator in indicators.items():
            try:
                res  = await client.get(
                    f"https://api.worldbank.org/v2/country/{country_codes}/indicator/{indicator}",
                    params={"format": "json", "mrv": 1, "per_page": 20},
                    timeout=30.0
                )
                data = res.json()
                if isinstance(data, list) and len(data) > 1 and data[1]:
                    for entry in data[1]:
                        country_id = entry["country"]["id"]
                        currency   = country_map.get(country_id)
                        value      = entry["value"]
                        if currency and value is not None:
                            results[currency][metric] = round(value, 2)
            except Exception as e:
                print(f"World Bank fetch failed for {metric}: {str(e)}")

    return list(results.values())


@app.get("/crypto/fundamentals")
async def get_crypto_fundamentals(current_user=Depends(get_current_user)):
    async with httpx.AsyncClient() as client:
        try:
            res = await client.get(
                "https://api.coingecko.com/api/v3/simple/price",
                params={
                    "ids": "bitcoin,ethereum,solana,ripple",
                    "vs_currencies": "usd",
                    "include_24hr_change": "true",
                    "include_market_cap": "true",
                    "include_24hr_vol": "true"
                },
                headers={"accept": "application/json"},
                timeout=30.0
            )
            data = res.json()

            if "status" in data:
                raise HTTPException(status_code=429, detail="Rate limited — try again in a minute")

            NAME_MAP = {
                "bitcoin":  ("BTC", "Bitcoin"),
                "ethereum": ("ETH", "Ethereum"),
                "solana":   ("SOL", "Solana"),
                "ripple":   ("XRP", "Ripple")
            }

            return [
                {
                    "code":       NAME_MAP[coin][0],
                    "name":       NAME_MAP[coin][1],
                    "price":      round(values.get("usd", 0), 2),
                    "change_24h": round(values.get("usd_24h_change", 0), 2),
                    "change_7d":  0,
                    "market_cap": round(values.get("usd_market_cap", 0), 0),
                    "volume_24h": round(values.get("usd_24h_vol", 0), 0),
                    "ath_distance": 0
                }
                for coin, values in data.items()
                if coin in NAME_MAP
            ]
        except HTTPException:
            raise
        except Exception as e:
            print(f"Crypto fetch error: {str(e)}")
            raise HTTPException(status_code=500, detail="Could not load crypto data")


## GET CURRENCY STRENGTH
async def _compute_currency_strength(db: Session):
    currencies = ["USD", "EUR", "GBP", "JPY", "AUD", "CAD", "NZD", "CHF", "ZAR"]

    async with httpx.AsyncClient() as client:
        res = await client.get("https://open.er-api.com/v6/latest/USD", timeout=10.0)

        if not res.text.strip():
            raise Exception("Empty response from exchange rate API")

        data  = res.json()
        rates = data.get("rates", {})
        rates["USD"] = 1.0

        prev_snapshot = _closest_snapshot(db, SNAPSHOT_TARGET_LOOKBACK)

        db.add(CurrencySnapshot(id=str(uuid4()), rates=rates))
        db.commit()

        if not prev_snapshot:
            return None  # not enough history yet — caller decides fallback

        scores     = {c: 0.0 for c in currencies}
        pair_count = {c: 0 for c in currencies}
        prev_rates = prev_snapshot.rates

        for base in currencies:
            if base not in rates or base not in prev_rates:
                continue
            for target in currencies:
                if base == target:
                    continue
                if target not in rates or target not in prev_rates:
                    continue

                now_cross  = rates[target]     / rates[base]
                prev_cross = prev_rates[target] / prev_rates[base]

                if prev_cross == 0:
                    continue

                pct_change = ((now_cross - prev_cross) / prev_cross) * 100
                scores[base]     += pct_change
                pair_count[base] += 1

        avg_scores = {
            c: round(scores[c] / pair_count[c], 4) if pair_count[c] else 0
            for c in currencies
        }

        max_abs = max(abs(v) for v in avg_scores.values()) or 1

        return [
            {
                "code":  code,
                "score": round((avg_scores[code] / max_abs) * 100, 1),
                "raw":   avg_scores[code],
                "trend": "bullish" if avg_scores[code] > 0.01 else "bearish" if avg_scores[code] < -0.01 else "neutral"
            }
            for code in currencies
        ]



@app.get("/currency/strength")
async def get_currency_strength(current_user=Depends(require_tier("monthly")), db: Session = Depends(get_db)):
    try:
        result = await _compute_currency_strength(db)

        if result is None:
            if currency_strength_last_good["data"]:
                return currency_strength_last_good["data"]
            return [{"code": c, "score": 0, "raw": 0, "trend": "neutral"} for c in ["USD","EUR","GBP","JPY","AUD","CAD","NZD","CHF","ZAR"]]

        currency_strength_last_good["data"] = result
        save_persistent_cache("currency_strength", result)
        return result

    except Exception as e:
        print(f"Currency strength error: {str(e)}")
        if currency_strength_last_good["data"]:
            return currency_strength_last_good["data"]
        raise HTTPException(status_code=500, detail="Could not load currency strength")


# ─────────────────────────────────────────
#  ASSET SCORECARD (Enhanced Edge Finder)
# ─────────────────────────────────────────

scorecard_cache = {}
SCORECARD_CACHE_TTL = 3600  # 1 hour


@app.get("/fundamentals/scorecard")
async def get_scorecard(
    asset: str = Query("USD"),
    current_user=Depends(get_current_user)
):
    """
    Returns a full scorecard for a given currency or metal.
    Sections: growth, inflation, jobs, cot, overall.
    """
    now     = time.time()
    cachekey = f"scorecard_{asset}"

    cached = scorecard_cache.get(cachekey)
    if cached and (now - cached["timestamp"]) < SCORECARD_CACHE_TTL:
        return cached["data"]

    # ── Pull economic calendar events ────────────────────────────────
    # Reuse existing calendar cache if warm
    cal_events = economic_calendar_cache.get("data") or []

    def find_event(keywords: list, country: str):
        """Find most recent released event matching keywords for a country."""
        for ev in sorted(cal_events, key=lambda e: e.get("date",""), reverse=True):
            if ev.get("country") != country:
                continue
            title = ev.get("event","").lower()
            if any(k.lower() in title for k in keywords):
                actual   = ev.get("actual","")
                forecast = ev.get("forecast","")
                if actual and actual not in ("", "—"):
                    return {
                        "actual":   actual,
                        "forecast": forecast,
                        "surprise": _calc_surprise(actual, forecast)
                    }
        return {"actual": "—", "forecast": "—", "surprise": None}

    def _calc_surprise(actual_str, forecast_str):
        try:
            a = float(str(actual_str).replace("%","").replace("K","000").replace("M","000000").replace("k","000").strip())
            f = float(str(forecast_str).replace("%","").replace("K","000").replace("M","000000").replace("k","000").strip())
            diff = round(a - f, 2)
            return diff
        except Exception:
            return None

    def bias_from_surprise(surprise, invert=False):
        """Convert a surprise value to bullish/bearish/neutral."""
        if surprise is None:
            return "neutral"
        threshold = 0
        if invert:
            return "bearish" if surprise > threshold else "bullish" if surprise < threshold else "neutral"
        return "bullish" if surprise > threshold else "bearish" if surprise < threshold else "neutral"

    METALS = {"XAU", "XAG", "XPT", "XCU"}
    is_metal = asset in METALS

    # ── Sections ─────────────────────────────────────────────────────

    if is_metal:
        # Metals use commodity-specific logic
        result = await _build_metal_scorecard(asset, cal_events, find_event, _calc_surprise, bias_from_surprise)
    else:
        country = asset  # calendar uses currency code as country

        # Growth bias
        gdp_ev  = find_event(["GDP"], country)
        mfg_ev  = find_event(["Manufacturing PMI", "ISM Manufacturing"], country)
        svc_ev  = find_event(["Services PMI", "ISM Services", "ISM Non-Manufacturing"], country)
        ret_ev  = find_event(["Retail Sales"], country)
        conf_ev = find_event(["Consumer Confidence", "Consumer Sentiment"], country)

        growth_items = [
            {"label": "GDP Growth",         "data": gdp_ev,  "bias": bias_from_surprise(gdp_ev["surprise"])},
            {"label": "Manufacturing PMI",   "data": mfg_ev,  "bias": bias_from_surprise(mfg_ev["surprise"])},
            {"label": "Services PMI",        "data": svc_ev,  "bias": bias_from_surprise(svc_ev["surprise"])},
            {"label": "Retail Sales MoM",    "data": ret_ev,  "bias": bias_from_surprise(ret_ev["surprise"])},
            {"label": "Consumer Confidence", "data": conf_ev, "bias": bias_from_surprise(conf_ev["surprise"])},
        ]
        growth_score = _section_score(growth_items)

        # Inflation bias
        cpi_ev = find_event(["CPI", "Consumer Price Index"], country)
        ppi_ev = find_event(["PPI", "Producer Price"], country)
        pce_ev = find_event(["PCE"], country)

        inflation_items = [
            {"label": "CPI YoY",  "data": cpi_ev, "bias": bias_from_surprise(cpi_ev["surprise"])},
            {"label": "PPI YoY",  "data": ppi_ev, "bias": bias_from_surprise(ppi_ev["surprise"])},
            {"label": "PCE YoY",  "data": pce_ev, "bias": bias_from_surprise(pce_ev["surprise"])},
        ]
        inflation_score = _section_score(inflation_items)

        # Jobs bias
        nfp_ev    = find_event(["Non-Farm Payroll", "Employment Change", "NFP"], country)
        unemp_ev  = find_event(["Unemployment Rate"], country)
        claims_ev = find_event(["Jobless Claims", "Unemployment Claims"], country)
        adp_ev    = find_event(["ADP"], country)

        jobs_items = [
            {"label": "Employment",      "data": nfp_ev,   "bias": bias_from_surprise(nfp_ev["surprise"])},
            {"label": "Unemployment %",  "data": unemp_ev, "bias": bias_from_surprise(unemp_ev["surprise"], invert=True)},
            {"label": "Jobless Claims",  "data": claims_ev,"bias": bias_from_surprise(claims_ev["surprise"], invert=True)},
            {"label": "ADP Employment",  "data": adp_ev,   "bias": bias_from_surprise(adp_ev["surprise"])},
        ]
        jobs_score = _section_score(jobs_items)

        # COT bias (from DB if available)
        cot_data = await _get_cot_bias(asset)

        # Macro score from existing matrix
        macro_score = await _get_macro_score(asset)

        # Composite score
        weights = {
            "growth":    0.30,
            "inflation": 0.25,
            "jobs":      0.25,
            "cot":       0.20,
        }

        composite = round(
            growth_score    * weights["growth"]    +
            inflation_score * weights["inflation"] +
            jobs_score      * weights["jobs"]      +
            (cot_data.get("score", 0) or 0) * weights["cot"],
            2
        )

        # Overall bias label
        overall_bias = (
            "Very Bullish"  if composite >= 0.6  else
            "Bullish"       if composite >= 0.2  else
            "Very Bearish"  if composite <= -0.6 else
            "Bearish"       if composite <= -0.2 else
            "Neutral"
        )

        result = {
            "asset":        asset,
            "composite":    composite,
            "overall_bias": overall_bias,
            "macro_score":  macro_score,
            "sections": {
                "growth": {
                    "bias":  _section_bias(growth_score),
                    "score": growth_score,
                    "items": growth_items
                },
                "inflation": {
                    "bias":  _section_bias(inflation_score),
                    "score": inflation_score,
                    "items": inflation_items
                },
                "jobs": {
                    "bias":  _section_bias(jobs_score),
                    "score": jobs_score,
                    "items": jobs_items
                },
                "cot": cot_data
            }
        }

    scorecard_cache[cachekey] = {"data": result, "timestamp": now}
    return result


def _section_score(items: list) -> float:
    """Convert list of bias items to a score between -1 and +1."""
    mapping = {"bullish": 1, "neutral": 0, "bearish": -1}
    scores  = [mapping.get(i["bias"], 0) for i in items if i["data"]["actual"] != "—"]
    return round(sum(scores) / len(scores), 2) if scores else 0.0


def _section_bias(score: float) -> str:
    if score >= 0.5:  return "Very Bullish"
    if score >= 0.1:  return "Bullish"
    if score <= -0.5: return "Very Bearish"
    if score <= -0.1: return "Bearish"
    return "Neutral"


# COT DATA
async def _get_cot_bias(currency: str) -> dict:
    """Pull latest COT positioning from DB."""
    db = SessionLocal()
    try:
        rows = (
            db.query(COTPosition)
            .filter(COTPosition.currency == currency)
            .order_by(COTPosition.report_date.desc())
            .limit(2)
            .all()
        )
        if not rows:
            return {"has_data": False, "score": 0}

        current  = rows[0]
        previous = rows[1] if len(rows) > 1 else None

        net      = current.net_position
        oi       = current.open_interest or 1
        long_pct = round((current.large_spec_long  / oi) * 100, 1)
        short_pct= round((current.large_spec_short / oi) * 100, 1)
        change   = round(net - previous.net_position, 0) if previous else 0

        # Score: positive net = bullish, scaled to -1..+1
        score = max(-1, min(1, net / max(oi * 0.1, 1)))

        return {
            "has_data":    True,
            "net_position":net,
            "long_pct":    long_pct,
            "short_pct":   short_pct,
            "change":      change,
            "bias":        "bullish" if net > 0 else "bearish" if net < 0 else "neutral",
            "score":       round(score, 2)
        }
    except Exception as e:
        print(f"COT bias error: {e}")
        return {"has_data": False, "score": 0}
    finally:
        db.close()


async def _get_macro_score(currency: str) -> float:
    """Pull overall macro score from existing macro matrix cache."""
    try:
        matrix = macro_matrix_cache.get("data")
        if not matrix:
            # don't re-trigger full matrix build — just return 0 if not cached
            return 0
        row = next((r for r in matrix["rows"] if r["currency"] == currency), None)
        return row["overall_score"] if row else 0
    except Exception:
        return 0


async def _build_metal_scorecard(asset, cal_events, find_event, _calc_surprise, bias_from_surprise) -> dict:
    METAL_NAMES = {
        "XAU": "Gold",
        "XAG": "Silver",
        "XPT": "Platinum",
        "XCU": "Copper"
    }

    METAL_DRIVERS = {
        "XAU": ["Risk sentiment", "USD strength", "Inflation hedge", "Central bank buying"],
        "XAG": ["Industrial demand", "USD strength", "Inflation hedge", "Solar/EV demand"],
        "XPT": ["Auto catalysts", "Mining supply", "Industrial demand", "USD strength"],
        "XCU": ["China PMI", "Construction", "EV demand", "Mining supply"]
    }

    # safe cache access — don't crash if matrix hasn't been fetched yet
    matrix_data = macro_matrix_cache.get("data") or {}
    usd_rates   = matrix_data.get("rows", [])
    usd_row     = next((r for r in usd_rates if r["currency"] == "USD"), {})
    usd_rate    = usd_row.get("rate") or 0

    usd_cpi  = find_event(["CPI", "Consumer Price Index"], "USD")
    usd_nfp  = find_event(["Non-Farm Payroll", "NFP", "Employment Change"], "USD")
    usd_mfg  = find_event(["Manufacturing PMI", "ISM Manufacturing"], "USD")
    china_pmi= find_event(["Manufacturing PMI"], "CNY") if asset in ("XCU", "XPT") else {"actual":"—","forecast":"—","surprise":None}

    cpi_surprise = usd_cpi.get("surprise")
    cpi_bias     = "bullish" if (cpi_surprise or 0) > 0 else "bearish" if (cpi_surprise or 0) < 0 else "neutral"
    rate_bias    = "bearish" if usd_rate >= 4 else "neutral" if usd_rate >= 2 else "bullish"
    nfp_surprise = usd_nfp.get("surprise")
    nfp_bias     = "bearish" if (nfp_surprise or 0) > 0 else "bullish" if (nfp_surprise or 0) < 0 else "neutral"
    pmi_bias     = bias_from_surprise(china_pmi.get("surprise"))
    mfg_bias     = bias_from_surprise(usd_mfg.get("surprise"))

    if asset == "XAU":
        items = [
            {"label": "CPI Surprise (inflation hedge)", "data": usd_cpi,  "bias": cpi_bias},
            {"label": "USD Rate (opportunity cost)",    "data": {"actual": f"{usd_rate}%" if usd_rate else "—", "forecast": "—", "surprise": None}, "bias": rate_bias},
            {"label": "NFP (risk-off demand)",          "data": usd_nfp,  "bias": nfp_bias},
            {"label": "US Manufacturing PMI",           "data": usd_mfg,  "bias": mfg_bias},
        ]
    elif asset == "XAG":
        items = [
            {"label": "CPI Surprise (inflation hedge)", "data": usd_cpi,  "bias": cpi_bias},
            {"label": "USD Rate (opportunity cost)",    "data": {"actual": f"{usd_rate}%" if usd_rate else "—", "forecast": "—", "surprise": None}, "bias": rate_bias},
            {"label": "US Manufacturing PMI",           "data": usd_mfg,  "bias": mfg_bias},
            {"label": "NFP (industrial demand proxy)",  "data": usd_nfp,  "bias": nfp_bias},
        ]
    elif asset == "XPT":
        items = [
            {"label": "US Manufacturing PMI (auto)",    "data": usd_mfg,   "bias": mfg_bias},
            {"label": "China Manufacturing PMI",        "data": china_pmi, "bias": pmi_bias},
            {"label": "USD Rate (opportunity cost)",    "data": {"actual": f"{usd_rate}%" if usd_rate else "—", "forecast": "—", "surprise": None}, "bias": rate_bias},
            {"label": "CPI Surprise",                   "data": usd_cpi,   "bias": cpi_bias},
        ]
    else:  # XCU
        items = [
            {"label": "China Manufacturing PMI",        "data": china_pmi, "bias": pmi_bias},
            {"label": "US Manufacturing PMI",           "data": usd_mfg,   "bias": mfg_bias},
            {"label": "USD Rate (demand impact)",       "data": {"actual": f"{usd_rate}%" if usd_rate else "—", "forecast": "—", "surprise": None}, "bias": rate_bias},
            {"label": "NFP (construction demand)",      "data": usd_nfp,   "bias": nfp_bias},
        ]

    score        = _section_score(items)
    overall_bias = _section_bias(score)

    return {
        "asset":        asset,
        "name":         METAL_NAMES.get(asset, asset),
        "composite":    score,
        "overall_bias": overall_bias,
        "drivers":      METAL_DRIVERS.get(asset, []),
        "macro_score":  score,
        "sections": {
            "growth":    {"bias": overall_bias, "score": score, "items": items},
            "inflation": {"bias": cpi_bias,     "score": round((1 if cpi_bias=="bullish" else -1 if cpi_bias=="bearish" else 0), 2), "items": [{"label":"CPI","data":usd_cpi,"bias":cpi_bias}]},
            "jobs":      {"bias": nfp_bias,     "score": round((1 if nfp_bias=="bullish" else -1 if nfp_bias=="bearish" else 0), 2), "items": [{"label":"NFP","data":usd_nfp,"bias":nfp_bias}]},
            "cot":       {"has_data": False, "score": 0}
        }
    }


# ─────────────────────────────────────────
#  ECONOMIC CALENDAR HELPERS (shared by AI insight + public demo)
# ─────────────────────────────────────────

def _parse_cal_value(raw):
    if raw is None or str(raw).strip() == "":
        return None
    m = re.match(r"^(-?[\d,.]+)\s*([%KMBkmb]?)$", str(raw).strip())
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


def _calendar_scores(events, countries):
    """Per-country surprise score from released events (same maths the heatmap page uses)."""
    sums   = {c: 0.0 for c in countries}
    counts = {c: 0   for c in countries}

    for ev in events:
        country = ev.get("country")
        if country not in sums:
            continue
        actual   = _parse_cal_value(ev.get("actual"))
        forecast = _parse_cal_value(ev.get("forecast"))
        if actual is None or forecast is None:
            continue

        weight  = 2 if ev.get("impact") == "high" else 1
        base    = abs(forecast) or 1
        dev     = ((actual - forecast) / base) * 100
        clamped = max(-10, min(10, dev))

        sums[country]   += clamped * weight
        counts[country] += weight

    return {c: round(sums[c] / (counts[c] or 1), 2) for c in countries}


def _is_upcoming(date_str) -> bool:
    try:
        d = datetime.fromisoformat(str(date_str).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d > datetime.now(timezone.utc)
    except Exception:
        return False


# ─────────────────────────────────────────
#  AI ENDPOINTS
#  (The old open POST /ai/insight that forwarded ANY prompt to Groq was removed.
#   Prompts are now built server-side from data we already hold.)
# ─────────────────────────────────────────

@app.get("/ai/market-insight")
@limiter.limit("20/hour")
async def ai_market_insight(request: Request, current_user=Depends(get_current_user)):
    events = economic_calendar_cache.get("data") or []
    if not events:
        raise HTTPException(status_code=503, detail="Calendar data is still loading — try again in a moment")

    countries = ["USD", "EUR", "GBP", "JPY", "AUD", "CAD", "NZD", "CHF"]
    scores    = _calendar_scores(events, countries)

    released = [e for e in events if _parse_cal_value(e.get("actual")) is not None]
    upcoming = [e for e in events if _is_upcoming(e.get("date"))]

    released_summary = "; ".join(
        f"{e.get('country')} {e.get('event')}: actual={e.get('actual')} forecast={e.get('forecast') or '—'}"
        for e in released[-10:]
    )
    upcoming_summary = "; ".join(
        f"{e.get('country')} {e.get('event')} ({e.get('impact')}) on {str(e.get('date'))[:10]}"
        for e in upcoming[:8]
    )
    scores_summary = ", ".join(f"{k}:{'+' if v > 0 else ''}{v}" for k, v in scores.items())

    prompt = (
        "You are a senior FX macro analyst. Based on REAL economic calendar data below, "
        "write a concise 3-sentence market insight (80-120 words):\n"
        "1. What recent real data releases tell us about currency strength\n"
        "2. Key upcoming high-impact events traders should watch this week\n"
        "3. One actionable bias or pair to watch\n\n"
        f"Recently released: {released_summary or 'limited recent data'}\n"
        f"Upcoming this week: {upcoming_summary or 'no major events scheduled'}\n"
        f"Country scores (higher = more bullish): {scores_summary}\n\n"
        "Professional, direct tone. No bullet points, no headers, plain paragraph only."
    )

    cached = get_cached_response(prompt)
    if cached:
        return {"text": cached, "cached": True}

    out = await _groq_chat(prompt, 600)
    set_cached_response(prompt, out)
    return {"text": out, "cached": False}


@app.get("/ai/trade-insights")
@limiter.limit("20/hour")
async def ai_trade_insights(request: Request, current_user=Depends(require_tier("lifetime")), db: Session = Depends(get_db)):

    account_ids = [a.id for a in db.query(Account).filter(Account.user_id == current_user["user_id"]).all()]
    trades      = db.query(Trade).filter(Trade.account_id.in_(account_ids)).all() if account_ids else []

    if not trades:
        raise HTTPException(status_code=404, detail="No trades found")

    symbol_stats = {}
    day_stats    = {}

    for trade in trades:
        if trade.symbol not in symbol_stats:
            symbol_stats[trade.symbol] = {"trades": 0, "wins": 0, "profit": 0.0}
        symbol_stats[trade.symbol]["trades"] += 1
        symbol_stats[trade.symbol]["profit"] += trade.profit
        if trade.profit > 0:
            symbol_stats[trade.symbol]["wins"] += 1

        day = trade.created_at.strftime("%A")
        if day not in day_stats:
            day_stats[day] = {"trades": 0, "wins": 0, "profit": 0.0}
        day_stats[day]["trades"] += 1
        day_stats[day]["profit"] += trade.profit
        if trade.profit > 0:
            day_stats[day]["wins"] += 1

    total_trades = len(trades)
    total_profit = round(sum(t.profit for t in trades), 2)
    win_rate     = round(len([t for t in trades if t.profit > 0]) / total_trades * 100, 1)

    symbol_summary = "; ".join([
        f"{s}: {v['trades']} trades, {round(v['wins']/v['trades']*100,1)}% WR, ${round(v['profit'],2)} PL"
        for s, v in sorted(symbol_stats.items(), key=lambda x: x[1]['profit'], reverse=True)[:8]
    ])

    day_summary = "; ".join([
        f"{d}: {v['trades']} trades, {round(v['wins']/v['trades']*100,1)}% WR, ${round(v['profit'],2)}"
        for d, v in day_stats.items()
    ])

    prompt = (
        "You are an expert trading coach. Give specific actionable insights based on this data. "
        f"Total trades: {total_trades}, Total profit: ${total_profit}, Win rate: {win_rate}%. "
        f"By symbol: {symbol_summary}. By day: {day_summary}. "
        "Return exactly 6 insights as a JSON array with no markdown, no preamble: "
        '[{"title": "Short title", "detail": "2-3 sentences with specific numbers", '
        '"type": "strength or weakness or opportunity or warning"}]. '
        "Return ONLY the JSON array."
    )

    summary = {
        "total_trades": total_trades,
        "total_profit": total_profit,
        "win_rate":     win_rate
    }

    cached = get_cached_response(prompt)
    if cached:
        try:
            clean = cached.replace("```json", "").replace("```", "").strip()
            return {"insights": json.loads(clean), "summary": summary, "cached": True}
        except ValueError:
            pass  # bad cache entry — fall through and regenerate

    try:
        raw      = await _groq_chat(prompt, 1500)
        clean    = raw.replace("```json", "").replace("```", "").strip()
        insights = json.loads(clean)

        set_cached_response(prompt, raw)

        return {"insights": insights, "summary": summary, "cached": False}

    except json.JSONDecodeError as e:
        print(f"JSON parse error: {str(e)}", flush=True)
        raise HTTPException(status_code=502, detail="Could not parse the AI response — try again")
    except HTTPException:
        raise
    except Exception as e:
        print(f"Trade insights error: {type(e).__name__}: {str(e)}", flush=True)
        raise HTTPException(status_code=500, detail="AI analysis failed — try again")

# ── Economic calendar cache ──────────────────────────────────────────

economic_calendar_cache = {"data": None, "timestamp": 0}
ECONOMIC_CACHE_TTL = 3 * 3600       # 3 hours — reduces shared-IP rate-limit pressure
ECONOMIC_STALE_MAX_AGE = 24 * 3600

usd_actuals_cache = {"data": None, "timestamp": 0}
USD_ACTUALS_CACHE_TTL = 6 * 3600  # 6 hours — FRED data doesn't change intraday

async def get_cached_usd_actuals():
    now = time.time()
    if usd_actuals_cache["data"] and (now - usd_actuals_cache["timestamp"]) < USD_ACTUALS_CACHE_TTL:
        return usd_actuals_cache["data"]
    data = await fetch_usd_actuals()
    usd_actuals_cache["data"] = data
    usd_actuals_cache["timestamp"] = now
    return data


async def _fetch_calendar_once(client, url, headers):
    res = await client.get(url, timeout=15.0, headers=headers)

    if res.status_code == 429:
        return None, "rate_limited"
    if res.status_code != 200:
        print(f"Calendar fetch non-200: status={res.status_code}, body preview={res.text[:200]}")
        return None, "bad_status"
    if not res.text.strip():
        print("Calendar fetch empty body")
        return None, "empty_body"

    data = res.json()
    if not isinstance(data, list):
        print(f"Calendar fetch unexpected shape: {type(data)}")
        return None, "bad_shape"

    return data, None


@app.get("/economic/calendar")
async def get_economic_calendar(current_user=Depends(get_current_user)):

    now = time.time()

    if economic_calendar_cache["data"] and (now - economic_calendar_cache["timestamp"]) < ECONOMIC_CACHE_TTL:
        print("Economic calendar cache hit")
        return economic_calendar_cache["data"]

    # ForexFactory deprecated lastweek/nextweek and rate-limits weekly
    # calendar downloads per IP — only fetch what's still supported,
    # once per cycle, with a single short retry on 429.
    url = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
    majors = {"USD", "EUR", "GBP", "JPY", "AUD", "CAD", "NZD", "CHF", "ZAR"}

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
    }

    events = []

    async with httpx.AsyncClient() as client:
        try:
            events, reason = await _fetch_calendar_once(client, url, headers)

            retry_delays = [5, 15, 30]
            for delay in retry_delays:
                if events is not None or reason != "rate_limited":
                    break
                print(f"Calendar fetch rate-limited (429) — retrying in {delay}s")
                await asyncio.sleep(delay)
                events, reason = await _fetch_calendar_once(client, url, headers)

            if events is None:
                print(f"Calendar fetch failed after all retries: {reason}")
                events = []

        except Exception as e:
            print(f"Calendar fetch failed: {str(e)}")
            events = []

    if not events:
        if economic_calendar_cache["data"] and (now - economic_calendar_cache["timestamp"]) < ECONOMIC_STALE_MAX_AGE:
            print("Fetch failed — serving stale cached data")
            return economic_calendar_cache["data"]
        print("Fetch failed and no usable cache — returning empty list")
        return []

    usd_actuals = await get_cached_usd_actuals()

    cleaned = []
    seen    = set()

    for e in events:
        country = e.get("country", "")
        impact  = e.get("impact", "")

        if country not in majors:
            continue
        if impact not in ("High", "Medium"):
            continue

        key = (e.get("title", ""), country, e.get("date", ""))
        if key in seen:
            continue
        seen.add(key)

        actual_value = e.get("actual", "") or ""

        # Backfill USD actuals from FRED when the free calendar leaves it blank
        if country == "USD" and not actual_value:
            metric_key = match_event_to_metric(e.get("title", ""))
            if metric_key and usd_actuals.get(metric_key):
                metric = usd_actuals[metric_key]
                event_date = e.get("date", "")[:10]
                # only backfill if the FRED data point is from on/around this event's date,
                # so we don't attach a stale reading to the wrong release
                if metric["date"][:7] == event_date[:7]:  # same year-month
                    actual_value = f"{metric['value']}{metric['unit']}"

        cleaned.append({
            "event":    e.get("title", ""),
            "country":  country,
            "impact":   impact.lower(),
            "actual":   actual_value,
            "forecast": e.get("forecast", "") or "",
            "previous": e.get("previous", "") or "",
            "date":     e.get("date", "")
        })

    cleaned.sort(key=lambda x: x["date"])

    economic_calendar_cache["data"]      = cleaned
    economic_calendar_cache["timestamp"] = now
    save_persistent_cache("economic_calendar", cleaned)

    return cleaned

# ─────────────────────────────────────────
#  GOALS
# ─────────────────────────────────────────

@app.post("/goals")
def set_goal(
    goal: GoalCreate,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    month = datetime.utcnow().strftime("%Y-%m")

    existing = db.query(Goal).filter(
        Goal.user_id == current_user["user_id"],
        Goal.month == month
    ).first()

    if existing:
        existing.target_profit = goal.target_profit
        existing.target_trades = goal.target_trades
        db.commit()
        return {"message": "Goal updated"}

    new_goal = Goal(
        id=str(uuid.uuid4()),
        user_id=current_user["user_id"],
        month=month,
        target_profit=goal.target_profit,
        target_trades=goal.target_trades
    )
    db.add(new_goal)
    db.commit()
    return {"message": "Goal set"}


@app.get("/goals/current")
def get_current_goal(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    now   = datetime.utcnow()
    month = now.strftime("%Y-%m")

    goal = db.query(Goal).filter(
        Goal.user_id == current_user["user_id"],
        Goal.month == month
    ).first()

    account_ids = [
        a.id for a in
        db.query(Account).filter(Account.user_id == current_user["user_id"]).all()
    ]
    trades = db.query(Trade).filter(Trade.account_id.in_(account_ids)).all()

    month_trades  = [t for t in trades if t.created_at.strftime("%Y-%m") == month]
    actual_profit = round(sum(t.profit for t in month_trades), 2)
    actual_trades = len(month_trades)
    wins          = len([t for t in month_trades if t.profit > 0])
    actual_win_rate = round((wins / actual_trades) * 100, 1) if actual_trades > 0 else 0

    days_in_month = calendar.monthrange(now.year, now.month)[1]
    day_of_month  = now.day
    days_remaining = days_in_month - day_of_month

    if not goal:
        return {
            "has_goal":        False,
            "month":           month,
            "actual_profit":   actual_profit,
            "actual_trades":   actual_trades,
            "actual_win_rate": actual_win_rate,
            "days_remaining":  days_remaining
        }

    progress_pct = round((actual_profit / goal.target_profit) * 100, 1) if goal.target_profit > 0 else 0
    trades_progress_pct = (
        round((actual_trades / goal.target_trades) * 100, 1)
        if goal.target_trades else None
    )

    expected_pace = (day_of_month / days_in_month) * 100

    return {
        "has_goal":            True,
        "month":               month,
        "target_profit":       goal.target_profit,
        "target_trades":       goal.target_trades,
        "actual_profit":       actual_profit,
        "actual_trades":       actual_trades,
        "actual_win_rate":     actual_win_rate,
        "progress_pct":        progress_pct,
        "trades_progress_pct": trades_progress_pct,
        "days_remaining":      days_remaining,
        "on_track":            progress_pct >= expected_pace
    }


@app.get("/goals/history")
def get_goal_history(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    goals = db.query(Goal).filter(
        Goal.user_id == current_user["user_id"]
    ).order_by(Goal.month.desc()).all()

    account_ids = [
        a.id for a in
        db.query(Account).filter(Account.user_id == current_user["user_id"]).all()
    ]
    trades = db.query(Trade).filter(Trade.account_id.in_(account_ids)).all()

    results = []
    for g in goals:
        month_trades  = [t for t in trades if t.created_at.strftime("%Y-%m") == g.month]
        actual_profit = round(sum(t.profit for t in month_trades), 2)

        results.append({
            "month":         g.month,
            "target_profit": g.target_profit,
            "actual_profit": actual_profit,
            "achieved":      actual_profit >= g.target_profit,
            "progress_pct":  round((actual_profit / g.target_profit) * 100, 1) if g.target_profit > 0 else 0
        })

    return results

#__--
#Correlation cache — Frankfurter-based (Stooq blocked Render's IP)
#_____
correlation_cache    = {}
CORRELATION_CACHE_TTL = 21600  # 6 hours — daily data doesn't need refreshing often

def pearson_correlation(x, y):
    n = len(x)
    if n == 0:
        return 0
    mean_x = sum(x) / n
    mean_y = sum(y) / n
    cov    = sum((x[i] - mean_x) * (y[i] - mean_y) for i in range(n))
    std_x  = (sum((xi - mean_x) ** 2 for xi in x)) ** 0.5
    std_y  = (sum((yi - mean_y) ** 2 for yi in y)) ** 0.5
    if std_x == 0 or std_y == 0:
        return 0
    return cov / (std_x * std_y)

@app.get("/correlation/matrix")
async def get_correlation_matrix(
    current_user=Depends(require_tier("monthly")),
    days: int = Query(30, ge=10, le=90)
):

    print(f"=== Correlation matrix endpoint hit, days={days} ===", flush=True)

    cached = correlation_cache.get(days)
    if cached and (time.time() - cached["timestamp"]) < CORRELATION_CACHE_TTL:
        print("Correlation cache hit", flush=True)
        return cached["data"]

    end_date   = datetime.utcnow().date()
    # buffer for weekends/holidays — fetch extra days to guarantee enough trading days
    fetch_days = days + 20
    start_date = end_date - timedelta(days=fetch_days)
    targets    = "EUR,GBP,JPY,CHF,AUD,CAD,NZD,ZAR"

    try:
        async with httpx.AsyncClient(follow_redirects=True) as client:
            res = await client.get(
                f"https://api.frankfurter.app/{start_date.isoformat()}..{end_date.isoformat()}",
                params={"from": "USD", "to": targets},
                timeout=20.0
            )

            if res.status_code != 200:
                print(f"Frankfurter non-200: status={res.status_code}, body={res.text[:200]}", flush=True)
                raise HTTPException(status_code=500, detail="Could not fetch historical price data")

            data        = res.json()
            daily_rates = data.get("rates", {})

        if not daily_rates:
            raise HTTPException(status_code=500, detail="Could not fetch historical price data")

        # take last `days` trading days worth of data
        sorted_dates = sorted(daily_rates.keys())[-days:]

        pair_series = {
            "EURUSD": [], "GBPUSD": [], "USDJPY": [], "USDCHF": [],
            "AUDUSD": [], "USDCAD": [], "NZDUSD": [], "EURGBP": [],
            "EURJPY": [], "GBPJPY": [], "USDZAR":[]
        }

        for d in sorted_dates:
            r = daily_rates[d]
            if not all(c in r for c in ["EUR", "GBP", "JPY", "CHF", "AUD", "CAD", "NZD", "ZAR"]):
                continue

            eurusd = 1 / r["EUR"]
            gbpusd = 1 / r["GBP"]
            usdjpy = r["JPY"]
            usdchf = r["CHF"]
            audusd = 1 / r["AUD"]
            usdcad = r["CAD"]
            nzdusd = 1 / r["NZD"]
            usdzar = r["ZAR"]

            pair_series["EURUSD"].append(eurusd)
            pair_series["GBPUSD"].append(gbpusd)
            pair_series["USDJPY"].append(usdjpy)
            pair_series["USDCHF"].append(usdchf)
            pair_series["AUDUSD"].append(audusd)
            pair_series["USDCAD"].append(usdcad)
            pair_series["NZDUSD"].append(nzdusd)
            pair_series["EURGBP"].append(eurusd / gbpusd)
            pair_series["EURJPY"].append(eurusd * usdjpy)
            pair_series["GBPJPY"].append(gbpusd * usdjpy)
            pair_series["USDZAR"].append(usdzar)

        returns = {}
        for pair, series in pair_series.items():
            rets = []
            for i in range(1, len(series)):
                if series[i - 1] != 0:
                    rets.append((series[i] - series[i - 1]) / series[i - 1])
            returns[pair] = rets

        valid_pairs = [p for p in returns if len(returns[p]) >= 10]

        if not valid_pairs:
            print("No valid pairs after processing", flush=True)
            raise HTTPException(status_code=500, detail="Could not fetch historical price data")

        min_len = min(len(returns[p]) for p in valid_pairs)

        matrix = []
        for p1 in valid_pairs:
            row = []
            r1  = returns[p1][-min_len:]
            for p2 in valid_pairs:
                r2   = returns[p2][-min_len:]
                corr = pearson_correlation(r1, r2)
                row.append(round(corr, 2))
            matrix.append(row)

        # ── Single currency correlations ──────────────────────────────
        # For each base currency, compute its correlation with every other
        # major currency using the direct USD-base rates from Frankfurter.

        currency_series = {
            "USD": [], "EUR": [], "GBP": [], "JPY": [],
            "CHF": [], "AUD": [], "CAD": [], "NZD": [],
            "ZAR":[]
        }

        for d in sorted_dates:
            r = daily_rates[d]
            if not all(c in r for c in ["EUR", "GBP", "JPY", "CHF", "AUD", "CAD", "NZD", "ZAR"]):
                continue
            # express each currency vs USD
            currency_series["USD"].append(1.0)
            currency_series["EUR"].append(1 / r["EUR"])
            currency_series["GBP"].append(1 / r["GBP"])
            currency_series["JPY"].append(1 / r["JPY"])
            currency_series["CHF"].append(1 / r["CHF"])
            currency_series["AUD"].append(1 / r["AUD"])
            currency_series["CAD"].append(1 / r["CAD"])
            currency_series["NZD"].append(1 / r["NZD"])
            currency_series["ZAR"].append(1 / r["ZAR"])

        # compute daily returns per currency
        currency_returns = {}
        for ccy, series in currency_series.items():
            rets = []
            for i in range(1, len(series)):
                if series[i - 1] != 0:
                    rets.append((series[i] - series[i - 1]) / series[i - 1])
            currency_returns[ccy] = rets

        currencies = [c for c in currency_returns if len(currency_returns[c]) >= 10]
        ccy_min    = min(len(currency_returns[c]) for c in currencies)

        single_corr = {}
        for base in currencies:
            single_corr[base] = {}
            r1 = currency_returns[base][-ccy_min:]
            for target in currencies:
                if base == target:
                    single_corr[base][target] = 1.0
                    continue
                r2   = currency_returns[target][-ccy_min:]
                corr = pearson_correlation(r1, r2)
                single_corr[base][target] = round(corr, 2)

        result = {
            "pairs":       valid_pairs,
            "matrix":      matrix,
            "single_corr": single_corr,
            "days":        days
        }

        correlation_cache[days] = {
            "data":      result,
            "timestamp": time.time()
        }

        return result

    except HTTPException:
        raise
    except Exception as e:
        print(f"FULL TRACEBACK: {traceback.format_exc()}", flush=True)
        raise HTTPException(status_code=500, detail="Could not calculate correlations")

# ─────────────────────────────────────────
#  WEEKLY CHALLENGES
# ─────────────────────────────────────────

WEEKLY_CHALLENGES = [
    {"rule_type": "no_loss_streak",    "rule_value": 3,    "description": "Don't have a loss streak longer than 3 trades this week."},
    {"rule_type": "journal_every_trade","rule_value": 1.0, "description": "Journal every trade you take this week."},
    {"rule_type": "win_rate",          "rule_value": 55.0, "description": "Finish the week with a win rate above 55%."},
    {"rule_type": "trade_limit",       "rule_value": 10.0, "description": "Take no more than 10 trades this week — quality over quantity."},
    {"rule_type": "profit_target",     "rule_value": 50.0, "description": "Hit at least $50 profit this week."},
]

def _current_week_key():
    now = datetime.utcnow()
    week_num = now.isocalendar()[1]
    return f"{now.year}-W{week_num:02d}"


def _get_or_create_challenge(db: Session, user_id: str) -> UserChallenge:
    week = _current_week_key()
    existing = db.query(UserChallenge).filter(
        UserChallenge.user_id == user_id,
        UserChallenge.week == week
    ).first()

    if existing:
        return existing

    # rotate based on week number so everyone gets the same challenge
    week_num = datetime.utcnow().isocalendar()[1]
    challenge_def = WEEKLY_CHALLENGES[week_num % len(WEEKLY_CHALLENGES)]

    new = UserChallenge(
        id=str(uuid4()),
        user_id=user_id,
        week=week,
        rule_type=challenge_def["rule_type"],
        rule_value=challenge_def["rule_value"],
        description=challenge_def["description"],
        achieved=False
    )
    db.add(new)
    db.commit()
    db.refresh(new)
    return new


def _evaluate_challenge(challenge: UserChallenge, trades, journals) -> bool:
    now    = datetime.utcnow()
    monday = now - timedelta(days=now.weekday())
    monday = monday.replace(hour=0, minute=0, second=0, microsecond=0)

    week_trades  = [t for t in trades  if t.created_at >= monday]
    week_journals = [j for j in journals if hasattr(j, 'created_at') and j.created_at and j.created_at >= monday]

    rule  = challenge.rule_type
    value = challenge.rule_value

    if rule == "no_loss_streak":
        # check max consecutive losses this week
        max_loss = current_loss = 0
        for t in sorted(week_trades, key=lambda x: x.created_at):
            if t.profit < 0:
                current_loss += 1
                max_loss = max(max_loss, current_loss)
            else:
                current_loss = 0
        return max_loss < value

    elif rule == "journal_every_trade":
        if not week_trades:
            return False
        return len(week_journals) >= len(week_trades)

    elif rule == "win_rate":
        if not week_trades:
            return False
        wins = len([t for t in week_trades if t.profit > 0])
        return (wins / len(week_trades)) * 100 >= value

    elif rule == "trade_limit":
        return len(week_trades) <= value

    elif rule == "profit_target":
        return sum(t.profit for t in week_trades) >= value

    return False


@app.get("/challenges/current")
def get_current_challenge(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    user_id = current_user["user_id"]

    account_ids = [a.id for a in db.query(Account).filter(Account.user_id == user_id).all()]
    trades      = db.query(Trade).filter(Trade.account_id.in_(account_ids)).all()
    journals    = db.query(Journal).filter(Journal.user_id == user_id).all()

    challenge = _get_or_create_challenge(db, user_id)
    achieved  = _evaluate_challenge(challenge, trades, journals)

    if achieved and not challenge.achieved:
        challenge.achieved = True
        db.commit()

    now    = datetime.utcnow()
    monday = now - timedelta(days=now.weekday())
    monday = monday.replace(hour=0, minute=0, second=0, microsecond=0)
    week_trades = [t for t in trades if t.created_at >= monday]

    # build progress context
    progress = None
    if challenge.rule_type == "win_rate" and week_trades:
        wins = len([t for t in week_trades if t.profit > 0])
        progress = round((wins / len(week_trades)) * 100, 1)
    elif challenge.rule_type == "profit_target":
        progress = round(sum(t.profit for t in week_trades), 2)
    elif challenge.rule_type == "trade_limit":
        progress = len(week_trades)
    elif challenge.rule_type == "journal_every_trade":
        week_journals = [j for j in journals if hasattr(j, 'created_at') and j.created_at and j.created_at >= monday]
        progress = f"{len(week_journals)}/{len(week_trades)}"
    elif challenge.rule_type == "no_loss_streak":
        max_loss = current_loss = 0
        for t in sorted(week_trades, key=lambda x: x.created_at):
            if t.profit < 0:
                current_loss += 1
                max_loss = max(max_loss, current_loss)
            else:
                current_loss = 0
        progress = max_loss

    days_until_reset = 7 - datetime.utcnow().weekday()

    return {
        "week":             challenge.week,
        "rule_type":        challenge.rule_type,
        "rule_value":       challenge.rule_value,
        "description":      challenge.description,
        "achieved":         achieved,
        "progress":         progress,
        "days_until_reset": days_until_reset,
        "week_trades":      len(week_trades)
    }


@app.get("/challenges/history")
def get_challenge_history(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    challenges = db.query(UserChallenge).filter(
        UserChallenge.user_id == current_user["user_id"]
    ).order_by(UserChallenge.week.desc()).all()

    return [
        {
            "week":        c.week,
            "description": c.description,
            "achieved":    c.achieved
        }
        for c in challenges
    ]

#--------
#  MACRO MATRIX

#  POLICY RATES — hybrid auto + fallback
# Fallback rates for CBs without free machine-readable APIs
# Only needs updating when these CBs actually change rates

policy_rates_cache = {"data": None, "timestamp": 0}
POLICY_RATES_CACHE_TTL = 6 * 3600  # 6 hours

POLICY_RATES_FALLBACK = {
    "JPY": {"rate": 0.50, "stance": "hiking",  "trend": "hiking"},
    "AUD": {"rate": 3.85, "stance": "cutting", "trend": "cutting"},
    "CAD": {"rate": 2.75, "stance": "hold",    "trend": "cutting"},
    "NZD": {"rate": 3.25, "stance": "cutting", "trend": "cutting"},
    "CHF": {"rate": 0.00, "stance": "hold",    "trend": "neutral"},
    "ZAR": {"rate": 7.50, "stance": "cutting", "trend": "cutting"},
}

def _derive_stance(current: float, previous: float) -> dict:
    """Derive stance and trend from current vs previous rate."""
    if current > previous:
        return {"stance": "hiking",  "trend": "hiking"}
    if current < previous:
        return {"stance": "cutting", "trend": "cutting"}
    return {"stance": "hold", "trend": "neutral"}


async def _fetch_fred_rate(client: httpx.AsyncClient, series_id: str):
    """Fetch latest value for a FRED series. Returns (current, previous) or (None, None)."""
    fred_key = os.getenv("FRED_API_KEY")
    if not fred_key:
        return None, None
    try:
        res = await client.get(
            "https://api.stlouisfed.org/fred/series/observations",
            params={
                "series_id":        series_id,
                "api_key":          fred_key,
                "file_type":        "json",
                "sort_order":       "desc",
                "observation_start": "2023-01-01",
                "limit":            2
            },
            timeout=15.0
        )
        data = res.json()
        obs  = [o for o in data.get("observations", []) if o.get("value") != "."]
        if len(obs) >= 1:
            current  = round(float(obs[0]["value"]), 2)
            previous = round(float(obs[1]["value"]), 2) if len(obs) >= 2 else current
            return current, previous
    except Exception as e:
        print(f"FRED fetch failed for {series_id}: {str(e)}")
    return None, None


async def _fetch_ecb_rate(client: httpx.AsyncClient) -> tuple:
    """Fetch ECB deposit facility rate from ECB SDMX API."""
    try:
        res = await client.get(
            "https://data-api.ecb.europa.eu/service/data/FM/D.U2.EUR.4F.KR.DFR.LEV",
            params={"format": "jsondata", "lastNObservations": 2},
            headers={"Accept": "application/json"},
            timeout=15.0,
            follow_redirects=True
        )
        data  = res.json()
        obs   = data["dataSets"][0]["series"]["0:0:0:0:0:0:0"]["observations"]
        dates = sorted(obs.keys(), key=lambda x: int(x), reverse=True)
        current  = round(float(obs[dates[0]][0]), 2)
        previous = round(float(obs[dates[1]][0]), 2) if len(dates) >= 2 else current
        return current, previous
    except Exception as e:
        print(f"ECB rate fetch failed: {str(e)}")
        return None, None


async def _fetch_boe_rate(client: httpx.AsyncClient) -> tuple:
    try:
        res = await client.get(
            "https://www.bankofengland.co.uk/boeapps/iadb/fromshowcolumns.asp",
            params={
                "csv.x":     "yes",
                "Datefrom":  "01/Jan/2023",
                "Dateto":    "now",
                "SeriesCodes": "IUMABEDR",
                "CSVF":      "TN",
                "UsingCodes": "Y"
            },
            timeout=15.0,
            follow_redirects=True
        )

        print(f"BoE raw response preview: {res.text[:300]}", flush=True)

        lines = [l.strip() for l in res.text.strip().split("\n") if l.strip()]

        # skip any header lines — data rows start with a date-like value
        data_rows = []
        for line in lines:
            parts = line.split(",")
            if len(parts) >= 2:
                try:
                    float(parts[1].strip())
                    data_rows.append(parts)
                except ValueError:
                    continue  # skip header/non-numeric rows

        if len(data_rows) >= 1:
            current  = round(float(data_rows[-1][1].strip()), 2)
            previous = round(float(data_rows[-2][1].strip()), 2) if len(data_rows) >= 2 else current
            return current, previous

    except Exception as e:
        print(f"BoE rate fetch failed: {str(e)}", flush=True)
    return None, None


async def fetch_policy_rates() -> dict:
    """
    Fetch policy rates from official free sources:
    - USD: FRED (DFEDTARU series — fed funds target upper bound)
    - EUR: ECB SDMX API (deposit facility rate)
    - GBP: BoE Open Data API
    - Others: hardcoded fallback (updated manually when CBs change)
    Returns dict keyed by currency code.
    """
    now = time.time()

    if policy_rates_cache["data"] and (now - policy_rates_cache["timestamp"]) < POLICY_RATES_CACHE_TTL:
        return policy_rates_cache["data"]

    rates = {}

    async with httpx.AsyncClient(follow_redirects=True) as client:

        # ── USD via FRED ──────────────────────────────────────────
        usd_current, usd_prev = await _fetch_fred_rate(client, "DFEDTARU")
        if usd_current is not None:
            stance = _derive_stance(usd_current, usd_prev)
            rates["USD"] = {"rate": usd_current, **stance}
            print(f"USD rate fetched from FRED: {usd_current}%", flush=True)
        else:
            rates["USD"] = {"rate": 3.75, "stance": "hold", "trend": "cutting"}
            print("USD rate: using fallback", flush=True)

        # ── EUR via ECB ───────────────────────────────────────────
        eur_current, eur_prev = await _fetch_ecb_rate(client)
        if eur_current is not None:
            stance = _derive_stance(eur_current, eur_prev)
            rates["EUR"] = {"rate": eur_current, **stance}
            print(f"EUR rate fetched from ECB: {eur_current}%", flush=True)
        else:
            rates["EUR"] = {"rate": 2.15, "stance": "cutting", "trend": "cutting"}
            print("EUR rate: using fallback", flush=True)

        # ── GBP via BoE ───────────────────────────────────────────
        gbp_current, gbp_prev = await _fetch_boe_rate(client)
        if gbp_current is not None:
            stance = _derive_stance(gbp_current, gbp_prev)
            rates["GBP"] = {"rate": gbp_current, **stance}
            print(f"GBP rate fetched from BoE: {gbp_current}%", flush=True)
        else:
            rates["GBP"] = {"rate": 4.25, "stance": "cutting", "trend": "cutting"}
            print("GBP rate: using fallback", flush=True)

    # ── Remaining CBs — hardcoded fallback ────────────────────────
    for ccy, data in POLICY_RATES_FALLBACK.items():
        rates[ccy] = data

    policy_rates_cache["data"]      = rates
    policy_rates_cache["timestamp"] = now

    return rates

## MACRO MATRIX
macro_matrix_cache = {"data": None, "timestamp": 0}
MACRO_CACHE_TTL    = 12 * 3600  # 12 hours

async def _compute_macro_matrix():
    now = time.time()

    if macro_matrix_cache["data"] and (now - macro_matrix_cache["timestamp"]) < MACRO_CACHE_TTL:
        print("Macro matrix cache hit", flush=True)
        return macro_matrix_cache["data"]

    # fetch live policy rates (auto where available, fallback otherwise)
    policy_rates = await fetch_policy_rates()

    country_map = {
        "US": "USD", "XC": "EUR", "GB": "GBP",
        "JP": "JPY", "AU": "AUD", "CA": "CAD",
        "NZ": "NZD", "CH": "CHF", "ZA": "ZAR"
    }

    country_codes = ";".join(country_map.keys())

    indicators = {
        "cpi":             "FP.CPI.TOTL.ZG",
        "gdp_growth":      "NY.GDP.MKTP.KD.ZG",
        "unemployment":    "SL.UEM.TOTL.ZS",
        "current_account": "BN.CAB.XOKA.GD.ZS"
    }

    wb_data = {code: {} for code in country_map.values()}

    async with httpx.AsyncClient() as client:
        for metric, indicator in indicators.items():
            try:
                res = await client.get(
                    f"https://api.worldbank.org/v2/country/{country_codes}/indicator/{indicator}",
                    params={"format": "json", "mrv": 1, "per_page": 20},
                    timeout=30.0
                )
                data = res.json()
                if isinstance(data, list) and len(data) > 1 and data[1]:
                    for entry in data[1]:
                        ccy   = country_map.get(entry["country"]["id"])
                        value = entry["value"]
                        if ccy and value is not None:
                            wb_data[ccy][metric] = round(value, 2)
            except Exception as e:
                print(f"World Bank fetch failed for {metric}: {str(e)}")

    currencies = ["USD", "EUR", "GBP", "JPY", "AUD", "CAD", "NZD", "CHF", "ZAR"]
    rows = []

    for ccy in currencies:
        wb  = wb_data.get(ccy, {})
        pol = policy_rates.get(ccy, {})

        cpi          = wb.get("cpi")
        gdp          = wb.get("gdp_growth")
        unemployment = wb.get("unemployment")
        current_acc  = wb.get("current_account")
        rate         = pol.get("rate")
        stance       = pol.get("stance", "unknown")
        trend        = pol.get("trend",  "neutral")

        def score_rate(r):
            if r is None: return None
            if r >= 4.0:  return 2
            if r >= 2.0:  return 1
            if r >= 0.5:  return 0
            return -1

        def score_cpi(c):
            if c is None: return None
            if 1.5 <= c <= 3.0: return 1
            if c > 5.0:         return -2
            if c > 3.0:         return -1
            return 0

        def score_gdp(g):
            if g is None: return None
            if g >= 3.0:  return 2
            if g >= 1.5:  return 1
            if g >= 0.0:  return 0
            return -1

        def score_unemployment(u):
            if u is None: return None
            if u <= 4.0:  return 2
            if u <= 5.5:  return 1
            if u <= 7.0:  return 0
            return -1

        def score_current_acc(c):
            if c is None: return None
            if c >= 2.0:  return 2
            if c >= 0.0:  return 1
            return -1

        scores = [
            score_rate(rate),
            score_cpi(cpi),
            score_gdp(gdp),
            score_unemployment(unemployment),
            score_current_acc(current_acc)
        ]

        valid_scores = [s for s in scores if s is not None]
        overall = round(sum(valid_scores) / len(valid_scores), 2) if valid_scores else 0

        rows.append({
            "currency":        ccy,
            "rate":            rate,
            "rate_stance":     stance,
            "rate_trend":      trend,
            "cpi":             cpi,
            "gdp":             gdp,
            "unemployment":    unemployment,
            "current_account": current_acc,
            "scores": {
                "rate":            score_rate(rate),
                "cpi":             score_cpi(cpi),
                "gdp":             score_gdp(gdp),
                "unemployment":    score_unemployment(unemployment),
                "current_account": score_current_acc(current_acc)
            },
            "overall_score": overall,
            "rate_source": (
                "FRED" if ccy == "USD" else
                "ECB"  if ccy == "EUR" else
                "BoE"  if ccy == "GBP" else
                "manual"
            )
        })

    rows.sort(key=lambda x: x["overall_score"], reverse=True)

    result = {
        "rows":       rows,
        "updated_at": datetime.utcnow().isoformat()
    }

    macro_matrix_cache["data"]      = result
    macro_matrix_cache["timestamp"] = now
    return result

@app.get("/macro/matrix")
async def get_macro_matrix(current_user=Depends(require_tier("lifetime"))):
    return await _compute_macro_matrix()

# COT DATA

@app.get("/cot/positioning")
def get_cot_positioning(db: Session = Depends(get_db), user=Depends(require_tier("lifetime"))):

    all_currencies = ["EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD", "USD", "XAU", "XAG", "XPT", "XCU", "BTC", "ETH"]
    results = []

    for ccy in all_currencies:
        history = (
            db.query(COTPosition)
            .filter(COTPosition.currency == ccy)
            .order_by(COTPosition.report_date.desc())
            .limit(52)
            .all()
        )

        if not history:
            results.append({
                "currency": ccy,
                "has_data": False
            })
            continue

        history = list(reversed(history))  # oldest → newest for sparkline
        current = history[-1]

        net_positions = [h.net_position for h in history]

        MIN_WEEKS_FOR_PERCENTILE = 8  # need a meaningful sample before ranking

        if len(net_positions) >= MIN_WEEKS_FOR_PERCENTILE:
            rank_count = sum(1 for n in net_positions if n <= current.net_position)
            percentile = round((rank_count / len(net_positions)) * 100)

            signal = None
            if percentile >= 80:
                signal = "extreme_long"
            elif percentile <= 20:
                signal = "extreme_short"
        else:
            percentile = None
            signal = None

        results.append({
            "currency":         ccy,
            "has_data":         True,
            "report_date":      current.report_date.isoformat(),
            "net_position":     current.net_position,
            "open_interest":    current.open_interest,
            "percentile_rank":  percentile,
            "signal":           signal,
            "weeks_of_history": len(net_positions),
            "sparkline":        net_positions[-52:],
            "large_spec_long":  current.large_spec_long,
            "large_spec_short": current.large_spec_short,
        })

    return {"positions": results, "updated": date.today().isoformat()}

# Manual 52-week backfill — admin only (it also runs automatically on a fresh database)
@app.post("/cot/backfill-history")
def trigger_cot_backfill(admin=Depends(require_admin)):
    rows = backfill_cot_history()
    inserted = _store_cot_rows(rows)

    return {
        "status": "backfill complete",
        "rows_found": len(rows),
        "rows_inserted": inserted
    }

# ─────────────────────────────────────────
#  PUBLIC LANDING PAGE DEMOS (no auth required)
# ─────────────────────────────────────────

PUBLIC_DEMO_COT_CURRENCIES      = ["EUR", "GBP", "USD", "BTC"]
PUBLIC_DEMO_STRENGTH_CURRENCIES = ["USD", "EUR", "GBP", "JPY", "AUD"]
PUBLIC_DEMO_MACRO_CURRENCIES    = ["USD", "EUR", "GBP", "JPY"]


@app.get("/public/demo/cot")
@limiter.limit("30/minute")
def public_demo_cot(request: Request, db: Session = Depends(get_db)):
    results = []

    for ccy in PUBLIC_DEMO_COT_CURRENCIES:
        history = (
            db.query(COTPosition)
            .filter(COTPosition.currency == ccy)
            .order_by(COTPosition.report_date.desc())
            .limit(52)
            .all()
        )
        if not history:
            continue

        history = list(reversed(history))
        current = history[-1]
        net_positions = [h.net_position for h in history]

        percentile = None
        signal = None
        if len(net_positions) >= 8:
            rank_count = sum(1 for n in net_positions if n <= current.net_position)
            percentile = round((rank_count / len(net_positions)) * 100)
            if percentile >= 80: signal = "extreme_long"
            elif percentile <= 20: signal = "extreme_short"

        results.append({
            "currency":        ccy,
            "net_position":    current.net_position,
            "percentile_rank": percentile,
            "signal":          signal,
            "sparkline":       net_positions[-8:],  # shortened teaser, full site shows 52wk
        })

    return {
        "positions": results,
        "note": "Sample of 4 instruments, 8-week trend. Sign up for all 13 instruments and full 52-week history."
    }


@app.get("/public/demo/currency-strength")
@limiter.limit("30/minute")
def public_demo_currency_strength(request: Request):
    cached = currency_strength_last_good["data"]

    if not cached:
        return {"scores": [], "note": "Live data is warming up — check back in a moment."}

    filtered = [c for c in cached if c["code"] in PUBLIC_DEMO_STRENGTH_CURRENCIES]

    return {
        "scores": filtered,
        "note": "Sample of 5 currencies. Sign up for the full 9-currency matrix."
    }


@app.get("/public/demo/macro-matrix")
@limiter.limit("30/minute")
async def public_demo_macro_matrix(request: Request):
    full = await _compute_macro_matrix()
    rows = [r for r in full["rows"] if r["currency"] in PUBLIC_DEMO_MACRO_CURRENCIES]

    return {
        "rows": rows,
        "updated_at": full["updated_at"],
        "note": "Sample of 4 economies. Sign up for the full 9-economy matrix with drilldowns."
    }


@app.get("/public/demo/economic-calendar")
@limiter.limit("30/minute")
def public_demo_economic_calendar(request: Request):
    events = economic_calendar_cache.get("data") or []

    if not events:
        return {"events": [], "scores": [], "note": "Live data warming up — check back shortly."}

    demo_countries = ["USD", "EUR", "GBP", "JPY"]
    score_map = _calendar_scores(events, demo_countries)

    scores = [
        {
            "code":      c,
            "score":     score_map[c],
            "sentiment": "bullish" if score_map[c] > 0.5 else "bearish" if score_map[c] < -0.5 else "neutral"
        }
        for c in demo_countries
    ]

    released = [
        e for e in events
        if e.get("country") in demo_countries and _parse_cal_value(e.get("actual")) is not None
    ]
    released.sort(key=lambda e: e.get("date", ""), reverse=True)

    return {
        "events": released[:6],
        "scores": scores,
        "note": "Sample of 4 economies and their most recent releases. Sign up for the full 9-economy calendar with live filtering."
    }


## ADMIN-ONLY DEBUG ENDPOINTS (set ADMIN_EMAILS on Render to use them)
@app.get("/cot/debug-contracts")
def debug_contract_names(admin=Depends(require_admin)):
    from utils.cftc_fetcher import DISAGGREGATED_URL, TFF_URL

    with httpx.Client(timeout=20) as client:
        metals_res = client.get(DISAGGREGATED_URL, params={"$limit": "20", "$order": "report_date_as_yyyy_mm_dd DESC"})
        crypto_res = client.get(TFF_URL, params={"$limit": "20", "$order": "report_date_as_yyyy_mm_dd DESC"})

    metals_names = sorted(set(e.get("market_and_exchange_names", "") for e in metals_res.json()))
    crypto_names = sorted(set(e.get("market_and_exchange_names", "") for e in crypto_res.json()))

    return {"metals_sample": metals_names, "crypto_sample": crypto_names}


@app.get("/economic/debug-raw")
async def debug_raw_calendar(admin=Depends(require_admin)):
    try:
        async with httpx.AsyncClient() as client:
            res = await client.get(
                "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
                    "Accept": "application/json, text/plain, */*",
                },
                timeout=15.0
            )

        raw_preview = res.text[:500]

        try:
            data = res.json()
        except Exception as parse_err:
            return {
                "status_code": res.status_code,
                "parse_error": str(parse_err),
                "raw_preview": raw_preview
            }

        if not isinstance(data, list):
            return {
                "status_code": res.status_code,
                "unexpected_shape": str(type(data)),
                "raw_preview": raw_preview
            }

        gbp_cpi = [e for e in data if e.get("country") == "GBP" and "CPI" in e.get("title", "")]

        return {
            "status_code": res.status_code,
            "total_events": len(data),
            "gbp_cpi_matches": gbp_cpi,
            "sample_first_event": data[0] if data else None
        }

    except Exception as e:
        return {"error": f"{type(e).__name__}: {str(e)}"}
