"""Where API keys and the Gmail sign-in live.

They go in the operating system's credential store: Windows Credential
Manager, macOS Keychain, or Secret Service (GNOME Keyring / KWallet) on
Linux. Where there is none, such as in Docker, they fall back to
data/secrets.json, readable only by the current user but not encrypted;
describe() tells the user which one is in use.

An environment variable (or .env entry) of the same name always wins, so
existing .env setups keep working.
"""

import json
import os
import threading

import keyring
from keyring.errors import KeyringError, PasswordDeleteError

from app.db import DB_PATH

SERVICE = "Shortlist"

# The keys a user can set in Settings. Gmail's own entries are deliberately
# not listed: they are managed by gmail_client.py.
API_KEYS = {
    "ANTHROPIC_API_KEY": {
        "label": "Anthropic", "url": "https://platform.claude.com/settings/keys",
        "purpose": "Uses the Claude API, billed per use, instead of your Claude Code login",
    },
    "FIRECRAWL_API_KEY": {
        "label": "Firecrawl", "url": "https://firecrawl.dev", "purpose": "Find job postings",
    },
    "ZEROBOUNCE_API_KEY": {
        "label": "ZeroBounce", "url": "https://www.zerobounce.net", "purpose": "Verify email addresses",
    },
    "HUNTER_API_KEY": {
        "label": "Hunter", "url": "https://hunter.io/api-keys",
        "purpose": "Verify email addresses, if ZeroBounce isn't set",
    },
}

_lock = threading.RLock()


class SecretStoreError(Exception):
    """User-facing problem with the credential store."""


def _uses_keyring() -> bool:
    try:
        return keyring.get_keyring().priority > 0
    except Exception:  # noqa: BLE001 - a backend that can't even load is unusable
        return False


def _file():
    return DB_PATH.parent / "secrets.json"


def _read_file() -> dict:
    try:
        return json.loads(_file().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise SecretStoreError("Couldn't read data/secrets.json") from exc


def _write_file(data: dict) -> None:
    path = _file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    # Created private from the start, never briefly readable by others.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    tmp.replace(path)


def describe() -> str:
    if not _uses_keyring():
        return "data/secrets.json (not encrypted: no system credential store was found)"
    module = type(keyring.get_keyring()).__module__
    for part, name in (("Windows", "Windows Credential Manager"), ("macOS", "macOS Keychain")):
        if part in module:
            return name
    return "your system's credential store"


def get(name: str) -> str:
    """The secret, or "" when it isn't set."""
    from_env = os.getenv(name, "").strip()
    if from_env:
        return from_env
    with _lock:
        if not _uses_keyring():
            return _read_file().get(name, "")
        try:
            return keyring.get_password(SERVICE, name) or ""
        except KeyringError as exc:
            raise SecretStoreError(f"Couldn't read from {describe()}. Is it locked?") from exc


def put(name: str, value: str) -> None:
    with _lock:
        if not _uses_keyring():
            _write_file({**_read_file(), name: value})
            return
        try:
            keyring.set_password(SERVICE, name, value)
        except Exception as exc:  # noqa: BLE001 - Windows raises its own error type here
            raise SecretStoreError(f"Couldn't save to {describe()}") from exc


def delete(name: str) -> None:
    with _lock:
        if not _uses_keyring():
            data = _read_file()
            if data.pop(name, None) is not None:
                _write_file(data)
            return
        try:
            keyring.delete_password(SERVICE, name)
        except PasswordDeleteError:
            pass  # wasn't there
        except KeyringError as exc:
            raise SecretStoreError(f"Couldn't remove it from {describe()}") from exc


def status() -> list[dict]:
    """For Settings: which keys are set and where, never their values."""
    out = []
    for name, info in API_KEYS.items():
        source = "env" if os.getenv(name, "").strip() else "stored" if get(name) else ""
        out.append({"name": name, **info, "source": source})
    return out
