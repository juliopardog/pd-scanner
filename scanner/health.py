"""In-app health checks: problems a scan can have while it still "succeeds".

The outside heartbeat (scanner.heartbeat) catches "the laptop is off" and "scans
crash". These checks catch the quieter failures, from data the scanner already
records in `runs`, `notification_failures` and `opportunities`:

  cycle_failing      the last 3 scans all failed
  alerts_failing     3+ alerts on one channel failed to send in 24 hours
  sam_stale          SAM.gov hasn't published a new daily file for 36+ hours
  step:<name>        attachments / Jev / summaries / SAM API errored 3 scans in a row
  no_new_notices     no new notice stored for 3 days (likely a SAM format change)
  disk               the data disk is 85%+ full
  backup_stale       no successful backup for 36+ hours (once backups have run)
  backup_offsite     the latest backup was saved on the laptop but not copied to S3
  restore_test       the last monthly restore test failed

`sync()` runs after every scan. When a check starts failing it opens a
`health_events` row and emails you once; when it passes again the row is
resolved and you get one "resolved" email. Emails that couldn't be sent are
retried at the next scan. Nothing is sent on scans where nothing changed.
"""
from __future__ import annotations

import shutil
import smtplib
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy import func, insert, select, update

from .config import load_profiles, settings
from .db import as_utc, engine, health_events, notification_failures, opportunities, runs

STEPS = {"documents": "Reading attachments", "jev": "Jev second opinion",
         "summaries": "Plain-English summaries", "ingest_api": "Same-day SAM.gov API check"}
STREAK = 3
SAM_STALE_HOURS = 36
NO_NEW_DAYS = 3
DISK_PCT = 85
BACKUP_STALE_HOURS = 36
ALERT_FAILS = 3

TITLES = {
    "cycle_failing": "Scans are failing",
    "alerts_failing": "Alerts are failing to send",
    "sam_stale": "SAM.gov file is stale",
    "no_new_notices": "No new notices",
    "disk": "Disk almost full",
    "backup_stale": "Backups are not running",
    "backup_offsite": "Backups are not reaching S3",
    "restore_test": "Backup restore test failed",
}


def title(check: str) -> str:
    if check.startswith("step:"):
        return f"{STEPS.get(check[5:], check[5:])} keeps failing"
    return TITLES.get(check, check)


def _local(dt: datetime) -> str:
    d = dt.astimezone(ZoneInfo(settings.tz))
    hour = d.hour % 12 or 12   # portable: %-d / %-I don't exist on Windows
    return f"{d:%a %b} {d.day}, {hour}:{d:%M} {'AM' if d.hour < 12 else 'PM'}"


def _hours(delta: timedelta) -> str:
    h = delta.total_seconds() / 3600
    return f"{h:.0f} hours" if h < 72 else f"{h / 24:.0f} days"


def _is_error(v) -> bool:
    return isinstance(v, str) and v.startswith("error")


def evaluate(now: datetime | None = None) -> dict[str, str]:
    """Every check that is failing right now -> a plain-English explanation."""
    now = now or datetime.now(timezone.utc)
    out: dict[str, str] = {}
    with engine.connect() as conn:
        cycles = conn.execute(select(runs.c.status, runs.c.stats, runs.c.started_at)
                              .where(runs.c.job == "cycle")
                              .order_by(runs.c.started_at.desc(), runs.c.id.desc()).limit(STREAK)).all()
        if len(cycles) == STREAK and all(c.status == "failed" for c in cycles):
            err = (cycles[0].stats or {}).get("error", "unknown error")
            out["cycle_failing"] = f"The last {STREAK} scans failed. Latest error: {err}"

        if len(cycles) == STREAK:
            for step, label in STEPS.items():
                vals = [(c.stats or {}).get(step) for c in cycles]
                if all(_is_error(v) for v in vals):
                    out[f"step:{step}"] = (f"{label} failed in the last {STREAK} scans. "
                                           f"Latest: {vals[0][len('error: '):][:300]}")

        day_ago = now - timedelta(hours=24)
        for channel, n, latest in conn.execute(
                select(notification_failures.c.channel, func.count(), func.max(notification_failures.c.id))
                .where(notification_failures.c.failed_at >= day_ago)
                .group_by(notification_failures.c.channel)).all():
            if n >= ALERT_FAILS:
                detail = conn.execute(select(notification_failures.c.detail)
                                      .where(notification_failures.c.id == latest)).scalar() or ""
                out.setdefault("alerts_failing", "")
                out["alerts_failing"] += (f"{channel.capitalize()} alerts failed {n} times in the last 24 hours "
                                          f"(latest: {detail[:200]}). They are retried every scan. ")
        if "alerts_failing" in out:
            out["alerts_failing"] = out["alerts_failing"].strip()

        last_bulk_ok = conn.execute(select(func.max(runs.c.started_at))
                                    .where(runs.c.job == "ingest_bulk", runs.c.status == "ok")).scalar()
        last_bulk_ok = as_utc(last_bulk_ok)
        if last_bulk_ok and now - last_bulk_ok > timedelta(hours=SAM_STALE_HOURS):
            out["sam_stale"] = (f"SAM.gov hasn't published a new daily file since {_local(last_bulk_ok)} "
                                f"({_hours(now - last_bulk_ok)}). That's usually on their side; notices posted "
                                "since then may be missing.")

        newest = as_utc(conn.execute(select(func.max(opportunities.c.first_seen_at))).scalar())
        if newest and now - newest > timedelta(days=NO_NEW_DAYS):
            out["no_new_notices"] = (f"No new notice has been stored since {_local(newest)}. SAM.gov always "
                                     "posts new set-asides, so the file format may have changed.")

        backups = conn.execute(select(runs.c.status, runs.c.started_at, runs.c.stats)
                               .where(runs.c.job == "backup")
                               .order_by(runs.c.started_at.desc(), runs.c.id.desc()).limit(1)).first()
        if backups is not None:
            last_ok = as_utc(conn.execute(select(func.max(runs.c.started_at))
                                          .where(runs.c.job == "backup", runs.c.status == "ok")).scalar())
            if last_ok is None or now - last_ok > timedelta(hours=BACKUP_STALE_HOURS):
                since = f"since {_local(last_ok)} ({_hours(now - last_ok)})" if last_ok else "yet"
                msg = f"No successful backup {since}."
                if backups.status != "ok":
                    msg += f" Last attempt: {(backups.stats or {}).get('error', 'failed')}"
                out["backup_stale"] = msg

            if backups.status == "ok" and (backups.stats or {}).get("offsite") == "failed":
                out["backup_offsite"] = ("The latest backup is on the laptop but the copy to S3 failed: "
                                         f"{(backups.stats or {}).get('offsite_error', 'unknown error')}. "
                                         "If the laptop's disk died now, recent data would be lost.")

        drill = conn.execute(select(runs.c.status, runs.c.started_at, runs.c.stats)
                             .where(runs.c.job == "restore_test")
                             .order_by(runs.c.started_at.desc(), runs.c.id.desc()).limit(1)).first()
        if drill is not None and drill.status != "ok":
            out["restore_test"] = (f"The monthly test restore on {_local(as_utc(drill.started_at))} failed: "
                                   f"{(drill.stats or {}).get('error', 'unknown error')}. The backups may not be "
                                   "usable; see 'Disaster recovery' in the README.")

    try:
        du = shutil.disk_usage(settings.data_dir)
        pct = 100 * du.used / du.total
        if pct >= DISK_PCT:
            out["disk"] = f"The data disk is {pct:.0f}% full ({du.free / 1e9:.1f} GB free)."
    except OSError:
        pass
    return out


def recipients() -> list[str]:
    """Health emails go to the same people as opportunity alerts."""
    to: list[str] = []
    try:
        profiles = load_profiles()
    except SystemExit:
        return to
    for p in profiles.values():
        email = (p.get("notify") or {}).get("email") or {}
        if email.get("enabled"):
            for addr in email.get("to") or []:
                if addr not in to:
                    to.append(addr)
    return to


def _send(subject: str, body: str) -> bool:
    to = recipients()
    if not (settings.smtp_host and to):
        return False
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings.smtp_from or settings.smtp_user
    msg["To"] = ", ".join(to)
    msg.set_content(body)
    try:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as s:
            s.starttls()
            if settings.smtp_user:
                s.login(settings.smtp_user, settings.smtp_password)
            s.send_message(msg)
        return True
    except (smtplib.SMTPException, OSError) as e:
        print(f"health: email failed: {e}", flush=True)
        return False


def _app_link() -> str:
    return settings.public_base_url.rstrip("/") + "/app/"


def sync(now: datetime | None = None, send: bool = True) -> dict:
    """Open/resolve events to match the current checks, and email changes once."""
    now = now or datetime.now(timezone.utc)
    failing = evaluate(now)
    opened, resolved = [], []
    with engine.begin() as conn:
        open_rows = {r.check: r for r in conn.execute(
            select(health_events).where(health_events.c.resolved_at.is_(None)))}
        for check, detail in failing.items():
            if check in open_rows:
                if open_rows[check].detail != detail:
                    conn.execute(update(health_events).where(health_events.c.id == open_rows[check].id)
                                 .values(detail=detail))
            else:
                conn.execute(insert(health_events).values(check=check, detail=detail, opened_at=now))
                opened.append(check)
        for check, r in open_rows.items():
            if check not in failing:
                conn.execute(update(health_events).where(health_events.c.id == r.id).values(resolved_at=now))
                resolved.append(check)

    emailed = 0
    if send:
        with engine.begin() as conn:
            # problems not announced yet (new, or the email failed last time)
            for r in conn.execute(select(health_events).where(health_events.c.resolved_at.is_(None),
                                                              health_events.c.notified_open_at.is_(None))).all():
                body = (f"{r.detail}\n\nNoticed {_local(as_utc(r.opened_at))}. You'll get one more email "
                        f"when it's fixed.\n\n{_app_link()}")
                if _send(f"[scanner] Problem: {title(r.check)}", body):
                    conn.execute(update(health_events).where(health_events.c.id == r.id)
                                 .values(notified_open_at=now))
                    emailed += 1
            for r in conn.execute(select(health_events).where(health_events.c.resolved_at.is_not(None),
                                                              health_events.c.notified_resolved_at.is_(None))).all():
                if r.notified_open_at is None:
                    # never announced (e.g. fixed before email worked): nothing to resolve
                    conn.execute(update(health_events).where(health_events.c.id == r.id)
                                 .values(notified_resolved_at=now))
                    continue
                lasted = _hours(as_utc(r.resolved_at) - as_utc(r.opened_at))
                body = (f"Fixed: {title(r.check)}.\n\nIt started {_local(as_utc(r.opened_at))} and lasted "
                        f"about {lasted}.\n\nWhat it was: {r.detail}\n\n{_app_link()}")
                if _send(f"[scanner] Resolved: {title(r.check)}", body):
                    conn.execute(update(health_events).where(health_events.c.id == r.id)
                                 .values(notified_resolved_at=now))
                    emailed += 1
    return {"failing": sorted(failing), "opened": opened, "resolved": resolved, "emailed": emailed}


def open_problems() -> list[dict]:
    with engine.connect() as conn:
        rows = conn.execute(select(health_events).where(health_events.c.resolved_at.is_(None))
                            .order_by(health_events.c.opened_at)).all()
    return [{"check": r.check, "title": title(r.check), "detail": r.detail,
             "opened_at": as_utc(r.opened_at).isoformat()} for r in rows]


def last_run(job: str, status: str | None = None) -> dict | None:
    q = select(runs).where(runs.c.job == job)
    if status:
        q = q.where(runs.c.status == status)
    with engine.connect() as conn:
        r = conn.execute(q.order_by(runs.c.started_at.desc(), runs.c.id.desc()).limit(1)).first()
    if r is None:
        return None
    return {"status": r.status, "started_at": as_utc(r.started_at).isoformat(),
            "finished_at": as_utc(r.finished_at).isoformat() if r.finished_at else None,
            "stats": r.stats or {}}


def digest_line(now: Optional[datetime] = None) -> str:
    """One line for the top of the daily digest."""
    problems = open_problems()
    backup = last_run("backup", "ok")
    if backup:
        age = (now or datetime.now(timezone.utc)) - datetime.fromisoformat(backup["started_at"])
        b = f" Last backup {_hours(age)} ago." if age >= timedelta(hours=1) else " Last backup under an hour ago."
    else:
        b = ""
    if not problems:
        return f"System: healthy.{b}"
    names = "; ".join(p["title"] for p in problems)
    return f"System: {len(problems)} problem{'s' if len(problems) != 1 else ''}: {names}. Details in the app.{b}"
