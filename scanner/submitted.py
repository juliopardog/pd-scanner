"""Bid tracking part 1: Mark submitted.

Julio records a bid he sent: the day it went, his total price, the proposal
file name and the contracting officer. His four bots (SCANNER_BOT_SUBMIT_MARKERS)
may record it for him too and read submitted bids back, price included. A bot's
mark shows in his Brief's "Bots changed" card, where Undo takes it back (or, when
the bot changed a record Julio had already made, puts his record back as it was),
and every mark is in the audit log (audit.py). Marking sets the bid's status to
"bid" (if it isn't already) and adds one status_note fact for the bots, with the
date and contracting officer. The price stays out of facts, events and briefs,
which go further than the submitted-bid endpoints.
A market research answer (sources sought, RFI...) is stored too, as kind "response":
it is not a Revenue bid, its status is "research", and no award is watched for it.
A bid can also be marked stale (no award found), which only takes it out of the
Submitted count.
Award watch (part 2) and the debrief reminder (part 5) start from these rows.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Optional

from sqlalchemy import delete, insert, or_, select, update

from .db import engine, opportunities, submitted_bids, utcnow
from .effective_deadline import API_COLUMNS, row_fields


BID, RESPONSE = "bid", "response"
RESPONSE_TYPES = frozenset({"sources sought", "presolicitation", "special notice", "rfi",
                            "request for information", "market research"})
# "Request for Information Technology ..." is an IT buy, not an RFI.
RESPONSE_TITLE = re.compile(r"\b(?:RFIs?|requests?\s+for\s+information(?!\s+technology\b)|sources?[\s-]+sought|"
                            r"market\s+research|market\s+survey)\b", re.I)
RESPONSE_NUMBER = re.compile(r"(?<![A-Z])RFI(?![A-Z])", re.I)      # RFI-12, 27-RFI, RFI2027; not RFID
RESPONSE_NOTE = "Market research response sent"
STALE_FACT = "Marked stale: no award found"


class SubmitError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _clean(v: Optional[str], n: int) -> Optional[str]:
    v = " ".join((v or "").split())
    return v[:n] or None


def _row(r) -> dict:
    d = dict(r._mapping)
    for k in ("created_at", "updated_at", "stale_at"):
        d[k] = d[k].isoformat() if d.get(k) else None
    d["kind"] = d.get("kind") or BID
    return d


def classify(notice_type: Optional[str], base_type: Optional[str], title: Optional[str],
             solicitation_number: Optional[str]) -> str:
    """"response" for an answer to market research (nobody is paid from it), else "bid"."""
    current = (notice_type or "").strip().lower()
    # SAM keeps the ORIGINAL type in base_type: a real solicitation that began as a
    # presolicitation is still a bid. As in scoring, it only counts when the current
    # type is missing or a modification.
    if not current or current.startswith("modification"):
        current = (base_type or "").strip().lower() or current
    if current in RESPONSE_TYPES:
        return RESPONSE
    if RESPONSE_TITLE.search(title or "") or RESPONSE_NUMBER.search(solicitation_number or ""):
        return RESPONSE
    return BID


def _sent_summary(kind: str, submitted_on: str, contracting_officer: Optional[str]) -> str:
    """The status_note fact for the bots: no price, ever."""
    what = "sent a market research response" if kind == RESPONSE else "submitted the bid"
    return f"Julio {what} on {submitted_on}" + (f" to {contracting_officer}" if contracting_officer else "") + "."


def mark(notice_id: str, who: str, submitted_on: date, total_price: Optional[float] = None,
         proposal_file: Optional[str] = None, contracting_officer: Optional[str] = None,
         profile_id: Optional[str] = None, by_bot: bool = False) -> dict:
    """Record (or correct) a submitted bid. Callers check who may (Julio, or a bot
    in SCANNER_BOT_STATUS_SETTERS with by_bot=True). A bot's mark keeps any price,
    file or contracting officer it didn't send, so it never wipes what Julio entered."""
    from . import bidrecord
    from .deadlines import today_et
    if submitted_on > today_et():
        raise SubmitError(422, "the submitted date can't be in the future")
    if total_price is not None and total_price < 0:
        raise SubmitError(422, "the total price can't be negative")
    pf, co = _clean(proposal_file, 255), _clean(contracting_officer, 255)
    with engine.begin() as c:
        o = c.execute(select(opportunities.c.type, opportunities.c.base_type, opportunities.c.title,
                             opportunities.c.solicitation_number)
                      .where(opportunities.c.notice_id == notice_id)).first()
        if not o:
            raise SubmitError(404, "notice not found")
        kind = classify(o.type, o.base_type, o.title, o.solicitation_number)
        prev = c.execute(select(submitted_bids).where(submitted_bids.c.notice_id == notice_id)).first()
        before = None
        if by_bot and prev is not None:
            from .botmoves import _owners
            if prev.marked_by and prev.marked_by not in _owners(c):
                before = prev.before_bot          # a bot changed it already: keep Julio's version from before that
            else:
                before = {"submitted_on": prev.submitted_on, "total_price": prev.total_price,
                          "proposal_file": prev.proposal_file, "contracting_officer": prev.contracting_officer,
                          "marked_by": prev.marked_by, "fact_id": prev.fact_id,
                          "summary": _fact_summary(c, prev.fact_id)}
            total_price = prev.total_price if total_price is None else total_price
            pf = prev.proposal_file if pf is None else pf
            co = prev.contracting_officer if co is None else co
        now = utcnow()
        values = dict(submitted_on=submitted_on.isoformat(), total_price=total_price, proposal_file=pf,
                      contracting_officer=co, marked_by=who, before_bot=before, updated_at=now, kind=kind)
        if prev is not None and (prev.kind or BID) != kind:
            values.update(stale_at=None, stale_by=None, stale_note=None)
        summary = _sent_summary(kind, submitted_on.isoformat(), co)
        if prev is None or summary != _fact_summary(c, prev.fact_id):
            old = prev.fact_id if prev is not None and prev.fact_id and _fact_open(c, prev.fact_id) else None
            fact = bidrecord.add_fact(notice_id, who, "status_note", summary, conn=c, supersedes=old)
            values["fact_id"] = fact["id"]
        if prev is None:
            c.execute(insert(submitted_bids).values(notice_id=notice_id, profile_id=profile_id,
                                                    created_by=who, created_at=now, **values))
        else:
            c.execute(update(submitted_bids).where(submitted_bids.c.notice_id == notice_id).values(**values))
        current = bidrecord.julio_status(c, notice_id)
        if kind == RESPONSE:
            # Not a bid: it belongs with market research. Any other call he made stands.
            if not current or current.get("status") == "bid":
                bidrecord.set_status(notice_id, "research", who, note=RESPONSE_NOTE, conn=c,
                                     profile_id=profile_id, on_behalf_of=bidrecord.JULIO if by_bot else None)
        elif not current or current.get("status") != "bid":
            # Every bot allowed to mark submitted (SCANNER_BOT_SUBMIT_MARKERS) sets "bid" here,
            # status setter or not: Julio's call (Dec 15). It's in the audit log and his Brief.
            bidrecord.set_status(notice_id, "bid", who, note="Marked submitted", conn=c, profile_id=profile_id,
                                 on_behalf_of=bidrecord.JULIO if by_bot else None)
        return _row(c.execute(select(submitted_bids).where(submitted_bids.c.notice_id == notice_id)).one())


def _fact_open(conn, fact_id: int) -> bool:
    from .db import bid_facts
    r = conn.execute(select(bid_facts.c.superseded_by_id).where(bid_facts.c.id == fact_id)).first()
    return r is not None and r.superseded_by_id is None


def _fact_summary(conn, fact_id: Optional[int]) -> Optional[str]:
    if not fact_id:
        return None
    from .db import bid_facts
    return conn.execute(select(bid_facts.c.summary).where(bid_facts.c.id == fact_id)).scalar()


def can_mark(bot: str) -> bool:
    """True for the bots that may mark a bid submitted and read it back (SCANNER_BOT_SUBMIT_MARKERS)."""
    from .config import settings
    return (bot or "").strip().lower() in settings.bot_submit_markers


OUTSIDE_TEXT = ("title", "solicitation_number", "award_watch.winner", "award_watch.suggestion")


def for_bot(row: dict) -> dict:
    """What a bot reads: the whole record, price included, minus the undo copy of Julio's
    earlier entry (the audit log keeps that). Agency-written fields are labelled."""
    from .untrusted import label
    out = {k: v for k, v in row.items() if k != "before_bot"}
    out["price_saved"] = row.get("total_price") is not None
    present = [f for f in OUTSIDE_TEXT if (f.split(".")[0] in out)]
    return label(out, present) if present else out


def bot_marks(since, profile_id: Optional[str] = None) -> list[dict]:
    """Submitted marks a bot made (and Julio hasn't remarked or taken back) since `since`,
    for the Brief's "Bots changed" card. No price."""
    from .botmoves import _owners
    from .db import as_utc
    o = opportunities
    q = (select(submitted_bids.c.notice_id, submitted_bids.c.submitted_on, submitted_bids.c.contracting_officer,
                submitted_bids.c.marked_by, submitted_bids.c.before_bot, submitted_bids.c.updated_at, o.c.title, o.c.solicitation_number,
                *API_COLUMNS)
         .join(o, o.c.notice_id == submitted_bids.c.notice_id)
         .where(submitted_bids.c.marked_by.isnot(None), submitted_bids.c.marked_by.notin_(_owners()),
                submitted_bids.c.updated_at >= since))
    if profile_id:
        q = q.where(submitted_bids.c.profile_id == profile_id)
    with engine.connect() as c:
        rows = c.execute(q).all()
    out = []
    for r in rows:
        at = as_utc(r.updated_at)
        out.append({
            "kind": "submitted", "id": None, "notice_id": r.notice_id, "title": r.title,
            "solicitation_number": r.solicitation_number,
            "response_deadline": as_utc(r.response_deadline).isoformat() if r.response_deadline else None,
            **row_fields(r),
            "status": "submitted", "by": r.marked_by,
            "restores": r.before_bot is not None,
            "note": ("Updated your submitted record" if r.before_bot is not None else "Marked submitted")
                    + f", sent {r.submitted_on}" + (
                f" to {r.contracting_officer}" if r.contracting_officer else "") + ".",
            "at": at.isoformat() if at else None, "held": False, "counts_at": None,
            "undone_at": None, "undone_by": None, "replaced": False,
        })
    return out


def undo_bot_mark(notice_id: str, who: str = "julio") -> Optional[str]:
    """Take back a bot's latest mark. If the bot made the record, it goes (as with
    unmark). If the bot changed a record Julio had made, his record comes back as it
    was, and the bots' fact goes back to his wording. Returns "removed", "restored",
    or None when there is no bot mark to undo."""
    from . import bidrecord
    from .botmoves import _owners
    with engine.begin() as c:
        prev = c.execute(select(submitted_bids).where(submitted_bids.c.notice_id == notice_id)).first()
        if prev is None or not prev.marked_by or prev.marked_by in _owners(c):
            return None
        b = prev.before_bot
    if not b:
        return "removed" if unmark(notice_id, who) else None
    with engine.begin() as c:
        fact_id = b.get("fact_id")
        if prev.fact_id and prev.fact_id != fact_id and _fact_open(c, prev.fact_id) and b.get("summary"):
            # His old wording may predate the bid / response split.
            summary = (_sent_summary(RESPONSE, b.get("submitted_on"), b.get("contracting_officer"))
                       if prev.kind == RESPONSE else b["summary"])
            fact_id = bidrecord.add_fact(notice_id, who, "status_note", summary, conn=c,
                                         supersedes=prev.fact_id)["id"]
        c.execute(update(submitted_bids).where(submitted_bids.c.notice_id == notice_id).values(
            submitted_on=b.get("submitted_on"), total_price=b.get("total_price"),
            proposal_file=b.get("proposal_file"), contracting_officer=b.get("contracting_officer"),
            marked_by=b.get("marked_by"), fact_id=fact_id, before_bot=None, updated_at=utcnow()))
    return "restored"


def get(notice_id: str) -> Optional[dict]:
    with engine.connect() as c:
        r = c.execute(select(submitted_bids).where(submitted_bids.c.notice_id == notice_id)).first()
    return _row(r) if r else None


def _is_bid():
    return or_(submitted_bids.c.kind.is_(None), submitted_bids.c.kind != RESPONSE)


def list_all() -> list[dict]:
    """Revenue: every submitted bid that isn't stale, newest first, with the notice's
    title and solicitation number."""
    return _list(_is_bid(), submitted_bids.c.stale_at.is_(None))


def list_responses() -> list[dict]:
    """Market research responses sent, newest first (same shape as list_all)."""
    return _list(submitted_bids.c.kind == RESPONSE)


def list_stale() -> list[dict]:
    """Submitted bids marked stale, no award found (same shape as list_all)."""
    return _list(_is_bid(), submitted_bids.c.stale_at.isnot(None))


def _list(*where) -> list[dict]:
    o = opportunities
    with engine.connect() as c:
        rows = c.execute(select(submitted_bids, o.c.title, o.c.solicitation_number, *API_COLUMNS)
                         .join(o, o.c.notice_id == submitted_bids.c.notice_id)
                         .where(*where)
                         .order_by(submitted_bids.c.submitted_on.desc())).all()
    from .db import award_watch
    with engine.connect() as c:
        watch = {w.notice_id: w for w in c.execute(select(award_watch.c.notice_id, award_watch.c.state,
                                                         award_watch.c.winner, award_watch.c.suggestion))}
    out = []
    for r in rows:
        d = _row(r)
        d["response_deadline"] = r.response_deadline.isoformat() if r.response_deadline else None
        d.update(row_fields(r))
        w = watch.get(r.notice_id)
        d["award_watch"] = ({"state": w.state, "winner": w.winner, "suggestion": w.suggestion} if w else None)
        out.append(d)
    return out


def _stale_fact(conn, notice_id: str):
    """The open "Marked stale" fact on this notice, if any."""
    from .db import bid_facts
    return conn.execute(select(bid_facts.c.id, bid_facts.c.summary).where(
        bid_facts.c.notice_id == notice_id, bid_facts.c.kind == "status_note",
        bid_facts.c.superseded_by_id.is_(None), bid_facts.c.summary.like(STALE_FACT + "%"))
        .order_by(bid_facts.c.id.desc()).limit(1)).first()


def _require_bid(conn, notice_id: str):
    r = conn.execute(select(submitted_bids).where(submitted_bids.c.notice_id == notice_id)).first()
    if r is None:
        raise SubmitError(404, "this bid isn't marked submitted; mark it submitted first")
    if r.kind == RESPONSE:
        raise SubmitError(409, "this is a market research response, not a bid; no award comes from it, "
                               "so it can't be stale. Leave it as it is")
    return r


# Neither of these touches updated_at: it dates the submitted mark itself, and moving it
# would put an old bot mark back in the Brief's "Bots changed" card.
def mark_stale(notice_id: str, who: str, note: Optional[str] = None) -> dict:
    """No award found: take the bid out of the Submitted count. The row, the status and
    the award watch stay."""
    from . import bidrecord
    note = _clean(note, 500)
    with engine.begin() as c:
        _require_bid(c, notice_id)
        summary = STALE_FACT + (f" ({note})" if note else "") + "."
        old = _stale_fact(c, notice_id)
        if old is None or old.summary != summary:
            bidrecord.add_fact(notice_id, who, "status_note", summary, conn=c, clip=True,
                               supersedes=old.id if old else None)
        c.execute(update(submitted_bids).where(submitted_bids.c.notice_id == notice_id)
                  .values(stale_at=utcnow(), stale_by=who, stale_note=note))
    return get(notice_id)


def clear_stale(notice_id: str, who: str) -> dict:
    """Put a stale bid back in the Submitted list, and correct the bots' stale fact."""
    from . import bidrecord
    with engine.begin() as c:
        _require_bid(c, notice_id)
        old = _stale_fact(c, notice_id)
        if old is not None:
            bidrecord.add_fact(notice_id, who, "status_note",
                               "No longer stale: the bid is back in the Submitted list.", conn=c, supersedes=old.id)
        c.execute(update(submitted_bids).where(submitted_bids.c.notice_id == notice_id)
                  .values(stale_at=None, stale_by=None, stale_note=None))
    return get(notice_id)


def backfill_kinds(who: str = "system") -> dict:
    """Set `kind` on rows saved before it existed (kind NULL). A row that turns out to
    be a market research response also gets its "bid" status and its "submitted the
    bid" fact corrected. Rows that already have a kind are left alone (mark() sets it),
    so a notice amended later never flips a sent response back into Revenue. Safe to
    run again, and from two processes at once."""
    from . import bidrecord
    o = opportunities
    out = {"checked": 0, "to_response": 0, "to_bid": 0, "status_reverted": 0}
    with engine.connect() as c:
        rows = c.execute(select(submitted_bids, o.c.type, o.c.base_type, o.c.title, o.c.solicitation_number)
                         .join(o, o.c.notice_id == submitted_bids.c.notice_id)
                         .order_by(submitted_bids.c.notice_id)).all()
    for r in rows:
        out["checked"] += 1
        kind = classify(r.type, r.base_type, r.title, r.solicitation_number)
        if r.kind is not None:
            continue
        with engine.begin() as c:
            # The api and worker start together: only the one that changes the row goes on.
            if not c.execute(update(submitted_bids).where(submitted_bids.c.notice_id == r.notice_id,
                                                          submitted_bids.c.kind.is_(None))
                             .values(kind=kind)).rowcount:
                continue
            if kind == BID:
                out["to_bid"] += 1
                continue
            out["to_response"] += 1
            current = bidrecord.julio_status(c, r.notice_id)
            if current and current.get("status") == "bid":
                bidrecord.set_status(r.notice_id, "research", who, conn=c, profile_id=r.profile_id,
                                     note=f"{RESPONSE_NOTE} (moved out of Revenue Submitted)",
                                     on_behalf_of=bidrecord.JULIO)
                out["status_reverted"] += 1
            if (r.fact_id and _fact_open(c, r.fact_id)
                    and "submitted the bid" in (_fact_summary(c, r.fact_id) or "")):
                fact = bidrecord.add_fact(r.notice_id, who, "status_note",
                                          _sent_summary(RESPONSE, r.submitted_on, r.contracting_officer),
                                          conn=c, supersedes=r.fact_id)
                c.execute(update(submitted_bids).where(submitted_bids.c.notice_id == r.notice_id)
                          .values(fact_id=fact["id"]))
    return out


def unmark(notice_id: str, who: str = "julio") -> bool:
    """Take a submitted mark back (entered by mistake). The status stays as it is,
    and the bots' "submitted" fact is replaced by a correction, so nothing still
    tells them the bid went in."""
    from . import bidrecord
    with engine.begin() as c:
        prev = c.execute(select(submitted_bids).where(submitted_bids.c.notice_id == notice_id)).first()
        if prev is None:
            return False
        if prev.fact_id and _fact_open(c, prev.fact_id):
            bidrecord.add_fact(notice_id, who, "status_note",
                               "Correction: the earlier note that Julio submitted this bid was entered by mistake.",
                               conn=c, supersedes=prev.fact_id)
        c.execute(delete(submitted_bids).where(submitted_bids.c.notice_id == notice_id))
        return True


def main(argv: Optional[list[str]] = None) -> int:
    import argparse
    import json

    from .db import ensure_schema, metadata
    p = argparse.ArgumentParser(prog="python -m scanner.submitted")
    p.add_subparsers(dest="cmd", required=True).add_parser(
        "backfill", help="sort submitted rows into bids and market research responses")
    p.parse_args(argv)
    # Not init_db(): that runs the backfill itself, and the counts here would all be zero.
    metadata.create_all(engine)
    ensure_schema()
    print(json.dumps(backfill_kinds()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
