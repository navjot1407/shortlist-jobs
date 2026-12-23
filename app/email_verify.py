"""Provider-agnostic email verification: picks whichever provider has a
configured API key, same pattern as claude_client.py's CLI/API switch.
If both ZEROBOUNCE_API_KEY and HUNTER_API_KEY are set, ZeroBounce is used
first. Both providers return the same {"status", "detail"} shape - see
zerobounce_client.py and hunter_client.py for the actual API calls.
"""

from app import hunter_client, secret_store, zerobounce_client


def current_provider() -> str | None:
    if secret_store.get("ZEROBOUNCE_API_KEY"):
        return "zerobounce"
    if secret_store.get("HUNTER_API_KEY"):
        return "hunter"
    return None


def verify_email(email: str) -> dict:
    provider = current_provider()
    if provider == "zerobounce":
        return zerobounce_client.verify_email(email)
    if provider == "hunter":
        return hunter_client.verify_email(email)
    return {
        "status": "error",
        "detail": "Add a ZeroBounce or Hunter key in Settings to verify emails",
    }
