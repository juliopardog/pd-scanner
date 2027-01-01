"""One scan cycle: ingest (bulk CSV + API delta) -> score -> read attachments of
promising notices -> rescore those -> Jev second opinion (shadow) -> notify ->
award history of matches (USAspending).

Every cycle is logged as one `runs` row (job "cycle") with the same stats the
worker prints, so the dashboard can answer "did every scheduled scan run?".
Used by the worker (scanner.scheduler) and by `python -m scanner run`.
"""
from __future__ import annotations

import json
import traceback
from typing import Callable

from sqlalchemy import insert

from . import awards, deadlines, documents, gate, heartbeat, ingest, jev, notify, scoring, summaries, value, watcher, linecard
from .config import load_profiles
from .db import engine, runs, utcnow


def _plain(obj):
    """Stats as JSON-safe values (datetimes etc. become strings)."""
    return json.loads(json.dumps(obj, default=str))


def run_cycle(digest: bool = False, use_api: bool = True, dry_run: bool = False,
              trigger: str = "worker", echo: Callable[[str, object], None] | None = None,
              read_documents: bool = True, retry_key: bool = False) -> dict:
    """Run one cycle and log it. Re-raises after logging if a step fails."""
    started = utcnow()
    out: dict = {}

    def step(name: str, value) -> None:
        out[name] = value
        if echo:
            echo(name, value)

    status, error = "ok", None
    try:
        step("ingest_bulk", ingest.ingest_bulk())
        if use_api:
            try:
                step("ingest_api", ingest.ingest_api(retry_key=retry_key))
            except Exception as e:  # API limits must never block the bulk path
                step("ingest_api", f"error: {e}")
        profiles = load_profiles()
        step("score", scoring.score_all(profiles))
        try:   # E-Rate catch-up leads good enough to show now; before the readers and notify
            from .erate import backfill
            step("erate_backfill", {"promoted": len(backfill.promote(dry_run=dry_run))})
        except Exception as e:  # never block alerts
            step("erate_backfill", f"error: {type(e).__name__}: {e}"[:500])
        if read_documents:
            try:
                docs = documents.run(profiles)
                step("documents", docs)
                if docs.get("files_read"):
                    step("rescore", scoring.score_all(profiles))
            except Exception as e:  # attachments are a bonus; never block alerts
                step("documents", f"error: {type(e).__name__}: {e}"[:500])
            try:
                js = jev.run(profiles)
                step("jev", js)
                if isinstance(js, dict) and js.get("rescore"):
                    step("rescore_jev", scoring.score_all(profiles))
            except Exception as e:  # second opinion; never block alerts
                step("jev", f"error: {type(e).__name__}: {e}"[:500])
            try:   # before notify, so alerts and bots can include the plain summary
                step("summaries", summaries.run(profiles))
            except Exception as e:
                step("summaries", f"error: {type(e).__name__}: {e}"[:500])
            try:   # Dec 22: Gemini pre-screen, before notify (who gets BidSculper's full review)
                from . import prescreen
                step("prescreen", prescreen.run(profiles))
            except Exception as e:  # a failed screen holds nothing back
                step("prescreen", f"error: {type(e).__name__}: {e}"[:500])
            try:   # SAM amendment watcher: all tracked notices once a day, UNKNOWN ones every scan
                w = None
                if watcher.due():
                    w = watcher.run(profiles)
                elif watcher.unknown_count():
                    w = watcher.run(profiles, only_unknown=True)
                if w is not None:
                    step("watch", w)
                    if w.get("rescore"):
                        step("rescore_watch", scoring.score_all(profiles))
            except Exception as e:  # never block alerts
                step("watch", f"error: {type(e).__name__}: {e}"[:500])
            try:   # cancellation & amendment sync: labelled open bid / research / interested, every scan
                if watcher.sync_due(profiles):
                    ws = watcher.run(profiles, sync=True)
                    step("watch_sync", ws)
                    if ws.get("rescore"):
                        step("rescore_watch_sync", scoring.score_all(profiles))
            except Exception as e:  # never block alerts
                step("watch_sync", f"error: {type(e).__name__}: {e}"[:500])
        try:   # document gate (Gap 4): PASS/REVIEW/FAIL from description + attachment text
            step("gate", gate.run(profiles))
        except Exception as e:  # never block alerts
            step("gate", f"error: {type(e).__name__}: {e}"[:500])
        try:   # mandatory site visits within N business days; deduped per notice per ET day
            step("site_visits", gate.site_visit_alerts(profiles, dry_run=dry_run))
        except Exception as e:
            step("site_visits", f"error: {type(e).__name__}: {e}"[:500])
        try:   # value ladder (Gap 5) before notify, so alerts carry the estimate (all local, no network)
            step("value", value.run(profiles))
        except Exception as e:
            step("value", f"error: {type(e).__name__}: {e}"[:500])
        try:   # TD SYNNEX line card & $25K credit fit (local only, never alters leads)
            step("linecard", linecard.run(profiles))
        except Exception as e:
            step("linecard", f"error: {type(e).__name__}: {e}"[:500])
        if not dry_run:
            try:   # Dec 23: withdraw the scanner's own drafts on no-bid, rejected or past-due leads
                from . import approvals_bulk
                step("dead_drafts", approvals_bulk.archive_dead_drafts())
            except Exception as e:
                step("dead_drafts", f"error: {type(e).__name__}: {e}"[:500])
            try:   # Dec 22: supplier quote request drafts in Approvals (never sends anything)
                from . import sourcing
                step("quote_requests", sourcing.stage_quote_requests(profiles))
            except Exception as e:
                step("quote_requests", f"error: {type(e).__name__}: {e}"[:500])
            try:   # Dec 22: buying offices from USAspending, at most once a week
                from . import buyers
                step("buyer_offices", buyers.run_if_due())
            except Exception as e:
                step("buyer_offices", f"error: {type(e).__name__}: {e}"[:500])
            try:   # Dec 22: reply reminders for sources sought in the IT lanes (sends nothing)
                from . import sourcing
                step("sources_sought", sourcing.stage_sources_sought(profiles))
            except Exception as e:
                step("sources_sought", f"error: {type(e).__name__}: {e}"[:500])
        try:   # deadline ladder (Gap 7): sync from SAM / watcher / gate, alert bid notices at 7d/72h/24h/4h
            step("deadlines", deadlines.run(profiles, dry_run=dry_run))
        except Exception as e:
            step("deadlines", f"error: {type(e).__name__}: {e}"[:500])
        try:   # portal login guard: pursued bids that need a portal upload (Needs the team, no email)
            from . import portal_guard
            step("portal_guard", portal_guard.run(profiles, dry_run=dry_run))
        except Exception as e:
            step("portal_guard", f"error: {type(e).__name__}: {e}"[:500])
        try:   # auto-close: archive past-deadline unsubmitted bids from Readiness (local only, reversible)
            from . import autoclose
            if autoclose.enabled():
                step("auto_close", autoclose.summary(autoclose.run(dry_run=dry_run)))
        except Exception as e:
            step("auto_close", f"error: {type(e).__name__}: {e}"[:500])
        step("notify", notify.run(profiles, digest=digest, dry_run=dry_run))
        try:   # newtab.backlog. Read-only toward leads; a failed send is not a failed scan.
            from . import backlog
            step("backlog", backlog.consider(profiles, dry_run=dry_run))
        except Exception as e:
            step("backlog", f"error: {type(e).__name__}: {e}"[:500])
        if not dry_run:
            try:   # bot subscriptions: retry deliveries that failed after the request
                from . import subscriptions
                step("bot_deliveries", subscriptions.deliver_pending())
            except Exception as e:  # never block alerts
                step("bot_deliveries", f"error: {type(e).__name__}: {e}"[:500])
        if read_documents:
            try:   # after notify: award history never delays an alert
                aw = awards.run(profiles)
                step("awards", aw)
                if aw.get("looked_up"):   # new award history can move the value ladder
                    step("value_after_awards", value.run(profiles))
                    step("linecard_after_awards", linecard.run(profiles))
            except Exception as e:
                step("awards", f"error: {type(e).__name__}: {e}"[:500])
            try:   # bid tracking part 2: did a submitted bid get awarded? (daily; SAM via the CSV, then USAspending)
                from . import award_watch
                step("award_watch", award_watch.run(profiles))
            except Exception as e:
                step("award_watch", f"error: {type(e).__name__}: {e}"[:500])
        return out
    except Exception as e:
        status = "failed"
        tb = traceback.format_exc().strip().splitlines()
        error = {"error": f"{type(e).__name__}: {e}"[:1000], "traceback": "\n".join(tb[-12:])[:4000]}
        raise
    finally:
        stats = {**_plain(out), "digest": digest, "trigger": trigger}
        if dry_run:
            stats["dry_run"] = True
        if error:
            stats.update(error)
        logged = False
        try:
            with engine.begin() as conn:
                conn.execute(insert(runs).values(job="cycle", started_at=started, finished_at=utcnow(),
                                                 status=status, stats=stats))
            logged = True
        finally:
            # Outside dead-man's switch (no-op without SCANNER_HEARTBEAT_URL). A
            # scan that couldn't even be logged counts as failed.
            if not dry_run:
                ok = status == "ok" and logged
                heartbeat.ping(ok, "" if ok else (error or {}).get("error", "could not record the scan in the database"))
