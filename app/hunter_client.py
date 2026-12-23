"""Hunter.io email verification - second provider alongside ZeroBounce, see
app/email_verify.py for which one actually gets used. Free tier: 50
verifications/month, get a key at https://hunter.io/api-keys.
"""

import httpx

from app import secret_store

VERIFY_URL = "https://api.hunter.io/v2/email-verifier"
TIMEOUT_SECONDS = 15

_RESULT_LABELS = {
    "valid": "Valid — deliverable",
    "invalid": "Invalid — mailbox doesn't exist",
    "catch-all": "Catch-all domain — can't confirm this specific mailbox",
    "unknown": "Unknown — verification inconclusive",
}


def is_configured() -> bool:
    return bool(secret_store.get("HUNTER_API_KEY"))


def verify_email(email: str) -> dict:
    """Returns {"status": str, "detail": str}, normalized to the same
    vocabulary as zerobounce_client.verify_email (valid/invalid/catch-all/
    unknown/error) - Hunter's own "result"+"status"+flags are mapped down
    to that here so callers don't need to know which provider ran."""
    api_key = secret_store.get("HUNTER_API_KEY")
    if not api_key:
        return {"status": "error", "detail": "Add your Hunter key in Settings first"}
    try:
        resp = httpx.get(VERIFY_URL, params={"email": email, "api_key": api_key}, timeout=TIMEOUT_SECONDS)
        resp.raise_for_status()
        payload = resp.json()
    except httpx.HTTPStatusError as exc:
        detail = _error_detail(exc.response) or f"Hunter returned HTTP {exc.response.status_code}"
        return {"status": "error", "detail": detail}
    except httpx.HTTPError as exc:
        return {"status": "error", "detail": f"Could not reach Hunter: {exc}"}
    except ValueError:
        return {"status": "error", "detail": "Hunter returned an unreadable response"}

    if payload.get("errors"):
        return {"status": "error", "detail": _error_detail_from_payload(payload)}

    data = payload.get("data") or {}
    status = _normalize(data)
    score = data.get("score")
    label = _RESULT_LABELS.get(status, f"Result: {data.get('result')}")
    detail = f"{label} (score {score})" if score is not None else label
    return {"status": status, "detail": detail}


def _normalize(data: dict) -> str:
    result = data.get("result")
    if result == "deliverable":
        return "valid"
    if result == "undeliverable":
        return "invalid"
    if result == "risky":
        if data.get("disposable"):
            return "invalid"
        if data.get("accept_all") or data.get("status") == "accept_all":
            return "catch-all"
        return "unknown"
    return "unknown"


def _error_detail_from_payload(payload: dict) -> str:
    errors = payload.get("errors") or []
    if errors:
        return str(errors[0].get("details") or errors[0].get("id") or "Hunter API error")
    return "Hunter API error"


def _error_detail(response: httpx.Response) -> str | None:
    try:
        return _error_detail_from_payload(response.json())
    except ValueError:
        return None
