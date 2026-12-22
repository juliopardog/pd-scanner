"""HTTP side of distributor credit lines (scanner/distributors.py).

Any signed-in caller (dashboard session, owner token, or bot token) can read
and write. There is no DELETE: a line is edited, a quote is canceled or
declined. Nothing here changes a lead's status.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from . import distributors as dist


class LineIn(BaseModel):
    """POST requires name. PATCH sends only what changes; null clears an optional field."""

    model_config = ConfigDict(extra="forbid")
    name: Optional[str] = Field(default=None, description="distributor name, for example TD SYNNEX")
    slug: Optional[str] = Field(default=None, description="short id, for example td-synnex; set on create only")
    credit_limit: Optional[Any] = Field(default=None, description='0 or more; 25000 or "$25,000"')
    terms: Optional[str] = Field(default=None, description="Net-30 unless the account says otherwise")
    status: Optional[str] = Field(default=None, description="active | pending | inactive")
    account_ref: Optional[str] = None
    rep_name: Optional[str] = None
    rep_email: Optional[str] = None
    notes: Optional[str] = None
    brands: Optional[Any] = Field(default=None, description="brands this distributor carries: a list, or one "
                                                            "per line / comma separated. Only an active account "
                                                            "counts for sourcing.")


class QuoteIn(BaseModel):
    """POST requires notice_id and a distributor. PATCH changes status, amount, ref, expiration, notes."""

    model_config = ConfigDict(extra="forbid")
    notice_id: Optional[str] = None
    distributor_id: Optional[int] = None
    distributor_slug: Optional[str] = Field(default=None, description="alternative to distributor_id, for example td-synnex")
    status: Optional[str] = Field(
        default=None,
        description="requested | quoted | committed | ordered | paid | expired | declined | canceled",
    )
    quote_amount: Optional[Any] = Field(default=None, description='0 or more; 12500.5 or "$12,500.50". Null until they price it.')
    terms: Optional[str] = None
    quote_ref: Optional[str] = None
    requested_at: Optional[Any] = Field(default=None, description="date or ISO date-time; default now")
    quoted_at: Optional[Any] = None
    expires_at: Optional[Any] = Field(default=None, description="date (end of that day, Eastern) or ISO date-time")
    notes: Optional[str] = None


def make_router(auth: Callable) -> APIRouter:
    r = APIRouter(tags=["distributor credit lines"])

    def call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except dist.DistributorError as e:
            raise HTTPException(e.status, e.message) from None

    @r.get("/api/distributors")
    def list_distributors(who=Depends(auth)) -> dict:
        """Every credit line with live Net-30 headroom, quote counts, and portfolio totals."""
        return call(dist.portfolio)

    @r.post("/api/distributors", status_code=201)
    def add_distributor(body: LineIn, who=Depends(auth)) -> dict:
        """Add a credit line. Seeded lines are already there; PATCH those instead of adding a twin."""
        return call(dist.create_line, body.model_dump(exclude_unset=True))

    @r.patch("/api/distributors/{distributor_id}")
    def patch_distributor(distributor_id: int, body: LineIn, who=Depends(auth)) -> dict:
        """Change the limit, terms, status, rep or notes. The short name stays."""
        return call(dist.update_line, distributor_id, body.model_dump(exclude_unset=True))

    @r.delete("/api/distributors/{distributor_id}")
    def refuse_delete_distributor(distributor_id: int, who=Depends(auth)) -> None:
        raise HTTPException(
            405,
            "Credit lines are not deleted. PATCH status to inactive; the line and its quotes stay.",
        )

    @r.get("/api/distributor-quotes")
    def quotes(
        who=Depends(auth),
        notice_id: Optional[str] = Query(default=None, description="this notice only (a SAM id for the same lead works)"),
        distributor_id: Optional[int] = Query(default=None),
        status: Optional[str] = Query(default=None, description="one quote status"),
    ) -> dict:
        """Quote requests, newest first, with the distributor name and the notice title."""
        return call(dist.list_quotes, notice_id=notice_id, distributor_id=distributor_id, status=status)

    @r.post("/api/distributor-quotes", status_code=201)
    def add_quote(body: QuoteIn, who=Depends(auth)) -> dict:
        """Log a quote request against a notice. It does not change the bid's status."""
        return call(dist.create_quote, who.name, body.model_dump(exclude_unset=True))

    @r.patch("/api/distributor-quotes/{quote_id}")
    def patch_quote(quote_id: int, body: QuoteIn, who=Depends(auth)) -> dict:
        """Move the status, amount, reference, expiration or notes. Cancel instead of deleting."""
        return call(dist.update_quote, quote_id, body.model_dump(exclude_unset=True))

    @r.delete("/api/distributor-quotes/{quote_id}")
    def refuse_delete_quote(quote_id: int, who=Depends(auth)) -> None:
        raise HTTPException(
            405,
            "Quotes are not deleted. PATCH status to canceled or declined; the row stays on the notice.",
        )

    return r
