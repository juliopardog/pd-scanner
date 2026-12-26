"""Additive board sync. Each listing and each portal has its own failure boundary."""
import hashlib
import json

import httpx
from sqlalchemy import select

from .. import gpr_scraper as gpr, linecard, traps
from ..config import load_profiles
from ..db import engine, opportunities as opp, sled_sync_runs, utcnow
from ..identity import agency_key, solicitation_number_key
from ..untrusted import label
from . import PORTALS
from .listings import SCRAPERS, ListingUnavailable

COUNTS = ("fetched", "matched", "inserted", "updated", "skipped", "unchanged")


def _identity(conn, scraper, event):
    """Return the candidate and a compatible existing ID. Skip ambiguous matches."""
    source = scraper.source
    portal = PORTALS[source]
    number = event["solicitation_number"]
    sol = solicitation_number_key(number) or number.upper()
    agency = agency_key(event["department"])
    digest = hashlib.sha256(json.dumps([sol, agency]).encode()).hexdigest()
    candidate = source + "-" + digest[:46]
    rows = conn.execute(select(opp.c.notice_id, opp.c.solicitation_number, opp.c.department,
                               opp.c.source, opp.c.ingest_portal, opp.c.pop_state).where(
        (opp.c.notice_id == candidate) | (opp.c.source.in_([source, portal, "portal_email", "manual", "portal"]))))
    matches = []
    for row in rows:
        if row.notice_id == candidate:
            if row.source != source:
                return None, None
            matches = [row]
            break
        if row.pop_state and row.pop_state.upper() != scraper.state:
            continue
        if row.ingest_portal and row.ingest_portal not in (portal, source, "unknown_sled"):
            continue
        issuer = agency_key(row.department)
        if agency and issuer and agency != issuer:
            continue
        if row.source not in (source, portal) and row.ingest_portal not in (portal, source):
            if not agency or agency != issuer or not row.pop_state:
                continue
        other = row.solicitation_number or row.notice_id
        if (solicitation_number_key(other) or other.upper()) == sol:
            matches.append(row)
    if not agency and len({agency_key(r.department) for r in matches} - {""}) > 1:
        return None, None

    if not matches:
        return candidate, None
    best = min(matches, key=lambda r: (agency_key(r.department) != agency, r.notice_id))
    return candidate, best.notice_id


def _save(conn, scraper, event, lanes, profiles, now):
    candidate, nid = _identity(conn, scraper, event)
    if not candidate:
        return "skipped", None
    source = scraper.source
    text = {k: event[k] for k in ("title", "description")}
    raw = label(dict(event, source=source, state=scraper.state, lanes=lanes,
                     traps=traps.detect_fields(text, traps.today_et(now)),
                     linecard=linecard.tag_text(text, linecard.matcher(linecard.config_from(profiles)))),
                [*event, "traps", "linecard"])
    fields = {k: v for k, v in event.items() if k not in ("status", "nigp")}
    fields.update(pop_state=scraper.state, pop_country="USA", naics=gpr.naics_for(event, lanes),
                  raw_json=json.dumps(raw, default=str))
    if nid:
        old = conn.execute(select(opp).where(opp.c.notice_id == nid).with_for_update()).mappings().one()
        additions = {k: v for k, v in fields.items() if v and not old[k]}
        if additions:
            result = conn.execute(opp.update().where(opp.c.notice_id == nid, *(
                opp.c[k] == old[k] for k in additions)).values(**additions))
            if not result.rowcount:
                return "skipped", None
        fields = dict(old, **additions)
        for key in ("posted_at", "response_deadline"):
            if fields[key]:
                fields[key] = gpr._when(fields[key])
        outcome = "updated" if additions else "unchanged"
    else:
        nid = candidate
        fields.update(source=source, ingest_portal=PORTALS[source], active="Yes", type="Solicitation",
                      base_type="Solicitation", first_seen_at=now, updated_at=now)
        fields["content_hash"] = gpr._content_hash(fields)
        conn.execute(opp.insert().values(notice_id=nid, sam_notice_id=nid, **fields))
        outcome = "inserted"
    gpr._write_score(conn, nid, fields, now, profiles, refresh=False)
    return outcome, nid


def _run(scraper, trigger, now):
    stats = dict.fromkeys(COUNTS, 0)
    stats.update(state=scraper.state, source=scraper.source, status="ok", trigger=trigger, error=None)
    try:
        records = scraper.fetch_listings()
        if not records:
            raise ValueError("No listings")
        stats["fetched"] = len(records)
        profiles = load_profiles()
        for event in records:
            try:
                if not event:
                    raise ValueError
                lanes = gpr.lanes_for(event, next(iter(profiles.values())))
                if not lanes or (event["status"] or "").lower() in (
                        "closed", "awarded", "canceled", "cancelled", "pending selection", "expired"):
                    stats["skipped"] += 1
                    continue
                stats["matched"] += 1
                with engine.begin() as conn:
                    outcome, nid = _save(conn, scraper, event, lanes, profiles, now)
                stats[outcome] += 1
            except Exception as exc:
                stats["skipped"] += 1
                stats.update(status="partial", error=f"Listing failed ({type(exc).__name__})")
                continue
            if nid:
                try:
                    linecard.refresh(nid)
                except Exception:
                    stats.update(status="partial", error="Line card refresh failed")
    except httpx.HTTPStatusError as exc:
        stats.update(status="failed", error=f"HTTP {exc.response.status_code}")
    except ListingUnavailable as exc:
        stats.update(status="failed", error=str(exc))
    except Exception as exc:
        stats.update(status="failed", error=f"Public listing unavailable ({type(exc).__name__})")
    try:
        with engine.begin() as conn:
            conn.execute(sled_sync_runs.insert().values(started_at=now, finished_at=utcnow(), **stats))
    except Exception:
        stats.update(status="failed", error="Could not record sync run")
    return stats


def sync(state=None, *, trigger="cli", now=None):
    selected = [SCRAPERS[state.upper()]] if state else SCRAPERS.values()
    runs = [_run(s, trigger, now or utcnow()) for s in selected]
    statuses = {r["status"] for r in runs}
    return dict(status=runs[0]["status"] if len(statuses) == 1 else "partial", states=runs,
                **{k: sum(r[k] for r in runs) for k in COUNTS})
