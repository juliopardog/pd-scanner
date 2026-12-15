"""Bid tracking part 5: the debrief reminder.

Julio enters the day the award notice (or a notice that his offer was excluded)
reached him. The scanner sets the deadline to request a debriefing: the date the
notice itself states, if he enters one, else 3 days after he received it (FAR
15.505 and 15.506 give 3 days). It goes on his Deadlines calendar as "Debrief
request due", the usual deadline alerts fire, and a request is drafted for him
to send himself. Nothing is sent from here. Marking it sent ends the alerts.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Optional

from sqlalchemy import delete, insert, select, update

from .db import debrief_requests, engine, opportunities, submitted_bids, utcnow

SLOT = "debrief"
DAYS = 3
KINDS = ("award", "exclusion")
LABEL = "Debrief request due"


class DebriefError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def due_date(received_on: date, stated: Optional[date] = None) -> date:
    return stated or received_on + timedelta(days=DAYS)


def _deadline_at(d: date) -> datetime:
    from .config import load_profiles
    from .deadlines import ET, _clock, config
    cfg = next((c for c in (config(p) for p in load_profiles().values()) if c), None) or {}
    return datetime.combine(d, _clock(cfg), ET)


def set_notice(notice_id: str, who: str, received_on: date, kind: str = "award",
               stated_deadline: Optional[date] = None, profile_id: Optional[str] = None) -> dict:
    """Record when the award or exclusion notice reached Julio and set the deadline."""
    from . import deadlines
    if kind not in KINDS:
        raise DebriefError(422, f"kind must be one of: {', '.join(KINDS)}")
    from .deadlines import today_et
    if received_on > today_et():
        raise DebriefError(422, "the day the notice reached you can't be in the future")
    if stated_deadline is not None and stated_deadline < received_on:
        raise DebriefError(422, "the notice's deadline can't be before the day it reached you")
    with engine.connect() as c:
        if not c.execute(select(opportunities.c.notice_id).where(opportunities.c.notice_id == notice_id)).first():
            raise DebriefError(404, "notice not found")
        sb = c.execute(select(submitted_bids.c.profile_id).where(submitted_bids.c.notice_id == notice_id)).first()
    if sb and sb.profile_id:
        profile_id = sb.profile_id                     # the profile the bid went in under
    if profile_id is None:
        from .config import load_profiles
        profile_id = next(iter(load_profiles()))
    due = due_date(received_on, stated_deadline)
    row = deadlines.set_manual(notice_id, "OTHER", _deadline_at(due), label=LABEL, slot=SLOT, author=who)
    now = utcnow()
    values = dict(profile_id=profile_id, kind=kind, received_on=received_on.isoformat(),
                  stated_deadline=stated_deadline.isoformat() if stated_deadline else None,
                  due_on=due.isoformat(), deadline_id=row["id"], requested_on=None, updated_at=now)
    with engine.begin() as c:
        if c.execute(select(debrief_requests.c.notice_id).where(debrief_requests.c.notice_id == notice_id)).first():
            c.execute(update(debrief_requests).where(debrief_requests.c.notice_id == notice_id).values(**values))
        else:
            c.execute(insert(debrief_requests).values(notice_id=notice_id, created_by=who, created_at=now, **values))
    return get(notice_id)


def mark_sent(notice_id: str, sent_on: Optional[date] = None) -> dict:
    """Julio sent the request himself. The deadline comes off the calendar and alerts stop."""
    from . import deadlines
    with engine.begin() as c:
        if not c.execute(select(debrief_requests.c.notice_id)
                         .where(debrief_requests.c.notice_id == notice_id)).first():
            raise DebriefError(404, "no debrief reminder on this notice")
        c.execute(update(debrief_requests).where(debrief_requests.c.notice_id == notice_id).values(
            requested_on=(sent_on or _today()).isoformat(), updated_at=utcnow()))
    deadlines.clear_manual(notice_id, "OTHER", SLOT)
    return get(notice_id)


def _today() -> date:
    from .deadlines import today_et
    return today_et()


def remove(notice_id: str) -> bool:
    from . import deadlines
    deadlines.clear_manual(notice_id, "OTHER", SLOT)
    with engine.begin() as c:
        return bool(c.execute(delete(debrief_requests).where(debrief_requests.c.notice_id == notice_id)).rowcount)


def active_notice_ids(conn, profile_id: Optional[str] = None) -> set[str]:
    """Notices with a debrief deadline still open, so the calendar and alerts keep
    them whatever the bid's status is now (usually lost). With a profile, only
    that profile's, so each deadline alerts once."""
    q = select(debrief_requests.c.notice_id).where(debrief_requests.c.requested_on.is_(None))
    if profile_id is not None:
        q = q.where(debrief_requests.c.profile_id == profile_id)
    return {r.notice_id for r in conn.execute(q)}


def get(notice_id: str) -> Optional[dict]:
    with engine.connect() as c:
        r = c.execute(select(debrief_requests).where(debrief_requests.c.notice_id == notice_id)).first()
        if not r:
            return None
        d = dict(r._mapping)
        for k in ("created_at", "updated_at"):
            d[k] = d[k].isoformat() if d.get(k) else None
        d["draft"] = draft(c, notice_id, d)
    return d


def draft(conn, notice_id: str, rec: dict) -> dict:
    """The request, for Julio to read, edit and send himself."""
    from .config import load_profiles
    o = conn.execute(select(opportunities.c.title, opportunities.c.solicitation_number,
                            opportunities.c.contact_name, opportunities.c.contact_email)
                     .where(opportunities.c.notice_id == notice_id)).first()
    sb = conn.execute(select(submitted_bids.c.contracting_officer)
                      .where(submitted_bids.c.notice_id == notice_id)).first()
    company = next((p.get("name") for p in load_profiles().values() if p.get("name")), "our company")
    sol = (o.solicitation_number if o else None) or notice_id
    title = (o.title if o else None) or ""
    co = (sb.contracting_officer if sb and sb.contracting_officer else None) or (o.contact_name if o else None)
    excluded = rec.get("kind") == "exclusion"
    what = "that our offer was excluded from the competition" if excluded else "of the contract award"
    asks = ([
        "the agency's evaluation of the significant elements in our proposal",
        "a summary of the rationale for excluding our offer",
        "reasonable responses to relevant questions about whether source selection procedures were followed",
    ] if excluded else [
        "the significant weaknesses or deficiencies in our proposal, if any",
        "the overall evaluated cost or price and technical rating of the successful offeror and of our offer",
        "the overall ranking of all offerors, if one was developed",
        "a summary of the rationale for the award",
        "reasonable responses to relevant questions about whether source selection procedures were followed",
    ])
    body = "\n".join([
        f"Dear {co or 'Contracting Officer'},",
        "",
        f"{company} requests a debriefing on solicitation {sol}" + (f", {title}" if title else "") + ".",
        f"We received the notice {what} on {rec['received_on']}.",
        "",
        "Under FAR " + ("15.505" if excluded else "15.506") + ", please include:",
        *[f"- {a}" for a in asks],
        "",
        "If this was a simplified acquisition, we ask instead for a brief explanation of the basis "
        "for the award decision under FAR 13.106-3(d).",
        "",
        "We are glad to take the debriefing in writing, by phone or in a meeting, whichever you prefer.",
        "",
        "Thank you,",
        "Julio",
        company,
    ])
    return {"to": (o.contact_email if o else None), "subject": f"Debriefing request: solicitation {sol}",
            "body": body}
