from html import escape

from fastapi import APIRouter, HTTPException

from app.db import get_connection
from app.firecrawl_client import extract_postings_from_url, is_configured, search_job_postings
from app.repo import add_notification, log_activity, serialize_company

router = APIRouter(prefix="/api/job-postings", tags=["job-postings"])

JOB_SITES = "site:wellfound.com OR site:workatastartup.com OR site:jobs.ashbyhq.com OR site:jobs.lever.co"
MAX_SOURCES_PER_RUN = 8  # caps Firecrawl credit usage per click


@router.post("/find")
def find_job_postings():
    """Second discovery source alongside Fetch (see searches.py) - finds
    companies with an actual open posting right now, rather than a
    funding-based cold-outreach target. Feeds into the same companies
    table; posting_context is what makes the drafted email reference the
    specific role instead of a funding angle - see companies.py."""
    if not is_configured():
        raise HTTPException(400, "Add your Firecrawl key in Settings first")

    conn = get_connection()
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = 'looking_for'").fetchone()
        goal = (row["value"] if row else "").strip()
        if not goal:
            raise HTTPException(400, "Fill in \"What you're looking for\" in Settings first")
        existing_lower = {r["name"].lower() for r in conn.execute("SELECT name FROM companies").fetchall()}

        try:
            results = search_job_postings(f"{goal} at a startup {JOB_SITES}", limit=MAX_SOURCES_PER_RUN)
        except Exception as exc:
            add_notification(conn, "⚠", f"Job posting search failed — {escape(str(exc))}", level="warning")
            conn.commit()
            return {"added": 0, "companies": []}

        added_ids = []
        for result in results:
            url = result.get("url", "")
            if not url:
                continue
            try:
                jobs = extract_postings_from_url(url, goal)
            except Exception:
                continue  # one bad URL shouldn't fail the whole batch

            for job in jobs:
                name = (job.get("company") or "").strip()
                if not name or name.lower() in existing_lower:
                    continue
                title = (job.get("title") or "").strip()
                apply_url = (job.get("apply_url") or "").strip() or url
                posting_context = f"{title} - {apply_url}".strip(" -")

                cur = conn.execute(
                    """INSERT INTO companies (name, location, status, source, last_touch, posting_context, updated_at)
                       VALUES (?, ?, 'added', 'Firecrawl: open posting', '—', ?, datetime('now'))""",
                    (name, job.get("location", ""), posting_context),
                )
                company_id = cur.lastrowid
                existing_lower.add(name.lower())
                log_activity(
                    conn, company_id, "you",
                    f"found via an open posting: <strong>{escape(title) or 'job listing'}</strong>",
                )
                added_ids.append(company_id)

        if added_ids:
            add_notification(conn, "⚡", f"Found {len(added_ids)} new companies with open postings", level="success")
        else:
            add_notification(conn, "⚡", "No new job postings found this time", level="success")
        conn.commit()

        rows = [conn.execute("SELECT * FROM companies WHERE id = ?", (cid,)).fetchone() for cid in added_ids]
        return {"added": len(added_ids), "companies": [serialize_company(conn, r) for r in rows]}
    finally:
        conn.close()
