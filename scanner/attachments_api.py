"""HTTP side of the attachment PDF trap pre-parser (scanner/attachments.py).

  GET  /api/opportunities/{notice_id}/attachments   aggregated PDF trap badges, TD SYNNEX
                                                    tier and per-attachment rows (404 if no lead)
  GET  /api/attachments/status                      totals by status, trap counts, recent runs
  POST /api/attachments/fetch                       run a fetch/parse now; returns the run summary

Same sign-in as every other endpoint (dashboard session, owner token or bot
token). Evidence snippets, file names and extracted text are agency text and
are listed in `untrusted_fields`. Nothing here changes a lead's status, score
or labels, and nothing is deleted.
"""
from __future__ import annotations

from typing import Any, Callable, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from . import attachments

MAX_API_LIMIT = 200


class FetchIn(BaseModel):
    """All optional. With no notice_id: the best-scoring leads that match the filters."""

    model_config = ConfigDict(extra="forbid")
    notice_id: Optional[str] = Field(default=None, max_length=128, description="one lead (or gpr:<eSource>)")
    source: Literal["all", "sam", "gpr"] = "all"
    min_score: Optional[float] = None
    status: Optional[Any] = Field(default=None, description='"bid,review" or ["bid", "new"]')
    active_only: bool = False
    limit: int = Field(default=attachments.DEFAULT_LIMIT, ge=1, le=MAX_API_LIMIT)
    force: bool = False


def make_router(auth: Callable) -> APIRouter:
    r = APIRouter(tags=["attachments"])

    @r.get("/api/opportunities/{notice_id}/attachments")
    def lead_attachments(notice_id: str, include_text: bool = Query(False, description="add fenced extracted text"),
                         who=Depends(auth)) -> dict:
        """PDF trap badges and TD SYNNEX brand tier from the lead's attachments, plus each file's status."""
        out = attachments.notice_attachments(notice_id, include_text=include_text)
        if out is None:
            raise HTTPException(404, "notice not found")
        return out

    @r.get("/api/attachments/status")
    def attachments_status(who=Depends(auth)) -> dict:
        """Attachment parser totals: files by status, leads with parsed PDFs, trap counts, recent runs."""
        return attachments.status()

    @r.post("/api/attachments/fetch")
    def attachments_fetch(body: Optional[FetchIn] = None, who=Depends(auth)):
        """Fetch and parse attachments now (bounded by limit). Safe to call again: parsed files are skipped."""
        b = body or FetchIn()
        statuses = b.status
        if statuses is not None and not isinstance(statuses, (str, list)):
            raise HTTPException(422, 'status must be a string like "bid,review" or a list of strings')
        try:
            res = attachments.run(notice_id=b.notice_id, source=b.source, min_score=b.min_score,
                                  statuses=statuses, active_only=b.active_only, limit=b.limit, force=b.force)
        except ValueError as e:
            raise HTTPException(422, str(e)) from None
        if b.notice_id and res["notices_scanned"] == 0:
            return JSONResponse(res, status_code=404)
        return JSONResponse(res, status_code=200 if res.get("ok") else 502)

    return r
