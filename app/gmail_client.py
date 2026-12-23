"""Gmail access: Google sign-in (OAuth with PKCE), creating drafts, and
reading the threads those drafts started.

Google has no "drafts only" permission: gmail.compose technically allows
sending too. This module deliberately has no send function - the user sends
each email from Gmail.
"""

import base64
import hashlib
import json
import re
import secrets
import threading
import time
from email.message import EmailMessage
from email.utils import parseaddr
from html import escape, unescape
from urllib.parse import urlencode

import httpx

from app import secret_store
from app.db import DB_PATH

SCOPES = [
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.readonly",
]
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
API_URL = "https://gmail.googleapis.com/gmail/v1/users/me"
UPLOAD_URL = "https://gmail.googleapis.com/upload/gmail/v1/users/me"
LOGIN_TTL_SECONDS = 600

_pending: dict[str, dict] = {}  # OAuth state -> login in progress
_refresh_lock = threading.Lock()
_access: dict = {}  # current access token; short-lived, so memory only

CLIENT, SIGN_IN = "GMAIL_CLIENT", "GMAIL_SIGN_IN"  # names in the secret store


class GmailError(Exception):
    """User-facing Gmail problem."""


class GmailNotConnected(GmailError):
    pass


def _read(name: str) -> dict | None:
    try:
        return json.loads(secret_store.get(name))
    except ValueError:
        return None


def _write(name: str, data: dict) -> None:
    secret_store.put(name, json.dumps(data))


def migrate_files() -> None:
    """Moves a sign-in saved as plain files by an earlier version into the
    secret store. Each file is deleted only once its copy reads back."""
    for filename, name, keys in (
        ("gmail_client.json", CLIENT, ("client_id", "client_secret")),
        ("gmail_token.json", SIGN_IN, ("refresh_token", "address")),
    ):
        path = DB_PATH.parent / filename
        if not path.is_file():
            continue
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
            data = {k: old[k] for k in keys}
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if not _read(name):
            _write(name, data)
        if _read(name):
            path.unlink()


def _http() -> httpx.Client:
    return httpx.Client(timeout=30)


def _request(method: str, url: str, **kwargs) -> httpx.Response:
    try:
        with _http() as client:
            return client.request(method, url, **kwargs)
    except httpx.HTTPError as exc:
        raise GmailError("Couldn't reach Google. Check your internet connection and try again") from exc


# ── Connection ──────────────────────────────────────────

def save_client(content: bytes) -> None:
    """Stores the OAuth client JSON downloaded from Google Cloud."""
    try:
        data = json.loads(content)
    except ValueError:
        raise GmailError("That isn't a JSON file. Use the one downloaded from Google Cloud") from None
    if isinstance(data, dict) and "web" in data:
        raise GmailError('That is a "Web application" client. Create one of type "Desktop app" instead')
    installed = data.get("installed") if isinstance(data, dict) else None
    if not isinstance(installed, dict) or not installed.get("client_id") or not installed.get("client_secret"):
        raise GmailError("That file isn't a Google OAuth client for a Desktop app")
    # Only these two values are kept; endpoints stay hard-coded above, so a
    # tampered file can't redirect tokens elsewhere.
    _write(CLIENT, {"client_id": installed["client_id"], "client_secret": installed["client_secret"]})


def status() -> dict:
    token = _read(SIGN_IN) or {}
    return {
        "configured": _read(CLIENT) is not None,
        "connected": bool(token.get("refresh_token")),
        "address": token.get("address", ""),
    }


def begin_login(redirect_uri: str, return_to: str) -> str:
    client = _read(CLIENT)
    if not client:
        raise GmailError("Upload your Google credentials file first")
    now = time.time()
    for key in [k for k, v in _pending.items() if now - v["at"] > LOGIN_TTL_SECONDS]:
        _pending.pop(key, None)
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    _pending[state] = {"verifier": verifier, "redirect_uri": redirect_uri, "return_to": return_to, "at": now}
    return AUTH_URL + "?" + urlencode({
        "client_id": client["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })


def take_pending(state: str) -> dict:
    pending = _pending.pop(state or "", None)
    if not pending or time.time() - pending["at"] > LOGIN_TTL_SECONDS:
        raise GmailError("This sign-in link has expired. Start again from Settings")
    return pending


def finish_login(code: str, pending: dict) -> str:
    client = _read(CLIENT)
    if not client:
        raise GmailError("Upload your Google credentials file first")
    resp = _request("POST", TOKEN_URL, data={
        "grant_type": "authorization_code",
        "code": code,
        "client_id": client["client_id"],
        "client_secret": client["client_secret"],
        "redirect_uri": pending["redirect_uri"],
        "code_verifier": pending["verifier"],
    })
    if resp.status_code != 200:
        raise GmailError("Google didn't accept the sign-in. Try connecting again")
    data = resp.json()
    if not set(SCOPES) <= set(data.get("scope", "").split()):
        raise GmailError("Both Gmail permissions are needed. Connect again and tick both boxes")
    if not data.get("refresh_token"):
        raise GmailError("Google didn't return a lasting sign-in. Try connecting again")
    profile = _request("GET", f"{API_URL}/profile", headers={"Authorization": f"Bearer {data['access_token']}"})
    if profile.status_code != 200:
        raise GmailError(_api_error(profile))
    address = profile.json().get("emailAddress", "")
    _write(SIGN_IN, {"refresh_token": data["refresh_token"], "address": address})
    _remember(data)
    return address


def _remember(data: dict) -> None:
    _access.update(token=data["access_token"], expires_at=time.time() + int(data.get("expires_in", 0)))


def disconnect() -> bool:
    """Forgets the sign-in here, and asks Google to revoke it. Returns
    whether Google confirmed the revocation."""
    token = _read(SIGN_IN)
    secret_store.delete(SIGN_IN)
    _access.clear()
    if not token or not token.get("refresh_token"):
        return True
    try:
        return _request("POST", REVOKE_URL, data={"token": token["refresh_token"]}).status_code == 200
    except GmailError:
        return False


def _access_token(force: bool = False) -> str:
    with _refresh_lock:
        token, client = _read(SIGN_IN), _read(CLIENT)
        if not token or not token.get("refresh_token") or not client:
            raise GmailNotConnected("Gmail isn't connected. Connect it in Settings first")
        if not force and _access.get("expires_at", 0) - 60 > time.time():
            return _access["token"]
        resp = _request("POST", TOKEN_URL, data={
            "grant_type": "refresh_token",
            "refresh_token": token["refresh_token"],
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
        })
        if resp.status_code != 200:
            if "invalid_grant" in resp.text:
                secret_store.delete(SIGN_IN)
                _access.clear()
                raise GmailNotConnected("Your Gmail sign-in expired or was revoked. Connect again in Settings")
            raise GmailError(f"Google couldn't refresh the sign-in (error {resp.status_code}). Try again")
        _remember(resp.json())
        return _access["token"]


def _api_error(resp: httpx.Response) -> str:
    try:
        message = resp.json()["error"]["message"]
    except (ValueError, KeyError, TypeError):
        message = resp.text[:200]
    return f"Gmail returned an error ({resp.status_code}): {message}"


def _api(method: str, url: str, extra_headers: dict | None = None, **kwargs) -> httpx.Response:
    for attempt in range(2):
        headers = {"Authorization": f"Bearer {_access_token(force=attempt > 0)}", **(extra_headers or {})}
        resp = _request(method, url, headers=headers, **kwargs)
        if resp.status_code != 401:
            return resp
    raise GmailNotConnected("Gmail rejected the sign-in. Connect again in Settings")


# ── Drafts ──────────────────────────────────────────────

_LINK_RE = re.compile(
    r"\[([^\]]+)\]\((https?://[^\s)]+|www\.[^\s)]+)\)"  # [label](url)
    r"|(https?://[^\s<]+|www\.[^\s<]+)"                  # bare URL
)


def _href(url: str) -> str:
    return url if url.startswith("http") else "https://" + url


def _plain(body: str) -> str:
    return _LINK_RE.sub(lambda m: f"{m[1]} ({_href(m[2])})" if m[1] else m[0], body)


def _html(body: str) -> str:
    """Same links as linkify() in static/index.html, so the draft in Gmail
    looks like the one shown in the app."""
    out, pos = [], 0
    for m in _LINK_RE.finditer(body):
        out.append(escape(body[pos:m.start()]))
        if m[1]:
            label, url, trail = m[1], m[2], ""
        else:
            url = m[3].rstrip(".,!?;:)")
            label, trail = url, m[3][len(url):]
        out.append(f'<a href="{escape(_href(url))}">{escape(label)}</a>{escape(trail)}')
        pos = m.end()
    out.append(escape(body[pos:]))
    return "<div>" + "".join(out).replace("\n", "<br>\n") + "</div>"


def build_message(to: list[str], subject: str, body: str, attachment: tuple[str, bytes] | None,
                  reply_to: dict | None = None) -> bytes:
    msg = EmailMessage()
    if reply_to and reply_to["message_id"]:
        msg["In-Reply-To"] = reply_to["message_id"]
        msg["References"] = " ".join([*reply_to["references"], reply_to["message_id"]])
    msg["To"] = ", ".join(to)
    msg["Subject"] = " ".join(subject.split())
    body = body.replace("\r\n", "\n")
    msg.set_content(_plain(body))
    msg.add_alternative(_html(body), subtype="html")
    if attachment:
        filename, content = attachment
        msg.add_attachment(content, maintype="application", subtype="pdf", filename=filename)
    # Python would otherwise encode message ids longer than a line, which
    # breaks threading in the recipient's mail app.
    return msg.as_bytes(policy=msg.policy.clone(max_line_length=990))


def create_draft(to: list[str], subject: str, body: str, attachment: tuple[str, bytes] | None,
                 reply_to: dict | None = None) -> dict:
    """Returns {"draft_id", "thread_id"}. Never sends. `reply_to` is
    {"thread_id", "message_id", "references"} to continue a conversation."""
    message = build_message(to, subject, body, attachment, reply_to)
    kind, content, content_type = "media", message, "message/rfc822"
    if reply_to:
        boundary = secrets.token_hex(16)
        meta = json.dumps({"message": {"threadId": reply_to["thread_id"]}}).encode()
        content = (b"--%b\r\nContent-Type: application/json\r\n\r\n%b\r\n--%b\r\nContent-Type: message/rfc822\r\n\r\n%b\r\n--%b--"
                   % (boundary.encode(), meta, boundary.encode(), message, boundary.encode()))
        kind, content_type = "multipart", f"multipart/related; boundary={boundary}"
    # The upload endpoint takes the raw message, so a large attachment isn't
    # subject to the much smaller limit on ordinary JSON requests.
    resp = _api(
        "POST", UPLOAD_URL + "/drafts?uploadType=" + kind,
        content=content, extra_headers={"Content-Type": content_type},
    )
    if resp.status_code != 200:
        raise GmailError(_api_error(resp))
    data = resp.json()
    return {"draft_id": data["id"], "thread_id": data["message"]["threadId"]}


# ── Replies ─────────────────────────────────────────────

def check_thread(thread_id: str, since: int = 0) -> dict:
    """{"sent_at": epoch seconds or None, "outcome": "replied" | "bounced" | None}

    Messages before `since` are ignored: when Shortlist drafted a reply, the
    conversation already had messages in it.

    Only headers are requested, never message contents. Automatic replies
    (out of office) don't count as a reply."""
    resp = _api("GET", f"{API_URL}/threads/{thread_id}", params={
        "format": "metadata", "metadataHeaders": ["From", "Auto-Submitted"],
    })
    if resp.status_code == 404:  # draft deleted before sending
        return {"sent_at": None, "outcome": None}
    if resp.status_code != 200:
        raise GmailError(_api_error(resp))
    sent_at, replied, bounced = None, False, False
    for message in resp.json().get("messages", []):
        labels = message.get("labelIds", [])
        if "DRAFT" in labels or int(message["internalDate"]) // 1000 < since:
            continue
        if "SENT" in labels:
            sent_at = sent_at or int(message["internalDate"]) // 1000
            continue
        headers = {h["name"].lower(): h["value"].lower() for h in message.get("payload", {}).get("headers", [])}
        if "mailer-daemon@" in headers.get("from", "") or "postmaster@" in headers.get("from", ""):
            bounced = True
        elif headers.get("auto-submitted", "no") == "no":
            replied = True
    return {"sent_at": sent_at, "outcome": "replied" if replied else "bounced" if bounced else None}


# ── Inbox ───────────────────────────────────────────────

def list_inbox(since: int) -> list[dict]:
    """[{"id", "threadId"}] for mail received since an epoch time, newest
    first. Gmail leaves out spam and trash by default."""
    out, page = [], None
    for _ in range(10):
        params = {"q": f"after:{since} -in:sent -in:drafts -in:chats", "maxResults": 500}
        if page:
            params["pageToken"] = page
        resp = _api("GET", f"{API_URL}/messages", params=params)
        if resp.status_code != 200:
            raise GmailError(_api_error(resp))
        data = resp.json()
        out += data.get("messages", [])
        page = data.get("nextPageToken")
        if not page:
            break
    return out


def _get_message(message_id: str, params: dict) -> dict:
    resp = _api("GET", f"{API_URL}/messages/{message_id}", params=params)
    if resp.status_code != 200:
        raise GmailError(_api_error(resp))
    return resp.json()


def get_summary(message_id: str) -> dict:
    data = _get_message(message_id, {"format": "metadata", "metadataHeaders": ["From", "Subject"]})
    headers = {h["name"].lower(): h["value"] for h in data.get("payload", {}).get("headers", [])}
    return {
        "id": data["id"], "thread_id": data["threadId"], "date": int(data["internalDate"]) // 1000,
        "from": headers.get("from", ""), "subject": headers.get("subject", ""),
        "snippet": unescape(data.get("snippet", "")),
    }


def _text_and_files(payload: dict) -> tuple[str, list[dict]]:
    """The email's text (its plain part, or the HTML part with tags removed)
    and its attached files, which aren't downloaded here."""
    found = {"text/plain": "", "text/html": ""}
    parts, files = [payload], []
    while parts:
        part = parts.pop(0)
        parts += part.get("parts", [])
        kind, data = part.get("mimeType"), part.get("body", {}).get("data")
        if kind in found and data and not part.get("filename"):
            found[kind] += _b64(data).decode("utf-8", "replace")
        elif part.get("filename"):
            headers = {h["name"].lower(): h["value"] for h in part.get("headers", [])}
            # Images shown within the text are logos and signatures.
            inline = "content-id" in headers or headers.get("content-disposition", "").lower().startswith("inline")
            if not (inline and (kind or "").startswith("image/")):
                body = part.get("body", {})
                files.append({"name": part["filename"], "size": body.get("size", 0),
                              "id": body.get("attachmentId"), "data": body.get("data")})
    if found["text/plain"].strip():
        return found["text/plain"].strip(), files
    page = re.sub(r"(?is)<(script|style|head)\b.*?</\1\s*>", " ", found["text/html"])
    page = unescape(re.sub(r"(?s)<[^>]+>", " ", page))
    return " ".join(page.split()), files


def _b64(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def get_text(message_id: str) -> str:
    return _text_and_files(_get_message(message_id, {"format": "full"}).get("payload", {}))[0]


def get_attachment(message_id: str, attachment: dict) -> bytes:
    if attachment["data"]:
        return _b64(attachment["data"])
    resp = _api("GET", f"{API_URL}/messages/{message_id}/attachments/{attachment['id']}")
    if resp.status_code != 200:
        raise GmailError(_api_error(resp))
    return _b64(resp.json().get("data", ""))


def get_thread(thread_id: str) -> list[dict]:
    """Every message in a conversation, oldest first, without drafts."""
    resp = _api("GET", f"{API_URL}/threads/{thread_id}", params={"format": "full"})
    if resp.status_code == 404:
        return []
    if resp.status_code != 200:
        raise GmailError(_api_error(resp))
    out = []
    for m in resp.json().get("messages", []):
        labels = m.get("labelIds", [])
        if "DRAFT" in labels or "TRASH" in labels:
            continue
        headers = {h["name"].lower(): h["value"] for h in m.get("payload", {}).get("headers", [])}
        text, files = _text_and_files(m.get("payload", {}))
        ids = re.findall(r"<[^<>\s]+>", headers.get("message-id", ""))
        out.append({
            "id": m["id"], "mine": "SENT" in labels, "from": headers.get("from", ""),
            "reply_to": parseaddr(headers.get("reply-to") or headers.get("from", ""))[1].strip(),
            "subject": " ".join(headers.get("subject", "").split()), "message_id": ids[0] if ids else "",
            "references": re.findall(r"<[^<>\s]+>", headers.get("references", ""))[-20:],
            "text": text, "attachments": files,
        })
    return out
