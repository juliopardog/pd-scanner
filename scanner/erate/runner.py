"""Additive board sync for E-Rate Form 470s. Fill-only on existing leads.

New leads from the one-time catch-up are tagged and hidden (backfill.py).
Nothing here deletes a lead, overwrites a non-empty column, or touches labels,
statuses, notes or an existing score. Each run is logged in `runs` (job "erate").
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime
from typing import Optional

import httpx
from sqlalchemy import select

from .. import gpr_scraper as gpr, ingest, linecard, traps
from ..config import load_profiles
from ..db import engine, opportunities as opp, utcnow
from ..untrusted import label
from . import FORM_TYPE, SOURCE, backfill
from .client import UsacClient
from .filters import ET, build_lead, form_open, group_services, latest_forms, superseded, text

JOB = "erate"
COUNTS = ("fetched_services", "fetched_forms", "matched", "inserted", "updated", "unchanged",
          "skipped", "errors", "backfill", "backfill_promoted")
UNTRUSTED = ("title", "description", "department", "contact_name", "contact_email", "contact_phone",
             "erate_bom", "basic", "services", "rfp_urls", "f470_pdf")


def default_funding_year() -> str:
    return (os.getenv("ERATE_FUNDING_YEAR") or "2027").strip()


def notice_id_for(application_number: str) -> str:
    return f"erate-470-{application_number}"[:64]


def _raw(lead: dict, basic: dict, services: list[dict], year: str, profiles: dict, now: datetime,
         extra: Optional[dict] = None) -> str:
    fields = lead["fields"]
    scan = {k: fields[k] or "" for k in ("title", "description")}
    raw = label({
        "source": SOURCE, "funding_year": year, "basic": basic,
        "erate_bom": lead["erate_bom"], "services": services, "functions": lead["functions"], "rfp_urls": lead["rfp_urls"],
        "f470_pdf": lead["f470_pdf"], "spin_required": True, **fields,
        "traps": traps.detect_fields(scan, traps.today_et(now)),
        "linecard": linecard.tag_text(scan, linecard.matcher(linecard.config_from(profiles))),
        **(extra or {}),
    }, UNTRUSTED)
    return json.dumps(raw, default=str)


def _insert(conn, nid: str, fields: dict, profiles: dict, now: datetime,
            backfill_reason: Optional[str] = None) -> None:
    """A new lead and its first score. `backfill_reason` (the sync only) makes it a catch-up lead."""
    row = dict(fields, source=SOURCE, ingest_portal=SOURCE, ingest_origin="other", active="Yes",
               type=FORM_TYPE, base_type="Solicitation", first_seen_at=now, updated_at=now)
    row["content_hash"] = gpr._content_hash(row)
    tag = {"backfill": True, "backfill_reason": backfill_reason} if backfill_reason else {}
    conn.execute(opp.insert().values(notice_id=nid, sam_notice_id=nid, **row, **tag))
    gpr._write_score(conn, nid, row, now, profiles, refresh=False)


def _save(conn, nid: str, fields: dict, profiles: dict, now: datetime, dry_run: bool,
          backfill_reason: Optional[str] = None, past_due: bool = False) -> str:
    """Insert a new lead or fill blank columns of the existing one. Returns the outcome.
    `backfill_reason` and `past_due` only matter for a new lead: an existing one is never
    tagged, and a catch-up lead that is past due is never added."""
    old = conn.execute(select(opp).where(opp.c.notice_id == nid)).mappings().first()
    if old is not None:
        additions = {k: v for k, v in fields.items() if v and not old[k]}
        if dry_run:
            return "updated" if additions else "unchanged"
        if additions:
            # Only if nothing changed since we read the row (no lost updates).
            result = conn.execute(opp.update().where(opp.c.notice_id == nid, *(
                opp.c[k].is_(None) if old[k] is None else opp.c[k] == old[k]
                for k in additions)).values(**additions))
            if not result.rowcount:
                return "skipped"
        merged = dict(old, **additions)
        for key in ("posted_at", "response_deadline"):
            if merged[key]:
                merged[key] = gpr._when(merged[key])
        gpr._write_score(conn, nid, merged, now, profiles, refresh=False)
        return "updated" if additions else "unchanged"
    if backfill_reason and past_due:
        return "past_due"
    if dry_run:
        return "inserted"
    _insert(conn, nid, fields, profiles, now, backfill_reason)
    return "inserted"


def sync(*, funding_year: Optional[str] = None, state: Optional[str] = None, limit: Optional[int] = None,
         dry_run: bool = False, trigger: str = "cli", now: Optional[datetime] = None,
         cutoff: Optional[date] = None, client: Optional[UsacClient] = None) -> dict:
    """Read FY Category 2 Form 470s from USAC and add the open hardware ones to the board."""
    now = now or utcnow()
    year = (funding_year or default_funding_year()).strip()
    state = (state or os.getenv("ERATE_STATE") or "").strip().upper() or None
    cutoff = cutoff or now.astimezone(ET).date()
    stats: dict = dict.fromkeys(COUNTS, 0)
    stats.update(status="ok", funding_year=year, state=state, cutoff=cutoff.isoformat(),
                 trigger=trigger, dry_run=dry_run, error=None, notice_ids=[])
    try:
        client = client or UsacClient()
        services = client.services(year)
        stats["fetched_services"] = len(services)
        groups = group_services(services, year)
        forms = client.basic_info(groups, year, state) if groups else []
        stats["fetched_forms"] = len(forms)
        profiles = load_profiles()
        cutover = backfill.cutover(now, dry_run)
        stats["backfill_cutover"] = cutover.isoformat()
        for app, basic in latest_forms(forms).items():
            if app not in groups or superseded(basic, groups[app]):
                continue
            if (state and (text(basic.get("billed_entity_state")) or "").upper() != state) \
                    or not form_open(basic, cutoff):
                stats["skipped"] += 1
                continue
            if limit is not None and stats["matched"] >= limit:
                break
            stats["matched"] += 1
            nid = notice_id_for(app)
            try:
                lead = build_lead(basic, groups[app], year)
                fields = dict(lead["fields"], raw_json=_raw(lead, basic, groups[app], year, profiles, now))
                reason = backfill.reason_for(basic, groups[app], cutover)
                with engine.begin() as conn:
                    outcome = _save(conn, nid, fields, profiles, now, dry_run, reason,
                                    backfill.past_due(basic, fields, now))
            except Exception as exc:
                stats["errors"] += 1
                stats.update(status="partial", error=f"Form 470 {app} failed ({type(exc).__name__})")
                continue
            if outcome == "past_due":
                stats["matched"] -= 1
                stats["skipped"] += 1
                continue
            stats[outcome] += 1
            stats["notice_ids"].append(nid)
            if outcome == "inserted" and reason:
                stats["backfill"] += 1
            if outcome in ("inserted", "updated") and not dry_run:
                try:
                    linecard.refresh(nid)
                except Exception:
                    stats.update(status="partial", error="Line card refresh failed")
    except httpx.HTTPStatusError as exc:
        stats.update(status="failed", error=f"USAC Open Data answered HTTP {exc.response.status_code}")
    except Exception as exc:
        stats.update(status="failed", error=f"USAC Open Data unavailable ({type(exc).__name__})")
    try:            # the leads already stored are checked again even when USAC was down
        stats["backfill_promoted"] = len(backfill.promote(now, dry_run))
    except Exception as exc:
        if stats["status"] == "ok":
            stats.update(status="partial", error=f"Backfill promotion failed ({type(exc).__name__})")
    if not dry_run:
        summary = dict(stats, notice_ids=stats["notice_ids"][:100])
        try:
            ingest._log_run(JOB, now, stats["status"], summary)
        except Exception:
            stats.update(status="failed", error="Could not record the E-Rate run")
    return stats
