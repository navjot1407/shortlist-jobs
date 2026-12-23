import json
import re
from datetime import date, timedelta
from html import escape

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app import gmail_client
from app.attachments import AttachmentError, load_resume
from app.claude_client import ask_json
from app.db import get_connection
from app.email_patterns import extract_domain, rank_email_candidates
from app.repo import add_notification, log_activity, log_run, serialize_company, touch_company

router = APIRouter(prefix="/api/companies", tags=["companies"])


def _initials(name: str) -> str:
    parts = [p for p in name.split(" ") if p]
    return "".join(p[0] for p in parts[:2]).upper() or "?"


_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_GENERIC_LOCAL_PARTS = {
    "info", "contact", "hello", "hi", "support", "help", "sales", "careers", "jobs", "hr",
    "admin", "team", "office", "mail", "press", "media", "connect", "enquiry", "inquiry", "care",
}


def _published_email(contact: dict) -> str:
    """A person-specific address the model says it actually saw on a page.
    Returns "" for anything malformed or generic (info@, hello@, ...) - a
    company inbox is not that person's own address."""
    value = (contact.get("publishedEmail") or "").strip().lower()
    if not _EMAIL_RE.match(value):
        return ""
    if value.split("@")[0] in _GENERIC_LOCAL_PARTS:
        return ""
    return value


def _get_settings(conn) -> dict:
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    return {r["key"]: r["value"] for r in rows}


def _kit_line(settings: dict) -> str:
    bits = []
    if settings.get("resume_filename"):
        bits.append(f"resume ({settings['resume_filename']}) is attached")
    if settings.get("portfolio_url"):
        bits.append(f"personal site showing selected work at {settings['portfolio_url']} (include this link once in the body)")
    if settings.get("loom_url"):
        bits.append(f"a Loom walkthrough at {settings['loom_url']}")
    if settings.get("github_url"):
        bits.append(f"GitHub at {settings['github_url']}")
    return "; ".join(bits) if bits else "no resume or links are set up yet in Settings"


def _email_template_note(settings: dict, posting_context: str = "") -> str:
    """Picks which reference template applies: a company found via an
    actual open posting uses the posting-specific template if one's been
    set (falling back to the general one rather than dropping style
    guidance entirely if it hasn't) - everything else uses the general
    cold-outreach template, unchanged from before this existed."""
    posting_template = (settings.get("email_template_posting") or "").strip()
    general_template = (settings.get("email_template") or "").strip()
    template = (posting_template if posting_context.strip() else "") or general_template
    if not template:
        return ""
    return (
        f"\n\nThe sender has provided this as a reference for how they like their outreach emails to "
        f"read. Match its overall tone and structure for the BODY only (opening hook, middle, closing "
        f"ask) - the middle content, what's said about the company and why, should be freshly written "
        f"for this specific company, not copied verbatim. Ignore its closing salutation/signature "
        f"entirely (you're not writing one, see below) even though it's included in this reference:"
        f"\n\n{template}"
    )


def _no_signature_note(settings: dict) -> str:
    """The model used to write its own sign-off, which let it invent a
    different sender name/details than what's actually configured (e.g.
    picking up an unrelated name from ambient context when running via the
    Claude CLI). Now it never writes one at all - the app appends the
    sender's real signature deterministically after the fact, so a wrong
    name there is no longer possible regardless of what the model does."""
    has_signature = bool((settings.get("email_signature") or "").strip())
    if has_signature:
        return (
            " Do NOT write a closing salutation, sign-off, or signature (no \"Best,\", no name, no "
            "contact details) - end the body right after your last real sentence. The app appends "
            "the sender's actual signature automatically after this, so leave it out entirely."
        )
    return (
        " End with a brief one-line closing ask, but do NOT invent a sender name or contact details "
        "you weren't given - no signature has been configured yet."
    )


def _strip_trailing_signature(body: str) -> str:
    """Drafts written before signatures became deterministic may have a
    stale/wrong sign-off (e.g. a hallucinated sender name) baked into their
    stored text. Strip it before feeding the draft back as revision context,
    so an already-wrong signature can't keep echoing into future
    regenerations - the correct one is always reapplied by _apply_signature."""
    lines = (body or "").split("\n")
    for i in range(len(lines) - 1, -1, -1):
        if re.match(r"^(Best|Regards|Warm regards|Warmly|Sincerely|Cheers|Thanks),?\s*$", lines[i].strip(), re.I):
            return "\n".join(lines[:i]).rstrip()
    return body


def _apply_signature(settings: dict, body: str) -> str:
    """Deterministic counterpart to _no_signature_note() - strips any
    sign-off the model wrote anyway despite being told not to (it's asked
    nicely, not enforced, so this can't be skipped), then appends the
    sender's real signature in code. Never relies on the model to have
    reproduced - or omitted - it correctly."""
    signature = (settings.get("email_signature") or "").strip()
    body = _add_availability_line(settings, _strip_trailing_signature(body).rstrip())
    if not signature:
        return body
    return f"{body}\n\n{signature}"


def _add_availability_line(settings: dict, body: str) -> str:
    """The model treats the reference template as a style guide and freely
    rewrites the middle, so a fact that must appear in every email (e.g.
    "I'm based in Berlin and available to join immediately") gets
    dropped when only the template carries it. Added in code instead:
    before a closing "Thanks..." paragraph if there is one, otherwise at
    the end. Skipped if the body already says something equivalent."""
    line = (settings.get("availability_line") or "").strip()
    if not line:
        return body
    lowered = body.lower()
    key_phrases = [p for p in ("join immediately", "immediate joiner", "available immediately") if p in line.lower()]
    if line.lower() in lowered or any(p in lowered for p in key_phrases):
        return body
    paragraphs = body.split("\n\n")
    if len(paragraphs) > 1 and re.match(r"^(thanks|thank you)\b", paragraphs[-1].strip(), re.I):
        paragraphs.insert(len(paragraphs) - 1, line)
    else:
        paragraphs.append(line)
    return "\n\n".join(paragraphs)


def _looking_for(conn, company, settings: dict) -> str:
    """What the sender is actually asking for (e.g. "a remote design role") - a
    per-search goal overrides the global default, since different search
    batches might target different asks; falls back to the global
    "looking_for" setting when the company's search has none set, or the
    company wasn't found via a search at all (e.g. added manually)."""
    search_id = company["search_id"]
    if search_id:
        search = conn.execute("SELECT goal_text FROM searches WHERE id = ?", (search_id,)).fetchone()
        if search and (search["goal_text"] or "").strip():
            return search["goal_text"].strip()
    return (settings.get("looking_for") or "").strip()


def _ask_note(looking_for: str) -> str:
    if not looking_for:
        return ""
    return (
        f" The sender is looking for {looking_for} - state this explicitly as the closing ask "
        f"(not just \"would love to chat\" or \"open to a call\", which leaves the company guessing "
        f"what's actually being requested). Many companies aren't hiring for a full-time role but "
        f"would still say yes to this specific ask, so being vague about it defeats the point of asking."
    )


def _posting_hook_note(posting_context: str) -> str:
    """Companies found via an actual open job posting (as opposed to a cold
    funding-based pitch) already have the strongest possible hook available -
    a real, currently-open role. Overrides the "find a company fact" hook
    instruction below with "use the posting itself"."""
    posting = (posting_context or "").strip()
    if not posting:
        return ""
    return (
        f"\n\nThis company has an actual open posting the sender found (not a cold pitch) - "
        f"lead the subject and opening with that directly instead of searching for an unrelated "
        f"company fact or news angle: {posting}. Reference the specific role by name, and in the "
        f"subject pair it with how the sender can help. This is a "
        f"stronger, more relevant reason to reach out than anything about their funding or a "
        f"generic company fact, so don't bury it or replace it with something else."
    )


def _email_rules_note(settings: dict, looking_for: str = "", posting_context: str = "") -> str:
    """Shared rules for drafting/revising the one outreach email, used by both
    Enrich and Regenerate so they hold to the same bar - kept in one place
    so the model isn't relying on this being buried at the end of a much
    longer, contact-finding-heavy prompt (Enrich) to still take effect."""
    posting_template = (settings.get("email_template_posting") or "").strip()
    general_template = (settings.get("email_template") or "").strip()
    template_set = bool((posting_template if posting_context.strip() else "") or general_template)
    return (
        (
            " Match the reference email's length below - do not force it shorter."
            if template_set
            else " Keep the email under 120 words."
        )
        + " The subject line should NOT mention congrats, funding, or the raise - nearly every "
        + "outreach email to a company post-raise leads with that, so it reads as generic and "
        + "gets ignored. Find a different, more specific hook for the subject instead (something "
        + "about their product, mission, or a news mention from an angle other than \"they just "
        + "raised money\")."
        + " The subject must say where the sender's experience can help THIS company: name the "
        + "company's own problem or goal and the help on offer (for example \"Helping Acme's support "
        + "agents get refunds right\"). It must NOT describe the sender's past work, employer, "
        + "industry or achievements - those belong in the body - and must not be a bare fact about "
        + "the company. Promise only help the sender's background in the email supports."
        + " In the body, spend at most one short sentence on the company. They know what they do, so "
        + "never describe their product, customers or funding back to them. Spend the rest on how the "
        + "sender's experience helps with their problem: tie each piece of experience to a need they "
        + "have and what it would do for them. Do not present a guess about their needs as a fact, "
        + "and do not add experience the sender hasn't given."
        + " Never use an em dash (—) anywhere in the subject or body - use a comma, period, "
        + "or plain hyphen (-) instead."
        + _no_signature_note(settings)
        + _ask_note(looking_for)
        + _posting_hook_note(posting_context)
        + f"{_email_template_note(settings, posting_context)}"
    )


EMAIL_SCHEMA_FIELDS = (
    '"subject": str (specific to this company, saying where the sender can help them - not the '
    "sender's past work, not congrats/funding, not a bare company fact, see instructions above), "
    '"body": str (plain text, may include \\n line breaks)'
)


@router.get("")
def list_companies():
    conn = get_connection()
    try:
        rows = conn.execute("SELECT * FROM companies ORDER BY id ASC").fetchall()
        return [serialize_company(conn, r) for r in rows]
    finally:
        conn.close()


class NewCompany(BaseModel):
    name: str
    sub: str = ""
    funding: str = "Seed"
    fundingAmount: str = ""
    fundingDate: str = ""
    location: str = "Remote"


@router.post("")
def add_company(body: NewCompany):
    conn = get_connection()
    try:
        existing = conn.execute(
            "SELECT id FROM companies WHERE lower(name) = lower(?)", (body.name,)
        ).fetchone()
        if existing:
            # Include the existing row's id so the frontend can open it
            # directly - the duplicate is very often just hidden by the
            # user's current Status/Your call/Source filters, which makes a
            # plain "already exists" message read like a false positive.
            raise HTTPException(409, {
                "message": f'"{body.name}" is already in your list.',
                "companyId": existing["id"],
            })
        cur = conn.execute(
            """INSERT INTO companies (name, sub, funding, funding_amount, funding_date, location, status, source, last_touch, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, 'added', 'Manually added', '—', datetime('now'))""",
            (body.name, body.sub, body.funding, body.fundingAmount, body.fundingDate, body.location),
        )
        company_id = cur.lastrowid
        log_activity(conn, company_id, "you", f"added <strong>{body.name}</strong> manually")
        conn.commit()
        row = conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        return serialize_company(conn, row)
    finally:
        conn.close()


class ImportRow(BaseModel):
    name: str
    funding: str = "—"
    fundingAmount: str = ""
    fundingDate: str = ""
    location: str = "—"
    status: str = "added"
    notes: str = ""
    website: str = ""
    contactName: str = ""
    contactEmail: str = ""


class ImportBody(BaseModel):
    rows: list[ImportRow]


@router.post("/import")
def import_companies(body: ImportBody):
    conn = get_connection()
    added = []
    try:
        existing_names = {
            r["name"].lower()
            for r in conn.execute("SELECT name FROM companies").fetchall()
        }
        for row in body.rows:
            if row.name.strip().lower() in existing_names:
                continue
            cur = conn.execute(
                """INSERT INTO companies (name, funding, funding_amount, funding_date, location, status, notes, website, source, last_touch, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Imported from sheet', '—', datetime('now'))""",
                (row.name, row.funding, row.fundingAmount, row.fundingDate, row.location, row.status, row.notes, row.website),
            )
            company_id = cur.lastrowid
            existing_names.add(row.name.strip().lower())
            if row.contactName or row.contactEmail:
                contact_name = row.contactName or row.contactEmail
                ccur = conn.execute(
                    """INSERT INTO contacts (company_id, initials, name, email)
                       VALUES (?, ?, ?, ?)""",
                    (company_id, _initials(contact_name), contact_name, row.contactEmail),
                )
                conn.execute(
                    "UPDATE companies SET active_contact_id = ? WHERE id = ?",
                    (ccur.lastrowid, company_id),
                )
            log_activity(conn, company_id, "you", "imported from your sheet")
            added.append(company_id)
        if added:
            add_notification(conn, "⇧", f"Imported <strong>{len(added)}</strong> compan{'y' if len(added) == 1 else 'ies'} from your sheet", level="success")
        conn.commit()
        rows = [conn.execute("SELECT * FROM companies WHERE id = ?", (cid,)).fetchone() for cid in added]
        return {"added": len(added), "companies": [serialize_company(conn, r) for r in rows]}
    finally:
        conn.close()


class CompanyPatch(BaseModel):
    status: str | None = None
    decision: str | None = None
    notes: str | None = None
    notesOverview: str | None = None
    followupDate: str | None = None
    activeContact: int | None = None
    archived: bool | None = None
    funding: str | None = None
    fundingAmount: str | None = None
    fundingDate: str | None = None
    location: str | None = None


STATUS_LABELS = {
    "added": "Added", "researching": "Researching", "contacted": "Contacted", "replied": "Replied",
    "interview": "Interview", "offer": "Offer", "rejected": "Rejected",
}
DECISION_LABELS = {
    "pursuing": "Pursuing", "onhold": "On hold",
    "notfit": "Not a fit", "withdrawn": "Withdrawn", "closed": "Closed",
}


@router.patch("/{company_id}")
def patch_company(company_id: int, body: CompanyPatch):
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Company not found")

        if body.status is not None and body.status != row["status"]:
            old_label = STATUS_LABELS.get(row["status"], row["status"])
            new_label = STATUS_LABELS.get(body.status, body.status)
            conn.execute("UPDATE companies SET status = ? WHERE id = ?", (body.status, company_id))
            log_activity(conn, company_id, "you", f"changed stage <strong>{old_label} → {new_label}</strong>")
            if body.status == "contacted":
                followup = date.today() + timedelta(days=7)
                followup_label = f"{followup.strftime('%b')} {followup.day:02d}, {followup.year}"
                conn.execute("UPDATE companies SET followup_date = ? WHERE id = ?", (followup_label, company_id))
                log_activity(conn, company_id, "you", f"follow-up reminder set for <strong>{followup_label}</strong>")
            elif body.status == "replied" and row["followup_date"]:
                conn.execute("UPDATE companies SET followup_date = NULL WHERE id = ?", (company_id,))
                log_activity(conn, company_id, "you", "follow-up reminder cleared - they replied")

        if body.decision is not None and body.decision != row["decision"]:
            old_label = DECISION_LABELS.get(row["decision"], row["decision"])
            new_label = DECISION_LABELS.get(body.decision, body.decision)
            conn.execute("UPDATE companies SET decision = ? WHERE id = ?", (body.decision, company_id))
            log_activity(conn, company_id, "you", f"set <strong>Your call</strong> to <strong>{new_label}</strong> (was {old_label})")

        if body.notes is not None:
            conn.execute("UPDATE companies SET notes = ? WHERE id = ?", (body.notes, company_id))
        if body.notesOverview is not None:
            conn.execute("UPDATE companies SET notes_overview = ? WHERE id = ?", (body.notesOverview, company_id))

        if body.followupDate is not None:
            conn.execute("UPDATE companies SET followup_date = ? WHERE id = ?", (body.followupDate or None, company_id))

        if body.activeContact is not None:
            conn.execute("UPDATE companies SET active_contact_id = ? WHERE id = ?", (body.activeContact, company_id))

        if body.funding is not None:
            conn.execute("UPDATE companies SET funding = ? WHERE id = ?", (body.funding, company_id))
        if body.fundingAmount is not None:
            conn.execute("UPDATE companies SET funding_amount = ? WHERE id = ?", (body.fundingAmount, company_id))
        if body.fundingDate is not None:
            conn.execute("UPDATE companies SET funding_date = ? WHERE id = ?", (body.fundingDate, company_id))
        if body.location is not None:
            conn.execute("UPDATE companies SET location = ? WHERE id = ?", (body.location, company_id))

        if body.archived is not None and bool(body.archived) != bool(row["archived"]):
            conn.execute("UPDATE companies SET archived = ? WHERE id = ?", (int(body.archived), company_id))
            log_activity(
                conn, company_id, "you",
                "archived this company (soft delete — stays in the database)" if body.archived
                else "restored this company from the archive",
            )

        touch_company(conn, company_id)
        conn.commit()
        row = conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        return serialize_company(conn, row)
    finally:
        conn.close()


class NewContact(BaseModel):
    name: str
    title: str = "Co-founder"
    email: str = ""
    linkedinUrl: str = ""


@router.post("/{company_id}/contacts")
def add_contact(company_id: int, body: NewContact):
    conn = get_connection()
    try:
        company = conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        if not company:
            raise HTTPException(404, "Company not found")
        cur = conn.execute(
            """INSERT INTO contacts (company_id, initials, name, title, email, linkedin_body, linkedin_url, pattern_note)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (company_id, _initials(body.name), body.name, body.title, body.email,
             "", body.linkedinUrl, "added manually · not verified"),
        )
        contact_id = cur.lastrowid
        conn.execute("UPDATE companies SET active_contact_id = ? WHERE id = ?", (contact_id, company_id))
        log_activity(conn, company_id, "you", f"added contact <strong>{body.name}</strong> manually")
        touch_company(conn, company_id)
        conn.commit()
        row = conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        return serialize_company(conn, row)
    finally:
        conn.close()


def _advance_from_added(conn, company_id: int, status: str) -> None:
    """A successful Enrich attempt counts as having started researching —
    but only on success. A failed call learned nothing, so the company
    should stay 'added' and remain eligible for the next bulk-enrich pass."""
    if status == "added":
        conn.execute("UPDATE companies SET status = 'researching' WHERE id = ?", (company_id,))
        log_activity(conn, company_id, "claude:Enrich", "changed stage <strong>Added → Researching</strong>")


@router.post("/{company_id}/enrich")
def enrich_company(company_id: int):
    conn = get_connection()
    try:
        company = conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        if not company:
            raise HTTPException(404, "Company not found")
        # Committed immediately, ahead of the (possibly long) AI call below,
        # so a page reload while this is running can still tell it's in
        # progress rather than showing stale idle state.
        conn.execute("UPDATE companies SET enrich_in_progress = 1 WHERE id = ?", (company_id,))
        conn.commit()
        settings = _get_settings(conn)
        has_contacts = conn.execute(
            "SELECT COUNT(*) c FROM contacts WHERE company_id = ?", (company_id,)
        ).fetchone()["c"] > 0

        if not has_contacts:
            # Contact-finding and email-drafting are split into two focused
            # calls rather than one. Bundled together, the email-specific
            # style rules (subject framing, no em dash, matching the
            # reference template) reliably lost out to the heavier
            # multi-person web-search task - a single-purpose call is what
            # already made Regenerate follow these rules well.
            prompt = (
                f"Find 1-3 real founders or decision-makers at the company \"{company['name']}\" "
                f"(website: {company['website'] or 'unknown, search for it'}), including their real "
                f"LinkedIn profile URL if you can find one via search, and one recent, relevant "
                f"news mention (e.g. their funding round). For each person, FIRST search the web for an "
                f"email address actually PUBLISHED for them - search \"<full name> <company> email\", and "
                f"look at press coverage, pitch decks, speaker pages, LinkedIn posts, and the domain of any "
                f"parent or sister company the founders also run (a startup's product website is often NOT "
                f"its email domain, e.g. site acme.club but the founders' emails at acme-labs.com). Return it "
                f"as publishedEmail with the exact page URL in publishedEmailSource ONLY if you actually saw "
                f"that address on a page - never construct or guess one for this field. The domain of a "
                f"published address is the company's real email domain. Also find the company's "
                f"actual email domain (e.g. \"example.com\" - leave blank if you can't confirm it, "
                f"never guess). If nothing is published, before guessing the email pattern, search RocketReach for this "
                f"company (e.g. \"{company['name']} email format rocketreach\") - it publishes each "
                f"company's stated pattern, which is a better starting point than a bare guess. But "
                f"RocketReach's own data is itself inferred from a small sample and is sometimes wrong "
                f"or stale, not independently verified - so even a pattern it states should land around "
                f"60-70% confidence, never 85%+; nothing here is ever confirmed-deliverable, only "
                f"plausible. If RocketReach has no page for this company or doesn't state one, fall back "
                f"to ranking plausible generic patterns by confidence - don't just return your single "
                f"best guess in that case either. For \"pattern\", "
                f"return ONLY one of these exact labels, never an actual email address or anything else: "
                f"firstname, lastname, firstlast, first.last, firstinitiallast, f.last."
            )
            schema = (
                'Schema: {"reasoning": str, "newsMention": str, '
                '"contacts": [{"name": str, "title": str, "emailDomain": str, '
                '"publishedEmail": str (an address for THIS person that you actually saw on a web page, else empty string), '
                '"publishedEmailSource": str (URL of the page where you saw it, else empty string), '
                '"emailCandidates": [{"pattern": "firstname"|"lastname"|"firstlast"|"first.last"|"firstinitiallast"|"f.last", '
                '"confidencePercent": int (0-100)}] '
                '(ranked patterns considered for this person, empty list if you truly cannot guess one), '
                '"linkedinUrl": str (full https://www.linkedin.com/in/... profile URL, empty string if not confidently found, '
                'never guess or invent one)}]}'
            )
            result = ask_json(prompt, schema, allow_web_search=True, label=f"Enrich: {company['name']}")
            run_id = log_run(conn, "Enrich", company["name"], result)

            if result.ok and result.data and result.data.get("contacts"):
                contacts_data = result.data["contacts"]
                names = []
                # An address actually seen on a page beats any pattern guess, and
                # its domain is the company's real email domain even when that
                # differs from the website's (e.g. acme.club vs acme-labs.com) -
                # so one contact's published address fixes the domain for all.
                published_by_contact = [_published_email(c) for c in contacts_data]
                shared_published_domain = next((p.split("@")[1] for p in published_by_contact if p), "")
                for i, c in enumerate(contacts_data):
                    # The model reliably echoes its own pattern examples back
                    # verbatim (e.g. literal "first.last@domain") instead of
                    # substituting the real name, so the actual address is
                    # always built here in code from the contact's real name -
                    # see app/email_patterns.py.
                    published = published_by_contact[i]
                    domain = (
                        (published.split("@")[1] if published else "")
                        or shared_published_domain
                        or extract_domain(c.get("emailDomain") or "")
                        or extract_domain(company["website"] or "")
                    )
                    candidates = rank_email_candidates(c.get("emailCandidates", []), c.get("name", ""), domain)
                    if published:
                        best_email = published
                        source = (c.get("publishedEmailSource") or "").strip()
                        note = f"published at {source} · unverified" if source else "published on a web page · unverified"
                    else:
                        best_email = candidates[0]["email"] if candidates else ""
                        note = "found via web search · unverified" if best_email else "no email pattern found · add manually"
                    cur = conn.execute(
                        """INSERT INTO contacts (company_id, initials, name, title, email, linkedin_body, linkedin_url, pattern_note, email_candidates)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (company_id, _initials(c.get("name", "?")), c.get("name", ""), c.get("title", ""),
                         best_email, "", c.get("linkedinUrl", ""), note,
                         json.dumps(candidates)),
                    )
                    contact_id = cur.lastrowid
                    if c.get("name"):
                        names.append(c["name"])
                    if i == 0:
                        conn.execute("UPDATE companies SET active_contact_id = ? WHERE id = ?", (contact_id, company_id))

                mention = result.data.get("newsMention", "")
                email_subject = f"Re: {company['name']}"
                email_body = f"Hi {', '.join(names) or 'there'} - reaching out about {company['name']}."
                email_prompt = (
                    f"Draft ONE outreach email addressed to {', '.join(names) or 'the team'} at "
                    f"{company['name']}" + (f" ({company['sub']})" if company["sub"] else "") + ", "
                    "together as a group (e.g. \"Hi Sam and Priya,\" for two people, or list first "
                    "names naturally for more) - a single shared email, not a separate one per person. "
                    f"The sender's outreach kit: {_kit_line(settings)}."
                    + (f" Background only, to work out what they may need help with - don't recount it: {mention}." if mention else "")
                    + _email_rules_note(settings, _looking_for(conn, company, settings), company["posting_context"])
                )
                email_schema = 'Schema: {"reasoning": str, ' + EMAIL_SCHEMA_FIELDS + '}'
                email_result = ask_json(email_prompt, email_schema, allow_web_search=True, label=f"Enrich (email): {company['name']}")
                log_run(conn, "Enrich", company["name"], email_result)
                if email_result.ok and email_result.data:
                    email_subject = email_result.data.get("subject") or email_subject
                    email_body = email_result.data.get("body") or email_body
                # Appended in code, never left to the model - see _apply_signature.
                email_body = _apply_signature(settings, email_body)

                conn.execute(
                    "UPDATE companies SET draft_subject = ?, draft_current_version = 1 WHERE id = ?",
                    (email_subject, company_id),
                )
                conn.execute(
                    "INSERT INTO company_draft_versions (company_id, version_num, body) VALUES (?, 1, ?)",
                    (company_id, email_body),
                )
                mention = result.data.get("newsMention", "")
                conn.execute(
                    "UPDATE companies SET enriched_on = ?, enriched_at = datetime('now') WHERE id = ?",
                    (f"Last enriched {{t}} — {len(contacts_data)} contact(s), 1 news mention found", company_id),
                )
                log_activity(conn, company_id, "claude:Enrich",
                             f"found {len(contacts_data)} contact(s)" + (f" and a news mention: {mention}" if mention else ""),
                             run_id)
                add_notification(conn, "✓", f"Enrich complete for <strong>{company['name']}</strong> — {len(contacts_data)} contacts found", level="success")
                _advance_from_added(conn, company_id, company["status"])
            elif result.ok:
                conn.execute(
                    "UPDATE companies SET enriched_on = ?, enriched_at = datetime('now') WHERE id = ?",
                    ("Enrich attempted {t} — no contacts found, try again or add manually", company_id),
                )
                log_activity(conn, company_id, "claude:Enrich", "search ran but found no usable contacts", run_id)
                add_notification(conn, "✓", f"Enrich finished for <strong>{company['name']}</strong> — no contacts found", level="success")
                _advance_from_added(conn, company_id, company["status"])
            else:
                conn.execute(
                    "UPDATE companies SET enriched_on = ?, enriched_at = datetime('now') WHERE id = ?",
                    ("Enrich failed {t} — try again", company_id),
                )
                log_activity(conn, company_id, "claude:Enrich", f"call failed: {result.error}", run_id)
                add_notification(conn, "⚠", f"Enrich failed for <strong>{company['name']}</strong> — {escape(result.error or 'unknown error')}", level="warning")
        else:
            prompt = (
                f"Briefly check for anything new and public about \"{company['name']}\" "
                f"({company['website'] or 'no known website'}) since it was last researched — "
                f"funding news, leadership changes, etc. Do not invent contacts."
            )
            schema = 'Schema: {"reasoning": str, "update": str (1 sentence, or "" if nothing new)}'
            result = ask_json(prompt, schema, allow_web_search=True, label=f"Enrich (refresh): {company['name']}")
            run_id = log_run(conn, "Enrich", company["name"], result)
            if result.ok:
                conn.execute(
                    "UPDATE companies SET enriched_on = ?, enriched_at = datetime('now') WHERE id = ?",
                    ("Last enriched {t} — refreshed, no new contacts found", company_id),
                )
                log_activity(conn, company_id, "claude:Enrich", "refreshed company context, no new contacts", run_id)
                add_notification(conn, "✓", f"Enrich complete for <strong>{company['name']}</strong> — context refreshed", level="success")
                _advance_from_added(conn, company_id, company["status"])
            else:
                conn.execute(
                    "UPDATE companies SET enriched_on = ?, enriched_at = datetime('now') WHERE id = ?",
                    ("Enrich failed {t} — try again", company_id),
                )
                log_activity(conn, company_id, "claude:Enrich", f"call failed: {result.error}", run_id)
                add_notification(conn, "⚠", f"Enrich failed for <strong>{company['name']}</strong> — {escape(result.error or 'unknown error')}", level="warning")

        conn.execute("UPDATE companies SET enrich_in_progress = 0 WHERE id = ?", (company_id,))
        touch_company(conn, company_id)
        conn.commit()
        row = conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        return serialize_company(conn, row)
    finally:
        conn.close()


class RegenerateBody(BaseModel):
    instruction: str = ""


@router.post("/{company_id}/regenerate")
def regenerate_draft(company_id: int, body: RegenerateBody):
    """One shared email draft per company (addressed to everyone there),
    not one per contact — regenerating rewrites that single draft."""
    conn = get_connection()
    try:
        company = conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        if not company:
            raise HTTPException(404, "Company not found")
        conn.execute("UPDATE companies SET regenerate_in_progress = 1 WHERE id = ?", (company_id,))
        conn.commit()
        settings = _get_settings(conn)
        contact_names = [
            r["name"] for r in conn.execute(
                "SELECT name FROM contacts WHERE company_id = ? ORDER BY id ASC", (company_id,)
            ).fetchall() if r["name"]
        ]
        names = ", ".join(contact_names) if contact_names else "the team"
        latest = conn.execute(
            "SELECT * FROM company_draft_versions WHERE company_id = ? ORDER BY version_num DESC LIMIT 1",
            (company_id,),
        ).fetchone()
        base_body = _strip_trailing_signature(latest["body"] if latest else "")
        base_subject = company["draft_subject"] or ""

        prompt = (
            f"Revise this outreach email draft to {names} at {company['name']}"
            + (f" ({company['sub']})" if company["sub"] else "")
            + f". The sender's outreach kit: {_kit_line(settings)}."
            + f"\n\nCurrent subject: {base_subject}\n"
            f"Current draft:\n{base_body}\n\n"
            + (f"Instruction: {body.instruction}" if body.instruction.strip() else "No specific instruction - general polish, keep it tight.")
            + " Also revise the subject line if you can make it more eye-catching or more specific to "
            + "this company/its founders - don't just leave it as-is by default. If the current draft's "
            + "subject and body only have generic details, search the web for one concrete, specific stat "
            + "or fact about this company (a real usage number, client count, model size, etc., not just "
            + "the funding round) and use it to make the subject's offer of help more specific."
            + _email_rules_note(settings, _looking_for(conn, company, settings), company["posting_context"])
        )
        schema = 'Schema: {"reasoning": str, ' + EMAIL_SCHEMA_FIELDS + '}'
        result = ask_json(prompt, schema, allow_web_search=True, label=f"Regenerate: {company['name']}")
        run_id = log_run(conn, "Regenerate", company["name"], result)

        if result.ok and result.data and result.data.get("body"):
            next_version = (latest["version_num"] if latest else 0) + 1
            conn.execute(
                "INSERT INTO company_draft_versions (company_id, version_num, body) VALUES (?, ?, ?)",
                (company_id, next_version, _apply_signature(settings, result.data["body"])),
            )
            new_subject = result.data.get("subject") or base_subject
            conn.execute(
                "UPDATE companies SET draft_current_version = ?, draft_subject = ? WHERE id = ?",
                (next_version, new_subject, company_id),
            )
            suffix = f' ("{body.instruction}")' if body.instruction.strip() else ""
            log_activity(conn, company_id, "claude:your edit", f"regenerated email draft{suffix}", run_id)
        else:
            log_activity(conn, company_id, "claude:your edit", "tried to regenerate the draft but the call failed", run_id)

        conn.execute("UPDATE companies SET regenerate_in_progress = 0 WHERE id = ?", (company_id,))
        touch_company(conn, company_id)
        conn.commit()
        row = conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        return serialize_company(conn, row)
    finally:
        conn.close()


@router.post("/{company_id}/flip-version")
def flip_version(company_id: int, direction: int):
    conn = get_connection()
    try:
        company = conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        if not company:
            raise HTTPException(404, "Company not found")
        total = conn.execute(
            "SELECT COUNT(*) c FROM company_draft_versions WHERE company_id = ?", (company_id,)
        ).fetchone()["c"]
        new_version = min(total, max(1, company["draft_current_version"] + direction))
        if new_version != company["draft_current_version"]:
            conn.execute("UPDATE companies SET draft_current_version = ? WHERE id = ?", (new_version, company_id))
            touch_company(conn, company_id)
        conn.commit()
        row = conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        return serialize_company(conn, row)
    finally:
        conn.close()


@router.post("/{company_id}/send")
def send_email(company_id: int, force: bool = False):
    """With Gmail connected: creates a Gmail draft addressed to everyone
    tracked at this company, resume attached. Nothing is sent and the
    company isn't marked as contacted; Check replies notices when the user
    has sent it. `force` allows a second draft for the same company.

    Without Gmail: only logs the outreach, for a draft copied by hand.
    """
    conn = get_connection()
    try:
        company = conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        if not company:
            raise HTTPException(404, "Company not found")
        contacts = conn.execute("SELECT * FROM contacts WHERE company_id = ?", (company_id,)).fetchall()
        if not contacts:
            raise HTTPException(400, "Add a contact before sending")

        if gmail_client.status()["connected"]:
            message = _create_gmail_draft(conn, company, contacts, force)
        else:
            names = [escape(c["name"]) for c in contacts if c["name"]]
            conn.execute(
                "UPDATE companies SET last_touch = ? WHERE id = ?",
                (date.today().strftime("%b %d"), company_id),
            )
            log_activity(conn, company_id, "you", f"sent email to <strong>{', '.join(names) or 'the team'}</strong>")
            message = "Marked as sent"
        touch_company(conn, company_id)
        conn.commit()
        row = conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        return {"company": serialize_company(conn, row), "message": message}
    finally:
        conn.close()


def _create_gmail_draft(conn, company, contacts, force: bool) -> str:
    recipients = list(dict.fromkeys(c["email"].strip() for c in contacts if c["email"].strip()))
    if not recipients:
        raise HTTPException(400, "None of the contacts has an email address")
    bad = [r for r in recipients if not _EMAIL_RE.match(r)]
    if bad:
        raise HTTPException(400, f"Fix this email address first: {', '.join(bad)}")
    version = conn.execute(
        "SELECT body FROM company_draft_versions WHERE company_id = ? AND version_num = ?",
        (company["id"], company["draft_current_version"]),
    ).fetchone()
    if not version or not version["body"].strip() or not company["draft_subject"].strip():
        raise HTTPException(400, "There's no email drafted yet. Run Enrich first")

    previous = conn.execute(
        "SELECT sent_at FROM gmail_threads WHERE company_id = ? ORDER BY id DESC LIMIT 1", (company["id"],)
    ).fetchone()
    if previous and not force:
        raise HTTPException(409, {
            "message": f"You already {'emailed' if previous['sent_at'] else 'created a Gmail draft for'} {company['name']}.",
            "needsConfirm": True,
        })

    try:
        attachment = load_resume(_get_settings(conn).get("resume_filename", ""))
        draft = gmail_client.create_draft(recipients, company["draft_subject"], version["body"], attachment)
    except AttachmentError as exc:
        raise HTTPException(400, str(exc))
    except gmail_client.GmailError as exc:
        raise HTTPException(502, str(exc))
    conn.execute(
        "INSERT INTO gmail_threads (company_id, draft_id, thread_id) VALUES (?, ?, ?)",
        (company["id"], draft["draft_id"], draft["thread_id"]),
    )
    suffix = f", {attachment[0]} attached" if attachment else ", no resume attached"
    log_activity(
        conn, company["id"], "you",
        f"created a Gmail draft to <strong>{escape(', '.join(recipients))}</strong>{escape(suffix)}",
    )
    return f"Draft created in Gmail{suffix}. Review it and send it there"


@router.get("/{company_id}/runs")
def company_runs(company_id: int):
    conn = get_connection()
    try:
        rows = conn.execute(
            """SELECT r.* FROM runs r
               JOIN activity a ON a.run_id = r.id
               WHERE a.company_id = ?
               ORDER BY r.id DESC""",
            (company_id,),
        ).fetchall()
        from app.repo import serialize_run
        return [serialize_run(r) for r in rows]
    finally:
        conn.close()
