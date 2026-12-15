"""Bid tracking part 1: Mark submitted.

Julio records a bid he sent: the day it went, his total price, the proposal
file name and the contracting officer. His four bots (SCANNER_BOT_SUBMIT_MARKERS)
may record it for him too and read submitted bids back, price included. A bot's
mark shows in his Brief's "Bots changed" card, where Undo takes it back (or, when
the bot changed a record Julio had already made, puts his record back as it was),
and every mark is in the audit log (audit.py). Marking sets the bid's status to
"bid" (if it isn't already) and adds one status_note fact for the bots, with the
date and contracting officer. The price stays out of facts, events and briefs,
which go further than the submitted-bid endpoints.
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
         profile_id: Optional[str] = None, by_bot: bool = False) -> dict:
    """Record (or correct) a submitted bid. Callers check who may (Julio, or a bot
    in SCANNER_BOT_STATUS_SETTERS with by_bot=True). A bot's mark keeps any price,
    file or contracting officer it didn't send, so it never wipes what Julio entered."""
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
        before = None
        if by_bot and prev is not None:
            from .botmoves import _owners
            if prev.marked_by and prev.marked_by not in _owners():
                before = prev.before_bot          # a bot changed it already: keep Julio's version from before that
            else:
                before = {"submitted_on": prev.submitted_on, "total_price": prev.total_price,
                          "proposal_file": prev.proposal_file, "contracting_officer": prev.contracting_officer,
                          "marked_by": prev.marked_by, "fact_id": prev.fact_id,
                          "summary": _fact_summary(c, prev.fact_id)}
            total_price = prev.total_price if total_price is None else total_price
            pf = prev.proposal_file if pf is None else pf
            co = prev.contracting_officer if co is None else co
        now = utcnow()
        values = dict(submitted_on=submitted_on.isoformat(), total_price=total_price, proposal_file=pf,
                      contracting_officer=co, marked_by=who, before_bot=before, updated_at=now)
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
        proposed = False
        if not current or current.get("status") != "bid":
            if by_bot and not bidrecord.can_set_status(who):
                # A bot outside SCANNER_BOT_STATUS_SETTERS records the submission, but the
                # status change stays a proposal for Julio (AGENTS.md rule 3).
                bidrecord.propose_status(notice_id, who, "bid", f"{who} marked this bid submitted, "
                                         f"sent {submitted_on.isoformat()}.", conn=c)
                proposed = True
            else:
                bidrecord.set_status(notice_id, "bid", who, note="Marked submitted", conn=c, profile_id=profile_id,
                                     on_behalf_of=bidrecord.JULIO if by_bot else None)
        out = _row(c.execute(select(submitted_bids).where(submitted_bids.c.notice_id == notice_id)).one())
        if proposed:
            out["status_proposed"] = True
        return out


def _fact_open(conn, fact_id: int) -> bool:
    from .db import bid_facts
    r = conn.execute(select(bid_facts.c.superseded_by_id).where(bid_facts.c.id == fact_id)).first()
    return r is not None and r.superseded_by_id is None


def _fact_summary(conn, fact_id: Optional[int]) -> Optional[str]:
    if not fact_id:
        return None
    from .db import bid_facts
    return conn.execute(select(bid_facts.c.summary).where(bid_facts.c.id == fact_id)).scalar()


def can_mark(bot: str) -> bool:
    """True for the bots that may mark a bid submitted and read it back (SCANNER_BOT_SUBMIT_MARKERS)."""
    from .config import settings
    return (bot or "").strip().lower() in settings.bot_submit_markers


OUTSIDE_TEXT = ("title", "solicitation_number", "award_watch.winner", "award_watch.suggestion")


def for_bot(row: dict) -> dict:
    """What a bot reads: the whole record, price included, minus the undo copy of Julio's
    earlier entry (the audit log keeps that). Agency-written fields are labelled."""
    from .untrusted import label
    out = {k: v for k, v in row.items() if k != "before_bot"}
    out["price_saved"] = row.get("total_price") is not None
    present = [f for f in OUTSIDE_TEXT if (f.split(".")[0] in out)]
    return label(out, present) if present else out


def bot_marks(since, profile_id: Optional[str] = None) -> list[dict]:
    """Submitted marks a bot made (and Julio hasn't remarked or taken back) since `since`,
    for the Brief's "Bots changed" card. No price."""
    from .botmoves import _owners
    from .db import as_utc
    o = opportunities
    q = (select(submitted_bids.c.notice_id, submitted_bids.c.submitted_on, submitted_bids.c.contracting_officer,
                submitted_bids.c.marked_by, submitted_bids.c.before_bot, submitted_bids.c.updated_at, o.c.title, o.c.solicitation_number,
                o.c.response_deadline)
         .join(o, o.c.notice_id == submitted_bids.c.notice_id)
         .where(submitted_bids.c.marked_by.isnot(None), submitted_bids.c.marked_by.notin_(_owners()),
                submitted_bids.c.updated_at >= since))
    if profile_id:
        q = q.where(submitted_bids.c.profile_id == profile_id)
    with engine.connect() as c:
        rows = c.execute(q).all()
    out = []
    for r in rows:
        at = as_utc(r.updated_at)
        out.append({
            "kind": "submitted", "id": None, "notice_id": r.notice_id, "title": r.title,
            "solicitation_number": r.solicitation_number,
            "response_deadline": as_utc(r.response_deadline).isoformat() if r.response_deadline else None,
            "status": "submitted", "by": r.marked_by,
            "restores": r.before_bot is not None,
            "note": ("Updated your submitted record" if r.before_bot is not None else "Marked submitted")
                    + f", sent {r.submitted_on}" + (
                f" to {r.contracting_officer}" if r.contracting_officer else "") + ".",
            "at": at.isoformat() if at else None, "held": False, "counts_at": None,
            "undone_at": None, "undone_by": None, "replaced": False,
        })
    return out


def undo_bot_mark(notice_id: str, who: str = "julio") -> Optional[str]:
    """Take back a bot's latest mark. If the bot made the record, it goes (as with
    unmark). If the bot changed a record Julio had made, his record comes back as it
    was, and the bots' fact goes back to his wording. Returns "removed", "restored",
    or None when there is no bot mark to undo."""
    from . import bidrecord
    from .botmoves import _owners
    with engine.begin() as c:
        prev = c.execute(select(submitted_bids).where(submitted_bids.c.notice_id == notice_id)).first()
        if prev is None or not prev.marked_by or prev.marked_by in _owners():
            return None
        b = prev.before_bot
    if not b:
        return "removed" if unmark(notice_id, who) else None
    with engine.begin() as c:
        fact_id = b.get("fact_id")
        if prev.fact_id and prev.fact_id != fact_id and _fact_open(c, prev.fact_id) and b.get("summary"):
            fact_id = bidrecord.add_fact(notice_id, who, "status_note", b["summary"], conn=c,
                                         supersedes=prev.fact_id)["id"]
        c.execute(update(submitted_bids).where(submitted_bids.c.notice_id == notice_id).values(
            submitted_on=b.get("submitted_on"), total_price=b.get("total_price"),
            proposal_file=b.get("proposal_file"), contracting_officer=b.get("contracting_officer"),
            marked_by=b.get("marked_by"), fact_id=fact_id, before_bot=None, updated_at=utcnow()))
    return "restored"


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
