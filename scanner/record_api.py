"""HTTP side of the shared bid record (scanner/bidrecord.py). docs/bots.md is
the bot-facing guide."""
from __future__ import annotations

from typing import Callable, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, Field

from . import bidrecord as rec
from . import subscriptions as subs


def _deliver() -> None:
    try:
        subs.deliver_pending()
    except Exception:   # the worker retries
        pass


class FactIn(BaseModel):
    kind: str = Field(description="award_history | awards_check | scope | requirement | risk | price | "
                                  "partner | competitor | status_note | question_for_julio | history | other")
    summary: str = Field(max_length=4000, description=f"distilled, at most {rec.SUMMARY_MAX} characters")
    source_url: Optional[str] = Field(default=None, max_length=2000)
    supersedes: Optional[int] = Field(default=None, description="id of the fact this replaces (kept, marked superseded)")


class AnswerIn(BaseModel):
    answer: str = Field(min_length=1, max_length=4000)


class ProposalIn(BaseModel):
    status: Literal["bid", "no_bid", "research"]
    reason: str = Field(min_length=1, max_length=4000)


class DecisionIn(BaseModel):
    decision: Literal["accept", "reject"]
    note: Optional[str] = Field(default=None, max_length=1000)


class StatusIn(BaseModel):
    status: Literal["bid", "no_bid", "research", "interested", "not_interested", "won", "lost", "not_useful"]
    note: Optional[str] = Field(default=None, max_length=4000)
    approval: Optional[str] = Field(default=None, max_length=200)       # bots: Julio's one-time code
    julio_said: Optional[str] = Field(default=None, max_length=1000)   # bots: what Julio told you (context)


class ApprovalIn(BaseModel):
    label: Literal["bid", "no_bid", "research", "interested", "not_interested", "won", "lost", "not_useful"]
    ttl_minutes: Optional[int] = Field(default=None, ge=1, le=24 * 60,
                                       description="default SCANNER_APPROVAL_TTL_MINUTES (60)")


class SubscriptionIn(BaseModel):
    url: str = Field(max_length=2000)
    events: list[str]
    kinds: Optional[list[str]] = None
    # Your webhook endpoint's own secret (16-256 printable ASCII, no spaces).
    # Omit it and the scanner makes one and shows it once. Checked in
    # subscriptions.subscribe so a refusal never echoes the value back.
    secret: Optional[str] = None
    send_bearer: bool = Field(default=False, description="also send Authorization: Bearer <secret> (opt-in)")


class SubscriptionPatch(BaseModel):
    active: bool


def make_router(auth: Callable, owner: Callable, canonical: Callable[[str], str]) -> APIRouter:
    r = APIRouter(tags=["shared bid record"])

    def fail(e: Exception):
        if isinstance(e, rec.RecordError):
            raise HTTPException(e.status, e.message) from None
        if isinstance(e, subs.SubscriptionError):
            raise HTTPException(422, str(e)) from None
        raise e

    @r.get("/whoami")
    def whoami(who=Depends(auth)) -> dict:
        return {"name": who.name, "role": "owner" if who.is_owner else "bot"}

    @r.get("/opportunities/{notice_id}/brief")
    def brief(notice_id: str, response: Response, format: Literal["json", "text"] = "json",
              if_none_match: Optional[str] = Header(default=None), who=Depends(auth)):
        """About one page per bid: core notice fields, Julio's status, pending
        proposals, open questions and the latest fact of each kind. Send the
        ETag back as If-None-Match: unchanged → 304 with no body."""
        try:
            b = rec.build_brief(canonical(notice_id))
        except Exception as e:
            fail(e)
        etag = f'"{b["brief_version"]}"'
        if if_none_match and if_none_match.strip() == etag:
            return Response(status_code=304, headers={"ETag": etag})
        if format == "text":
            return Response(rec.brief_text(b), media_type="text/plain; charset=utf-8", headers={"ETag": etag})
        response.headers["ETag"] = etag
        return b

    @r.get("/opportunities/{notice_id}/facts")
    def facts(notice_id: str, include_superseded: bool = False, kind: Optional[str] = None,
              who=Depends(auth)) -> dict:
        nid = canonical(notice_id)
        return {"notice_id": nid, "items": rec.list_facts(nid, include_superseded, kind)}

    @r.post("/opportunities/{notice_id}/facts", status_code=201)
    def add_fact(notice_id: str, body: FactIn, tasks: BackgroundTasks, who=Depends(auth)) -> dict:
        """Add a short fact. To correct one, post a new fact with `supersedes`."""
        try:
            row = rec.add_fact(canonical(notice_id), who.name, body.kind, body.summary, body.source_url,
                               body.supersedes)
        except Exception as e:
            fail(e)
        tasks.add_task(_deliver)
        return row

    @r.post("/facts/{fact_id}/answer")
    def answer(fact_id: int, body: AnswerIn, tasks: BackgroundTasks, who=Depends(owner)) -> dict:
        """Julio answers a question_for_julio fact."""
        try:
            row = rec.answer_question(fact_id, who.name, body.answer)
        except Exception as e:
            fail(e)
        tasks.add_task(_deliver)
        return row

    @r.get("/opportunities/{notice_id}/status-proposals")
    def proposals_for(notice_id: str, state: Optional[str] = None, who=Depends(auth)) -> dict:
        nid = canonical(notice_id)
        return {"notice_id": nid, "items": rec.list_proposals(nid, state)}

    @r.post("/opportunities/{notice_id}/status-proposals", status_code=201)
    def propose(notice_id: str, body: ProposalIn, tasks: BackgroundTasks, who=Depends(auth)) -> dict:
        """Suggest bid / no_bid / research with a reason. Julio accepts or rejects it."""
        try:
            row = rec.propose_status(canonical(notice_id), who.name, body.status, body.reason)
        except Exception as e:
            fail(e)
        tasks.add_task(_deliver)
        return row

    @r.get("/status-proposals")
    def proposals(state: Optional[str] = Query(default="pending"), who=Depends(auth)) -> dict:
        return {"items": rec.list_proposals(None, state or None)}

    @r.patch("/status-proposals/{proposal_id}")
    def decide(proposal_id: int, body: DecisionIn, tasks: BackgroundTasks, who=Depends(owner)) -> dict:
        """Julio only: accept (it becomes the bid's status) or reject."""
        try:
            row = rec.decide_proposal(proposal_id, who.name, body.decision == "accept", body.note)
        except Exception as e:
            fail(e)
        tasks.add_task(_deliver)
        return row

    @r.post("/opportunities/{notice_id}/status", status_code=201)
    def set_status(notice_id: str, body: StatusIn, tasks: BackgroundTasks, who=Depends(auth)) -> dict:
        """Set the bid's real status: Julio, or a bot with his one-time approval code
        for this notice and status (`approval`)."""
        nid = canonical(notice_id)
        out = {"ok": True, "notice_id": nid, "status": body.status}
        try:
            if who.is_owner:
                rec.set_status(nid, body.status, who.name, body.note)
            else:
                out |= rec.set_status_for_julio(nid, body.status, who.name, body.approval, body.julio_said,
                                                body.note)
        except Exception as e:
            fail(e)
        tasks.add_task(_deliver)
        return out

    @r.post("/opportunities/{notice_id}/status-approvals", status_code=201)
    def mint_approval(notice_id: str, body: ApprovalIn, who=Depends(owner)) -> dict:
        """Julio only: a one-time code that lets a bot set exactly this status on
        exactly this notice, until it expires. Give the `code` to the bot."""
        from . import approvals
        try:
            row = approvals.mint(canonical(notice_id), body.label, who.name, body.ttl_minutes)
        except Exception as e:
            fail(e)
        row["how"] = ("Give this code to the bot. It works once, for this lead and status only, "
                      f"until {row['expires_at']}.")
        return row

    @r.get("/opportunities/{notice_id}/status-approvals")
    def list_approvals(notice_id: str, who=Depends(owner)) -> dict:
        """Julio only: codes minted for this notice and who used them (codes not shown)."""
        from . import approvals
        nid = canonical(notice_id)
        return {"notice_id": nid, "items": approvals.list_for(nid)}

    @r.get("/needs-julio")
    def needs_julio(who=Depends(auth)) -> dict:
        """Everything waiting on Julio: pending status proposals and open questions."""
        return rec.needs_julio()

    @r.post("/subscriptions", status_code=201)
    def subscribe(body: SubscriptionIn, who=Depends(auth)) -> dict:
        """Wake this bot only for these events (and fact kinds). Send your endpoint's
        own `secret`, or omit it and use the generated one (shown once)."""
        try:
            return subs.subscribe(who.name, body.url, body.events, body.kinds, body.secret, body.send_bearer)
        except Exception as e:
            fail(e)

    @r.get("/subscriptions")
    def list_subscriptions(who=Depends(auth)) -> dict:
        return {"events": list(subs.EVENTS), "kinds": list(rec.FACT_KINDS),
                "items": subs.list_subs(None if who.is_owner else who.name)}

    @r.patch("/subscriptions/{sub_id}")
    def pause(sub_id: int, body: SubscriptionPatch, who=Depends(auth)) -> dict:
        if not subs.set_active(sub_id, body.active, None if who.is_owner else who.name):
            raise HTTPException(404, "subscription not found")
        return {"ok": True, "id": sub_id, "active": body.active}

    return r
