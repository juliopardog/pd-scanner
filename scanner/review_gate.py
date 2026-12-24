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


def current_fit_notes(conn, profile_id: str, notice_ids: Iterable[str]) -> dict[str, str]:
    """{notice_id: author} for leads whose latest analyst fit note is current:
    written on the notice's current version and after its latest amendment. A
    rescore changes neither, so it never makes a reviewed lead look new."""
    from .research import current_versions, note_freshness, notes_amended_at
    ids = list(set(notice_ids))
    if not ids:
        return {}
    latest: dict[str, tuple] = {}
    for nid, author, created_at, version in conn.execute(
            select(annotations.c.notice_id, annotations.c.author, annotations.c.created_at,
                   annotations.c.notice_version)
            .where(annotations.c.notice_id.in_(ids), annotations.c.profile_id == profile_id,
                   annotations.c.kind == "fit_assessment", annotations.c.author.in_(analysts()))
            .order_by(annotations.c.id)).all():
        latest[nid] = (author, created_at, version)
    if not latest:
        return {}
    versions = current_versions(conn, latest)
    amended = notes_amended_at(conn, latest)
    out = {}
    for nid, (author, created_at, version) in latest.items():
        if not note_freshness(version, created_at, versions.get(nid), amended.get(nid))["stale"]:
            out[nid] = author
    return out
