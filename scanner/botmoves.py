"""What the bots changed, and Julio's one-tap undo.

Two rules live here so every reader of "the latest label" agrees:

- An undone row (Julio pressed Undo) never counts again. It stays as history.
- A bot's rejection (no_bid, not_interested, lost, not_useful) is held for
  SCANNER_BOT_HOLD_HOURS (default 24). While held it does not count as Julio's
  answer, so the notice stays where it was and shows under "Bot decided" on
  the Brief. After the hold it counts, unless he undid it. Julio's own labels
  and a bot's other labels (bid, interested, research, won, cancelled) count at
  once. "cancelled" (the agency cancelled the solicitation) is a fact, not
  Pardo's choice: it is never held and never recorded as a rejection.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import and_, not_, or_, select, true, update

from .config import settings
from .db import as_utc, engine, feedback, opportunities, utcnow
from .effective_deadline import API_COLUMNS, row_fields

REJECTION_LABELS = ("not_interested", "no_bid", "lost", "not_useful")


class UndoError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _owners(conn=None) -> list[str]:
    from .credentials import owner_names
    return sorted(owner_names(conn))


def hold_cutoff(now: Optional[datetime] = None) -> Optional[datetime]:
    if settings.bot_hold_hours <= 0:
        return None
    return (now or datetime.now(timezone.utc)) - timedelta(hours=settings.bot_hold_hours)


def live():
    """Rows Julio has not undone."""
    return feedback.c.undone_at.is_(None)


def held(now: Optional[datetime] = None):
    """A bot's rejection still inside its hold."""
    cutoff = hold_cutoff(now)
    if cutoff is None:
        return not_(true())
    return and_(feedback.c.author.notin_(_owners()), feedback.c.label.in_(REJECTION_LABELS),
                feedback.c.created_at > cutoff)


def counts(now: Optional[datetime] = None):
    """Feedback that counts right now: not undone and not held."""
    return and_(live(), not_(held(now)))


def is_held(row, now: Optional[datetime] = None) -> bool:
    cutoff = hold_cutoff(now)
    return (cutoff is not None and row.undone_at is None and row.label in REJECTION_LABELS
            and row.author not in set(_owners()) and as_utc(row.created_at) > cutoff)


def recent(hours: float = 24, profile_id: Optional[str] = None, limit: int = 100,
           now: Optional[datetime] = None) -> dict:
    """Bot status changes in the last `hours`, newest first, plus every held one."""
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)
    cutoff = hold_cutoff(now)
    window = feedback.c.created_at >= since
    if cutoff is not None:      # a held one shows even if it is older than the window
        window = or_(window, and_(feedback.c.created_at > cutoff, feedback.c.label.in_(REJECTION_LABELS)))
    q = (select(feedback.c.id, feedback.c.notice_id, feedback.c.label, feedback.c.note, feedback.c.author,
                feedback.c.created_at, feedback.c.undone_at, feedback.c.undone_by, opportunities.c.title,
                opportunities.c.solicitation_number, *API_COLUMNS)
         .join(opportunities, opportunities.c.notice_id == feedback.c.notice_id)
         .where(feedback.c.author.notin_(_owners()), window))
    if profile_id:
        q = q.where(feedback.c.profile_id == profile_id)
    with engine.connect() as conn:
        rows = conn.execute(q.order_by(feedback.c.id.desc()).limit(limit)).all()
        replaced = _replaced(conn, rows, now)
    items = []
    for r in rows:
        # A newer status on the same notice (Julio's Keep, his own label, or another
        # bot's) replaces this one: it no longer waits and Undo would change nothing.
        rep = r.id in replaced
        h = is_held(r, now) and not rep
        at = as_utc(r.created_at)
        items.append({
            "kind": "status", "id": r.id, "notice_id": r.notice_id, "title": r.title,
            "solicitation_number": r.solicitation_number,
            "response_deadline": as_utc(r.response_deadline).isoformat() if r.response_deadline else None,
            **row_fields(r),
            "status": r.label, "by": r.author, "note": (r.note or "")[:300],
            "at": at.isoformat() if at else None, "held": h,
            "counts_at": (at + timedelta(hours=settings.bot_hold_hours)).isoformat() if h and at else None,
            "undone_at": as_utc(r.undone_at).isoformat() if r.undone_at else None, "undone_by": r.undone_by,
            "replaced": rep,
        })
    from .submitted import bot_marks
    items += bot_marks(since, profile_id)
    items.sort(key=lambda i: i["at"] or "", reverse=True)
    items = items[:limit]
    for i in items:
        i["by_name"] = settings.display_name(i["by"])     # what Julio calls the bot
    return {"hours": hours, "hold_hours": settings.bot_hold_hours, "items": items,
            "counts": {"changes": len(items), "held": sum(i["held"] for i in items),
                       "undone": sum(1 for i in items if i["undone_at"])}}


def _replaced(conn, rows, now: Optional[datetime] = None) -> set:
    """Ids of these feedback rows that a later row that counts (not undone and not
    a bot rejection still on hold) on the same notice and profile has replaced.
    A held rejection doesn't replace the status that still counts."""
    out = set()
    for r in rows:
        if r.undone_at is not None:
            continue
        newer = conn.execute(select(feedback.c.id).where(
            feedback.c.notice_id == r.notice_id, feedback.c.id > r.id, counts(now),
            feedback.c.profile_id == _profile_of(conn, r.id)).limit(1)).first()
        if newer:
            out.add(r.id)
    return out


def _profile_of(conn, feedback_id: int):
    return conn.execute(select(feedback.c.profile_id).where(feedback.c.id == feedback_id)).scalar()


def undo(feedback_id: int, by: str) -> dict:
    """Julio takes back one bot status. The bid goes back to what it was before."""
    from .bidrecord import julio_status
    from .subscriptions import emit
    with engine.begin() as conn:
        r = conn.execute(select(feedback.c.id, feedback.c.notice_id, feedback.c.label, feedback.c.author,
                                feedback.c.undone_at).where(feedback.c.id == feedback_id)).first()
        if not r:
            raise UndoError(404, "no such status change")
        if r.author in set(_owners(conn)):
            raise UndoError(400, "that one is yours; set a new status instead")
        if r.undone_at is None and _replaced(conn, [r]):
            raise UndoError(409, "a newer status replaced this one; change the status on the notice instead")
        if r.undone_at is None:
            conn.execute(update(feedback).where(feedback.c.id == feedback_id)
                         .values(undone_at=utcnow(), undone_by=by))
            from .decisions import undone
            undone(conn, feedback_id, by)
            now_status = julio_status(conn, r.notice_id)
            emit(conn, "status.changed", r.notice_id, by, payload={
                "status": now_status["status"] if now_status else None, "undone_feedback_id": r.id,
                "note": f"Julio undid {r.author}'s {r.label}", "on_behalf_of": None})
        else:
            now_status = julio_status(conn, r.notice_id)
    return {"ok": True, "id": r.id, "notice_id": r.notice_id, "status_now": now_status}
