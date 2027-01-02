"""Recheck before acting (review doc section 6, idea 2).

A bot's status and a bot's proposal now record the notice version they were
made on. When SAM posts an amendment (the notice's version goes up):

- a bot rejection still on its 24-hour hold no longer clears the hold. It is
  marked stale (kept as history, like an Undo, with ``undone_by = "amendment"``)
  and never counts;
- a bot proposal still waiting for Julio is marked ``stale`` and can't be
  accepted;
- the bot gets one ``decision.stale`` event so it can read the brief again and
  decide afresh.

A bot may also send the ``notice_version`` it read (the brief shows it under
``notice.version``). If the notice has changed since, the status is refused with
409 and the bot is asked to look again. Julio's own statuses are never touched,
and a bot status that already counts stays as it is.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select, update

from .db import decisions, engine, feedback, opportunities, status_proposals, utcnow

STALE_BY = "amendment"
STALE_NOTE = ("The notice changed after you decided. Read the brief again and set or "
              "propose the status again if it still holds.")


class StaleError(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.status = 409
        self.message = message


def current_version(conn, notice_id: str, lock: bool = False) -> Optional[int]:
    """The notice's version. With lock, the opportunity row stays locked (Postgres
    SELECT ... FOR UPDATE) until the caller's transaction ends, so an intake can't
    bump the version between this read and the status that records it."""
    q = select(opportunities.c.version).where(opportunities.c.notice_id == notice_id)
    if lock:
        q = q.with_for_update()
    return conn.execute(q).scalar()


def check_sent_version(conn, notice_id: str, sent: Optional[int]) -> Optional[int]:
    """Lock the notice and read its version. If a bot said which version it read
    and the notice has moved on, refuse. Returns the version to record."""
    now = current_version(conn, notice_id, lock=True)
    if sent is not None and now is not None and int(sent) != int(now):
        raise StaleError(f"The notice changed (you read version {sent}, it is now version {now}). "
                         f"Read the brief again before setting its status.")
    return now


def _emit(conn, notice_id: str, payload: dict) -> None:
    from .subscriptions import emit
    emit(conn, "decision.stale", notice_id, "scanner", payload={**payload, "note": STALE_NOTE})


def sweep(conn, now: Optional[datetime] = None) -> dict:
    """Mark stale every held bot rejection and pending bot proposal made on an
    older version of its notice. Idempotent; runs after every intake/merge."""
    from .botmoves import REJECTION_LABELS, _owners, _replaced, hold_cutoff
    now = now or datetime.now(timezone.utc)
    out = {"statuses": 0, "proposals": 0}
    cutoff = hold_cutoff(now)
    if cutoff is not None:
        rows = conn.execute(
            select(feedback.c.id, feedback.c.notice_id, feedback.c.author, feedback.c.label,
                   feedback.c.undone_at, feedback.c.notice_version,
                   opportunities.c.version.label("now_version"))
            .join(opportunities, opportunities.c.notice_id == feedback.c.notice_id)
            .where(feedback.c.undone_at.is_(None), feedback.c.notice_version.isnot(None),
                   feedback.c.notice_version != opportunities.c.version,
                   feedback.c.author.notin_(_owners(conn)), feedback.c.label.in_(REJECTION_LABELS),
                   feedback.c.created_at > cutoff)).all()
        replaced = _replaced(conn, rows, now)
        for r in rows:
            if r.id in replaced:
                continue          # a newer status already took its place; the log keeps that reason
            conn.execute(update(feedback).where(feedback.c.id == r.id)
                         .values(undone_at=utcnow(), undone_by=STALE_BY))
            conn.execute(update(decisions).where(decisions.c.feedback_id == r.id,
                                                 decisions.c.kind == "bot_status",
                                                 decisions.c.state == "held")
                         .values(state="stale", settled_by=f"{STALE_BY}:v{r.now_version}",
                                 settled_at=utcnow()))
            _emit(conn, r.notice_id, {"bot": r.author, "feedback_id": r.id, "status": r.label,
                                      "was_version": r.notice_version, "now_version": r.now_version})
            out["statuses"] += 1
    rows = conn.execute(
        select(status_proposals.c.id, status_proposals.c.notice_id, status_proposals.c.author,
               status_proposals.c.status, status_proposals.c.notice_version,
               opportunities.c.version.label("now_version"))
        .join(opportunities, opportunities.c.notice_id == status_proposals.c.notice_id)
        .where(status_proposals.c.state == "pending", status_proposals.c.notice_version.isnot(None),
               status_proposals.c.notice_version != opportunities.c.version)).all()
    for r in rows:
        conn.execute(update(status_proposals).where(status_proposals.c.id == r.id).values(
            state="stale", decided_at=utcnow(), decided_by=STALE_BY))
        conn.execute(update(decisions).where(decisions.c.proposal_id == r.id,
                                             decisions.c.kind == "proposal", decisions.c.state == "pending")
                     .values(state="stale", settled_by=f"{STALE_BY}:v{r.now_version}", settled_at=utcnow()))
        from . import proposal_approvals          # its Approvals item leaves the list too
        proposal_approvals.close(conn, r.id, "stale", STALE_BY)
        _emit(conn, r.notice_id, {"bot": r.author, "proposal_id": r.id, "status": r.status,
                                  "was_version": r.notice_version, "now_version": r.now_version})
        out["proposals"] += 1
    return out


def run(now: Optional[datetime] = None) -> dict:
    with engine.begin() as conn:
        return sweep(conn, now)


def proposal_is_stale(conn, proposal) -> bool:
    """True when a pending proposal was made on an older version of its notice."""
    if proposal.notice_version is None:
        return False
    now = current_version(conn, proposal.notice_id)
    return now is not None and int(now) != int(proposal.notice_version)


__all__ = ["StaleError", "check_sent_version", "current_version", "proposal_is_stale", "run", "sweep"]
