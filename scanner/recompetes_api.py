"""HTTP side of the expiring-contract radar (scanner/recompetes.py).

Any signed-in caller (dashboard session or bearer token) can read and sync.
Nothing here changes a lead. A USAspending outage answers 502 with the run
record; the scanner itself keeps running.
"""
from __future__ import annotations

from typing import Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from . import recompetes as radar


class SyncIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    days: Optional[int] = Field(default=None, ge=1, le=radar.MAX_DAYS)
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    min_amount: Optional[float] = Field(default=None, ge=0)
    max_amount: Optional[float] = Field(default=None, ge=0)
    dry_run: bool = False


def make_router(auth: Callable) -> APIRouter:
    r = APIRouter(tags=["recompete radar"])

    def call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except radar.RecompeteError as e:
            raise HTTPException(e.status, e.message) from None

    @r.get("/api/recompetes")
    def list_recompetes(
        who=Depends(auth),
        office: Optional[str] = Query(default=None, description="office group or office code, for example VA_NCO7 or 36C247"),
        window: Optional[str] = Query(default=None, description="30, 60, 90 or 180: expiring within that many days"),
        dollar_band: Optional[str] = Query(default=None, description="under_25k, 25k_to_75k, 75k_to_150k or over_150k"),
        min_amount: Optional[float] = Query(default=None, ge=0),
        max_amount: Optional[float] = Query(default=None, ge=0),
        incumbent: Optional[str] = Query(default=None, description="case-insensitive substring of the incumbent name"),
        td_synnex_direct: Optional[str] = Query(default=None, description="1 or true: TD SYNNEX Direct brands only"),
        lane: Optional[str] = Query(default=None, description="it_hw_av or flooring_facilities"),
        set_aside: Optional[str] = Query(default=None, description="SDVOSBC, SBA, NONE, and the other set-aside codes"),
        q: Optional[str] = Query(default=None, description="PIID, description, incumbent, office or NAICS"),
    ) -> dict:
        """Expiring contracts in the radar, soonest first, plus summary counts."""
        return call(
            radar.list_recompetes,
            office=office, window=window, dollar_band_name=dollar_band,
            min_amount=min_amount, max_amount=max_amount, incumbent=incumbent,
            td_synnex_direct=td_synnex_direct, lane=lane, set_aside=set_aside, q=q,
        )

    @r.get("/api/recompetes/status")
    def status(who=Depends(auth)) -> dict:
        """The latest sync run, and how many contracts are stored."""
        return call(radar.latest_status)

    @r.post("/api/recompetes/sync")
    def sync_now(body: Optional[SyncIn] = None, who=Depends(auth)):
        """Pull USAspending now. 502 with the run record when USAspending cannot be reached."""
        payload = body or SyncIn()
        try:
            result = radar.sync(
                days=payload.days if payload.days is not None else radar.DEFAULT_DAYS,
                start_date=payload.start_date, end_date=payload.end_date,
                min_amount=payload.min_amount if payload.min_amount is not None else radar.DEFAULT_MIN_AMOUNT,
                max_amount=payload.max_amount if payload.max_amount is not None else radar.DEFAULT_MAX_AMOUNT,
                dry_run=payload.dry_run,
            )
        except radar.RecompeteError as e:
            raise HTTPException(e.status, e.message) from None
        if result.get("status") in ("failed", "error"):
            return JSONResponse(status_code=502, content=result)
        return result

    @r.get("/api/recompetes/{award_id}")
    def one(award_id: str, who=Depends(auth)) -> dict:
        """One stored re-compete, by PIID or USAspending generated id."""
        return call(radar.get_recompete, award_id)

    return r
