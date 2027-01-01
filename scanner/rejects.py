"""Open leads rejected by the Dec 22 rules, so a false reject is easy to spot.

Three kinds, all new on Dec 22 and all pattern or AI based:

* ``clearance``          the description says the work needs a clearance
                         (rejected_by ``out_of_capability`` with the clearance reason);
* ``restricted_vehicle`` only holders of a contract vehicle Pardo does not hold can bid;
* ``finalist``           the AI summary found a hard blocker (scoring._apply_finalist).

Read only: nothing here changes a lead, a score or a label. Only open notices
(no deadline, or a deadline not yet passed) are listed.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import or_, select

from .db import as_utc, engine, opportunities, scores
from .erate.backfill import visible_clause
from .effective_deadline import API_COLUMNS, DUE, row_fields
from .untrusted import label

KINDS = ("clearance", "restricted_vehicle", "finalist")
_CLEARANCE_REASON = "REJECTED (out_of_capability): the description says the work needs a clearance"


def kind_of(rejected_by: Optional[str], reasons) -> Optional[str]:
    """Which Dec 22 rule rejected the lead, or None for any other reject."""
    if rejected_by in ("restricted_vehicle", "finalist"):
        return rejected_by
    if rejected_by == "out_of_capability" and any(
            isinstance(r, str) and r.startswith(_CLEARANCE_REASON) for r in (reasons or [])):
        return "clearance"
    return None


def _reason(reasons, rejected_by: str) -> str:
    head = f"REJECTED ({rejected_by}): "
    for r in reasons or []:
        if isinstance(r, str) and r.startswith(head):
            return r[len(head):]
    return ""


def recent(profile_id: str, limit: int = 20, now: Optional[datetime] = None) -> dict:
    """{counts: {kind: n}, total, items: [...]} for open leads, soonest deadline first."""
    now = now or datetime.now(timezone.utc)
    with engine.connect() as conn:
        rows = conn.execute(
            select(scores.c.notice_id, scores.c.rejected_by, scores.c.reasons, scores.c.scored_at,
                   opportunities.c.title, *API_COLUMNS, opportunities.c.department)
            .join(opportunities, opportunities.c.notice_id == scores.c.notice_id)
            .where(scores.c.profile_id == profile_id,
                   scores.c.rejected_by.in_(["out_of_capability", "restricted_vehicle", "finalist"]),
                   or_(DUE.is_(None), DUE >= now), visible_clause())
        ).all()
    counts = {k: 0 for k in KINDS}
    items = []
    seen: set[str] = set()
    for r in rows:
        k = kind_of(r.rejected_by, r.reasons)
        if k is None or r.notice_id in seen:
            continue
        seen.add(r.notice_id)
        counts[k] += 1
        due = as_utc(r.response_deadline)
        items.append({"notice_id": r.notice_id, "title": r.title, "agency": r.department, "kind": k,
                      "reason": _reason(r.reasons, r.rejected_by)[:400],
                      "response_deadline": due.isoformat() if due else None, **row_fields(r)})
    far = "9999"
    items.sort(key=lambda i: (i["response_deadline"] or far, i["notice_id"]))
    return label({"profile": profile_id, "counts": counts, "total": sum(counts.values()), "items": items[:limit]},
                 ("items[].title", "items[].agency", "items[].reason"))
