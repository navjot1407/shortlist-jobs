import sys
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app import gmail_client
from app.db import init_db
from app.routers import companies, contacts, gmail, inbox, job_postings, linkedin, reply, notifications, replies, runs, searches, settings
from app.secret_store import SecretStoreError

# Progress lines contain characters Windows' default console encoding can't
# print, which would otherwise crash the request that logged them.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

app = FastAPI(title="Shortlist")


@app.exception_handler(SecretStoreError)
def secret_store_error(request: Request, exc: SecretStoreError):
    return JSONResponse({"detail": str(exc)}, status_code=503)


@app.middleware("http")
async def block_cross_site_writes(request: Request, call_next):
    """There's no login, so without this any website open in the same
    browser could post to Shortlist - and now reach Gmail through it."""
    origin = request.headers.get("origin")
    if request.method not in ("GET", "HEAD", "OPTIONS") and origin is not None:
        if urlsplit(origin).netloc != request.headers.get("host"):
            return JSONResponse({"detail": "Cross-site request blocked"}, status_code=403)
    return await call_next(request)


# Stops DNS rebinding: another site's hostname pointed at 127.0.0.1.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])

app.include_router(companies.router)
app.include_router(contacts.router)
app.include_router(searches.router)
app.include_router(job_postings.router)
app.include_router(runs.router)
app.include_router(settings.router)
app.include_router(notifications.router)
app.include_router(replies.router)
app.include_router(gmail.router)
app.include_router(inbox.router)
app.include_router(linkedin.router)
app.include_router(reply.router)


@app.on_event("startup")
def on_startup():
    init_db()
    try:
        gmail_client.migrate_files()
    except SecretStoreError as exc:  # old files stay put; retried next start
        print(f"Gmail sign-in not moved: {exc}", flush=True)
    _seed_default_search()


def _seed_default_search():
    from app.db import get_connection
    conn = get_connection()
    try:
        count = conn.execute("SELECT COUNT(*) c FROM searches").fetchone()["c"]
        if count == 0:
            criteria = conn.execute("SELECT value FROM settings WHERE key = 'default_criteria_text'").fetchone()["value"]
            conn.execute(
                "INSERT INTO searches (name, criteria_text) VALUES (?, ?)",
                ("My search", criteria),
            )
            conn.commit()
    finally:
        conn.close()


@app.get("/")
def index():
    return FileResponse("static/index.html")


app.mount("/static", StaticFiles(directory="static"), name="static")
