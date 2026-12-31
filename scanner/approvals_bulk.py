"""Approvals clean-up and group decisions (Dec 23).

On Dec 23 Approvals held 109 items, about 101 of them supplier quote request
drafts on leads already marked no-bid (Geoffrey's count). Three causes, fixed
here and in sourcing.py / actions.py:

1. The scanner drafted quote requests without looking at the lead's label.
   `dead_leads` says which leads are done: a no-bid style label (from Julio, or
   a bot's once its one-day hold is over), the scanner's own hard reject
   (clearance, holders-only contract vehicle, the AI finalist check) on a lead
   nobody marked, or a deadline that has passed.
2. Drafts stayed open after the lead died. `archive_dead_drafts` (each scan)
   archives the scanner's own pending drafts on dead leads. Archived, not
   skipped: only Julio decides, the row and its history stay, nothing is sent.
3. Each scan rewrote its drafts, and a rewrite sends an approved item back to
   pending. The scanner now leaves alone any item that is no longer pending
   (actions.stage keep_decided).

Group decisions on the Approvals page, Julio only, each item logged as if he had
tapped it:

* Approve these: approves only items that pass `bulk_blocker` (still pending,
  has a recipient email, not past due, QA checked, lead not dead). The rest stay
  for him one by one, with the reason.
* Clear the no-bid ones: archives every pending item on a dead lead, unsent.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Iterable, Optional

from sqlalchemy import select

from . import actions
from .db import action_items, as_utc, engine, opportunities, scores
from .effective_deadline import DUE

MARKED = ("bid", "research", "interested")
HARD_REJECTS = {"restricted_vehicle": "holders-only contract vehicle",
                "finalist": "the AI finalist check found a blocker",
                "out_of_capability": "out of Pardo's capability (for example a clearance)"}
EMAIL = re.compile(r"[^@\s,;<>]+@[^@\s,;<>]+\.[A-Za-z]{2,}")
SCANNER = "scanner"


def dead_leads(conn, notice_ids: Iterable[str], now: Optional[datetime] = None,
               profiles: Optional[dict] = None) -> dict[str, str]:
    """{notice_id: why} for leads no outside request should go out for."""
    from .botmoves import REJECTION_LABELS
    from .config import load_profiles
    from .gate import _latest_labels
    ids = sorted({n for n in notice_ids if n})
    if not ids:
        return {}
    now = now or datetime.now(timezone.utc)
    profiles = profiles or load_profiles()
    labels: dict[str, str] = {}
    for pid in profiles:
        for nid, label in _latest_labels(conn, pid).items():
            if nid in ids and (nid not in labels or label in MARKED):
                labels[nid] = label
    out: dict[str, str] = {}
    deadlines = dict(conn.execute(select(opportunities.c.notice_id, DUE)
                                  .where(opportunities.c.notice_id.in_(ids))).all())
    rejected: dict[str, list[str]] = {}
    for nid, by in conn.execute(select(scores.c.notice_id, scores.c.rejected_by)
                                .where(scores.c.notice_id.in_(ids),
                                       scores.c.profile_id.in_(list(profiles)))).all():
        rejected.setdefault(nid, []).append(by)
    passed = set(REJECTION_LABELS) | {"cancelled"}
    for nid in ids:
        label = labels.get(nid)
        due = as_utc(deadlines.get(nid))
        if label in passed:
            out[nid] = f"lead marked {label.replace('_', '-')}"
        elif due is not None and due < now:
            out[nid] = "deadline passed"
        elif label not in MARKED:
            bys = rejected.get(nid) or []
            if bys and all(b in HARD_REJECTS for b in bys):
                out[nid] = f"the scanner rejected the lead: {HARD_REJECTS[bys[0]]}"
    return out


def has_email(recipients) -> bool:
    return any(EMAIL.search(str(r)) for r in (recipients or []))


def bulk_blocker(row, dead: dict[str, str], now: datetime) -> Optional[str]:
    """Why Approve these leaves this item for Julio to look at himself, or None."""
    if row.archived_at is not None:
        return "archived"
    if row.status != "pending":
        return f"already {row.status}"
    if row.notice_id and row.notice_id in dead:
        return dead[row.notice_id]
    due = as_utc(row.deadline_at)
    if due is not None and due < now:
        return "past due"
    if row.action_type in ("supplier_rfq", "buyer_qa", "rfi_response", "oem_outreach") and \
            not has_email(row.recipients):
        return "no recipient email"
    if row.action_type == "status_proposal":
        return None                  # nothing is sent; Approve sets the lead's status (Dec 24)
    if row.qa_status in (None, "unverified"):
        return "QA not checked"
    if row.qa_status == "fail":
        return "QA failed"
    return None


def _pending_rows(conn, ids: Optional[Iterable[int]] = None):
    q = select(action_items).where(action_items.c.status == "pending", action_items.c.archived_at.is_(None))
    if ids is not None:
        q = q.where(action_items.c.id.in_(list(ids)))
    return conn.execute(q).all()


def rundown(now: Optional[datetime] = None) -> dict:
    """What the group buttons would do right now, for the Approvals page."""
    now = now or datetime.now(timezone.utc)
    with engine.connect() as conn:
        rows = _pending_rows(conn)
        dead = dead_leads(conn, [r.notice_id for r in rows], now)
    ok, dead_ids, held = [], [], {}
    for r in rows:
        why = bulk_blocker(r, dead, now)
        if why is None:
            ok.append(r.id)
        else:
            held[why] = held.get(why, 0) + 1
        if r.notice_id in dead:
            dead_ids.append(r.id)
    reasons = [{"reason": k, "count": v} for k, v in sorted(held.items(), key=lambda kv: -kv[1])]
    return {"pending": len(rows), "approvable_ids": sorted(ok), "dead_ids": sorted(dead_ids),
            "left_for_you": reasons}


def approve_many(ids: Iterable[int], actor: str, actor_kind: str, note: Optional[str] = None) -> dict:
    """Julio approves a group. Each item is checked again here, then approved exactly
    as a single Approve would be; the rest come back under `skipped` with the reason."""
    now = datetime.now(timezone.utc)
    ids = sorted({int(i) for i in ids})
    with engine.connect() as conn:
        rows = {r.id: r for r in conn.execute(select(action_items).where(action_items.c.id.in_(ids))).all()}
        dead = dead_leads(conn, [r.notice_id for r in rows.values()], now)
    decided, skipped, out_rows = [], [], {}
    for aid in ids:
        r = rows.get(aid)
        why = "not found" if r is None else bulk_blocker(r, dead, now)
        if why:
            skipped.append({"id": aid, "notice_id": r.notice_id if r is not None else None,
                            "reason": why, "code": 404 if r is None else 409})
            continue
        try:
            got = actions.change(aid, {"status": "approved", "note": note, "content_version": r.content_version},
                                 actor, actor_kind, True, lambda n: n)
        except actions.ActionError as e:
            skipped.append({"id": aid, "notice_id": r.notice_id, "reason": e.message, "code": e.status})
            continue
        decided.append({"id": aid, "notice_id": r.notice_id})
        out_rows[aid] = got
    return {"decided": decided, "skipped": skipped, "rows": out_rows,
            "counts": {"decided": len(decided), "skipped": len(skipped)}}


def clear_dead(actor: str, actor_kind: str, is_owner: bool, ids: Optional[Iterable[int]] = None,
               only_created_by: Optional[str] = None, now: Optional[datetime] = None) -> dict:
    """Archive pending items on dead leads, unsent, each with the reason in its history."""
    now = now or datetime.now(timezone.utc)
    with engine.connect() as conn:
        rows = _pending_rows(conn, ids)
        dead = dead_leads(conn, [r.notice_id for r in rows], now)
    cleared, skipped = [], []
    for r in rows:
        if r.notice_id not in dead or (only_created_by and r.created_by != only_created_by):
            continue
        try:
            actions.archive(r.id, actor, actor_kind, is_owner,
                            note=f"Cleared without sending: {dead[r.notice_id]}.")
        except actions.ActionError as e:
            skipped.append({"id": r.id, "notice_id": r.notice_id, "reason": e.message, "code": e.status})
            continue
        cleared.append({"id": r.id, "notice_id": r.notice_id, "reason": dead[r.notice_id]})
    return {"cleared": cleared, "skipped": skipped,
            "counts": {"cleared": len(cleared), "skipped": len(skipped)}}


def archive_dead_drafts(now: Optional[datetime] = None) -> dict:
    """The scan-cycle step: the scanner withdraws its own pending drafts on dead
    leads, and its supplier quote requests with no recipient email (nobody to send
    them to). Either comes back by itself if the reason goes away (actions.stage)."""
    out = clear_dead(SCANNER, SCANNER, False, only_created_by=SCANNER, now=now)
    no_email = 0
    with engine.connect() as conn:
        rows = [r for r in _pending_rows(conn) if r.created_by == SCANNER and r.action_type == "supplier_rfq"
                and not has_email(r.recipients)]
    for r in rows:
        try:
            actions.archive(r.id, SCANNER, SCANNER, False,
                            note="Withdrawn: no rep email on the Distributors page. It comes back once one is added.")
            no_email += 1
        except actions.ActionError:
            pass
    return {"archived": out["counts"]["cleared"], "no_email": no_email, "errors": out["counts"]["skipped"]}
