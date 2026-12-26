"""Put ready drafts into the drafts folder of Pardo's business mailbox (Dec 26).

Julio's design: bots mark a draft `ready` only when it has everything it needs.
Once a day at SCANNER_DRAFTS_HOUR (default 4 AM Eastern, after he stops
working), every ready draft lands in the drafts folder of SCANNER_DRAFTS_MAILBOX
(julio@pardodigital.com). He reads and sends them himself.

Two ways to do the drop, so either can run it:
- the scanner, when SCANNER_GMAIL_CLIENT_ID, SCANNER_GMAIL_CLIENT_SECRET and
  SCANNER_GMAIL_REFRESH_TOKEN are set (a Google Workspace OAuth client Julio
  makes for that mailbox, scope gmail.compose);
- his head bot, which reads GET /drafts/ready and reports each one it put in
  with POST /drafts/{id}/in-mailbox. Only the bot named in SCANNER_MAILBOX_BOT
  (or Julio) can report that.

Nothing here sends an email. The only Gmail calls are "who is this mailbox"
(users/me/profile) and "create a draft" (users/me/drafts). The drop refuses a
personal mailbox (gmail.com, googlemail.com) and refuses to run when the Google
sign-in belongs to any address other than SCANNER_DRAFTS_MAILBOX.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
from email.message import EmailMessage
from typing import Callable, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import insert, or_, select, update

from .config import settings
from .contract_items import _draft_out, _log
from .db import contract_drafts, engine, opportunities, runs, utcnow

TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
PERSONAL_DOMAINS = ("gmail.com", "googlemail.com")
JOB = "mailbox_drafts"
MAX_PER_DROP = 300   # Julio expects up to ~150 a night; anything past this waits a day


class MailboxError(Exception):
    pass


def mailbox() -> str:
    """The mailbox the scanner's Google sign-in belongs to."""
    return (settings.drafts_mailbox or "").strip().lower()


def people() -> dict[str, str]:
    """{person: mailbox}. Dec 26: only Julio for now; another person is one more entry."""
    out: dict[str, str] = {}
    for part in (settings.draft_mailboxes or "").split(","):
        name, _, addr = part.partition("=")
        if name.strip() and addr.strip():
            out[name.strip().lower()] = addr.strip().lower()
    if not out and mailbox():
        out[settings.drafts_default_person] = mailbox()
    # Team profiles with a Pardo address (scanner/profiles.py) can have drafts too.
    try:
        from .profiles import mailboxes
        for name, addr in mailboxes().items():
            out.setdefault(name, addr)
    except Exception:              # an older database without the table: just the list above
        pass
    return out


def person_of(row) -> str:
    return (getattr(row, "for_person", None) or settings.drafts_default_person).lower()


def mailbox_for(row) -> Optional[str]:
    return people().get(person_of(row))


def check_mailbox(addr: str) -> None:
    if not addr or "@" not in addr:
        raise MailboxError("SCANNER_DRAFTS_MAILBOX is not set")
    if addr.rsplit("@", 1)[1] in PERSONAL_DOMAINS:
        raise MailboxError("drafts never go to a personal Gmail; set SCANNER_DRAFTS_MAILBOX to the business mailbox")


def scanner_configured() -> bool:
    return bool(mailbox() and settings.gmail_client_id and settings.gmail_client_secret
                and settings.gmail_refresh_token)


def due_drafts(conn, now: Optional[datetime] = None) -> list:
    now = now or utcnow()
    return conn.execute(select(contract_drafts, opportunities.c.title, opportunities.c.solicitation_number)
                        .join(opportunities, opportunities.c.notice_id == contract_drafts.c.notice_id)
                        .where(contract_drafts.c.state == "ready",
                               or_(contract_drafts.c.not_before.is_(None), contract_drafts.c.not_before <= now))
                        .order_by(contract_drafts.c.id)).all()


def build_message(row, sender: str) -> EmailMessage:
    m = EmailMessage()
    m["From"] = sender
    m["To"] = ", ".join(row.to_addrs or [])
    if row.cc_addrs:
        m["Cc"] = ", ".join(row.cc_addrs)
    m["Subject"] = row.subject or ""
    m.set_content(row.body or "")
    return m


def mark_in_mailbox(draft_id: int, mailbox_draft_id: Optional[str], who: str, box: str) -> dict:
    now = utcnow()
    with engine.begin() as conn:
        row = conn.execute(select(contract_drafts).where(contract_drafts.c.id == draft_id).with_for_update()).first()
        if row is None:
            raise KeyError(draft_id)
        if row.state != "in_mailbox":
            if row.state != "ready":
                raise ValueError(f"this draft is {row.state}, not ready")
            conn.execute(update(contract_drafts).where(contract_drafts.c.id == draft_id).values(
                state="in_mailbox", mailbox=box, mailbox_draft_id=mailbox_draft_id, put_in_mailbox_at=now,
                mailbox_error=None, updated_by=who, updated_at=now))
            _log(conn, "draft", draft_id, row.notice_id, "state", "ready", "in_mailbox", who, now)
        return _draft_out(conn.execute(select(contract_drafts).where(contract_drafts.c.id == draft_id)).one())


class Gmail:
    """Two calls only: profile and drafts.create. There is no send here."""
    def __init__(self, client: Optional[httpx.Client] = None):
        self.http = client or httpx.Client(timeout=30)
        self.token: Optional[str] = None

    def _auth(self) -> dict:
        if not self.token:
            r = self.http.post(TOKEN_URL, data={
                "client_id": settings.gmail_client_id, "client_secret": settings.gmail_client_secret,
                "refresh_token": settings.gmail_refresh_token, "grant_type": "refresh_token"})
            if r.status_code != 200:
                raise MailboxError(f"Google sign-in refused ({r.status_code}); the refresh token may have expired")
            self.token = r.json()["access_token"]
        return {"Authorization": f"Bearer {self.token}"}

    def address(self) -> str:
        r = self.http.get(f"{GMAIL}/profile", headers=self._auth())
        r.raise_for_status()
        return (r.json().get("emailAddress") or "").lower()

    def create_draft(self, msg: EmailMessage) -> str:
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        r = self.http.post(f"{GMAIL}/drafts", headers=self._auth(), json={"message": {"raw": raw}})
        r.raise_for_status()
        return r.json()["id"]


def drop(dry_run: bool = False, gmail: Optional[Gmail] = None) -> dict:
    """Put every ready, due draft into the business mailbox's drafts folder."""
    box = mailbox()
    check_mailbox(box)
    with engine.connect() as conn:
        rows = due_drafts(conn)[:MAX_PER_DROP]
    # A draft for someone whose mailbox this sign-in isn't waits (ready) until that
    # person has a sign-in of their own; nothing is ever put in the wrong mailbox.
    others = [r for r in rows if mailbox_for(r) != box]
    rows = [r for r in rows if mailbox_for(r) == box]
    out = {"mailbox": box, "due": len(rows), "put": 0, "failed": 0, "dry_run": dry_run,
           "waiting_other_mailbox": len(others)}
    if dry_run or not rows:
        out["drafts"] = [{"id": r.id, "notice_id": r.notice_id, "subject": r.subject, "for": person_of(r)}
                         for r in rows]
        return out
    if not scanner_configured():
        raise MailboxError("the scanner has no Google sign-in for the mailbox (SCANNER_GMAIL_* not set)")
    g = gmail or Gmail()
    signed_in = g.address()
    if signed_in != box:
        raise MailboxError(f"the Google sign-in is {signed_in or 'unknown'}, not {box}; nothing was put in")
    for r in rows:
        try:
            gid = g.create_draft(build_message(r, box))
            mark_in_mailbox(r.id, gid, "scanner", box)
            out["put"] += 1
        except Exception as e:                 # one bad draft doesn't stop the rest
            out["failed"] += 1
            with engine.begin() as conn:
                conn.execute(update(contract_drafts).where(contract_drafts.c.id == r.id)
                             .values(mailbox_error=str(e)[:500]))
    return out


def _runs_since(conn, since: datetime) -> dict:
    from sqlalchemy import func
    return dict(conn.execute(select(runs.c.status, func.count()).select_from(runs)
                             .where(runs.c.job == JOB, runs.c.started_at >= since).group_by(runs.c.status)).all())


def tick(now: Optional[datetime] = None) -> Optional[dict]:
    """Called by the worker. Runs once a day after the drafts hour, only when the
    scanner has the mailbox sign-in; 3 failed tries end the day."""
    from zoneinfo import ZoneInfo
    if not scanner_configured():
        return None
    tz = ZoneInfo(settings.tz)
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    if now.hour < settings.drafts_hour:
        return None
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    with engine.connect() as conn:
        done = _runs_since(conn, midnight)
    if done.get("ok") or done.get("failed", 0) >= 3:
        return None
    started = utcnow()
    with engine.begin() as conn:
        rid = conn.execute(insert(runs).values(job=JOB, started_at=started, status="running")).inserted_primary_key[0]
    try:
        res = drop()
        status = "ok" if not res["failed"] else "partial"
    except Exception as e:
        res, status = {"error": str(e)[:300]}, "failed"
    with engine.begin() as conn:
        conn.execute(update(runs).where(runs.c.id == rid).values(
            status="ok" if status == "partial" else status, stats=res, finished_at=utcnow()))
    return res


# ---- HTTP: for the head bot when it does the drop instead of the scanner ----

class InMailboxIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mailbox_draft_id: Optional[str] = Field(default=None, max_length=128, description="the Gmail draft id")


def make_router(auth: Callable, auth_readonly: Callable) -> APIRouter:
    r = APIRouter(tags=["contract drafts"])

    @r.get("/drafts/ready")
    def ready(who=Depends(auth_readonly)) -> dict:
        """Drafts marked ready whose not_before has passed, with the mailbox they go to."""
        with engine.connect() as conn:
            rows = due_drafts(conn)
        items = [{**_draft_out(x), "lead_title": x.title, "solicitation_number": x.solicitation_number,
                  "for_person": person_of(x), "goes_to": mailbox_for(x)} for x in rows]
        return {"mailbox": mailbox() or None, "scanner_does_the_drop": scanner_configured(),
                "count": len(items), "items": items}

    @r.post("/drafts/{draft_id}/in-mailbox")
    def in_mailbox(draft_id: int, body: InMailboxIn, who=Depends(auth)) -> dict:
        """The head bot reports a draft it put in the business mailbox's drafts folder."""
        allowed = (settings.mailbox_bot or "").strip().lower()
        if not (who.is_owner or (allowed and who.name.lower() == allowed)):
            raise HTTPException(403, "only the bot named in SCANNER_MAILBOX_BOT (or Julio) puts drafts in the mailbox")
        with engine.connect() as conn:
            row = conn.execute(select(contract_drafts).where(contract_drafts.c.id == draft_id)).first()
        if row is None:
            raise HTTPException(404, "draft not found")
        box = mailbox_for(row) or ""
        try:
            check_mailbox(box)
            return mark_in_mailbox(draft_id, body.mailbox_draft_id, who.name, box)
        except MailboxError as e:
            raise HTTPException(409, str(e)) from None
        except KeyError:
            raise HTTPException(404, "draft not found") from None
        except ValueError as e:
            raise HTTPException(409, str(e)) from None

    return r
