import httpx
import os
import hmac
import hashlib

PAYSTACK_BASE = "https://api.paystack.co"

FRONTEND_URL = os.getenv("FRONTEND_URL", "https://visualvoyagestudios.github.io/vAnalytics").rstrip("/")
CALLBACK_URL = f"{FRONTEND_URL}/dashboard/settings.html?payment=success"

# These MUST match the amounts shown on your site and the amount of the monthly
# Plan you created in the Paystack dashboard. Override with env vars if needed.
LIFETIME_PRICE_ZAR = float(os.getenv("LIFETIME_PRICE_ZAR", "1799.99"))
MONTHLY_PRICE_ZAR  = float(os.getenv("MONTHLY_PRICE_ZAR",  "359.99"))
# Manual payment options (PayPal / crypto) are quoted in USD and credited by hand.
LIFETIME_PRICE_USD = float(os.getenv("LIFETIME_PRICE_USD", "99.99"))
MONTHLY_PRICE_USD  = float(os.getenv("MONTHLY_PRICE_USD",  "24.99"))


def _secret_key() -> str:
    return (os.getenv("PAYSTACK_SECRET_KEY") or "").strip()


def monthly_plan_code() -> str:
    return (os.getenv("PAYSTACK_MONTHLY_PLAN_CODE") or "").strip()


def _headers() -> dict:
    return {"Authorization": f"Bearer {_secret_key()}", "Content-Type": "application/json"}


async def initialize_lifetime_payment(user_id: str, email: str) -> dict:
    """Starts a one-time Paystack transaction for the lifetime plan."""
    async with httpx.AsyncClient() as client:
        res = await client.post(
            f"{PAYSTACK_BASE}/transaction/initialize",
            headers=_headers(),
            json={
                "email": email,
                "amount": int(round(LIFETIME_PRICE_ZAR * 100)),  # Paystack ZAR amounts are in cents
                "currency": "ZAR",
                "metadata": {"user_id": user_id, "plan": "lifetime"},
                "callback_url": CALLBACK_URL
            },
            timeout=15.0
        )
    res.raise_for_status()
    return res.json()["data"]


async def initialize_subscription(user_id: str, email: str) -> dict:
    """Starts a Paystack transaction tied to the monthly Plan code."""
    plan_code = monthly_plan_code()
    if not plan_code:
        raise RuntimeError("PAYSTACK_MONTHLY_PLAN_CODE is not configured")

    async with httpx.AsyncClient() as client:
        res = await client.post(
            f"{PAYSTACK_BASE}/transaction/initialize",
            headers=_headers(),
            json={
                "email": email,
                "amount": int(round(MONTHLY_PRICE_ZAR * 100)),
                "currency": "ZAR",
                "plan": plan_code,
                "metadata": {"user_id": user_id, "plan": "monthly"},
                "callback_url": CALLBACK_URL
            },
            timeout=15.0
        )
    res.raise_for_status()
    return res.json()["data"]


async def verify_transaction(reference: str) -> dict:
    async with httpx.AsyncClient() as client:
        res = await client.get(
            f"{PAYSTACK_BASE}/transaction/verify/{reference}",
            headers={"Authorization": f"Bearer {_secret_key()}"},
            timeout=15.0
        )
    res.raise_for_status()
    return res.json()["data"]


async def disable_subscription(subscription_code: str, email_token: str):
    async with httpx.AsyncClient() as client:
        res = await client.post(
            f"{PAYSTACK_BASE}/subscription/disable",
            headers=_headers(),
            json={"code": subscription_code, "token": email_token},
            timeout=15.0
        )
    res.raise_for_status()


async def refund_transaction(transaction_reference: str, amount_zar: float):
    async with httpx.AsyncClient() as client:
        res = await client.post(
            f"{PAYSTACK_BASE}/refund",
            headers=_headers(),
            json={
                "transaction": transaction_reference,
                "amount": int(round(amount_zar * 100))
            },
            timeout=15.0
        )
    res.raise_for_status()


def verify_paystack_signature(body_bytes: bytes, signature_header: str) -> bool:
    secret = _secret_key()
    if not secret:
        return False
    computed = hmac.new(secret.encode(), body_bytes, hashlib.sha512).hexdigest()
    return hmac.compare_digest(computed, signature_header or "")
