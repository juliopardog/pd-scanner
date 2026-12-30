"""Blockers and drafts, one row each, hung off the contract's notice id (Dec 26).

Before this, a contract's blockers and drafts were free text in the work record,
so the dashboard and the bots matched them by title. Now each one is a row with
a lead it must belong to:

- a blocker has an owner (who clears it) and is open until someone clears it;
- a draft is an email or question a bot wrote for the contract. A bot marks it
  `ready` only when it has everything it needs. Once a day the scanner puts the
  ready ones into the drafts folder of Pardo's business mailbox
  (scanner/mailbox_drafts.py). Nothing here or there sends an email.

Every change writes a contract_item_history row, so earlier text is never lost.
The work record's free-text `blocking` and `drafted` fields stay as they were.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, insert, select, update
from sqlalchemy.exc import IntegrityError

from .db import (
    as_utc, contract_blockers, contract_drafts, contract_item_history, engine, inbound_emails, opportunities, utcnow,
)

# Dec 30: thanks | receipt | fact_on_file | co_question are the small replies a bot may
# send without Julio's OK (scanner/send_lane.py); rfi_answer always goes to Julio.
KINDS = ("email", "question", "follow_up", "thanks", "receipt", "fact_on_file", "co_question", "rfi_answer")
# Dec 30: approved | sending | sent | send_failed belong to one-approval sending
# (scanner/send_approve.py). The 4 AM drop still takes only `ready`.
# small_reply = waiting to go out without approval (scanner/send_lane.py).
STATES = ("draft", "ready", "in_mailbox", "skipped", "approved", "small_reply", "sending", "sent", "send_failed")
QUEUED_STATES = ("approved", "small_reply")
EDITABLE_STATES = ("draft", "ready", "send_failed") + QUEUED_STATES
DRAFT_FIELDS = ("kind", "for_person", "to_addrs", "cc_addrs", "subject", "body", "not_before",
                "reply_to_message_id", "gmail_thread_id", "attachment_ids")
# What the email says or who gets it: changing one clears an approval to send.
CONTENT_FIELDS = ("for_person", "to_addrs", "cc_addrs", "subject", "body", "reply_to_message_id",
                  "gmail_thread_id", "attachment_ids")
EMAIL = re.compile(r"^[^@\s<>,;\"']+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
# "[price]", "[contact name]": a gap the bot meant to fill in. A draft with one isn't ready.
PLACEHOLDER = re.compile(r"\[[^\]\n]{1,40}\]")


class ItemError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def _iso(dt: Optional[datetime]) -> Optional[str]:
    dt = as_utc(dt)
    return dt.isoformat() if dt else None


def _text(v: Any, field: str, limit: int, required: bool = False) -> Optional[str]:
    if v is None or (isinstance(v, str) and not v.strip()):
        if required:
            raise ItemError(422, f"{field} is required")
        return None
    if not isinstance(v, str):
        raise ItemError(422, f"{field} must be text")
    v = v.strip()
    if len(v) > limit:
        raise ItemError(422, f"{field}: at most {limit} characters")
    return v


def _addrs(v: Any, field: str) -> list[str]:
    if v in (None, "", []):
        return []
    if isinstance(v, str):
        v = [p for p in re.split(r"[,;]", v)]
    if not isinstance(v, list) or len(v) > 20:
        raise ItemError(422, f"{field}: a list of up to 20 email addresses")
    out = []
    for a in v:
        a = str(a).strip()
        if not a:
            continue
        if not EMAIL.match(a) or len(a) > 254:
            raise ItemError(422, f"{field}: {a!r} is not an email address")
        out.append(a)
    return out


def _when(v: Any) -> Optional[datetime]:
    if v in (None, ""):
        return None
    if isinstance(v, datetime):
        dt = v
    else:
        try:
            dt = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
        except ValueError:
            raise ItemError(422, "not_before: an ISO date-time, e.g. 2027-01-04T09:00:00-05:00") from None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _lead(conn, notice_id: str) -> None:
    if conn.execute(select(opportunities.c.notice_id)
                    .where(opportunities.c.notice_id == notice_id)).first() is None:
        raise ItemError(404, "notice not found")


def _log(conn, item: str, item_id: int, notice_id: str, field: str, old, new, who: str, now) -> None:
    def s(v):
        if v is None:
            return None
        if isinstance(v, list):
            return ", ".join(str(x) for x in v)      # addresses, or attachment ids
        if isinstance(v, datetime):
            return _iso(v)
        return str(v)
    conn.execute(insert(contract_item_history).values(
        item=item, item_id=item_id, notice_id=notice_id, field=field, old_value=s(old), new_value=s(new),
        changed_by=who, changed_at=now))


# ---- blockers ----

def _blocker_out(r) -> dict:
    d = dict(r._mapping)
    for k in ("raised_at", "cleared_at"):
        d[k] = _iso(d[k])
    d["open"] = d["cleared_at"] is None
    return d


def blockers(notice_id: str, include_cleared: bool = False) -> list[dict]:
    with engine.connect() as conn:
        q = select(contract_blockers).where(contract_blockers.c.notice_id == notice_id)
        if not include_cleared:
            q = q.where(contract_blockers.c.cleared_at.is_(None))
        return [_blocker_out(r) for r in conn.execute(q.order_by(contract_blockers.c.id))]


def add_blocker(notice_id: str, text: Any, owner: Any, who: str) -> dict:
    text, owner = _text(text, "text", 300, required=True), _text(owner, "owner", 120)
    now = utcnow()
    with engine.begin() as conn:
        _lead(conn, notice_id)
        same = conn.execute(select(contract_blockers).where(
            contract_blockers.c.notice_id == notice_id, contract_blockers.c.cleared_at.is_(None),
            contract_blockers.c.text == text)).first()
        if same is not None:                    # posting the same open blocker twice is a no-op
            return _blocker_out(same)
        bid = conn.execute(insert(contract_blockers).values(
            notice_id=notice_id, text=text, owner=owner, raised_by=who, raised_at=now)).inserted_primary_key[0]
        _log(conn, "blocker", bid, notice_id, "text", None, text, who, now)
        if owner:
            _log(conn, "blocker", bid, notice_id, "owner", None, owner, who, now)
        return _blocker_out(conn.execute(select(contract_blockers).where(contract_blockers.c.id == bid)).one())


def clear_blocker(blocker_id: int, note: Any, who: str) -> dict:
    note = _text(note, "note", 300)
    now = utcnow()
    with engine.begin() as conn:
        row = conn.execute(select(contract_blockers).where(contract_blockers.c.id == blocker_id)).first()
        if row is None:
            raise ItemError(404, "blocker not found")
        if row.cleared_at is None:
            conn.execute(update(contract_blockers).where(contract_blockers.c.id == blocker_id)
                         .values(cleared_at=now, cleared_by=who, cleared_note=note))
            _log(conn, "blocker", blocker_id, row.notice_id, "cleared", None, note or "cleared", who, now)
        return _blocker_out(conn.execute(select(contract_blockers).where(contract_blockers.c.id == blocker_id)).one())


# ---- drafts ----

def _draft_out(r) -> dict:
    d = dict(r._mapping)
    for k in ("not_before", "put_in_mailbox_at", "created_at", "updated_at", "ready_at", "lane_checked_at"):
        d[k] = _iso(d[k])
    d["to_addrs"], d["cc_addrs"] = d["to_addrs"] or [], d["cc_addrs"] or []
    d["attachment_ids"] = d.get("attachment_ids") or []
    d["lane_reasons"] = d.get("lane_reasons") or []
    from .config import settings
    d["for_person"] = d.get("for_person") or settings.drafts_default_person
    return d


def drafts(notice_id: str) -> list[dict]:
    with engine.connect() as conn:
        return [_draft_out(r) for r in conn.execute(
            select(contract_drafts).where(contract_drafts.c.notice_id == notice_id).order_by(contract_drafts.c.id))]


def draft_counts(conn, notice_id: str) -> dict:
    out = {s: 0 for s in STATES}
    for (state,) in conn.execute(select(contract_drafts.c.state).where(contract_drafts.c.notice_id == notice_id)):
        out[state] = out.get(state, 0) + 1
    return out


def _clean_draft(data: dict, creating: bool) -> dict:
    bad = set(data) - set(DRAFT_FIELDS) - {"external_key", "ready"}
    if bad:
        raise ItemError(422, f"not editable here: {', '.join(sorted(bad))}. Send only: {', '.join(DRAFT_FIELDS)}")
    out: dict = {}
    if "kind" in data or creating:
        kind = (data.get("kind") or "email").strip().lower().replace("-", "_").replace(" ", "_")
        if kind not in KINDS:
            raise ItemError(422, f"kind must be one of {', '.join(KINDS)}")
        out["kind"] = kind
    if "for_person" in data:
        out["for_person"] = _person(data["for_person"])
    if "to_addrs" in data:
        out["to_addrs"] = _addrs(data["to_addrs"], "to_addrs")
    if "cc_addrs" in data:
        out["cc_addrs"] = _addrs(data["cc_addrs"], "cc_addrs")
    if "subject" in data:
        out["subject"] = _text(data["subject"], "subject", 300)
    if "body" in data:
        out["body"] = _text(data["body"], "body", 20000)
    if "not_before" in data:
        out["not_before"] = _when(data["not_before"])
    if "reply_to_message_id" in data:
        v = _text(data["reply_to_message_id"], "reply_to_message_id", 998)
        if v and not re.fullmatch(r"<[^<>\s]+@[^<>\s]+>", v):
            raise ItemError(422, "reply_to_message_id: the Message-ID header of the email it answers, "
                                 "like <abc123@mail.gmail.com>")
        out["reply_to_message_id"] = v
    if "gmail_thread_id" in data:
        v = _text(data["gmail_thread_id"], "gmail_thread_id", 64)
        if v and not re.fullmatch(r"[0-9a-fA-F]{6,64}", v):
            raise ItemError(422, "gmail_thread_id: the Gmail thread id (hex), as Gmail gives it")
        out["gmail_thread_id"] = v
    if "attachment_ids" in data:
        v = data["attachment_ids"] or []
        if not isinstance(v, list) or len(v) > 10 or not all(isinstance(i, int) and not isinstance(i, bool)
                                                              for i in v):
            raise ItemError(422, "attachment_ids: up to 10 action file ids on this contract")
        out["attachment_ids"] = list(dict.fromkeys(v))
    return out


def _person(v: Any) -> Optional[str]:
    """Who a draft is for. Empty means the default (Julio). Only someone with a Pardo
    mailbox on the list (SCANNER_DRAFT_MAILBOXES) can be named, so no draft is ever
    for a mailbox nobody set up."""
    v = _text(v, "for_person", 64)
    if v is None:
        return None
    from .mailbox_drafts import people
    from .config import settings
    known = set(people()) | {settings.drafts_default_person}
    v = v.lower()
    if v not in known:
        raise ItemError(422, f"for_person must be one of: {', '.join(sorted(known))} (or leave it out for "
                             f"{settings.drafts_default_person})")
    return v


def _ready_check(conn, notice_id: str, d: dict) -> Optional[str]:
    """The old gaps, then the full check (scanner/send_rules.py)."""
    from .send_rules import ready_problem
    return ready_problem(conn, notice_id, d, _not_ready_because(d))


def _remember_refusal(draft_id: int, why: str) -> None:
    """A refused `ready` leaves the draft as it was, with the reason shown on it."""
    with engine.begin() as conn:
        conn.execute(update(contract_drafts).where(contract_drafts.c.id == draft_id)
                     .values(needs_work=why[:500]))


def _not_ready_because(d: dict) -> Optional[str]:
    if not d.get("to_addrs"):
        return "it has no To address"
    if not d.get("subject"):
        return "it has no subject"
    if not d.get("body"):
        return "it has no body"
    gap = PLACEHOLDER.search(f"{d.get('subject') or ''}\n{d.get('body') or ''}")
    if gap:
        return f"it still has a gap to fill in: {gap.group(0)}"
    return None


def add_draft(notice_id: str, data: dict, who: str) -> dict:
    vals = _clean_draft(data, creating=True)
    key = _text(data.get("external_key"), "external_key", 200)
    ready = bool(data.get("ready"))
    now = utcnow()
    try:
        with engine.begin() as conn:
            _lead(conn, notice_id)
            if key:
                old = conn.execute(select(contract_drafts).where(contract_drafts.c.external_key == key)).first()
                if old is not None:
                    if old.notice_id != notice_id:
                        raise ItemError(409, "external_key is already used by a draft on another contract")
                    return _draft_out(old)
            if ready:
                why = _ready_check(conn, notice_id, {**vals, "notice_id": notice_id})
                if why:
                    raise ItemError(422, f"can't mark it ready: {why}")
            did = conn.execute(insert(contract_drafts).values(
                notice_id=notice_id, external_key=key, state="ready" if ready else "draft",
                to_addrs=vals.get("to_addrs", []), cc_addrs=vals.get("cc_addrs", []),
                kind=vals["kind"], for_person=vals.get("for_person"), subject=vals.get("subject"), body=vals.get("body"),
                not_before=vals.get("not_before"), reply_to_message_id=vals.get("reply_to_message_id"),
                gmail_thread_id=vals.get("gmail_thread_id"), attachment_ids=vals.get("attachment_ids") or None,
                content_by=who, ready_by=who if ready else None, ready_at=now if ready else None,
                created_by=who, created_at=now, updated_by=who,
                updated_at=now)).inserted_primary_key[0]
            _log(conn, "draft", did, notice_id, "state", None, "ready" if ready else "draft", who, now)
            return _draft_out(conn.execute(select(contract_drafts).where(contract_drafts.c.id == did)).one())
    except IntegrityError:
        # two posts with one external_key at the same moment: the other one won
        with engine.connect() as conn:
            old = conn.execute(select(contract_drafts).where(contract_drafts.c.external_key == key)).first()
        if old is None:
            raise
        return _draft_out(old)


def edit_draft(draft_id: int, data: dict, who: str) -> dict:
    """Change a draft's fields, mark it ready (`ready: true`), back to draft
    (`ready: false`) or skip it (`state: skipped`, via skip_draft)."""
    vals = _clean_draft({k: v for k, v in data.items() if k != "external_key"}, creating=False)
    now = utcnow()
    with engine.begin() as conn:
        row = conn.execute(select(contract_drafts).where(contract_drafts.c.id == draft_id).with_for_update()).first()
        if row is None:
            raise ItemError(404, "draft not found")
        cur = dict(row._mapping)
        if cur["state"] not in EDITABLE_STATES:
            raise ItemError(409, f"this draft is {cur['state'].replace('_', ' ')}; change it there, not here"
                            if cur["state"] == "in_mailbox" else f"this draft is {cur['state'].replace('_', ' ')}")
        diff = {k: v for k, v in vals.items() if cur.get(k) != v and not (k == "not_before" and as_utc(cur.get(k)) == v)
                and not (k == "attachment_ids" and (cur.get(k) or []) == v)}
        content = any(k in CONTENT_FIELDS for k in diff)
        # Any change to what the email says or who gets it clears an approval to send;
        # so does taking it back to draft. It goes back to ready if it still passes.
        state = cur["state"]
        if "ready" in data:
            state = ("draft" if not data["ready"] else
                     state if state in QUEUED_STATES and not content else "ready")
        elif content and state in QUEUED_STATES + ("send_failed",):
            state = "ready"
        refused = None
        if state == "ready" and (content or cur["state"] != "ready"):
            refused = _ready_check(conn, cur["notice_id"], {**cur, **diff})
        if not refused:
            if cur["state"] in QUEUED_STATES and state != cur["state"]:
                from .send_approve import clear_approval
                clear_approval(conn, draft_id, who, "edit" if content else "back to draft", now)
            if state != cur["state"]:
                diff["state"] = state
            extra: dict = {}
            if content:
                extra.update(content_by=who, lane_reasons=None, lane_checked_at=None)
            if state == "ready" and (content or cur["state"] != "ready"):
                extra.update(ready_by=who, ready_at=now, needs_work=None)
            if diff:
                conn.execute(update(contract_drafts).where(contract_drafts.c.id == draft_id)
                             .values(updated_by=who, updated_at=now, mailbox_error=None, **extra, **diff))
                for k, v in diff.items():
                    _log(conn, "draft", draft_id, cur["notice_id"], k, cur.get(k), v, who, now)
            out = _draft_out(conn.execute(select(contract_drafts).where(contract_drafts.c.id == draft_id)).one())
    if refused:
        _remember_refusal(draft_id, refused)
        raise ItemError(422, f"can't mark it ready: {refused}")
    out["changed"] = sorted(diff)
    return out


def skip_draft(draft_id: int, who: str) -> dict:
    now = utcnow()
    with engine.begin() as conn:
        row = conn.execute(select(contract_drafts).where(contract_drafts.c.id == draft_id).with_for_update()).first()
        if row is None:
            raise ItemError(404, "draft not found")
        if row.state == "in_mailbox":
            raise ItemError(409, "this draft is already in the mailbox; delete it there")
        if row.state in ("sending", "sent"):
            raise ItemError(409, f"this draft is {row.state}; it can't be skipped")
        if row.state in QUEUED_STATES:
            from .send_approve import clear_approval
            clear_approval(conn, draft_id, who, "skipped", now)
        if row.state != "skipped":
            conn.execute(update(contract_drafts).where(contract_drafts.c.id == draft_id)
                         .values(state="skipped", updated_by=who, updated_at=now))
            _log(conn, "draft", draft_id, row.notice_id, "state", row.state, "skipped", who, now)
        return _draft_out(conn.execute(select(contract_drafts).where(contract_drafts.c.id == draft_id)).one())


def move_on_merge(conn, dup_id: str, canonical_id: str) -> None:
    """scanner/merge.py: a merged duplicate's blockers, drafts and their history
    move to the lead that stays. An open blocker the canonical lead already has
    (same text) is cleared on the duplicate instead of doubled."""
    for b in conn.execute(select(contract_blockers).where(contract_blockers.c.notice_id == dup_id,
                                                          contract_blockers.c.cleared_at.is_(None))).all():
        twin = conn.execute(select(contract_blockers.c.id).where(
            contract_blockers.c.notice_id == canonical_id, contract_blockers.c.cleared_at.is_(None),
            contract_blockers.c.text == b.text)).first()
        if twin is not None:
            conn.execute(update(contract_blockers).where(contract_blockers.c.id == b.id).values(
                cleared_at=utcnow(), cleared_by="merge", cleared_note="same blocker on the lead it merged into"))
    for t in (contract_blockers, contract_drafts, contract_item_history, inbound_emails):
        conn.execute(update(t).where(t.c.notice_id == dup_id).values(notice_id=canonical_id))


# ---- HTTP ----

class BlockerIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(max_length=300, description="what's blocking it, one line")
    owner: Optional[str] = Field(default=None, max_length=120, description="who clears it: Julio, Geoffrey, Kori")


class ClearIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: Optional[str] = Field(default=None, max_length=300, description="how it cleared")


class DraftIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Optional[str] = Field(default=None, description="email | question | follow_up | thanks | receipt | "
                                                          "fact_on_file | co_question | rfi_answer")
    for_person: Optional[str] = Field(default=None, max_length=64,
                                      description="whose mailbox it goes to; leave it out for Julio")
    to_addrs: Optional[list[str]] = None
    cc_addrs: Optional[list[str]] = None
    subject: Optional[str] = Field(default=None, max_length=300)
    body: Optional[str] = Field(default=None, max_length=20000)
    not_before: Optional[str] = Field(default=None, description="ISO date-time; the scanner holds it until then")
    ready: Optional[bool] = Field(default=None, description="true only when it has everything it needs")
    reply_to_message_id: Optional[str] = Field(default=None, max_length=998,
                                               description="Message-ID header of the email this answers")
    gmail_thread_id: Optional[str] = Field(default=None, max_length=64, description="the Gmail thread it goes in")
    attachment_ids: Optional[list[int]] = Field(default=None, description="action file ids on this contract")
    external_key: Optional[str] = Field(default=None, max_length=200, description="your idempotency key (create)")


def make_router(auth: Callable, auth_readonly: Callable, canonical: Callable[[str], str]) -> APIRouter:
    r = APIRouter(tags=["contract blockers and drafts"])

    def call(fn, *a):
        try:
            return fn(*a)
        except ItemError as e:
            raise HTTPException(e.status, e.message) from None

    @r.get("/opportunities/{notice_id}/blockers")
    def list_blockers(notice_id: str, include_cleared: bool = False, who=Depends(auth_readonly)) -> dict:
        items = call(blockers, canonical(notice_id), include_cleared)
        return {"count": len(items), "items": items}

    @r.post("/opportunities/{notice_id}/blockers")
    def post_blocker(notice_id: str, body: BlockerIn, who=Depends(auth)) -> dict:
        return call(add_blocker, canonical(notice_id), body.text, body.owner, who.name)

    @r.post("/blockers/{blocker_id}/clear")
    def post_clear(blocker_id: int, body: ClearIn, who=Depends(auth)) -> dict:
        return call(clear_blocker, blocker_id, body.note, who.name)

    @r.get("/opportunities/{notice_id}/drafts")
    def list_drafts(notice_id: str, who=Depends(auth_readonly)) -> dict:
        items = call(drafts, canonical(notice_id))
        return {"count": len(items), "items": items}

    @r.post("/opportunities/{notice_id}/drafts")
    def post_draft(notice_id: str, body: DraftIn, who=Depends(auth)) -> dict:
        return call(add_draft, canonical(notice_id), body.model_dump(exclude_unset=True), who.name)

    @r.patch("/drafts/{draft_id}")
    def patch_draft(draft_id: int, body: DraftIn, who=Depends(auth)) -> dict:
        data = body.model_dump(exclude_unset=True)
        data.pop("external_key", None)
        return call(edit_draft, draft_id, data, who.name)

    @r.post("/drafts/{draft_id}/skip")
    def post_skip(draft_id: int, who=Depends(auth)) -> dict:
        return call(skip_draft, draft_id, who.name)

    return r
