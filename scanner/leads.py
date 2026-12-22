"""Non-SAM leads on the same bid pipeline as SAM notices.

A Georgia Procurement Registry event, or a lead typed in by hand, becomes one
`opportunities` row plus one score row. Feedback and rejections then work
unchanged. Promoting again refreshes the GPR text and deadline and does not
touch the label or the score. The daily board ingest (scanner.gpr_scraper)
scores a new GPR lead with the normal rules. A later full rescore refreshes the
score (Dec 22) but never takes a lead that is already shown off the board.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import insert, select, update

from .config import load_profiles
from .db import engine, gpr_events, opportunities, scores, utcnow
from .erate import SOURCE as ERATE_SOURCE
from .scoring import profile_hash
from .sled import PORTALS

# pardo = imported from pardo.db. fedconnect, dibbs and portal are leads a bot
# pushed from somewhere other than SAM.gov (POST /opportunities/ingest).
# bulk_csv, api, and an unenriched "sam" row are SAM: a later scan may adopt
# them. A blank source is an older SAM row from before the column existed.
LEAD_SOURCES = ("gpr", "manual", "pardo", "fedconnect", "dibbs", "portal", "portal_email", ERATE_SOURCE,
                *PORTALS)


def is_lead_source(source: Optional[str]) -> bool:
    return (source or "") in LEAD_SOURCES


def _profile_id(profile_id: Optional[str] = None) -> str:
    profiles = load_profiles()
    if profile_id and profile_id in profiles:
        return profile_id
    return next(iter(profiles))


def _clip(value: Optional[str], n: int) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text[:n] or None


def upsert_lead(notice_id: str, *, title: str, source: str, department: Optional[str] = None,
                deadline: Optional[datetime] = None, url: Optional[str] = None,
                notice_type: Optional[str] = None, solicitation_number: Optional[str] = None,
                description: Optional[str] = None, posted_at: Optional[datetime] = None,
                score_value: float = 50.0, conn=None) -> dict:
    """Insert or refresh one lead. Returns {notice_id, source, created}."""
    if source not in LEAD_SOURCES:
        raise ValueError(f"source must be one of {LEAD_SOURCES}")
    notice_id = (notice_id or "").strip()
    if not notice_id or len(notice_id) > 64:
        raise ValueError("notice_id must be 1–64 characters")
    title = (title or "").strip() or notice_id
    pid = _profile_id()
    now = utcnow()
    kind = _clip(notice_type, 64) or ("GPR" if source == "gpr" else "Lead")
    fields = {
        "title": title,
        "department": _clip(department, 255),
        "response_deadline": deadline,
        "link": url,
        "type": kind,
        "base_type": kind,
        "description": description,
        "solicitation_number": _clip(solicitation_number, 128) or notice_id,
        "posted_at": posted_at or now,
        "active": "Yes",
        "updated_at": now,
    }
    if conn is None:
        with engine.begin() as c:
            return _upsert(c, notice_id, source, pid, now, fields, score_value)
    return _upsert(conn, notice_id, source, pid, now, fields, score_value)


def _upsert(conn, notice_id: str, source: str, pid: str, now, fields: dict, score_value: float) -> dict:
    existing = conn.execute(select(opportunities.c.source)
                            .where(opportunities.c.notice_id == notice_id)).first()
    created = existing is None
    if existing is not None and (existing.source or "") not in LEAD_SOURCES:
        raise ValueError(f"notice {notice_id} is a SAM notice")
    if existing is not None and existing.source != source:
        raise ValueError(f"notice {notice_id} is already a {existing.source} lead")
    if created:
        conn.execute(insert(opportunities).values(
            notice_id=notice_id, sam_notice_id=notice_id, source=source,
            version=1, alert_version=1, first_seen_at=now, **fields))
    else:
        # Refresh the text the registry sent. Leave version alone so this
        # is not an amendment, and never touch feedback.
        refresh = {k: fields[k] for k in ("title", "department", "response_deadline", "link",
                                           "type", "base_type", "solicitation_number", "updated_at")}
        if fields.get("description"):
            refresh["description"] = fields["description"]
        conn.execute(update(opportunities).where(opportunities.c.notice_id == notice_id).values(**refresh))
    have = conn.execute(select(scores.c.id).where(scores.c.notice_id == notice_id,
                                                   scores.c.profile_id == pid)).first()
    if have is None:
        conn.execute(insert(scores).values(
            notice_id=notice_id, profile_id=pid, score=float(score_value), bucket="interested",
            pursuit="bid", reasons=[f"lead: {source}"], notice_version=1,
            profile_hash=profile_hash(load_profiles()[pid]), scored_at=now, flags=[]))
    return {"notice_id": notice_id, "source": source, "created": created}


def gpr_notice_id(conn, esource_number: str) -> str:
    """The board id for one GPR event.

    The same id the daily board ingest uses (`gpr-` plus the normalized
    solicitation). If a lead for this event is already stored under an older
    id, that id wins so feedback stays on the row Julio already has.
    """
    from .gpr_scraper import notice_id_for
    from .identity import solicitation_number_key
    preferred = notice_id_for(esource_number)
    key = solicitation_number_key(esource_number)
    rows = conn.execute(select(
        opportunities.c.notice_id, opportunities.c.solicitation_number,
        opportunities.c.first_seen_at, opportunities.c.source)
        .where(opportunities.c.source == "gpr")).all()
    hits = []
    for row in rows:
        if row.notice_id in (esource_number, preferred):
            hits.append(row)
            continue
        if key and solicitation_number_key(row.solicitation_number) == key:
            hits.append(row)
    if not hits:
        return preferred

    def _when(row):
        value = row.first_seen_at
        if value is None:
            return datetime.min.replace(tzinfo=timezone.utc)
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value

    return min(hits, key=lambda row: (_when(row), row.notice_id)).notice_id


def promote_gpr(esource_number: str) -> dict:
    """Upsert the pipeline row for one stored GPR event. Missing event → KeyError.

    Uses the same notice id as the board ingest, or the id already on the board
    for this event, so "Add to pipeline" cannot create a second lead.
    """
    esource_number = (esource_number or "").strip()
    with engine.connect() as conn:
        row = conn.execute(select(gpr_events).where(gpr_events.c.esource_number == esource_number)).first()
        if row is None:
            raise KeyError(esource_number)
        notice_id = gpr_notice_id(conn, esource_number)
    e = row._mapping
    return upsert_lead(
        notice_id, title=e["title"] or esource_number, source="gpr",
        department=e["agency_name"], deadline=e["closing_at"], url=e["url"],
        notice_type=e["event_type"] or "GPR", solicitation_number=esource_number,
        description=e["description"], posted_at=e["posting_at"],
        score_value=float(e["fit_points"]) if e["fit_points"] is not None else 50.0,
    )
