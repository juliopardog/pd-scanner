"""Decision log (review doc section 6, idea 1).

One row per Jev call and per bot status or proposal: the options offered, the
pick, whether it stuck and what settled it, the notice version it was made on,
and later the outcome of the bid. It is a record only. Nothing here changes a
score, a status or a hold; the scanner works exactly as before without it.

States:
- jev: ``applied`` (Jev in active mode, its answers move the score),
  ``shadow`` (answers kept but the score ignores them) or ``error`` (the rules
  scored it alone; ``fallback`` says so).
- bot_status: ``accepted`` (counts at once), ``held`` (a rejection on its
  24-hour hold), then ``accepted`` by ``hold``, ``rejected`` by ``undo:<who>``,
  or ``superseded`` by a newer status.
- proposal: ``pending``, then ``accepted`` / ``rejected`` by the person who
  decided, or ``superseded``.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from sqlalchemy import and_, func, insert, or_, select, update

from .db import as_utc, decisions, engine, feedback, opportunities, utcnow

STATUS_OPTIONS = ("interested", "not_interested", "bid", "no_bid", "research", "won", "lost", "not_useful",
                  "cancelled")
PROPOSAL_OPTIONS = ("bid", "no_bid", "research", "cancelled")
JEV_MOVES = ("promote", "keep", "drop")
OUTCOMES = ("won", "lost", "no_award")
OPEN_STATES = ("held", "accepted", "pending", "applied", "shadow")


def _version(conn, notice_id: str) -> Optional[int]:
    return conn.execute(select(opportunities.c.version)
                        .where(opportunities.c.notice_id == notice_id)).scalar()


def record(conn, *, kind: str, notice_id: str, actor: str, pick: Optional[str],
           options: Iterable[Any] | dict, state: str, profile_id: Optional[str] = None,
           detail: Optional[dict] = None, fallback: Optional[str] = None,
           feedback_id: Optional[int] = None, proposal_id: Optional[int] = None,
           hold_until: Optional[datetime] = None, notice_version: Optional[int] = None) -> int:
    """Add one decision row in the caller's transaction. Returns its id."""
    if notice_version is None:
        notice_version = _version(conn, notice_id)
    opts = options if isinstance(options, dict) else list(options)
    return conn.execute(insert(decisions).values(
        notice_id=notice_id, profile_id=profile_id, kind=kind, actor=(actor or "")[:64],
        options=opts, pick=(pick or None) and str(pick)[:32], detail=detail, fallback=fallback,
        notice_version=notice_version, state=state, feedback_id=feedback_id,
        proposal_id=proposal_id, hold_until=hold_until, created_at=utcnow())).inserted_primary_key[0]


def _settle(conn, where, state: str, by: str, now: Optional[datetime] = None) -> int:
    res = conn.execute(update(decisions).where(where).values(
        state=state, settled_by=(by or "")[:64], settled_at=now or utcnow()))
    return res.rowcount or 0


# ------------------------------------------------------------- bot status ---

def bot_status(conn, *, notice_id: str, profile_id: Optional[str], bot: str, label: str,
               feedback_id: int, note: Optional[str] = None) -> int:
    """A bot set a bid's status (set_status with a bot author)."""
    from .botmoves import REJECTION_LABELS, hold_cutoff
    hold_until = None
    state = "accepted"
    if label in REJECTION_LABELS and hold_cutoff() is not None:
        from .config import settings
        state = "held"
        hold_until = utcnow() + timedelta(hours=settings.bot_hold_hours)
    return record(conn, kind="bot_status", notice_id=notice_id, profile_id=profile_id, actor=bot,
                  pick=label, options=STATUS_OPTIONS, state=state, feedback_id=feedback_id,
                  hold_until=hold_until, detail={"note": (note or "")[:300]} if note else None)


def status_set(conn, *, notice_id: str, profile_id: Optional[str], author: str, label: str,
               feedback_id: int) -> None:
    """Any new status on a bid. The log follows what counts (botmoves), so a held
    rejection doesn't supersede anything until its hold ends."""
    reconcile(conn, notice_id)


def undone(conn, feedback_id: int, by: str) -> None:
    """Julio pressed Undo on a bot status. Undo is final for that row."""
    nid = conn.execute(select(feedback.c.notice_id).where(feedback.c.id == feedback_id)).scalar()
    _settle(conn, and_(decisions.c.feedback_id == feedback_id, decisions.c.kind == "bot_status",
                       decisions.c.state.in_(OPEN_BOT_STATES)), "rejected", f"undo:{by}")
    if nid:
        reconcile(conn, nid)


OPEN_BOT_STATES = ("held", "accepted", "superseded")   # recomputed from feedback; rejected/stale are final
TERMINAL_LABELS = ("won", "lost")


def reconcile(conn, notice_id: str, now: Optional[datetime] = None) -> None:
    """Bring one bid's log in line with its feedback as it counts right now:
    each open bot status is held, accepted (by the hold once it ends) or
    superseded by a newer status that counts; and the outcome follows the
    latest won/lost that counts (an undone or still-held one doesn't)."""
    from .botmoves import REJECTION_LABELS, _replaced, counts, is_held
    now = now or datetime.now(timezone.utc)
    rows = conn.execute(select(decisions.c.id, decisions.c.state, decisions.c.settled_by,
                               decisions.c.feedback_id)
                        .where(decisions.c.notice_id == notice_id, decisions.c.kind == "bot_status",
                               decisions.c.state.in_(OPEN_BOT_STATES))).all()
    for d in rows:
        fb = conn.execute(select(feedback.c.id, feedback.c.notice_id, feedback.c.label, feedback.c.author,
                                 feedback.c.created_at, feedback.c.undone_at, feedback.c.undone_by)
                          .where(feedback.c.id == d.feedback_id)).first()
        if fb is None:
            continue
        if fb.undone_at is not None and fb.undone_by == "amendment":
            state, by = "stale", "amendment"       # recheck.py: the notice changed during the hold
        elif fb.undone_at is not None:
            state, by = "rejected", f"undo:{fb.undone_by or 'julio'}"
        elif _replaced(conn, [fb], now):
            newer = conn.execute(select(feedback.c.author).where(
                feedback.c.notice_id == fb.notice_id, feedback.c.id > fb.id, counts(now))
                .order_by(feedback.c.id).limit(1)).scalar()
            state, by = "superseded", f"newer_status:{newer}"
        elif is_held(fb, now):
            state, by = "held", None
        else:
            state, by = "accepted", ("hold" if fb.label in REJECTION_LABELS else None)
        if (state, by) != (d.state, d.settled_by):
            conn.execute(update(decisions).where(decisions.c.id == d.id).values(
                state=state, settled_by=by, settled_at=now if by else None))
    last = conn.execute(select(feedback.c.label).where(feedback.c.notice_id == notice_id, counts(now))
                        .order_by(feedback.c.id.desc()).limit(1)).scalar()
    if last in TERMINAL_LABELS:
        conn.execute(update(decisions).where(decisions.c.notice_id == notice_id,
                                             or_(decisions.c.outcome.is_(None), decisions.c.outcome != last))
                     .values(outcome=last, outcome_at=now))
    else:
        conn.execute(update(decisions).where(decisions.c.notice_id == notice_id,
                                             decisions.c.outcome.in_(TERMINAL_LABELS))
                     .values(outcome=None, outcome_at=None))


def settle_holds(now: Optional[datetime] = None, conn=None) -> int:
    """Recompute every bid with an open bot status (held ones turn accepted by
    the hold once it ends). Safe to call any time. Returns how many held rows
    were accepted."""
    now = now or datetime.now(timezone.utc)

    def run(c) -> int:
        before = c.execute(select(func.count()).select_from(decisions)
                           .where(decisions.c.kind == "bot_status", decisions.c.state == "held")).scalar()
        for (nid,) in c.execute(select(decisions.c.notice_id).distinct()
                                .where(decisions.c.kind == "bot_status",
                                       decisions.c.state.in_(OPEN_BOT_STATES))).all():
            reconcile(c, nid, now)
        after = c.execute(select(func.count()).select_from(decisions)
                          .where(decisions.c.kind == "bot_status", decisions.c.state == "held")).scalar()
        return max(0, (before or 0) - (after or 0))

    if conn is not None:
        return run(conn)
    with engine.begin() as c:
        return run(c)


# --------------------------------------------------------------- proposals ---

def proposed(conn, *, notice_id: str, author: str, status: str, reason: str, proposal_id: int) -> int:
    _settle(conn, and_(decisions.c.notice_id == notice_id, decisions.c.kind == "proposal",
                       decisions.c.actor == author, decisions.c.state == "pending",
                       decisions.c.proposal_id != proposal_id), "superseded", f"newer_proposal:{author}")
    return record(conn, kind="proposal", notice_id=notice_id, actor=author, pick=status,
                  options=PROPOSAL_OPTIONS, state="pending", proposal_id=proposal_id,
                  detail={"reason": (reason or "")[:500]})


def proposal_decided(conn, *, proposal_id: int, notice_id: str, who: str, accept: bool) -> None:
    _settle(conn, and_(decisions.c.proposal_id == proposal_id, decisions.c.kind == "proposal"),
            "accepted" if accept else "rejected", who)
    if accept:
        _settle(conn, and_(decisions.c.notice_id == notice_id, decisions.c.kind == "proposal",
                           decisions.c.state == "pending", decisions.c.proposal_id != proposal_id),
                "superseded", who)


# --------------------------------------------------------------------- jev ---

def jev_move(fit: Optional[float], profile: dict) -> Optional[str]:
    """The move Jev's fit would make under the profile's promote_at / drop_below,
    whether or not Jev is in active mode (in shadow mode it is only recorded)."""
    cfg = profile.get("jev") or {}
    if fit is None:
        return None
    up, down = cfg.get("promote_at"), cfg.get("drop_below")
    if up is not None and fit >= float(up):
        return "promote"
    if down is not None and fit < float(down):
        return "drop"
    return "keep"


def jev_call(conn, *, row: dict, profile: dict) -> int:
    """One Jev call (jev.run), from the jev_assessments row it wrote."""
    cfg = profile.get("jev") or {}
    mode = cfg.get("mode", "shadow")
    if row.get("error"):
        state, fallback = "error", "rules only"
    else:
        state, fallback = ("applied" if mode == "active" else "shadow"), None
    from .jev import abstains, menu
    m = menu(profile)
    detail = {"fit": row.get("fit"), "flooring_main": row.get("flooring_main"),
              "it_remote": row.get("it_remote"), "cots_it": row.get("cots_it"), "line": row.get("line"), "mode": mode,
              "lane": row.get("lane"), "lane_confidence": row.get("lane_confidence"),
              "lane_margin": row.get("lane_margin"),
              "would_abstain": abstains(row.get("lane_confidence"), row.get("lane_margin"), m),
              "promote_at": cfg.get("promote_at"), "drop_below": cfg.get("drop_below"),
              "doc_chars": row.get("doc_chars")}
    if row.get("error"):
        detail["error"] = str(row["error"])[:200]
    return record(conn, kind="jev", notice_id=row["notice_id"], profile_id=row.get("profile_id"),
                  actor=row.get("model") or "jev", pick=jev_move(row.get("fit"), profile),
                  options={"move": list(JEV_MOVES), "line": ["flooring", "cloud_it", "other"],
                           **({"lane": list(m["lanes"])} if m else {})},
                  state=state, fallback=fallback, detail=detail,
                  notice_version=row.get("notice_version"))


# ----------------------------------------------------------------- outcome ---

def set_outcome(conn, notice_id: str, outcome: str) -> int:
    """The bid ended (won, lost, or no award). Every decision on it gets the outcome."""
    if outcome not in OUTCOMES:
        raise ValueError(f"outcome must be one of {OUTCOMES}")
    res = conn.execute(update(decisions).where(decisions.c.notice_id == notice_id)
                       .values(outcome=outcome, outcome_at=utcnow()))
    return res.rowcount or 0


# ----------------------------------------------------------------- summary ---

def summary(profile_id: Optional[str] = None, now: Optional[datetime] = None) -> dict:
    """Counts for /tuning: per kind and actor, how many picks stuck, were undone or
    rejected, are still waiting, and how the bids they touched ended."""
    settle_holds(now)
    with engine.connect() as conn:
        q = select(decisions.c.kind, decisions.c.actor, decisions.c.state, decisions.c.outcome,
                   func.count().label("n")).group_by(decisions.c.kind, decisions.c.actor,
                                                     decisions.c.state, decisions.c.outcome)
        if profile_id:
            q = q.where((decisions.c.profile_id == profile_id) | decisions.c.profile_id.is_(None))
        rows = conn.execute(q).all()
    out: dict[str, dict[str, dict]] = {}
    for r in rows:
        d = out.setdefault(r.kind, {}).setdefault(r.actor or "unknown", {"total": 0, "states": {},
                                                                         "outcomes": {}})
        d["total"] += r.n
        d["states"][r.state] = d["states"].get(r.state, 0) + r.n
        if r.outcome:
            d["outcomes"][r.outcome] = d["outcomes"].get(r.outcome, 0) + r.n
    return out


def for_notice(notice_id: str) -> list[dict]:
    with engine.connect() as conn:
        rows = conn.execute(select(decisions).where(decisions.c.notice_id == notice_id)
                            .order_by(decisions.c.id)).all()
    out = []
    for r in rows:
        d = dict(r._mapping)
        for k in ("settled_at", "hold_until", "outcome_at", "created_at"):
            v = as_utc(d.get(k))
            d[k] = v.isoformat() if v else None
        out.append(d)
    return out
