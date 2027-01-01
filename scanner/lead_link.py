"""A lead's link, when someone corrected it (Dec 31).

`opportunities.link` is what the source sent, and ingest rewrites it on every refresh, so
an edit never goes there. It is kept on the contract work record in two layers:

    link_manual    Julio's own edit (dashboard, owner token, an admin profile)
    link_override  a bot's edit (SCANNER_LINK_EDITORS) or a team member's

each with _by, _at and _note. The link in force is the first that exists of link_manual,
link_override, opportunities.link. Nothing here writes; scanner/work_record.py does.
"""
from __future__ import annotations

from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

from sqlalchemy import or_, select

from .config import settings
from .db import as_utc, contract_work_records, engine

MANUAL, OVERRIDE = "link_manual", "link_override"
LAYERS = ((MANUAL, "manual"), (OVERRIDE, "override"))       # strongest first
COLUMNS = tuple(f"{layer}{part}" for layer, _ in LAYERS for part in ("", "_by", "_at", "_note"))
EXTRA_FIELDS = ("link_raw", "link_source") + COLUMNS        # what the API adds next to `link`
MAX_LINK, MAX_NOTE = 2000, 500


def clean(v: str) -> str:
    """The link as given, or ValueError. Never repaired: a link is used as sent or refused."""
    if len(v) > MAX_LINK:
        raise ValueError(f"link must be at most {MAX_LINK} characters")
    if any(c.isspace() or not c.isprintable() or c in '<>"\\' for c in v):
        raise ValueError('link must not contain spaces, line breaks, backslashes, quotes or < >')
    try:
        u = urlsplit(v)
        host, _ = u.hostname, u.port            # a bad port raises here
    except ValueError:
        raise ValueError("link is not a valid web address") from None
    if u.scheme not in ("http", "https") or not host:
        raise ValueError("link must be a full http:// or https:// address with a host, like "
                         "https://portal.example.gov/bid/123 (null clears it)")
    if "@" in u.netloc:
        raise ValueError("link must not contain a user name or password (user:pass@host)")
    return v


def layer_for(who: Any) -> Optional[str]:
    """Which layer this caller writes, or None when they may not edit the link. A team
    member writes the shared layer, like the other work fields (viewers can't write at all)."""
    if who.is_owner:
        return MANUAL
    if who.kind == "member" or (who.kind == "bot" and who.name.lower() in settings.link_editors):
        return OVERRIDE
    return None


def refusal() -> str:
    return (f"only Julio and these bots may change a lead's link: {', '.join(settings.link_editors) or 'none'}. "
            "Nothing in this request was saved. Send it again without link and link_note, and ask one of them "
            "to change the link.")


def effective(raw: Optional[str], rec: dict) -> tuple[Optional[str], Optional[str]]:
    """(link in force, manual | override | raw); (None, None) when there is no link at all."""
    for column, source in LAYERS:
        if rec.get(column):
            return rec[column], source
    return (raw, "raw") if raw else (None, None)


def fields(raw: Optional[str], rec: dict) -> dict:
    """The whole link block: the link in force, the source's own, and both layers."""
    link, source = effective(raw, rec)
    out = {"link": link, "link_raw": raw, "link_source": source}
    for c in COLUMNS:
        v = rec.get(c)
        out[c] = (as_utc(v).isoformat() if v else None) if c.endswith("_at") else v
    return out


def edits(conn, notice_ids: Iterable[str]) -> dict[str, dict]:
    """{notice_id: link columns} for the leads whose link someone edited."""
    ids, c = list(notice_ids), contract_work_records.c
    if not ids:
        return {}
    rows = conn.execute(select(c.notice_id, *(c[n] for n in COLUMNS)).where(
        c.notice_id.in_(ids), or_(c.link_manual.is_not(None), c.link_override.is_not(None))))
    return {r.notice_id: dict(r._mapping) for r in rows}


def attach(items: list[dict], conn=None) -> list[dict]:
    """Put the link in force on lead rows going out. A lead nobody edited is left as it is."""
    if conn is None:
        with engine.connect() as own:
            return attach(items, own)
    found = edits(conn, {i["notice_id"] for i in items})
    for i in items:
        if i["notice_id"] in found:
            i.update(fields(i.get("link"), found[i["notice_id"]]))
    return items


def plan(changes: dict, cur: dict, layer: str) -> tuple[dict, list[tuple], list[str]]:
    """(columns to store without _by / _at, history rows (field, old, new), request fields changed).

    A new link drops the old note, which explained the old link; history keeps both."""
    if "link" not in changes and "link_note" not in changes:
        return {}, [], []
    old, old_note = cur.get(layer), cur.get(f"{layer}_note")
    new = changes.get("link", old)
    note = changes["link_note"] if "link_note" in changes else (old_note if new == old else None)
    if note and not new:
        raise ValueError("link_note explains a link: send it together with link")
    values, trail, changed = {}, [], []
    if new != old:
        values[layer] = new
        trail.append((layer, old, new))
        changed.append("link")
    if note != old_note:
        values[f"{layer}_note"] = note
        trail.append((f"{layer}_note", old_note, note))
        changed.append("link_note")
    return values, trail, changed
