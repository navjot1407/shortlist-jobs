from fastapi import APIRouter

from app.db import get_connection
from app.repo import serialize_run

router = APIRouter(prefix="/api/runs", tags=["runs"])


@router.get("")
def list_runs():
    conn = get_connection()
    try:
        rows = conn.execute("SELECT * FROM runs ORDER BY id DESC").fetchall()
        return [serialize_run(r) for r in rows]
    finally:
        conn.close()
