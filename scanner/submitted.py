"""Bid tracking part 1: Mark submitted.

Julio records a bid he sent: the day it went, his total price, the proposal
file name and the contracting officer. That marks the bid's status as "bid"
(if it isn't already) and adds one status_note fact for the bots, with the
date and contracting officer but never the price. The price is returned only
by owner endpoints (api.py) and never goes into a bot brief, fact or event.
Award watch (part 2) and the debrief reminder (part 5) start from these rows.
"""
from __future__ import annotations

from datetime import date
from typing import Optional

from sqlalchemy import delete, insert, select, update

from .db import engine, opportunities, submitted_bids, utcnow


class SubmitError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _clean(v: Optional[str], n: int) -> Optional[str]:
    v = " ".join((v or "").split())
    return v[:n] or None


def _row(r) -> dict:
    d = dict(r._mapping)
    for k in ("created_at", "updated_at"):
        d[k] = d[k].isoformat() if d.get(k) else None
    return d


def mark(notice_id: str, who: str, submitted_on: date, total_price: Optional[float] = None,
         proposal_file: Optional[str] = None, contracting_officer: Optional[str] = None,
         profile_id: Optional[str] = None) -> dict:
    """Record (or correct) a submitted bid. Julio only; callers check that."""
    from . import bidrecord
    from .deadlines import today_et
    if submitted_on > today_et():
        raise SubmitError(422, "the submitted date can't be in the future")
    if total_price is not None and total_price < 0:
        raise SubmitError(422, "the total price can't be negative")
    pf, co = _clean(proposal_file, 255), _clean(contracting_officer, 255)
    with engine.begin() as c:
        if not c.execute(select(opportunities.c.notice_id).where(opportunities.c.notice_id == notice_id)).first():
            raise SubmitError(404, "notice not found")
        prev = c.execute(select(submitted_bids).where(submitted_bids.c.notice_id == notice_id)).first()
        now = utcnow()
        values = dict(submitted_on=submitted_on.isoformat(), total_price=total_price, proposal_file=pf,
                      contracting_officer=co, updated_at=now)
        # One status_note fact for the bots: no price, ever.
        summary = f"Julio submitted the bid on {submitted_on.isoformat()}" + (
            f" to {co}" if co else "") + "."
        if prev is None or summary != _fact_summary(c, prev.fact_id):
            old = prev.fact_id if prev is not None and prev.fact_id and _fact_open(c, prev.fact_id) else None
            fact = bidrecord.add_fact(notice_id, who, "status_note", summary, conn=c, supersedes=old)
            values["fact_id"] = fact["id"]
        if prev is None:
            c.execute(insert(submitted_bids).values(notice_id=notice_id, profile_id=profile_id,
                                                    created_by=who, created_at=now, **values))
        else:
            c.execute(update(submitted_bids).where(submitted_bids.c.notice_id == notice_id).values(**values))
        current = bidrecord.julio_status(c, notice_id)
        if not current or current.get("status") != "bid":
            bidrecord.set_status(notice_id, "bid", who, note="Marked submitted", conn=c, profile_id=profile_id)
        return _row(c.execute(select(submitted_bids).where(submitted_bids.c.notice_id == notice_id)).one())


def _fact_open(conn, fact_id: int) -> bool:
    from .db import bid_facts
    r = conn.execute(select(bid_facts.c.superseded_by_id).where(bid_facts.c.id == fact_id)).first()
    return r is not None and r.superseded_by_id is None


def _fact_summary(conn, fact_id: Optional[int]) -> Optional[str]:
    if not fact_id:
        return None
    from .db import bid_facts
    return conn.execute(select(bid_facts.c.summary).where(bid_facts.c.id == fact_id)).scalar()


def get(notice_id: str) -> Optional[dict]:
    with engine.connect() as c:
        r = c.execute(select(submitted_bids).where(submitted_bids.c.notice_id == notice_id)).first()
    return _row(r) if r else None


def list_all() -> list[dict]:
    """Every submitted bid, newest first, with the notice's title and solicitation number."""
    o = opportunities
    with engine.connect() as c:
        rows = c.execute(select(submitted_bids, o.c.title, o.c.solicitation_number, o.c.response_deadline)
                         .join(o, o.c.notice_id == submitted_bids.c.notice_id)
                         .order_by(submitted_bids.c.submitted_on.desc())).all()
    from .db import award_watch
    with engine.connect() as c:
        watch = {w.notice_id: w for w in c.execute(select(award_watch.c.notice_id, award_watch.c.state,
                                                         award_watch.c.winner, award_watch.c.suggestion))}
    out = []
    for r in rows:
        d = _row(r)
        d["response_deadline"] = r.response_deadline.isoformat() if r.response_deadline else None
        w = watch.get(r.notice_id)
        d["award_watch"] = ({"state": w.state, "winner": w.winner, "suggestion": w.suggestion} if w else None)
        out.append(d)
    return out


def unmark(notice_id: str, who: str = "julio") -> bool:
    """Take a submitted mark back (entered by mistake). The status stays as it is,
    and the bots' "submitted" fact is replaced by a correction, so nothing still
    tells them the bid went in."""
    from . import bidrecord
    with engine.begin() as c:
        prev = c.execute(select(submitted_bids).where(submitted_bids.c.notice_id == notice_id)).first()
        if prev is None:
            return False
        if prev.fact_id and _fact_open(c, prev.fact_id):
            bidrecord.add_fact(notice_id, who, "status_note",
                               "Correction: the earlier note that Julio submitted this bid was entered by mistake.",
                               conn=c, supersedes=prev.fact_id)
        c.execute(delete(submitted_bids).where(submitted_bids.c.notice_id == notice_id))
        return True
