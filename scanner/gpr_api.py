"""API for the Georgia Procurement Registry source (scanner/gpr_run.py).

  GET  /gpr/events              open events (filters: status, fit, prebid, q)
  GET  /gpr/events/{id}         one event with description, NIGP, conference, files
  GET  /gpr/prebids             conferences today .. +3 business days (mandatory first)
  GET  /gpr/status              last run, next run, counts (also inside /system)

Same sign-in as every other endpoint (dashboard session or bot token).
"""
from __future__ import annotations

from typing import Callable, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse

from . import gpr_run
from .leads import promote_gpr


def make_router(caller: Callable) -> APIRouter:
    router = APIRouter(prefix="/gpr", tags=["gpr"])

    @router.get("/events")
    def gpr_events(status: Literal["open", "closed", "all"] = "open", fit: Optional[bool] = None,
                   prebid: Optional[Literal["mandatory", "any"]] = None, q: Optional[str] = None,
                   limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0),
                   who: str = Depends(caller)) -> dict:
        return gpr_run.list_events(status=status, fit=fit, prebid=prebid, q=q, limit=limit, offset=offset)

    @router.get("/events/{esource_number}")
    def gpr_event(esource_number: str, who: str = Depends(caller)) -> dict:
        e = gpr_run.get_event(esource_number)
        if e is None:
            raise HTTPException(404, "GPR event not found")
        return e

    @router.post("/events/{esource_number}/promote")
    def gpr_promote(esource_number: str, who: str = Depends(caller)) -> dict:
        """Copy one GPR event onto the bid pipeline. Safe to call again."""
        try:
            return promote_gpr(esource_number)
        except KeyError:
            raise HTTPException(404, "GPR event not found") from None
        except ValueError as e:
            raise HTTPException(409, str(e)) from None

    @router.get("/prebids")
    def gpr_prebids(fit: Optional[bool] = None, who: str = Depends(caller)) -> dict:
        return gpr_run.list_events(prebid="any", fit=fit, limit=500)

    @router.get("/status")
    def gpr_status(who: str = Depends(caller)) -> dict:
        return gpr_run.system_status()

    return router


def make_board_router(caller: Callable) -> APIRouter:
    """On-demand copy of IT / AV / flooring GPR bids onto the main board.

    GET /gpr/status stays the daily event-check status. These two routes are
    the board ingest: POST /api/gpr/sync and GET /api/gpr/status.
    """
    router = APIRouter(prefix="/api/gpr", tags=["gpr"])

    @router.post("/sync")
    def gpr_board_sync(who: str = Depends(caller)):
        from . import gpr_scraper
        result = gpr_scraper.sync(trigger="api")
        return JSONResponse(result, status_code=200 if result.get("ok") else 502)

    @router.get("/status")
    def gpr_board_status(who: str = Depends(caller)) -> dict:
        from . import gpr_scraper
        return gpr_scraper.status()

    return router
