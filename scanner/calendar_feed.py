"""Deadlines as a calendar feed Julio subscribes to (Google Calendar, Apple, Outlook).

GET /calendar/{SCANNER_CALENDAR_TOKEN}.ics lists every active deadline-ladder row
(DUE, QUESTIONS, SITE_VISIT, ORAL, AMENDMENT_ACK, OTHER) on notices Julio marked
Bid or Interested (SCANNER_CALENDAR_LABELS). Calendar apps can't send a login, so
the long random token in the address is the key: the feed is off (404) until
SCANNER_CALENDAR_TOKEN is set, and a new token turns the old address off.
Each deadline keeps the same UID across changes, so a moved date moves the event
instead of adding a second one. Google refreshes subscribed calendars on its own
schedule (usually every few hours), so the scanner's own alerts stay the fast path.
"""
from __future__ import annotations

import hmac
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote

from sqlalchemy import func, select

from . import lead_link
from .config import settings
from .db import as_utc, engine, feedback, notice_deadlines, opportunities
from .erate.backfill import visible_clause

KIND_TEXT = {
    "DUE": "Offer due", "QUESTIONS": "Questions due", "SITE_VISIT": "Site visit", "ORAL": "Oral presentation",
    "AMENDMENT_ACK": "Acknowledge amendment", "OTHER": "Deadline",
}
LENGTH = {"SITE_VISIT": timedelta(hours=2), "ORAL": timedelta(hours=1)}
PAST_DAYS = 30           # keep recent past events so the calendar shows what just passed


def token_ok(token: str) -> bool:
    want = settings.calendar_token
    return bool(want) and hmac.compare_digest(token.encode(), want.encode())


def _labels() -> dict[str, str]:
    """Julio's current answer per notice (his own, or a bot's that counts as his)."""
    from .bidrecord import julio_answered
    latest = (select(feedback.c.notice_id, func.max(feedback.c.id).label("fid"))
              .where(julio_answered()).group_by(feedback.c.notice_id).subquery())
    with engine.connect() as conn:
        return dict(conn.execute(select(feedback.c.notice_id, feedback.c.label)
                                 .join(latest, latest.c.fid == feedback.c.id)).all())


def events(now: Optional[datetime] = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    wanted = {n for n, label in _labels().items() if label in settings.calendar_labels}
    from .debrief import active_notice_ids
    with engine.connect() as conn:
        wanted |= active_notice_ids(conn)      # a debrief deadline shows even after a lost label
    if not wanted:
        return []
    with engine.connect() as conn:
        rows = conn.execute(
            select(notice_deadlines.c.notice_id, notice_deadlines.c.kind, notice_deadlines.c.slot,
                   notice_deadlines.c.at, notice_deadlines.c.label, notice_deadlines.c.confidence,
                   notice_deadlines.c.version, opportunities.c.title, opportunities.c.solicitation_number,
                   opportunities.c.link)
            .join(opportunities, opportunities.c.notice_id == notice_deadlines.c.notice_id)
            .where(notice_deadlines.c.active.is_(True), notice_deadlines.c.notice_id.in_(sorted(wanted)),
                   notice_deadlines.c.at >= now - timedelta(days=PAST_DAYS), visible_clause())
            .order_by(notice_deadlines.c.at)).all()
        edited = lead_link.edits(conn, {r.notice_id for r in rows})
    out = []
    for r in rows:
        at = as_utc(r.at)
        link, _ = lead_link.effective(r.link, edited.get(r.notice_id, {}))
        what = KIND_TEXT.get(r.kind, r.kind.title())
        lines = [x for x in (
            r.solicitation_number and f"Solicitation {r.solicitation_number}",
            r.label if r.label and r.label != what else None,
            "Time assumed from a date with no time: check the notice." if r.confidence == "LOW" else None,
            f"Scanner: {settings.public_base_url.rstrip('/')}/app/#/opp/{r.notice_id}",
            link and f"SAM: {link}",
        ) if x]
        out.append({
            "uid": uid(r.notice_id, r.kind, r.slot),
            "start": at, "end": at + LENGTH.get(r.kind, timedelta(minutes=30)),
            "summary": f"{what}: {r.title or r.notice_id}", "description": "\n".join(lines),
            "sequence": int(r.version or 1),
        })
    return out


def uid(notice_id: str, kind: str, slot: Optional[str]) -> str:
    """Stable per (notice, kind, slot), so a moved date updates the same event.
    The empty slot and a slot named "main" must not share a UID."""
    base = f"{notice_id}-{kind}"
    return f"{base}@pd-scanner" if not slot else f"{base}-slot-{quote(slot, safe='')}@pd-scanner"


def _esc(s: str) -> str:
    return (s.replace("\\", "\\\\").replace(";", "\;").replace(",", "\\,")
            .replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", ""))


def _fold(line: str) -> str:
    """RFC 5545: lines over 75 octets continue on the next line after a space."""
    out, cur = [], ""
    for ch in line:
        if len((cur + ch).encode()) > 75:
            out.append(cur)
            cur = " " + ch
        else:
            cur += ch
    out.append(cur)
    return "\r\n".join(out)


def _ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def ics(now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Pardo Digital//PD Scanner//EN", "CALSCALE:GREGORIAN",
             "METHOD:PUBLISH", "X-WR-CALNAME:PD Scanner deadlines", "X-WR-TIMEZONE:America/New_York",
             "REFRESH-INTERVAL;VALUE=DURATION:PT1H", "X-PUBLISHED-TTL:PT1H"]
    for e in events(now):
        lines += ["BEGIN:VEVENT", f"UID:{e['uid']}", f"DTSTAMP:{_ts(now)}", f"DTSTART:{_ts(e['start'])}",
                  f"DTEND:{_ts(e['end'])}", f"SEQUENCE:{e['sequence']}", f"SUMMARY:{_esc(e['summary'])}",
                  f"DESCRIPTION:{_esc(e['description'])}", "TRANSP:TRANSPARENT", "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(x) for x in lines) + "\r\n"
