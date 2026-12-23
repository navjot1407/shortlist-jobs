from fastapi import APIRouter

from app.db import get_connection

router = APIRouter(prefix="/api/notifications", tags=["notifications"])


def _serialize(row) -> dict:
    from app.repo import _fmt_ts, safe_html
    return {
        "icon": row["icon"],
        "text": safe_html(row["text"]),
        "level": row["level"],
        "time": _fmt_ts(row["created_at"]),
        "unread": bool(row["unread"]),
    }


@router.get("")
def list_notifications():
    conn = get_connection()
    try:
        rows = conn.execute("SELECT * FROM notifications ORDER BY id DESC LIMIT 30").fetchall()
        return [_serialize(r) for r in rows]
    finally:
        conn.close()


@router.post("/mark-read")
def mark_read():
    conn = get_connection()
    try:
        conn.execute("UPDATE notifications SET unread = 0 WHERE unread = 1")
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()
