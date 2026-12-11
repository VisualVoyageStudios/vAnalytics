import os
import re
import math
import uuid
import httpx
import json
import hashlib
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
from pydantic import BaseModel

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
    LIFETIME_PRICE_ZAR, MONTHLY_PRICE_ZAR, LIFETIME_PRICE_USD, MONTHLY_PRICE_USD
)

# 5 x R359.99 = R1,799.95 — four cents short of R1,799.99. Treat anything within a few cents as paid in full,
# and never try to refund rounding dust (Paystack won't process tiny refunds).
CONVERSION_TOLERANCE_ZAR = 0.05
MIN_REFUND_ZAR = 1.00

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
    "ALTER TABLE accounts ADD COLUMN external_id VARCHAR",
    # ticket uniqueness moves from "globally" to "per account"
    "ALTER TABLE trades DROP CONSTRAINT IF EXISTS trades_ticket_key",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_trades_account_ticket ON trades (account_id, ticket)",
    "UPDATE trades SET order_type = 'BUY' WHERE order_type = '0'",
    "UPDATE trades SET order_type = 'SELL' WHERE order_type = '1'",
]

with engine.connect() as conn:
    for stmt in MIGRATIONS:
        try:
            conn.execute(text(stmt))
            conn.commit()
        except Exception:
            conn.rollback()


app = FastAPI()

limiter = Limiter(key_func=get_remote_address)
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
    "https://voyageranalytics.netlify.app",
    "https://visualvoyagestudios.github.io",
    "http://127.0.0.1:5500",
    "http://localhost:5500"
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"]
)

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
                "model":      "llama-3.1-8b-instant",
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
    ticket: str
    symbol: str
    order_type: str
    lot_size: float
    open_price: float
    close_price: float
    profit: float
    time: int
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None

MAX_IMPORT_BATCH = 5000
MAX_ACCOUNTS_PER_USER = 25


def _utc_naive(ts: int) -> datetime:
    """Epoch seconds -> naive UTC datetime, independent of the server's time zone."""
    return datetime.fromtimestamp(ts, timezone.utc).replace(tzinfo=None)


def _import_row_problem(t: "TradeImport") -> Optional[str]:
    """Why a single imported row can't be trusted (None = fine). Bad rows are skipped
    so one odd deal doesn't sink a whole sync."""
    if not t.ticket or len(t.ticket) > 64:
        return "bad ticket"
    if not t.symbol or len(t.symbol) > 32:
        return "bad symbol"
    if (t.order_type or "").upper() not in ("BUY", "SELL"):
        return "bad order type"
    nums = [t.lot_size, t.open_price, t.close_price, t.profit]
    if t.stop_loss is not None:
        nums.append(t.stop_loss)
    if t.take_profit is not None:
        nums.append(t.take_profit)
    if not all(math.isfinite(n) for n in nums):
        return "non-finite number"
    if t.lot_size <= 0:
        return "bad lot size"
    # between 2000-01-01 and tomorrow
    if t.time < 946684800 or t.time > time.time() + 86400:
        return "implausible time"
    return None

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
    db_user = db.query(User).filter(User.email == user.email).first()
    if not db_user:
        burn_password_check()  # same response time whether or not the email exists
        raise HTTPException(status_code=401, detail="Invalid credentials")
    if not verify_password(user.password, db_user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid credentials")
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
        "remaining_to_lifetime": remaining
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


@app.delete("/auth/delete-account")
async def delete_account_user(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    user_id = current_user["user_id"]
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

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


@app.get("/auth/google/login")
def google_login():
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=503, detail="Google sign-in is not configured yet")
    # Signed, expiring `state` ties the callback to a login we started (CSRF protection)
    return RedirectResponse(url=build_google_auth_url(create_state_token("google")))


@app.get("/auth/google/callback")
async def google_callback(
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
    db: Session = Depends(get_db)
):
    if error or not code or not state:
        return _google_fail_redirect()
    try:
        decode_state_token(state, "google")
    except Exception:
        return _google_fail_redirect()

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
    return RedirectResponse(url=f"{FRONTEND_URL}/auth-callback.html#token={token}")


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
def create_account(account: AccountCreate, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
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
async def paystack_lifetime(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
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
async def paystack_subscription(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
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

    if user.total_paid + CONVERSION_TOLERANCE_ZAR >= LIFETIME_PRICE_ZAR:
        overage = max(0.0, round(user.total_paid - LIFETIME_PRICE_ZAR, 2))
        user.subscription_type = "lifetime"
        user.total_paid        = LIFETIME_PRICE_ZAR
        db.commit()  # save the upgrade FIRST so a failed API call can't undo it
        await _safe_disable_subscription(user)
        if overage >= MIN_REFUND_ZAR:
            await _safe_refund(reference, min(overage, amount_zar), "paid past the lifetime price")
        else:
            overage = 0.0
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
def add_watchlist_item(payload: dict, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    symbol   = (payload.get("symbol") or "").strip().upper()
    category = payload.get("category") or "forex"
    label    = payload.get("label") or symbol

    if not symbol:
        raise HTTPException(status_code=400, detail="Symbol is required")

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
    return (db.query(Trade).filter(Trade.account_id.in_(filter_ids))
            .order_by(Trade.created_at.asc(), Trade.id.asc()).all())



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


def _resolve_import_account(db: Session, user_id: str, login: Optional[str],
                            server: Optional[str], broker: Optional[str]) -> Account:
    """Pick (or create) the Voyager account an MT5 import belongs to.
    With a broker login: match it, else adopt the user's single unlinked MT5 account,
    else create a new one. Without a login (older Sync Agent): the user's first MT5
    account — never a Deriv/MT4/cTrader one."""
    mine = db.query(Account).filter(Account.user_id == user_id)

    if not login:
        account = (mine.filter(Account.platform.in_(["mt5", None]))
                       .order_by(Account.created_at.asc()).first())
        if not account:
            raise HTTPException(status_code=404,
                                detail="No MT5 account linked — add one on the Accounts page, or update your Sync Agent.")
        return account

    q = mine.filter(Account.platform == "mt5", Account.external_id == login)
    if server:
        q = q.filter(Account.server == server)
    account = q.first()
    if account:
        return account

    # A manually-created, not-yet-linked MT5 account? Adopt it — but only when it's
    # unambiguous (exactly one), otherwise we could attach trades to the wrong account.
    unlinked = (mine.filter(Account.platform.in_(["mt5", None]), Account.external_id.is_(None))
                    .order_by(Account.created_at.asc()).limit(2).all())
    if len(unlinked) == 1:
        account = unlinked[0]
        account.external_id = login
        account.server      = server or account.server or ""
        if broker:
            account.broker = broker[:100]
        db.flush()
        return account

    if mine.count() >= MAX_ACCOUNTS_PER_USER:
        raise HTTPException(status_code=400, detail="Account limit reached — delete an unused account first.")
    account = Account(
        id=str(uuid4()), user_id=user_id,
        broker=(broker or "MetaTrader 5")[:100],
        account_number=login[:64], server=(server or "")[:100],
        investor_password="", platform="mt5", external_id=login[:64]
    )
    db.add(account)
    db.flush()
    return account


@app.post("/trades/import")
def import_trades(
    trades: List[TradeImport],
    login:  Optional[str] = Query(None, max_length=64),
    server: Optional[str] = Query(None, max_length=100),
    broker: Optional[str] = Query(None, max_length=100),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if len(trades) > MAX_IMPORT_BATCH:
        raise HTTPException(status_code=413, detail=f"Too many trades in one request (max {MAX_IMPORT_BATCH})")

    account = _resolve_import_account(db, current_user["user_id"], login, server, broker)

    # Validate each row; keep the first copy of any repeated ticket
    valid, seen, skipped = [], set(), 0
    for t in trades:
        if _import_row_problem(t) or t.ticket in seen:
            skipped += 1
            continue
        seen.add(t.ticket)
        valid.append(t)

    # One query per 500 tickets instead of one per trade
    existing = {}
    tickets = [t.ticket for t in valid]
    for i in range(0, len(tickets), 500):
        for tr in db.query(Trade).filter(Trade.account_id == account.id,
                                         Trade.ticket.in_(tickets[i:i + 500])):
            existing[tr.ticket] = tr

    imported = updated = 0
    for t in valid:
        values = {
            "symbol":      t.symbol,
            "order_type":  t.order_type.upper(),
            "lot_size":    t.lot_size,
            "open_price":  t.open_price,
            "close_price": t.close_price,
            "profit":      round(t.profit, 2),
            "stop_loss":   t.stop_loss,
            "take_profit": t.take_profit,
            "created_at":  _utc_naive(t.time),
        }
        trade = existing.get(t.ticket)
        if trade is None:
            db.add(Trade(id=str(uuid.uuid4()), account_id=account.id, ticket=t.ticket, **values))
            imported += 1
        else:
            # Re-syncing REPAIRS rows imported earlier (e.g. by the old agent that flipped
            # BUY/SELL and ignored commission) instead of silently skipping them.
            changed = False
            for field, new in values.items():
                old = getattr(trade, field)
                same = (abs(old - new) < 1e-9) if isinstance(new, float) and isinstance(old, float) else old == new
                if not same:
                    setattr(trade, field, new)
                    changed = True
            if changed:
                updated += 1

    account.last_sync = datetime.utcnow()
    db.commit()
    return {"status": "success", "imported": imported, "updated": updated, "skipped": skipped}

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
def clear_data(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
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
async def get_mistake_patterns(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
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
    trades = db.query(Trade).filter(Trade.account_id.in_(filter_ids)).order_by(Trade.created_at.asc(), Trade.id.asc()).all()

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
        for month, data in sorted(monthly_data.items())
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
            risk      = abs(t.open_price - t.stop_loss)
            direction = 1 if (t.order_type or "").upper() == "BUY" else -1
            realized  = (t.close_price - t.open_price) * direction   # negative when the trade lost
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
def connect_deriv(payload: dict, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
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
async def sync_deriv(account_id: str, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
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

    imported = 0
    for t in transactions:
        ticket = str(t.get("transaction_id") or t.get("contract_id"))
        if db.query(Trade).filter(Trade.account_id == account.id, Trade.ticket == ticket).first():
            continue

        profit = float(t.get("sell_price", 0)) - float(t.get("buy_price", 0))

        # Deriv trades are options contracts (rise/fall, touch/no-touch etc),
        # not directional BUY/SELL forex positions — this is an approximation
        # based on outcome, not a literal position direction.
        trade = Trade(
            id=str(uuid4()),
            account_id=account.id,
            symbol=t.get("shortcode", t.get("underlying_symbol", "UNKNOWN")),
            order_type="BUY" if profit >= 0 else "SELL",
            lot_size=1.0,
            open_price=float(t.get("buy_price", 0)),
            close_price=float(t.get("sell_price", 0)),
            profit=round(profit, 2),
            ticket=ticket,
            created_at=datetime.fromtimestamp(t.get("sell_time", t.get("purchase_time", time.time())))
        )
        db.add(trade)
        imported += 1

    db.commit()
    return {"status": "success", "imported": imported}


# ─────────────────────────────────────────
#  MT4 REPORT IMPORT
# ─────────────────────────────────────────

MAX_MT4_FILE_BYTES = 5 * 1024 * 1024  # 5 MB

@app.post("/mt4/import")
async def import_mt4_report(
    file: UploadFile = File(...),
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

    imported = 0
    for t in parsed:
        if db.query(Trade).filter(Trade.account_id == mt4_account.id, Trade.ticket == t["ticket"]).first():
            continue
        trade = Trade(
            id=str(uuid4()), account_id=mt4_account.id,
            symbol=t["symbol"], order_type=t["order_type"],
            lot_size=t["lot_size"], open_price=t["open_price"],
            close_price=t["close_price"], profit=t["profit"],
            ticket=t["ticket"], created_at=datetime.fromtimestamp(t["time"])
        )
        db.add(trade)
        imported += 1

    db.commit()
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
        "lifetime_usd": LIFETIME_PRICE_USD,   # manual PayPal / crypto price
        "monthly_usd":  MONTHLY_PRICE_USD,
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



_cs_state = {"last_compute": 0.0}
_NEUTRAL_STRENGTH = [{"code": c, "score": 0, "raw": 0, "trend": "neutral"}
                     for c in ["USD", "EUR", "GBP", "JPY", "AUD", "CAD", "NZD", "CHF", "ZAR"]]

@app.get("/currency/strength")
async def get_currency_strength(current_user=Depends(require_tier("monthly")), db: Session = Depends(get_db)):
    # The scheduler refreshes this every 4 hours. Serving it is a pure read — it used to
    # call an external API AND insert a snapshot row on every page view / Refresh click.
    cached = currency_strength_last_good["data"]
    if cached:
        return cached

    # Cold start only: compute at most once per 10 minutes
    if time.time() - _cs_state["last_compute"] < 600:
        return _NEUTRAL_STRENGTH
    _cs_state["last_compute"] = time.time()
    try:
        result = await _compute_currency_strength(db)
        if result:
            currency_strength_last_good["data"] = result
            save_persistent_cache("currency_strength", result)
            return result
        return _NEUTRAL_STRENGTH      # first snapshot stored; scores need ~24h of history
    except Exception as e:
        print(f"Currency strength error: {str(e)}")
        return _NEUTRAL_STRENGTH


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
        # Same units as the release ("150K" vs "140K" -> +10). The old version turned
        # "1.5M" into 1.5000000 and "K" into 000, producing nonsense like +10000.
        a = _parse_cal_value(actual_str)
        f = _parse_cal_value(forecast_str)
        if a is None or f is None:
            return None
        return round(a - f, 2)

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

    if cal_events:   # a cold calendar cache gives an all-neutral card — don't keep it for an hour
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


_INVERTED_EVENTS = re.compile(r"unemployment|jobless|claims", re.I)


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
        if _INVERTED_EVENTS.search(ev.get("event") or ""):
            dev = -dev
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
async def ai_trade_insights(current_user=Depends(require_tier("lifetime")), db: Session = Depends(get_db)):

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
    iso = datetime.utcnow().isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"       # ISO *year* (late-December dates belong to next year's W01)


def _week_bounds(week_key: str):
    """"2026-W48" -> (Monday 00:00, next Monday 00:00), naive UTC."""
    monday = datetime.strptime(week_key + "-1", "%G-W%V-%u")
    return monday, monday + timedelta(days=7)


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


def _challenge_status(challenge: UserChallenge, trades, journals, now=None):
    """-> (status, progress). status is "in_progress", "achieved" or "failed".

    "Stay under" rules (trade limit, loss streak) used to count as achieved on Monday
    morning with zero trades, and `achieved` was never taken back. Now they can only be
    achieved once the week is over without a breach, and show "failed" the moment they're broken.
    Everything is evaluated against the challenge's OWN week."""
    now = now or datetime.utcnow()
    start, end = _week_bounds(challenge.week)
    week_trades = sorted([t for t in trades if start <= t.created_at < end], key=lambda t: t.created_at)
    week_over, n = now >= end, len(week_trades)
    rule, value = challenge.rule_type, challenge.rule_value

    if rule == "no_loss_streak":
        longest = run = 0
        for t in week_trades:
            run = run + 1 if t.profit < 0 else 0
            longest = max(longest, run)
        status = "failed" if longest > value else "achieved" if week_over else "in_progress"
        return status, longest

    if rule == "trade_limit":
        status = "failed" if n > value else "achieved" if week_over else "in_progress"
        return status, n

    if rule == "win_rate":
        rate = round(sum(1 for t in week_trades if t.profit > 0) / n * 100, 1) if n else None
        if not week_over:
            return "in_progress", rate
        return ("achieved" if rate is not None and rate >= value else "failed"), rate

    if rule == "profit_target":
        total = round(sum(t.profit for t in week_trades), 2)
        if total >= value:
            return "achieved", total
        return ("failed" if week_over else "in_progress"), total

    if rule == "journal_every_trade":
        journaled = {j.trade_id for j in journals}
        done = sum(1 for t in week_trades if t.id in journaled)
        progress = f"{done}/{n}"
        if not week_over:
            return "in_progress", progress
        return ("achieved" if n > 0 and done == n else "failed"), progress

    return "in_progress", None


@app.get("/challenges/current")
def get_current_challenge(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    user_id = current_user["user_id"]

    account_ids = [a.id for a in db.query(Account).filter(Account.user_id == user_id).all()]
    trades      = db.query(Trade).filter(Trade.account_id.in_(account_ids)).all() if account_ids else []
    journals    = db.query(Journal).filter(Journal.user_id == user_id).all()

    challenge = _get_or_create_challenge(db, user_id)
    status, progress = _challenge_status(challenge, trades, journals)
    achieved = status == "achieved"

    if challenge.achieved != achieved:       # can now go back to False, too
        challenge.achieved = achieved
        db.commit()

    start, end = _week_bounds(challenge.week)
    return {
        "week":             challenge.week,
        "rule_type":        challenge.rule_type,
        "rule_value":       challenge.rule_value,
        "description":      challenge.description,
        "achieved":         achieved,
        "status":           status,
        "progress":         progress,
        "days_until_reset": 7 - datetime.utcnow().weekday(),
        "week_trades":      len([t for t in trades if start <= t.created_at < end])
    }


@app.get("/challenges/history")
def get_challenge_history(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    user_id = current_user["user_id"]
    challenges = db.query(UserChallenge).filter(UserChallenge.user_id == user_id).order_by(UserChallenge.week.desc()).all()

    account_ids = [a.id for a in db.query(Account).filter(Account.user_id == user_id).all()]
    trades   = db.query(Trade).filter(Trade.account_id.in_(account_ids)).all() if account_ids else []
    journals = db.query(Journal).filter(Journal.user_id == user_id).all()

    out, dirty = [], False
    for c in challenges:
        status, _ = _challenge_status(c, trades, journals)   # past weeks are finalised here
        if c.achieved != (status == "achieved"):
            c.achieved = status == "achieved"; dirty = True
        out.append({"week": c.week, "description": c.description,
                    "achieved": status == "achieved", "status": status})
    if dirty:
        db.commit()
    return out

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

STANCE_RECENT_DAYS = 120    # moved within ~4 months -> still "hiking"/"cutting"
TREND_RECENT_DAYS  = 365    # moved within a year -> the trend is that direction


def _stance_from_series(points):
    """points: chronological [(date or None, rate)].
    The old code compared today's value with yesterday's on a DAILY series, so the stance
    was "hold" on every day except the day of a decision. Now we find the last time the
    rate actually changed, and how long ago that was."""
    cur = points[-1][1]
    change_i = None
    for i in range(len(points) - 2, -1, -1):
        if points[i][1] != cur:
            change_i = i + 1
            break
    if change_i is None:
        return {"rate": cur, "previous": cur, "stance": "hold", "trend": "neutral"}

    prev  = points[change_i - 1][1]
    when  = points[change_i][0]
    days  = (date.today() - when).days if when else (len(points) - 1 - change_i)   # daily series
    direction = "hiking" if cur > prev else "cutting"
    return {
        "rate": cur, "previous": prev,
        "stance": direction if days <= STANCE_RECENT_DAYS else "hold",
        "trend":  direction if days <= TREND_RECENT_DAYS  else "neutral",
    }


async def _fetch_fred_rate(client: httpx.AsyncClient, series_id: str):
    fred_key = os.getenv("FRED_API_KEY")
    if not fred_key:
        return None
    try:
        res = await client.get(
            "https://api.stlouisfed.org/fred/series/observations",
            params={
                "series_id": series_id, "api_key": fred_key, "file_type": "json",
                "sort_order": "desc", "observation_start": "2023-01-01", "limit": 600
            },
            timeout=15.0
        )
        obs = [o for o in res.json().get("observations", []) if o.get("value") not in (".", None)]
        points = [(date.fromisoformat(o["date"]), round(float(o["value"]), 2)) for o in reversed(obs)]
        return _stance_from_series(points) if points else None
    except Exception as e:
        print(f"FRED fetch failed for {series_id}: {str(e)}")
        return None


async def _fetch_ecb_rate(client: httpx.AsyncClient):
    """ECB deposit facility rate (SDMX)."""
    try:
        res = await client.get(
            "https://data-api.ecb.europa.eu/service/data/FM/D.U2.EUR.4F.KR.DFR.LEV",
            params={"format": "jsondata", "lastNObservations": 400},
            headers={"Accept": "application/json"},
            timeout=15.0, follow_redirects=True
        )
        data   = res.json()
        series = next(iter(data["dataSets"][0]["series"].values()))
        obs    = series["observations"]
        dates  = {}
        try:
            for i, v in enumerate(data["structure"]["dimensions"]["observation"][0]["values"]):
                dates[str(i)] = date.fromisoformat(v["id"][:10])
        except Exception:
            dates = {}
        points = [(dates.get(k), round(float(obs[k][0]), 2)) for k in sorted(obs.keys(), key=int)]
        return _stance_from_series(points) if points else None
    except Exception as e:
        print(f"ECB rate fetch failed: {str(e)}")
        return None


async def _fetch_boe_rate(client: httpx.AsyncClient):
    try:
        res = await client.get(
            "https://www.bankofengland.co.uk/boeapps/iadb/fromshowcolumns.asp",
            params={"csv.x": "yes", "Datefrom": "01/Jan/2023", "Dateto": "now",
                    "SeriesCodes": "IUMABEDR", "CSVF": "TN", "UsingCodes": "Y"},
            timeout=15.0, follow_redirects=True
        )
        points = []
        for line in res.text.strip().split("\n"):
            parts = line.strip().split(",")
            if len(parts) >= 2:
                try:
                    value = round(float(parts[1].strip()), 2)
                except ValueError:
                    continue                                   # header / non-numeric row
                try:
                    when = datetime.strptime(parts[0].strip(), "%d %b %Y").date()
                except ValueError:
                    when = None
                points.append((when, value))
        return _stance_from_series(points) if points else None
    except Exception as e:
        print(f"BoE rate fetch failed: {str(e)}", flush=True)
        return None


async def fetch_policy_rates() -> dict:
    """USD (FRED), EUR (ECB), GBP (BoE) live; the rest use the manual table above."""
    now = time.time()
    if policy_rates_cache["data"] and (now - policy_rates_cache["timestamp"]) < POLICY_RATES_CACHE_TTL:
        return policy_rates_cache["data"]

    rates = {}
    live = {"USD": ("FRED", {"rate": 3.75, "stance": "hold",    "trend": "cutting"}),
            "EUR": ("ECB",  {"rate": 2.15, "stance": "cutting", "trend": "cutting"}),
            "GBP": ("BoE",  {"rate": 4.25, "stance": "cutting", "trend": "cutting"})}

    async with httpx.AsyncClient(follow_redirects=True) as client:
        results = {
            "USD": await _fetch_fred_rate(client, "DFEDTARU"),
            "EUR": await _fetch_ecb_rate(client),
            "GBP": await _fetch_boe_rate(client),
        }
    for ccy, (source, fallback) in live.items():
        r = results[ccy]
        if r:
            rates[ccy] = r
            print(f"{ccy} rate from {source}: {r['rate']}% ({r['stance']}, trend {r['trend']})", flush=True)
        else:
            rates[ccy] = fallback
            print(f"{ccy} rate: using fallback", flush=True)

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
            "rate_previous":   pol.get("previous"),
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
        return {"error": f"{type(e).__name__}: {str(e)}"}an") if isinstance(data.get("plan"), dict) else {}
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
def add_watchlist_item(payload: dict, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    symbol   = (payload.get("symbol") or "").strip().upper()
    category = payload.get("category") or "forex"
    label    = payload.get("label") or symbol

    if not symbol:
        raise HTTPException(status_code=400, detail="Symbol is required")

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
    return (db.query(Trade).filter(Trade.account_id.in_(filter_ids))
            .order_by(Trade.created_at.asc(), Trade.id.asc()).all())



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


def _resolve_import_account(db: Session, user_id: str, login: Optional[str],
                            server: Optional[str], broker: Optional[str]) -> Account:
    """Pick (or create) the Voyager account an MT5 import belongs to.
    With a broker login: match it, else adopt the user's single unlinked MT5 account,
    else create a new one. Without a login (older Sync Agent): the user's first MT5
    account — never a Deriv/MT4/cTrader one."""
    mine = db.query(Account).filter(Account.user_id == user_id)

    if not login:
        account = (mine.filter(Account.platform.in_(["mt5", None]))
                       .order_by(Account.created_at.asc()).first())
        if not account:
            raise HTTPException(status_code=404,
                                detail="No MT5 account linked — add one on the Accounts page, or update your Sync Agent.")
        return account

    q = mine.filter(Account.platform == "mt5", Account.external_id == login)
    if server:
        q = q.filter(Account.server == server)
    account = q.first()
    if account:
        return account

    # A manually-created, not-yet-linked MT5 account? Adopt it — but only when it's
    # unambiguous (exactly one), otherwise we could attach trades to the wrong account.
    unlinked = (mine.filter(Account.platform.in_(["mt5", None]), Account.external_id.is_(None))
                    .order_by(Account.created_at.asc()).limit(2).all())
    if len(unlinked) == 1:
        account = unlinked[0]
        account.external_id = login
        account.server      = server or account.server or ""
        if broker:
            account.broker = broker[:100]
        db.flush()
        return account

    if mine.count() >= MAX_ACCOUNTS_PER_USER:
        raise HTTPException(status_code=400, detail="Account limit reached — delete an unused account first.")
    account = Account(
        id=str(uuid4()), user_id=user_id,
        broker=(broker or "MetaTrader 5")[:100],
        account_number=login[:64], server=(server or "")[:100],
        investor_password="", platform="mt5", external_id=login[:64]
    )
    db.add(account)
    db.flush()
    return account


@app.post("/trades/import")
def import_trades(
    trades: List[TradeImport],
    login:  Optional[str] = Query(None, max_length=64),
    server: Optional[str] = Query(None, max_length=100),
    broker: Optional[str] = Query(None, max_length=100),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if len(trades) > MAX_IMPORT_BATCH:
        raise HTTPException(status_code=413, detail=f"Too many trades in one request (max {MAX_IMPORT_BATCH})")

    account = _resolve_import_account(db, current_user["user_id"], login, server, broker)

    # Validate each row; keep the first copy of any repeated ticket
    valid, seen, skipped = [], set(), 0
    for t in trades:
        if _import_row_problem(t) or t.ticket in seen:
            skipped += 1
            continue
        seen.add(t.ticket)
        valid.append(t)

    # One query per 500 tickets instead of one per trade
    existing = {}
    tickets = [t.ticket for t in valid]
    for i in range(0, len(tickets), 500):
        for tr in db.query(Trade).filter(Trade.account_id == account.id,
                                         Trade.ticket.in_(tickets[i:i + 500])):
            existing[tr.ticket] = tr

    imported = updated = 0
    for t in valid:
        values = {
            "symbol":      t.symbol,
            "order_type":  t.order_type.upper(),
            "lot_size":    t.lot_size,
            "open_price":  t.open_price,
            "close_price": t.close_price,
            "profit":      round(t.profit, 2),
            "stop_loss":   t.stop_loss,
            "take_profit": t.take_profit,
            "created_at":  _utc_naive(t.time),
        }
        trade = existing.get(t.ticket)
        if trade is None:
            db.add(Trade(id=str(uuid.uuid4()), account_id=account.id, ticket=t.ticket, **values))
            imported += 1
        else:
            # Re-syncing REPAIRS rows imported earlier (e.g. by the old agent that flipped
            # BUY/SELL and ignored commission) instead of silently skipping them.
            changed = False
            for field, new in values.items():
                old = getattr(trade, field)
                same = (abs(old - new) < 1e-9) if isinstance(new, float) and isinstance(old, float) else old == new
                if not same:
                    setattr(trade, field, new)
                    changed = True
            if changed:
                updated += 1

    account.last_sync = datetime.utcnow()
    db.commit()
    return {"status": "success", "imported": imported, "updated": updated, "skipped": skipped}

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
def clear_data(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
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
async def get_mistake_patterns(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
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
    trades = db.query(Trade).filter(Trade.account_id.in_(filter_ids)).order_by(Trade.created_at.asc(), Trade.id.asc()).all()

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
        for month, data in sorted(monthly_data.items())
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
            risk      = abs(t.open_price - t.stop_loss)
            direction = 1 if (t.order_type or "").upper() == "BUY" else -1
            realized  = (t.close_price - t.open_price) * direction   # negative when the trade lost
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
def connect_deriv(payload: dict, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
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
async def sync_deriv(account_id: str, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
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

    imported = 0
    for t in transactions:
        ticket = str(t.get("transaction_id") or t.get("contract_id"))
        if db.query(Trade).filter(Trade.account_id == account.id, Trade.ticket == ticket).first():
            continue

        profit = float(t.get("sell_price", 0)) - float(t.get("buy_price", 0))

        # Deriv trades are options contracts (rise/fall, touch/no-touch etc),
        # not directional BUY/SELL forex positions — this is an approximation
        # based on outcome, not a literal position direction.
        trade = Trade(
            id=str(uuid4()),
            account_id=account.id,
            symbol=t.get("shortcode", t.get("underlying_symbol", "UNKNOWN")),
            order_type="BUY" if profit >= 0 else "SELL",
            lot_size=1.0,
            open_price=float(t.get("buy_price", 0)),
            close_price=float(t.get("sell_price", 0)),
            profit=round(profit, 2),
            ticket=ticket,
            created_at=datetime.fromtimestamp(t.get("sell_time", t.get("purchase_time", time.time())))
        )
        db.add(trade)
        imported += 1

    db.commit()
    return {"status": "success", "imported": imported}


# ─────────────────────────────────────────
#  MT4 REPORT IMPORT
# ─────────────────────────────────────────

MAX_MT4_FILE_BYTES = 5 * 1024 * 1024  # 5 MB

@app.post("/mt4/import")
async def import_mt4_report(
    file: UploadFile = File(...),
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

    imported = 0
    for t in parsed:
        if db.query(Trade).filter(Trade.account_id == mt4_account.id, Trade.ticket == t["ticket"]).first():
            continue
        trade = Trade(
            id=str(uuid4()), account_id=mt4_account.id,
            symbol=t["symbol"], order_type=t["order_type"],
            lot_size=t["lot_size"], open_price=t["open_price"],
            close_price=t["close_price"], profit=t["profit"],
            ticket=t["ticket"], created_at=datetime.fromtimestamp(t["time"])
        )
        db.add(trade)
        imported += 1

    db.commit()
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



_cs_state = {"last_compute": 0.0}
_NEUTRAL_STRENGTH = [{"code": c, "score": 0, "raw": 0, "trend": "neutral"}
                     for c in ["USD", "EUR", "GBP", "JPY", "AUD", "CAD", "NZD", "CHF", "ZAR"]]

@app.get("/currency/strength")
async def get_currency_strength(current_user=Depends(require_tier("monthly")), db: Session = Depends(get_db)):
    # The scheduler refreshes this every 4 hours. Serving it is a pure read — it used to
    # call an external API AND insert a snapshot row on every page view / Refresh click.
    cached = currency_strength_last_good["data"]
    if cached:
        return cached

    # Cold start only: compute at most once per 10 minutes
    if time.time() - _cs_state["last_compute"] < 600:
        return _NEUTRAL_STRENGTH
    _cs_state["last_compute"] = time.time()
    try:
        result = await _compute_currency_strength(db)
        if result:
            currency_strength_last_good["data"] = result
            save_persistent_cache("currency_strength", result)
            return result
        return _NEUTRAL_STRENGTH      # first snapshot stored; scores need ~24h of history
    except Exception as e:
        print(f"Currency strength error: {str(e)}")
        return _NEUTRAL_STRENGTH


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
        # Same units as the release ("150K" vs "140K" -> +10). The old version turned
        # "1.5M" into 1.5000000 and "K" into 000, producing nonsense like +10000.
        a = _parse_cal_value(actual_str)
        f = _parse_cal_value(forecast_str)
        if a is None or f is None:
            return None
        return round(a - f, 2)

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

    if cal_events:   # a cold calendar cache gives an all-neutral card — don't keep it for an hour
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


_INVERTED_EVENTS = re.compile(r"unemployment|jobless|claims", re.I)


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
        if _INVERTED_EVENTS.search(ev.get("event") or ""):
            dev = -dev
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
async def ai_trade_insights(current_user=Depends(require_tier("lifetime")), db: Session = Depends(get_db)):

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
    iso = datetime.utcnow().isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"       # ISO *year* (late-December dates belong to next year's W01)


def _week_bounds(week_key: str):
    """"2026-W48" -> (Monday 00:00, next Monday 00:00), naive UTC."""
    monday = datetime.strptime(week_key + "-1", "%G-W%V-%u")
    return monday, monday + timedelta(days=7)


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


def _challenge_status(challenge: UserChallenge, trades, journals, now=None):
    """-> (status, progress). status is "in_progress", "achieved" or "failed".

    "Stay under" rules (trade limit, loss streak) used to count as achieved on Monday
    morning with zero trades, and `achieved` was never taken back. Now they can only be
    achieved once the week is over without a breach, and show "failed" the moment they're broken.
    Everything is evaluated against the challenge's OWN week."""
    now = now or datetime.utcnow()
    start, end = _week_bounds(challenge.week)
    week_trades = sorted([t for t in trades if start <= t.created_at < end], key=lambda t: t.created_at)
    week_over, n = now >= end, len(week_trades)
    rule, value = challenge.rule_type, challenge.rule_value

    if rule == "no_loss_streak":
        longest = run = 0
        for t in week_trades:
            run = run + 1 if t.profit < 0 else 0
            longest = max(longest, run)
        status = "failed" if longest > value else "achieved" if week_over else "in_progress"
        return status, longest

    if rule == "trade_limit":
        status = "failed" if n > value else "achieved" if week_over else "in_progress"
        return status, n

    if rule == "win_rate":
        rate = round(sum(1 for t in week_trades if t.profit > 0) / n * 100, 1) if n else None
        if not week_over:
            return "in_progress", rate
        return ("achieved" if rate is not None and rate >= value else "failed"), rate

    if rule == "profit_target":
        total = round(sum(t.profit for t in week_trades), 2)
        if total >= value:
            return "achieved", total
        return ("failed" if week_over else "in_progress"), total

    if rule == "journal_every_trade":
        journaled = {j.trade_id for j in journals}
        done = sum(1 for t in week_trades if t.id in journaled)
        progress = f"{done}/{n}"
        if not week_over:
            return "in_progress", progress
        return ("achieved" if n > 0 and done == n else "failed"), progress

    return "in_progress", None


@app.get("/challenges/current")
def get_current_challenge(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    user_id = current_user["user_id"]

    account_ids = [a.id for a in db.query(Account).filter(Account.user_id == user_id).all()]
    trades      = db.query(Trade).filter(Trade.account_id.in_(account_ids)).all() if account_ids else []
    journals    = db.query(Journal).filter(Journal.user_id == user_id).all()

    challenge = _get_or_create_challenge(db, user_id)
    status, progress = _challenge_status(challenge, trades, journals)
    achieved = status == "achieved"

    if challenge.achieved != achieved:       # can now go back to False, too
        challenge.achieved = achieved
        db.commit()

    start, end = _week_bounds(challenge.week)
    return {
        "week":             challenge.week,
        "rule_type":        challenge.rule_type,
        "rule_value":       challenge.rule_value,
        "description":      challenge.description,
        "achieved":         achieved,
        "status":           status,
        "progress":         progress,
        "days_until_reset": 7 - datetime.utcnow().weekday(),
        "week_trades":      len([t for t in trades if start <= t.created_at < end])
    }


@app.get("/challenges/history")
def get_challenge_history(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    user_id = current_user["user_id"]
    challenges = db.query(UserChallenge).filter(UserChallenge.user_id == user_id).order_by(UserChallenge.week.desc()).all()

    account_ids = [a.id for a in db.query(Account).filter(Account.user_id == user_id).all()]
    trades   = db.query(Trade).filter(Trade.account_id.in_(account_ids)).all() if account_ids else []
    journals = db.query(Journal).filter(Journal.user_id == user_id).all()

    out, dirty = [], False
    for c in challenges:
        status, _ = _challenge_status(c, trades, journals)   # past weeks are finalised here
        if c.achieved != (status == "achieved"):
            c.achieved = status == "achieved"; dirty = True
        out.append({"week": c.week, "description": c.description,
                    "achieved": status == "achieved", "status": status})
    if dirty:
        db.commit()
    return out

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

STANCE_RECENT_DAYS = 120    # moved within ~4 months -> still "hiking"/"cutting"
TREND_RECENT_DAYS  = 365    # moved within a year -> the trend is that direction


def _stance_from_series(points):
    """points: chronological [(date or None, rate)].
    The old code compared today's value with yesterday's on a DAILY series, so the stance
    was "hold" on every day except the day of a decision. Now we find the last time the
    rate actually changed, and how long ago that was."""
    cur = points[-1][1]
    change_i = None
    for i in range(len(points) - 2, -1, -1):
        if points[i][1] != cur:
            change_i = i + 1
            break
    if change_i is None:
        return {"rate": cur, "previous": cur, "stance": "hold", "trend": "neutral"}

    prev  = points[change_i - 1][1]
    when  = points[change_i][0]
    days  = (date.today() - when).days if when else (len(points) - 1 - change_i)   # daily series
    direction = "hiking" if cur > prev else "cutting"
    return {
        "rate": cur, "previous": prev,
        "stance": direction if days <= STANCE_RECENT_DAYS else "hold",
        "trend":  direction if days <= TREND_RECENT_DAYS  else "neutral",
    }


async def _fetch_fred_rate(client: httpx.AsyncClient, series_id: str):
    fred_key = os.getenv("FRED_API_KEY")
    if not fred_key:
        return None
    try:
        res = await client.get(
            "https://api.stlouisfed.org/fred/series/observations",
            params={
                "series_id": series_id, "api_key": fred_key, "file_type": "json",
                "sort_order": "desc", "observation_start": "2023-01-01", "limit": 600
            },
            timeout=15.0
        )
        obs = [o for o in res.json().get("observations", []) if o.get("value") not in (".", None)]
        points = [(date.fromisoformat(o["date"]), round(float(o["value"]), 2)) for o in reversed(obs)]
        return _stance_from_series(points) if points else None
    except Exception as e:
        print(f"FRED fetch failed for {series_id}: {str(e)}")
        return None


async def _fetch_ecb_rate(client: httpx.AsyncClient):
    """ECB deposit facility rate (SDMX)."""
    try:
        res = await client.get(
            "https://data-api.ecb.europa.eu/service/data/FM/D.U2.EUR.4F.KR.DFR.LEV",
            params={"format": "jsondata", "lastNObservations": 400},
            headers={"Accept": "application/json"},
            timeout=15.0, follow_redirects=True
        )
        data   = res.json()
        series = next(iter(data["dataSets"][0]["series"].values()))
        obs    = series["observations"]
        dates  = {}
        try:
            for i, v in enumerate(data["structure"]["dimensions"]["observation"][0]["values"]):
                dates[str(i)] = date.fromisoformat(v["id"][:10])
        except Exception:
            dates = {}
        points = [(dates.get(k), round(float(obs[k][0]), 2)) for k in sorted(obs.keys(), key=int)]
        return _stance_from_series(points) if points else None
    except Exception as e:
        print(f"ECB rate fetch failed: {str(e)}")
        return None


async def _fetch_boe_rate(client: httpx.AsyncClient):
    try:
        res = await client.get(
            "https://www.bankofengland.co.uk/boeapps/iadb/fromshowcolumns.asp",
            params={"csv.x": "yes", "Datefrom": "01/Jan/2023", "Dateto": "now",
                    "SeriesCodes": "IUMABEDR", "CSVF": "TN", "UsingCodes": "Y"},
            timeout=15.0, follow_redirects=True
        )
        points = []
        for line in res.text.strip().split("\n"):
            parts = line.strip().split(",")
            if len(parts) >= 2:
                try:
                    value = round(float(parts[1].strip()), 2)
                except ValueError:
                    continue                                   # header / non-numeric row
                try:
                    when = datetime.strptime(parts[0].strip(), "%d %b %Y").date()
                except ValueError:
                    when = None
                points.append((when, value))
        return _stance_from_series(points) if points else None
    except Exception as e:
        print(f"BoE rate fetch failed: {str(e)}", flush=True)
        return None


async def fetch_policy_rates() -> dict:
    """USD (FRED), EUR (ECB), GBP (BoE) live; the rest use the manual table above."""
    now = time.time()
    if policy_rates_cache["data"] and (now - policy_rates_cache["timestamp"]) < POLICY_RATES_CACHE_TTL:
        return policy_rates_cache["data"]

    rates = {}
    live = {"USD": ("FRED", {"rate": 3.75, "stance": "hold",    "trend": "cutting"}),
            "EUR": ("ECB",  {"rate": 2.15, "stance": "cutting", "trend": "cutting"}),
            "GBP": ("BoE",  {"rate": 4.25, "stance": "cutting", "trend": "cutting"})}

    async with httpx.AsyncClient(follow_redirects=True) as client:
        results = {
            "USD": await _fetch_fred_rate(client, "DFEDTARU"),
            "EUR": await _fetch_ecb_rate(client),
            "GBP": await _fetch_boe_rate(client),
        }
    for ccy, (source, fallback) in live.items():
        r = results[ccy]
        if r:
            rates[ccy] = r
            print(f"{ccy} rate from {source}: {r['rate']}% ({r['stance']}, trend {r['trend']})", flush=True)
        else:
            rates[ccy] = fallback
            print(f"{ccy} rate: using fallback", flush=True)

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
            "rate_previous":   pol.get("previous"),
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
