"""Which posting is the same opportunity.

SAM.gov gives every amendment its own notice id. We treat two postings as one
opportunity when the solicitation number and the agency match. Description-only
edits are saved, but they are not a reason to alert again. A change to the due
date, the set-aside, the award value, or the other fields below is.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from .db import as_utc

# Changes that justify another alert. A description-only edit is not one of them.
MATERIAL_FIELDS = (
    "title", "type", "set_aside_code", "response_deadline",
    "naics", "psc", "pop_state", "pop_city", "active", "award_amount",
)

_GENERIC_SOLICITATIONS = {
    "NA", "NONE", "NULL", "TBD", "TBA", "NOTAVAILABLE", "NONUMBER",
    "SEEATTACHED", "SEEDESCRIPTION", "UNKNOWN",
}
_AGENCY_WORDS = re.compile(r"\b(THE|DEPT|DEPARTMENT|OF)\b")


def solicitation_number_key(value) -> str | None:
    """Stable solicitation number: case, whitespace, and -_/ ignored."""
    if value is None:
        return None
    key = re.sub(r"[\s\-_/]+", "", str(value).upper())
    if len(key) < 4 or key in _GENERIC_SOLICITATIONS:
        return None
    return key


def agency_key(department, subtier=None) -> str:
    """Agency name with 'Department of' / 'Dept of' folded out of the way.

    "COMMERCE, DEPARTMENT OF" and "DEPT OF COMMERCE" are the same agency.
    A missing department falls back to the sub-tier. Empty means unknown.
    """
    raw = department or subtier or ""
    text = re.sub(r"[^A-Z0-9]+", " ", str(raw).upper())
    text = _AGENCY_WORDS.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"^(US|U S)\s+", "", text)
    return text.strip()


def solicitation_key(solicitation_number, department=None, subtier=None) -> tuple[str, str] | None:
    sol = solicitation_number_key(solicitation_number)
    agency = agency_key(department, subtier)
    if not sol or not agency:
        return None
    return (sol, agency)


def key_for_row(row: dict) -> tuple[str, str] | None:
    return solicitation_key(row.get("solicitation_number"), row.get("department"), row.get("subtier"))


def norm_award(value) -> str:
    """'$250,000.00' and '250000' compare equal. Empty stays empty."""
    if value is None:
        return ""
    text = str(value).strip().replace("$", "").replace(",", "").replace(" ", "")
    if not text:
        return ""
    try:
        number = Decimal(text)
    except InvalidOperation:
        return text.upper()
    rendered = format(number, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered or "0"


def parse_award(value) -> str | None:
    text = norm_award(value)
    return text or None


def _norm_field(field: str, value) -> str:
    if field == "award_amount":
        return norm_award(value)
    if field == "response_deadline":
        if value in (None, ""):
            return ""
        if isinstance(value, datetime):
            dt = as_utc(value)
            return "" if dt is None else dt.strftime("%Y-%m-%dT%H:%M:%S")
        return str(value).strip()
    if value is None:
        return ""
    return str(value).strip()


def material_changed(old: dict, new: dict) -> bool:
    """True when an alert-worthy field changed. Fields absent from `new` are ignored."""
    for field in MATERIAL_FIELDS:
        if field not in new:
            continue
        if _norm_field(field, old.get(field)) != _norm_field(field, new.get(field)):
            return True
    return False


def is_older_posting(incoming_posted, current_posted) -> bool:
    """A notice posted earlier must not overwrite the amendment we already stored."""
    incoming, current = as_utc(incoming_posted), as_utc(current_posted)
    if incoming is None or current is None:
        return False
    return incoming < current


def posting_wins(incoming_id: str, incoming_posted, current_sam_id: str, current_posted) -> bool:
    """Whether a different SAM notice should replace the posting we already kept.

    A later `posted_at` wins. When the timestamps are equal (or missing), the
    greater notice id wins. That choice does not depend on CSV row order, so
    ingesting the same extract again does not flip the record or alert again.
    """
    if is_older_posting(current_posted, incoming_posted):
        return True
    if is_older_posting(incoming_posted, current_posted):
        return False
    return (incoming_id or "") > (current_sam_id or "")


def origin_key(row: dict) -> tuple:
    """Earliest posting we saw wins the permanent id (so history stays put)."""
    seen = as_utc(row.get("first_seen_at")) or as_utc(row.get("posted_at"))
    if seen is None:
        seen = datetime(9999, 1, 1, tzinfo=timezone.utc)
    return (seen, row.get("notice_id") or "")


def recency_key(row: dict) -> tuple:
    """Newest posted content is the one we keep on the record."""
    posted = as_utc(row.get("posted_at")) or datetime.min.replace(tzinfo=timezone.utc)
    updated = as_utc(row.get("updated_at")) or posted
    return (posted, updated, row.get("notice_id") or "")
