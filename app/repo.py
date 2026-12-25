"""Data access + serialization. Row shapes here match the JS objects the
frontend already renders (see static/index.html), so the UI layer barely
changed when the fake in-memory data was replaced with real API calls.
"""

import json
import sqlite3
from datetime import datetime, timezone
from html import escape, unescape

from app.claude_client import ClaudeResult


def safe_html(text: str) -> str:
    """Activity and notification text is shown as HTML and includes names
    that come from emails and web pages. Allows <strong> and nothing else.
    Unescaping first keeps text that was already escaped from doubling up."""
    out = escape(unescape(text))
    return out.replace("&lt;strong&gt;", "<strong>").replace("&lt;/strong&gt;", "</strong>")


def _fmt_ts(iso: str | None) -> str:
    if not iso:
        return "just now"
    try:
        # SQLite's datetime('now') stores UTC — treat it as such and convert
        # to this machine's local timezone before formatting for display.
        dt = datetime.strptime(iso, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).astimezone()
    except ValueError:
        return iso
    hour12 = dt.hour % 12 or 12
    ampm = "am" if dt.hour < 12 else "pm"
    return f"{dt.strftime('%b')} {dt.day:02d}, {hour12}:{dt.minute:02d}{ampm}"


def _fmt_date(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        dt = datetime.strptime(iso, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).astimezone()
    except ValueError:
        return iso
    return f"{dt.strftime('%b')} {dt.day:02d}, {dt.year}"


def serialize_run(row: sqlite3.Row) -> dict:
    return {
        "id": f"run_{row['id']}",
        "type": row["type"],
        "target": row["target"],
        "model": row["model"],
        "timestamp": _fmt_ts(row["created_at"]),
        "durationMs": row["duration_ms"],
        "tokensIn": row["tokens_in"],
        "tokensOut": row["tokens_out"],
        "status": row["status"],
        "prompt": row["prompt"],
        "thinking": row["thinking"],
        "result": row["result"],
    }


def serialize_activity(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    out = {
        "actor": row["actor"],
        "text": safe_html(row["text"]),
        "time": _fmt_ts(row["created_at"]),
        "log": None,
    }
    if row["run_id"]:
        run = conn.execute("SELECT * FROM runs WHERE id = ?", (row["run_id"],)).fetchone()
        if run:
            out["log"] = serialize_run(run)
    return out


def serialize_contact(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    try:
        email_candidates = json.loads(row["email_candidates"] or "[]")
    except (TypeError, ValueError):
        email_candidates = []
    return {
        "id": row["id"],
        "initials": row["initials"],
        "name": row["name"],
        "title": row["title"],
        "email": row["email"],
        "linkedinBody": row["linkedin_body"],
        "linkedinUrl": row["linkedin_url"],
        "patternNote": row["pattern_note"],
        "emailCandidates": email_candidates,
        "linkedinGenerateInProgress": bool(row["linkedin_generate_in_progress"]),
        "emailVerifyStatus": row["email_verify_status"],
        "emailVerifyDetail": row["email_verify_detail"],
    }


def _fmt_enriched_on(row: sqlite3.Row) -> str:
    """enriched_on stores a "{t}" placeholder where the enrich time goes,
    swapped in here from enriched_at so the displayed time is always
    accurate instead of a literal "just now" frozen at write time."""
    text = row["enriched_on"]
    if "{t}" not in text:
        return text
    when = _fmt_ts(row["enriched_at"]) if row["enriched_at"] else "previously"
    return text.replace("{t}", when)


def serialize_company(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    contacts = conn.execute(
        "SELECT * FROM contacts WHERE company_id = ? ORDER BY id ASC", (row["id"],)
    ).fetchall()
    activity = conn.execute(
        "SELECT * FROM activity WHERE company_id = ? ORDER BY id DESC", (row["id"],)
    ).fetchall()
    draft_versions = conn.execute(
        "SELECT body FROM company_draft_versions WHERE company_id = ? ORDER BY version_num ASC",
        (row["id"],),
    ).fetchall()
    return {
        "id": row["id"],
        "name": row["name"],
        "sub": row["sub"],
        "funding": row["funding"],
        "fundingAmount": row["funding_amount"],
        "fundingDate": row["funding_date"],
        "location": row["location"],
        "website": row["website"],
        "status": row["status"],
        "decision": row["decision"],
        "lastTouch": row["last_touch"] or "—",
        "dateAdded": _fmt_date(row["created_at"]),
        "dateAddedRaw": row["created_at"],
        "lastUpdated": _fmt_date(row["updated_at"]),
        "lastUpdatedRaw": row["updated_at"],
        "searchId": row["search_id"],
        "source": row["source"],
        "followupDate": row["followup_date"],
        "enrichedOn": _fmt_enriched_on(row),
        "notes": row["notes"],
        "notesOverview": row["notes_overview"],
        "postingContext": row["posting_context"],
        "inboxThreadId": row["inbox_thread_id"],
        "inboxSubject": row["inbox_subject"],
        "linkedinMessage": row["linkedin_message"],
        "replyVia": row["reply_via"],
        "reply": {k: v for k, v in json.loads(row["reply"]).items() if k in ("body", "to", "files", "warning", "inGmail", "sent")}
                 if row["reply"] else None,
        "archived": bool(row["archived"]),
        "activeContact": row["active_contact_id"],
        "enrichInProgress": bool(row["enrich_in_progress"]),
        "regenerateInProgress": bool(row["regenerate_in_progress"]),
        "draft": {
            "subject": row["draft_subject"],
            "currentVersion": row["draft_current_version"],
            "versions": [v["body"] for v in draft_versions] or [""],
        },
        "contacts": [serialize_contact(conn, c) for c in contacts],
        "activity": [serialize_activity(conn, a) for a in activity],
    }


def serialize_search(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "criteriaText": row["criteria_text"],
        "goalText": row["goal_text"],
        "hasFetched": bool(row["has_fetched"]),
    }


def log_run(conn: sqlite3.Connection, type_: str, target: str, result: ClaudeResult) -> int:
    cur = conn.execute(
        """INSERT INTO runs (type, target, model, duration_ms, tokens_in, tokens_out, status, prompt, thinking, result)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            type_, target, result.model, result.duration_ms, result.tokens_in, result.tokens_out,
            "success" if result.ok else "error",
            result.prompt, result.reasoning, result.error or (result.data and str(result.data)) or "",
        ),
    )
    return cur.lastrowid


def log_activity(conn: sqlite3.Connection, company_id: int, actor: str, text: str, run_id: int | None = None) -> None:
    conn.execute(
        "INSERT INTO activity (company_id, actor, text, run_id) VALUES (?, ?, ?, ?)",
        (company_id, actor, text, run_id),
    )


def add_notification(conn: sqlite3.Connection, icon: str, text: str, level: str = "info") -> None:
    conn.execute("INSERT INTO notifications (icon, text, level) VALUES (?, ?, ?)", (icon, text, level))


def touch_company(conn: sqlite3.Connection, company_id: int) -> None:
    """Bump a company's updated_at to now — call this from anywhere that
    changes state on the company itself or one of its contacts, so the table
    can be sorted by genuine last-activity rather than just created_at."""
    conn.execute("UPDATE companies SET updated_at = datetime('now') WHERE id = ?", (company_id,))
