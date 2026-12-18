"""Authenticated, fill-only ingestion of a single portal alert."""
import hashlib
import json
from typing import Callable

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from . import ingest, linecard, manual_ingest, traps
from .db import engine, notice_aliases, opportunities as opp, portal_email_receipts as receipts, scores, utcnow
from .gpr_scraper import notice_id_for
from .identity import agency_key, solicitation_number_key
from .portal_email import parse_email
from .scoring import score_notice, store_score
from .untrusted import label
from .sled import PORTALS


def _digest(*values):
    return hashlib.sha256(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()


def _match(conn, candidate, keys, sol, link, agency, portal):
    rows = select(opp.c.notice_id, opp.c.solicitation_number, opp.c.department,
                  opp.c.ingest_portal, opp.c.source)

    def compatible(row):
        department = agency_key(row.department)
        if agency and department and agency != department:
            return False
        if row.source in PORTALS:
            return portal in (row.source, PORTALS[row.source])
        return (not row.ingest_portal or row.ingest_portal in (portal, "gpr")
                or row.source in ("gpr", "sam", "manual", "api", "bulk_csv"))

    for key in keys:
        hit = conn.scalar(select(receipts.c.notice_id).where(receipts.c.fingerprint == key))
        if hit:
            resolved = conn.scalar(select(notice_aliases.c.notice_id).where(
                notice_aliases.c.sam_notice_id == hit)) or hit
            row = conn.execute(rows.where(opp.c.notice_id == resolved)).first()
            if row and compatible(row):
                return resolved
    if conn.scalar(select(opp.c.notice_id).where(opp.c.notice_id == candidate)):
        return candidate

    sol_key = solicitation_number_key(sol)
    if sol_key:
        matches = [row for row in conn.execute(rows)
                   if sol_key in (solicitation_number_key(row.solicitation_number),
                                  solicitation_number_key(row.notice_id)) and compatible(row)]
        # Prefer an exact issuer. A number alone cannot distinguish multiple issuers.
        issuers = {agency_key(row.department) for row in matches} - {""}
        if matches and (agency or len(issuers) <= 1):
            return min(matches, key=lambda r: (agency_key(r.department) != agency, r.notice_id)).notice_id
    if link:
        # Shared portal landing pages can appear in alerts for different bids.
        for row in conn.execute(rows.where(opp.c.link == link)):
            if (not sol or not row.solicitation_number) and compatible(row):
                return row.notice_id
    return None


def _save(conn, parsed, actor):
    data = parsed.copy()
    message = data.pop("message_id")
    received = data.pop("received_at")
    portal = data.pop("portal_name")
    display = data.pop("portal_label")
    sol = data["solicitation_id"]
    link = data["portal_url"]
    keys = [_digest(portal, data)]
    if message:
        keys.append(_digest("message", message))
    agency = agency_key(data["agency"])
    if portal == "gpr" and sol:
        candidate = notice_id_for(sol)
    else:
        identity = solicitation_number_key(sol) or sol or link or message or keys[0]
        scope = (portal, identity, agency) if agency and portal != "gpr" else (portal, identity)
        candidate = "email-" + _digest(*scope)[:58]
    hit = _match(conn, candidate, keys, sol, link, agency, portal[:64])
    nid = hit or candidate
    fields = ingest._fit(dict(title=data["title"], solicitation_number=sol, department=data["agency"],
                              link=link, description=data["description"], pop_state=data["state"],
                              naics=next(iter(data["naics_codes"]), None),
                              response_deadline=data["response_deadline"]))
    pid, profile = manual_ingest._profile()
    if hit:
        row = conn.execute(select(opp).where(opp.c.notice_id == nid).with_for_update()).mappings().one()
        additions = {k: v for k, v in fields.items() if v and not row[k]}
        if additions:
            # SQLite ignores FOR UPDATE. Check each original blank again at write time.
            for key, value in list(additions.items()):
                updated = conn.execute(opp.update().where(
                    opp.c.notice_id == nid, opp.c[key] == row[key]).values({key: value}))
                if not updated.rowcount:
                    additions.pop(key)
        status = "updated" if additions else "duplicate"
        if not additions and (data["nigp_codes"] or data["naics_codes"]):
            previous = conn.scalars(select(receipts.c.details).where(receipts.c.notice_id == nid)).all()
            for kind in ("naics_codes", "nigp_codes"):
                known = {code for detail in previous for code in detail[kind]}
                if kind == "naics_codes":
                    known.add(row["naics"])
                if set(data[kind]) - known:
                    status = "updated"
        stored = conn.execute(select(scores).where(scores.c.notice_id == nid, scores.c.profile_id == pid)).first()
        score = manual_ingest._score_view(stored)
        if score is None:
            # A manually seeded lead may have no saved score. Preview only.
            current = {**row, **additions}
            current["response_deadline"] = manual_ingest._utc(current["response_deadline"])
            score = manual_ingest._score_view(score_notice(current, profile))
    else:
        row = dict(fields, notice_id=nid, sam_notice_id=nid, source="portal_email",
                   ingest_origin="portal_email", ingest_portal=portal[:64], ingested_by=actor[:64],
                   ingested_at=utcnow(), type="Solicitation", base_type="Solicitation", active="Yes")
        row["content_hash"] = ingest.content_hash(row)
        conn.execute(opp.insert().values(**row))
        score = store_score(conn, row, profile, pid, score_notice(row, profile))
        status = "created"

    details = dict(portal_name=portal, portal_label=display, received_at=received,
                   naics_codes=data["naics_codes"], nigp_codes=data["nigp_codes"])
    for key in keys:
        if not conn.scalar(select(receipts.c.notice_id).where(receipts.c.fingerprint == key)):
            conn.execute(receipts.insert().values(fingerprint=key, notice_id=nid, details=details))
    score.update(total=score["score"], profile=pid)
    return dict(status=status, notice_id=nid, source="portal_email", portal_name=portal,
                portal_label=display, extracted=data, score=score)


def make_router(auth: Callable) -> APIRouter:
    router = APIRouter(tags=["portal email"])

    @router.post("/opportunities/ingest/email")
    @router.post("/api/opportunities/ingest/email")
    def ingest_email(body: dict, who=Depends(auth)):
        parsed = parse_email(body)
        if not (parsed["title"] or parsed["description"] or parsed["portal_url"]):
            raise HTTPException(422, "Send a subject, text_body or html_body containing an opportunity.")
        try:
            with engine.begin() as conn:
                result = _save(conn, parsed, who.name)
        except IntegrityError:
            # Concurrent delivery won the insert. Re-read in a fresh transaction.
            with engine.begin() as conn:
                result = _save(conn, parsed, who.name)
        nid = result["notice_id"]
        result["traps"] = traps.for_notice(nid)
        result["linecard"] = linecard.for_notice(nid, fresh=result["status"] != "duplicate")
        return label(result, ["portal_name", "portal_label", "traps", "linecard",
                              *(f"extracted.{k}" for k in result["extracted"])])

    return router
