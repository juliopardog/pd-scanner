"""HTTP side of the shared bid record (scanner/bidrecord.py). docs/bots.md is
the bot-facing guide."""
from __future__ import annotations

from typing import Callable, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from . import audit
from . import bidrecord as rec
from . import needs_login_gate as login_gate
from . import subscriptions as subs
from .config import settings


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
    subject: Optional[str] = Field(default=None, max_length=200,
                                   description="what it is about beyond this notice, so others reuse it: "
                                               "company:<name or UEI> | office:<code> | agency:<name> | "
                                               "contract:<number> | naics:<code>")
    agency_excerpt: Optional[str] = Field(default=None, max_length=4000,
                                          description="text copied from the notice or an attachment, at most "
                                                      "2000 characters; kept apart from summary and always "
                                                      "fenced as untrusted when read")
    question_topic: Optional[str] = Field(default=None, max_length=200,
                                          description="question_for_julio only: login | credentials | "
                                                      "portal_access | download marks it as a login question")
    partner_finder_tried: Optional[str] = Field(default=None, max_length=login_gate.NOTE_MAX,
                                                description="question_for_julio only: what Partner Finder tried; "
                                                            "required when asking for a login, credentials, "
                                                            "portal access or a download")


class AnswerIn(BaseModel):
    answer: str = Field(min_length=1, max_length=4000)


class ProposalIn(BaseModel):
    # "lean_bid" / "lean bid" / "lean-bid" is stored as a bid proposal marked LEAN BID (Dec 24 rule).
    status: Literal["bid", "no_bid", "research", "cancelled", "interested", "lean_bid", "lean bid", "lean-bid"]
    reason: str = Field(min_length=1, max_length=4000)
    notice_version: Optional[int] = Field(default=None, ge=1)          # optional: the version you read


class DecisionIn(BaseModel):
    decision: Literal["accept", "reject"]
    note: Optional[str] = Field(default=None, max_length=1000)


class DecideManyIn(BaseModel):
    decision: Literal["accept", "reject"]
    ids: list[int] = Field(min_length=1, max_length=500)
    note: Optional[str] = Field(default=None, max_length=1000)


class StatusIn(BaseModel):
    status: Literal["bid", "no_bid", "research", "interested", "not_interested", "won", "lost", "not_useful",
                    "cancelled"]
    note: Optional[str] = Field(default=None, max_length=4000)
    approval: Optional[str] = Field(default=None, max_length=200)       # ignored (old approval codes are gone)
    julio_said: Optional[str] = Field(default=None, max_length=1000)   # optional: what Julio told you
    notice_version: Optional[int] = Field(default=None, ge=1)          # optional: the version you read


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


def make_router(auth: Callable, owner: Callable, answerer: Callable,
                canonical: Callable[[str], str]) -> APIRouter:
    r = APIRouter(tags=["shared bid record"])

    def fail(e: Exception):
        if isinstance(e, rec.RecordError):
            raise HTTPException(e.status, e.message) from None
        if isinstance(e, (subs.SubscriptionError, login_gate.LoginGateError)):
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
        from .untrusted import label
        return label(dict(b), rec.BRIEF_UNTRUSTED_FIELDS)

    @r.get("/opportunities/{notice_id}/facts")
    def facts(notice_id: str, include_superseded: bool = False, kind: Optional[str] = None,
              who=Depends(auth)) -> dict:
        nid = canonical(notice_id)
        return {"notice_id": nid, "items": rec.list_facts(nid, include_superseded, kind)}

    @r.post("/opportunities/{notice_id}/facts", status_code=201)
    def add_fact(notice_id: str, body: FactIn, tasks: BackgroundTasks, who=Depends(auth)) -> dict:
        """Add a short fact. To correct one, post a new fact with `supersedes`.
        A bot's login or download question needs `partner_finder_tried` (422 without it)."""
        try:
            tried = login_gate.check(body.kind, body.summary, who.name, is_owner=who.is_owner,
                                     topic=body.question_topic, tried=body.partner_finder_tried)
            row = rec.add_fact(canonical(notice_id), who.name, body.kind, body.summary, body.source_url,
                               body.supersedes, subject=body.subject, agency_excerpt=body.agency_excerpt,
                               partner_finder_tried=tried)
        except Exception as e:
            fail(e)
        tasks.add_task(_deliver)
        return row

    @r.get("/research")
    def research(notice_id: Optional[str] = None,
                 subject: list[str] = Query(default=[], description="repeat for several, at most 10"),
                 kind: Optional[str] = None, include_stale: bool = False,
                 limit: int = Query(default=50, ge=1, le=200),
                 format: Literal["json", "text"] = "json", who=Depends(auth)):
        """Research library: check here before researching. Returns the fresh
        facts on this notice, on other notices that share a subject with it, and
        on any subject you name, with who found them and when. Stale facts
        (amended notice, or outside research older than the age limit) are left
        out and counted in `stale_skipped`; redo those."""
        from . import research as lib
        from .untrusted import label
        try:
            res = lib.lookup(canonical(notice_id) if notice_id else None, subject, kind, include_stale, limit)
        except lib.ResearchError as e:
            raise HTTPException(404 if str(e) == "notice not found" else 422, str(e)) from None
        if format == "text":
            return Response(lib.lookup_text(res), media_type="text/plain; charset=utf-8")
        return label(res, lib.UNTRUSTED_FIELDS)

    @r.post("/facts/{fact_id}/answer")
    def answer(fact_id: int, body: AnswerIn, tasks: BackgroundTasks, who=Depends(answerer)) -> dict:
        """Julio answers a question_for_julio fact, or Geoffrey (SCANNER_BOT_ANSWERERS)
        logs Julio's answer for him: resolved_by is the bot, resolved_on_behalf_of is Julio."""
        try:
            row = rec.answer_question(fact_id, who.name, body.answer,
                                      on_behalf_of=None if who.is_owner else settings.dashboard_user or "julio")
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
        """Suggest bid / no_bid / research / cancelled with a reason. Julio accepts or rejects it."""
        try:
            row = rec.propose_status(canonical(notice_id), who.name, body.status, body.reason,
                                       notice_version=body.notice_version)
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

    @r.post("/status-proposals/decide-many")
    def decide_many(body: DecideManyIn, request: Request, tasks: BackgroundTasks, who=Depends(owner)) -> dict:
        """Julio only: accept or reject a group of proposals (the Needs Julio rundown).
        Each is decided exactly as a single PATCH would be, and each gets its own audit
        row as `PATCH /status-proposals/{proposal_id}`; ones that can't be decided any
        more come back under `skipped` with the reason."""
        try:
            out = rec.decide_many(body.ids, who.name, body.decision == "accept", body.note)
        except Exception as e:
            fail(e)
        rows = out.pop("rows")
        sent = {"decision": body.decision, "note": body.note, "via": "POST /status-proposals/decide-many"}
        for d in out["decided"]:
            audit.write_item(request, event="PATCH /status-proposals/{proposal_id}",
                             path=f"/status-proposals/{d['id']}", notice_id=d["notice_id"], status=200,
                             sent=sent, response=rows[d["id"]])
        for k in out["skipped"]:
            audit.write_item(request, event="PATCH /status-proposals/{proposal_id}",
                             path=f"/status-proposals/{k['id']}", notice_id=k["notice_id"], status=k["code"],
                             sent=sent, response={"detail": k["reason"]}, error=k["reason"])
        tasks.add_task(_deliver)
        return out

    @r.post("/opportunities/{notice_id}/status", status_code=201)
    def set_status(notice_id: str, body: StatusIn, tasks: BackgroundTasks, who=Depends(auth)) -> dict:
        """Set the bid's real status: Julio or any bot (julio_said is optional)."""
        nid = canonical(notice_id)
        out = {"ok": True, "notice_id": nid, "status": body.status}
        try:
            if who.is_owner:
                rec.set_status(nid, body.status, who.name, body.note)
            else:
                rec.set_status_by_bot(nid, body.status, who.name, body.note, julio_said=body.julio_said,
                                      notice_version=body.notice_version)
        except Exception as e:
            fail(e)
        tasks.add_task(_deliver)
        return out

    @r.get("/needs-julio")
    def needs_julio(rundown: bool = False, who=Depends(auth)) -> dict:
        """Everything waiting on Julio: pending status proposals and open questions.
        `rundown=true` adds counts grouped by kind, status, bot and reason, and puts
        the bids that need a real decision first (the dashboard uses this)."""
        return rec.needs_julio(rundown=rundown)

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
