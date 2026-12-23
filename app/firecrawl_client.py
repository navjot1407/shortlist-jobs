"""Firecrawl: finds actual open job postings, as a
second discovery source alongside the funding-based Fetch flow (see
app/routers/searches.py). Uses the firecrawl-py SDK directly rather than
hand-rolled REST calls, since the SDK tracks Firecrawl's own API surface
more reliably than this file could.

Note: Firecrawl's /extract endpoint is deprecated ("in maintenance mode,
use is discouraged" per the SDK's own docstring as of firecrawl-py 4.x).
This uses scrape() with a JSON-format extraction per URL instead, which
is the current recommended replacement for pulling structured data out
of a known page.
"""

from app import secret_store

JOB_POSTING_SCHEMA = {
    "type": "object",
    "properties": {
        "jobs": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "company": {"type": "string"},
                    "location": {"type": "string"},
                    "apply_url": {"type": "string"},
                },
            },
        }
    },
}

EXTRACT_PROMPT = (
    "Extract every job listing on this page that fits someone looking for {goal} - job title, "
    "hiring company name, location, and the direct application URL for each. Skip listings that don't fit."
)


def is_configured() -> bool:
    return bool(secret_store.get("FIRECRAWL_API_KEY"))


def _client():
    from firecrawl import Firecrawl

    return Firecrawl(api_key=secret_store.get("FIRECRAWL_API_KEY"))


def search_job_postings(query: str, limit: int = 10) -> list[dict]:
    """Broad discovery, no specific site in mind. Returns
    [{"title": str, "url": str, "description": str}, ...]."""
    result = _client().search(query, limit=limit)
    web = result.web or []
    return [
        {"title": r.title or "", "url": r.url, "description": r.description or ""}
        for r in web
        if r.url
    ]


def extract_postings_from_url(url: str, goal: str) -> list[dict]:
    """Structured extraction from one known job-board/careers page. Returns
    [{"title": str, "company": str, "location": str, "apply_url": str}, ...]."""
    doc = _client().scrape(
        url,
        formats=[{"type": "json", "prompt": EXTRACT_PROMPT.replace("{goal}", goal), "schema": JOB_POSTING_SCHEMA}],
    )
    data = doc.json if isinstance(doc.json, dict) else {}
    jobs = data.get("jobs", [])
    return jobs if isinstance(jobs, list) else []
