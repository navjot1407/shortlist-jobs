"""Turns an email-pattern label + a contact's real name into an actual
guessed email address, deterministically in code rather than trusting the
model to do the name substitution itself.

Why this exists: the Enrich prompt asks the model to rank plausible email
patterns (e.g. "firstname@", "first.last@"), giving those literal strings
as examples of pattern *names*. The model reliably echoes them back
verbatim as the "pattern" field - so without this module, a contact named
"Naman Pushp" would end up with the literal, useless email
"first.last@example.com" instead of "jane.doe@example.com". Shared
between app/routers/companies.py (new Enrich runs) and app/db.py (a
one-time migration that repairs contacts already saved with this bug).
"""

import re

# Canonical pattern key -> template using {first}/{last}/{f}/{l} (first
# initial / last initial). Only these keys are ever trusted to build a real
# address - anything else the model returns is treated as unrecognized and
# dropped rather than guessed at.
PATTERN_TEMPLATES = {
    "firstname": "{first}",
    "first": "{first}",
    "lastname": "{last}",
    "last": "{last}",
    "firstlast": "{first}{last}",
    "first.last": "{first}.{last}",
    "firstinitiallast": "{f}{last}",
    "f.last": "{f}.{last}",
    "firstinitial.last": "{f}.{last}",
    "first.lastinitial": "{first}.{l}",
    "firstlastinitial": "{first}{l}",
    "flast": "{f}{last}",
}


def normalize_pattern_key(raw: str) -> str:
    """Strip the trailing "@" or "@domain.com" the model tends to append to
    its pattern examples, and anything else that isn't a letter or dot."""
    key = (raw or "").strip().lower()
    key = key.split("@")[0]
    return re.sub(r"[^a-z.]", "", key)


def split_name_parts(name: str) -> tuple[str, str]:
    parts = [re.sub(r"[^a-zA-Z'-]", "", p).lower() for p in (name or "").split()]
    parts = [p for p in parts if p]
    if not parts:
        return "", ""
    first = parts[0]
    last = parts[-1] if len(parts) > 1 else ""
    return first, last


def extract_domain(text: str) -> str:
    """Pulls a bare domain (e.g. "example.com") out of a website URL or an
    already-domain-shaped string."""
    text = (text or "").strip().lower()
    text = re.sub(r"^[a-z]+://", "", text)
    text = text.split("/")[0]
    if text.startswith("www."):
        text = text[4:]
    return text


def build_candidate_email(pattern_raw: str, name: str, domain: str) -> str:
    """Returns "" if the pattern isn't recognized, the name can't supply the
    name part the pattern needs (e.g. a last-name pattern but no last name
    known), or there's no domain to attach - never a half-built guess."""
    domain = extract_domain(domain)
    if not domain:
        return ""
    template = PATTERN_TEMPLATES.get(normalize_pattern_key(pattern_raw))
    if not template:
        return ""
    first, last = split_name_parts(name)
    if not first:
        return ""
    if ("{last}" in template or "{l}" in template) and not last:
        return ""
    local = template.format(first=first, last=last, f=first[:1], l=last[:1])
    return f"{local}@{domain}"


def rank_email_candidates(raw_candidates: list, name: str, domain: str) -> list[dict]:
    """Cleans up the model's pattern guesses, builds the real address for
    each by substituting this contact's actual name (dropping any pattern
    that can't be turned into a real address), then sorts highest
    confidence first. The top one is the contact's email."""
    cleaned = []
    for c in raw_candidates or []:
        pattern = (c.get("pattern") or "").strip()
        if not pattern:
            continue
        try:
            confidence = max(0, min(100, int(c.get("confidencePercent", 0))))
        except (TypeError, ValueError):
            confidence = 0
        email = build_candidate_email(pattern, name, domain)
        if not email:
            continue
        cleaned.append({"pattern": pattern, "confidencePercent": confidence, "email": email})
    cleaned.sort(key=lambda c: c["confidencePercent"], reverse=True)
    return cleaned
