"""SQLite connection and schema for Shortlist."""

import os
import re
import sqlite3
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

DB_PATH = Path(os.getenv("DB_PATH", "data/shortlist_app.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS searches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    criteria_text TEXT NOT NULL DEFAULT '',
    goal_text TEXT NOT NULL DEFAULT '',
    has_fetched INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS companies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    sub TEXT NOT NULL DEFAULT '',
    funding TEXT NOT NULL DEFAULT '',
    funding_amount TEXT NOT NULL DEFAULT '',
    funding_date TEXT NOT NULL DEFAULT '',
    location TEXT NOT NULL DEFAULT '',
    website TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'added',
    decision TEXT NOT NULL DEFAULT 'pursuing',
    last_touch TEXT,
    source TEXT NOT NULL DEFAULT 'Manually added',
    followup_date TEXT,
    enriched_on TEXT NOT NULL DEFAULT 'Not enriched yet',
    enriched_at TEXT,
    enrich_in_progress INTEGER NOT NULL DEFAULT 0,
    regenerate_in_progress INTEGER NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT '',
    notes_overview TEXT NOT NULL DEFAULT '',
    posting_context TEXT NOT NULL DEFAULT '',
    draft_subject TEXT NOT NULL DEFAULT '',
    draft_current_version INTEGER NOT NULL DEFAULT 1,
    active_contact_id INTEGER,
    archived INTEGER NOT NULL DEFAULT 0,
    search_id INTEGER REFERENCES searches(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    initials TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    linkedin_body TEXT NOT NULL DEFAULT '',
    linkedin_url TEXT NOT NULL DEFAULT '',
    pattern_note TEXT NOT NULL DEFAULT '',
    email_candidates TEXT NOT NULL DEFAULT '[]',
    linkedin_generate_in_progress INTEGER NOT NULL DEFAULT 0,
    email_verify_status TEXT NOT NULL DEFAULT 'unchecked',
    email_verify_detail TEXT NOT NULL DEFAULT '',
    draft_subject TEXT NOT NULL DEFAULT '',
    draft_current_version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS draft_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contact_id INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
    version_num INTEGER NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Email drafts moved from per-contact to per-company (one email addressed to
-- everyone at the org, rather than a separate personalized email per
-- founder). draft_versions above is legacy/unused going forward — kept in
-- place so old per-contact draft history isn't destroyed, just superseded.
CREATE TABLE IF NOT EXISTS company_draft_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    version_num INTEGER NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL,
    target TEXT NOT NULL,
    model TEXT NOT NULL,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'success',
    prompt TEXT NOT NULL DEFAULT '',
    thinking TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS activity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    actor TEXT NOT NULL,
    text TEXT NOT NULL,
    run_id INTEGER REFERENCES runs(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- One row per Gmail draft Shortlist created. outcome: NULL (nothing yet),
-- 'replied' or 'bounced'.
CREATE TABLE IF NOT EXISTS gmail_threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    draft_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    sent_at INTEGER,
    outcome TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Emails Check inbox has already looked at, so none is read twice. Only ids
-- are kept; company_id is set when the email became (or matched) a record.
CREATE TABLE IF NOT EXISTS inbox_messages (
    message_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    company_id INTEGER REFERENCES companies(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    icon TEXT NOT NULL,
    text TEXT NOT NULL,
    level TEXT NOT NULL DEFAULT 'info',
    unread INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

DEFAULT_SETTINGS = {
    "claude_mode": "cli",  # "cli" (Claude Code login) or "api" (ANTHROPIC_API_KEY)
    "resume_filename": "",
    "loom_url": "",
    "github_url": "",
    "portfolio_url": "",
    "default_criteria_text": "Seed to Series B startups, funding announced in the last 12 months, hiring remotely",
    "email_template": "",
    "email_template_posting": "",
    "email_signature": "",
    "looking_for": "",
    "availability_line": "",
}


def get_connection() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


# Columns added after the initial release. CREATE TABLE IF NOT EXISTS won't
# retrofit these onto a database that already exists, so they're added here
# via ALTER TABLE, guarded so it's safe to run on every startup.
MIGRATIONS = [
    ("companies", "funding_amount", "TEXT NOT NULL DEFAULT ''"),
    ("companies", "funding_date", "TEXT NOT NULL DEFAULT ''"),
    ("searches", "criteria_text", "TEXT NOT NULL DEFAULT ''"),
    ("contacts", "linkedin_url", "TEXT NOT NULL DEFAULT ''"),
    ("notifications", "level", "TEXT NOT NULL DEFAULT 'info'"),
    ("companies", "updated_at", "TEXT NOT NULL DEFAULT ''"),
    ("companies", "notes_overview", "TEXT NOT NULL DEFAULT ''"),
    ("companies", "draft_subject", "TEXT NOT NULL DEFAULT ''"),
    ("companies", "draft_current_version", "INTEGER NOT NULL DEFAULT 1"),
    ("companies", "enriched_at", "TEXT"),
    ("contacts", "email_candidates", "TEXT NOT NULL DEFAULT '[]'"),
    ("companies", "enrich_in_progress", "INTEGER NOT NULL DEFAULT 0"),
    ("companies", "regenerate_in_progress", "INTEGER NOT NULL DEFAULT 0"),
    ("contacts", "linkedin_generate_in_progress", "INTEGER NOT NULL DEFAULT 0"),
    ("contacts", "email_verify_status", "TEXT NOT NULL DEFAULT 'unchecked'"),
    ("contacts", "email_verify_detail", "TEXT NOT NULL DEFAULT ''"),
    ("searches", "goal_text", "TEXT NOT NULL DEFAULT ''"),
    ("companies", "posting_context", "TEXT NOT NULL DEFAULT ''"),
    ("companies", "inbox_thread_id", "TEXT NOT NULL DEFAULT ''"),
    ("companies", "inbox_subject", "TEXT NOT NULL DEFAULT ''"),
    ("companies", "reply", "TEXT NOT NULL DEFAULT ''"),  # JSON, see routers/reply.py
    ("companies", "linkedin_message", "TEXT NOT NULL DEFAULT ''"),  # pasted by the user
    ("companies", "reply_via", "TEXT NOT NULL DEFAULT ''"),  # 'linkedin', otherwise email
]


def _run_migrations(conn: sqlite3.Connection) -> None:
    for table, column, ddl in MIGRATIONS:
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    # Searches used to split criteria into funding_text + location_text —
    # collapse those into the single criteria_text field and drop them.
    search_cols = {row["name"] for row in conn.execute("PRAGMA table_info(searches)").fetchall()}
    if "funding_text" in search_cols or "location_text" in search_cols:
        conn.execute(
            """UPDATE searches SET criteria_text =
                 TRIM(COALESCE(funding_text, '') || ', ' || COALESCE(location_text, ''), ', ')
               WHERE criteria_text = ''"""
        )
        if "funding_text" in search_cols:
            conn.execute("ALTER TABLE searches DROP COLUMN funding_text")
        if "location_text" in search_cols:
            conn.execute("ALTER TABLE searches DROP COLUMN location_text")

    # 'added' is a new status introduced after 'researching' was the default —
    # companies still at that default with no enrich attempt yet were really
    # just added, never actively researched. One-time backfill only: this must
    # NOT re-run on every startup, or it would keep overwriting anyone who
    # manually sets a company back to 'researching' before enriching it.
    already_backfilled = conn.execute(
        "SELECT 1 FROM settings WHERE key = 'migrated_added_status'"
    ).fetchone()
    if not already_backfilled:
        conn.execute(
            "UPDATE companies SET status = 'added' WHERE status = 'researching' AND enriched_on = 'Not enriched yet'"
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('migrated_added_status', '1')"
        )

    # Backfill 'level' on notifications created before that column existed —
    # self-limiting (icon='⚠' rows only match while still at the 'info'
    # default), so safe to run on every startup.
    conn.execute("UPDATE notifications SET level = 'warning' WHERE icon = '⚠' AND level = 'info'")
    conn.execute("UPDATE notifications SET level = 'success' WHERE icon IN ('✓', '⚡', '⇧') AND level = 'info'")

    # Safety net: updated_at was added to an already-existing table via
    # ALTER TABLE, which can only take a constant default ('') - so the
    # live column default is permanently stuck at '' regardless of what
    # this file's CREATE TABLE says. Every INSERT now sets updated_at
    # explicitly to sidestep that, but this stays as a self-limiting
    # backfill (only ever matches genuinely-empty rows) in case anything
    # is ever missed, so it's safe to run on every startup.
    conn.execute("UPDATE companies SET updated_at = created_at WHERE updated_at = '' OR updated_at IS NULL")

    # updated_at just got added — ALTER TABLE can only backfill it to a
    # constant ('') since SQLite rejects non-constant ADD COLUMN defaults.
    # One-time only: set every existing row's real starting value to
    # created_at here, then never touch it again so genuine future updates
    # aren't clobbered back.
    already_backfilled_updated_at = conn.execute(
        "SELECT 1 FROM settings WHERE key = 'migrated_updated_at_backfill'"
    ).fetchone()
    if not already_backfilled_updated_at:
        conn.execute("UPDATE companies SET updated_at = created_at")
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('migrated_updated_at_backfill', '1')"
        )

    # Email drafts moved from per-contact to per-company. One-time only:
    # carry over each company's active (or first) contact's existing draft
    # as its new company-level draft, so already-generated emails from
    # before this change aren't just lost.
    already_migrated_drafts = conn.execute(
        "SELECT 1 FROM settings WHERE key = 'migrated_company_drafts'"
    ).fetchone()
    if not already_migrated_drafts:
        companies_needing_draft = conn.execute(
            "SELECT id, active_contact_id FROM companies WHERE draft_subject = ''"
        ).fetchall()
        for c in companies_needing_draft:
            contact_id = c["active_contact_id"]
            if not contact_id:
                first = conn.execute(
                    "SELECT id FROM contacts WHERE company_id = ? ORDER BY id ASC LIMIT 1", (c["id"],)
                ).fetchone()
                contact_id = first["id"] if first else None
            if not contact_id:
                continue
            contact = conn.execute("SELECT * FROM contacts WHERE id = ?", (contact_id,)).fetchone()
            if not contact or not contact["draft_subject"]:
                continue
            versions = conn.execute(
                "SELECT version_num, body FROM draft_versions WHERE contact_id = ? ORDER BY version_num ASC",
                (contact_id,),
            ).fetchall()
            if not versions:
                continue
            conn.execute(
                "UPDATE companies SET draft_subject = ?, draft_current_version = ? WHERE id = ?",
                (contact["draft_subject"], contact["draft_current_version"], c["id"]),
            )
            for v in versions:
                conn.execute(
                    "INSERT INTO company_draft_versions (company_id, version_num, body) VALUES (?, ?, ?)",
                    (c["id"], v["version_num"], v["body"]),
                )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('migrated_company_drafts', '1')"
        )

    # enriched_on used to bake a literal "just now" into the stored string at
    # enrich time, so it displayed "just now" forever instead of the real
    # elapsed time. Now enriched_on stores a "{t}" placeholder in its place,
    # and enriched_at holds the real timestamp; serialize_company() swaps
    # "{t}" for a formatted enriched_at at read time. One-time only: backfill
    # enriched_at from updated_at (best available proxy for when the last
    # enrich happened) for companies enriched before this change, and swap
    # their stored "just now" text for the new placeholder.
    already_migrated_enriched_at = conn.execute(
        "SELECT 1 FROM settings WHERE key = 'migrated_enriched_at'"
    ).fetchone()
    if not already_migrated_enriched_at:
        conn.execute(
            "UPDATE companies SET enriched_at = updated_at "
            "WHERE enriched_on != 'Not enriched yet' AND enriched_at IS NULL"
        )
        conn.execute(
            "UPDATE companies SET enriched_on = REPLACE(enriched_on, 'just now', '{t}') "
            "WHERE enriched_on LIKE '%just now%'"
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('migrated_enriched_at', '1')"
        )

    # The AI used to write its own closing signature, which let it drift
    # from the sender's real name (see app/routers/companies.py - the
    # signature is now appended by the app itself, never model-generated).
    # One-time only: seed the new email_signature setting by pulling the
    # trailing "Best,\n..." block out of whatever reference template was
    # already saved, so existing users don't have to redo that by hand.
    already_migrated_signature = conn.execute(
        "SELECT 1 FROM settings WHERE key = 'migrated_email_signature'"
    ).fetchone()
    if not already_migrated_signature:
        template_row = conn.execute("SELECT value FROM settings WHERE key = 'email_template'").fetchone()
        template = (template_row["value"] if template_row else "") or ""
        signature = ""
        lines = template.split("\n")
        for i in range(len(lines) - 1, -1, -1):
            if re.match(r"^(Best|Regards|Warm regards|Warmly|Sincerely|Cheers|Thanks),?\s*$", lines[i].strip(), re.I):
                signature = "\n".join(lines[i:]).strip()
                break
        if signature:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES ('email_signature', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (signature,),
            )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('migrated_email_signature', '1')"
        )

    # One-time only: drafts generated before signatures became deterministic
    # may have the AI's own hallucinated sign-off baked into their stored
    # body (e.g. a wrong sender name). Retroactively strip whatever closing
    # they have and reapply the real signature, so already-generated drafts
    # self-heal on the next server start rather than staying wrong until
    # someone happens to hit Regenerate on that specific company.
    already_migrated_draft_signatures = conn.execute(
        "SELECT 1 FROM settings WHERE key = 'migrated_draft_signatures'"
    ).fetchone()
    if not already_migrated_draft_signatures:
        current_signature_row = conn.execute("SELECT value FROM settings WHERE key = 'email_signature'").fetchone()
        current_signature = (current_signature_row["value"] if current_signature_row else "") or ""
        for row in conn.execute("SELECT id, body FROM company_draft_versions").fetchall():
            lines = (row["body"] or "").split("\n")
            stripped = row["body"] or ""
            for i in range(len(lines) - 1, -1, -1):
                if re.match(r"^(Best|Regards|Warm regards|Warmly|Sincerely|Cheers|Thanks),?\s*$", lines[i].strip(), re.I):
                    stripped = "\n".join(lines[:i]).rstrip()
                    break
            new_body = f"{stripped}\n\n{current_signature}" if current_signature else stripped
            if new_body != row["body"]:
                conn.execute("UPDATE company_draft_versions SET body = ? WHERE id = ?", (new_body, row["id"]))
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('migrated_draft_signatures', '1')"
        )

    # Enrich used to store the model's literal email-pattern example (e.g.
    # "first.last@domain.com") directly as a contact's email instead of
    # substituting their real name into it - see app/email_patterns.py,
    # which now does that substitution deterministically for every new
    # Enrich run. One-time only: repair contacts already saved with the
    # literal, unsubstituted pattern as their email (detected by the local
    # part before "@" being an exact known pattern label), using the
    # domain from that same broken address, which is genuinely correct.
    already_migrated_email_patterns = conn.execute(
        "SELECT 1 FROM settings WHERE key = 'migrated_email_patterns'"
    ).fetchone()
    if not already_migrated_email_patterns:
        import json as _json

        from app.email_patterns import PATTERN_TEMPLATES, build_candidate_email, normalize_pattern_key

        for row in conn.execute("SELECT id, name, email, email_candidates FROM contacts").fetchall():
            name = row["name"] or ""
            current_email = row["email"] or ""
            local, _, domain_part = current_email.partition("@")
            fixed_email = current_email
            if domain_part and normalize_pattern_key(local) in PATTERN_TEMPLATES:
                rebuilt = build_candidate_email(local, name, domain_part)
                if rebuilt:
                    fixed_email = rebuilt

            try:
                candidates = _json.loads(row["email_candidates"] or "[]")
            except (TypeError, ValueError):
                candidates = []
            candidates_changed = False
            for cand in candidates if isinstance(candidates, list) else []:
                pattern = cand.get("pattern", "") if isinstance(cand, dict) else ""
                _, _, cand_domain = pattern.partition("@")
                domain_for_cand = cand_domain or domain_part
                if domain_for_cand:
                    rebuilt = build_candidate_email(pattern, name, domain_for_cand)
                    if rebuilt and cand.get("email") != rebuilt:
                        cand["email"] = rebuilt
                        candidates_changed = True

            if fixed_email != current_email or candidates_changed:
                conn.execute(
                    "UPDATE contacts SET email = ?, email_candidates = ? WHERE id = ?",
                    (fixed_email, _json.dumps(candidates), row["id"]),
                )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('migrated_email_patterns', '1')"
        )

    # *_in_progress flags let the UI survive a page reload while an Enrich/
    # Regenerate/LinkedIn-generate call is still running server-side. Reset
    # unconditionally on every startup (not just migrations) - if the app
    # is only just starting, nothing can genuinely be mid-flight from this
    # process's perspective, so any flag still set is a leftover from a
    # process that died mid-request (e.g. an uvicorn --reload restart).
    conn.execute("UPDATE companies SET enrich_in_progress = 0, regenerate_in_progress = 0")
    conn.execute("UPDATE contacts SET linkedin_generate_in_progress = 0")


def init_db() -> None:
    conn = get_connection()
    try:
        conn.executescript(SCHEMA)
        _run_migrations(conn)
        for key, value in DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (key, value),
            )
        conn.commit()
    finally:
        conn.close()
