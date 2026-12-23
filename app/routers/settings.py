from fastapi import APIRouter, HTTPException, UploadFile
from pydantic import BaseModel

from app import attachments, gmail_client, secret_store
from app.claude_client import current_mode
from app.db import get_connection
from app.routers import inbox

router = APIRouter(prefix="/api/settings", tags=["settings"])


@router.get("")
def get_settings():
    conn = get_connection()
    try:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
        s = {r["key"]: r["value"] for r in rows}
        return {
            "claudeMode": current_mode(),  # live detection, not a stored preference — see README
            "gmail": gmail_client.status(),
            "inbox": inbox.status(),
            "apiKeys": secret_store.status(),
            "secretStore": secret_store.describe(),
            "resumeFilename": s.get("resume_filename", ""),
            "resumeReady": attachments.resume_ready(),
            "loomUrl": s.get("loom_url", ""),
            "githubUrl": s.get("github_url", ""),
            "portfolioUrl": s.get("portfolio_url", ""),
            "defaultCriteriaText": s.get("default_criteria_text", ""),
            "emailTemplate": s.get("email_template", ""),
            "emailTemplatePosting": s.get("email_template_posting", ""),
            "emailSignature": s.get("email_signature", ""),
            "lookingFor": s.get("looking_for", ""),
            "availabilityLine": s.get("availability_line", ""),
        }
    finally:
        conn.close()


class SettingsPatch(BaseModel):
    resumeFilename: str | None = None
    loomUrl: str | None = None
    githubUrl: str | None = None
    portfolioUrl: str | None = None
    defaultCriteriaText: str | None = None
    emailTemplate: str | None = None
    emailTemplatePosting: str | None = None
    emailSignature: str | None = None
    lookingFor: str | None = None
    availabilityLine: str | None = None


FIELD_TO_KEY = {
    "resumeFilename": "resume_filename",
    "loomUrl": "loom_url",
    "githubUrl": "github_url",
    "portfolioUrl": "portfolio_url",
    "defaultCriteriaText": "default_criteria_text",
    "emailTemplate": "email_template",
    "emailTemplatePosting": "email_template_posting",
    "emailSignature": "email_signature",
    "lookingFor": "looking_for",
    "availabilityLine": "availability_line",
}


class SecretBody(BaseModel):
    value: str


def _check_key_name(name: str) -> None:
    if name not in secret_store.API_KEYS:
        raise HTTPException(404, "Unknown key")


@router.put("/keys/{name}")
def save_key(name: str, body: SecretBody):
    _check_key_name(name)
    value = body.value.strip()
    if not value or len(value) > 500 or not value.isascii() or any(c.isspace() or not c.isprintable() for c in value):
        raise HTTPException(400, "That doesn't look like an API key")
    secret_store.put(name, value)
    return get_settings()


@router.delete("/keys/{name}")
def delete_key(name: str):
    _check_key_name(name)
    secret_store.delete(name)
    return get_settings()


def _set_resume_filename(name: str) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('resume_filename', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (name,),
        )
        conn.commit()
    finally:
        conn.close()


@router.post("/resume")
def upload_resume(file: UploadFile):
    try:
        attachments.save_resume(file.file.read(attachments.MAX_RESUME_BYTES + 1))
    except attachments.AttachmentError as exc:
        raise HTTPException(400, str(exc))
    _set_resume_filename(attachments.clean_filename(file.filename))
    return get_settings()


@router.delete("/resume")
def delete_resume():
    attachments.remove_resume()
    _set_resume_filename("")
    return get_settings()


@router.patch("")
def patch_settings(body: SettingsPatch):
    conn = get_connection()
    try:
        for field, key in FIELD_TO_KEY.items():
            value = getattr(body, field)
            if value is not None:
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )
        conn.commit()
        return get_settings()
    finally:
        conn.close()
