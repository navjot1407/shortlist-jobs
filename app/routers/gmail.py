from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse

from app import gmail_client
from app.gmail_client import GmailError
from app.routers import inbox

router = APIRouter(prefix="/api/gmail", tags=["gmail"])


@router.post("/client")
def upload_client(file: UploadFile):
    try:
        gmail_client.save_client(file.file.read(100_000))
    except GmailError as exc:
        raise HTTPException(400, str(exc))
    return gmail_client.status()


@router.post("/connect")
def connect(request: Request):
    # Google's Desktop-app clients accept any port on the loopback address.
    redirect_uri = f"http://127.0.0.1:{request.url.port or 80}/api/gmail/callback"
    try:
        return {"url": gmail_client.begin_login(redirect_uri, str(request.base_url))}
    except GmailError as exc:
        raise HTTPException(400, str(exc))


@router.get("/callback")
def callback(state: str = "", code: str = "", error: str = ""):
    return_to = "/"
    try:
        pending = gmail_client.take_pending(state)
        return_to = pending["return_to"]
        if error or not code:
            raise GmailError("Google sign-in was cancelled")
        gmail_client.finish_login(code, pending)
    except GmailError as exc:
        return RedirectResponse(f"{return_to}?gmail_error={quote(str(exc))}", status_code=303)
    return RedirectResponse(f"{return_to}?gmail=connected", status_code=303)


@router.post("/disconnect")
def disconnect():
    revoked = gmail_client.disconnect()
    inbox.turn_off()  # another account may be connected next
    return {
        **gmail_client.status(),
        "message": "Gmail disconnected" if revoked
        else "Disconnected here, but Google didn't confirm. Remove access at myaccount.google.com/permissions",
    }
