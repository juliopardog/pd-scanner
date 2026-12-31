"""Waiting on Julio: staged work that needs Julio's yes before it goes out.

A bot that has something ready (four supplier RFQs, a question for the buyer, an
RFI answer, a bid package, a W-9 reply) stages it here as an action item: what
it is, who it would go to, which files on disk make it up, its QA result and its
deadline. Julio sees every pending item in one list (the dashboard's Approvals
tab and each lead page) and approves, holds or skips it.

Rules:
- Any bot may create and update items. Only Julio (dashboard login, owner token
  or local dev) may approve, hold, skip or reopen one.
- Approving sends nothing. The bot that owns the item sees the approval
  (GET /actions?status=approved or the action.decided event), does the send
  itself, then marks the item completed with a note saying what it sent.
- Recheck before acting (recheck.py): an approval covers the item as Julio saw
  it. If a bot changes what he reviewed, an approved or held item goes back to
  pending. If SAM amends the linked notice after he approved, a bot's
  "completed" is refused and the item goes back to pending for another look.
- Every change is one action_events row (who, when, status before and after,
  which fields changed), like CloudTrail. The request itself is also in the
  audit log (audit.py). DELETE archives; no row is ever erased.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Optional

from sqlalchemy import and_, func, insert, select, true, update
from sqlalchemy.exc import IntegrityError

from .db import action_events, action_items, as_utc, engine, opportunities, utcnow
from .effective_deadline import API_COLUMNS, row_fields

TYPES = ("supplier_rfq", "buyer_qa", "rfi_response", "oem_outreach", "bid_submission", "vendor_admin", "other",
         "status_proposal")
# Dec 24: status_proposal items are made only from a bot's status proposal
# (proposal_approvals.py). Bots propose with POST /opportunities/{id}/status-proposals.
STAGED_ONLY_BY_SCANNER = ("status_proposal",)
QA = ("pass", "warn", "fail", "unverified")
STATUSES = ("pending", "approved", "held", "skipped", "completed")
JULIO_ONLY = ("pending", "approved", "held", "skipped")   # bots may only set "completed"
OPEN = ("pending",)                                       # waiting on Julio's decision (counts and badges)
WITHDRAWABLE = ("pending", "held")                         # a bot may still take these back
CONTENT = ("notice_id", "title", "action_type", "owner_bot", "summary", "recipients", "artifact_paths",
           "qa_status", "qa_note", "deadline_at")
MAX_LIST = 50          # recipients and artifact paths per item
# Dec 26, Julio: every bot write names the contract it's about, so nothing lands on the
# wrong one. Company paperwork that isn't about a contract (a W-9, a vendor form) is the
# one kind a bot may stage with no lead.
NO_LEAD_OK = ("vendor_admin",)


def _needs_lead(actor_kind: str, notice_id: Optional[str], action_type: Optional[str]) -> None:
    if actor_kind == "bot" and not notice_id and action_type not in NO_LEAD_OK:
        raise ActionError(422, "Name the contract: send notice_id (or its solicitation number). "
                               "Only company paperwork (action_type vendor_admin) can go without one.")
MAX_ITEM = 500         # characters per recipient or path


class ActionError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# ----------------------------------------------------------- cleaning ---

def _text(v: Any, field: str, limit: int, required: bool = False) -> Optional[str]:
    if v is None:
        if required:
            raise ActionError(422, f"{field} is required")
        return None
    s = str(v).strip()
    if not s:
        if required:
            raise ActionError(422, f"{field} is required")
        return None
    if len(s) > limit:
        raise ActionError(422, f"{field}: at most {limit} characters")
    return s


def _list(v: Any, field: str) -> Optional[list[str]]:
    """A JSON list, or one comma-separated string."""
    if v is None:
        return None
    if isinstance(v, str):
        v = [p for p in v.split(",")]
    if not isinstance(v, (list, tuple)):
        raise ActionError(422, f"{field}: a list of strings, or one comma-separated string")
    out = []
    for p in v:
        s = str(p).strip()
        if not s:
            continue
        if len(s) > MAX_ITEM:
            raise ActionError(422, f"{field}: each entry at most {MAX_ITEM} characters")
        out.append(s)
    if len(out) > MAX_LIST:
        raise ActionError(422, f"{field}: at most {MAX_LIST} entries")
    return out


def _choice(v: Any, field: str, options: tuple) -> Optional[str]:
    if v is None:
        return None
    s = str(v).strip().lower()
    if s not in options:
        raise ActionError(422, f"{field}: one of {', '.join(options)}")
    return s


def _when(v: Any) -> Optional[datetime]:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        dt = v
    else:
        try:
            dt = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
        except ValueError:
            raise ActionError(422, "deadline_at: an ISO date-time, e.g. 2026-12-22T17:00:00-05:00") from None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _clean(data: dict, resolve: Callable[[str], str], creating: bool) -> dict:
    """The content fields present in `data`, checked. Absent keys stay absent."""
    out: dict = {}
    if "notice_id" in data:
        nid = _text(data["notice_id"], "notice_id", 64)
        out["notice_id"] = resolve(nid) if nid else None
    if "title" in data or creating:
        out["title"] = _text(data.get("title"), "title", 300, required=True)
    if "action_type" in data or creating:
        out["action_type"] = _choice(data.get("action_type") or "other", "action_type", TYPES)
        if out["action_type"] in STAGED_ONLY_BY_SCANNER:
            raise ActionError(422, "A status proposal goes to POST /opportunities/{notice_id}/status-proposals; "
                                   "the scanner puts it in Approvals.")
    if "owner_bot" in data:
        out["owner_bot"] = _text(data["owner_bot"], "owner_bot", 64)
    if "summary" in data or creating:
        out["summary"] = _text(data.get("summary"), "summary", 4000, required=True)
    if "recipients" in data:
        out["recipients"] = _list(data["recipients"], "recipients")
    if "artifact_paths" in data:
        out["artifact_paths"] = _list(data["artifact_paths"], "artifact_paths")
    if "qa_status" in data or creating:
        out["qa_status"] = _choice(data.get("qa_status") or "unverified", "qa_status", QA)
    if "qa_note" in data:
        out["qa_note"] = _text(data["qa_note"], "qa_note", 500)
    if "deadline_at" in data:
        out["deadline_at"] = _when(data["deadline_at"])
    return out


def _cmp(v: Any) -> Any:
    return as_utc(v) if isinstance(v, datetime) else v


def _changed(row, new: dict) -> dict:
    """{field: [old, new]} for the content fields whose value really changes."""
    out = {}
    for k, v in new.items():
        old = getattr(row, k)
        if _cmp(old) != _cmp(v):
            out[k] = [_show(old), _show(v)]
    return out


def _show(v: Any) -> Any:
    if isinstance(v, datetime):
        return as_utc(v).isoformat()
    if isinstance(v, str) and len(v) > 300:
        return v[:300] + " [cut]"
    return v


# ------------------------------------------------------------ records ---

def _event(conn, action_id: int, actor: str, actor_kind: str, event: str, *,
           from_status: Optional[str] = None, to_status: Optional[str] = None,
           changes: Optional[dict] = None, note: Optional[str] = None) -> None:
    conn.execute(insert(action_events).values(
        action_id=action_id, at=utcnow(), actor=(actor or "")[:64], actor_kind=actor_kind, event=event,
        from_status=from_status, to_status=to_status, changes=changes or None, note=note))


def _emit(conn, event: str, row, actor: str, extra: Optional[dict] = None) -> None:
    from .subscriptions import emit
    emit(conn, event, row.notice_id, actor, kind=row.action_type,
         payload={"action_id": row.id, "external_key": row.external_key, "title": row.title,
                  "owner_bot": row.owner_bot, "status": row.status, **(extra or {})})


def _notice_version(conn, notice_id: Optional[str]) -> Optional[int]:
    if not notice_id:
        return None
    return conn.execute(select(opportunities.c.version).where(opportunities.c.notice_id == notice_id)).scalar()


def _get_row(conn, action_id: int, lock: bool = False):
    q = select(action_items).where(action_items.c.id == action_id)
    if lock:
        q = q.with_for_update()
    row = conn.execute(q).first()
    if row is None:
        raise ActionError(404, "action item not found")
    return row


def item(row, titles: Optional[dict] = None) -> dict:
    d = dict(row._mapping)
    for k in ("deadline_at", "decided_at", "completed_at", "archived_at", "created_at", "updated_at"):
        d[k] = as_utc(d[k]).isoformat() if d.get(k) else None
    d["recipients"] = d.get("recipients") or []
    d["artifact_paths"] = d.get("artifact_paths") or []
    d["archived"] = d["archived_at"] is not None
    d["waiting_on_julio"] = d["status"] in OPEN and not d["archived"]
    if titles is not None:
        # From the lead itself, never the bot's text (Dec 26): the card shows these once.
        lead = titles.get(d["notice_id"]) or {} if d["notice_id"] else {}
        d["notice_title"] = lead.get("title")
        d["notice_solicitation_number"] = lead.get("solicitation_number")
        d["notice_agency"] = lead.get("agency")
        d["notice_due_at"] = lead.get("due_at")
        d["deadline_year_corrected"] = lead.get("deadline_year_corrected", False)     # about notice_due_at
        d["raw_response_deadline"] = lead.get("raw_response_deadline")
    return d


def _titles(conn, rows: Iterable) -> dict:
    ids = sorted({r.notice_id for r in rows if r.notice_id})
    if not ids:
        return {}
    o = opportunities.c
    out = {}
    for r in conn.execute(select(o.notice_id, o.title, o.solicitation_number, o.department, o.subtier,
                                 *API_COLUMNS).where(o.notice_id.in_(ids))):
        agency = r.subtier if r.subtier and r.subtier != r.department else r.department
        out[r.notice_id] = {"title": r.title, "solicitation_number": r.solicitation_number or None,
                            "agency": agency or None,
                            "due_at": as_utc(r.response_deadline).isoformat() if r.response_deadline else None,
                            **row_fields(r)}
    return out


# ----------------------------------------------------------- commands ---

def _apply_content(conn, row, new: dict, actor: str, actor_kind: str) -> tuple[Any, bool]:
    """Write changed content. Returns (fresh row, changed?). Approved or held items
    go back to pending; skipped and completed ones can't change."""
    changes = _changed(row, new)
    if not changes:
        return row, False
    if row.archived_at is not None:
        raise ActionError(409, "This item is archived. Stage a new one with a new external_key.")
    if row.status in ("skipped", "completed"):
        raise ActionError(409, f"This item is {row.status}; it can't change. Stage a new one with a new external_key.")
    values = {k: new[k] for k in changes}
    values.update(content_version=(row.content_version or 1) + 1, updated_by=actor, updated_at=utcnow())
    reset = row.status in ("approved", "held")
    if reset:
        values.update(status="pending", approved_version=None, notice_version=None)
    conn.execute(update(action_items).where(action_items.c.id == row.id).values(**values))
    _event(conn, row.id, actor, actor_kind, "updated", from_status=row.status,
           to_status="pending" if reset else row.status, changes=changes,
           note=(f"Changed after Julio {row.status} it, so it waits for him again." if reset else None))
    fresh = _get_row(conn, row.id)
    if reset:
        _emit(conn, "action.staged", fresh, actor, {"reason": "changed after review"})
    return fresh, True


def stage(data: dict, actor: str, actor_kind: str, resolve: Callable[[str], str],
          display: Callable[[str], str] = lambda n: n, keep_decided: bool = False) -> tuple[int, dict]:
    """POST /actions: create, or update the item with the same external_key.
    Returns (201 created | 200 updated or unchanged, item).

    keep_decided (the scanner's own drafts, Dec 23): an item with this key that is
    no longer simply pending (approved, held, skipped, completed or archived) is
    left exactly as it is, so a rewrite never sends Julio's approval back to him."""
    try:
        return _stage(data, actor, actor_kind, resolve, display, keep_decided)
    except IntegrityError:
        # Two requests with the same new external_key at once: the second becomes an update.
        return _stage(data, actor, actor_kind, resolve, display, keep_decided)


def _stage(data: dict, actor: str, actor_kind: str, resolve: Callable[[str], str],
           display: Callable[[str], str], keep_decided: bool = False) -> tuple[int, dict]:
    key = _text(data.get("external_key"), "external_key", 200)
    with engine.begin() as conn:
        row = None
        if key:
            row = conn.execute(select(action_items).where(action_items.c.external_key == key)
                               .with_for_update()).first()
        if row is not None and keep_decided and row.archived_at is not None and row.status == "pending" \
                and row.archived_by == actor:
            # The stager withdrew it itself (lead was no-bid, or no rep email): it comes back
            # as a pending item once it is wanted again. One archived by Julio stays archived.
            conn.execute(update(action_items).where(action_items.c.id == row.id).values(
                archived_at=None, archived_by=None, updated_by=actor, updated_at=utcnow()))
            _event(conn, row.id, actor, actor_kind, "restored", from_status=row.status, to_status=row.status,
                   note="Staged again: the reason it was withdrawn no longer holds.")
            row = _get_row(conn, row.id)
        if row is not None and keep_decided and (row.status != "pending" or row.archived_at is not None):
            out = item(row, _titles(conn, [row]))
            out["created"], out["changed"], out["kept"] = False, False, True
            return 200, out
        if row is not None:
            new = _clean({k: v for k, v in data.items() if k != "external_key"}, resolve, creating=False)
            fresh, changed = _apply_content(conn, row, new, actor, actor_kind)
            out = item(fresh, _titles(conn, [fresh]))
            out["created"], out["changed"] = False, changed
            return 200, out
        new = _clean(data, resolve, creating=True)
        _needs_lead(actor_kind, new.get("notice_id"), new.get("action_type"))
        new.setdefault("owner_bot", display(actor) if actor_kind == "bot" else None)
        now = utcnow()
        aid = conn.execute(insert(action_items).values(
            external_key=key, status="pending", content_version=1, created_by=actor, updated_by=actor,
            created_at=now, updated_at=now, **new)).inserted_primary_key[0]
        _event(conn, aid, actor, actor_kind, "created", to_status="pending",
               changes={k: [None, _show(v)] for k, v in new.items() if v is not None})
        fresh = _get_row(conn, aid)
        _emit(conn, "action.staged", fresh, actor)
        out = item(fresh, _titles(conn, [fresh]))
        out["created"], out["changed"] = True, True
        return 201, out


def change(action_id: int, data: dict, actor: str, actor_kind: str, is_owner: bool,
           resolve: Callable[[str], str]) -> dict:
    """PATCH /actions/{id}: content changes and/or a status."""
    status = _choice(data.get("status"), "status", STATUSES)
    note = _text(data.get("note"), "note", 2000)
    sent_version = data.get("content_version")
    stale_msg = None
    with engine.begin() as conn:
        row = _get_row(conn, action_id, lock=True)
        if row.archived_at is not None:
            raise ActionError(409, "This item is archived.")
        if sent_version is not None and int(sent_version) != int(row.content_version or 1):
            raise ActionError(409, f"The item changed (you read version {sent_version}, it is now version "
                                   f"{row.content_version}). Read it again before acting.")
        if status is not None and not is_owner and status in JULIO_ONLY:
            raise ActionError(403, "Only Julio can approve, hold, skip or reopen an item. "
                                   "Bots may mark an approved item completed once they have done it.")
        new = _clean({k: v for k, v in data.items() if k in CONTENT}, resolve, creating=False)
        if new:
            _needs_lead(actor_kind, new.get("notice_id", row.notice_id), new.get("action_type", row.action_type))
        if new and row.action_type in STAGED_ONLY_BY_SCANNER:
            raise ActionError(409, "This item mirrors a status proposal. Propose again to change it.")
        if status == "completed" and row.action_type in STAGED_ONLY_BY_SCANNER:
            raise ActionError(409, "Approve or skip this item; the scanner completes it.")
        if new:
            if status is not None:
                raise ActionError(422, "Send content changes and a status in separate requests, "
                                       "so Julio's decision is always on what he saw.")
            row, _ = _apply_content(conn, row, new, actor, actor_kind)
        if status is not None and status != row.status:
            stale_msg = _set_status(conn, row, status, note, actor, actor_kind, is_owner)
        elif status is not None and note and is_owner:
            conn.execute(update(action_items).where(action_items.c.id == row.id)
                         .values(decision_note=note, updated_by=actor, updated_at=utcnow()))
            _event(conn, row.id, actor, actor_kind, "note", from_status=row.status, to_status=row.status,
                   note=note)
        fresh = _get_row(conn, action_id)
        out = item(fresh, _titles(conn, [fresh]))
    if stale_msg:
        raise ActionError(409, stale_msg)
    if is_owner and status in ("approved", "skipped") and fresh.action_type in STAGED_ONLY_BY_SCANNER:
        # Approve accepts the bot's status proposal, Skip turns it down (its own transaction).
        from . import proposal_approvals
        result = proposal_approvals.after_decision(out, actor)
        if result is not None:
            with engine.connect() as conn:
                again = _get_row(conn, action_id)
                out = item(again, _titles(conn, [again]))
            out["proposal"] = result
    return out


def _set_status(conn, row, status: str, note: Optional[str], actor: str, actor_kind: str,
                is_owner: bool) -> Optional[str]:
    """Returns a message when a bot's completion was refused (the transaction keeps the reset)."""
    now = utcnow()
    values: dict = {"status": status, "updated_by": actor, "updated_at": now}
    if status == "completed":
        if not is_owner:
            if row.status != "approved":
                raise ActionError(409, f"Only an approved item can be marked completed (this one is {row.status}). "
                                       f"Wait for Julio's approval.")
            if row.approved_version is not None and row.approved_version != row.content_version:
                raise ActionError(409, "The item changed after Julio approved it. It needs his approval again.")
            if not note:
                raise ActionError(422, "note is required: say what you sent, to whom and where "
                                       "(e.g. \"Sent 4 RFQs from Outlook, thread ids in outreach\").")
            now_v = _notice_version(conn, row.notice_id)
            if row.notice_version is not None and now_v is not None and now_v != row.notice_version:
                conn.execute(update(action_items).where(action_items.c.id == row.id).values(
                    status="pending", approved_version=None, notice_version=None, updated_by="scanner",
                    updated_at=now))
                _event(conn, row.id, "scanner", "scanner", "reset", from_status=row.status, to_status="pending",
                       note=f"SAM amended the notice after Julio approved (version {row.notice_version} "
                            f"-> {now_v}); {actor}'s completion was refused.")
                _emit(conn, "action.staged", _get_row(conn, row.id), "scanner",
                      {"reason": "notice amended after approval"})
                return (f"The notice changed after Julio approved this (version {row.notice_version}, now "
                        f"{now_v}). It is back with him; don't send until he approves again.")
        values.update(completed_by=actor, completed_at=now, completion_note=note)
        event = "action.completed"
    elif status == "pending":
        values.update(approved_version=None, notice_version=None, decided_by=actor, decided_at=now,
                      decision_note=note)
        event = "action.staged"
    else:
        values.update(decided_by=actor, decided_at=now, decision_note=note)
        if status == "approved":
            values.update(approved_version=row.content_version or 1,
                          notice_version=_notice_version(conn, row.notice_id))
        else:
            values.update(approved_version=None, notice_version=None)
        event = "action.decided"
    conn.execute(update(action_items).where(action_items.c.id == row.id).values(**values))
    _event(conn, row.id, actor, actor_kind, "status", from_status=row.status, to_status=status, note=note)
    _emit(conn, event, _get_row(conn, row.id), actor, {"from_status": row.status, "note": note})
    return None


def archive(action_id: int, actor: str, actor_kind: str, is_owner: bool, note: Optional[str] = None) -> dict:
    """DELETE /actions/{id} (Julio) or a bot withdrawing its own pending item:
    the item leaves every list but the row and its history stay."""
    note = _text(note, "note", 2000)
    with engine.begin() as conn:
        row = _get_row(conn, action_id, lock=True)
        if row.archived_at is not None:
            return item(row, _titles(conn, [row]))
        if not is_owner and row.status not in WITHDRAWABLE:
            raise ActionError(403, f"A bot can only withdraw an item still waiting on Julio (this one is {row.status}).")
        conn.execute(update(action_items).where(action_items.c.id == row.id).values(
            archived_at=utcnow(), archived_by=actor, updated_by=actor, updated_at=utcnow()))
        _event(conn, row.id, actor, actor_kind, "archived", from_status=row.status, to_status=row.status, note=note)
        fresh = _get_row(conn, row.id)
        return item(fresh, _titles(conn, [fresh]))


# -------------------------------------------------------------- reads ---

def _order():
    return (action_items.c.deadline_at.is_(None), action_items.c.deadline_at.asc(),
            action_items.c.created_at.desc(), action_items.c.id.desc())


def listing(*, status: Optional[list[str]] = None, notice_id: Optional[str] = None,
            action_type: Optional[str] = None, owner_bot: Optional[str] = None,
            include_archived: bool = False, limit: int = 200, offset: int = 0) -> dict:
    conds = []
    if status:
        bad = [s for s in status if s not in STATUSES]
        if bad:
            raise ActionError(422, f"status: one or more of {', '.join(STATUSES)}")
        conds.append(action_items.c.status.in_(status))
    if notice_id:
        conds.append(action_items.c.notice_id == notice_id)
    if action_type:
        conds.append(action_items.c.action_type == _choice(action_type, "action_type", TYPES))
    if owner_bot:
        conds.append(func.lower(action_items.c.owner_bot) == owner_bot.strip().lower())
    if not include_archived:
        conds.append(action_items.c.archived_at.is_(None))
    where = and_(*conds) if conds else true()
    with engine.connect() as conn:
        total = conn.execute(select(func.count()).select_from(action_items).where(where)).scalar()
        rows = conn.execute(select(action_items).where(where).order_by(*_order())
                            .limit(limit).offset(offset)).all()
        pending = conn.execute(select(func.count()).select_from(action_items).where(
            action_items.c.status == "pending", action_items.c.archived_at.is_(None))).scalar()
        titles = _titles(conn, rows)
    items = [item(r, titles) for r in rows]
    from .action_files import for_actions      # local: action_files imports this module
    files = for_actions([i["id"] for i in items])
    for i in items:
        i["files"] = files.get(i["id"], [])
    return {"total": total, "pending_count": pending, "limit": limit, "offset": offset, "items": items}


def one(action_id: int) -> dict:
    with engine.connect() as conn:
        row = _get_row(conn, action_id)
        ev = conn.execute(select(action_events).where(action_events.c.action_id == action_id)
                          .order_by(action_events.c.id)).all()
        out = item(row, _titles(conn, [row]))
    out["history"] = [{**dict(e._mapping), "at": as_utc(e.at).isoformat() if e.at else None} for e in ev]
    return out


def pending_count() -> int:
    with engine.connect() as conn:
        return conn.execute(select(func.count()).select_from(action_items).where(
            action_items.c.status == "pending", action_items.c.archived_at.is_(None))).scalar() or 0


def pending_summary() -> dict:
    """{"count": n, "next_due": ISO or None}: staged items waiting on Julio's decision.
    Items that mirror a status proposal are left out: the Needs the team rundown
    already counts the proposal itself."""
    with engine.connect() as conn:
        n, soonest = conn.execute(select(func.count(), func.min(action_items.c.deadline_at)).where(
            action_items.c.status.in_(OPEN), action_items.c.archived_at.is_(None),
            action_items.c.action_type.notin_(STAGED_ONLY_BY_SCANNER))).one()
    return {"count": n or 0, "next_due": as_utc(soonest).isoformat() if soonest else None}


def pending_for(notice_ids: Iterable[str]) -> dict[str, dict]:
    """{notice_id: {"count": n, "items": [short items, soonest deadline first]}} for
    items waiting on Julio's decision (pending, not archived). Leads with none are absent."""
    ids = sorted({n for n in notice_ids if n})
    if not ids:
        return {}
    out: dict[str, dict] = {}
    with engine.connect() as conn:
        rows = conn.execute(select(action_items.c.id, action_items.c.notice_id, action_items.c.title,
                                   action_items.c.action_type, action_items.c.status, action_items.c.owner_bot,
                                   action_items.c.deadline_at, action_items.c.qa_status)
                            .where(action_items.c.notice_id.in_(ids), action_items.c.status.in_(OPEN),
                                   action_items.c.archived_at.is_(None))
                            .order_by(*_order())).all()
    for r in rows:
        d = out.setdefault(r.notice_id, {"count": 0, "items": []})
        d["count"] += 1
        d["items"].append({"id": r.id, "title": r.title, "action_type": r.action_type, "status": r.status,
                           "owner_bot": r.owner_bot, "qa_status": r.qa_status,
                           "deadline_at": as_utc(r.deadline_at).isoformat() if r.deadline_at else None})
    return out


def for_notice(notice_id: str) -> list[dict]:
    """Every non-archived item tied to one lead (any status), for the lead page."""
    return listing(notice_id=notice_id, limit=200)["items"]
