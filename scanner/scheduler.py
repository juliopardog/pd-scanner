"""Long-running worker: python -m scanner.scheduler

- every SCANNER_INTERVAL_HOURS (default 3): ingest (bulk CSV if changed,
  plus API delta within its daily allowance) -> score -> instant alerts/webhooks
- once a day at SCANNER_DIGEST_HOUR (local time of SCANNER_TZ, default 7am
  America/New_York): a fresh scan followed by the email digest. Whether today's
  digest went out is recorded in the database, so restarts never send it twice.
- every DEADLINE_TICK (15 min) between scans: deadline-ladder alerts only (Gap 7;
  database + email/webhook, no SAM calls), so the 4-hour alert is not late by a
  whole scan interval.
- weekdays: the Georgia GPR check (gpr_tick) and the public NC / FL / PA / VA
  listings at SCANNER_SLED_HOUR (sled_tick; scanner/sled/schedule.py). Both read
  their own run tables, so a restart never runs either twice in a day.

Each cycle is logged in `runs` (job "cycle"); see scanner/cycle.py.

On AWS you'd replace this loop with EventBridge Scheduler triggering the same
`python -m scanner run` command (ECS task or Lambda container) — see README.
"""
from __future__ import annotations

import time
import traceback
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from . import deadlines, health, ingest
from .config import load_profiles
from .config import settings
from .cycle import run_cycle
from .db import engine, init_db, runs, utcnow

INTERVAL = settings.interval_hours * 3600
DIGEST_HOUR = settings.digest_hour
TZ = ZoneInfo(settings.tz)
TICK = 300  # seconds between checks of "is anything due?"
DEADLINE_TICK = 900  # seconds between deadline-alert checks between scans


def digest_sent_today(now: datetime) -> bool:
    """True once today's digest went out, or after 3 failed tries (no retry storm)."""
    local_midnight = now.astimezone(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    with engine.connect() as conn:
        rows = conn.execute(
            select(runs.c.status, func.count()).select_from(runs)
            .where(runs.c.job == "digest", runs.c.started_at >= local_midnight.astimezone(timezone.utc))
            .group_by(runs.c.status)
        ).all()
    counts = dict(rows)
    return counts.get("ok", 0) > 0 or counts.get("failed", 0) >= 3


def cycle(digest: bool) -> None:
    started = utcnow()
    now = datetime.now(TZ)
    print(f"[{now:%Y-%m-%d %H:%M %Z}] {'scan + digest' if digest else 'scan'}", flush=True)
    result = run_cycle(digest=digest, use_api=True, trigger="worker",
                       echo=lambda name, value: print(f"  {name}:", value, flush=True))["notify"]
    if digest:
        digests = [r["digest"] for r in result.values() if isinstance(r, dict) and "digest" in r]
        ok = all(isinstance(d, dict) and d.get("ok") for d in digests)
        ingest._log_run("digest", started, "ok" if ok else "failed", {"result": str(result)[:2000]})


def check_health() -> None:
    """After every scan, ok or not: open/resolve problems and email changes once."""
    try:
        print("  health:", health.sync(), flush=True)
    except Exception:
        traceback.print_exc()


# ---- GPR source (scanner/gpr_run.py): weekdays ~7:40 AM ET ----
def gpr_tick() -> None:
    """Run the Georgia Procurement Registry check when it is due (once a weekday).

    After a check that actually reached the registry, copy IT / AV / flooring
    events onto the main board. That step reads the rows just saved. It does
    not call the portal again, and a failure there does not undo the check.
    """
    try:
        from . import gpr_run
        if not gpr_run.due():
            return
        print(f"[{datetime.now(TZ):%Y-%m-%d %H:%M %Z}] GPR check", flush=True)
        res = gpr_run.run(trigger="worker", echo=lambda m: print("  " + m, flush=True))
        print("  gpr:", {k: res.get(k) for k in ("open_events", "new", "dropped", "open_fit", "report")},
              flush=True)
    except Exception:
        traceback.print_exc()
        return
    if res.get("skipped"):
        return
    try:
        from . import gpr_scraper
        board = gpr_scraper.sync(trigger="worker", fetch=False)
        print("  gpr board:", {k: board.get(k) for k in (
            "status", "in_scope", "created", "updated", "scored", "tagged")}, flush=True)
    except Exception:
        traceback.print_exc()
# ---- end GPR ----


# ---- Public NC / FL / PA / VA listings (scanner/sled): weekdays at SCANNER_SLED_HOUR ----
def sled_tick() -> None:
    """Scan the public state listings when due (once a weekday; see scanner/sled/schedule.py).

    Additive only: new listings are added to the board and empty fields filled in.
    Each state has its own failure boundary inside the runner; anything else is
    printed and the worker carries on.
    """
    try:
        from .sled import schedule
        if not schedule.due():
            return
        from .sled import runner
        print(f"[{datetime.now(TZ):%Y-%m-%d %H:%M %Z}] public state listings check", flush=True)
        res = runner.sync(trigger=schedule.TRIGGER)
        print("  sled:", {k: res.get(k) for k in ("status", "fetched", "matched", "inserted", "updated")},
              {s["state"]: s["status"] for s in res.get("states", [])}, flush=True)
    except Exception:
        traceback.print_exc()
# ---- end public state listings ----


def deadline_tick() -> None:
    """Deadline alerts between scans (the sync itself runs in each scan)."""
    try:
        st = deadlines.run_alerts(load_profiles())
        if st.get("due"):
            print("  deadline alerts:", st, flush=True)
    except Exception:
        traceback.print_exc()


def main() -> None:
    init_db()
    last_scan = 0.0
    last_deadlines = time.monotonic()
    while True:
        try:
            now = datetime.now(TZ)
            digest_due = now.hour >= DIGEST_HOUR and not digest_sent_today(now)
            if digest_due or time.monotonic() - last_scan >= INTERVAL or last_scan == 0.0:
                try:
                    cycle(digest=digest_due)
                finally:
                    last_scan = time.monotonic()
                    check_health()
                    last_deadlines = time.monotonic()
            elif time.monotonic() - last_deadlines >= DEADLINE_TICK:
                deadline_tick()
                last_deadlines = time.monotonic()
            gpr_tick()
            sled_tick()
        except Exception:
            traceback.print_exc()
        time.sleep(TICK)


if __name__ == "__main__":
    main()
