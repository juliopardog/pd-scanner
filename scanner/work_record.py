"""Contract work record: one place per contract being worked for the 12 things
Julio wants to see on every bid.

Read from the lead (never copied): solicitation number, agency, set-aside, the
due date (same precedence as the deadline ladder, scanner/deadlines.py) and the
Q&A deadline. Those two can also be overridden here (PATCH due / qa_deadline) and
fall back to what a bot wrote as a fact (scanner/fact_dates.py); pick_effective()
has the order. The lead's link can be corrected here too (PATCH link; scanner/lead_link.py
has the order and who may). Written by bots and Julio (contract_work_records): how to submit,
BidSculper's full requirements list, who owns it, what's drafted, what's done,
what's blocking it and the next step. Every change also writes a
contract_work_record_history row, so an overwrite never loses earlier text.

Reading never writes: no deadline sync, no brief cache, no credential touch.
Nothing here changes a lead, its facts, proposals, approvals or status.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Callable, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError

from .db import (
    as_utc, bid_facts, contract_work_record_history, contract_work_records, document_gates, engine, feedback,
    notice_deadlines, opportunities, utcnow,
)
from . import lead_link
from .effective_deadline import api_fields
from .deadlines import ET, _due
from .fact_dates import read as read_fact_date

log = logging.getLogger(__name__)

# The 12 fields, in Julio's order.
FIELDS = ("solicitation_number", "agency", "due", "submission_method", "set_aside", "qa_deadline",
          "requirements", "team_owner", "drafted", "done", "blocking", "next_step")
# The ones this record stores (everything else comes from the lead).
WORK_FIELDS = ("submission_method", "submission_detail", "question_channel", "requirements", "team_owner",
               "drafted", "done", "blocking", "next_step", "portal_name", "portal_url", "portal_login_note")
# Dates kept here as overrides: field -> column (who and when are in <column>_by / _at).
# The notice's own value is never touched.
OVERRIDES = {"due": "due_override", "qa_deadline": "qa_deadline_override"}
LINK_FIELDS = ("link", "link_note")       # stored by scanner/lead_link.py's layers
# Sent as a yes/no; the server stores the time and the caller's name (scanner/portal_guard.py).
CONFIRM, CONFIRMED_AT, CONFIRMED_BY = ("portal_login_confirmed", "portal_login_confirmed_at",
                                       "portal_login_confirmed_by")
EDITABLE = WORK_FIELDS + tuple(OVERRIDES) + LINK_FIELDS + (CONFIRM,)
GUARD_FIELDS = {CONFIRMED_AT, "portal_name", "portal_url", "submission_method", "submission_detail", "due"}
SUBMISSION_METHODS = ("portal", "email", "hard_copy")
QUESTION_CHANNELS = ("email", "portal")
LIST_LABELS = ("bid", "research")
TEAM_OWNER_MAX = 120                    # contract_work_records.team_owner is VARCHAR(120)
SEVERAL_OWNERS = (";", ",", "(", "/", "+", " and ", " & ")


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


def team_owner_warning(owner: Optional[str]) -> Optional[str]:
    """Plain words when team_owner reads like a list, which the send lane
    (scanner/send_lane.py, an exact match) never takes as a bot's name."""
    if not any(s in (owner or "").lower() for s in SEVERAL_OWNERS):
        return None
    return ("team_owner names more than one owner or lists roles. The send lane only treats an exact bot name "
            "as the owner, so set team_owner to one name and put who does what in next_step.")


def _active_deadline(conn, notice_id: str, kind: str) -> Optional[dict]:
    r = conn.execute(select(notice_deadlines).where(
        notice_deadlines.c.notice_id == notice_id, notice_deadlines.c.kind == kind,
        notice_deadlines.c.slot == "", notice_deadlines.c.active.is_(True))
        .order_by(notice_deadlines.c.id.desc())).first()
    return dict(r._mapping) if r else None


def pick_effective(manual: Optional[datetime], override: Optional[datetime], fact: Optional[datetime],
                   notice: tuple[Optional[datetime], Optional[str]]) -> tuple[Optional[datetime], Optional[str]]:
    """(value, source) for the due date and the Q&A deadline alike: Julio's
    hand-entered date, then the work-record override, then a bot's fact, then
    what the notice says (`notice` carries its own source name)."""
    for at, source in ((manual, "manual"), (override, "work_record"), (fact, "fact"), notice):
        if at is not None:
            return at, source
    return None, None


def _fact_date(conn, notice_id: str, field: str) -> dict:
    """The newest live fact that states this date clearly, or {}. Reads only."""
    f = bid_facts.c
    for r in conn.execute(select(f.id, f.author, f.summary, f.subject)
                          .where(f.notice_id == notice_id, f.superseded_by_id.is_(None))
                          .order_by(f.created_at.desc(), f.id.desc())):
        at = read_fact_date(field, r.summary, r.subject)
        if at:
            return {"id": r.id, "author": r.author, "value": at}
    return {}


def _effective(conn, notice_id: str, field: str, manual: Optional[datetime],
               notice: tuple[Optional[datetime], Optional[str]]) -> dict:
    """The response block for one date: the value in force, its source, and the
    override and fact behind it (shown even when something above them wins)."""
    rec, col, fact = _row(conn, notice_id), OVERRIDES[field], _fact_date(conn, notice_id, field)
    at, source = pick_effective(manual, rec.get(col), fact.get("value"), notice)
    return {**_time_block(field, at), f"{field}_source": source,
            f"{field}_override": _iso(rec.get(col)), f"{field}_override_by": rec.get(f"{col}_by"),
            f"{field}_override_at": _iso(rec.get(f"{col}_at")),
            f"{field}_fact": _iso(fact.get("value")), f"{field}_fact_id": fact.get("id"),
            f"{field}_fact_author": fact.get("author")}


def _due_now(conn, opp: dict) -> dict:
    """The due instant, read-only (order: pick_effective). The notice's own value is
    the watcher's latest SAM.gov snapshot when the ladder would prefer it, else the
    lead's stored response deadline."""
    d = _due(conn, opp)                       # selects only
    at, source = (d["at"], d["source"]) if d else (None, None)
    amendment = d.get("amendment") if d else None
    manual = d.get("manual_at") if d else None
    if not manual:
        row = _active_deadline(conn, opp["notice_id"], "DUE")
        if row and row.get("source") == "manual" and row.get("at"):
            manual = row["at"]
    # The notice's value is SAM's date with a wrong year fixed (scanner/effective_deadline.py);
    # it comes last in pick_effective(). "Year corrected" only when that value is the one shown.
    block = _effective(conn, opp["notice_id"], "due", manual, (at, source))
    corrected = bool(d and d["year_corrected"] and at is not None
                     and block["due_source"] not in ("manual", "work_record", "fact"))
    return {**block, "amendment_number": amendment, **api_fields(d["raw_at"] if d else None, corrected)}


def qa_on_file(conn, notice_id: str) -> tuple[Optional[datetime], Optional[str]]:
    """(cutoff, source) from the deadline ladder or the document gate, without
    overrides or facts."""
    row = _active_deadline(conn, notice_id, "QUESTIONS")
    at, source = (row["at"], row.get("source")) if row and row.get("at") else (None, None)
    if at is None:
        at = conn.execute(select(document_gates.c.questions_deadline)
                          .where(document_gates.c.notice_id == notice_id)).scalar()
        source = "gate" if at else None
    return at, source


def _qa_now(conn, notice_id: str) -> dict:
    at, source = qa_on_file(conn, notice_id)
    return _effective(conn, notice_id, "qa_deadline", at if source == "manual" else None, (at, source))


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
        **lead_link.fields(opp.get("link"), rec),
    }
    for f in WORK_FIELDS:
        out[f] = rec.get(f)
    out["team_owner_warning"] = team_owner_warning(rec.get("team_owner"))
    out[CONFIRMED_AT], out[CONFIRMED_BY] = _iso(rec.get(CONFIRMED_AT)), rec.get(CONFIRMED_BY)
    from .portal_guard import block
    out["portal_guard"] = block(conn, opp, rec)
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


def patch(notice_id: str, changes: dict, author: str, link_layer: str = lead_link.OVERRIDE) -> dict:
    """Set or clear (None) the given work fields, date overrides and link; history keeps the
    old value. `link_layer` is the caller's own layer (lead_link.layer_for), the only one touched."""
    bad = set(changes) - set(EDITABLE)
    if bad:
        raise WorkRecordError(422, f"not editable here: {', '.join(sorted(bad))}")
    try:
        diff = _write(notice_id, changes, author, link_layer)
    except IntegrityError:
        # Two bots started this record at the same moment: the other insert won,
        # so this write becomes an update of the row it made (Dec 26).
        diff = _write(notice_id, changes, author, link_layer)
    if GUARD_FIELDS & set(diff):
        from .portal_guard import settle
        try:                                # close a settled alert now; the worker's check is the backstop
            settle(notice_id)
        except Exception:
            log.exception("closing portal login alerts failed on %s", notice_id)
    out = get(notice_id)
    out["changed"] = sorted(diff)
    return out


def _columns(field: str, value, author: Optional[str], at: Optional[datetime]) -> dict:
    """What to store for one field; an override also keeps who set it and when."""
    if field == CONFIRMED_AT:
        return {field: value, CONFIRMED_BY: author if value else None}
    if field not in OVERRIDES:
        return {field: value}
    col = OVERRIDES[field]
    return {col: value, f"{col}_by": author if value else None, f"{col}_at": at if value else None}


def _write(notice_id: str, changes: dict, author: str, link_layer: str) -> list[str]:
    """Save what differs, with its history rows. Returns the fields that changed (a
    portal login confirmation counts as portal_login_confirmed_at)."""
    now, changes = utcnow(), dict(changes)
    if CONFIRM in changes:
        changes[CONFIRMED_AT] = now if changes.pop(CONFIRM) else None
    dates = {*OVERRIDES, CONFIRMED_AT}
    with engine.begin() as conn:
        if conn.execute(select(opportunities.c.notice_id)
                        .where(opportunities.c.notice_id == notice_id)).first() is None:
            raise WorkRecordError(404, "notice not found")
        cur = _row(conn, notice_id, lock=True)
        old = {**cur, **{f: as_utc(cur.get(col)) for f, col in OVERRIDES.items()},
               CONFIRMED_AT: as_utc(cur.get(CONFIRMED_AT))}
        try:
            link_values, link_trail, link_changed = lead_link.plan(changes, cur, link_layer)
        except ValueError as e:
            raise WorkRecordError(422, str(e)) from None
        diff = {f: v for f, v in changes.items() if f not in LINK_FIELDS and old.get(f) != v}
        values = {c: x for f, v in diff.items() for c, x in _columns(f, v, author, now).items()}
        values.update(link_values)
        if link_layer in link_values:           # a new note alone keeps who set the link, and when
            link = link_values[link_layer]
            values.update({f"{link_layer}_by": author if link else None, f"{link_layer}_at": now if link else None})
        if not cur:
            conn.execute(insert(contract_work_records).values(
                notice_id=notice_id, updated_by=author, created_at=now, updated_at=now, **values))
        elif values:
            conn.execute(update(contract_work_records).where(contract_work_records.c.notice_id == notice_id)
                         .values(updated_by=author, updated_at=now, **values))
        for f, v in diff.items():
            conn.execute(insert(contract_work_record_history).values(
                notice_id=notice_id, field=f, old_value=_iso(old[f]) if f in dates else old.get(f),
                new_value=_iso(v) if f in dates else v, changed_by=author, changed_at=now))
        for f, was, v in link_trail:
            conn.execute(insert(contract_work_record_history).values(
                notice_id=notice_id, field=f, old_value=was, new_value=v, changed_by=author, changed_at=now))
    return [*diff, *link_changed]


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
    for f, col in OVERRIDES.items():
        theirs, ours = as_utc(dup.get(col)), as_utc(kept.get(col))
        if theirs is None or theirs == ours:
            continue
        if ours is None:
            fill.update(_columns(f, theirs, dup.get(f"{col}_by"), dup.get(f"{col}_at")))
        conn.execute(insert(contract_work_record_history).values(
            notice_id=canonical_id, field=f, old_value=_iso(theirs), new_value=_iso(ours or theirs),
            changed_by="merge", changed_at=now))
    for layer, _ in lead_link.LAYERS:           # a link moves with its who, when and note
        theirs, ours = dup.get(layer), kept.get(layer)
        if not theirs or theirs == ours:
            continue
        if not ours:
            fill.update({f"{layer}{part}": dup.get(f"{layer}{part}") for part in ("", "_by", "_at", "_note")})
        conn.execute(insert(contract_work_record_history).values(
            notice_id=canonical_id, field=layer, old_value=theirs, new_value=ours or theirs,
            changed_by="merge", changed_at=now))
    theirs, ours = as_utc(dup.get(CONFIRMED_AT)), as_utc(kept.get(CONFIRMED_AT))
    if theirs and theirs != ours:               # the newest time the login was seen working
        if ours is None or theirs > ours:
            fill.update(_columns(CONFIRMED_AT, theirs, dup.get(CONFIRMED_BY), None))
        conn.execute(insert(contract_work_record_history).values(
            notice_id=canonical_id, field=CONFIRMED_AT, old_value=_iso(theirs),
            new_value=_iso(fill.get(CONFIRMED_AT, ours)), changed_by="merge", changed_at=now))
    if fill:
        conn.execute(update(contract_work_records).where(contract_work_records.c.notice_id == canonical_id)
                     .values(updated_by="merge", updated_at=now, **fill))
    from sqlalchemy import delete
    conn.execute(delete(contract_work_records).where(contract_work_records.c.notice_id == dup_id))


# ---- HTTP ----

class WorkRecordPatch(BaseModel):
    """Send only what changes. null clears a field (history keeps the old text).
    due and qa_deadline are overrides kept on this record: the notice's own dates
    don't change, null goes back to them, and Julio's hand-entered date still wins.
    link corrects the lead's link the same way: the source's own link is kept, null
    goes back to it, and Julio's link wins over a bot's.
    Solicitation number, agency, set-aside, status and label come from the lead
    and can't be set here."""
    model_config = ConfigDict(extra="forbid")
    due: Optional[datetime] = Field(default=None, description="due date override: ISO 8601 with a UTC offset, "
                                                              "like 2027-01-08T17:00:00-05:00")
    qa_deadline: Optional[datetime] = Field(default=None, description="Q&A deadline override: ISO 8601 with a "
                                                                      "UTC offset, like 2027-01-04T20:00:00Z")
    link: Optional[str] = Field(default=None, description="the right link for this lead: a full http(s) address, "
                                                           "up to 2000 characters (Julio and SCANNER_LINK_EDITORS)")
    link_note: Optional[str] = Field(default=None, max_length=lead_link.MAX_NOTE,
                                     description="why the link changed, like 'Round 2'")
    submission_method: Optional[str] = Field(default=None, description="portal | email | hard_copy")
    submission_detail: Optional[str] = Field(default=None, max_length=1000,
                                             description="portal name or URL, email address, or mailing address")
    question_channel: Optional[str] = Field(default=None, description="email | portal: where the solicitation "
                                                                      "says questions go")
    requirements: Optional[str] = Field(default=None, max_length=20000,
                                        description="BidSculper's full requirements list")
    team_owner: Optional[str] = Field(default=None, description="one owner name, up to 120 characters, "
                                                                "like bid-writer")
    drafted: Optional[str] = Field(default=None, max_length=4000)
    done: Optional[str] = Field(default=None, max_length=4000)
    blocking: Optional[str] = Field(default=None, max_length=4000)
    next_step: Optional[str] = Field(default=None, max_length=4000)
    portal_login_confirmed: Optional[bool] = Field(
        default=None, description="true: you just checked that the saved portal login works. The server records "
                                  "the time and your name. false or null clears it")
    portal_login_note: Optional[str] = Field(default=None, max_length=500,
                                             description="what you saw when you checked; never a password or code")
    portal_name: Optional[str] = Field(default=None, max_length=200, description="corrects the detected portal")
    portal_url: Optional[str] = Field(default=None, max_length=2048, description="corrects the portal's address")

    @model_validator(mode="before")
    @classmethod
    def _only_work_fields(cls, data):
        if isinstance(data, dict):
            extra = sorted(set(data) - set(EDITABLE))
            box = [f for f in extra if f in ("last_action", "waiting_on", "next_step_due")]
            if box:
                raise ValueError(
                    f"{', '.join(box)} belong to the status box: send them with PUT "
                    "/opportunities/{notice_id}/status-box (last_action, waiting_on, next_step, next_step_due)")
            stamped = [f for f in extra if f in (CONFIRMED_AT, CONFIRMED_BY)]
            if stamped:
                raise ValueError(f"{', '.join(stamped)} can't be sent: the server records them. After checking "
                                 "the login works, send portal_login_confirmed: true (false clears it)")
            if extra:
                raise ValueError(
                    f"not editable here: {', '.join(extra)}. Solicitation number, agency, set-aside, status "
                    "and label come from the lead (propose a status with POST "
                    "/opportunities/{notice_id}/status-proposals; override a date with due or qa_deadline). "
                    f"Send only: {', '.join(EDITABLE)}")
        return data

    @field_validator("due", "qa_deadline", mode="before")
    @classmethod
    def _when(cls, v):
        """A time without an offset is refused, never guessed to be Eastern."""
        if v is None:
            return None
        try:
            at = datetime.fromisoformat(v.strip())
        except (AttributeError, ValueError):
            at = None
        if at is None or at.tzinfo is None or not 2000 <= at.year < 2100:
            raise ValueError("must be an ISO 8601 date and time with a UTC offset, like "
                             "2027-01-08T17:00:00-05:00 or 2027-01-08T22:00:00Z (null clears it)")
        return as_utc(at)

    @field_validator("link")
    @classmethod
    def _link(cls, v):
        return None if v is None else lead_link.clean(v)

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

    @field_validator("link_note", "submission_detail", "requirements", "team_owner", "drafted", "done", "blocking",
                     "next_step", "portal_login_note", "portal_name", "portal_url")
    @classmethod
    def _text(cls, v):
        if v is None:
            return None
        v = v.strip()
        return v or None

    @field_validator("team_owner")
    @classmethod
    def _one_owner(cls, v):
        if v and len(v) > TEAM_OWNER_MAX:
            raise ValueError(
                f"team_owner is one owner name, up to {TEAM_OWNER_MAX} characters: the bot or person who runs this "
                "contract, like bid-writer or BidSculper. The send lane matches it exactly. Put who does what in "
                "next_step or drafted.")
        return v

    @field_validator("portal_login_note", "portal_name", "portal_url")
    @classmethod
    def _no_secrets(cls, v):
        from .sensitive import contains_secret
        if v and contains_secret(v):
            raise ValueError("never put a password, sign-in code or key here; it stays in Julio's vault")
        return v

    @field_validator("portal_url")
    @classmethod
    def _url(cls, v):
        if v:
            from .portals import validate_url
            validate_url(v)
        return v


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
        changes = body.model_dump(exclude_unset=True)
        layer = lead_link.layer_for(who)
        if layer is None and set(changes) & set(LINK_FIELDS):
            raise HTTPException(403, lead_link.refusal())       # before anything is written
        try:
            return patch(canonical(notice_id), changes, who.name, layer or lead_link.OVERRIDE)
        except Exception as e:
            fail(e)

    @r.get("/work-records")
    def listing(who=Depends(auth_readonly)) -> dict:
        """Work records for leads labelled bid or research now, soonest due first."""
        items = list_working()
        return {"fields": list(FIELDS), "count": len(items), "items": items}

    return r
