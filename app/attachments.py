"""The resume file attached to every Gmail draft.

Settings used to hold only a filename, so drafts could claim a resume was
attached when nothing was. The actual file now lives in data/ and
load_resume() refuses to return anything it can't stand behind.
"""

from app.db import DB_PATH

MAX_RESUME_BYTES = 10 * 1024 * 1024


class AttachmentError(Exception):
    """The configured resume can't be attached; the message is user-facing."""


def _path():
    return DB_PATH.parent / "resume.pdf"


def clean_filename(name: str) -> str:
    name = (name or "").replace("\\", "/").split("/")[-1]
    name = "".join(ch for ch in name if ch.isprintable() and ch != '"').strip()
    return name or "resume.pdf"


def _check(content: bytes) -> None:
    if not content:
        raise AttachmentError("The resume file is empty")
    if len(content) > MAX_RESUME_BYTES:
        raise AttachmentError("The resume is larger than 10 MB")
    if not content.startswith(b"%PDF-"):
        raise AttachmentError("The resume isn't a valid PDF")


def save_resume(content: bytes) -> None:
    _check(content)
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Write-then-rename, so a failed upload can't leave half a resume behind.
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(content)
    tmp.replace(path)


def remove_resume() -> None:
    _path().unlink(missing_ok=True)


def resume_ready() -> bool:
    return _path().is_file()


def load_resume(filename: str) -> tuple[str, bytes] | None:
    """(filename, bytes), or None when no resume is configured at all. A
    configured resume that is missing or unreadable raises instead, so a
    draft is never created silently without it."""
    if not (filename or "").strip():
        return None
    try:
        content = _path().read_bytes()
    except FileNotFoundError:
        raise AttachmentError(f"{filename} hasn't been uploaded. Upload it in Settings first") from None
    except OSError as exc:
        raise AttachmentError(f"Couldn't read the resume file: {exc.strerror}") from exc
    _check(content)
    return clean_filename(filename), content
