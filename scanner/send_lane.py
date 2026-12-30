"""The small-reply lane (Julio's email rules, section 2, Dec 30): the few replies a bot
may send without Julio's OK, and the check that decides.

`decide` returns every reason a draft has to go to Julio. An empty list is the only
answer that lets one go without him, and anything unknown counts as a reason. It needs
all of this:

- a thank-you, a receipt, a fact already on file, or a question to the contracting
  officer (kind thanks | receipt | fact_on_file | co_question);
- a reply, in the same Gmail thread, to someone who wrote to us first. The email it
  answers is on file (`inbound_emails`), is the newest one from them, and its sender is
  the only outside person the reply goes to;
- a contract we were already working when they wrote: it has a work record and a live
  label (bid, interested, research or won);
- nothing on the flag list (send_rules.flags): prices, quantities, promises, teaming,
  certifications, RFIs, attachments, new contacts, dates, AI, and so on;
- for a CO question: the recipient is the contact named on the notice, the question
  cutoff is known and hasn't passed, and the notice takes questions by email;
- the bot owns the contract or the contact, and no other bot wrote in the thread today;
- section 1's style checks, "Thanks," and "Julio" at the end, a fresh opening line;
- one email per contact per day across every contract, the stop list, the daily limit,
  and every other check an approved email gets (send_approve.problems);
- Julio's mailbox. Paola's comes later, with her own approval (docs/bots.md).

The reasons are kept on the draft (`lane_reasons`), logged, and shown to Julio. This
module decides and records; the sending is scanner/send_worker.py.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Callable, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import insert, or_, select, update
from sqlalchemy.exc import IntegrityError

from . import send_approve as sa
from . import send_rules
from .config import settings
from .db import (
    as_utc, contract_drafts, contract_work_records, draft_sends, engine, inbound_emails, opportunities,
    outreach_contacts, outreach_messages, utcnow,
)
from .send_rules import flag

LANE_KINDS = ("thanks", "receipt", "fact_on_file", "co_question")
WORKING_LABELS = ("bid", "interested", "research", "won")


# ------------------------------------------------- the email it answers ---

def log_inbound(notice_id: str, data: dict, who: str, now: Optional[datetime] = None) -> dict:
    """Keep one email someone sent us. The first copy stays; logging it again changes nothing."""
    from .contract_items import EMAIL
    now = now or utcnow()
    addr = data["from_addr"].strip().lower()
    if not EMAIL.match(addr):
        raise sa.SendError(422, "from_addr: the sender's email address, like name@agency.gov")
    if send_rules.is_team(addr):
        raise sa.SendError(422, "from_addr is one of ours; log emails people outside Pardo sent us")
    if not re.fullmatch(r"<[^<>\s]+@[^<>\s]+>", data["message_id"].strip()):
        raise sa.SendError(422, "message_id: the email's Message-ID header, like <abc123@agency.gov>")
    if not re.fullmatch(r"[0-9a-fA-F]{6,64}", data["gmail_thread_id"].strip()):
        raise sa.SendError(422, "gmail_thread_id: the Gmail thread id (hex), as Gmail gives it")
    if not data["body"].strip():
        raise sa.SendError(422, "body: what they wrote; it can't be empty")
    try:
        at = datetime.fromisoformat(data["received_at"].strip().replace("Z", "+00:00"))
    except ValueError:
        raise sa.SendError(422, "received_at: an ISO date-time with offset") from None
    if at.tzinfo is None:
        raise sa.SendError(422, "received_at needs its offset, e.g. 2027-01-04T09:00:00-05:00")
    if at > now:
        raise sa.SendError(422, "received_at is in the future")
    vals = dict(notice_id=notice_id, message_id=data["message_id"].strip(),
                gmail_thread_id=data["gmail_thread_id"].strip().lower(), from_addr=addr,
                subject=(data.get("subject") or "").strip() or None, body=data["body"],
                received_at=at.astimezone(timezone.utc), logged_by=who[:64], created_at=now)
    try:
        with engine.begin() as conn:
            conn.execute(insert(inbound_emails).values(**vals))
    except IntegrityError:
        pass                          # already logged: the first copy stays
    with engine.connect() as conn:
        row = conn.execute(select(inbound_emails).where(inbound_emails.c.message_id == vals["message_id"])).one()
    if row.notice_id != notice_id:
        raise sa.SendError(409, "this email is already logged on another contract")
    return _inbound_out(row)


def _inbound_out(r) -> dict:
    from .untrusted import fence
    d = dict(r._mapping)
    for k in ("received_at", "created_at"):
        d[k] = sa._iso(d[k])
    d["asks_if_ai"] = send_rules.asks_if_ai(f"{r.subject or ''}\n{r.body or ''}")
    d["body"] = fence(d["body"])
    return d


# ------------------------------------------------------------ the checks ---

def _thread_id(row) -> str:
    return (row.gmail_thread_id or "").strip().lower()


def _on_thread(thread: str):
    """Sends that belong to a thread: the draft named it, or Gmail put the send there."""
    from sqlalchemy import func
    return or_(func.lower(contract_drafts.c.gmail_thread_id) == thread,
               func.lower(draft_sends.c.gmail_thread_id) == thread)


def _thread_reasons(conn, row, bot: str, when: datetime, dry_run: bool, skip_send_id: Optional[int]) -> tuple[list, object]:
    from sqlalchemy import func
    thread = _thread_id(row)
    if not thread or not row.reply_to_message_id:
        return [flag("not_a_reply", "it isn't a reply in an email thread they started")], None
    on_file = send_rules.inbound_on_thread(conn, thread)
    msg = next((m for m in on_file if m.message_id == row.reply_to_message_id and m.notice_id == row.notice_id), None)
    if msg is None:
        return [flag("inbound_unknown", "the email it answers isn't on file for this contract")], None
    out = []
    to = [a.strip().lower() for a in row.to_addrs or []]
    if to != [msg.from_addr]:
        out.append(flag("recipient", f"it doesn't go only to {msg.from_addr}, who wrote to us"))
    if any(not send_rules.is_team(a) for a in row.cc_addrs or []):
        out.append(flag("recipient", "it copies someone outside Pardo"))
    theirs = [as_utc(m.received_at) for m in on_file if m.from_addr == msg.from_addr]
    if as_utc(msg.received_at) < max(theirs):
        out.append(flag("newer_email", "they sent a newer email in this thread"))
    first_in = min(theirs)
    sends = conn.execute(select(draft_sends, contract_drafts.c.created_by).join(
        contract_drafts, contract_drafts.c.id == draft_sends.c.draft_id).where(_on_thread(thread))).all()
    logged = conn.execute(select(outreach_messages.c.sent_at, outreach_messages.c.created_by, outreach_contacts.c.email)
                          .join(outreach_contacts, outreach_contacts.c.id == outreach_messages.c.contact_id).where(
        func.lower(outreach_messages.c.outlook_thread_id) == thread,
        outreach_messages.c.direction == "outbound")).all()
    ours = [as_utc(s.finished_at) for s in sends if s.state == "sent" and not s.dry_run and s.finished_at
            and msg.from_addr in {a.strip().lower() for a in (s.recipients or {}).get("to", [])
                                  + (s.recipients or {}).get("cc", [])}]
    ours += [as_utc(m.sent_at) for m in logged if (m.email or "").strip().lower() == msg.from_addr]
    if ours and min(ours) < first_in:
        out.append(flag("we_wrote_first", "we wrote to them first in this thread"))
    # One bot per thread.
    lo, hi = sa._day_bounds(when)
    others = set()
    for s in sends:
        if s.id == skip_send_id or s.state not in sa.ACTIVE or (s.dry_run and not dry_run):
            continue
        if skip_send_id is not None and s.lane and s.state == "queued" and s.id > skip_send_id:
            continue
        at = as_utc(s.finished_at or s.send_after)
        author = (s.approved_by if s.lane else s.created_by) or ""
        if at < hi and (at >= lo or s.finished_at is None) and author.lower() != bot.lower():
            others.add(author)
    others |= {m.created_by for m in logged if lo <= as_utc(m.sent_at) < hi and m.created_by
               and m.created_by.lower() not in (bot.lower(), "scanner")}
    if others:
        out.append(flag("other_bot", f"{settings.display_name(sorted(others)[0])} already wrote in this thread today"))
    # Something went wrong with, or Julio took back, an unapproved reply here before.
    if any(s.lane and s.state in ("undone", "failed", "sending") and s.id != skip_send_id for s in sends):
        out.append(flag("taken_back", "a small reply in this thread was undone or failed before"))
    return out, msg


def _contract_reasons(conn, row, msg) -> list[dict]:
    from .bidrecord import live_label
    rec = conn.execute(select(contract_work_records.c.created_at)
                       .where(contract_work_records.c.notice_id == row.notice_id)).first()
    if rec is None or live_label(conn, row.notice_id) not in WORKING_LABELS:
        return [flag("not_working", "it isn't about a contract we're already working on")]
    if msg is not None and (rec.created_at is None or as_utc(rec.created_at) > as_utc(msg.received_at)):
        return [flag("not_working", "we started on this contract only after they wrote")]
    return []


def _owner_reasons(conn, row, bot: str) -> list[dict]:
    """The contract's owner (team_owner on its work record), or the bot that added this
    person as a contact on it."""
    me = {bot.strip().lower(), (settings.display_name(bot) or "").strip().lower()}
    owner = conn.execute(select(contract_work_records.c.team_owner)
                         .where(contract_work_records.c.notice_id == row.notice_id)).scalar()
    if (owner or "").strip().lower() in me:
        return []
    to = {a.strip().lower() for a in row.to_addrs or []}
    for c in conn.execute(select(outreach_contacts.c.email, outreach_contacts.c.created_by)
                          .where(outreach_contacts.c.notice_id == row.notice_id)):
        if (c.email or "").strip().lower() in to and (c.created_by or "").strip().lower() == bot.strip().lower():
            return []
    return [flag("not_owner", f"{settings.display_name(bot)} doesn't own this contract or contact")]


def _co_reasons(conn, row, when: datetime) -> list[dict]:
    from .work_record import _qa_now
    out = []
    raw = conn.execute(select(opportunities.c.contact_email)
                       .where(opportunities.c.notice_id == row.notice_id)).scalar()
    cos = {a.strip().lower() for a in re.split(r"[,;\s]+", raw or "") if "@" in a}
    to = {a.strip().lower() for a in row.to_addrs or []}
    if not cos:
        out.append(flag("co_unknown", "no contracting officer email is on file for this contract"))
    elif len(cos) > 1:
        out.append(flag("co_unknown", "the notice names more than one contact, so it isn't clear who the contracting officer is"))
    elif to != cos:
        out.append(flag("not_the_co", "it's a contract question, but not to the contracting officer named in the notice"))
    cutoff = _qa_now(conn, row.notice_id)["qa_deadline_at"]
    if not cutoff:
        out.append(flag("cutoff_unknown", "the question cutoff isn't on file"))
    elif when >= datetime.fromisoformat(cutoff):
        out.append(flag("cutoff_passed", "the question cutoff has passed"))
    rec = conn.execute(select(contract_work_records.c.question_channel, contract_work_records.c.submission_method)
                       .where(contract_work_records.c.notice_id == row.notice_id)).first()
    channel = rec.question_channel if rec else None
    if channel == "portal" or (channel is None and rec and rec.submission_method == "portal"):
        out.append(flag("portal", "this solicitation uses a portal, so questions don't go by email"))
    elif channel != "email":
        out.append(flag("channel_unknown", "where the solicitation takes questions isn't on file (question_channel)"))
    return out


def decide(conn, row, bot: str, now: datetime, when: Optional[datetime] = None, dry_run: bool = False,
           skip_send_id: Optional[int] = None, approved_version: Optional[int] = None) -> list[dict]:
    """Every reason this draft goes to Julio instead of going out by itself; [] = it may go.
    `when` is when it would leave. Reads only."""
    when = when or now
    d = dict(row._mapping)
    out: list[dict] = []
    if (row.kind or "") not in LANE_KINDS:
        out.append(flag("kind", "it isn't a thank-you, a receipt, a fact on file or a question to the contracting officer"))
    thread, msg = _thread_reasons(conn, row, bot, when, dry_run, skip_send_id)
    out += thread + _contract_reasons(conn, row, msg) + send_rules.flags(conn, row.notice_id, d)
    if row.kind == "co_question":
        out += _co_reasons(conn, row, when)
    out += _owner_reasons(conn, row, bot) + send_rules.lane_style(conn, d, dry_run)
    why = sa.problems(conn, row, now, dry_run, when=when, approved_version=approved_version,
                      skip_send_id=skip_send_id, lane=True)
    if why and why not in {r["reason"] for r in out}:
        out.append(flag("check", why))
    if not out:                     # only asked when everything else says yes, and it can only say no
        out += send_rules.classifier_flags(d, msg.body if msg is not None else "")
    return sorted(out, key=lambda r: not r["urgent"])


def record_for_julio(conn, row, reasons: list[dict], bot: str, now: datetime, send_id: Optional[int] = None) -> None:
    """Keep and log why a small reply waits for Julio. The draft stays in his queue."""
    conn.execute(update(contract_drafts).where(contract_drafts.c.id == row.id).values(
        lane_reasons=reasons, lane_checked_at=now))
    sa.event(conn, row, "lane_to_julio", bot, "bot", now, send_id=send_id, content_hash=sa.hash_of(conn, row),
             detail={"reasons": reasons})


def check(draft_id: int, who, now: Optional[datetime] = None) -> dict:
    """What the lane would say about a draft right now. Changes and sends nothing."""
    now = now or utcnow()
    with engine.connect() as conn:
        row = sa._row(conn, draft_id, lock=False)
        bot = who.name if getattr(who, "kind", None) == "bot" else (row.created_by or "")
        reasons = decide(conn, row, bot, now, dry_run=sa.mode() != "live")
        if row.state != "ready":
            reasons.append(flag("not_ready", "it isn't marked ready"))
    return {"id": draft_id, "bot": bot, "goes_to": "julio" if reasons else "small_reply",
            "urgent": any(r["urgent"] for r in reasons), "reasons": reasons}


# ------------------------------------------------------------------ HTTP ---

class InboundIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message_id: str = Field(max_length=998, description="the email's Message-ID header")
    gmail_thread_id: str = Field(max_length=64, description="the Gmail thread it's in")
    from_addr: str = Field(max_length=320, description="who sent it")
    received_at: str = Field(max_length=64, description="ISO date-time with offset")
    subject: Optional[str] = Field(default=None, max_length=500)
    body: str = Field(max_length=50000, description="their whole email, word for word")


def make_router(auth: Callable, auth_readonly: Callable, canonical: Callable[[str], str]) -> APIRouter:
    r = APIRouter(tags=["sending"])

    def call(fn, *a):
        try:
            return fn(*a)
        except sa.SendError as e:
            raise HTTPException(e.status, e.message) from None

    @r.post("/opportunities/{notice_id}/inbound-emails")
    def post_inbound(notice_id: str, body: InboundIn, who=Depends(auth)) -> dict:
        """Log an email someone sent us about this contract, word for word."""
        return call(log_inbound, canonical(notice_id), body.model_dump(), who.name)

    @r.get("/opportunities/{notice_id}/inbound-emails")
    def get_inbound(notice_id: str, who=Depends(auth_readonly)) -> dict:
        from .untrusted import label
        with engine.connect() as conn:
            items = [_inbound_out(m) for m in conn.execute(
                select(inbound_emails).where(inbound_emails.c.notice_id == canonical(notice_id))
                .order_by(inbound_emails.c.received_at, inbound_emails.c.id))]
        return label({"count": len(items), "items": items}, ["items[].subject", "items[].body"])

    @r.get("/drafts/{draft_id}/lane-check")
    def get_lane_check(draft_id: int, who=Depends(auth_readonly)) -> dict:
        """Whether this draft could go out as a small reply without Julio's OK, and every reason if not."""
        return call(check, draft_id, who)

    return r
