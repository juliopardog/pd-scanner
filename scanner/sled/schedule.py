"""When the worker scans the public NC / FL / PA / VA listings, and its /system status.

The worker runs all four states once each weekday at SCANNER_SLED_HOUR (SCANNER_TZ).
Whether today's run happened is read from `sled_sync_runs`, so a worker restart
never runs it twice on the same day. One worker run writes one row per state, all
with the same `started_at`; that group is one "batch". A batch where any state
succeeded counts as today's run. After MAX_FAILED_RUNS_PER_DAY batches where every
state failed, the worker stops trying until the next weekday.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select

from ..config import settings
from ..db import as_utc, engine, opportunities, sled_sync_runs, utcnow
from . import PORTALS

TRIGGER = "worker"
MAX_FAILED_RUNS_PER_DAY = 3
STALE_AFTER = timedelta(days=4)      # covers a long weekend
OK = ("ok", "partial")


def _tz() -> ZoneInfo:
    return ZoneInfo(settings.tz)


def _batches_since(conn, since: datetime) -> dict:
    """{started_at: [statuses]} for worker runs started at or after `since`."""
    out: dict = {}
    for started, status in conn.execute(select(sled_sync_runs.c.started_at, sled_sync_runs.c.status).where(
            sled_sync_runs.c.trigger == TRIGGER, sled_sync_runs.c.started_at >= since)):
        out.setdefault(as_utc(started), []).append(status)
    return out


def _local_midnight(now: datetime) -> datetime:
    local = now.astimezone(_tz())
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def due(now: Optional[datetime] = None) -> bool:
    """Should the worker scan the public state listings now? (weekday, after the hour, not done today)"""
    if not settings.sled_enabled:
        return False
    now = now or utcnow()
    local = now.astimezone(_tz())
    if local.weekday() >= 5 or local.hour < settings.sled_hour:
        return False
    with engine.connect() as conn:
        batches = _batches_since(conn, _local_midnight(now))
    if any(s in OK for statuses in batches.values() for s in statuses):
        return False
    return len(batches) < MAX_FAILED_RUNS_PER_DAY


def next_run_at(now: Optional[datetime] = None, ran_today: bool = False) -> datetime:
    now = now or utcnow()
    hour = settings.sled_hour
    local = now.astimezone(_tz())
    cand = local.replace(hour=hour, minute=0, second=0, microsecond=0)
    if ran_today:
        cand += timedelta(days=1)
    elif local > cand:
        cand = local          # due now: runs at the worker's next check
    while cand.weekday() >= 5:
        cand = (cand + timedelta(days=1)).replace(hour=hour, minute=0, second=0, microsecond=0)
    return cand.astimezone(timezone.utc)


def _run_dict(row) -> dict:
    return {
        "started_at": as_utc(row.started_at).isoformat(),
        "finished_at": as_utc(row.finished_at).isoformat() if row.finished_at else None,
        "status": row.status, "trigger": row.trigger,
        "fetched": row.fetched, "matched": row.matched, "new": row.inserted,
        "updated": row.updated, "skipped": row.skipped, "unchanged": row.unchanged,
        "error": row.error,
    }


def system_status(now: Optional[datetime] = None) -> dict:
    """For /system: last run per state, next run, counts, and a problem line if any."""
    now = now or utcnow()
    states = {}
    with engine.connect() as conn:
        for state in ("NC", "FL", "PA", "VA"):
            row = conn.execute(select(sled_sync_runs).where(sled_sync_runs.c.state == state)
                               .order_by(sled_sync_runs.c.started_at.desc(), sled_sync_runs.c.id.desc())
                               .limit(1)).first()
            states[state] = _run_dict(row) if row is not None else None
        last_ok = conn.execute(select(sled_sync_runs.c.started_at).where(sled_sync_runs.c.status.in_(OK))
                               .order_by(sled_sync_runs.c.started_at.desc()).limit(1)).scalar()
        ran_today = any(s in OK for statuses in _batches_since(conn, _local_midnight(now)).values()
                        for s in statuses)
        open_n = conn.execute(select(func.count()).select_from(opportunities).where(
            opportunities.c.source.in_(tuple(PORTALS)),
            or_(opportunities.c.response_deadline.is_(None), opportunities.c.response_deadline >= now))
        ).scalar() or 0
    runs = [r for r in states.values() if r]
    latest = max((r["started_at"] for r in runs), default=None)
    batch = [r for r in runs if r["started_at"] == latest]
    failed = [s for s, r in states.items() if r and r["status"] == "failed"]
    last_ok_at = as_utc(last_ok) if last_ok is not None else None
    problem = None
    if settings.sled_enabled and runs:
        if len(failed) == len(runs):
            problem = ("The last public state listing check failed for every state "
                       f"({runs[0]['error'] or 'unknown error'}). It retries at the next check.")
        elif failed:
            detail = "; ".join(f"{s}: {states[s]['error'] or 'unknown error'}" for s in failed)
            problem = f"The last public state listing check failed for {', '.join(failed)} ({detail})."
        elif last_ok_at is not None and now - last_ok_at > STALE_AFTER:
            problem = f"No successful public state listing check since {last_ok_at:%Y-%m-%d}."
    return {
        "enabled": settings.sled_enabled,
        "schedule": {"hour": settings.sled_hour, "weekdays_only": True, "timezone": settings.tz},
        "states": states,
        "last_run": None if not batch else {
            "started_at": latest,
            "status": ("ok" if all(r["status"] == "ok" for r in batch)
                       else "failed" if all(r["status"] == "failed" for r in batch) else "partial"),
            "states": len(batch),
            **{k: sum(r[k] or 0 for r in batch) for k in ("fetched", "matched", "new", "updated", "skipped")},
            "errors": sum(1 for r in batch if r["status"] != "ok"),
        },
        "last_ok_at": last_ok_at.isoformat() if last_ok_at else None,
        "next_run_at": next_run_at(now, ran_today).isoformat() if settings.sled_enabled else None,
        "open_count": open_n,
        "failing_states": failed,
        "problem": problem,
    }
