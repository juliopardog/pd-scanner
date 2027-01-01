"""Long-running worker: python -m scanner.scheduler

- every SCANNER_INTERVAL_HOURS (default 3): ingest (bulk CSV if changed,
  plus API delta within its daily allowance) -> score -> instant alerts/webhooks
- once a day at SCANNER_DIGEST_HOUR (local time of SCANNER_TZ, default 7am
  America/New_York): a fresh scan followed by the email digest. Whether today's
  digest went out is recorded in the database, so restarts never send it twice.
- every DEADLINE_TICK (15 min) between scans: deadline-ladder alerts only (Gap 7;
  database + email/webhook, no SAM calls), so the 4-hour alert is not late by a
  whole scan interval.
- with each deadline check: the portal login guard (scanner/portal_guard.py).
- weekdays: the Georgia GPR check (gpr_tick) and the public NC / FL / PA / VA
  listings at SCANNER_SLED_HOUR (sled_tick; scanner/sled/schedule.py). Both read
  their own run tables, so a restart never runs either twice in a day.
- once a day after ERATE_HOUR (8am local): open E-Rate Category 2 hardware
  Form 470s from USAC Open Data (job "erate"; 3 failed tries end the day).
- every TICK (5 min): held (debounced) status.decided bot webhooks whose quiet
  window has passed (scanner/subscriptions.py flush_held), in case the API
  restarted while holding them.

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
ERATE_HOUR = 8  # local hour after which the daily E-Rate Form 470 check runs


def _runs_today(job: str, now: datetime) -> dict:
    """{status: count} of today's runs of one job (since local midnight in TZ)."""
    local_midnight = now.astimezone(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    with engine.connect() as conn:
        rows = conn.execute(
            select(runs.c.status, func.count()).select_from(runs)
            .where(runs.c.job == job, runs.c.started_at >= local_midnight.astimezone(timezone.utc))
            .group_by(runs.c.status)
        ).all()
    return dict(rows)


def digest_sent_today(now: datetime) -> bool:
    """True once today's digest went out, or after 3 failed tries (no retry storm)."""
    counts = _runs_today("digest", now)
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


# ---- E-Rate Form 470s (scanner/erate/): once a day after ERATE_HOUR ----
def erate_due(now: datetime) -> bool:
    """Due after ERATE_HOUR until one run reached USAC today; 3 failed tries end the day."""
    if now.astimezone(TZ).hour < ERATE_HOUR:
        return False
    counts = _runs_today("erate", now)
    return not (counts.get("ok", 0) or counts.get("partial", 0)) and counts.get("failed", 0) < 3


def erate_tick(now: datetime | None = None) -> None:
    """Add open E-Rate Category 2 hardware Form 470s. A failure never stops the worker."""
    try:
        now = now or datetime.now(TZ)
        if not erate_due(now):
            return
        print(f"[{now.astimezone(TZ):%Y-%m-%d %H:%M %Z}] E-Rate Form 470 check", flush=True)
        from .erate.runner import sync as erate_sync
        res = erate_sync(trigger="worker")
        print("  erate:", {k: res.get(k) for k in (
            "status", "matched", "inserted", "updated", "unchanged", "backfill", "backfill_promoted", "error")}, flush=True)
    except Exception:
        traceback.print_exc()


def deadline_tick() -> None:
    """Deadline alerts between scans (the sync itself runs in each scan)."""
    try:
        st = deadlines.run_alerts(load_profiles())
        if st.get("due"):
            print("  deadline alerts:", st, flush=True)
    except Exception:
        traceback.print_exc()


def portal_guard_tick() -> None:
    """Portal login guard between scans (each scan runs it too). Bots subscribed to
    Needs the team questions are told at once, not at the next scan."""
    try:
        from . import portal_guard, subscriptions
        st = portal_guard.run()
        if st.get("raised") or st.get("reopened") or st.get("resolved") or st.get("errors"):
            print("  portal login guard:", st, flush=True)
            subscriptions.deliver_pending()
    except Exception:
        traceback.print_exc()


def webhook_tick() -> None:
    """Send held (debounced) status.decided webhooks whose quiet window has passed. The API's
    own timer normally does this within seconds; this covers an API restart. Failed deliveries
    keep their normal retry pace (each scan)."""
    try:
        from . import subscriptions
        st = subscriptions.flush_held()
        if st.get("sent") or st.get("failed"):
            print("  held bot webhooks:", st, flush=True)
    except Exception:
        traceback.print_exc()


SEND_TICK = 30  # seconds between looks for approved emails whose Undo hold has ended


def send_loop() -> None:
    """One-approval sending (scanner/send_worker.py), on its own thread so a long scan
    never holds up an approved email or its Undo window. Does nothing while
    SCANNER_SEND_MODE=off."""
    from .send_worker import tick
    while True:
        try:
            for r in tick():
                print("  send:", {k: r.get(k) for k in ("id", "state", "why")}, flush=True)
        except Exception:
            traceback.print_exc()
        send_digest_tick()
        time.sleep(SEND_TICK)


def send_digest_tick() -> None:
    """Once a day at SCANNER_SEND_DIGEST_TIME (Eastern): email Julio every small reply
    bots sent without his OK (scanner/send_digest.py). On the send thread, so a long
    scan doesn't make it late."""
    try:
        from .send_digest import tick
        res = tick()
        if res:
            print("  small-reply digest:", {k: res.get(k) for k in ("day", "state", "count", "why")}, flush=True)
    except Exception:
        traceback.print_exc()


def send_shadow_tick() -> None:
    """Dry run only: once a day before the 4 AM drop, log what every ready draft would do."""
    try:
        from .send_worker import shadow_tick
        res = shadow_tick()
        if res:
            print("  send dry run (ready drafts):", res, flush=True)
    except Exception:
        traceback.print_exc()


def drafts_tick() -> None:
    """Ready contract drafts into the business mailbox's drafts folder, once a day
    after SCANNER_DRAFTS_HOUR (scanner/mailbox_drafts.py). Never sends."""
    try:
        from .mailbox_drafts import tick
        res = tick()
        if res:
            print("  mailbox drafts:", {k: res.get(k) for k in ("due", "put", "failed", "error")}, flush=True)
    except Exception:
        traceback.print_exc()


def main() -> None:
    init_db()
    import threading
    threading.Thread(target=send_loop, name="send", daemon=True).start()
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
                portal_guard_tick()
                last_deadlines = time.monotonic()
            gpr_tick()
            sled_tick()
            webhook_tick()
            erate_tick()
            send_shadow_tick()
            drafts_tick()
        except Exception:
            traceback.print_exc()
        time.sleep(TICK)


if __name__ == "__main__":
    main()
