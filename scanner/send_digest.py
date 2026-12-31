"""Small replies bots sent without Julio's approval: the Brief list and the daily digest
(Julio's email rules, section 2, Dec 30).

Every small reply (scanner/send_lane.py) keeps the exact subject and text it went out
with. `small_replies` lists them for the Brief. Once a day at SCANNER_SEND_DIGEST_TIME
(18:00 Eastern) `tick` emails Julio the ones no digest has listed yet, so one sent after
today's digest, or while the scanner was down, is in the next.

- It goes to julio@pardodigital.com and nobody else; that's fixed in the code.
- It goes out the same way as every send: from julio@'s Google sign-in, only in live mode
  with Julio's switch on. In dry_run it's built and kept, not sent. With sending off
  nothing happens, and the list waits.
- Once per Eastern day (one send_digests row). A clear failure is tried again, 3 times at
  most, 10 minutes apart. An unclear one isn't; tomorrow's digest lists those emails again.
- A day with nothing to list is skipped, no email.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Callable, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import insert, or_, select, update
from sqlalchemy.exc import IntegrityError

from . import send_approve as sa
from .config import settings
from .db import as_utc, draft_sends, engine, opportunities, send_digests, utcnow
from .mailbox_drafts import MailboxError, mailbox, scanner_configured
from .send_worker import GmailSender, SendFailed, send_once_more_if_clear, text_hash

DIGEST_TO = "julio@pardodigital.com"       # not a setting, on purpose
MAX_TRIES = 3
RETRY_AFTER = timedelta(minutes=10)


def _digest_time() -> tuple[int, int]:
    try:
        h, m = (int(x) for x in settings.send_digest_time.split(":"))
        if 0 <= h < 24 and 0 <= m < 60:
            return h, m
    except ValueError:
        pass
    return 18, 0


def _went_out():
    """Small replies that went out, or in a dry run would have (they kept their text)."""
    return (draft_sends.c.lane.is_(True), draft_sends.c.sent_body.isnot(None),
            draft_sends.c.state.in_(("sent", "dry_run")))


def _select():
    return select(draft_sends, opportunities.c.solicitation_number, opportunities.c.title).join(
        opportunities, opportunities.c.notice_id == draft_sends.c.notice_id, isouter=True)


def _item(r) -> dict:
    got = r.recipients or {}
    return {"send_id": r.id, "draft_id": r.draft_id, "notice_id": r.notice_id,
            "solicitation_number": r.solicitation_number, "lead_title": r.title,
            "sent_by": r.approved_by, "sent_by_name": settings.display_name(r.approved_by),
            "at": sa._iso(r.finished_at), "to": got.get("to", []), "cc": got.get("cc", []),
            "subject": r.sent_subject, "body": r.sent_body, "text_sha256": text_hash(r.sent_body),
            "dry_run": bool(r.dry_run), "digest_day": r.digest_day}


def small_replies(day: Optional[str] = None, days: int = 1, now: Optional[datetime] = None) -> dict:
    """Small replies sent without approval on `day` (Eastern, today if left out) and the
    `days` - 1 days before it, newest first, with the exact text. Reads only."""
    now = now or utcnow()
    if day:
        try:
            d = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=sa.ET)
        except ValueError:
            raise sa.SendError(422, "day: YYYY-MM-DD") from None
    else:
        d = as_utc(now).astimezone(sa.ET)
    lo, _ = sa._day_bounds(d - timedelta(days=days - 1))
    last, hi = sa._day_bounds(d)
    name = last.astimezone(sa.ET).date().isoformat()
    with engine.connect() as conn:
        rows = conn.execute(_select().where(*_went_out(), draft_sends.c.finished_at >= lo, draft_sends.c.finished_at < hi)
                            .order_by(draft_sends.c.finished_at.desc(), draft_sends.c.id.desc())).all()
        dg = conn.execute(select(send_digests).where(send_digests.c.day == name)).first()
    return {"day": name, "days": days, "count": len(rows), "items": [_item(r) for r in rows],
            "digest": {"state": dg.state, "count": dg.count, "at": sa._iso(dg.finished_at), "result": dg.result}
            if dg else None, "digest_time": "%02d:%02d" % _digest_time(), "digest_to": DIGEST_TO}


def build(items: list[dict], day: str, dry: bool) -> tuple[str, str]:
    """(subject, plain text). Each email's text is copied exactly as it was sent."""
    n = len(items)
    what = f"{n} small repl{'y' if n == 1 else 'ies'}"
    subject = f"{'Dry run: ' if dry else ''}{what} sent without your OK, {day}"
    out = [f"Bots {'would have sent' if dry else 'sent'} {what} without your approval. The exact text of each is below.", ""]
    for i, x in enumerate(items, 1):
        at = datetime.fromisoformat(x["at"]).astimezone(sa.ET)
        out += ["=" * 60,
                f"{i} of {n}. {x['sent_by_name']}, {at:%b} {at.day} at {at.hour % 12 or 12}:{at:%M %p} ET",
                f"Contract: {x['solicitation_number'] or x['notice_id']}{', ' + x['lead_title'] if x['lead_title'] else ''}",
                f"To: {', '.join(x['to'])}"]
        if x["cc"]:
            out.append(f"Cc: {', '.join(x['cc'])}")
        out += [f"Subject: {x['subject']}", "-" * 60, x["body"], ""]
    return subject, "\n".join(out)


def _claim(day: str, now: datetime) -> bool:
    """One worker, once a day. A failed try can be claimed again after a pause."""
    try:
        with engine.begin() as conn:
            conn.execute(insert(send_digests).values(day=day, state="sending", count=0, attempts=1, started_at=now))
        return True
    except IntegrityError:
        with engine.begin() as conn:
            return conn.execute(update(send_digests).where(
                send_digests.c.day == day, send_digests.c.state == "failed", send_digests.c.attempts < MAX_TRIES,
                send_digests.c.started_at <= now - RETRY_AFTER).values(
                state="sending", started_at=now, attempts=send_digests.c.attempts + 1)).rowcount == 1


def _finish(day: str, state: str, now: datetime, ids: list[int] = (), **vals) -> None:
    with engine.begin() as conn:
        conn.execute(update(send_digests).where(send_digests.c.day == day).values(state=state, finished_at=now, **vals))
        if ids:
            conn.execute(update(draft_sends).where(draft_sends.c.id.in_(ids)).values(digest_day=day))


def tick(now: Optional[datetime] = None, gmail: Optional[GmailSender] = None) -> Optional[dict]:
    """Called by the worker every 30 seconds; does its work once a day."""
    now = now or utcnow()
    m = sa.mode()
    local = as_utc(now).astimezone(sa.ET)
    if m == "off" or (local.hour, local.minute) < _digest_time():
        return None
    dry, day = m == "dry_run", local.date().isoformat()
    with engine.connect() as conn:
        if not dry and not sa.sending_live(conn):
            return None                       # Julio's switch is off: the list waits for it
        # Already done today, or tried and waiting: don't gather the list every 30 seconds.
        had = conn.execute(select(send_digests.c.state, send_digests.c.attempts).where(send_digests.c.day == day)).first()
        if had and (had.state != "failed" or had.attempts >= MAX_TRIES):
            return None
    if not _claim(day, now):
        return None
    try:
        with engine.connect() as conn:
            items = [_item(r) for r in conn.execute(_select().where(
                *_went_out(), draft_sends.c.dry_run.is_(dry), draft_sends.c.digest_day.is_(None),
                or_(draft_sends.c.finished_at.is_(None), draft_sends.c.finished_at <= now))
                .order_by(draft_sends.c.finished_at, draft_sends.c.id))]
        if not items:
            _finish(day, "skipped", now, result="no small replies to list")
            return {"day": day, "state": "skipped", "count": 0}
        ids = [i["send_id"] for i in items]
        subject, body = build(items, day, dry)
        kept = {"count": len(items), "subject": subject, "body": body}
        if dry:
            _finish(day, "dry_run", now, ids, result="built, not sent (dry run)", **kept)
            return {"day": day, "state": "dry_run", "count": len(items)}
        if not scanner_configured() or mailbox() != sa.JULIO_MAILBOX:
            raise SendFailed(f"the scanner has no Google sign-in for {sa.JULIO_MAILBOX}")
        g = gmail or GmailSender()
        signed_in = g.address()
        if signed_in != sa.JULIO_MAILBOX:
            raise SendFailed(f"the Google sign-in is {signed_in or 'unknown'}, not {sa.JULIO_MAILBOX}")
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = sa.JULIO_MAILBOX, DIGEST_TO, subject
        msg["Date"], msg["Message-ID"] = formatdate(localtime=False), make_msgid(domain="pardodigital.com")
        msg.set_content(body)
        out = send_once_more_if_clear(g, msg.as_bytes(), None)
    except (SendFailed, MailboxError, httpx.HTTPError) as e:
        state = "unclear" if getattr(e, "unclear", False) else "failed"
        _finish(day, state, now, result=str(e)[:500])
        return {"day": day, "state": state, "why": str(e)}
    except Exception as e:                    # never leave the day looking half sent
        _finish(day, "failed", now, result=f"scanner error: {type(e).__name__}")
        raise
    _finish(day, "sent", now, ids, result="sent", gmail_message_id=str(out.get("id") or "")[:128] or None, **kept)
    return {"day": day, "state": "sent", "count": len(items)}


def make_router(auth_readonly: Callable) -> APIRouter:
    r = APIRouter(tags=["sending"])

    @r.get("/send/small-replies")
    def get_small_replies(day: Optional[str] = None, days: int = Query(default=1, ge=1, le=31),
                          who=Depends(auth_readonly)) -> dict:
        """Emails bots sent without Julio's approval, with the exact text, and that day's digest."""
        try:
            return small_replies(day, days)
        except sa.SendError as e:
            raise HTTPException(e.status, e.message) from None

    return r
