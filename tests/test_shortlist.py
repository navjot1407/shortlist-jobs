"""Run with: python -m unittest discover tests

Google is faked at the HTTP layer, so nothing here touches a real mailbox.
"""

import email
import email.policy
import base64
import io
import json
import os
import tempfile
import unittest
import zipfile
from unittest import mock
from urllib.parse import parse_qs, urlsplit

_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ["DB_PATH"] = os.path.join(_dir.name, "test.db")

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import keyring  # noqa: E402
from keyring.backend import KeyringBackend  # noqa: E402
from keyring.backends.fail import Keyring as NoKeyring  # noqa: E402

from app import gmail_client, secret_store  # noqa: E402
from app.claude_client import ClaudeResult  # noqa: E402
from app.db import DB_PATH, get_connection  # noqa: E402
from app.main import app  # noqa: E402

PDF = b"%PDF-1.4\n" + bytes(range(256)) * 5000
CLIENT = json.dumps({"installed": {"client_id": "cid", "client_secret": "sec"}}).encode()


class MemoryKeyring(KeyringBackend):
    """Stands in for the real credential store, which tests must never touch."""
    priority = 1

    def __init__(self):
        super().__init__()
        self.data = {}

    def get_password(self, service, name):
        return self.data.get((service, name))

    def set_password(self, service, name, value):
        self.data[service, name] = value

    def delete_password(self, service, name):
        if self.data.pop((service, name), None) is None:
            raise keyring.errors.PasswordDeleteError


keyring.set_keyring(MemoryKeyring())


class FakeGoogle:
    def __init__(self):
        self.drafts, self.threads, self.calls = [], {}, []
        self.inbox, self.queries, self.files = {}, [], {}
        self.scope = " ".join(gmail_client.SCOPES)
        self.refresh_error = False
        self.valid_token = "at1"

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.calls.append((req.method, req.url.path))
        path = req.url.path
        if path == "/token":
            form = parse_qs(req.content.decode())
            if form["grant_type"] == ["refresh_token"]:
                if self.refresh_error:
                    return httpx.Response(400, json={"error": "invalid_grant"})
                self.valid_token = "at2"
                return httpx.Response(200, json={"access_token": "at2", "expires_in": 3600})
            assert form["code_verifier"][0]
            return httpx.Response(200, json={
                "access_token": "at1", "refresh_token": "rt", "expires_in": 3600, "scope": self.scope})
        if path == "/revoke":
            return httpx.Response(200)
        if req.headers["authorization"] != f"Bearer {self.valid_token}":
            return httpx.Response(401, json={"error": {"message": "expired"}})
        if path.endswith("/profile"):
            return httpx.Response(200, json={"emailAddress": "me@example.com"})
        if path == "/upload/gmail/v1/users/me/drafts":
            content, thread = req.content, None
            if req.url.params["uploadType"] == "multipart":
                boundary = req.headers["content-type"].split("boundary=")[1].encode()
                _, meta, inner, end = content.split(b"--" + boundary)
                assert end == b"--"
                thread = json.loads(meta.split(b"\r\n\r\n", 1)[1])["message"]["threadId"]
                content = inner.split(b"\r\n\r\n", 1)[1]
                assert b"In-Reply-To: <" in content
            else:
                assert req.headers["content-type"] == "message/rfc822"
            self.drafts.append(email.message_from_bytes(content, policy=email.policy.default))
            n = len(self.drafts)
            if thread:
                return httpx.Response(200, json={"id": f"d{n}", "message": {"id": f"m{n}", "threadId": thread}})
            return httpx.Response(200, json={"id": f"d{n}", "message": {"id": f"m{n}", "threadId": f"t{n}"}})
        if path.endswith("/messages"):
            self.queries.append(req.url.params["q"])
            ids = [{"id": k, "threadId": v["threadId"]} for k, v in reversed(self.inbox.items())]
            start = int(req.url.params.get("pageToken", 0))
            page = {"messages": ids[start:start + 150]}
            if start + 150 < len(ids):
                page["nextPageToken"] = str(start + 150)
            return httpx.Response(200, json=page)
        if "/attachments/" in path:
            return httpx.Response(200, json={"data": self.files[path.rsplit("/", 1)[-1]]})
        if "/messages/" in path:
            return httpx.Response(200, json=self.inbox[path.rsplit("/", 1)[-1]])
        thread = self.threads.get(path.rsplit("/", 1)[-1])
        return httpx.Response(200, json={"messages": thread}) if thread else httpx.Response(404, json={})


def msg(labels, sender="founder@acme.com", **headers):
    return {"labelIds": labels, "internalDate": "1797900000000", "payload": {"headers": [
        {"name": "From", "value": sender}, *({"name": k.replace("_", "-"), "value": v} for k, v in headers.items())]}}


def mail(n, subject, sender="Rae Recruiter <rae@talent.example>", text="Hello", html=False, thread=None):
    data = base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")
    return {f"m{n}": {
        "id": f"m{n}", "threadId": thread or f"th{n}", "internalDate": "1797900000000", "snippet": text[:50],
        "payload": {"mimeType": "multipart/mixed", "headers": [
            {"name": "From", "value": sender}, {"name": "Subject", "value": subject}],
            "parts": [{"mimeType": "text/html" if html else "text/plain", "body": {"data": data}}]}}}


def b64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def docx(text):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", f"<w:document><w:p><w:t>{text}</w:t></w:p></w:document>")
    return buf.getvalue()


def pdf(text):
    stream = b"BT /F1 12 Tf 20 100 Td (" + text.encode() + b") Tj ET"
    objs = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 200]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
            b"<</Length %d>>stream\n%s\nendstream" % (len(stream), stream),
            b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj%s endobj\n" % (i, o)
    start = len(out)
    out += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    return out + b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % start


LONG_ID = "<" + "A" * 110 + "@mail.example>"


class FakeClaude:
    """Picks emails with "role" in the subject, then returns `details` by subject."""

    def __init__(self):
        self.details, self.prompts, self.fail_reads = {}, [], False
        self.reply = "Hi Rae,\n\nHappy to talk. [notice period]\n\nBest,\nWrong Name"

    def __call__(self, prompt, schema, allow_web_search=False, label=""):
        assert not allow_web_search  # emails must never reach a call with tools
        self.prompts.append(prompt)
        if "## Conversation" in prompt:
            return ClaudeResult(True, {"body": self.reply, "warning": "Check the sender"}, "raw", "why", "m", "cli", 1, 1, 1, prompt=prompt)
        emails = json.loads(prompt[prompt.index("[{"):])
        if "possible" in schema:
            data = {"possible": [e["n"] for e in emails if "role" in e["subject"]] + [99, "x"]}
        elif self.fail_reads:
            return ClaudeResult(False, None, "", "", "m", "cli", 1, 1, 1, error="limit reached")
        else:
            data = {"emails": [{"n": e["n"], "isOpportunity": True, **self.details.get(e["subject"], {})} for e in emails]}
        return ClaudeResult(True, data, "", "secret reasoning", "m", "cli", 1, 1, 1, prompt=prompt)


class ShortlistTest(unittest.TestCase):
    def setUp(self):
        for f in DB_PATH.parent.iterdir():
            f.unlink()
        self.keyring = MemoryKeyring()
        keyring.set_keyring(self.keyring)
        gmail_client._access.clear()
        env = mock.patch.dict(os.environ, {name: "" for name in secret_store.API_KEYS})
        env.start()
        self.addCleanup(env.stop)
        self.google = FakeGoogle()
        patcher = mock.patch.object(
            gmail_client, "_http", lambda: httpx.Client(transport=httpx.MockTransport(self.google)))
        patcher.start()
        self.addCleanup(patcher.stop)
        client = TestClient(app, base_url="http://localhost:8000", follow_redirects=False)
        self.http = client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)

    def connect(self):
        self.assertEqual(self.http.post("/api/gmail/client", files={"file": ("c.json", CLIENT)}).status_code, 200)
        url = self.http.post("/api/gmail/connect").json()["url"]
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(query["redirect_uri"], ["http://127.0.0.1:8000/api/gmail/callback"])
        self.state = query["state"][0]
        return self.http.get("/api/gmail/callback", params={"state": self.state, "code": "x"})

    def upload(self, content=PDF, name="Résumé Final.pdf"):
        return self.http.post("/api/settings/resume", files={"file": (name, content, "application/pdf")})

    def company(self, emails=("a@acme.com", "b@acme.com"), body="Hi A,\n\nSee [my work](https://x.dev/w?a=1&b=2). <b>\n\nBest"):
        cid = self.http.post("/api/companies", json={"name": "Acme"}).json()["id"]
        for i, e in enumerate(emails):
            self.http.post(f"/api/companies/{cid}/contacts", json={"name": f"P{i}", "email": e})
        conn = get_connection()
        conn.execute("UPDATE companies SET draft_subject = 'Idea for\nAcme', draft_current_version = 2 WHERE id = ?", (cid,))
        conn.execute("DELETE FROM company_draft_versions WHERE company_id = ?", (cid,))
        conn.executemany("INSERT INTO company_draft_versions (company_id, version_num, body) VALUES (?, ?, ?)",
                         [(cid, 1, "old"), (cid, 2, body)])
        conn.commit()
        conn.close()
        return cid

    def send(self, cid, **params):
        return self.http.post(f"/api/companies/{cid}/send", params=params)

    def test_connect_disconnect(self):
        r = self.connect()
        self.assertEqual(r.headers["location"], "http://localhost:8000/?gmail=connected")
        self.assertEqual(self.http.get("/api/settings").json()["gmail"],
                         {"configured": True, "connected": True, "address": "me@example.com"})
        replay = self.http.get("/api/gmail/callback", params={"state": self.state, "code": "x"})
        self.assertIn("gmail_error", replay.headers["location"])
        self.assertFalse(self.http.post("/api/gmail/disconnect").json()["connected"])
        self.assertIn(("POST", "/revoke"), self.google.calls)

    def test_missing_permission_or_bad_client_is_refused(self):
        self.google.scope = gmail_client.SCOPES[0]
        self.assertIn("gmail_error", self.connect().headers["location"])
        self.assertFalse(gmail_client.status()["connected"])
        for bad in (b"nope", b"[]", b'{"web": {}}', b'{"installed": {}}'):
            self.assertEqual(self.http.post("/api/gmail/client", files={"file": ("c", bad)}).status_code, 400)

    def test_draft_has_exact_resume_and_links(self):
        self.connect()
        self.upload()
        r = self.send(self.company())
        self.assertEqual(r.status_code, 200, r.text)
        d = self.google.drafts[0]
        self.assertEqual((d["To"], d["Subject"]), ("a@acme.com, b@acme.com", "Idea for Acme"))
        (att,) = d.iter_attachments()
        self.assertEqual((att.get_filename(), att.get_content_type()), ("Résumé Final.pdf", "application/pdf"))
        self.assertEqual(att.get_content(), PDF)
        self.assertIn("my work (https://x.dev/w?a=1&b=2)", d.get_body(("plain",)).get_content())
        page = d.get_body(("html",)).get_content()
        self.assertIn('<a href="https://x.dev/w?a=1&amp;b=2">my work</a>', page)
        self.assertIn("&lt;b&gt;", page)
        self.assertEqual(r.json()["company"]["status"], "added")  # a draft isn't outreach yet

    def test_no_draft_when_resume_is_unusable(self):
        self.connect()
        cid = self.company()
        self.http.patch("/api/settings", json={"resumeFilename": "cv.pdf"})
        self.assertIn("hasn't been uploaded", self.send(cid).json()["detail"])
        self.upload()
        (DB_PATH.parent / "resume.pdf").write_bytes(b"")
        self.assertIn("empty", self.send(cid).json()["detail"])
        self.assertEqual(self.google.drafts, [])
        self.http.delete("/api/settings/resume")
        self.assertIn("no resume attached", self.send(cid).json()["message"])

    def test_bad_upload_keeps_the_old_resume(self):
        self.upload()
        for bad in (b"", b"PK\x03\x04", b"%PDF-" + b"0" * (10 * 1024 * 1024)):
            self.assertEqual(self.upload(bad).status_code, 400)
        self.assertEqual((DB_PATH.parent / "resume.pdf").read_bytes(), PDF)

    def test_second_draft_needs_confirmation(self):
        self.connect()
        cid = self.company()
        self.send(cid)
        r = self.send(cid)
        self.assertEqual((r.status_code, r.json()["detail"]["needsConfirm"]), (409, True))
        self.assertEqual(self.send(cid, force=True).status_code, 200)
        self.assertEqual(len(self.google.drafts), 2)

    def test_bad_or_missing_recipients(self):
        self.connect()
        self.assertEqual(self.send(self.company(emails=("",))).status_code, 400)
        self.http.post("/api/companies/1/contacts", json={"name": "X", "email": "x@y.com, z@y.com"})
        self.assertEqual(self.send(1).status_code, 400)
        self.assertEqual(self.google.drafts, [])

    def test_expired_token_refreshes_and_revoked_disconnects(self):
        self.connect()
        self.google.valid_token = "other"
        cid = self.company()
        self.assertEqual(self.send(cid).status_code, 200)
        self.google.valid_token, self.google.refresh_error = "other", True
        self.assertIn("Connect again", self.send(cid, force=True).json()["detail"])
        self.assertFalse(gmail_client.status()["connected"])

    def check(self, *messages):
        self.google.threads["t1"] = list(messages)
        return self.http.post("/api/check-replies").json()

    def test_check_replies_lifecycle(self):
        self.connect()
        self.send(self.company())
        self.assertEqual(self.check(msg(["DRAFT"]))["companies"], [])
        sent = msg(["SENT"], "me@example.com")
        c = self.check(sent)["companies"][0]
        self.assertEqual(c["status"], "contacted")
        self.assertTrue(c["followupDate"])
        self.assertEqual(self.check(sent)["companies"], [])
        self.assertEqual(self.check(sent, msg(["INBOX"], Auto_Submitted="auto-replied"))["newReplies"], 0)
        self.assertIn("1 bounced", self.check(sent, msg(["INBOX"], "Mail <mailer-daemon@googlemail.com>"))["message"])
        r = self.check(sent, msg(["INBOX"]))
        self.assertEqual((r["newReplies"], r["companies"][0]["status"]), (1, "replied"))
        self.assertEqual(self.check(sent, msg(["INBOX"]))["newReplies"], 0)

    def test_reply_never_moves_a_later_stage_back(self):
        self.connect()
        cid = self.company()
        self.send(cid)
        self.http.patch(f"/api/companies/{cid}", json={"status": "interview"})
        r = self.check(msg(["SENT"]), msg(["INBOX"]))
        self.assertEqual((r["newReplies"], r["companies"][0]["status"]), (1, "interview"))

    def test_without_gmail_still_logs_by_hand(self):
        r = self.send(self.company()).json()
        self.assertIn("Marked as sent", r["message"])
        self.assertFalse(self.http.post("/api/check-replies").json()["checked"])

    def test_added_contact_has_no_placeholder_message(self):
        self.company()
        contacts = self.http.get("/api/companies").json()[0]["contacts"]
        self.assertEqual([c["linkedinBody"] for c in contacts], ["", ""])

    def inbox(self, *mails):
        self.connect()
        for m in mails:
            self.google.inbox.update(m)
        self.claude = FakeClaude()
        patcher = mock.patch("app.routers.inbox.ask_json", self.claude)
        patcher.start()
        self.addCleanup(patcher.stop)

    def scan(self, days=None):
        return self.http.post("/api/inbox/check", json={"days": days})

    def test_inbox_first_range_then_only_new(self):
        self.inbox(mail(1, "A role for you", text="Join Acme"), mail(2, "Your invoice"))
        self.claude.details["A role for you"] = {
            "company": "Acme", "role": "AI Engineer", "location": "Remote", "website": "javascript:x", "summary": "Hi"}
        self.assertEqual(self.scan().status_code, 400)  # must choose a range first
        self.assertEqual(self.scan(5).status_code, 400)
        r = self.scan(7).json()
        self.assertEqual((r["added"], r["checked"]), (1, 2))
        c = r["companies"][0]
        self.assertEqual((c["name"], c["notesOverview"], c["source"], c["website"], c["inboxThreadId"]),
                         ("Acme", "AI Engineer", "Gmail: job email", "", "th1"))
        self.assertEqual((c["contacts"][0]["name"], c["contacts"][0]["email"]), ("Rae Recruiter", "rae@talent.example"))
        first = int(self.google.queries[0].split()[0][6:])
        self.google.inbox.update(mail(3, "Another role"))
        self.claude.details["Another role"] = {"website": "acme.example"}
        r = self.scan().json()
        self.assertEqual((r["added"], r["checked"]), (1, 1))
        self.assertGreater(int(self.google.queries[-1].split()[0][6:]), first)
        self.assertEqual(r["companies"][0]["name"], "Undisclosed company (via Rae Recruiter)")
        self.assertEqual(r["companies"][0]["website"], "https://acme.example")
        self.assertEqual(self.scan().json()["checked"], 0)

    def test_inbox_only_opens_likely_emails_and_logs_no_content(self):
        self.inbox(mail(1, "A role", text="<p>PRIVATE &amp; body</p><style>x{}</style>", html=True), mail(2, "Bank statement", text="B" * 60))
        self.scan(0)
        self.assertIn("PRIVATE & body", self.claude.prompts[1])
        self.assertNotIn("Bank statement", self.claude.prompts[1])
        runs = self.http.get("/api/runs").text
        for text in ("PRIVATE", "Bank statement", "secret reasoning"):
            self.assertNotIn(text, runs)

    def test_inbox_matches_tracked_company_without_adding_recipients(self):
        self.inbox(mail(1, "A role"), mail(2, "Re: A role", thread="th1"))
        cid = self.company()
        conn = get_connection()
        conn.execute("UPDATE companies SET name = 'Acme (AcmeCorp)' WHERE id = ?", (cid,))
        conn.commit()
        conn.close()
        self.claude.details = {"A role": {"company": "acmecorp"}, "Re: A role": {"company": "Other name"}}
        r = self.scan(0).json()
        self.assertEqual((r["added"], r["updated"]), (0, 1))
        self.assertEqual([c["email"] for c in r["companies"][0]["contacts"]], ["a@acme.com", "b@acme.com"])

    def test_inbox_failure_is_retried(self):
        self.inbox(mail(1, "A role"))
        self.claude.fail_reads = True
        self.assertEqual(self.scan(30).status_code, 502)
        since = self.google.queries[0]
        self.claude.fail_reads = False
        self.assertEqual(self.scan().json()["added"], 1)
        self.assertEqual(self.google.queries[-1], since)

    def test_large_inbox_continues_where_it_left_off(self):
        self.inbox(*(mail(n, f"News {n}") for n in range(230)))
        r = self.scan(90).json()
        self.assertEqual((r["checked"], r["remaining"]), (200, 30))
        r = self.scan().json()
        self.assertEqual((r["checked"], r["remaining"]), (30, 0))

    def test_inbox_skips_own_threads_and_relay_addresses(self):
        self.inbox(mail(1, "Re: role", thread="t1"), mail(2, "A role", sender="Sam Lee via LinkedIn <inmail-hit-reply@linkedin.com>"))
        self.send(self.company())
        r = self.scan(0).json()
        self.assertEqual(r["checked"], 1)
        self.assertEqual(r["companies"][0]["contacts"][0]["email"], "")

    def test_hostile_email_cannot_inject_html(self):
        bad = "<img src=x onerror=alert(1)>"
        self.inbox(mail(1, f"role {bad}", sender=f'"{bad}" <x@evil.example>'))
        self.claude.details[f"role {bad}"] = {"company": f"Evil {bad}"}
        c = self.scan(0).json()["companies"][0]
        self.assertNotIn("<img", c["activity"][0]["text"])
        self.assertIn("<strong>role &lt;img", c["activity"][0]["text"])
        self.http.patch(f"/api/companies/{c['id']}", json={"decision": "onhold"})
        self.assertNotIn("<img", self.http.get("/api/notifications").text)

    def test_inbox_off_switch_and_disconnect(self):
        self.inbox(mail(1, "A role"))
        self.scan(0)
        self.assertTrue(self.http.get("/api/settings").json()["inbox"]["enabled"])
        self.assertFalse(self.http.delete("/api/inbox").json()["enabled"])
        self.assertEqual(self.scan().status_code, 400)
        self.scan(0)
        self.http.post("/api/gmail/disconnect")
        self.assertFalse(self.http.get("/api/settings").json()["inbox"]["enabled"])

    def replyable(self, *files, **headers):
        """A record made from an email with these (filename, bytes) attached."""
        self.inbox(mail(1, "A role", text="Notice period?"))
        cid = self.scan(0).json()["companies"][0]["id"]
        parts = [{"mimeType": "text/plain", "body": {"data": b64(b"Notice period?")}}]
        for i, (name, content, *extra) in enumerate(files):
            self.google.files[f"a{i}"] = b64(content)
            parts.append({"mimeType": "application/octet-stream", "filename": name,
                          "body": {"size": len(content), "attachmentId": f"a{i}"}, **(extra[0] if extra else {})})
        head = {"From": "Rae <rae@talent.example>", "Subject": "A role", "Message-ID": LONG_ID, "References": "<r1@x>", **headers}
        self.google.threads["th1"] = [
            {"id": "m1", "internalDate": "1000000000000", "labelIds": ["INBOX"], "payload": {
                "mimeType": "multipart/mixed", "headers": [{"name": k, "value": v} for k, v in head.items()], "parts": parts}},
            {"id": "dr", "internalDate": "1000000000000", "labelIds": ["DRAFT"], "payload": {}}]
        patcher = mock.patch("app.routers.reply.ask_json", self.claude)
        patcher.start()
        self.addCleanup(patcher.stop)
        return cid

    def draft(self, cid, **body):
        return self.http.post(f"/api/companies/{cid}/reply", json=body)

    def test_reply_reads_attachments(self):
        logo = {"mimeType": "image/png", "headers": [{"name": "Content-ID", "value": "<x>"}]}
        pasted = {"mimeType": "image/png", "headers": [{"name": "Content-Disposition", "value": "inline; filename=img-1"}]}
        cid = self.replyable(("JD.pdf", pdf("Kubernetes needed")), ("more.docx", docx("Equity &amp; bonus")),
                             ("bad.pdf", b"%PDF-junk"), ("photo.heic", b"x"), ("logo.png", b"x", logo), ("img-1", b"x", pasted))
        r = self.draft(cid)
        self.assertEqual(r.status_code, 200, r.text)
        reply = r.json()["reply"]
        prompt = self.claude.prompts[-1]
        for text in ("Notice period?", "Kubernetes needed", "Equity & bonus"):
            self.assertIn(text, prompt)
        self.assertEqual([(f["name"], bool(f["problem"])) for f in reply["files"]],
                         [("JD.pdf", False), ("more.docx", False), ("bad.pdf", True), ("photo.heic", True)])
        self.assertNotIn("Wrong Name", reply["body"])
        self.assertEqual(reply["to"], "rae@talent.example")
        self.assertNotIn("Kubernetes", self.http.get("/api/runs").text)

    def test_reply_draft_stays_in_the_thread(self):
        cid = self.replyable()
        self.draft(cid)
        url = f"/api/companies/{cid}/reply/gmail-draft"
        r = self.http.post(url, json={"body": "Hi Rae, 30 days."}).json()
        self.assertTrue(r["company"]["reply"]["inGmail"])
        sent = self.google.drafts[-1]
        self.assertEqual((sent["To"], sent["Subject"], sent["In-Reply-To"], sent["References"]),
                         ("rae@talent.example", "Re: A role", LONG_ID, f"<r1@x> {LONG_ID}"))
        self.assertIn("30 days", sent.get_body(("plain",)).get_content())
        self.assertEqual(self.http.post(url, json={"body": "x"}).status_code, 409)
        # The recruiter's original email isn't a reply to ours.
        self.assertEqual(self.check()["newReplies"], 0)
        later = lambda labels: {**msg(labels), "internalDate": "4000000000000"}
        self.google.threads["th1"].append(later(["SENT"]))
        r = self.check()
        self.assertEqual((r["newReplies"], r["companies"][0]["status"]), (0, "contacted"))
        self.google.threads["th1"].append(later(["INBOX"]))
        self.assertEqual(self.check()["newReplies"], 1)

    def test_reply_revision_keeps_edits(self):
        cid = self.replyable()
        self.draft(cid)
        self.http.put(f"/api/companies/{cid}/reply", json={"body": "saved edit"})
        self.draft(cid, instruction="shorter", current="notice is 45 days")
        self.assertIn("notice is 45 days", self.claude.prompts[-1])
        self.draft(cid, instruction="shorter")
        self.assertIn("Current draft", self.claude.prompts[-1])

    def test_links_go_in_outreach_but_not_replies(self):
        cid = self.replyable()
        self.http.patch("/api/settings", json={"portfolioUrl": "https://me.example", "githubUrl": "https://github.com/me"})
        self.addCleanup(lambda: self.http.patch("/api/settings", json={"portfolioUrl": "", "githubUrl": ""}))
        self.draft(cid)
        self.assertNotIn("me.example", self.claude.prompts[-1])
        self.assertNotIn("github.com/me", self.claude.prompts[-1])
        with mock.patch("app.routers.companies.ask_json",
                        return_value=ClaudeResult(False, None, "", "", "m", "cli", 1, 1, 1, error="x")) as ask:
            self.http.post(f"/api/companies/{self.company()}/regenerate", json={})
        self.assertIn("https://me.example", ask.call_args[0][0])

    def test_reply_refuses_no_reply_and_cold_records(self):
        cid = self.replyable(**{"Reply-To": "no-reply@jobs.example"})
        self.assertEqual(self.draft(cid).json()["reply"]["to"], "")
        self.assertEqual(self.http.post(f"/api/companies/{cid}/reply/gmail-draft", json={"body": "x"}).status_code, 400)
        self.assertEqual(self.draft(self.company()).status_code, 400)

    def paste(self, info, text="Rae Lin\nFounder at Zeta\nThanks for applying! WhatsApp number?", **body):
        """Pastes a LinkedIn message that Claude reads as `info`. No Gmail connected."""
        def claude(prompt, schema, allow_web_search=False, label=""):
            self.assertFalse(allow_web_search)
            self.prompts.append(prompt)
            data = {"body": "Hi Rae,\n\nSure. [WhatsApp number]\n\nBest,\nWrong"} if "## Conversation" in prompt else info
            return ClaudeResult(True, data, "raw", "why", "m", "cli", 1, 1, 1, prompt=prompt)
        self.prompts = []
        for target in ("linkedin", "reply"):
            patcher = mock.patch(f"app.routers.{target}.ask_json", claude)
            patcher.start()
            self.addCleanup(patcher.stop)
        return self.http.post("/api/linkedin", json={"text": text, **body})

    ZETA = {"company": "Zeta", "person": "Rae Lin", "title": "Founder", "role": "AI Engineer", "answersUser": True}

    def test_linkedin_message_becomes_a_record_with_a_reply(self):
        self.http.patch("/api/settings", json={"emailSignature": "Best,\nAlex Rivera\nPh: 12345"})
        r = self.paste(self.ZETA, profileUrl="linkedin.com/in/rae")
        self.assertEqual(r.status_code, 200, r.text)
        c = r.json()["company"]
        self.assertEqual((c["name"], c["status"], c["notesOverview"], c["replyVia"]), ("Zeta", "replied", "AI Engineer", "linkedin"))
        self.assertEqual([(p["name"], p["email"], p["linkedinUrl"]) for p in c["contacts"]],
                         [("Rae Lin", "", "https://linkedin.com/in/rae")])
        reply = self.draft(c["id"]).json()["reply"]
        self.assertTrue(reply["body"].endswith("[WhatsApp number]\n\nBest,\nAlex Rivera"), reply["body"])
        self.assertIn("Thanks for applying!", self.prompts[-1])
        self.assertIn("Resume: not attached", self.prompts[-1])
        self.assertNotIn("Thanks for applying!", self.http.get("/api/runs").text)
        url = f"/api/companies/{c['id']}/reply"
        self.assertEqual(self.http.post(url + "/gmail-draft", json={"body": "x"}).status_code, 400)
        for _ in range(2):  # a second click doesn't record it twice
            sent = self.http.post(url + "/sent", json={"body": "Hi, 555"}).json()
        self.assertTrue(sent["reply"]["sent"])
        self.assertEqual((sent["status"], sent["linkedinMessage"].count("Hi, 555")), ("replied", 1))

    def test_linkedin_first_contact_gets_a_follow_up_once_answered(self):
        c = self.paste({**self.ZETA, "answersUser": False}).json()["company"]
        self.assertEqual(c["status"], "added")
        self.draft(c["id"])
        sent = self.http.post(f"/api/companies/{c['id']}/reply/sent", json={"body": "Hi"}).json()
        self.assertEqual((sent["status"], bool(sent["followupDate"])), ("contacted", True))

    def test_linkedin_message_joins_a_tracked_company(self):
        cid = self.company()
        info = {**self.ZETA, "company": "ACME"}
        r = self.paste(info).json()
        self.assertEqual((r["company"]["id"], r["isNew"], len(r["company"]["contacts"])), (cid, False, 3))
        self.draft(cid)
        r = self.paste(info, text="A second, newer message")
        self.assertEqual(r.status_code, 409)
        kept = r.json()["detail"]["info"]
        self.prompts.clear()
        r = self.http.post("/api/linkedin", json={"text": "A second, newer message", "info": kept, "force": True})
        self.assertEqual(self.prompts, [])  # confirming doesn't ask Claude again
        c = r.json()["company"]
        self.assertIn("Thanks for applying!", c["linkedinMessage"])
        self.assertIn("newer message", c["linkedinMessage"])
        self.assertEqual((c["reply"], len(c["contacts"])), (None, 3))

    def test_linkedin_bad_input_adds_nothing(self):
        self.assertEqual(self.paste(self.ZETA, text="hi").status_code, 400)
        self.assertEqual(self.paste({}).status_code, 422)
        for url in ("https://evil.example/linkedin.com/", "javascript:alert(1)//linkedin.com/", 'https://linkedin.com/"><b>'):
            self.assertEqual(self.paste(self.ZETA, profileUrl=url).status_code, 400)
        self.assertEqual(self.http.get("/api/companies").json(), [])

    def test_other_websites_are_blocked(self):
        cid = self.company()
        for origin in ("https://evil.example", "null"):
            r = self.http.post(f"/api/companies/{cid}/send", headers={"Origin": origin})
            self.assertEqual(r.status_code, 403)
        ok = self.http.post(f"/api/companies/{cid}/send", headers={"Origin": "http://localhost:8000"})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(self.http.get("/api/companies", headers={"Host": "evil.example"}).status_code, 400)

    def test_api_key_is_stored_and_never_shown(self):
        r = self.http.put("/api/settings/keys/HUNTER_API_KEY", json={"value": " hunter-123 "})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("hunter-123", r.text + self.http.get("/api/settings").text)
        self.assertEqual(self.keyring.data, {("Shortlist", "HUNTER_API_KEY"): "hunter-123"})
        self.assertEqual(secret_store.get("HUNTER_API_KEY"), "hunter-123")
        for _ in range(2):  # removing twice is harmless
            self.assertEqual(self.http.delete("/api/settings/keys/HUNTER_API_KEY").status_code, 200)
        self.assertEqual(secret_store.get("HUNTER_API_KEY"), "")

    def test_only_known_well_formed_keys_are_accepted(self):
        for name in ("GMAIL_SIGN_IN", "PATH"):
            self.assertEqual(self.http.put(f"/api/settings/keys/{name}", json={"value": "x"}).status_code, 404)
        for value in ("", "two words", "a\nb", "x" * 501):
            self.assertEqual(self.http.put("/api/settings/keys/HUNTER_API_KEY", json={"value": value}).status_code, 400)

    def test_environment_wins_over_the_store(self):
        secret_store.put("ANTHROPIC_API_KEY", "stored")
        self.assertEqual(self.http.get("/api/settings").json()["claudeMode"], "api")
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "from-env"}):
            self.assertEqual(secret_store.get("ANTHROPIC_API_KEY"), "from-env")
            self.assertEqual(secret_store.status()[0]["source"], "env")

    def test_falls_back_to_a_file_without_a_credential_store(self):
        keyring.set_keyring(NoKeyring())
        self.connect()
        self.assertTrue(gmail_client.status()["connected"])
        path = DB_PATH.parent / "secrets.json"
        self.assertTrue(path.is_file())
        if os.name == "posix":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertIn("not encrypted", self.http.get("/api/settings").json()["secretStore"])
        self.http.post("/api/gmail/disconnect")
        self.assertNotIn("GMAIL_SIGN_IN", path.read_text())

    def test_sign_in_never_touches_disk(self):
        self.connect()
        self.assertEqual([f.name for f in DB_PATH.parent.iterdir() if f.suffix == ".json"], [])

    def test_old_files_move_into_the_store(self):
        client, token = DB_PATH.parent / "gmail_client.json", DB_PATH.parent / "gmail_token.json"
        client.write_text('{"client_id": "cid", "client_secret": "sec"}')
        token.write_text('{"refresh_token": "rt", "access_token": "at1", "expires_at": 0, "address": "me@example.com"}')
        gmail_client.migrate_files()
        self.assertFalse(client.exists() or token.exists())
        self.assertEqual(gmail_client.status()["address"], "me@example.com")
        self.assertEqual(self.send(self.company()).status_code, 200)

    def test_old_files_stay_if_the_store_fails(self):
        token = DB_PATH.parent / "gmail_token.json"
        token.write_text('{"refresh_token": "rt", "address": "me@example.com"}')
        with mock.patch.object(self.keyring, "set_password", side_effect=OSError):
            with self.assertRaises(secret_store.SecretStoreError):
                gmail_client.migrate_files()
        self.assertTrue(token.exists())


if __name__ == "__main__":
    unittest.main()
