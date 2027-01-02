"""Which USAC rows we keep, and how one Form 470 becomes one board lead.

Only the latest version of a form counts. USAC lists a never-amended form as
form_version "Original" only; an amended form has "Original" and "Current" rows.
So we use a form's Current rows (blank counts as current) when it has any, and
its Original rows otherwise. When Basic Information says a form was amended, its
Original service rows are superseded and never qualify it (`superseded`).

A Form 470 is kept when all of these hold:

1. The latest Basic Information row says f470_status "Certified".
2. Its allowable contract date (ACD) is on or after the cutoff (today in
   America/New_York by default). A form whose ACD has passed is never ingested.
3. It has at least one Services Requested row that is a hardware line item:
   service_category "Category 2", a service type in HARDWARE_SERVICE_TYPES, the
   latest form version, and a function that matches FUNCTION_TAGS (switches,
   wireless access points or controllers, firewalls, routers, UPS / battery
   backup, caching, antennas and connectors, racks, cabling).

Category 2 rows whose function is not hardware (for example "Miscellaneous")
are kept in raw_json for context but never qualify a form on their own.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import date, datetime, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from ..portal_email import _url
from .bom import extract_bom
from .due_time import due_time_line

ET = ZoneInfo("America/New_York")
HARDWARE_SERVICE_TYPES = frozenset({
    "internal connections",
    "managed internal broadband services",
    "basic maintenance of internal connections",
})
# (tag, plain-English name, pattern on the lower-cased function). First match wins.
FUNCTION_TAGS: tuple[tuple[str, str, re.Pattern], ...] = tuple(
    (tag, name, re.compile(rx)) for tag, name, rx in (
        ("wireless_controllers", "Wireless controllers", r"wireless controller"),
        ("wireless_access_points", "Wireless access points", r"wireless access point|\bwaps?\b"),
        ("switches", "Switches", r"\bswitch"),
        ("firewalls", "Firewalls", r"firewall"),
        ("routers", "Routers", r"\brouter"),
        ("ups", "UPS / battery backup", r"uninterrupt|battery backup|\bups\b"),
        ("caching", "Caching", r"\bcaching\b"),
        ("antennas", "Antennas and connectors", r"antenna|connectors"),
        ("racks", "Racks", r"\bracks?\b"),
        ("cabling", "Cabling", r"cabling|\bcable"),
    ))
# USAC repeats a whole service row once per attached RFP document; only these fields differ.
DOCUMENT_FIELDS = frozenset({"rfp_documents", "rfp_upload", "rfp_upload_date"})
USAC_SEARCH = "https://opendata.usac.org/resource/jp7a-89nd.json?application_number={}"


def norm(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()


def text(value: Any, limit: Optional[int] = None) -> Optional[str]:
    """Clean a scalar: strip NULs and whitespace; blank becomes None."""
    if value is None or isinstance(value, (dict, list)):
        return None
    out = str(value).replace("\x00", "").strip()
    return (out[:limit] if limit else out) or None


def url_of(value: Any) -> Optional[str]:
    """Socrata url columns arrive as {"url": ...} or a bare string. http(s) only."""
    if isinstance(value, dict):
        value = value.get("url")
    return _url(text(value)) if value else None


def parse_when(value: Any) -> Optional[datetime]:
    """Socrata floating timestamps carry no zone; USAC dates are read as Eastern."""
    raw = text(value)
    if not raw:
        return None
    try:
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=ET)
    return when.astimezone(timezone.utc)


def function_tag(function: Any) -> Optional[str]:
    f = norm(function)
    return next((tag for tag, _, rx in FUNCTION_TAGS if rx.search(f)), None)


def is_current(row: dict) -> bool:
    return norm(row.get("form_version")) in ("", "current")


def latest_rows(rows: list[dict]) -> list[dict]:
    """One application's rows in the version that counts now. USAC lists a form that was
    never amended as "Original" only; an amended form has both the old "Original" rows
    and the new "Current" ones. A blank version counts as current."""
    current = [r for r in rows if is_current(r)]
    return current or [r for r in rows if norm(r.get("form_version")) == "original"]


def _by_application(rows: list[dict]) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        if app := text(row.get("application_number")):
            groups[app].append(row)
    return groups


def latest_forms(rows: list[dict]) -> dict[str, dict]:
    """One Basic Information row per application number: the latest version, whatever the
    row order. If a version is listed twice, the last modified row wins."""
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    return {app: max(latest, key=lambda r: parse_when(r.get("last_modified_datetime")) or oldest)
            for app, items in _by_application(rows).items() if (latest := latest_rows(items))}


def superseded(basic: dict, services: list[dict]) -> bool:
    """True when the form was amended but these service rows are from its Original version,
    i.e. the amended form no longer asks for them. `services` comes from group_services."""
    return is_current(basic) and not any(is_current(r) for r in services)


def is_c2_row(row: dict, funding_year: str) -> bool:
    """A Category 2 line item of a hardware/network service type, in any form version."""
    return (norm(row.get("service_category")) == "category 2"
            and norm(row.get("service_type")) in HARDWARE_SERVICE_TYPES
            and str(row.get("funding_year") or funding_year).strip() == funding_year
            and bool(text(row.get("application_number"))))


def group_services(rows: list[dict], funding_year: str) -> dict[str, list[dict]]:
    """Latest-version Category 2 rows by application number, only for forms with a hardware
    line. Check each form against its Basic Information row with `superseded` too: these rows
    alone cannot show that an amendment dropped every Category 2 line."""
    groups = {app: [r for r in latest_rows(items) if is_c2_row(r, funding_year)]
              for app, items in _by_application(rows).items()}
    return {app: items for app, items in groups.items()
            if any(function_tag(r.get("function")) for r in items)}


def form_open(basic: dict, cutoff: date) -> bool:
    """Certified, with an allowable contract date on or after the cutoff. Pass the latest version."""
    acd = parse_when(basic.get("allowable_contract_date"))
    return (norm(basic.get("f470_status")) == "certified"
            and acd is not None and acd.astimezone(ET).date() >= cutoff)


def line_items(services: list[dict]) -> list[dict]:
    """Each distinct line item once, in order of first appearance. Rows that differ only in
    DOCUMENT_FIELDS are one line item; any other difference keeps them apart."""
    unique: dict[str, dict] = {}
    for row in services:
        key = json.dumps({k: v for k, v in row.items() if k not in DOCUMENT_FIELDS},
                         sort_keys=True, default=str)
        unique.setdefault(key, row)
    return list(unique.values())


def _line(row: dict) -> str:
    qty = " ".join(filter(None, (text(row.get("quantity")), text(row.get("unit")))))
    parts = [f"{text(row.get('service_type')) or 'Category 2'} / {text(row.get('function')) or 'unspecified'}"]
    if qty:
        parts.append(f"qty {qty}")
    if text(row.get("manufacturer")):
        parts.append(f"manufacturer {text(row.get('manufacturer'))}")
    if text(row.get("installation_initial_configuration")):
        parts.append(f"installation {text(row.get('installation_initial_configuration'))}")
    return "- " + ", ".join(parts)


def build_lead(basic: dict, services: list[dict], funding_year: str) -> dict:
    """Opportunity columns for one Form 470, plus the pieces kept in raw_json."""
    items = line_items(services)            # for quantities; `services` still has every document link
    app = text(basic.get("application_number")) or text(services[0].get("application_number"))
    tags = [t for t in dict.fromkeys(function_tag(r.get("function")) for r in services) if t]
    names = [name for tag, name, _ in FUNCTION_TAGS if tag in tags]
    entity = text(basic.get("billed_entity_name"), 255)
    state = (text(basic.get("billed_entity_state")) or "").upper()[:8] or None
    f470_pdf = url_of(basic.get("f470_number"))
    rfp_urls = list(dict.fromkeys(u for u in (url_of(r.get("rfp_documents")) for r in services) if u))
    link = f470_pdf or (rfp_urls[0] if rfp_urls else USAC_SEARCH.format(app))
    acd = parse_when(basic.get("allowable_contract_date"))
    certified = parse_when(basic.get("certified_datetime"))
    rfp_ids = list(dict.fromkeys(filter(None, [text(basic.get("rfp_identifier")),
                                               *(text(r.get("rfp_identifier")) for r in services)])))

    # Only a form a bot asked for by number (intake.py) can have no Category 2 rows or no hardware tag.
    other = not any(norm(r.get("service_category")) == "category 2" for r in services)
    place = f" ({entity}{', ' + state if state else ''})" if entity else ""

    lines = [
        f"USAC E-Rate Form 470 (FY{funding_year}{'' if other else ' Category 2'}, school or library bid; "
        "not a federal SAM.gov notice).",
        f"Applicant: {entity or '—'} (BEN {text(basic.get('ben')) or '—'}), "
        f"{text(basic.get('applicant_type')) or 'type not stated'}",
        f"Location: {', '.join(filter(None, (text(basic.get('billed_entity_city')), state))) or '—'}",
        f"Form 470: {app}, {text(basic.get('form_nickname')) or 'no nickname'}, "
        f"certified {certified.astimezone(ET):%Y-%m-%d}" if certified else f"Form 470: {app}",
        f"Allowable contract date: {acd.astimezone(ET):%Y-%m-%d} "
        "(the applicant may sign a contract on or after this date)" if acd else "Allowable contract date: —",
        f"RFP: {', '.join(rfp_ids) or 'none listed'}; documents: {', '.join(rfp_urls) or 'none posted'}",
        f"Form 470 PDF: {f470_pdf or '—'}",
        "Bidding on E-Rate work needs a USAC SPIN (service provider number, Form 498).",
        "",
        "Requested services:" if other else "Requested Category 2 equipment:",
        *(_line(r) for r in items),
    ]
    # state_or_local_restrictions is only "Yes" or "No"; the applicant's text is in its _description.
    restrictions = text(basic.get("state_or_local_restrictions_description"))
    for label_, words in (("Category 2 description", text(basic.get("category_two_description"))),
                          ("State or local restrictions",
                           restrictions or text(basic.get("state_or_local_restrictions")))):
        if words:
            lines.extend(["", f"{label_} (applicant's words):", words])
    if due_time := due_time_line(restrictions):
        lines.extend(["", due_time])

    def contact(kind: str) -> Optional[str]:
        return text(basic.get(f"contact_{kind}")) or text(basic.get(f"technical_contact_{kind}"))

    fields = {
        "title": (f"E-Rate FY{funding_year} Category 2: {', '.join(names)}" if names and not other
                  else f"E-Rate FY{funding_year} Form 470") + place,
        "solicitation_number": app,
        "department": entity,
        "posted_at": certified,
        "response_deadline": acd,
        "naics": "541519",
        "pop_city": text(basic.get("billed_entity_city"), 128),
        "pop_state": state,
        "pop_zip": text(basic.get("billed_entity_zip"), 16),
        "pop_country": "USA",
        "set_aside": "No federal set-aside (E-Rate school or library bid)",
        "contact_name": text(contact("name"), 255),
        "contact_email": text(contact("email"), 255),
        "contact_phone": text(contact("phone"), 64),
        "link": link,
        "description": "\n".join(lines),
    }
    bom = extract_bom(items, basic.get("form_nickname"), basic.get("category_two_description"))
    return {"fields": fields, "erate_bom": bom, "functions": tags, "rfp_urls": rfp_urls, "f470_pdf": f470_pdf}
