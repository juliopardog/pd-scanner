"""HTTP side of the bid readiness view (scanner/readiness.py).

Any signed-in caller (dashboard session, owner token, or bot token) can read the
board, tick checklist items, and archive or restore a bid from the Readiness
queue. None of these is a binding call: nothing here changes a lead's status,
deletes a row, or hides a lead from the Opportunities list. Every archive,
restore and checklist change is recorded in opportunity_hygiene_audit with who
did it. Every route depends on `auth`, so a missing or bad token gets 401.
"""
from __future__ import annotations

from typing import Callable, Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from . import readiness as rd
from .untrusted import label as label_untrusted

Urgency = Literal["expired", "critical_<24h", "urgent_<72h", "upcoming_<7d", "later", "no_deadline"]


class ReadinessIn(BaseModel):
    """Send only what changes. has_distributor_quote: null goes back to following the quotes."""

    model_config = ConfigDict(extra="forbid")
    has_folder: Optional[bool] = Field(default=None, description="bid folder set up")
    has_compliance_matrix: Optional[bool] = Field(default=None, description="compliance matrix done")
    has_pricing_workbook: Optional[bool] = Field(default=None, description="pricing workbook done")
    has_bid_pricing: Optional[bool] = Field(default=None, description="hardware bids: government bid pricing or "
                                                                     "deal registration asked for")
    has_gsa_check: Optional[bool] = Field(default=None, description="hardware bids: GSA Advantage price checked")
    has_distributor_quote: Optional[bool] = Field(
        default=None, description="true/false sets it by hand; null follows the Distributors page quotes")
    notes: Optional[str] = Field(default=None, max_length=4000)


class HygieneIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Optional[str] = Field(default=None, max_length=1000, description="why, in a sentence")


def _default_canonical(notice_id: str) -> str:
    from .api import canonical_notice_id   # lazy: api.py imports this module
    from .db import engine
    with engine.connect() as conn:
        canon = canonical_notice_id(conn, notice_id)
    if not canon:
        raise HTTPException(404, "notice not found")
    return canon


def make_router(auth: Callable, canonical: Optional[Callable[[str], str]] = None) -> APIRouter:
    r = APIRouter(tags=["bid readiness"])
    canonical = canonical or _default_canonical

    def call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except rd.ReadinessError as e:
            raise HTTPException(e.status, e.message) from None

    def audit_payload(events: list, **extra) -> dict:
        return label_untrusted({**extra, "events": events}, ["events[].title"])

    @r.get("/api/opportunities/readiness")
    def readiness_board(
        who=Depends(auth),
        profile: Optional[str] = Query(default=None),
        include_archived: bool = Query(default=True, description="include archived_items"),
        include_stale: bool = Query(default=True, description="include stale_items"),
        urgency: Optional[Urgency] = Query(
            default=None, description="only active items in this urgency bucket (the summary still counts all)"),
        audit_limit: int = Query(default=rd.AUDIT_LIMIT, ge=1, le=500),
    ) -> dict:
        """Active bids ranked by hours to the deadline (Eastern), hygiene-archived bids,
        stale-status candidates, and the latest Readiness audit entries."""
        return call(rd.board, profile_id=_profile(profile), urgency=urgency, include_archived=include_archived,
                    include_stale=include_stale, audit_limit=audit_limit)

    @r.get("/api/opportunities/readiness/audit")
    def readiness_audit(who=Depends(auth), notice_id: Optional[str] = Query(default=None),
                        limit: int = Query(default=rd.AUDIT_LIMIT, ge=1, le=500)) -> dict:
        """Archive, restore and checklist history across every bid, newest first."""
        nid = canonical(notice_id) if notice_id else None
        return audit_payload(call(rd.history, nid, limit), notice_id=nid)

    @r.get("/api/opportunities/{notice_id}/readiness")
    def readiness_item(notice_id: str, who=Depends(auth), profile: Optional[str] = Query(default=None)) -> dict:
        return call(rd.get_item, canonical(notice_id), _profile(profile))

    @r.patch("/api/opportunities/{notice_id}/readiness")
    def patch_readiness(notice_id: str, body: ReadinessIn, who=Depends(auth),
                        profile: Optional[str] = Query(default=None)) -> dict:
        """Tick or clear checklist items. It never changes the bid's status."""
        return call(rd.update_checklist, canonical(notice_id), body.model_dump(exclude_unset=True),
                    who.name, who.kind, profile_id=_profile(profile))

    @r.post("/api/opportunities/{notice_id}/hygiene-archive")
    def hygiene_archive(notice_id: str, body: Optional[HygieneIn] = Body(default=None), who=Depends(auth),
                        profile: Optional[str] = Query(default=None)) -> dict:
        """Clear a bid from the Readiness queue. The lead, its status and Opportunities are untouched."""
        return call(rd.archive, canonical(notice_id), who.name, who.kind,
                    reason=body.reason if body else None, profile_id=_profile(profile))

    @r.post("/api/opportunities/{notice_id}/hygiene-restore")
    def hygiene_restore(notice_id: str, body: Optional[HygieneIn] = Body(default=None), who=Depends(auth),
                        profile: Optional[str] = Query(default=None)) -> dict:
        """Put an archived bid back in the Readiness queue."""
        return call(rd.restore, canonical(notice_id), who.name, who.kind,
                    reason=body.reason if body else None, profile_id=_profile(profile))

    @r.get("/api/opportunities/{notice_id}/hygiene-audit")
    def hygiene_audit(notice_id: str, who=Depends(auth),
                      limit: int = Query(default=rd.AUDIT_LIMIT, ge=1, le=500)) -> dict:
        nid = canonical(notice_id)
        return audit_payload(call(rd.history, nid, limit), notice_id=nid)

    @r.delete("/api/opportunities/{notice_id}/readiness")
    def refuse_delete(notice_id: str, who=Depends(auth)) -> None:
        raise HTTPException(405, "Nothing on the Readiness page is deleted. POST "
                                 f"/api/opportunities/{notice_id}/hygiene-archive to clear it from the "
                                 "queue instead.")

    return r


def _profile(profile: Optional[str]) -> Optional[str]:
    if profile is None:
        return None
    from .config import load_profiles
    if profile not in load_profiles():
        raise HTTPException(404, f"unknown profile '{profile}'")
    return profile
