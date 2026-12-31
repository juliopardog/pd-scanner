"""Auto-close past-deadline bids that were never marked submitted.

"Close" here means the Readiness hygiene archive (scanner/readiness.py), nothing
stronger. It takes the bid out of the Readiness queue. The lead's status stays
the same (statuses are Julio's and the bots' calls), the lead stays in
Opportunities, and Restore on the Readiness page brings it straight back. Every
archive and restore made here writes an opportunity_hygiene_audit row with the
actor `scanner:auto-close` and a reason that names the deadline and the status.
No bot webhook is sent.

A bid is closed when all of these hold:

* its latest counting status, normalized (readiness.normalize_status), is active:
  bid, research or interested, or one of their aliases (preparing, review, ...).
  Won, closed statuses (no_bid, lost, ...) and leads with no status are never touched;
* its effective due date (readiness._effective_due, so Julio's hand-entered due date
  wins over SAM's) exists and is more than the grace period in the past
  (default 24 hours, readiness.STALE_AFTER_HOURS; `--grace-hours` or
  SCANNER_AUTO_CLOSE_GRACE_HOURS);
* it is not in submitted_bids and not already archived from Readiness;
* Julio (or anyone other than this job) did not restore it after that due date
  passed. A restore after the deadline means "keep it in the queue", so the job
  leaves it alone. If the due date later moves past that restore and lapses
  again, the earlier restore no longer covers it and the bid can be closed again.

Coming back: when a bid this job archived has an effective due date in the future
again (an amendment extended it, or Julio typed a later date) and its status is
still active, it is restored with an audit row. A bid a person archived is never
restored automatically.

Every function takes `now=` so tests never depend on today's date.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import select

from . import readiness as rd
from .db import engine, opportunities, opportunity_readiness, submitted_bids

ACTOR = "scanner:auto-close"
ACTOR_KIND = "local"


def grace_hours(value: Optional[float] = None) -> float:
    """The grace period: the argument, else SCANNER_AUTO_CLOSE_GRACE_HOURS, else 24 hours."""
    if value is not None:
        return max(0.0, float(value))
    raw = (os.getenv("SCANNER_AUTO_CLOSE_GRACE_HOURS") or "").strip()
    try:
        return max(0.0, float(raw)) if raw else float(rd.STALE_AFTER_HOURS)
    except ValueError:
        return float(rd.STALE_AFTER_HOURS)


def enabled() -> bool:
    """SCANNER_AUTO_CLOSE=0 turns the per-scan run off (the CLI still works)."""
    return (os.getenv("SCANNER_AUTO_CLOSE", "1") or "1").strip().lower() not in ("0", "false", "no", "off")


def _close_reason(status: str, due, source: str, hours_past: float) -> str:
    where = "your due date" if source == "manual" else "the response deadline"
    return (f"Closed automatically: {where} ({rd.format_et(due)}) passed {rd._span(hours_past)} ago, "
            f"the status is still {rd.STATUS_TEXT.get(rd.normalize_status(status) or '', status)}, and the "
            "bid is not marked submitted. Restore it from Readiness to keep it in the queue.")


def _restore_reason(due, source: str) -> str:
    where = "your due date" if source == "manual" else "the response deadline"
    return (f"Restored automatically: {where} is now {rd.format_et(due)}, in the future again "
            "(the notice was probably amended).")


def plan(profile_id: Optional[str] = None, now: Optional[datetime] = None,
         grace: Optional[float] = None) -> dict:
    """What a run would do, without writing anything: {"close": [...], "restore": [...]}."""
    now, pid = rd._now(now), rd._profile(profile_id)
    hours = grace_hours(grace)
    cutoff = now - timedelta(hours=hours)
    active_words = set(rd._match_words(rd.ACTIVE_STATUSES))
    close: list[dict] = []
    reopen: list[dict] = []
    with engine.connect() as conn:
        labels = rd._latest_labels(conn, pid, now)
        active = {nid: r for nid, r in labels.items()
                  if (r.label or "").strip().lower().replace("-", "_").replace(" ", "_") in active_words}
        if not active:
            return {"profile": pid, "grace_hours": hours, "close": [], "restore": []}
        ids = list(active)
        opps = {r.notice_id: r for r in conn.execute(
            select(opportunities.c.notice_id, opportunities.c.title, opportunities.c.response_deadline,
                   opportunities.c.posted_at,   # both raw: readiness corrects a wrong year
                   opportunities.c.source).where(opportunities.c.notice_id.in_(ids)))}
        dues = rd._effective_due(conn, opps)
        states = rd._rows_by_id(conn, opportunity_readiness, ids)
        subm = set(conn.execute(select(submitted_bids.c.notice_id)
                                .where(submitted_bids.c.notice_id.in_(ids))).scalars())
    for nid in sorted(opps):
        due, source = dues.get(nid, (None, "none"))
        if due is None:
            continue
        state = states.get(nid)
        archived = bool(state is not None and state.hygiene_archived)
        entry = {"notice_id": nid, "title": opps[nid].title, "status": active[nid].label,
                 "deadline": rd._iso(due), "deadline_et": rd.format_et(due), "deadline_source": source}
        if archived:
            if state.archived_by == ACTOR and due > now:
                reopen.append({**entry, "reason": _restore_reason(due, source)})
            continue
        if nid in subm or due >= cutoff:
            continue
        restored_at = rd.as_utc(state.restored_at) if state is not None else None
        if (restored_at is not None and state.restored_by != ACTOR and restored_at >= due):
            continue        # a person put it back after the deadline: leave it in the queue
        hours_past = (now - due).total_seconds() / 3600
        close.append({**entry, "hours_past_deadline": round(hours_past, 1),
                      "reason": _close_reason(active[nid].label, due, source, hours_past)})
    return {"profile": pid, "grace_hours": hours, "close": close, "restore": reopen}


def run(profile_id: Optional[str] = None, now: Optional[datetime] = None, grace: Optional[float] = None,
        dry_run: bool = False) -> dict:
    """Close what plan() finds and restore what it finds. Idempotent: a second run does nothing.
    Dry run writes nothing."""
    now = rd._now(now)
    p = plan(profile_id, now=now, grace=grace)
    out = {"profile": p["profile"], "grace_hours": p["grace_hours"], "dry_run": dry_run,
           "closed": 0, "restored": 0, "close": p["close"], "restore": p["restore"]}
    if dry_run:
        return out
    for item in p["close"]:
        r = rd.archive(item["notice_id"], ACTOR, ACTOR_KIND, reason=item["reason"], profile_id=p["profile"],
                       now=now)
        out["closed"] += int(bool(r.get("changed")))
    for item in p["restore"]:
        r = rd.restore(item["notice_id"], ACTOR, ACTOR_KIND, reason=item["reason"], profile_id=p["profile"],
                       now=now)
        out["restored"] += int(bool(r.get("changed")))
    return out


def summary(stats: dict) -> dict:
    """The per-scan line: counts and notice ids, not titles (titles are agency text)."""
    return {"closed": stats["closed"], "restored": stats["restored"], "grace_hours": stats["grace_hours"],
            "closed_ids": [i["notice_id"] for i in stats["close"]][:50],
            "restored_ids": [i["notice_id"] for i in stats["restore"]][:50]}
