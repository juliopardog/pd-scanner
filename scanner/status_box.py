"""The status box on the Brief's Pursuing and Interested tabs (Julio, Dec 27).

New keeps BidSculper's fit box. Once a contract is being pursued or watched, its
card shows where it stands instead, so Julio doesn't have to ask anyone:

- last action: what was last done on this contract;
- waiting on: what or who we are waiting on;
- next step, with the day it is due;
- who updated the box and when (stamped by the scanner, never sent).

Bots (or Julio) write it with PUT /opportunities/{id}/status-box each time they
work on the contract. The text is kept in the contract work record
(contract_work_records: last_action, waiting_on, next_step, next_step_due), every
change writes a contract_work_record_history row, and the request is in the audit
log like every other write. The box turns yellow (stale) when nobody has updated
it in SCANNER_STATUS_BOX_STALE_DAYS days (default 3), or when a bot changed
something else on the contract after the box's last update.

Reading never writes. Nothing here changes a lead, its status or its label.
"""
from __future__ import annotations

import os
import re
from datetime import date, datetime, timedelta
from typing import Callable, Iterable, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, insert, select, update
from sqlalchemy.exc import IntegrityError

from .db import (
    as_utc, audit_log, contract_work_record_history, contract_work_records, engine, opportunities, utcnow,
)
from .deadlines import ET
from .sensitive import contains_secret

BOX_FIELDS = ("last_action", "waiting_on", "next_step", "next_step_due")
TEXT_MAX = 280            # a summary, not a report: the card shows each line whole
ROUTE_SUFFIX = "/status-box"
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class StatusBoxError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def stale_days() -> float:
    try:
        return max(0.0, float(os.getenv("SCANNER_STATUS_BOX_STALE_DAYS", "3") or 3))
    except ValueError:
        return 3.0


def _iso(dt: Optional[datetime]) -> Optional[str]:
    dt = as_utc(dt)
    return dt.isoformat() if dt else None


def _day_display(day: Optional[str]) -> Optional[str]:
    if not day:
        return None
    try:
        d = date.fromisoformat(day)
    except ValueError:
        return day
    return f"{d:%a %b} {d.day}"


def build(rec: Optional[dict], bot_touch: Optional[tuple] = None, now: Optional[datetime] = None) -> dict:
    """The box for one work record row (or None). `bot_touch` is (bot, at) for the
    latest bot write on this contract other than the box itself, if any."""
    rec = rec or {}
    now = as_utc(now) or utcnow()
    at = as_utc(rec.get("status_box_at"))
    out = {f: rec.get(f) for f in BOX_FIELDS}
    out["next_step_due_display"] = _day_display(out["next_step_due"])
    today = now.astimezone(ET).date().isoformat()
    out["next_step_overdue"] = bool(out["next_step_due"] and out["next_step_due"] < today)
    out["updated_by"] = rec.get("status_box_by")
    out["updated_at"] = _iso(at)
    out["empty"] = at is None
    out["stale"], out["stale_why"] = False, None
    if at is not None:
        limit = stale_days()
        touch_by, touch_at = bot_touch or (None, None)
        touch_at = as_utc(touch_at)
        if touch_at is not None and touch_at > at:
            out["stale"] = True
            out["stale_why"] = f"{touch_by} worked on this contract after the box's last update"
        elif now - at >= timedelta(days=limit):
            out["stale"] = True
            n = int(limit) if float(limit).is_integer() else limit
            out["stale_why"] = f"Not updated in {n} day{'' if n == 1 else 's'}"
    return out


def _bot_touches(conn, ids: Iterable[str]) -> dict[str, tuple]:
    """Latest successful bot write per contract, the status box itself left out."""
    ids = [i for i in set(ids) if i]
    if not ids:
        return {}
    latest = (select(audit_log.c.notice_id, func.max(audit_log.c.at).label("at"))
              .where(audit_log.c.notice_id.in_(ids), audit_log.c.actor_kind == "bot",
                     audit_log.c.status < 400, audit_log.c.method.notin_(("GET", "HEAD", "OPTIONS")),
                     ~audit_log.c.event.like(f"%{ROUTE_SUFFIX}"))
              .group_by(audit_log.c.notice_id).subquery())
    rows = conn.execute(select(audit_log.c.notice_id, audit_log.c.actor, audit_log.c.at)
                        .join(latest, (audit_log.c.notice_id == latest.c.notice_id) & (audit_log.c.at == latest.c.at)))
    return {r.notice_id: (r.actor, r.at) for r in rows}


def for_notices(ids: Iterable[str]) -> dict[str, dict]:
    """{notice_id: box} for these contracts (an empty box when none was written)."""
    ids = list(dict.fromkeys(i for i in ids if i))
    if not ids:
        return {}
    with engine.connect() as conn:
        recs = {r.notice_id: dict(r._mapping) for r in conn.execute(
            select(contract_work_records).where(contract_work_records.c.notice_id.in_(ids)))}
        with_box = [i for i, r in recs.items() if r.get("status_box_at") is not None]
        touches = _bot_touches(conn, with_box)
    now = utcnow()
    return {i: build(recs.get(i), touches.get(i), now) for i in ids}


def attach(items: list[dict]) -> None:
    """Add `status_box` to opportunity list rows. Never breaks a list."""
    try:
        boxes = for_notices([it["notice_id"] for it in items])
    except Exception:
        boxes = {}
    for it in items:
        it["status_box"] = boxes.get(it["notice_id"])


def get(notice_id: str) -> dict:
    with engine.connect() as conn:
        if conn.execute(select(opportunities.c.notice_id)
                        .where(opportunities.c.notice_id == notice_id)).first() is None:
            raise StatusBoxError(404, "notice not found")
    return {"notice_id": notice_id, **for_notices([notice_id])[notice_id]}


def put(notice_id: str, values: dict, author: str) -> dict:
    """Write the box. last_action and waiting_on always; next_step and next_step_due
    when sent (null clears). Stamps who and when even if nothing changed."""
    try:
        changed = _write(notice_id, values, author)
    except IntegrityError:          # another writer started this record at the same moment
        changed = _write(notice_id, values, author)
    out = get(notice_id)
    out["changed"] = sorted(changed)
    return out


def _write(notice_id: str, values: dict, author: str) -> dict:
    now = utcnow()
    with engine.begin() as conn:
        if conn.execute(select(opportunities.c.notice_id)
                        .where(opportunities.c.notice_id == notice_id)).first() is None:
            raise StatusBoxError(404, "notice not found")
        r = conn.execute(select(contract_work_records).where(contract_work_records.c.notice_id == notice_id)
                         .with_for_update()).first()
        cur = dict(r._mapping) if r else {}
        diff = {f: v for f, v in values.items() if f in BOX_FIELDS and cur.get(f) != v}
        stamp = {"status_box_by": author, "status_box_at": now}
        if not cur:
            conn.execute(insert(contract_work_records).values(
                notice_id=notice_id, updated_by=author, created_at=now, updated_at=now, **stamp, **diff))
        else:
            extra = {"updated_by": author, "updated_at": now} if diff else {}
            conn.execute(update(contract_work_records).where(contract_work_records.c.notice_id == notice_id)
                         .values(**stamp, **extra, **diff))
        for f, v in diff.items():
            conn.execute(insert(contract_work_record_history).values(
                notice_id=notice_id, field=f, old_value=cur.get(f), new_value=v, changed_by=author,
                changed_at=now))
    return diff


# ---- HTTP ----

class StatusBoxPut(BaseModel):
    """last_action and waiting_on every time. next_step and next_step_due when they
    change (leave them out to keep what's there; null clears). Who and when are
    stamped by the scanner."""
    model_config = ConfigDict(extra="forbid")
    last_action: str = Field(..., max_length=TEXT_MAX,
                             description="What was last done on this contract, in one line")
    waiting_on: str = Field(..., max_length=TEXT_MAX,
                            description="What or who we are waiting on (\"Nothing\" if nothing)")
    next_step: Optional[str] = Field(default=None, max_length=TEXT_MAX, description="The next step, in one line")
    next_step_due: Optional[str] = Field(default=None, description="Day the next step is due, YYYY-MM-DD (Eastern)")

    @field_validator("last_action", "waiting_on", "next_step", mode="before")
    @classmethod
    def _text(cls, v, info):
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("must be text")
        v = " ".join(v.split())
        if not v and info.field_name in ("last_action", "waiting_on"):
            raise ValueError(f"{info.field_name} can't be empty; write \"Nothing\" if there is nothing")
        if v and contains_secret(v):
            raise ValueError("never put a password, PIN, sign-in code or key in the status box")
        return v or None

    @field_validator("next_step_due", mode="before")
    @classmethod
    def _day(cls, v):
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        v = str(v).strip()[:10] if isinstance(v, str) and "T" in v else str(v).strip()
        if not _DAY.match(v):
            raise ValueError("next_step_due must be a day as YYYY-MM-DD")
        try:
            date.fromisoformat(v)
        except ValueError:
            raise ValueError("next_step_due must be a real day as YYYY-MM-DD") from None
        return v


def make_router(auth: Callable, auth_readonly: Callable, canonical: Callable[[str], str]) -> APIRouter:
    r = APIRouter(tags=["status box"])

    def fail(e: Exception):
        if isinstance(e, StatusBoxError):
            raise HTTPException(e.status, e.message) from None
        raise e

    @r.get("/opportunities/{notice_id}/status-box")
    def read(notice_id: str, who=Depends(auth_readonly)) -> dict:
        """The contract's status box: last action, waiting on, next step and its due
        day, who updated it and when, and whether it is stale. Writes nothing."""
        try:
            return get(canonical(notice_id))
        except Exception as e:
            fail(e)

    @r.put("/opportunities/{notice_id}/status-box")
    def write(notice_id: str, body: StatusBoxPut, who=Depends(auth)) -> dict:
        """Update the status box every time you work on this contract."""
        try:
            return put(canonical(notice_id), body.model_dump(exclude_unset=True), who.name)
        except Exception as e:
            fail(e)

    return r
