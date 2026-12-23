from datetime import date, datetime, timedelta, timezone
from html import escape

from fastapi import APIRouter, HTTPException

from app import gmail_client
from app.db import get_connection
from app.gmail_client import GmailError
from app.repo import add_notification, log_activity, serialize_company, touch_company

router = APIRouter(prefix="/api/check-replies", tags=["replies"])


def _mark_sent(conn, company, sent_at: int) -> None:
    sent = datetime.fromtimestamp(sent_at).date()
    conn.execute("UPDATE companies SET last_touch = ? WHERE id = ?", (sent.strftime("%b %d"), company["id"]))
    log_activity(conn, company["id"], "you", f"sent the email from Gmail on <strong>{sent.strftime('%b %d')}</strong>")
    if company["status"] in ("added", "researching"):
        # Same 7-day follow-up as changing the stage by hand (companies.py).
        followup = (max(sent, date.today() - timedelta(days=7)) + timedelta(days=7)).strftime("%b %d, %Y")
        conn.execute(
            "UPDATE companies SET status = 'contacted', followup_date = ? WHERE id = ?", (followup, company["id"])
        )
        log_activity(conn, company["id"], "you", f"follow-up reminder set for <strong>{followup}</strong>")


def _mark_replied(conn, company) -> None:
    log_activity(conn, company["id"], "you", "got a reply in Gmail")
    # Never pull a company back from a later stage (interview, offer, ...).
    if company["status"] in ("added", "researching", "contacted"):
        conn.execute("UPDATE companies SET status = 'replied', followup_date = NULL WHERE id = ?", (company["id"],))
    add_notification(conn, "✓", f"<strong>{escape(company['name'])}</strong> replied", level="success")


def _mark_bounced(conn, company) -> None:
    log_activity(conn, company["id"], "you", "email bounced - at least one address didn't work")
    add_notification(
        conn, "⚠", f"Email to <strong>{escape(company['name'])}</strong> bounced. Check the addresses", level="warning"
    )


@router.post("")
def check_replies():
    """Looks only at Gmail threads Shortlist's own drafts started: notices
    which drafts were sent, and which got a reply or bounced."""
    if not gmail_client.status()["connected"]:
        return {"checked": False, "companies": [],
                "message": "Gmail isn't connected — nothing to check. Connect it in Settings first."}
    conn = get_connection()
    changed: list[int] = []
    counts = {"sent": 0, "replied": 0, "bounced": 0}
    try:
        threads = conn.execute(
            "SELECT * FROM gmail_threads WHERE outcome IS NULL OR outcome = 'bounced' ORDER BY id"
        ).fetchall()
        for t in threads:
            company = conn.execute("SELECT * FROM companies WHERE id = ?", (t["company_id"],)).fetchone()
            drafted = datetime.fromisoformat(t["created_at"]).replace(tzinfo=timezone.utc).timestamp()
            is_reply = t["thread_id"] == company["inbox_thread_id"]
            result = gmail_client.check_thread(t["thread_id"], int(drafted) if is_reply else 0)
            newly_sent = result["sent_at"] and not t["sent_at"]
            new_outcome = result["outcome"] if result["sent_at"] and result["outcome"] != t["outcome"] else None
            if not newly_sent and not new_outcome:
                continue
            if newly_sent:
                _mark_sent(conn, company, result["sent_at"])
                counts["sent"] += 1
                company = conn.execute("SELECT * FROM companies WHERE id = ?", (company["id"],)).fetchone()
            if new_outcome:
                (_mark_replied if new_outcome == "replied" else _mark_bounced)(conn, company)
                counts[new_outcome] += 1
            conn.execute(
                "UPDATE gmail_threads SET sent_at = ?, outcome = ? WHERE id = ?",
                (result["sent_at"], new_outcome or t["outcome"], t["id"]),
            )
            touch_company(conn, company["id"])
            conn.commit()
            changed.append(company["id"])
        parts = [f"{counts['replied']} new repl{'y' if counts['replied'] == 1 else 'ies'}"]
        if counts["sent"]:
            parts.append(f"{counts['sent']} marked as sent")
        if counts["bounced"]:
            parts.append(f"{counts['bounced']} bounced")
        rows = [conn.execute("SELECT * FROM companies WHERE id = ?", (i,)).fetchone() for i in dict.fromkeys(changed)]
        return {
            "checked": True, "newReplies": counts["replied"], "message": ", ".join(parts),
            "companies": [serialize_company(conn, r) for r in rows],
        }
    except GmailError as exc:
        raise HTTPException(502, str(exc))
    finally:
        conn.close()
