"""Contract work record: one place per contract being worked for the 12 things
Julio wants to see on every bid.

Read from the lead (never copied): solicitation number, agency, set-aside, the
due date (same precedence as the deadline ladder, scanner/deadlines.py) and the
Q&A deadline. Written by bots and Julio (contract_work_records): how to submit,
BidSculper's full requirements list, who owns it, what's drafted, what's done,
what's blocking it and the next step. Every change also writes a
contract_work_record_history row, so an overwrite never loses earlier text.

Reading never writes: no deadline sync, no brief cache, no credential touch.
Nothing here changes a lead, its facts, proposals, approvals or status.
"""
from __future__ import annotations

from datetime import datetime
from typing import Callable, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError

from .db import (
    as_utc, contract_work_record_history, contract_work_records, document_gates, engine, feedback,
    notice_deadlines, opportunities, utcnow,
)
from .effective_deadline import api_fields
from .deadlines import ET, _due

# The 12 fields, in Julio's order.
FIELDS = ("solicitation_number", "agency", "due", "submission_method", "set_aside", "qa_deadline",
          "requirements", "team_owner", "drafted", "done", "blocking", "next_step")
# The ones this record stores (everything else comes from the lead).
WORK_FIELDS = ("submission_method", "submission_detail", "question_channel", "requirements", "team_owner",
               "drafted", "done", "blocking", "next_step")
SUBMISSION_METHODS = ("portal", "email", "hard_copy")
QUESTION_CHANNELS = ("email", "portal")
LIST_LABELS = ("bid", "research")


class WorkRecordError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def _iso(dt: Optional[datetime]) -> Optional[str]:
    dt = as_utc(dt)
    return dt.isoformat() if dt else None


def _et(dt: Optional[datetime]) -> tuple[Optional[str], Optional[str]]:
    """(ISO with the Eastern offset, plain 'Wed Dec 30, 2026 2:00 PM ET')."""
    dt = as_utc(dt)
    if dt is None:
        return None, None
    e = dt.astimezone(ET)
    hour = e.strftime("%I").lstrip("0") or "12"
    return e.isoformat(), f"{e:%a %b} {e.day}, {e.year} {hour}:{e:%M %p} ET"


def _time_block(prefix: str, dt: Optional[datetime]) -> dict:
    iso_et, shown = _et(dt)
    return {f"{prefix}_at": _iso(dt), f"{prefix}_et": iso_et, f"{prefix}_et_display": shown}


def normalize_method(v: Optional[str]) -> Optional[str]:
    if v is None or not str(v).strip():
        return None
    m = " ".join(str(v).strip().lower().replace("-", " ").replace("_", " ").split()).replace(" ", "_")
    if m == "hardcopy":
        m = "hard_copy"
    if m not in SUBMISSION_METHODS:
        raise ValueError("submission_method must be portal, email or hard_copy")
    return m


def _active_deadline(conn, notice_id: str, kind: str) -> Optional[dict]:
    r = conn.execute(select(notice_deadlines).where(
        notice_deadlines.c.notice_id == notice_id, notice_deadlines.c.kind == kind,
        notice_deadlines.c.slot == "", notice_deadlines.c.active.is_(True))
        .order_by(notice_deadlines.c.id.desc())).first()
    return dict(r._mapping) if r else None


def _due_now(conn, opp: dict) -> dict:
    """The latest-amendment due instant, read-only, with the ladder's precedence:
    a hand-entered date wins, then the watcher's latest SAM.gov snapshot when the
    ladder would prefer it, then the lead's stored response deadline."""
    d = _due(conn, opp)                       # selects only
    at, source = (d["at"], d["source"]) if d else (None, None)
    amendment = d.get("amendment") if d else None
    corrected = bool(d and d["year_corrected"])
    if d and d.get("manual_at"):
        at, source, corrected = d["manual_at"], "manual", False
    else:
        row = _active_deadline(conn, opp["notice_id"], "DUE")
        if row and row.get("source") == "manual" and row.get("at"):
            at, source, corrected = row["at"], "manual", False
    return {**_time_block("due", at), "due_source": source if at else None, "amendment_number": amendment,
            # corrected: the due date shown is SAM's with its wrong year fixed (never a hand-entered one)
            **api_fields(d["raw_at"] if d else None, corrected)}


def _qa_now(conn, notice_id: str) -> dict:
    row = _active_deadline(conn, notice_id, "QUESTIONS")
    at, source = (row["at"], row.get("source")) if row and row.get("at") else (None, None)
    if at is None:
        at = conn.execute(select(document_gates.c.questions_deadline)
                          .where(document_gates.c.notice_id == notice_id)).scalar()
        source = "gate" if at else None
    return {**_time_block("qa_deadline", at), "qa_deadline_source": source}


def _row(conn, notice_id: str, lock: bool = False) -> dict:
    q = select(contract_work_records).where(contract_work_records.c.notice_id == notice_id)
    if lock:
        q = q.with_for_update()        # two writers on one record take turns (Postgres)
    r = conn.execute(q).first()
    return dict(r._mapping) if r else {}


def _build(conn, opp: dict) -> dict:
    nid = opp["notice_id"]
    rec = _row(conn, nid)
    agency = " / ".join(x for x in (opp.get("department"), opp.get("subtier"), opp.get("office")) if x) or None
    out = {
        "notice_id": nid,
        "title": opp.get("title"),
        "solicitation_number": opp.get("solicitation_number") or None,
        "agency": agency,
        "set_aside": opp.get("set_aside") or opp.get("set_aside_code") or None,
        **_due_now(conn, opp),
        **_qa_now(conn, nid),
    }
    for f in WORK_FIELDS:
        out[f] = rec.get(f)
    filled = {**out, "due": out["due_at"], "qa_deadline": out["qa_deadline_at"]}
    out["missing"] = [f for f in FIELDS if filled.get(f) in (None, "")]
    # One row each (scanner/contract_items.py): open blockers with their owner, and drafts by state.
    from .contract_items import _blocker_out, draft_counts
    from .db import contract_blockers
    out["open_blockers"] = [_blocker_out(b) for b in conn.execute(
        select(contract_blockers).where(contract_blockers.c.notice_id == nid,
                                        contract_blockers.c.cleared_at.is_(None)).order_by(contract_blockers.c.id))]
    out["draft_counts"] = draft_counts(conn, nid)
    out["updated_by"] = rec.get("updated_by")
    out["updated_at"] = _iso(rec.get("updated_at"))
    # Dec 27: the status box shown on Pursuing and Interested (scanner/status_box.py).
    from .status_box import _bot_touches, build
    out["status_box"] = build(rec, _bot_touches(conn, [nid]).get(nid) if rec.get("status_box_at") else None)
    return out


def get(notice_id: str) -> dict:
    """The 12 fields for one notice. Writes nothing."""
    with engine.connect() as conn:
        opp = conn.execute(select(opportunities).where(opportunities.c.notice_id == notice_id)).first()
        if opp is None:
            raise WorkRecordError(404, "notice not found")
        return _build(conn, dict(opp._mapping))


def patch(notice_id: str, changes: dict, author: str) -> dict:
    """Set or clear (None) the given work fields; history keeps the old text."""
    bad = set(changes) - set(WORK_FIELDS)
    if bad:
        raise WorkRecordError(422, f"not editable here: {', '.join(sorted(bad))}")
    try:
        diff = _write(notice_id, changes, author)
    except IntegrityError:
        # Two bots started this record at the same moment: the other insert won,
        # so this write becomes an update of the row it made (Dec 26).
        diff = _write(notice_id, changes, author)
    out = get(notice_id)
    out["changed"] = sorted(diff)
    return out


def _write(notice_id: str, changes: dict, author: str) -> dict:
    now = utcnow()
    with engine.begin() as conn:
        if conn.execute(select(opportunities.c.notice_id)
                        .where(opportunities.c.notice_id == notice_id)).first() is None:
            raise WorkRecordError(404, "notice not found")
        cur = _row(conn, notice_id, lock=True)
        diff = {f: v for f, v in changes.items() if cur.get(f) != v}
        if not cur:
            conn.execute(insert(contract_work_records).values(
                notice_id=notice_id, updated_by=author, created_at=now, updated_at=now, **diff))
        elif diff:
            conn.execute(update(contract_work_records).where(contract_work_records.c.notice_id == notice_id)
                         .values(updated_by=author, updated_at=now, **diff))
        for f, v in diff.items():
            conn.execute(insert(contract_work_record_history).values(
                notice_id=notice_id, field=f, old_value=cur.get(f), new_value=v, changed_by=author,
                changed_at=now))
    return diff


def history(notice_id: str, limit: int = 200) -> list[dict]:
    with engine.connect() as conn:
        rows = conn.execute(select(contract_work_record_history)
                            .where(contract_work_record_history.c.notice_id == notice_id)
                            .order_by(contract_work_record_history.c.id.desc()).limit(limit)).all()
    return [{**dict(r._mapping), "changed_at": _iso(r.changed_at)} for r in rows]


def list_working() -> list[dict]:
    """Work records for every lead whose label now is bid or research (with or
    without a record yet, so what's missing shows). Writes nothing."""
    from .bidrecord import live_label
    with engine.connect() as conn:
        ids = {n for (n,) in conn.execute(select(feedback.c.notice_id).distinct()
                                          .where(feedback.c.label.in_(LIST_LABELS)))}
        items = []
        for nid in sorted(ids):
            label = live_label(conn, nid)
            if label not in LIST_LABELS:
                continue
            opp = conn.execute(select(opportunities).where(opportunities.c.notice_id == nid)).first()
            if opp is None:
                continue
            items.append({**_build(conn, dict(opp._mapping)), "label": label})
    items.sort(key=lambda i: (i["due_at"] is None, i["due_at"] or ""))
    return items


def move_on_merge(conn, dup_id: str, canonical_id: str) -> None:
    """scanner/merge.py: keep a merged duplicate's work. The canonical record's
    text wins; empty fields take the duplicate's; anything that differs is kept
    as a history row. History rows move to the canonical id."""
    conn.execute(update(contract_work_record_history)
                 .where(contract_work_record_history.c.notice_id == dup_id).values(notice_id=canonical_id))
    dup = _row(conn, dup_id)
    if not dup:
        return
    kept = _row(conn, canonical_id)
    if not kept:
        conn.execute(update(contract_work_records).where(contract_work_records.c.notice_id == dup_id)
                     .values(notice_id=canonical_id))
        return
    now, fill = utcnow(), {}
    for f in WORK_FIELDS + ("last_action", "waiting_on", "next_step_due"):
        if dup.get(f) in (None, "") or dup.get(f) == kept.get(f):
            continue
        if kept.get(f) in (None, ""):
            fill[f] = dup[f]
        conn.execute(insert(contract_work_record_history).values(
            notice_id=canonical_id, field=f, old_value=dup[f], new_value=fill.get(f, kept.get(f)),
            changed_by="merge", changed_at=now))
    if fill:
        conn.execute(update(contract_work_records).where(contract_work_records.c.notice_id == canonical_id)
                     .values(updated_by="merge", updated_at=now, **fill))
    from sqlalchemy import delete
    conn.execute(delete(contract_work_records).where(contract_work_records.c.notice_id == dup_id))


# ---- HTTP ----

class WorkRecordPatch(BaseModel):
    """Send only what changes. null clears a field (history keeps the old text).
    Solicitation number, agency, set-aside, due date, Q&A deadline, status and
    label come from the lead and can't be set here."""
    model_config = ConfigDict(extra="forbid")
    submission_method: Optional[str] = Field(default=None, description="portal | email | hard_copy")
    submission_detail: Optional[str] = Field(default=None, max_length=1000,
                                             description="portal name or URL, email address, or mailing address")
    question_channel: Optional[str] = Field(default=None, description="email | portal: where the solicitation "
                                                                      "says questions go")
    requirements: Optional[str] = Field(default=None, max_length=20000,
                                        description="BidSculper's full requirements list")
    team_owner: Optional[str] = Field(default=None, max_length=120)
    drafted: Optional[str] = Field(default=None, max_length=4000)
    done: Optional[str] = Field(default=None, max_length=4000)
    blocking: Optional[str] = Field(default=None, max_length=4000)
    next_step: Optional[str] = Field(default=None, max_length=4000)

    @model_validator(mode="before")
    @classmethod
    def _only_work_fields(cls, data):
        if isinstance(data, dict):
            extra = sorted(set(data) - set(WORK_FIELDS))
            box = [f for f in extra if f in ("last_action", "waiting_on", "next_step_due")]
            if box:
                raise ValueError(
                    f"{', '.join(box)} belong to the status box: send them with PUT "
                    "/opportunities/{notice_id}/status-box (last_action, waiting_on, next_step, next_step_due)")
            if extra:
                raise ValueError(
                    f"not editable here: {', '.join(extra)}. Solicitation number, agency, set-aside, due date, "
                    "Q&A deadline, status and label come from the lead (propose a status with POST "
                    "/opportunities/{notice_id}/status-proposals; enter a due date on the watcher form). "
                    f"Send only: {', '.join(WORK_FIELDS)}")
        return data

    @field_validator("submission_method")
    @classmethod
    def _method(cls, v):
        return normalize_method(v)

    @field_validator("question_channel")
    @classmethod
    def _channel(cls, v):
        v = (v or "").strip().lower() or None
        if v is not None and v not in QUESTION_CHANNELS:
            raise ValueError("question_channel must be email or portal")
        return v

    @field_validator("submission_detail", "requirements", "team_owner", "drafted", "done", "blocking", "next_step")
    @classmethod
    def _text(cls, v):
        if v is None:
            return None
        v = v.strip()
        return v or None


def make_router(auth: Callable, auth_readonly: Callable, canonical: Callable[[str], str]) -> APIRouter:
    r = APIRouter(tags=["contract work record"])

    def fail(e: Exception):
        if isinstance(e, WorkRecordError):
            raise HTTPException(e.status, e.message) from None
        raise e

    @r.get("/opportunities/{notice_id}/work-record")
    def read(notice_id: str, history_limit: int = 0, who=Depends(auth_readonly)) -> dict:
        """The 12 fields for this contract in one object, with due dates in
        Eastern time and `missing` naming what's still empty. Writes nothing."""
        try:
            nid = canonical(notice_id)
            out = get(nid)
            if history_limit > 0:
                out["history"] = history(nid, min(history_limit, 500))
            return out
        except Exception as e:
            fail(e)

    @r.patch("/opportunities/{notice_id}/work-record")
    def write(notice_id: str, body: WorkRecordPatch, who=Depends(auth)) -> dict:
        """Update the work fields you send; leave the rest out."""
        try:
            return patch(canonical(notice_id), body.model_dump(exclude_unset=True), who.name)
        except Exception as e:
            fail(e)

    @r.get("/work-records")
    def listing(who=Depends(auth_readonly)) -> dict:
        """Work records for leads labelled bid or research now, soonest due first."""
        items = list_working()
        return {"fields": list(FIELDS), "count": len(items), "items": items}

    return r
