"""newtab.backlog: tell the bot when open leads still have no fit note from the
analyst bot (bidsculper; notes from its old name grok-analyst still count).

Read-only toward leads. The only write is webhook_cursors: the time of the last
successful send, deleted when the backlog drops back under the line. A failed
send leaves that row alone so the next cycle retries.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import and_, delete, func, insert, or_, select, update

from .config import load_profiles, settings
from .db import (
    annotations, as_utc, engine, feedback, opportunities, scores, webhook_cursors,
)
from .effective_deadline import DUE
from .erate.backfill import QUIET, visible_clause
from .notify import send_webhook, webhook_wants

EVENT = "newtab.backlog"
# Authors whose fit_assessment counts (SCANNER_ANALYST_BOTS, default
# "bidsculper,grok-analyst": grok-analyst is bidsculper's old name, and its
# notes already in the database keep counting).
ANALYSTS_DEFAULT = ("bidsculper", "grok-analyst")
DEBOUNCE = timedelta(hours=2)
DUE_WITHIN = timedelta(days=10)
# A pass or a win is not an open lead. The first four match api.MANUAL_REJECTIONS.
CLOSED_LABELS = ("not_interested", "no_bid", "lost", "not_useful", "won", "cancelled")
OPEN_BUCKETS = ("interested", "maybe")
# Marked leads (review_gate.MARKED_LABELS): always in the backlog without a fit note, at any score.
OPEN_LABELS = ("interested", "bid", "research")


def analysts() -> tuple:
    return tuple(settings.analyst_bots) or ANALYSTS_DEFAULT


def _active(value) -> bool:
    return (value or "Yes").lower() in ("yes", "true")


def unscoped(profile_id: str, now: Optional[datetime] = None, profile: Optional[dict] = None) -> list[dict]:
    """Open leads with no analyst-bot fit_assessment, soonest deadline first.

    Included: interested/maybe with no label, and anything labeled interested,
    research or bid, at any score (SAM, GPR, and manual). Excluded: Julio's rejections, wins, inactive
    notices, deadlines that have already passed, and quiet first-wave E-Rate leads
    (erate/backfill.py) until someone labels them: they must not start a bot run.
    """
    now = now or datetime.now(timezone.utc)
    from .botmoves import counts
    # Only labels that count now: a bot's rejection still on hold leaves the lead open.
    latest = (select(feedback.c.notice_id, func.max(feedback.c.id).label("fid"))
              .where(feedback.c.profile_id == profile_id, counts(now))
              .group_by(feedback.c.notice_id).subquery())
    fb = feedback.alias("fb_latest")
    with engine.connect() as conn:
        rows = conn.execute(
            select(opportunities.c.notice_id, DUE,
                   opportunities.c.active, opportunities.c.backfill_promoted_reason,
                   scores.c.bucket, fb.c.label)
            .join(scores, and_(scores.c.notice_id == opportunities.c.notice_id,
                               scores.c.profile_id == profile_id))
            .outerjoin(latest, latest.c.notice_id == opportunities.c.notice_id)
            .outerjoin(fb, fb.c.id == latest.c.fid)
            .where(or_(DUE.is_(None),
                       DUE >= now), visible_clause())
        ).all()
    # Dec 22: only a CURRENT analyst fit note takes a lead off the backlog. A note
    # written before the notice's latest amendment is stale, so the lead comes back.
    from .review_gate import current_fit_notes
    with engine.connect() as conn:
        reviewed = current_fit_notes(conn, profile_id, [r.notice_id for r in rows])
        screened_out: dict = {}
        if profile is not None:      # the active Gemini pre-screen (marked leads bypass it)
            from .prescreen import held_back
            from .review_gate import marked
            screened_out = held_back(conn, profile, [r.notice_id for r in rows], marked(conn, profile_id, now))
    out = []
    for r in rows:
        if r.notice_id in reviewed or r.notice_id in screened_out:
            continue
        if not _active(r.active):
            continue
        deadline = as_utc(r.response_deadline) if r.response_deadline is not None else None
        if deadline is not None and deadline < now:
            continue
        label = r.label
        if label in CLOSED_LABELS:
            continue
        if label not in OPEN_LABELS and not (label is None and r.bucket in OPEN_BUCKETS):
            continue
        if label is None and r.backfill_promoted_reason == QUIET:
            continue
        out.append({"notice_id": r.notice_id, "deadline": deadline})
    out.sort(key=lambda r: (r["deadline"] is None, r["deadline"] or now, r["notice_id"]))
    return out


def _condition(rows: list[dict], now: datetime) -> bool:
    if len(rows) > 3:
        return True
    horizon = now + DUE_WITHIN
    return any(r["deadline"] is not None and r["deadline"] <= horizon for r in rows)


def _cursor(conn, profile_id: str):
    return conn.execute(select(webhook_cursors.c.last_sent_at).where(
        webhook_cursors.c.profile_id == profile_id,
        webhook_cursors.c.event == EVENT)).scalar()


def _clear(profile_id: str) -> None:
    with engine.begin() as conn:
        conn.execute(delete(webhook_cursors).where(
            webhook_cursors.c.profile_id == profile_id,
            webhook_cursors.c.event == EVENT))


def _remember(profile_id: str, when: datetime) -> None:
    with engine.begin() as conn:
        if _cursor(conn, profile_id) is None:
            conn.execute(insert(webhook_cursors).values(
                profile_id=profile_id, event=EVENT, last_sent_at=when))
        else:
            conn.execute(update(webhook_cursors).where(
                webhook_cursors.c.profile_id == profile_id,
                webhook_cursors.c.event == EVENT).values(last_sent_at=when))


def consider(profiles: Optional[dict] = None, now: Optional[datetime] = None,
             dry_run: bool = False) -> dict:
    """Send newtab.backlog when the unscoped set is large or something is due soon.

    Does not write opportunities, scores, feedback, or annotations. A failed
    send is reported and does not start the two-hour debounce.
    """
    profiles = profiles or load_profiles()
    now = now or datetime.now(timezone.utc)
    stats: dict[str, dict] = {}
    for pid, profile in profiles.items():
        try:
            stats[pid] = _one(pid, profile, now, dry_run)
        except Exception as e:  # never break the scan that called us
            stats[pid] = {"fired": False, "error": f"{type(e).__name__}: {e}"[:300]}
    return stats


def _one(pid: str, profile: dict, now: datetime, dry_run: bool) -> dict:
    rows = unscoped(pid, now, profile)
    count = len(rows)
    soonest = next((r["deadline"] for r in rows if r["deadline"] is not None), None)
    base = {"unscoped_count": count,
            "soonest_due": soonest.isoformat() if soonest else None,
            "notice_ids": [r["notice_id"] for r in rows]}
    if not _condition(rows, now):
        if not dry_run:
            _clear(pid)
        return {**base, "fired": False, "cleared": not dry_run}
    with engine.connect() as conn:
        last = _cursor(conn, pid)
    if last is not None and now - as_utc(last) < DEBOUNCE:
        return {**base, "fired": False, "debounced": True}
    cfg = profile.get("notify") or {}
    if dry_run or not webhook_wants(cfg, EVENT):
        return {**base, "fired": False, "skipped": "webhook"}
    body = {"event": EVENT, "profile_id": pid, "unscoped_count": count,
            "soonest_due": base["soonest_due"], "notice_ids": base["notice_ids"]}
    try:
        ok, detail = send_webhook(body)
    except Exception as e:
        return {**base, "fired": False, "failed": f"{type(e).__name__}: {e}"[:300]}
    if not ok:
        return {**base, "fired": False, "failed": detail}
    _remember(pid, now)
    return {**base, "fired": True, "detail": detail}
