"""The sender for one-approval sending (Dec 30). See scanner/send_approve.py for who
approves and what an approval locks.

Every 30 seconds the worker looks for approved sends whose Undo hold has ended
(send_approve sets send_after to the end of the hold, in business hours). For each:

1. It claims the row (queued -> sending) in one UPDATE, so two workers can never
   send the same row. A row left in `sending` by a crash is never sent again by
   itself; it's reported for Julio to check his Sent folder.
2. It checks everything again: the draft still matches the approved hash; the
   ready check; the notice (amended or cancelled after ready, changed since
   approval, deadline passed, no-bid, submitted); more than 72 hours since ready;
   the stop list; the daily limit; business hours (not for a send_now approval);
   Julio's switch. For a reply it reads the Gmail thread's headers
   (gmail.metadata) and sends it back if anyone wrote after it was marked ready.
3. If anything changed, the draft goes back to `draft` with the reason in
   `needs_work`, and nothing is sent.
4. Otherwise it sends from SCANNER_DRAFTS_MAILBOX with Gmail's upload endpoint:
   the body without a typed signature, Julio's branded footer
   (SCANNER_SEND_FOOTER_FILE), Cc, attachments, and for a reply the thread id plus
   In-Reply-To / References, so it lands in julio@'s Sent folder in the right thread.
   It retries once, and only when Google clearly didn't take the message (429 or
   5xx, or the connection never opened). Anything unclear is marked failed with
   "check Sent before trying again", never sent twice.

A small reply nobody approved (`lane`, scanner/send_lane.py) goes through the same steps,
plus: `decide` runs again in full (one email per contact per day included), and the Gmail
thread must show that they wrote first, that the reply answers their newest email, and
that nobody wrote from our side today. If anything fails it goes to Julio's queue with the
reasons instead of out. Each one sent gets its own audit log row.

SCANNER_SEND_MODE=dry_run runs all of this and logs what it would have done; Gmail is
asked only to read thread headers, never to send. In dry_run the scanner also checks
every ready draft once a day, before the 4 AM drop (`shadow`), so the week's log
shows what would have gone out even for drafts nobody approved.
"""
from __future__ import annotations

import hashlib
import html as htmlmod
import re
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from pathlib import Path
from typing import Optional

import httpx
from sqlalchemy import insert, select, update

from . import audit, send_lane, send_rules
from . import send_approve as sa
from .config import settings
from .db import (
    as_utc, contract_drafts, draft_sends, engine, outreach_contacts, outreach_messages, runs, utcnow,
)
from .contract_items import QUEUED_STATES
from .mailbox_drafts import GMAIL, Gmail, MailboxError, mailbox, scanner_configured

UPLOAD_SEND = "https://gmail.googleapis.com/upload/gmail/v1/users/me/messages/send?uploadType=media"
RETRY_WAIT = 20          # seconds before the one retry
TEMPORARY = (429, 500, 502, 503, 504)
BATCH = 10               # sends per tick
SHADOW_JOB = "send_shadow"


class SendFailed(Exception):
    def __init__(self, message: str, unclear: bool = False):
        super().__init__(message)
        self.unclear = unclear


# --------------------------------------------------------------- gmail ---

class GmailSender(Gmail):
    """Adds the two calls sending needs: read a thread's headers, send a message."""

    def thread(self, thread_id: str) -> dict:
        r = self.http.get(f"{GMAIL}/threads/{thread_id}", headers=self._auth(), params={
            "format": "metadata", "metadataHeaders": ["From", "Message-ID", "References", "Subject"]})
        if r.status_code in (401, 403):
            raise MailboxError("the Google sign-in can't read thread headers (it needs the gmail.metadata scope)")
        if r.status_code == 404:
            raise MailboxError("the Gmail thread it replies to wasn't found")
        r.raise_for_status()
        return r.json()

    def send(self, raw: bytes, thread_id: Optional[str]) -> dict:
        """POST the RFC 822 message to the upload endpoint. threadId goes in the
        metadata form only with the multipart upload, so a reply uses that."""
        if thread_id:
            boundary = "pd-send-boundary"
            meta = ('{"threadId": "%s"}' % thread_id).encode()
            body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode() + meta +
                    f"\r\n--{boundary}\r\nContent-Type: message/rfc822\r\n\r\n".encode() + raw +
                    f"\r\n--{boundary}--".encode())
            r = self.http.post(UPLOAD_SEND.replace("uploadType=media", "uploadType=multipart"),
                               headers={**self._auth(), "Content-Type": f"multipart/related; boundary={boundary}"},
                               content=body)
        else:
            r = self.http.post(UPLOAD_SEND, headers={**self._auth(), "Content-Type": "message/rfc822"}, content=raw)
        r.raise_for_status()
        return r.json()


def thread_info(g: GmailSender, thread_id: str, since: Optional[datetime], own: str,
                reply_to: Optional[str] = None) -> dict:
    """Ids for In-Reply-To / References (of the email the draft answers, else the last
    one), the thread subject, whether anyone but Julio wrote after `since`, and each
    message's sender, time and id, oldest first."""
    data = g.thread(thread_id)
    msgs = data.get("messages") or []
    if not msgs:
        raise MailboxError("the Gmail thread it replies to is empty")
    def hdr(m, name):
        for h in (m.get("payload") or {}).get("headers") or []:
            if (h.get("name") or "").lower() == name.lower():
                return h.get("value") or ""
        return ""
    newer, seen = None, []
    for m in msgs:
        at = datetime.fromtimestamp(int(m.get("internalDate", "0")) / 1000, tz=timezone.utc)
        sender = hdr(m, "From").lower()
        if since and at > since and own not in sender:
            newer = sender or "someone"
        seen.append({"from": parseaddr(sender)[1], "at": at, "message_id": hdr(m, "Message-ID").strip(),
                     "snippet": htmlmod.unescape(m.get("snippet") or "")})
    last = next((m for m in msgs if reply_to and hdr(m, "Message-ID").strip() == reply_to), msgs[-1])
    mid = hdr(last, "Message-ID")
    refs = " ".join(x for x in (hdr(last, "References"), mid) if x).strip()
    return {"message_id": mid, "references": refs, "subject": hdr(msgs[0], "Subject"), "reply_after_ready": newer,
            "messages": sorted(seen, key=lambda x: x["at"])}


def lane_thread_reasons(row, thread: Optional[dict], now: datetime) -> list[dict]:
    """What Gmail itself says about a small reply's thread, not what a bot logged."""
    flag = send_rules.flag
    if thread is None:
        return [flag("thread_unchecked", "the scanner couldn't check the Gmail thread")]
    msgs, to = thread["messages"], (row.to_addrs or [""])[0].strip().lower()
    out = []
    theirs = [m for m in msgs if not send_rules.is_team(m["from"])]
    ours = [m for m in msgs if send_rules.is_team(m["from"])]
    mine = [m for m in theirs if m["from"] == to]
    if not mine or (ours and ours[0]["at"] <= mine[0]["at"]):
        out.append(flag("we_wrote_first", "Gmail doesn't show them writing first in this thread"))
    if not theirs or theirs[-1]["message_id"] != row.reply_to_message_id or theirs[-1]["from"] != to:
        out.append(flag("newer_email", "it doesn't answer the newest email in the thread"))
    lo, hi = sa._day_bounds(now)
    if any(lo <= m["at"] < hi for m in ours):
        out.append(flag("other_bot", "someone at Pardo already wrote in this thread today"))
    if any(send_rules.asks_if_ai(m["snippet"]) for m in theirs):
        out.append(flag("asked_if_ai", "they asked whether we're AI; only Julio answers that", urgent=True))
    return out


# ------------------------------------------------------------- message ---

def footer() -> Optional[tuple[str, str]]:
    """(html, text) of Julio's branded footer, or None when the file isn't there."""
    path = Path(settings.send_footer_file)
    try:
        markup = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not markup:
        return None
    text = re.sub(r"<br\s*/?>|</p>|</div>|</tr>", "\n", markup, flags=re.I)
    text = htmlmod.unescape(re.sub(r"<[^>]+>", "", text))
    text = "\n".join(ln.strip() for ln in text.splitlines() if ln.strip())
    return markup, text


def body_html(text: str) -> str:
    paras = [p for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]
    return "".join(f"<p>{htmlmod.escape(p).replace(chr(10), '<br>')}</p>" for p in paras)


def build_message(row, sender: str, files: list[dict], foot: Optional[tuple[str, str]], send_key: str,
                  thread: Optional[dict] = None) -> EmailMessage:
    body = send_rules.strip_signature(row.body or "")
    m = EmailMessage()
    m["From"] = sender
    m["To"] = ", ".join(row.to_addrs or [])
    if row.cc_addrs:
        m["Cc"] = ", ".join(row.cc_addrs)
    subject = row.subject or ""
    if thread and thread.get("subject"):
        base = re.sub(r"^\s*(re|fwd?):\s*", "", thread["subject"], flags=re.I)
        if base.lower() not in subject.lower():
            subject = f"Re: {base}"          # Gmail only threads a reply whose subject matches
    m["Subject"] = subject
    m["Date"] = formatdate(localtime=False)
    m["Message-ID"] = make_msgid(domain=sender.rsplit("@", 1)[-1])
    reply_to = (thread or {}).get("message_id") or row.reply_to_message_id
    if reply_to:
        m["In-Reply-To"] = reply_to
        m["References"] = (thread or {}).get("references") or reply_to
    m["X-PD-Send-Key"] = send_key
    plain = body + (f"\n\n{foot[1]}" if foot else "")
    m.set_content(plain)
    m.add_alternative(f"<div>{body_html(body)}</div>" + (f"<div>{foot[0]}</div>" if foot else ""), subtype="html")
    for f in files:
        data = Path(f["local_path"] or "").read_bytes()
        ctype = (f.get("content_type") or "application/octet-stream").split(";")[0].strip()
        maintype, _, subtype = ctype.partition("/")
        m.add_attachment(data, maintype=maintype or "application", subtype=subtype or "octet-stream",
                         filename=f["filename"] or f"file-{f['id']}")
    return m


def check_files(files: list[dict]) -> Optional[str]:
    for f in files:
        p = Path(f.get("local_path") or "")
        if not p.is_file():
            return f"the file {f['filename']} isn't on the scanner any more"
        if f.get("sha256") and hashlib.sha256(p.read_bytes()).hexdigest() != f["sha256"]:
            return f"the file {f['filename']} changed after it was approved"
    return None


def send_once_more_if_clear(g: GmailSender, raw: bytes, thread_id: Optional[str]) -> dict:
    for attempt in (1, 2):
        try:
            return g.send(raw, thread_id)
        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            if code in TEMPORARY and attempt == 1:
                time.sleep(RETRY_WAIT)
                continue
            raise SendFailed(f"Gmail refused it ({code})", unclear=False) from None
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            if attempt == 1:
                time.sleep(RETRY_WAIT)
                continue
            raise SendFailed(f"couldn't reach Gmail ({type(e).__name__})") from None
        except httpx.HTTPError as e:
            # The request may have reached Google: never try again by ourselves.
            raise SendFailed(f"no clear answer from Gmail ({type(e).__name__}); check julio@'s Sent folder "
                             "before approving it again", unclear=True) from None
    raise SendFailed("Gmail refused it")


# ------------------------------------------------------------- process ---

def _live_now() -> bool:
    with engine.connect() as conn:
        return sa.sending_live(conn)


def _claim(send_id: int, now: datetime) -> bool:
    with engine.begin() as conn:
        return conn.execute(update(draft_sends).where(draft_sends.c.id == send_id, draft_sends.c.state == "queued")
                            .values(state="sending", started_at=now,
                                    attempts=draft_sends.c.attempts + 1)).rowcount == 1


def _finish(send_id: int, state: str, now: datetime, **vals) -> None:
    with engine.begin() as conn:
        conn.execute(update(draft_sends).where(draft_sends.c.id == send_id).values(
            state=state, finished_at=now, **vals))


def _send_back(s, row, why: str, now: datetime) -> dict:
    """Something changed: nothing is sent, the draft goes back to draft with the reason."""
    with engine.begin() as conn:
        conn.execute(update(draft_sends).where(draft_sends.c.id == s.id).values(
            state="returned", finished_at=now, result=why[:500], ended_by="scanner"))
        if row is not None and row.state == "approved":
            conn.execute(update(contract_drafts).where(contract_drafts.c.id == row.id).values(
                state="draft", needs_work=f"sent back: {why}"[:500], updated_by="scanner", updated_at=now))
        if row is not None:
            sa.event(conn, row, "returned", "scanner", "scanner", now, send_id=s.id, content_hash=s.content_hash,
                     notice_version=s.notice_version, detail={"why": why})
    return {"id": s.id, "state": "returned", "why": why}


def _to_julio(s, row, reasons: list[dict], now: datetime) -> dict:
    """A small reply that can't go by itself any more: nothing is sent, and the draft
    waits, ready, in Julio's queue with the reasons on it."""
    why = "; ".join(r["reason"] for r in reasons)
    with engine.begin() as conn:
        conn.execute(update(draft_sends).where(draft_sends.c.id == s.id).values(
            state="dry_run" if s.dry_run else "returned", finished_at=now, ended_by="scanner",
            result=("would have gone to Julio: " if s.dry_run else "went to Julio: ") + why[:470]))
        # Only while it's still the text that was checked; an edit already moved it on.
        conn.execute(update(contract_drafts).where(contract_drafts.c.id == row.id,
                                                   contract_drafts.c.state == "small_reply").values(
            state="ready", updated_by="scanner", updated_at=now))
        send_lane.record_for_julio(conn, row, reasons, s.approved_by, now, send_id=s.id)
    return {"id": s.id, "state": "dry_run" if s.dry_run else "returned", "why": why}


def _audit_lane(s, row, msg, body: str, out: dict, now: datetime) -> None:
    """One audit log row per small reply sent without approval: who, when, to whom,
    which contract and draft, and the hash of the exact text."""
    audit.write(dict(
        at=now, actor=s.approved_by[:64], actor_kind="bot", event="SEND small reply (no approval)", method="SEND",
        path=f"/drafts/{row.id}/small-reply", notice_id=row.notice_id, status=200,
        request={"draft_id": row.id, "send_id": s.id, "contract": row.notice_id, "kind": row.kind,
                 "to": list(row.to_addrs or []), "cc": list(row.cc_addrs or []), "subject": msg["Subject"],
                 "text_sha256": text_hash(body), "content_hash": s.content_hash},
        response={"gmail_message_id": out.get("id"), "gmail_thread_id": out.get("threadId"),
                  "sent_from": str(msg["From"])}))


def text_hash(body: str) -> str:
    return hashlib.sha256((body or "").encode()).hexdigest()


def plain_text(msg: EmailMessage) -> str:
    """The plain-text part exactly as it goes out, footer included."""
    return msg.get_body(preferencelist=("plain",)).get_content().rstrip("\n")


def _log_outbound(conn, row, subject: str, now: datetime, lane_bot: Optional[str] = None) -> None:
    how = f"by {settings.display_name(lane_bot)}, small reply without approval" if lane_bot else "after approval"
    addrs = set(sa.recipients(row))
    for c in conn.execute(select(outreach_contacts.c.id, outreach_contacts.c.email)
                          .where(outreach_contacts.c.notice_id == row.notice_id)):
        if c.email and c.email.strip().lower() in addrs:
            conn.execute(insert(outreach_messages).values(
                contact_id=c.id, notice_id=row.notice_id, sent_at=now, direction="outbound",
                summary=f"Sent by the scanner {how}: {subject}"[:500], created_by="scanner", created_at=now))


def process(s, gmail: Optional[GmailSender] = None, now: Optional[datetime] = None) -> dict:
    """Recheck and send (or, in a dry run, log) one claimed draft_sends row."""
    now = now or utcnow()
    dry, lane = bool(s.dry_run), bool(s.lane)
    reasons: list[dict] = []          # why a small reply goes to Julio instead
    with engine.connect() as conn:
        row = conn.execute(select(contract_drafts).where(contract_drafts.c.id == s.draft_id)).first()
        if row is None:
            why = "the draft is gone"
        elif not dry and row.state != ("small_reply" if lane else "approved"):
            why = f"the draft is {row.state.replace('_', ' ')}, not {'waiting to go out' if lane else 'approved'}"
        elif sa.hash_of(conn, row) != s.content_hash:
            why = "the draft changed after it was approved"
        elif row.reply_to_message_id and not row.gmail_thread_id:
            why = "a reply needs its Gmail thread id so it lands in the right thread"
        elif lane:
            reasons = send_lane.decide(conn, row, s.approved_by, now, when=now, dry_run=dry, skip_send_id=s.id,
                                       approved_version=s.notice_version)
            why = None
        else:
            why = sa.problems(conn, row, now, dry, when=now, approved_version=s.notice_version, skip_send_id=s.id)
        files: list[dict] = []
        if not why:
            try:
                files = sa.files_of(conn, row)
                why = check_files(files)
            except send_rules.RuleError as e:
                why = str(e)
    if not why and not reasons and not dry and not _live_now():
        with engine.begin() as conn:        # switch went off while it waited: put it back, untouched
            conn.execute(update(draft_sends).where(draft_sends.c.id == s.id).values(state="queued", started_at=None))
        return {"id": s.id, "state": "queued", "why": "sending is switched off"}
    if not why and not reasons and not s.send_now and sa.next_send_time(now) > now:
        later = sa.next_send_time(now)
        with engine.begin() as conn:
            conn.execute(update(draft_sends).where(draft_sends.c.id == s.id).values(
                state="queued", started_at=None, send_after=later))
        return {"id": s.id, "state": "queued", "why": "outside business hours"}
    foot = footer()
    if not why and not dry and foot is None:
        why = "Julio's branded footer isn't set up on the scanner (SCANNER_SEND_FOOTER_FILE)"
    thread = None
    g = None
    if not why and row.gmail_thread_id and (not dry or scanner_configured()):
        try:
            g = gmail or GmailSender()
            thread = thread_info(g, row.gmail_thread_id, as_utc(row.ready_at or row.updated_at), mailbox(),
                                 reply_to=row.reply_to_message_id)
            if thread["reply_after_ready"]:
                why = f"a reply came in from {thread['reply_after_ready']} after it was marked ready"
        except (MailboxError, httpx.HTTPError) as e:
            why = f"couldn't read the Gmail thread: {e}"
    if lane and row is not None:
        if why:
            reasons.append(send_rules.flag("check", why))
        elif not reasons:
            reasons = lane_thread_reasons(row, thread, now)
        if reasons:
            return _to_julio(s, row, reasons, now)
    sent: dict = {}
    if dry:
        with engine.begin() as conn:
            if not why:
                try:
                    msg = build_message(row, mailbox(), files, foot, s.send_key, thread)
                    size = len(msg.as_bytes())
                    sent = {"sent_subject": str(msg["Subject"]), "sent_body": plain_text(msg)}
                except OSError as e:
                    why, size = f"couldn't read an attached file: {e}", 0
            result = f"would have been sent back: {why}" if why else \
                f"would have sent to {', '.join(sa.recipients(row))}"
            conn.execute(update(draft_sends).where(draft_sends.c.id == s.id).values(
                state="dry_run", finished_at=now, result=result[:500], ended_by="scanner", **sent))
            if row is not None:
                sa.event(conn, row, "dry_run_returned" if why else "dry_run_would_send", "scanner", "scanner", now,
                         send_id=s.id, content_hash=s.content_hash, notice_version=s.notice_version,
                         detail={"why": why} if why else {"bytes": size, "footer": bool(foot),
                                                           "threaded": bool(thread), "files": len(files)})
        return {"id": s.id, "state": "dry_run", "why": why}
    if why:
        return _send_back(s, row, why, now)
    try:
        if not scanner_configured():
            raise SendFailed("the scanner has no Google sign-in for the mailbox (SCANNER_GMAIL_* not set)")
        g = g or gmail or GmailSender()
        box = mailbox()
        signed_in = g.address()
        if signed_in != box:
            raise SendFailed(f"the Google sign-in is {signed_in or 'unknown'}, not {box}")
        msg = build_message(row, box, files, foot, s.send_key, thread)
        out = send_once_more_if_clear(g, msg.as_bytes(), row.gmail_thread_id)
    except (SendFailed, MailboxError, OSError, httpx.HTTPError) as e:
        unclear = getattr(e, "unclear", False)
        if lane and not unclear:          # it surely didn't go: Julio decides
            return _to_julio(s, row, [send_rules.flag("send_failed", f"the scanner tried to send it and couldn't: {e}")], now)
        with engine.begin() as conn:
            conn.execute(update(draft_sends).where(draft_sends.c.id == s.id).values(
                state="failed", finished_at=now, result=str(e)[:500], ended_by="scanner"))
            conn.execute(update(contract_drafts).where(contract_drafts.c.id == row.id).values(
                state="send_failed", needs_work=f"send failed: {e}"[:500], updated_by="scanner", updated_at=now))
            sa.event(conn, row, "send_failed", "scanner", "scanner", now, send_id=s.id, content_hash=s.content_hash,
                     notice_version=s.notice_version, detail={"why": str(e), "unclear": unclear})
        return {"id": s.id, "state": "failed", "why": str(e)}
    body = plain_text(msg)
    with engine.begin() as conn:
        conn.execute(update(draft_sends).where(draft_sends.c.id == s.id).values(
            state="sent", finished_at=utcnow(), sent_subject=str(msg["Subject"]), sent_body=body, gmail_message_id=str(out.get("id") or "")[:128] or None,
            gmail_thread_id=str(out.get("threadId") or "")[:64] or None, result="sent", ended_by="scanner"))
        conn.execute(update(contract_drafts).where(contract_drafts.c.id == row.id).values(
            state="sent", needs_work=None, updated_by="scanner", updated_at=now))
        _log_outbound(conn, row, msg["Subject"], now, s.approved_by if lane else None)
        sa.event(conn, row, "lane_sent" if lane else "sent", "scanner", "scanner", now, send_id=s.id, content_hash=s.content_hash,
                 notice_version=s.notice_version,
                 detail={"gmail_message_id": out.get("id"), "gmail_thread_id": out.get("threadId"),
                         **({"sent_by": s.approved_by, "approval": "none, small reply"} if lane else
                            {"approved_by": sa.approver_name(s.approved_by, s.on_behalf_of)}),
                         "text_sha256": text_hash(body), "files": len(files)})
    if lane:
        _audit_lane(s, row, msg, body, out, now)
    return {"id": s.id, "state": "sent"}


def tick(now: Optional[datetime] = None, gmail: Optional[GmailSender] = None) -> list[dict]:
    """Called by the worker every 30 seconds."""
    m = sa.mode()
    if m == "off":
        return []
    now = now or utcnow()
    with engine.connect() as conn:
        live = sa.sending_live(conn)
        q = select(draft_sends).where(draft_sends.c.state == "queued", draft_sends.c.send_after <= now)
        if not live:
            q = q.where(draft_sends.c.dry_run.is_(True))
        due = conn.execute(q.order_by(draft_sends.c.send_after, draft_sends.c.id).limit(BATCH)).all()
    out = []
    for s in due:
        if not _claim(s.id, now):
            continue                  # someone else took it
        with engine.connect() as conn:
            s = conn.execute(select(draft_sends).where(draft_sends.c.id == s.id)).one()
        try:
            out.append(process(s, gmail=gmail, now=now))
        except Exception as e:        # never leave a claimed row looking like it might still send
            _finish(s.id, "failed", now, result=f"scanner error: {type(e).__name__}"[:500], ended_by="scanner")
            with engine.begin() as conn:
                conn.execute(update(contract_drafts).where(
                    contract_drafts.c.id == s.draft_id, contract_drafts.c.state.in_(QUEUED_STATES)).values(
                    state="send_failed", needs_work="the scanner stopped while sending it; check julio@'s Sent "
                                                    "folder before approving it again",
                    updated_by="scanner", updated_at=now))
            out.append({"id": s.id, "state": "failed", "why": str(e)})
    return out


def stuck(now: Optional[datetime] = None, minutes: int = 15) -> list[dict]:
    """Sends left in `sending` (the worker stopped mid-send). Never retried by
    themselves: Julio checks his Sent folder."""
    now = now or utcnow()
    with engine.connect() as conn:
        return [sa._send_out(s) for s in conn.execute(select(draft_sends).where(
            draft_sends.c.state == "sending", draft_sends.c.started_at < now - timedelta(minutes=minutes)))]


# -------------------------------------------------------------- shadow ---

def shadow(now: Optional[datetime] = None, gmail: Optional[GmailSender] = None) -> dict:
    """Dry run only: check every ready draft from Julio's mailbox as if it had been
    approved right now, and log the verdict. Sends nothing, changes no draft."""
    now = now or utcnow()
    counts = {"would_send": 0, "would_send_back": 0}
    with engine.begin() as conn:
        rows = conn.execute(select(contract_drafts).where(contract_drafts.c.state == "ready")
                            .order_by(contract_drafts.c.id)).all()
        for row in rows:
            if sa.scope_problem(row):
                continue
            why = sa.problems(conn, row, now, True, when=sa.next_send_time(now))
            if not why and row.reply_to_message_id and not row.gmail_thread_id:
                why = "a reply needs its Gmail thread id so it lands in the right thread"
            counts["would_send_back" if why else "would_send"] += 1
            sa.event(conn, row, "dry_run_shadow", "scanner", "scanner", now, content_hash=sa.hash_of(conn, row),
                     detail={"why": why} if why else {"would_send": True})
    return counts


def shadow_tick(now: Optional[datetime] = None) -> Optional[dict]:
    """Once a day, just before the 4 AM drop, while SCANNER_SEND_MODE=dry_run."""
    from zoneinfo import ZoneInfo
    if sa.mode() != "dry_run":
        return None
    tz = ZoneInfo(settings.tz)
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    if now.hour < settings.drafts_hour:
        return None
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    with engine.begin() as conn:
        if conn.execute(select(runs.c.id).where(runs.c.job == SHADOW_JOB, runs.c.started_at >= midnight)).first():
            return None
        rid = conn.execute(insert(runs).values(job=SHADOW_JOB, started_at=utcnow(), status="running")
                           ).inserted_primary_key[0]
    try:
        res, status = shadow(), "ok"
    except Exception as e:
        res, status = {"error": str(e)[:300]}, "failed"
    with engine.begin() as conn:
        conn.execute(update(runs).where(runs.c.id == rid).values(status=status, stats=res, finished_at=utcnow()))
    return res
