"""Which leads get a full bot review (BidSculper's fit assessment). Dec 22.

Two rules, both read-only:

1. **Marked leads are always reviewed, at any score.** A lead whose live label
   (Julio's, or a status-setting bot's) is bid, research or interested gets the
   webhook alert and the backlog whatever its score or bucket. The score is a
   poor guide to what Pardo actually pursues: on Dec 22, 18 of 33 marked leads
   scored under 55.
2. **A current fit note is not redone because of a rescore** (see
   `current_fit_notes`). A note is current until the notice is amended
   (`research.note_freshness`, the same test the brief uses for `fit_stale`).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable, Optional

from sqlalchemy import func, select

from .config import settings
from .db import annotations, feedback

MARKED_LABELS = ("bid", "research", "interested")
# bidsculper, plus its old name: grok-analyst notes already in the database still count.
ANALYSTS_DEFAULT = ("bidsculper", "grok-analyst")


def analysts() -> tuple:
    return tuple(settings.analyst_bots) or ANALYSTS_DEFAULT


def marked(conn, profile_id: str, now: Optional[datetime] = None) -> dict[str, str]:
    """{notice_id: label} for leads whose label that counts now is bid, research or
    interested. Undone labels and a bot's rejection still on hold don't count."""
    from .botmoves import counts
    now = now or datetime.now(timezone.utc)
    latest = (select(feedback.c.notice_id, func.max(feedback.c.id).label("fid"))
              .where(feedback.c.profile_id == profile_id, counts(now))
              .group_by(feedback.c.notice_id).subquery())
    rows = conn.execute(select(feedback.c.notice_id, feedback.c.label)
                        .join(latest, latest.c.fid == feedback.c.id)).all()
    return {nid: label for nid, label in rows if label in MARKED_LABELS}
