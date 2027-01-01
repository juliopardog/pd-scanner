"""E-Rate catch-up ("backfill") leads: stored, but kept off every default surface.

Until PR 130 the daily sync dropped Form 470s that were never amended, so its first run
afterwards adds many older open forms at once. Those leads are stored with
`opportunities.backfill` true and stay hidden from lists, counts, alerts and the digest
until `backfill_promoted_at` is set, by `promote()` (score and due date) or by
`unhide_on_label()` (someone marked it). See "Backfill guard" in README.md.

Every surface uses the predicate here: `visible_clause()` in a query that joins
opportunities, `hidden_select()` in one that doesn't, `hidden_ids()` for plain id lists.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Any, Optional

from sqlalchemy import and_, delete, func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError

from .. import effective_deadline
from ..config import load_profiles, settings
from ..db import app_settings, as_utc, engine, opportunities as opp, scores, utcnow
from .filters import ET, function_tag, is_current, parse_when

CUTOVER_KEY = "erate_backfill_cutover"
PROMOTE_SCORE = 55
PROMOTE_DAYS = 7
# backfill_promoted_reason; a label writes "labeled <label> by <who>".
SCORE, QUIET = "score", "first_wave_quiet"
# app_settings key (plus the profile id): the first wave's one summary email was sent.
WAVE_EMAIL_KEY = "erate_first_wave_email"

# When a lead became new to Julio and the bots: a promoted lead counts from its promotion.
NEW_SINCE = func.coalesce(opp.c.backfill_promoted_at, opp.c.first_seen_at)


# ---- the predicate ----------------------------------------------------------

def hidden_clause():
    return and_(opp.c.backfill.is_(True), opp.c.backfill_promoted_at.is_(None))


def visible_clause():
    return or_(opp.c.backfill.is_(None), opp.c.backfill.is_(False), opp.c.backfill_promoted_at.isnot(None))


def hidden_select():
    """Subquery of hidden notice ids, for `scores.c.notice_id.notin_(hidden_select())`."""
    return select(opp.c.notice_id).where(hidden_clause())


def hidden_ids(conn) -> set[str]:
    return set(conn.execute(hidden_select()).scalars())


def is_hidden_backfill(row: Any) -> bool:
    """The same test on one opportunities row (a mapping)."""
    return bool(row.get("backfill")) and row.get("backfill_promoted_at") is None


def counts(conn) -> dict:
    """{waiting, promoted} for GET /system."""
    waiting = conn.execute(select(func.count()).select_from(opp).where(hidden_clause())).scalar() or 0
    total = conn.execute(select(func.count()).select_from(opp).where(opp.c.backfill.is_(True))).scalar() or 0
    return {"waiting": waiting, "promoted": total - waiting}


# ---- tagging (the sync's new inserts only) -----------------------------------

def _stored_cutover(conn) -> Optional[datetime]:
    value = conn.execute(select(app_settings.c.value).where(app_settings.c.key == CUTOVER_KEY)).scalar()
    return as_utc(datetime.fromisoformat(value)) if value else None


def cutover(now: datetime, dry_run: bool = False) -> datetime:
    """When this code first synced. Recorded once and never moved; a dry run records nothing."""
    with engine.begin() as conn:
        stored = _stored_cutover(conn)
        if stored is not None or dry_run:
            return stored or as_utc(now)
        try:
            with conn.begin_nested():
                conn.execute(insert(app_settings).values(
                    key=CUTOVER_KEY, value=as_utc(now).isoformat(), created_at=utcnow()))
        except IntegrityError:          # another run recorded it at the same moment: theirs counts
            pass
        return _stored_cutover(conn)


def old_filter_matched(basic: dict, services: list[dict]) -> bool:
    """Would the sync before PR 130 have kept this form? It needed a Current Basic Information
    row and a Current Category 2 hardware line. Pass the latest row and `group_services` rows."""
    return is_current(basic) and any(is_current(r) and function_tag(r.get("function")) for r in services)


def reason_for(basic: dict, services: list[dict], cutover_at: datetime) -> Optional[str]:
    """Why a new lead for this form is a catch-up lead, or None when it is a normal one."""
    certified = parse_when(basic.get("certified_datetime"))
    if old_filter_matched(basic, services) or (certified is not None and certified >= cutover_at):
        return None
    return ("E-Rate catch-up: never-amended Form 470 certified before "
            f"{as_utc(cutover_at).astimezone(ET):%Y-%m-%d %H:%M} ET")


def past_due(basic: dict, fields: dict, now: datetime) -> bool:
    """The contract date or the due date is before today in Eastern time."""
    today = as_utc(now).astimezone(ET).date()
    dates = (parse_when(basic.get("allowable_contract_date")), as_utc(fields.get("response_deadline")))
    return any(d is not None and d.astimezone(ET).date() < today for d in dates)


# ---- promotion --------------------------------------------------------------

def _mark_notified(conn, notice_id: str, channels: tuple[str, ...], detail: str) -> None:
    """Record these alerts as already handled, so notify never sends them for this version."""
    from ..notify import _record
    row = dict(conn.execute(select(opp.c.notice_id, opp.c.title, opp.c.solicitation_number, opp.c.version,
                                   opp.c.alert_version).where(opp.c.notice_id == notice_id)).mappings().one())
    for pid in load_profiles():
        for channel in channels:
            _record(conn, row, pid, channel, "skipped", detail)


def unhide_on_label(conn, notice_id: str, label: str, actor: str, now: Optional[datetime] = None) -> bool:
    """A hidden lead someone marks bid, research or interested becomes an ordinary lead, in the
    label's own transaction. They already know about it, so no match webhook or instant email
    is sent. Any other label, or any other lead: nothing happens."""
    from ..review_gate import MARKED_LABELS
    if label not in MARKED_LABELS:
        return False
    reason = f"labeled {label} by {actor}"
    if not conn.execute(update(opp).where(opp.c.notice_id == notice_id, hidden_clause()).values(
            backfill_promoted_at=as_utc(now) or utcnow(), backfill_promoted_reason=reason)).rowcount:
        return False
    _mark_notified(conn, notice_id, ("webhook", "email"), f"E-Rate catch-up lead {reason}")
    return True


def in_first_wave(conn, now: datetime) -> bool:
    """Is `now` within SCANNER_ERATE_BACKFILL_FIRST_WAVE_HOURS of the stored cutover?"""
    start = _stored_cutover(conn)
    return start is not None and now < start + timedelta(hours=settings.erate_backfill_first_wave_hours)


def claim_wave_email(conn, profile_id: str) -> bool:
    """True for the one caller that may send the first wave's summary email. Commit before
    sending: a crash in between then means no email, never a second one."""
    try:
        with conn.begin_nested():
            conn.execute(insert(app_settings).values(
                key=f"{WAVE_EMAIL_KEY}:{profile_id}"[:64], value=utcnow().isoformat(), created_at=utcnow()))
        return True
    except IntegrityError:
        return False


def wave_email_claimed(conn, profile_id: str) -> bool:
    return conn.execute(select(app_settings.c.key).where(
        app_settings.c.key == f"{WAVE_EMAIL_KEY}:{profile_id}"[:64])).first() is not None


def release_wave_email(conn, profile_id: str) -> None:
    """The send failed: the next run may try again."""
    conn.execute(delete(app_settings).where(app_settings.c.key == f"{WAVE_EMAIL_KEY}:{profile_id}"[:64]))


def _due_day(row) -> Optional[date]:
    """The lead's due date in Eastern time, else its allowable contract date."""
    due = as_utc(effective_deadline.of(row)[0])
    if due is None:
        try:
            due = parse_when(json.loads(row.raw_json or "{}")["basic"]["allowable_contract_date"])
        except (ValueError, KeyError, TypeError):
            return None
    return due.astimezone(ET).date() if due else None


def promote(now: Optional[datetime] = None, dry_run: bool = False) -> list[str]:
    """Surface hidden leads scoring PROMOTE_SCORE or more and due PROMOTE_DAYS or more days out.

    From then on the lead is an ordinary match: it has no `notifications` row yet, so the next
    notify.run sends its webhook once and puts every lead promoted since the last run in one
    instant email. In the first wave the minimum score is a setting, and when quiet is on
    (the default) the webhook is recorded as handled here and notify.run sends at most one
    summary email for the whole wave. Returns the promoted ids."""
    now = as_utc(now) or utcnow()
    today = now.astimezone(ET).date()
    out = []
    with engine.begin() as conn:
        wave = in_first_wave(conn, now)
        reason = QUIET if wave and settings.erate_backfill_quiet_promote else SCORE
        min_score = settings.erate_backfill_first_wave_min_score if wave else PROMOTE_SCORE
        good = select(scores.c.notice_id).where(scores.c.score >= min_score)
        rows = conn.execute(select(opp.c.notice_id, opp.c.response_deadline, opp.c.posted_at, opp.c.raw_json)
                            .where(hidden_clause(), opp.c.notice_id.in_(good)).order_by(opp.c.notice_id)).all()
        for r in rows:
            day = _due_day(r)
            if day is None or (day - today).days < PROMOTE_DAYS:
                continue
            if dry_run or conn.execute(update(opp).where(opp.c.notice_id == r.notice_id, hidden_clause())
                                       .values(backfill_promoted_at=now,
                                               backfill_promoted_reason=reason)).rowcount:
                out.append(r.notice_id)
                if reason == QUIET and not dry_run:
                    _mark_notified(conn, r.notice_id, ("webhook",), "E-Rate catch-up, quiet first wave")
    return out
