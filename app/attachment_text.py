"""Text from files people attached to an email: PDF, Word (.docx) and plain text.

The files are untrusted, so each is parsed in a separate process with a time
limit: one built to hang or crash the parser can't take the app down with it.
Nothing is saved to disk or opened in another program.
"""

import html
import io
import re
import subprocess
import sys
import zipfile

MAX_BYTES = 10 * 1024 * 1024
MAX_PAGES = 20
MAX_CHARS = 10_000
MAX_XML = 5 * 1024 * 1024  # a small .docx can unpack to something enormous
TIMEOUT_SECONDS = 20

_KINDS = {"pdf": "pdf", "docx": "docx", "txt": "text", "md": "text", "csv": "text"}


def kind_of(filename: str) -> str | None:
    return _KINDS.get(filename.rsplit(".", 1)[-1].lower()) if "." in filename else None


def _parse(kind: str, content: bytes) -> str:
    if kind == "pdf":
        from pypdf import PdfReader

        return "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(content)).pages[:MAX_PAGES])
    if kind == "docx":
        with zipfile.ZipFile(io.BytesIO(content)) as z, z.open("word/document.xml") as f:
            xml = f.read(MAX_XML).decode("utf-8", "replace")
        # Tags are stripped rather than parsed, so XML tricks have nothing to act on.
        xml = re.sub(r"</w:p>|<w:br[^>]*>", "\n", xml)
        return html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"<w:tab[^>]*>", " ", xml)))
    return content.decode("utf-8", "replace")


def extract(filename: str, content: bytes) -> tuple[str, str]:
    """(text, ""), or ("", why it couldn't be read)."""
    kind = kind_of(filename)
    if not kind:
        return "", "this file type can't be read"
    if len(content) > MAX_BYTES:
        return "", "larger than 10 MB"
    try:
        proc = subprocess.run([sys.executable, "-I", __file__, kind], input=content, capture_output=True,
                              timeout=TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return "", "took too long to read"
    text = proc.stdout.decode("utf-8", "replace").strip()
    if proc.returncode != 0:
        return "", "couldn't be opened (it may be damaged or password-protected)"
    return (text, "") if text else ("", "no readable text (it may be a scan)")


if __name__ == "__main__":
    out = _parse(sys.argv[1], sys.stdin.buffer.read())[:MAX_CHARS]
    sys.stdout.buffer.write(out.encode("utf-8", "replace"))
