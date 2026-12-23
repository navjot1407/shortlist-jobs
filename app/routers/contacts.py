from html import escape

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.claude_client import ask_json
from app.db import get_connection
from app.repo import log_activity, log_run, serialize_company, touch_company
from app.email_verify import verify_email
from app.routers.companies import _get_settings, _kit_line

router = APIRouter(prefix="/api/contacts", tags=["contacts"])


class ContactPatch(BaseModel):
    name: str | None = None
    title: str | None = None
    email: str | None = None
    linkedinUrl: str | None = None


@router.patch("/{contact_id}")
def patch_contact(contact_id: int, body: ContactPatch):
    conn = get_connection()
    try:
        contact = conn.execute("SELECT * FROM contacts WHERE id = ?", (contact_id,)).fetchone()
        if not contact:
            raise HTTPException(404, "Contact not found")
        new_email = body.email if body.email is not None else contact["email"]
        email_changed = body.email is not None and body.email != contact["email"]
        pattern_note = "manually corrected" if email_changed else contact["pattern_note"]
        # A human-corrected email supersedes whatever confidence the AI had
        # in its own guesses - showing stale percentages (or a stale verify
        # result for the OLD address) next to a manual fix would be
        # misleading, so drop both.
        email_candidates = "[]" if email_changed else contact["email_candidates"]
        verify_status = "unchecked" if email_changed else contact["email_verify_status"]
        verify_detail = "" if email_changed else contact["email_verify_detail"]
        conn.execute(
            "UPDATE contacts SET name = ?, title = ?, email = ?, linkedin_url = ?, pattern_note = ?, "
            "email_candidates = ?, email_verify_status = ?, email_verify_detail = ? WHERE id = ?",
            (
                body.name if body.name is not None else contact["name"],
                body.title if body.title is not None else contact["title"],
                new_email,
                body.linkedinUrl if body.linkedinUrl is not None else contact["linkedin_url"],
                pattern_note,
                email_candidates,
                verify_status,
                verify_detail,
                contact_id,
            ),
        )
        if email_changed:
            log_activity(conn, contact["company_id"], "you", f"corrected email for <strong>{contact['name']}</strong>")
        touch_company(conn, contact["company_id"])
        conn.commit()
        row = conn.execute("SELECT * FROM companies WHERE id = ?", (contact["company_id"],)).fetchone()
        return serialize_company(conn, row)
    finally:
        conn.close()


@router.post("/{contact_id}/generate-linkedin")
def generate_linkedin_message(contact_id: int):
    """LinkedIn messages are opt-in, generated on demand here rather than
    automatically for every contact during Enrich - see companies.py."""
    conn = get_connection()
    try:
        contact = conn.execute("SELECT * FROM contacts WHERE id = ?", (contact_id,)).fetchone()
        if not contact:
            raise HTTPException(404, "Contact not found")
        conn.execute("UPDATE contacts SET linkedin_generate_in_progress = 1 WHERE id = ?", (contact_id,))
        conn.commit()
        company = conn.execute("SELECT * FROM companies WHERE id = ?", (contact["company_id"],)).fetchone()
        settings = _get_settings(conn)

        prompt = (
            f"Draft a short, personalized LinkedIn connection message from the sender to "
            f"{contact['name']}" + (f", {contact['title']}," if contact["title"] else "") +
            f" at {company['name']}" + (f" ({company['sub']})" if company["sub"] else "") + ". "
            f"The sender's outreach kit: {_kit_line(settings)}. "
            "Keep it brief (2-4 sentences), warm, and specific to this person and company - not "
            "generic boilerplate. Never use an em dash (—) anywhere - use a comma, period, or "
            "plain hyphen (-) instead."
        )
        schema = 'Schema: {"reasoning": str, "message": str}'
        result = ask_json(prompt, schema, allow_web_search=True, label=f"Generate LinkedIn: {contact['name']}")
        run_id = log_run(conn, "Generate LinkedIn", contact["name"], result)

        if result.ok and result.data and result.data.get("message"):
            conn.execute("UPDATE contacts SET linkedin_body = ? WHERE id = ?", (result.data["message"], contact_id))
            log_activity(conn, contact["company_id"], "claude:your edit",
                         f"generated LinkedIn message for <strong>{contact['name']}</strong>", run_id)
        else:
            log_activity(conn, contact["company_id"], "claude:your edit",
                         f"tried to generate a LinkedIn message for <strong>{contact['name']}</strong> but the call failed", run_id)

        conn.execute("UPDATE contacts SET linkedin_generate_in_progress = 0 WHERE id = ?", (contact_id,))
        touch_company(conn, contact["company_id"])
        conn.commit()
        row = conn.execute("SELECT * FROM companies WHERE id = ?", (contact["company_id"],)).fetchone()
        return serialize_company(conn, row)
    finally:
        conn.close()


@router.post("/{contact_id}/verify-email")
def verify_contact_email(contact_id: int):
    """Confirms a pattern-guessed email is actually deliverable before it's
    trusted enough to send to - see app/email_verify.py, which picks
    ZeroBounce or Hunter depending on which API key is set in .env. With
    neither configured, this still succeeds but stores an "error" status
    explaining that."""
    conn = get_connection()
    try:
        contact = conn.execute("SELECT * FROM contacts WHERE id = ?", (contact_id,)).fetchone()
        if not contact:
            raise HTTPException(404, "Contact not found")
        if not contact["email"]:
            raise HTTPException(400, "This contact has no email to verify")

        result = verify_email(contact["email"])
        conn.execute(
            "UPDATE contacts SET email_verify_status = ?, email_verify_detail = ? WHERE id = ?",
            (result["status"], result["detail"], contact_id),
        )
        if result["status"] != "error":
            log_activity(conn, contact["company_id"], "you",
                         f"verified email for <strong>{contact['name']}</strong>: {escape(result['detail'])}")
        touch_company(conn, contact["company_id"])
        conn.commit()
        row = conn.execute("SELECT * FROM companies WHERE id = ?", (contact["company_id"],)).fetchone()
        return serialize_company(conn, row)
    finally:
        conn.close()
