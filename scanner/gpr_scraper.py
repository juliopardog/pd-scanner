"""Copy Georgia Procurement Registry bids onto the main notice board.

The daily GPR check (`scanner.gpr_run`) keeps every open event in `gpr_events`
and sends its own report. This module does the next step for the lanes Pardo
actually bids: IT hardware, IT services, audio-visual, and flooring. It turns
those events into normal `opportunities` rows (`source='gpr'`, place of
performance Georgia), scores them with the same rules as a SAM.gov notice, and
tags the TD SYNNEX line card.

A portal outage stops this sync and nothing else. Rows already on the board
stay. A sync never deletes a lead, never archives one, and never changes a
bid / no-bid decision or the score that sits under that decision.

`python -m scanner scan-gpr` fetches the portal. The weekday worker calls
`sync(fetch=False)` after the daily check so it does not download the registry
twice. `POST /api/gpr/sync` is the same fetch, on demand.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any, Optional

import httpx
from sqlalchemy import insert, select, update

from . import gpr, gpr_fit
from .config import load_profiles
from .db import (
    engine, feedback, gpr_events, gpr_sync_runs, opportunities, rejections, score_history, scores, utcnow,
)
from .identity import solicitation_number_key
from .scoring import profile_hash, score_notice

# Commodity lanes. Patterns track the profile's IT, resell, and flooring
# keywords (config/profiles/pardo-digital.yaml) plus the AV phrases the
# registry uses. Painting, vehicles, and general construction are not lanes.
LANE_RX: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("it_hardware", re.compile(
        r"\b(laptops?|desktops?|computers?|servers?|printers?|workstations?|chromebooks?|"
        r"monitors?|tablets?|hardware|"
        # Dec 24: fiber and structured cabling supply (the Augusta fiber bid). NIGP
        # descriptions are searched too, so a fiber optic NIGP code matches here.
        r"fib(?:er|re)[- ]optics?|optical fib(?:er|re)|structured cabling|network cabling|patch panels?)\b", re.I)),
    ("it_services", re.compile(
        r"\b(software|saas|cloud|cyber ?security|information technology|web development|"
        r"web design|websites?|web hosting|cloud hosting|bitwarden|it services)\b", re.I)),
    ("av", re.compile(
        r"\b(audio[- ]?visual|audiovisual|av systems?|projectors?|sound systems?|"
        r"public address|video walls?|crestron|extron|biamp)\b", re.I)),
    ("flooring", re.compile(
        r"\b(flooring|floor coverings?|carpets?|lvt|lvp|vct|luxury vinyl|vinyl plank|"
        r"terrazzo|epoxy floors?|resilient floors?)\b", re.I)),
)

# NIGP class (first 3 digits) or an exact 5-digit code. 909 (building
# construction) is intentionally absent: a renovation is in scope only when
# the text also says flooring, IT, or AV.
NIGP_CLASS = {
    "it_hardware": {"204", "205", "206", "207"},
    "it_services": {"208", "209", "920"},
    "av": {"803", "840", "880"},
    "flooring": {"360"},
}
NIGP_EXACT = {
    "91576": "it_services", "91577": "it_services",  # telephone services
    # Dec 24: fiber and network cable supply. 280-29 is communication cable
    # "including fiber cable"; 838-29 is fiber optic cable with its connecting
    # parts. Exact codes only: the rest of class 280 is power wire.
    "28029": "it_hardware", "83829": "it_hardware",
}

LANE_ORDER = ("it_hardware", "it_services", "av", "flooring")
HASH_FIELDS = (
    "title", "department", "subtier", "description", "response_deadline", "link", "naics",
    "solicitation_number", "pop_state", "pop_city", "pop_country", "set_aside",
    "contact_name", "contact_email", "contact_phone",
)


def notice_id_for(esource: str) -> str:
    """Stable board id. Hyphens and letter case do not make a second lead."""
    key = solicitation_number_key(esource) or re.sub(r"[^A-Z0-9]", "", (esource or "").upper()) or "EVENT"
    return ("gpr-" + key)[:64]


def normalize_solicitation(esource: str) -> str:
    """Solicitation number stored on the row: upper case, one space, hyphens kept."""
    return re.sub(r"\s+", " ", (esource or "").strip().upper())[:128]


def _digits(code: Any) -> str:
    return re.sub(r"\D", "", str(code or ""))


def _nigp_keys(event: dict) -> tuple[set[str], set[str]]:
    classes, exact = set(), set()
    for item in event.get("nigp") or []:
        digits = _digits(item.get("code") if isinstance(item, dict) else item)
        if len(digits) >= 3:
            classes.add(digits[:3])
        if len(digits) >= 5:
            exact.add(digits[:5])
    return classes, exact


def _excluded_title(title: str, profile: dict) -> Optional[str]:
    """The profile's gpr.fit.exclude list (title only), or None."""
    fit = (gpr_fit.settings_of(profile).get("fit") or {})
    for pat in fit.get("exclude") or []:
        try:
            if gpr_fit._ex_rx(str(pat)).search(title or ""):
                return str(pat)
        except re.error:
            continue
    return None


def lanes_for(event: dict, profile: Optional[dict] = None) -> list[str]:
    """Which of IT hardware, IT services, AV, and flooring this event is.

    Empty when the title is on the GPR exclusion list, or when neither the
    text nor a target NIGP code matches. Government type is not a filter:
    state, university, K-12, city, and county events all come from this registry.
    """
    profile = profile if profile is not None else next(iter(load_profiles().values()))
    if _excluded_title(event.get("title") or "", profile):
        return []
    nigp_bits = []
    for item in event.get("nigp") or []:
        if isinstance(item, dict):
            nigp_bits.append(f"{item.get('code') or ''} {item.get('description') or ''}")
        else:
            nigp_bits.append(str(item))
    text = "\n".join([
        event.get("title") or "",
        event.get("description") or "",
        " ".join(nigp_bits),
    ])
    found = {name for name, rx in LANE_RX if rx.search(text)}
    classes, exact = _nigp_keys(event)
    for lane, codes in NIGP_CLASS.items():
        if classes & codes:
            found.add(lane)
    for code, lane in NIGP_EXACT.items():
        if code in exact:
            found.add(lane)
    return [name for name in LANE_ORDER if name in found]


def naics_for(event: dict, lanes: list[str]) -> Optional[str]:
    """Closest profile NAICS for the NIGP codes we actually saw.

    238330 flooring, 541511 IT services, 334111 computer manufacturing,
    423430 computer and AV wholesale. No code is invented from keywords alone.
    """
    classes, exact = _nigp_keys(event)
    if "flooring" in lanes and "360" in classes:
        return "238330"
    if "it_services" in lanes and (classes & {"208", "209", "920"} or exact & set(NIGP_EXACT)):
        return "541511"
    if "it_hardware" in lanes and "206" in classes:
        return "334111"
    if (("it_hardware" in lanes and classes & {"204", "205", "207"})
            or ("av" in lanes and classes & {"803", "840", "880"})):
        return "423430"
    return None


def _clip(value: Any, n: int) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text[:n] or None


def merge_event(listing: dict, detail: Optional[dict] = None) -> dict:
    """Listing row (parse_listing_row) plus an optional parsed detail page."""
    event = dict(listing)
    if not detail:
        event["nigp"] = event.get("nigp") or []
        return event
    event["description"] = detail.get("description") or event.get("description") or ""
    event["nigp"] = detail.get("nigp") or []
    event["category_type"] = detail.get("category_type") or event.get("category_type")
    event["event_type"] = detail.get("event_type") or event.get("event_type")
    event["status"] = detail.get("event_status") or event.get("status")
    event["government_type"] = detail.get("government_type") or event.get("government_type")
    event["agency_name"] = detail.get("agency") or event.get("agency_name")
    event["buyer"] = detail.get("buyer") or {}
    event["external_url"] = detail.get("external_url")
    event["portal"] = detail.get("portal")
    return event


def _provenance(event: dict) -> str:
    """Plain-English header Julio sees above the agency's own words."""
    nigp = []
    for item in (event.get("nigp") or [])[:12]:
        if isinstance(item, dict):
            nigp.append(f"{item.get('code') or ''} {(item.get('description') or '').strip()}".strip())
        else:
            nigp.append(str(item))
    lines = [
        "Georgia Procurement Registry (state and local bid, not a federal SAM.gov notice).",
        f"Issuing entity: {event.get('agency_name') or '—'}",
        f"GPR event: {event.get('esource_number') or '—'}",
        f"Government: {event.get('government_type') or '—'}",
        f"Category: {event.get('category_type') or '—'}",
        f"NIGP: {', '.join(nigp) or '—'}",
        f"Status on the registry: {event.get('status') or '—'}",
        f"Portal: {event.get('url') or '—'}",
    ]
    if event.get("external_url"):
        lines.append(f"Bid package: {event['external_url']} (recorded only; the scanner does not log in)")
    body = (event.get("description") or "").strip()
    if body:
        lines.extend(["", body])
    return "\n".join(lines)


def to_notice(event: dict, lanes: list[str]) -> dict:
    """Canonical opportunity fields. `source` stays `gpr` and the work is in Georgia."""
    gov = (event.get("government_type") or "").strip()
    # Government type only. "Georgia GPR" is the badge, so the agency line stays short.
    buyer = event.get("buyer") or {}
    if not isinstance(buyer, dict):
        buyer = {}
    posted = event.get("posting_at")
    return {
        "title": (event.get("title") or event.get("esource_number") or "Georgia GPR event").strip(),
        "department": _clip(event.get("agency_name"), 255),
        "subtier": _clip(gov, 255),
        "office": None,
        "posted_at": posted,
        "type": "Solicitation",
        "base_type": "Solicitation",
        "set_aside_code": None,
        "set_aside": "No federal set-aside (Georgia SLED)",
        "response_deadline": event.get("closing_at"),
        "naics": naics_for(event, lanes),
        "psc": None,
        "pop_city": None,
        "pop_state": "GA",
        "pop_zip": None,
        "pop_country": "USA",
        "active": "Yes",
        "contact_name": _clip(buyer.get("name"), 255),
        "contact_email": _clip(buyer.get("email"), 255),
        "contact_phone": _clip(buyer.get("phone"), 64),
        "link": event.get("url"),
        "description": _provenance(event),
        "solicitation_number": normalize_solicitation(event.get("esource_number") or ""),
        "source": "gpr",
    }


def _content_hash(fields: dict) -> str:
    payload = {}
    for key in HASH_FIELDS:
        value = fields.get(key)
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            value = value.astimezone(timezone.utc).isoformat()
        payload[key] = value
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _when(value: Optional[datetime]) -> datetime:
    if value is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _has_decision(conn, notice_id: str) -> bool:
    """True when Julio or a bot has a live label or a rejection on this lead."""
    live = conn.execute(select(feedback.c.id).where(
        feedback.c.notice_id == notice_id, feedback.c.undone_at.is_(None))).first()
    if live is not None:
        return True
    return conn.execute(select(rejections.c.id).where(
        rejections.c.notice_id == notice_id)).first() is not None


def _write_score(conn, notice_id: str, fields: dict, now: datetime, profiles: dict, *, refresh: bool) -> int:
    """Insert a missing score. Refresh it only when nobody has decided and the text changed."""
    locked = _has_decision(conn, notice_id)
    wrote = 0
    opp = {"notice_id": notice_id, **fields}
    for pid, profile in profiles.items():
        existing = conn.execute(select(scores.c.id, scores.c.score, scores.c.bucket).where(
            scores.c.notice_id == notice_id, scores.c.profile_id == pid)).first()
        if existing is not None and (locked or not refresh):
            continue
        scored = score_notice(opp, profile, now=now)
        row = {
            "notice_id": notice_id, "profile_id": pid, "score": scored["score"],
            "bucket": scored["bucket"], "track": scored["track"],
            "resolved_state": scored["resolved_state"], "location_basis": scored["location_basis"],
            "reasons": scored["reasons"], "lane": scored.get("lane"), "pursuit": scored.get("pursuit"),
            "flags": scored.get("flags") or [],
            "location_confidence": scored.get("location_confidence"),
            "location_note": (scored.get("location_note") or "")[:128] or None,
            "rejected_by": scored["rejected_by"], "notice_version": fields.get("version") or 1,
            "profile_hash": profile_hash(profile), "scored_at": now,
        }
        prev_score = existing.score if existing is not None else None
        prev_bucket = existing.bucket if existing is not None else None
        if existing is None:
            conn.execute(insert(scores).values(**row))
        else:
            conn.execute(update(scores).where(scores.c.id == existing.id).values(**{
                k: v for k, v in row.items() if k not in ("notice_id", "profile_id")}))
        changed = (prev_bucket != row["bucket"] or prev_score is None
                   or round(prev_score, 1) != round(row["score"], 1))
        if changed and (existing is not None or row["bucket"] != "not_useful"):
            conn.execute(insert(score_history).values(
                notice_id=notice_id, profile_id=pid, notice_version=row["notice_version"], score=row["score"],
                bucket=row["bucket"], prev_score=prev_score, prev_bucket=prev_bucket,
                rejected_by=row["rejected_by"], scored_at=now))
        wrote += 1
    return wrote


def _tag(notice_ids: list[str]) -> int:
    from . import linecard
    done = 0
    for notice_id in notice_ids:
        if linecard.refresh(notice_id):
            done += 1
    return done


def _matches(by_id: dict, by_sol: dict, notice_id: str, sol_key: Optional[str]) -> list:
    out = [by_id[notice_id]] if notice_id in by_id else []
    for row in by_sol.get(sol_key or "", []):
        if all(row.notice_id != item.notice_id for item in out):
            out.append(row)
    return out


def _fill_hand_added(conn, rows: list, event: dict, now: datetime) -> int:
    """Set a hand-added lead's due date from the registry. A date that moves after
    one was already set is an addendum: the lead's version goes up, so the bots'
    fit notes go stale and it shows under Amended. Returns leads changed."""
    closing = event.get("closing_at")
    if not isinstance(closing, datetime):
        return 0
    if closing.tzinfo is None:
        closing = closing.replace(tzinfo=timezone.utc)
    done = 0
    for row in rows:
        before = row.response_deadline
        if before is not None and before.tzinfo is None:
            before = before.replace(tzinfo=timezone.utc)
        if before == closing:
            continue
        values = {"response_deadline": closing, "updated_at": now}
        if before is not None:
            values["version"] = (row.version or 1) + 1
            values["amended_at"] = now        # fit notes written before this are stale
        conn.execute(update(opportunities).where(opportunities.c.notice_id == row.notice_id).values(**values))
        done += 1
    return done


def apply(events: list[dict], *, now: datetime, dry_run: bool = False) -> dict:
    """Upsert in-scope events. Never deletes and never overwrites a decision."""
    profiles = load_profiles()
    profile = next(iter(profiles.values()))
    stats = {
        "seen": 0, "in_scope": 0, "filtered_out": 0, "created": 0, "updated": 0,
        "unchanged": 0, "skipped_existing": 0, "detail_kept": 0, "scored": 0, "tagged": 0,
        "lanes": {name: 0 for name in LANE_ORDER}, "notice_ids": [],
        "hand_added": 0, "hand_added_dates": 0,
    }
    tag_ids: list[str] = []
    with engine.begin() as conn:
        stored = list(conn.execute(select(
            opportunities.c.notice_id, opportunities.c.source, opportunities.c.ingest_portal,
            opportunities.c.solicitation_number,
            opportunities.c.first_seen_at, opportunities.c.content_hash, opportunities.c.posted_at,
            opportunities.c.manual_ingest, opportunities.c.response_deadline, opportunities.c.version)))
        by_id = {row.notice_id: row for row in stored}
        by_sol: dict[str, list] = {}
        for row in stored:
            key = solicitation_number_key(row.solicitation_number)
            if key:
                by_sol.setdefault(key, []).append(row)

        for event in events:
            esource = (event.get("esource_number") or "").strip()
            stats["seen"] += 1
            if not esource:
                stats["filtered_out"] += 1
                continue
            # Dec 24: a lead a bot or Julio added by hand (the Augusta fiber bid) is
            # matched first, in or out of the scanner's lanes. The registry fills in
            # its due date and later addenda; the text the person gave is kept.
            hand = [row for row in _matches(by_id, by_sol, notice_id_for(esource),
                                            solicitation_number_key(normalize_solicitation(esource)))
                    if getattr(row, "manual_ingest", None)]
            if hand:
                stats["hand_added"] += 1
                if not dry_run:
                    stats["hand_added_dates"] += _fill_hand_added(conn, hand, event, now)
                continue
            lanes = lanes_for(event, profile)
            if not lanes:
                stats["filtered_out"] += 1
                continue
            stats["in_scope"] += 1
            for lane in lanes:
                stats["lanes"][lane] += 1
            fields = to_notice(event, lanes)
            digest = _content_hash(fields)
            fields["content_hash"] = digest
            notice_id = notice_id_for(esource)
            sol_key = solicitation_number_key(fields["solicitation_number"])
            matches = []
            if notice_id in by_id:
                matches.append(by_id[notice_id])
            for row in by_sol.get(sol_key or "", []):
                if all(row.notice_id != item.notice_id for item in matches):
                    matches.append(row)
            gpr_rows = [row for row in matches if row.source == "gpr"
                        or (row.source == "portal_email" and row.ingest_portal == "gpr")]
            if event.get("detail_incomplete") and gpr_rows:
                # A failed detail page is not a blank solicitation. Keep the
                # description, NIGP, contact, and score already stored.
                target = min(gpr_rows, key=lambda row: (_when(row.first_seen_at), row.notice_id))
                stats["unchanged"] += 1
                stats["detail_kept"] += 1
                stats["notice_ids"].append(target.notice_id)
                continue
            if gpr_rows:
                target = min(gpr_rows, key=lambda row: (_when(row.first_seen_at), row.notice_id))
                kept_id = target.notice_id
                changed = target.content_hash != digest
                if changed:
                    stats["updated"] += 1
                else:
                    stats["unchanged"] += 1
                if not dry_run and changed:
                    values = {k: fields[k] for k in (
                        "title", "department", "subtier", "office", "type", "base_type",
                        "set_aside_code", "set_aside", "response_deadline", "naics", "pop_state",
                        "pop_city", "pop_country", "contact_name", "contact_email", "contact_phone",
                        "link", "description", "solicitation_number", "content_hash")}
                    values["updated_at"] = now
                    if target.posted_at is None and fields.get("posted_at") is not None:
                        values["posted_at"] = fields["posted_at"]
                    # Registry text only. source, version, active, and the decision stay.
                    conn.execute(update(opportunities).where(
                        opportunities.c.notice_id == kept_id).values(**values))
                if not dry_run:
                    stats["scored"] += _write_score(conn, kept_id, fields, now, profiles, refresh=changed)
                    tag_ids.append(kept_id)
                stats["notice_ids"].append(kept_id)
                continue
            if matches:
                # A SAM.gov or hand-entered row already owns this solicitation number.
                stats["skipped_existing"] += 1
                continue
            stats["created"] += 1
            stats["notice_ids"].append(notice_id)
            phantom = type("Row", (), {
                "notice_id": notice_id, "source": "gpr",
                "solicitation_number": fields["solicitation_number"],
                "first_seen_at": now, "content_hash": digest, "posted_at": fields.get("posted_at"),
            })()
            by_id[notice_id] = phantom
            if sol_key:
                by_sol.setdefault(sol_key, []).append(phantom)
            if dry_run:
                continue
            conn.execute(insert(opportunities).values(
                notice_id=notice_id, sam_notice_id=notice_id, version=1, alert_version=1,
                first_seen_at=now, updated_at=now, **fields))
            stats["scored"] += _write_score(conn, notice_id, fields, now, profiles, refresh=True)
            tag_ids.append(notice_id)
    if dry_run:
        return stats
    try:
        stats["tagged"] = _tag(tag_ids)
    except Exception as exc:  # a tag miss must not roll back the leads
        stats["tag_error"] = f"{type(exc).__name__}: {exc}"[:300]
    return stats


def event_from_stored(row: dict) -> dict:
    """One `gpr_events` row in the shape `merge_event` produces."""
    return {
        "esource_number": row.get("esource_number"),
        "source_id": row.get("source_id"),
        "title": row.get("title"),
        "agency_name": row.get("agency_name"),
        "government_type": row.get("government_type"),
        "category_type": row.get("category_type"),
        "event_type": row.get("event_type"),
        "status": row.get("status"),
        "posting_at": row.get("posting_at"),
        "closing_at": row.get("closing_at"),
        "url": row.get("url"),
        "description": row.get("description") or "",
        "nigp": row.get("nigp") or [],
        "buyer": row.get("buyer") or {},
        "external_url": row.get("external_url"),
        "portal": row.get("portal"),
    }


def load_stored() -> list[dict]:
    """Open events already saved by the daily GPR check. No network."""
    with engine.connect() as conn:
        rows = conn.execute(select(gpr_events).where(gpr_events.c.dropped_at.is_(None))).all()
    return [event_from_stored(dict(row._mapping)) for row in rows]


def fetch_open(client: Optional[gpr.GprClient] = None, timeout: float = 45.0) -> tuple[list[dict], dict]:
    """Every open GPR event, with detail pages when the registry returns them.

    A bad detail page is recorded and the listing row is kept. An empty search
    is treated as a portal failure so we do not pretend the board is current.
    """
    own: Optional[httpx.Client] = None
    if client is None:
        own = httpx.Client(
            headers={"User-Agent": gpr.USER_AGENT}, follow_redirects=True,
            timeout=httpx.Timeout(timeout, connect=min(20.0, timeout)))
        client = gpr.GprClient(client=own)
    try:
        rows, info = client.list_open()
        if not rows:
            raise gpr.GprError("the GPR search returned no events (session or site problem)")
        events: list[dict] = []
        errors: list[dict] = []
        for row in rows:
            parsed = gpr.parse_listing_row(row)
            esource = parsed.get("esource_number") or ""
            if not esource:
                continue
            try:
                html = client.detail(esource, parsed.get("source_id") or "gpr20")
                events.append(merge_event(parsed, gpr.parse_detail(html)))
            except gpr.GprError as exc:
                errors.append({"esource_number": esource, "error": str(exc)[:200]})
                listing_only = merge_event(parsed, None)
                listing_only["detail_incomplete"] = True
                events.append(listing_only)
        info = dict(info)
        info["detail_error_count"] = len(errors)
        info["detail_errors"] = errors[:50]
        return events, info
    finally:
        if own is not None:
            own.close()


def _blank(status: str, error: str = "") -> dict:
    return {
        "ok": status != "failed", "status": status, "error": error or None,
        "seen": 0, "in_scope": 0, "filtered_out": 0, "created": 0, "updated": 0,
        "unchanged": 0, "skipped_existing": 0, "detail_kept": 0, "scored": 0, "tagged": 0,
        "lanes": {name: 0 for name in LANE_ORDER}, "notice_ids": [],
        "hand_added": 0, "hand_added_dates": 0,
    }


def _save_run(started: datetime, stats: dict) -> None:
    detail = {
        "day_et": _when(started).astimezone(gpr.ET).date().isoformat(),
        "listing": stats.get("listing"),
        "filtered_out": stats.get("filtered_out"),
        "lanes": stats.get("lanes"),
        "notice_ids": (stats.get("notice_ids") or [])[:100],
        "tag_error": stats.get("tag_error"),
    }
    with engine.begin() as conn:
        conn.execute(insert(gpr_sync_runs).values(
            started_at=started, finished_at=utcnow(), status=stats.get("status") or "failed",
            trigger=_clip(stats.get("trigger"), 16),
            seen=int(stats.get("seen") or 0), in_scope=int(stats.get("in_scope") or 0),
            created=int(stats.get("created") or 0), updated=int(stats.get("updated") or 0),
            unchanged=int(stats.get("unchanged") or 0),
            skipped_existing=int(stats.get("skipped_existing") or 0),
            scored=int(stats.get("scored") or 0), tagged=int(stats.get("tagged") or 0),
            error=_clip(stats.get("error"), 4000) if stats.get("error") else None,
            detail=detail))


def sync(*, trigger: str = "cli", client: Optional[gpr.GprClient] = None, events: Optional[list[dict]] = None,
         now: Optional[datetime] = None, dry_run: bool = False, fetch: bool = True,
         timeout: float = 45.0) -> dict:
    """Ingest GPR bids onto the board.

    Pass `events` to skip the network (tests, or a caller that already parsed).
    `fetch=False` reads `gpr_events` instead. Failures are returned, not raised,
    and they do not delete or rewrite existing leads.
    """
    started = now or utcnow()
    clock = now or started
    try:
        if events is not None:
            raw, info = list(events), {"source": "provided"}
        elif not fetch:
            raw, info = load_stored(), {"source": "database"}
        else:
            raw, info = fetch_open(client, timeout=timeout)
        stats = apply(raw, now=clock, dry_run=dry_run)
        problems = bool(info.get("detail_error_count")) or bool(stats.get("tag_error"))
        stats["status"] = "partial" if problems else "ok"
        stats["ok"] = True
        stats["error"] = None
        stats["listing"] = {k: info.get(k) for k in (
            "source", "records_total", "unique", "pages", "detail_error_count")}
    except Exception as exc:
        stats = _blank("failed", f"{type(exc).__name__}: {exc}"[:1000])
    stats["trigger"] = trigger
    if not dry_run:
        try:
            _save_run(started, stats)
        except Exception as exc:
            stats["log_error"] = f"{type(exc).__name__}: {exc}"[:300]
    return stats


def _public_run(row) -> dict:
    data = dict(row._mapping)
    for key in ("started_at", "finished_at"):
        value = data.get(key)
        if isinstance(value, datetime):
            data[key] = _when(value).isoformat()
    return data


def status() -> dict:
    """The latest board sync, for `GET /api/gpr/status`."""
    with engine.connect() as conn:
        row = conn.execute(select(gpr_sync_runs).order_by(gpr_sync_runs.c.id.desc()).limit(1)).first()
    if row is None:
        return {"ok": True, "status": "never", "last_run": None,
                "note": "No Georgia GPR board sync has run yet."}
    last = _public_run(row)
    return {"ok": last.get("status") != "failed", "status": last.get("status"), "last_run": last}
