"""HTTP side of Waiting on Julio (scanner/actions.py).

Any bot, Julio's owner token and the dashboard session can read and stage items.
Only Julio sets approved, held, skipped or back to pending. A bot marks an
approved item completed after it has done the work. DELETE (Julio) and
POST .../withdraw (a bot, for an item still waiting) archive; nothing is erased.
docs/bots.md and the README have curl examples.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Callable, Optional, Union

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from . import actions, audit
from .record_api import _deliver

ListOrText = Optional[Union[list[str], str]]


class ActionIn(BaseModel):
    """POST: title and summary are required. With external_key, a second POST with
    the same key updates that item instead of adding another."""
    model_config = ConfigDict(extra="forbid")
    external_key: Optional[str] = Field(default=None, description="your own stable id for this item, "
                                        'e.g. "columbus-27-0015-supplier-rfqs"; makes POST safe to repeat')
    notice_id: Optional[str] = Field(default=None, description="the lead it belongs to; leave out for standalone items")
    title: Optional[str] = Field(default=None, description='short label, e.g. "Columbus 27-0015: send 4 supplier RFQs"')
    action_type: Optional[str] = Field(default=None, description=" | ".join(actions.TYPES))
    owner_bot: Optional[str] = Field(default=None, description="who does the work once approved; default you")
    summary: Optional[str] = Field(default=None, description="1-3 lines: what is staged and the yes/no Julio decides")
    recipients: ListOrText = Field(default=None, description="emails or names, a list or one comma-separated string")
    artifact_paths: ListOrText = Field(default=None, description="files that make up the item, as paths on your disk")
    qa_status: Optional[str] = Field(default=None, description=" | ".join(actions.QA) + " (default unverified)")
    qa_note: Optional[str] = Field(default=None, description='e.g. "0 errors / 0 warnings, checked by BidSculper"')
    deadline_at: Optional[datetime] = Field(default=None, description="ISO date-time with offset; sorts soonest first")


class ActionPatch(ActionIn):
    status: Optional[str] = Field(default=None, description="Julio: approved | held | skipped | pending. "
                                  "Bots: completed, only on an approved item, with a note")
    note: Optional[str] = Field(default=None, description="Julio's decision note, or the bot's note on what it sent")
    content_version: Optional[int] = Field(default=None, ge=1, description="the content_version you read; "
                                           "409 if the item changed since")


class NoteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: Optional[str] = None


def make_router(auth: Callable, resolve: Callable[[str], str]) -> APIRouter:
    r = APIRouter(tags=["waiting on julio"])

    def call(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except actions.ActionError as e:
            raise HTTPException(e.status, e.message) from None

    def kind(who) -> str:
        return who.kind

    @r.get("/actions")
    def list_actions(status: Optional[list[str]] = Query(default=None, description="repeat for several"),
                     notice_id: Optional[str] = None, action_type: Optional[str] = None,
                     owner_bot: Optional[str] = None, include_archived: bool = False,
                     limit: int = Query(default=200, ge=1, le=500), offset: int = Query(default=0, ge=0),
                     who=Depends(auth)) -> dict:
        """Items soonest deadline first (no deadline last), newest first within that.
        `pending_count` counts every item waiting on Julio's decision."""
        nid = resolve(notice_id) if notice_id else None
        return call(actions.listing, status=status, notice_id=nid, action_type=action_type,
                    owner_bot=owner_bot, include_archived=include_archived and who.is_owner,
                    limit=limit, offset=offset)

    @r.post("/actions", status_code=201)
    def stage_action(body: ActionIn, response: Response, tasks: BackgroundTasks, who=Depends(auth)) -> dict:
        """Stage an item for Julio. 201 when new; 200 when external_key matched an
        existing item (changed or not). Changing an approved or held item sends it
        back to pending."""
        from .config import settings
        code, out = call(actions.stage, body.model_dump(exclude_unset=True), who.name, kind(who), resolve,
                         settings.display_name)
        response.status_code = code
        tasks.add_task(_deliver)
        return out

    @r.get("/actions/{action_id}")
    def get_action(action_id: int, who=Depends(auth)) -> dict:
        """One item with its full history (who changed what, when)."""
        return call(actions.one, action_id)

    @r.patch("/actions/{action_id}")
    def patch_action(action_id: int, body: ActionPatch, request: Request, tasks: BackgroundTasks,
                     who=Depends(auth)) -> dict:
        """Change content (any caller) or status (see `status`). Content and a status
        go in separate requests."""
        audit.set_before(request, call(actions.one, action_id))
        out = call(actions.change, action_id, body.model_dump(exclude_unset=True), who.name, kind(who),
                   who.is_owner, resolve)
        tasks.add_task(_deliver)
        return out

    @r.delete("/actions/{action_id}")
    def delete_action(action_id: int, request: Request, who=Depends(auth)) -> dict:
        """Julio: archive an item. It leaves every list; the row and history stay."""
        if not who.is_owner:
            raise HTTPException(403, "only Julio can delete; bots use POST /actions/{id}/withdraw")
        audit.set_before(request, call(actions.one, action_id))
        return call(actions.archive, action_id, who.name, kind(who), True)

    @r.post("/actions/{action_id}/withdraw")
    def withdraw_action(action_id: int, body: NoteIn, request: Request, who=Depends(auth)) -> dict:
        """A bot takes back an item still waiting on Julio (pending or held). Archived, not erased."""
        audit.set_before(request, call(actions.one, action_id))
        return call(actions.archive, action_id, who.name, kind(who), who.is_owner, body.note)

    return r
