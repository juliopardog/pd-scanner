"""HTTP side of Outreach & Quotes (scanner/outreach.py). Bots (any bot token),
Julio's owner token and the dashboard session can all read and write; every
write is signed with the caller's name. There is no DELETE: contacts change by
PATCH, the email trail is append-only. Nothing here touches the lead's status.
docs/bots.md section 5 is the bot-facing guide."""
from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from . import outreach as out
from .record_api import _deliver


class ContactIn(BaseModel):
    """POST: company, role and status are required. PATCH: send only what
    changes; null clears an optional field."""
    model_config = ConfigDict(extra="forbid")
    company: Optional[str] = Field(default=None, description="company, at most 200 characters")
    contact_name: Optional[str] = None
    email: Optional[str] = None
    role: Optional[str] = Field(default=None, description="Installer | Supplier | Teaming | Buyer (any case)")
    ask: Optional[str] = Field(default=None, description='what we asked for, one line, e.g. "3x Multi-user AutoCAD"')
    status: Optional[str] = Field(default=None, description="Sent | Waiting | Replied | Quoted | Blocked | No-bid | "
                                                            "Selected (any case). The contact's, not the bid's")
    quote_price: Optional[Any] = Field(default=None, description='>= 0; 12500, 12500.5 or "$12,500.50"')
    net_terms: Optional[str] = Field(default=None, description='e.g. "Net 30"')
    flags: Optional[Any] = Field(default=None, description='short labels, e.g. ["Competitor risk", "Not onboarded"]')
    waiting_on: Optional[str] = Field(default=None, description="who has the ball, e.g. \"Scott's formal quote\"")
    next_step: Optional[str] = None
    follow_up: Optional[Any] = Field(
        default=None, validation_alias=AliasChoices("follow_up", "follow_up_date", "follow_up_at"),
        description='"2026-12-15" (that whole day, Eastern) or an ISO date-time with offset')


class MessageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    direction: Optional[str] = Field(default=None, description="outbound (we sent it) | inbound (their reply)")
    summary: Optional[str] = Field(default=None, description="one sentence, at most 500 characters")
    outlook_thread_id: Optional[str] = Field(default=None, description="Outlook conversation / thread id")
    sent_at: Optional[Any] = Field(default=None, description="ISO date-time with offset; default now")


class GateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kill_gate_at: Optional[Any] = Field(
        default=None, validation_alias=AliasChoices("kill_gate_at", "kill_gate"),
        description='ISO date-time with offset, or "2026-12-15" (end of that day, Eastern); null clears it')
    note: Optional[str] = Field(default=None, description="why this is the cut-off, at most 300 characters")


def make_router(auth: Callable, canonical: Callable[[str], str]) -> APIRouter:
    r = APIRouter(tags=["outreach & quotes"])

    def call(fn, *a):
        try:
            return fn(*a)
        except out.OutreachError as e:
            raise HTTPException(e.status, e.message) from None

    @r.get("/opportunities/{notice_id}/outreach")
    def list_outreach(notice_id: str, who=Depends(auth)) -> dict:
        """Every contact on this bid (oldest first), each with its email trail
        (`messages`, oldest first), the explicit kill gate and the summary."""
        return call(out.for_notice, canonical(notice_id))

    @r.post("/opportunities/{notice_id}/outreach", status_code=201)
    def add_contact(notice_id: str, body: ContactIn, tasks: BackgroundTasks, who=Depends(auth)) -> dict:
        row = call(out.create_contact, canonical(notice_id), who.name, body.model_dump(exclude_unset=True))
        tasks.add_task(_deliver)
        return row

    @r.get("/opportunities/{notice_id}/outreach/summary")
    def outreach_summary(notice_id: str, who=Depends(auth)) -> dict:
        """The "Waiting on / kill gate" summary: `line`, quotes in / asked,
        blocked, who has the ball, next deadline (overdue flagged)."""
        nid = canonical(notice_id)
        return {"notice_id": nid, **call(out.for_notice, nid)["summary"]}

    @r.put("/opportunities/{notice_id}/outreach/gate")
    def set_gate(notice_id: str, body: GateIn, tasks: BackgroundTasks, who=Depends(auth)) -> dict:
        """Set the explicit kill gate (and note). Replaces both; null clears."""
        nid = canonical(notice_id)
        gate = call(out.set_gate, nid, who.name, body.kill_gate_at, body.note)
        tasks.add_task(_deliver)
        return {"notice_id": nid, "gate": gate, "summary": call(out.for_notice, nid)["summary"]}

    @r.get("/opportunities/{notice_id}/outreach/{contact_id:int}")
    def get_contact(notice_id: str, contact_id: int, who=Depends(auth)) -> dict:
        return call(out.get_contact, canonical(notice_id), contact_id)

    @r.patch("/opportunities/{notice_id}/outreach/{contact_id:int}")
    def patch_contact(notice_id: str, contact_id: int, body: ContactIn, tasks: BackgroundTasks,
                      who=Depends(auth)) -> dict:
        """Change any field; send only what changes. Never changes the bid's status."""
        row = call(out.update_contact, canonical(notice_id), contact_id, who.name,
                   body.model_dump(exclude_unset=True))
        tasks.add_task(_deliver)
        return row

    @r.get("/opportunities/{notice_id}/outreach/{contact_id:int}/messages")
    def messages(notice_id: str, contact_id: int, who=Depends(auth)) -> dict:
        """The email trail with this contact, oldest first (ties by id)."""
        return {"contact_id": contact_id, "items": call(out.list_messages, canonical(notice_id), contact_id)}

    @r.post("/opportunities/{notice_id}/outreach/{contact_id:int}/messages", status_code=201)
    def add_message(notice_id: str, contact_id: int, body: MessageIn, tasks: BackgroundTasks,
                    who=Depends(auth)) -> dict:
        """Log one email: direction, one-sentence summary, Outlook thread id."""
        row = call(out.add_message, canonical(notice_id), contact_id, who.name, body.model_dump(exclude_unset=True))
        tasks.add_task(_deliver)
        return row

    return r
