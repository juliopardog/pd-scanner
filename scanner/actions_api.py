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
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from . import action_files, actions, audit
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


class ApproveManyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ids: list[int] = Field(min_length=1, max_length=500, description="action ids from GET /actions/bulk")
    note: Optional[str] = Field(default=None, max_length=2000)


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

    @r.get("/actions/bulk")
    def bulk_rundown(who=Depends(auth)) -> dict:
        """What Approve these and Clear the no-bid ones would do now (Dec 23):
        `approvable_ids` pass every check, `dead_ids` are on no-bid, rejected or
        past-due leads, `left_for_you` counts the rest by reason."""
        from . import approvals_bulk
        return approvals_bulk.rundown()

    @r.post("/actions/approve-many")
    def approve_many(body: ApproveManyIn, request: Request, tasks: BackgroundTasks, who=Depends(auth)) -> dict:
        """Julio only: approve a group. Each item is checked again (pending, recipient
        email, not past due, QA checked, lead not dead) and approved exactly as a single
        Approve would be, with its own audit row; the rest come back under `skipped`."""
        if not who.is_owner:
            raise HTTPException(403, "only Julio can approve")
        from . import approvals_bulk
        out = approvals_bulk.approve_many(body.ids, who.name, kind(who), body.note)
        rows = out.pop("rows")
        sent = {"status": "approved", "note": body.note, "via": "POST /actions/approve-many"}
        for d in out["decided"]:
            audit.write_item(request, event="PATCH /actions/{action_id}", path=f"/actions/{d['id']}",
                             notice_id=d["notice_id"], status=200, sent=sent, response=rows[d["id"]])
        for k in out["skipped"]:
            audit.write_item(request, event="PATCH /actions/{action_id}", path=f"/actions/{k['id']}",
                             notice_id=k["notice_id"], status=k["code"], sent=sent,
                             response={"detail": k["reason"]}, error=k["reason"])
        tasks.add_task(_deliver)
        return out

    @r.post("/actions/clear-dead")
    def clear_dead(request: Request, who=Depends(auth)) -> dict:
        """Julio only: archive, unsent, every pending item on a lead that is marked
        no-bid, rejected by the scanner or past due. Each keeps its history."""
        if not who.is_owner:
            raise HTTPException(403, "only Julio can clear items; bots use POST /actions/{id}/withdraw")
        from . import approvals_bulk
        out = approvals_bulk.clear_dead(who.name, kind(who), True)
        sent = {"via": "POST /actions/clear-dead"}
        for d in out["cleared"]:
            audit.write_item(request, event="DELETE /actions/{action_id}", path=f"/actions/{d['id']}",
                             notice_id=d["notice_id"], status=200, sent=sent, response={"note": d["reason"]})
        return out

    @r.get("/actions/{action_id}")
    def get_action(action_id: int, who=Depends(auth)) -> dict:
        """One item with its full history (who changed what, when) and its files."""
        out = call(actions.one, action_id)
        out["files"] = call(action_files.listing, action_id)
        return out

    @r.put("/actions/{action_id}/files", status_code=201)
    async def upload_file(action_id: int, request: Request, tasks: BackgroundTasks,
                          filename: str = Query(min_length=1, max_length=255,
                                                description="the file's name, e.g. RFQ-Columbus.pdf"),
                          who=Depends(auth)) -> dict:
        """Upload one file behind an item: the raw bytes as the request body
        (curl --data-binary @file), the name in ?filename=. At most 20 MB and
        20 files per item. An approved or held item goes back to pending."""
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > action_files.MAX_BYTES:
            raise HTTPException(413, f"Files are limited to {action_files.MAX_BYTES // (1024 * 1024)} MB.")
        chunks, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > action_files.MAX_BYTES:
                raise HTTPException(413, f"Files are limited to {action_files.MAX_BYTES // (1024 * 1024)} MB.")
            chunks.append(chunk)
        out = call(action_files.upload, action_id, filename, b"".join(chunks),
                   request.headers.get("content-type"), who.name, kind(who))
        tasks.add_task(_deliver)
        return out

    @r.get("/actions/{action_id}/files")
    def list_files(action_id: int, include_archived: bool = False, who=Depends(auth)) -> dict:
        return {"items": call(action_files.listing, action_id, include_archived)}

    @r.get("/actions/{action_id}/files/{file_id}")
    def get_file(action_id: int, file_id: int, inline: bool = False, who=Depends(auth)):
        """Download a file. inline=1 opens PDFs, plain text, CSV and pictures in
        the browser (sandboxed); every other type always downloads."""
        info, path = call(action_files.open_file, action_id, file_id)
        show = inline and info.get("preview") is not None
        ct = info["content_type"] if show else "application/octet-stream"
        if show and info["preview"] == "text":
            ct += "; charset=utf-8"
        resp = FileResponse(path, media_type=ct, filename=info["filename"] or "file",
                            content_disposition_type="inline" if show else "attachment")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        if show and info["preview"] == "pdf":
            # browsers' PDF viewers refuse to render under a sandbox; the type
            # was checked from the bytes, and nothing else may load
            resp.headers["Content-Security-Policy"] = "default-src 'none'; object-src 'self'; frame-ancestors 'none'"
        else:   # a sandboxed page runs no script
            resp.headers["Content-Security-Policy"] = "sandbox; default-src 'none'; img-src 'self'"
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @r.delete("/actions/{action_id}/files/{file_id}")
    def remove_file(action_id: int, file_id: int, tasks: BackgroundTasks, who=Depends(auth)) -> dict:
        """Archive a file (Julio, or the bot that uploaded it). Nothing is erased."""
        out = call(action_files.archive, action_id, file_id, who.name, kind(who), who.is_owner)
        tasks.add_task(_deliver)
        return out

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
