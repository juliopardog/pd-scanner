"""Bot status proposals that were copied into Approvals (Dec 24 to Dec 25).

Julio's Dec 25 rule: Approvals is only for a bot asking a team member something,
and every bid decision happens in Needs the team. New proposals are no longer
copied here (bidrecord.propose_status doesn't call `stage`). What stays is the
upkeep for copies made before that, so history stays consistent:

* Approving such an item still accepts its proposal, and skipping it rejects it.
* Deciding the proposal in Needs the team or on the lead page closes its item.
* A replaced or stale proposal's item is archived.

`stage` is kept for tests and in case the rule changes back. Nothing here sends
anything outside the scanner.
"""
from __future__ import annotations

import logging
from typing import Optional

from sqlalchemy import insert, select, update

from .db import action_events, action_items, opportunities, utcnow
from .effective_deadline import DUE

log = logging.getLogger(__name__)

KEY_PREFIX = "status-proposal:"
TYPE = "status_proposal"
WANTED = ("bid", "research", "interested")
WORDS = {"bid": "bid", "research": "research", "interested": "interested"}


def key_for(proposal_id: int) -> str:
    return f"{KEY_PREFIX}{int(proposal_id)}"


def proposal_id_of(external_key: Optional[str]) -> Optional[int]:
    if not external_key or not external_key.startswith(KEY_PREFIX):
        return None
    try:
        return int(external_key[len(KEY_PREFIX):])
    except ValueError:
        return None


def _bot(name: str) -> str:
    try:
        from .config import settings
        return settings.display_name(name)
    except Exception:       # a display name must never stop a proposal
        return name


def _log(conn, action_id: int, actor: str, kind: str, event: str, before: Optional[str], after: Optional[str],
         note: Optional[str]) -> None:
    conn.execute(insert(action_events).values(
        action_id=action_id, at=utcnow(), actor=(actor or "")[:64], actor_kind=kind, event=event,
        from_status=before, to_status=after, note=note))


def stage(conn, proposal: dict) -> Optional[int]:
    """Called in the proposal's own transaction. Returns the new item's id, or None
    for a no-bid or cancelled proposal."""
    if proposal.get("status") not in WANTED:
        return None
    nid = proposal["notice_id"]
    opp = conn.execute(select(opportunities.c.title, DUE,
                              opportunities.c.version).where(opportunities.c.notice_id == nid)).first()
    who = _bot(proposal["author"])
    word = WORDS[proposal["status"]]
    title = f"{who} proposes {word}: {(opp.title if opp else None) or nid}"[:300]
    summary = (f"{who} proposes marking this lead {word}. Reason: {proposal['reason']}\n\n"
               f"Approve marks it {word}. Skip turns the proposal down. Nothing is sent to anyone.")[:4000]
    now = utcnow()
    aid = conn.execute(insert(action_items).values(
        external_key=key_for(proposal["id"]), notice_id=nid, title=title, action_type=TYPE, owner_bot=who,
        summary=summary, recipients=None, artifact_paths=None, qa_status="unverified",
        deadline_at=opp.response_deadline if opp else None, status="pending", content_version=1,
        created_by=proposal["author"], updated_by=proposal["author"], created_at=now, updated_at=now,
    )).inserted_primary_key[0]
    _log(conn, aid, proposal["author"], "bot", "created", None, "pending",
         f"Staged from status proposal #{proposal['id']}.")
    from .subscriptions import emit
    emit(conn, "action.staged", nid, proposal["author"], kind=TYPE,
         payload={"action_id": aid, "external_key": key_for(proposal["id"]), "title": title,
                  "owner_bot": who, "status": "pending", "proposal_id": proposal["id"]})
    return aid


def close(conn, proposal_id: int, state: str, who: str) -> None:
    """The proposal was decided or replaced: close its Approvals item to match.
    accepted -> completed, rejected -> skipped, superseded or stale -> archived."""
    row = conn.execute(select(action_items).where(action_items.c.external_key == key_for(proposal_id))).first()
    if row is None or row.archived_at is not None or row.status in ("completed", "skipped"):
        return
    now = utcnow()
    kind = "human" if state in ("accepted", "rejected") and who != "scanner" else "scanner"
    if state == "accepted":
        conn.execute(update(action_items).where(action_items.c.id == row.id).values(
            status="completed", completed_by=who, completed_at=now, decided_by=row.decided_by or who,
            decided_at=row.decided_at or now, completion_note="Proposal accepted: the lead's status is set.",
            updated_by=who, updated_at=now))
        _log(conn, row.id, who, kind, "status", row.status, "completed", "Proposal accepted.")
    elif state == "rejected":
        conn.execute(update(action_items).where(action_items.c.id == row.id).values(
            status="skipped", decided_by=who, decided_at=now, approved_version=None, notice_version=None,
            decision_note=row.decision_note or "Proposal turned down.", updated_by=who, updated_at=now))
        _log(conn, row.id, who, kind, "status", row.status, "skipped", "Proposal turned down.")
    else:
        note = ("Replaced by a newer proposal from the same bot." if state == "superseded" else
                "The lead changed after this was proposed, so the bot was asked to look again.")
        conn.execute(update(action_items).where(action_items.c.id == row.id).values(
            archived_at=now, archived_by="scanner", updated_by="scanner", updated_at=now))
        _log(conn, row.id, "scanner", "scanner", "archived", row.status, row.status, note)


def close_open(conn, notice_id: str, author: Optional[str], state: str, who: str,
               except_id: Optional[int] = None) -> None:
    """Close the items of every proposal on this lead that is no longer pending."""
    from .db import status_proposals
    q = select(status_proposals.c.id).where(status_proposals.c.notice_id == notice_id,
                                            status_proposals.c.state == state)
    if author:
        q = q.where(status_proposals.c.author == author)
    for (pid,) in conn.execute(q).all():
        if pid != except_id:
            close(conn, pid, state, who)


def after_decision(row: dict, who: str) -> Optional[dict]:
    """Julio approved or skipped a proposal's item in Approvals (already committed).
    Decide the proposal to match. Returns what happened, for the response."""
    pid = proposal_id_of(row.get("external_key"))
    if pid is None or row.get("status") not in ("approved", "skipped"):
        return None
    from . import bidrecord
    accept = row["status"] == "approved"
    try:
        out = bidrecord.decide_proposal(pid, who, accept, row.get("decision_note"))
        return {"proposal_id": pid, "state": out["state"]}
    except bidrecord.RecordError as e:
        # Already decided elsewhere, or stale: the item can't stand as a live approval.
        from .db import engine
        with engine.begin() as conn:
            p = conn.execute(select(action_items).where(action_items.c.external_key == key_for(pid))).first()
            if p is not None and p.archived_at is None:
                now = utcnow()
                conn.execute(update(action_items).where(action_items.c.id == p.id).values(
                    archived_at=now, archived_by="scanner", updated_by="scanner", updated_at=now))
                _log(conn, p.id, "scanner", "scanner", "archived", p.status, p.status,
                     f"The proposal could not be decided: {e.message}")
        return {"proposal_id": pid, "state": "not_decided", "reason": e.message}
    except Exception:           # the item decision stands; the proposal stays in Needs the team
        log.exception("deciding proposal %s from Approvals failed", pid)
        return {"proposal_id": pid, "state": "not_decided",
                "reason": "the scanner hit an error; decide it in Needs the team"}
