"""ZeroBounce email verification: confirms a pattern-guessed email address
is actually deliverable before it's trusted enough to send to. Separate
from claude_client.py - this is a plain REST call, not an AI call, and
has its own API key (ZEROBOUNCE_API_KEY). Free tier: 100 checks/month.
"""

import httpx

from app import secret_store

VALIDATE_URL = "https://api.zerobounce.net/v2/validate"
TIMEOUT_SECONDS = 15

_STATUS_LABELS = {
    "valid": "Valid — deliverable",
    "invalid": "Invalid — mailbox doesn't exist",
    "catch-all": "Catch-all domain — can't confirm this specific mailbox",
    "unknown": "Unknown — verification inconclusive",
    "spamtrap": "Flagged as a spam trap — do not send",
    "abuse": "Flagged as an abuse address — do not send",
    "do_not_mail": "On a do-not-mail list — do not send",
}


def is_configured() -> bool:
    return bool(secret_store.get("ZEROBOUNCE_API_KEY"))


def verify_email(email: str) -> dict:
    """Returns {"status": str, "detail": str}. status is one of ZeroBounce's
    own values (valid/invalid/catch-all/unknown/spamtrap/abuse/do_not_mail)
    or this app's own "error" bucket for config/network failures - callers
    should treat "error" as "couldn't check", not as a verdict on the email."""
    api_key = secret_store.get("ZEROBOUNCE_API_KEY")
    if not api_key:
        return {"status": "error", "detail": "Add your ZeroBounce key in Settings first"}
    try:
        resp = httpx.get(VALIDATE_URL, params={"api_key": api_key, "email": email}, timeout=TIMEOUT_SECONDS)
        resp.raise_for_status()
        data = resp.json()
    except httpx.HTTPStatusError as exc:
        return {"status": "error", "detail": f"ZeroBounce returned HTTP {exc.response.status_code}"}
    except httpx.HTTPError as exc:
        return {"status": "error", "detail": f"Could not reach ZeroBounce: {exc}"}
    except ValueError:
        return {"status": "error", "detail": "ZeroBounce returned an unreadable response"}

    if data.get("error"):
        return {"status": "error", "detail": str(data["error"])}

    status = data.get("status") or "unknown"
    sub_status = data.get("sub_status") or ""
    label = _STATUS_LABELS.get(status, f"Status: {status}")
    detail = f"{label} ({sub_status})" if sub_status else label
    return {"status": status, "detail": detail}
