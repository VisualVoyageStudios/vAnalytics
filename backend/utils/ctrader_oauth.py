import os
import httpx
from urllib.parse import urlencode

CTRADER_CLIENT_ID     = os.getenv("CTRADER_CLIENT_ID")
CTRADER_CLIENT_SECRET = os.getenv("CTRADER_CLIENT_SECRET")
# Must exactly match the redirect URI registered in your Spotware app
CTRADER_REDIRECT_URI  = os.getenv("CTRADER_REDIRECT_URI", "https://vanalytics.onrender.com/ctrader/callback")


def build_ctrader_auth_url(state: str) -> str:
    """`state` must be a signed token from create_state_token("ctrader", ...) — never a raw user id."""
    params = {
        "client_id":    CTRADER_CLIENT_ID,
        "redirect_uri": CTRADER_REDIRECT_URI,
        "scope":        "accounts",
        "state":        state,
    }
    return f"https://connect.spotware.com/apps/auth?{urlencode(params)}"


async def exchange_ctrader_code(code: str) -> dict:
    async with httpx.AsyncClient(timeout=15.0) as client:
        res = await client.post(
            "https://connect.spotware.com/apps/token",
            data={
                "grant_type":    "authorization_code",
                "code":          code,
                "redirect_uri":  CTRADER_REDIRECT_URI,
                "client_id":     CTRADER_CLIENT_ID,
                "client_secret": CTRADER_CLIENT_SECRET,
            }
        )
    return res.json()

# NOTE: This handles the OAuth handshake only. Actual trade-history fetching
# on cTrader's Open API is a protobuf/TCP protocol, not REST — that piece
# needs the `ctrader-open-api` client once you've registered a Spotware app
# and confirmed your broker exposes Open API access.
