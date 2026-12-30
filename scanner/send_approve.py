"""One-approval sending: who approves, what an approval locks, Undo, the switch (Dec 30).

Julio's call (Dec 30): "only me and Geoffrey can action them". So:
- Julio approves from his own dashboard login (the root account). An owner token
  does not count, because bots can hold scanner tokens, and team profiles don't
  count either.
- Geoffrey approves with his own bot account (SCANNER_SEND_APPROVER_BOTS). With
  SCANNER_SEND_SECOND_EYES=1 (the default) he can't approve a draft he wrote or
  last changed, so every send gets a second look. No other bot can approve.
- An approval is locked to the exact recipients, subject, body, files and thread
  (send_rules.content_hash). The approver sends the hash they were shown; if the
  draft changed since, the approval is refused. Any later edit clears it.
- The send waits SCANNER_SEND_HOLD_MINUTES (10) for Undo, and only goes out in
  business hours, Eastern (SCANNER_SEND_HOURS, business days).
- Nothing is approved unless SCANNER_SEND_MODE is dry_run, or live with Julio's
  switch on. Only Julio flips the switch. In dry_run the draft stays ready for the
  4 AM drop and the scanner only logs what it would have sent.

The sending itself is scanner/send_worker.py. Every step writes a draft_send_events row.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, insert, select, update

from . import send_rules
from .config import settings
from .contract_items import _not_ready_because, _draft_out
from .db import (
    as_utc, contract_drafts, draft_send_events, draft_sends, engine, opportunities, outreach_contacts,
    outreach_messages, send_stop_list, send_switch, submitted_bids, utcnow,
)

MODES = ("off", "dry_run", "live")
ACTIVE = ("queued", "sending", "sent", "dry_run")      # counts toward caps and one-a-day
STOPPED_LABELS = ("no_bid", "not_interested", "lost", "cancelled")
MAX_BATCH = 50


class SendError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


# ------------------------------------------------------------ who / mode ---

def mode() -> str:
    m = (settings.send_mode or "off").strip().lower()
    return m if m in MODES else "off"


def is_julio(who) -> bool:
    """Julio's own dashboard login. Not an owner token, not a team profile."""
    return getattr(who, "kind", None) == "human"


def is_approver(who) -> bool:
    return is_julio(who) or (getattr(who, "kind", None) == "bot"
                             and (who.name or "").lower() in settings.send_approver_bots)


def switch_state(conn) -> dict:
    r = conn.execute(select(send_switch).order_by(send_switch.c.id.desc()).limit(1)).first()
    if r is None:
        return {"on": False, "set_by": None, "set_at": None, "note": None}
    return {"on": bool(r.is_on), "set_by": r.set_by, "set_at": _iso(r.set_at), "note": r.note}


def sending_live(conn) -> bool:
    return mode() == "live" and switch_state(conn)["on"]


def _iso(dt: Optional[datetime]) -> Optional[str]:
    dt = as_utc(dt)
    return dt.isoformat() if dt else None


# ------------------------------------------------------- business hours ---

def _hours() -> tuple[int, int]:
    try:
        a, _, b = settings.send_hours.partition("-")
        start, end = int(a), int(b)
        if 0 <= start < end <= 24:
            return start, end
    except ValueError:
        pass
    return 8, 17


def next_send_time(t: datetime) -> datetime:
    """t if it falls in business hours (Eastern, business days), else the next start."""
    from .business_days import is_business_day
    tz = ZoneInfo(settings.tz)
    start, end = _hours()
    local = as_utc(t).astimezone(tz)
    for _ in range(30):
        if is_business_day(local.date()) and start <= local.hour < end:
            return local.astimezone(timezone.utc)
        if is_business_day(local.date()) and local.hour < start:
            local = local.replace(hour=start, minute=0, second=0, microsecond=0)
            continue
        nxt = (local + timedelta(days=1)).replace(hour=start, minute=0, second=0, microsecond=0)
        local = nxt
    return local.astimezone(timezone.utc)


def _day_bounds(t: datetime) -> tuple[datetime, datetime]:
    tz = ZoneInfo(settings.tz)
    local = as_utc(t).astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    return local.astimezone(timezone.utc), (local + timedelta(days=1)).astimezone(timezone.utc)


# --------------------------------------------------------------- checks ---

def files_of(conn, row) -> list[dict]:
    return send_rules.attachments(conn, row.notice_id, row.attachment_ids)


def hash_of(conn, row) -> str:
    try:
        files = files_of(conn, row)
    except send_rules.RuleError:
        files = [{"id": i, "sha256": "missing"} for i in (row.attachment_ids or [])]
    return send_rules.content_hash(dict(row._mapping), files)


def recipients(row) -> list[str]:
    return [a.strip().lower() for a in list(row.to_addrs or []) + list(row.cc_addrs or [])]


def stopped(conn, addrs: list[str]) -> Optional[str]:
    entries = {e.lower() for (e,) in conn.execute(
        select(send_stop_list.c.entry).where(send_stop_list.c.removed_at.is_(None)))}
    for a in addrs:
        if a in entries or ("@" + a.rsplit("@", 1)[-1]) in entries:
            return a
    return None


def notice_problem(conn, row, now: datetime, approved_version: Optional[int] = None) -> Optional[str]:
    from .bidrecord import live_label
    opp = conn.execute(select(opportunities.c.sam_cancelled_at, opportunities.c.amended_at,
                              opportunities.c.version, opportunities.c.response_deadline)
                       .where(opportunities.c.notice_id == row.notice_id)).first()
    if opp is None:
        return "its contract is not in the scanner"
    ready_at = as_utc(row.ready_at or row.updated_at)
    if opp.sam_cancelled_at is not None:
        return "the notice was cancelled on SAM.gov"
    if opp.amended_at is not None and ready_at and as_utc(opp.amended_at) > ready_at:
        return "the notice was amended after the draft was marked ready"
    if approved_version is not None and (opp.version or 1) != approved_version:
        return "the notice changed after it was approved"
    if opp.response_deadline is not None and as_utc(opp.response_deadline) <= now:
        return "the response deadline has passed"
    label = live_label(conn, row.notice_id)
    if label in STOPPED_LABELS:
        return f"the bid is marked {label.replace('_', ' ')}"
    if conn.execute(select(submitted_bids.c.notice_id).where(submitted_bids.c.notice_id == row.notice_id)).first():
        return "the bid is already submitted"
    return None


def reply_since_ready(conn, row) -> Optional[str]:
    """A reply logged on this contract (outreach messages) from someone it goes to,
    after it was marked ready. The sender also checks the Gmail thread."""
    ready_at = as_utc(row.ready_at or row.updated_at)
    addrs = set(recipients(row))
    if not addrs or ready_at is None:
        return None
    hit = conn.execute(select(outreach_contacts.c.email).join(
        outreach_messages, outreach_messages.c.contact_id == outreach_contacts.c.id).where(
        outreach_messages.c.notice_id == row.notice_id, outreach_messages.c.direction == "inbound",
        outreach_messages.c.sent_at > ready_at, func.lower(outreach_contacts.c.email).in_(addrs)).limit(1)).first()
    return f"a reply came in from {hit.email} after it was marked ready" if hit else None


def scope_problem(row) -> Optional[str]:
    from .mailbox_drafts import MailboxError, check_mailbox, mailbox, mailbox_for
    box = mailbox()
    try:
        check_mailbox(box)
    except MailboxError as e:
        return str(e)
    if mailbox_for(row) != box:
        return f"only drafts from {box} can be sent for now; this one is for {row.for_person}"
    return None


def limits_problem(conn, row, when: datetime, dry_run: bool, skip_send_id: Optional[int] = None) -> Optional[str]:
    lo, hi = _day_bounds(when)
    base = select(draft_sends).where(draft_sends.c.state.in_(ACTIVE), draft_sends.c.dry_run.is_(dry_run),
                                     draft_sends.c.send_after >= lo, draft_sends.c.send_after < hi)
    if skip_send_id is not None:
        base = base.where(draft_sends.c.id != skip_send_id)
    same_day = conn.execute(base).all()
    if len(same_day) >= settings.send_daily_cap:
        return f"today's send limit ({settings.send_daily_cap}) is reached; it can go tomorrow"
    team = "@" + (settings.team_email_domain or "pardodigital.com").lower()
    mine = {a for a in recipients(row) if not a.endswith(team)}     # one a day is about people outside Pardo
    for s in same_day:
        if s.notice_id == row.notice_id and s.draft_id != row.id:
            got = {a.lower() for a in (s.recipients or {}).get("to", []) + (s.recipients or {}).get("cc", [])}
            both = mine & got
            if both:
                return f"{sorted(both)[0]} already gets an email on this contract that day; one a day each"
    return None


def problems(conn, row, now: datetime, dry_run: bool, when: Optional[datetime] = None,
             approved_version: Optional[int] = None, skip_send_id: Optional[int] = None) -> Optional[str]:
    """Why this draft can't be sent now, or None. Run at approval and again at send."""
    d = {**dict(row._mapping)}
    why = send_rules.ready_problem(conn, row.notice_id, d, _not_ready_because(d), full=True) \
        or scope_problem(row) or notice_problem(conn, row, now, approved_version)
    if why:
        return why
    ready_at = as_utc(row.ready_at or row.updated_at)
    if ready_at and now - ready_at > timedelta(hours=settings.send_expire_hours):
        return (f"it was marked ready more than {settings.send_expire_hours:g} hours ago; "
                "check it and mark it ready again")
    hit = stopped(conn, recipients(row))
    if hit:
        return f"{hit} is on the stop list"
    return reply_since_ready(conn, row) or limits_problem(conn, row, when or now, dry_run, skip_send_id)


# --------------------------------------------------------------- events ---

def event(conn, row, name: str, actor: str, kind: str, now: datetime, send_id: Optional[int] = None,
          content_hash: Optional[str] = None, detail: Optional[dict] = None,
          notice_version: Optional[int] = None) -> None:
    conn.execute(insert(draft_send_events).values(
        at=now, draft_id=row.id, send_id=send_id, notice_id=row.notice_id, event=name, actor=actor[:64],
        actor_kind=kind, notice_version=notice_version, rule_version=send_rules.rule_version(),
        content_hash=content_hash, recipients={"to": list(row.to_addrs or []), "cc": list(row.cc_addrs or [])},
        detail=detail))


def clear_approval(conn, draft_id: int, who: str, why: str, now: datetime) -> None:
    """An edit (or skip) of an approved draft: its queued send no longer counts."""
    row = conn.execute(select(contract_drafts).where(contract_drafts.c.id == draft_id)).first()
    for s in conn.execute(select(draft_sends).where(draft_sends.c.draft_id == draft_id,
                                                    draft_sends.c.state == "queued")).all():
        conn.execute(update(draft_sends).where(draft_sends.c.id == s.id, draft_sends.c.state == "queued").values(
            state="cleared", ended_by=who[:64], result=f"approval cleared: {why}", finished_at=now))
        if row is not None:
            event(conn, row, "approval_cleared", who, "edit", now, send_id=s.id, detail={"why": why})


# ------------------------------------------------------------- approval ---

def _row(conn, draft_id: int, lock: bool = True):
    q = select(contract_drafts).where(contract_drafts.c.id == draft_id)
    row = conn.execute(q.with_for_update() if lock else q).first()
    if row is None:
        raise SendError(404, "draft not found")
    return row


def approve(draft_id: int, shown_hash: str, who, now: Optional[datetime] = None) -> dict:
    """Approve one ready draft to send, locked to the hash the approver was shown."""
    now = now or utcnow()
    if not is_approver(who):
        raise SendError(403, "only Julio (his own dashboard login) or Geoffrey can approve an email to send")
    m = mode()
    with engine.begin() as conn:
        if m == "off":
            raise SendError(409, "sending is off on this server (SCANNER_SEND_MODE=off)")
        if m == "live" and not switch_state(conn)["on"]:
            raise SendError(409, "Julio's sending switch is off (Settings)")
        dry = m == "dry_run"
        row = _row(conn, draft_id)
        if row.state != "ready":
            raise SendError(409, f"this draft is {row.state.replace('_', ' ')}, not ready")
        if not is_julio(who) and settings.send_second_eyes and \
                who.name.lower() in {(row.created_by or "").lower(), (row.content_by or "").lower()}:
            raise SendError(403, f"{settings.display_name(who.name)} wrote or last changed this draft, "
                                 "so Julio approves it (second look)")
        h = hash_of(conn, row)
        if not shown_hash or not secrets.compare_digest(shown_hash, h):
            raise SendError(409, "this draft changed since it was shown to you; reload and look again")
        if dry and conn.execute(select(draft_sends.c.id).where(
                draft_sends.c.draft_id == row.id, draft_sends.c.content_hash == h,
                draft_sends.c.state.in_(("queued", "dry_run")))).first():
            raise SendError(409, "this draft is already approved (dry run)")
        when = next_send_time(now + timedelta(minutes=settings.send_hold_minutes))
        why = problems(conn, row, now, dry, when=when)
        if why:
            raise SendError(422, f"can't approve it: {why}")
        version = conn.execute(select(opportunities.c.version)
                               .where(opportunities.c.notice_id == row.notice_id)).scalar() or 1
        kind = "human" if is_julio(who) else "bot"
        sid = conn.execute(insert(draft_sends).values(
            draft_id=row.id, notice_id=row.notice_id, send_key=f"pd-{row.id}-{h[:12]}-{secrets.token_hex(6)}",
            state="queued", dry_run=dry, content_hash=h,
            recipients={"to": list(row.to_addrs or []), "cc": list(row.cc_addrs or [])},
            subject=row.subject, notice_version=version, rule_version=send_rules.rule_version(),
            approved_by=who.name[:64], approved_kind=kind, approved_at=now, send_after=when,
            attempts=0)).inserted_primary_key[0]
        if not dry:
            conn.execute(update(contract_drafts).where(contract_drafts.c.id == row.id).values(
                state="approved", updated_by=who.name, updated_at=now))
        event(conn, row, "approved_dry_run" if dry else "approved", who.name, kind, now, send_id=sid,
              content_hash=h, notice_version=version,
              detail={"wrote": row.created_by, "last_changed": row.content_by, "ready_by": row.ready_by,
                      "ready_at": _iso(row.ready_at), "send_after": _iso(when)})
        return {"id": row.id, "ok": True, "send_id": sid, "send_after": _iso(when), "dry_run": dry,
                "undo_until": _iso(when)}


def approve_many(items: list[dict], who, now: Optional[datetime] = None) -> dict:
    """Batch approve. Each one stands alone: a refusal doesn't stop the rest."""
    if not is_approver(who):
        raise SendError(403, "only Julio (his own dashboard login) or Geoffrey can approve an email to send")
    if len(items) > MAX_BATCH:
        raise SendError(422, f"at most {MAX_BATCH} at a time")
    out = []
    for it in items:
        try:
            out.append(approve(int(it["id"]), str(it.get("hash") or ""), who, now))
        except SendError as e:
            out.append({"id": it.get("id"), "ok": False, "status": e.status, "reason": e.message})
    return {"approved": sum(1 for o in out if o.get("ok")), "refused": sum(1 for o in out if not o.get("ok")),
            "items": out}


def undo(draft_id: int, who, now: Optional[datetime] = None) -> dict:
    """Take back an approval before the email goes out. The draft goes back to ready."""
    now = now or utcnow()
    if not is_approver(who):
        raise SendError(403, "only Julio or Geoffrey can undo a send")
    with engine.begin() as conn:
        row = _row(conn, draft_id)
        live = conn.execute(select(draft_sends).where(
            draft_sends.c.draft_id == draft_id, draft_sends.c.state.in_(("queued", "sending")))
            .order_by(draft_sends.c.id.desc()).with_for_update()).first()
        if live is None:
            raise SendError(409, "there's no send waiting for this draft")
        if live.state == "sending":
            raise SendError(409, "it's already going out; it's too late to undo")
        n = conn.execute(update(draft_sends).where(draft_sends.c.id == live.id, draft_sends.c.state == "queued")
                         .values(state="undone", ended_by=who.name[:64], finished_at=now,
                                 result="undone before it went out")).rowcount
        if n != 1:
            raise SendError(409, "it's already going out; it's too late to undo")
        if row.state == "approved":
            conn.execute(update(contract_drafts).where(contract_drafts.c.id == draft_id).values(
                state="ready", updated_by=who.name, updated_at=now))
        event(conn, row, "undone", who.name, "human" if is_julio(who) else "bot", now, send_id=live.id,
              content_hash=live.content_hash)
    return {"id": draft_id, "undone": True}


# ----------------------------------------------------------- switch/stop ---

def set_switch(on: bool, note: Optional[str], who, now: Optional[datetime] = None) -> dict:
    if not is_julio(who):
        raise SendError(403, "only Julio, from his own dashboard login, can turn sending on or off")
    now = now or utcnow()
    with engine.begin() as conn:
        conn.execute(insert(send_switch).values(is_on=bool(on), note=(note or None), set_by=who.name, set_at=now))
        return {**switch_state(conn), "mode": mode()}


def stop_list(conn=None) -> list[dict]:
    def run(c):
        return [{"id": r.id, "entry": r.entry, "reason": r.reason, "added_by": r.added_by,
                 "added_at": _iso(r.added_at)} for r in c.execute(
            select(send_stop_list).where(send_stop_list.c.removed_at.is_(None)).order_by(send_stop_list.c.entry))]
    if conn is not None:
        return run(conn)
    with engine.connect() as c:
        return run(c)


def add_stop(entry: str, reason: Optional[str], who, now: Optional[datetime] = None) -> dict:
    """Julio or Geoffrey add an address (or @domain) the scanner never sends to."""
    if not is_approver(who):
        raise SendError(403, "only Julio or Geoffrey keep the stop list")
    e = (entry or "").strip().lower()
    if not (e.startswith("@") and "." in e[1:]) and not send_rules_addr(e):
        raise SendError(422, "entry: an email address, or @domain.com for a whole domain")
    now = now or utcnow()
    with engine.begin() as conn:
        old = conn.execute(select(send_stop_list).where(send_stop_list.c.entry == e)).first()
        if old is None:
            conn.execute(insert(send_stop_list).values(entry=e, reason=(reason or None), added_by=who.name,
                                                       added_at=now))
        elif old.removed_at is not None:
            conn.execute(update(send_stop_list).where(send_stop_list.c.id == old.id).values(
                removed_at=None, removed_by=None, reason=(reason or old.reason), added_by=who.name, added_at=now))
        return {"entry": e, "items": stop_list(conn)}


def remove_stop(stop_id: int, who, now: Optional[datetime] = None) -> dict:
    if not is_julio(who):
        raise SendError(403, "only Julio takes someone off the stop list")
    now = now or utcnow()
    with engine.begin() as conn:
        n = conn.execute(update(send_stop_list).where(send_stop_list.c.id == stop_id,
                                                      send_stop_list.c.removed_at.is_(None))
                         .values(removed_at=now, removed_by=who.name)).rowcount
        if not n:
            raise SendError(404, "not on the stop list")
        return {"items": stop_list(conn)}


def send_rules_addr(a: str) -> bool:
    from .contract_items import EMAIL
    return bool(EMAIL.match(a))


# ----------------------------------------------------------------- views ---

def _send_out(s) -> dict:
    d = dict(s._mapping)
    for k in ("approved_at", "send_after", "started_at", "finished_at"):
        d[k] = _iso(d[k])
    d.pop("send_key", None)
    return d


def queue(now: Optional[datetime] = None) -> dict:
    """What's ready to approve (with the hash to approve it by and why it can't go, if
    it can't), and what's waiting to go out (with Undo until it does)."""
    now = now or utcnow()
    m = mode()
    with engine.connect() as conn:
        dry = m != "live"
        ready_rows = conn.execute(select(contract_drafts, opportunities.c.title, opportunities.c.solicitation_number)
                                  .join(opportunities, opportunities.c.notice_id == contract_drafts.c.notice_id)
                                  .where(contract_drafts.c.state == "ready").order_by(contract_drafts.c.id)).all()
        items = []
        for r in ready_rows:
            if scope_problem(r):
                continue                          # someone else's mailbox: not for this queue
            try:
                files = [{"id": f["id"], "filename": f["filename"], "size_bytes": f["size_bytes"]}
                         for f in files_of(conn, r)]
            except send_rules.RuleError:
                files = []
            ready_at = as_utc(r.ready_at or r.updated_at)
            items.append({**_draft_out(r), "lead_title": r.title, "solicitation_number": r.solicitation_number,
                          "hash": hash_of(conn, r), "files": files,
                          "expires_at": _iso(ready_at + timedelta(hours=settings.send_expire_hours)) if ready_at else None,
                          "cannot_send": problems(conn, r, now, dry,
                                                  when=next_send_time(now + timedelta(minutes=settings.send_hold_minutes)))})
        waiting = [_send_out(s) for s in conn.execute(select(draft_sends).where(
            draft_sends.c.state.in_(("queued", "sending"))).order_by(draft_sends.c.send_after))]
        lo, hi = _day_bounds(now)
        today = conn.execute(select(func.count()).select_from(draft_sends).where(
            draft_sends.c.state.in_(ACTIVE), draft_sends.c.dry_run.is_(dry),
            draft_sends.c.send_after >= lo, draft_sends.c.send_after < hi)).scalar() or 0
        sw = switch_state(conn)
    from .send_worker import stuck
    return {"stuck": stuck(now), "mode": m, "switch": sw, "sending_live": m == "live" and sw["on"], "hold_minutes": settings.send_hold_minutes,
            "send_hours": settings.send_hours, "daily_cap": settings.send_daily_cap, "today": today,
            "approvers": ["julio"] + list(settings.send_approver_bots), "second_eyes": settings.send_second_eyes,
            "ready": items, "waiting": waiting}


def sends_on(day: Optional[str] = None, now: Optional[datetime] = None) -> dict:
    """The daily digest's data: every send (and dry-run send) whose time falls on that day, Eastern."""
    tz = ZoneInfo(settings.tz)
    now = now or utcnow()
    if day:
        try:
            d = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=tz)
        except ValueError:
            raise SendError(422, "day: YYYY-MM-DD") from None
    else:
        d = as_utc(now).astimezone(tz)
    lo, hi = _day_bounds(d)
    with engine.connect() as conn:
        rows = conn.execute(select(draft_sends, opportunities.c.solicitation_number, opportunities.c.title)
                            .join(opportunities, opportunities.c.notice_id == draft_sends.c.notice_id, isouter=True)
                            .where(func.coalesce(draft_sends.c.finished_at, draft_sends.c.send_after) >= lo,
                                   func.coalesce(draft_sends.c.finished_at, draft_sends.c.send_after) < hi)
                            .order_by(draft_sends.c.id)).all()
    items = [{**_send_out(r), "solicitation_number": r.solicitation_number, "lead_title": r.title} for r in rows]
    by_state: dict[str, int] = {}
    for i in items:
        by_state[i["state"]] = by_state.get(i["state"], 0) + 1
    return {"day": lo.astimezone(tz).date().isoformat(), "count": len(items), "by_state": by_state, "items": items}


def events_for(draft_id: int) -> list[dict]:
    with engine.connect() as conn:
        return [{**dict(r._mapping), "at": _iso(r.at)} for r in conn.execute(
            select(draft_send_events).where(draft_send_events.c.draft_id == draft_id)
            .order_by(draft_send_events.c.id))]


# ------------------------------------------------------------------ HTTP ---

class ApproveIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hash: str = Field(max_length=64, description="the hash GET /drafts/send-queue showed for this draft")


class ApproveItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: int
    hash: str = Field(max_length=64)


class ApproveManyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[ApproveItem] = Field(max_length=MAX_BATCH)


class SwitchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    on: bool
    note: Optional[str] = Field(default=None, max_length=300)


class StopIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entry: str = Field(max_length=320, description="an email address, or @domain.com")
    reason: Optional[str] = Field(default=None, max_length=300)


def make_router(auth: Callable, auth_readonly: Callable) -> APIRouter:
    r = APIRouter(tags=["sending"])

    def call(fn, *a):
        try:
            return fn(*a)
        except SendError as e:
            raise HTTPException(e.status, e.message) from None

    @r.get("/drafts/send-queue")
    def get_queue(who=Depends(auth_readonly)) -> dict:
        """Ready drafts from Julio's mailbox with the hash to approve each by, and sends waiting for Undo."""
        return queue()

    @r.post("/drafts/send-queue/approve")
    def post_approve_many(body: ApproveManyIn, who=Depends(auth)) -> dict:
        """Julio or Geoffrey approve several at once; untick any you don't want before sending this."""
        return call(approve_many, [i.model_dump() for i in body.items], who)

    @r.post("/drafts/{draft_id}/approve-send")
    def post_approve(draft_id: int, body: ApproveIn, who=Depends(auth)) -> dict:
        return call(approve, draft_id, body.hash, who)

    @r.post("/drafts/{draft_id}/undo-send")
    def post_undo(draft_id: int, who=Depends(auth)) -> dict:
        return call(undo, draft_id, who)

    @r.get("/drafts/{draft_id}/send-events")
    def get_events(draft_id: int, who=Depends(auth_readonly)) -> dict:
        items = events_for(draft_id)
        return {"count": len(items), "items": items}

    @r.get("/drafts/sends")
    def get_sends(day: Optional[str] = None, who=Depends(auth_readonly)) -> dict:
        """Every send on a day (Eastern), for the daily digest."""
        return call(sends_on, day)

    @r.get("/send/switch")
    def get_switch(who=Depends(auth_readonly)) -> dict:
        with engine.connect() as conn:
            return {**switch_state(conn), "mode": mode()}

    @r.put("/send/switch")
    def put_switch(body: SwitchIn, who=Depends(auth)) -> dict:
        return call(set_switch, body.on, body.note, who)

    @r.get("/send/stop-list")
    def get_stop(who=Depends(auth_readonly)) -> dict:
        items = stop_list()
        return {"count": len(items), "items": items}

    @r.post("/send/stop-list")
    def post_stop(body: StopIn, who=Depends(auth)) -> dict:
        return call(add_stop, body.entry, body.reason, who)

    @r.delete("/send/stop-list/{stop_id}")
    def delete_stop(stop_id: int, who=Depends(auth)) -> dict:
        return call(remove_stop, stop_id, who)

    return r
