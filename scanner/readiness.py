"""Bid readiness countdown and hygiene view.

One list of the bids still in play, ranked by hours to the response deadline in
Eastern time, with a four-item checklist (folder, compliance matrix, pricing
workbook, distributor quote) and automatic hygiene badges for bids whose status
went stale.

Nothing here changes a lead. A bid's status is still its latest feedback label
(scanner/bidrecord.py); "archive" only takes a bid out of the Readiness queue.
The lead keeps its row, its status and its place in the Opportunities list, and
Restore brings it straight back. Checklist flags and the archive state live in
opportunity_readiness; every archive, restore and checklist change is written to
opportunity_hygiene_audit, which is never edited or deleted.

Every function that depends on the clock takes `now=` so tests never rely on
today's date.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .db import (
    as_utc, distributor_quotes, engine, feedback, notice_deadlines, notice_watch, opportunities,
    opportunity_hygiene_audit, opportunity_readiness, scores, submitted_bids, utcnow,
)
from . import effective_deadline
from .erate import backfill
from .untrusted import label as label_untrusted

ET = ZoneInfo("America/New_York")

# A lead's status is its latest feedback label (lowercase, see the label list on
# POST /opportunities/{id}/feedback). Older pardo.db imports and bots sometimes
# speak in workflow words (scanner/pardo_import.py STATUS_MAP); they mean the same
# statuses. Matching is case-insensitive: BID_APPROVED, Bid and bid are all "bid".
ACTIVE_STATUSES = ("bid", "research", "interested")
CLOSED_STATUSES = ("no_bid", "not_interested", "not_useful", "cancelled", "lost")
WORKFLOW_ALIASES = {
    "bid_approved": "bid", "preparing": "bid", "ready_to_submit": "bid", "submitted": "bid",
    "review": "research", "in_review": "research", "review_with_julio": "research",
    "qualified": "research", "analyzing": "research", "verifying": "research",
    "nobid": "no_bid", "gated_out": "no_bid", "pass": "no_bid", "passed": "no_bid",
    "canceled": "cancelled",
}
STATUS_TEXT = {
    "bid": "Bid", "research": "Research", "interested": "Interested", "no_bid": "No-bid",
    "not_interested": "Not interested", "cancelled": "Cancelled", "lost": "Lost", "won": "Won",
    "not_useful": "Not useful",
}

# Distributor quotes that still count toward readiness (scanner/distributors.py
# QUOTE_STATUSES minus canceled, declined and expired).
LIVE_QUOTE_STATUSES = ("requested", "quoted", "committed", "ordered", "paid")

# Urgency buckets, by hours to the deadline.
BUCKETS = ("expired", "critical_<24h", "urgent_<72h", "upcoming_<7d", "later", "no_deadline")
FLAG_FIELDS = ("has_folder", "has_compliance_matrix", "has_pricing_workbook")
# Dec 22: two more steps for hardware resale bids (scores.track resell_supply):
# government bid pricing or deal registration asked for, and the GSA Advantage
# price checked. They count toward a hardware bid's checklist only.
HARDWARE_FLAGS = ("has_bid_pricing", "has_gsa_check")
HARDWARE_TRACKS = ("resell_supply",)
PATCH_FIELDS = FLAG_FIELDS + HARDWARE_FLAGS + ("has_distributor_quote", "notes")
CHECKLIST_TOTAL = 4
QUICK_QUOTE_HOURS = 72
QUICK_FLAGS = ("TAA", "SECTION_889", "BUY_AMERICAN", "BRAND_NAME_OR_EQUAL", "NEW_ONLY", "FINALIST_NOTE")
# An active bid this long past its deadline, not marked submitted, has a stale status.
STALE_AFTER_HOURS = 24
AUDIT_LIMIT = 50

UNTRUSTED_ITEM_FIELDS = ("title", "agency", "solicitation_number")
ARCHIVE_NOTE = ("Archive only clears a bid from the Readiness queue. It never deletes the lead, "
                "changes its status, or hides it from Opportunities. Restore brings it back.")


class ReadinessError(Exception):
    """A refused request. `status` is the HTTP status the API returns."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# ------------------------------------------------------------ clock math ---

def _now(now: Optional[datetime]) -> datetime:
    return as_utc(now) if now else utcnow()


def normalize_status(raw: Optional[str]) -> Optional[str]:
    """`BID_APPROVED`, `Bid` and `bid` all mean bid; `review` means research; `pass` means no-bid.
    Unknown words pass through lowercased."""
    if not raw:
        return None
    s = str(raw).strip().lower().replace("-", "_").replace(" ", "_")
    return WORKFLOW_ALIASES.get(s, s)


def _match_words(statuses: Iterable[str]) -> list[str]:
    """Every stored spelling (lowercased) that normalizes to one of `statuses`."""
    want = set(statuses)
    return sorted(want | {k for k, v in WORKFLOW_ALIASES.items() if v in want})


def _exact_hours(deadline: Optional[datetime], now: datetime) -> Optional[float]:
    if deadline is None:
        return None
    return (as_utc(deadline) - now).total_seconds() / 3600


def hours_to_deadline(deadline: Optional[datetime], now: Optional[datetime] = None) -> Optional[float]:
    """Hours from now to the deadline, 1 decimal, negative once it has passed."""
    h = _exact_hours(deadline, _now(now))
    if h is None:
        return None
    r = round(h, 1)
    return 0.0 if r == 0 else r          # never "-0.0"


def urgency_bucket(hours: Optional[float]) -> str:
    if hours is None:
        return "no_deadline"
    if hours < 0:
        return "expired"
    if hours < 24:
        return "critical_<24h"
    if hours < 72:
        return "urgent_<72h"
    if hours < 168:
        return "upcoming_<7d"
    return "later"


def format_et(dt: Optional[datetime]) -> Optional[str]:
    """`Dec 18, 2026 2:00 PM EST` (EDT in summer). Portable: no %-d."""
    if dt is None:
        return None
    d = as_utc(dt).astimezone(ET)
    hour = d.hour % 12 or 12
    return f"{d:%b} {d.day}, {d.year} {hour}:{d:%M} {'AM' if d.hour < 12 else 'PM'} {d.tzname()}"


def countdown_label(deadline: Optional[datetime], now: Optional[datetime] = None) -> str:
    """`14.5h left (ET)`, `Expired 6.2h ago (ET)`, `No deadline set`."""
    h = _exact_hours(deadline, _now(now))
    if h is None:
        return "No deadline set"
    if h < 0:
        return f"Expired {max(abs(h), 0.05):.1f}h ago (ET)"
    return f"{h:.1f}h left (ET)"


def _span(hours: float) -> str:
    """Plain words for a stretch of time in badge details: `30 hours`, `3 days`."""
    h = abs(hours)
    if h < 48:
        return f"{h:.0f} hour{'s' if round(h) != 1 else ''}"
    return f"{h // 24:.0f} days"


def sort_key(item: dict) -> tuple:
    """Soonest (or most overdue) first; no deadline last; ties by notice id."""
    h = item.get("_exact_hours")
    return (h is None, h if h is not None else 0.0, item["notice_id"])


# --------------------------------------------------------------- reading ---

def _profile(profile_id: Optional[str]) -> str:
    if profile_id:
        return profile_id
    from .config import load_profiles
    return next(iter(load_profiles()))


def _latest_labels(conn, pid: str, now: datetime, notice_ids: Optional[Iterable[str]] = None) -> dict[str, Any]:
    """notice_id -> latest feedback row that counts now (not undone, not a bot no-bid in its hold)."""
    from .botmoves import counts
    q = select(feedback.c.notice_id, func.max(feedback.c.id).label("fid")).where(
        feedback.c.profile_id == pid, counts(now))
    if notice_ids is not None:
        q = q.where(feedback.c.notice_id.in_(list(notice_ids)))
    latest = q.group_by(feedback.c.notice_id).subquery("rd_latest")
    rows = conn.execute(select(feedback.c.notice_id, feedback.c.label, feedback.c.author, feedback.c.created_at)
                        .join(latest, feedback.c.id == latest.c.fid)).all()
    return {r.notice_id: r for r in rows}


def _live_quotes(conn, notice_ids: list[str]) -> dict[str, list[str]]:
    """notice_id -> statuses of its live distributor quotes (one entry per quote)."""
    if not notice_ids:
        return {}
    out: dict[str, list[str]] = {}
    rows = conn.execute(select(distributor_quotes.c.notice_id, func.lower(distributor_quotes.c.status))
                        .where(distributor_quotes.c.notice_id.in_(notice_ids),
                               func.lower(distributor_quotes.c.status).in_(LIVE_QUOTE_STATUSES))
                        .order_by(distributor_quotes.c.id)).all()
    for nid, status in rows:
        out.setdefault(nid, []).append(status)
    return out


def _rows_by_id(conn, table, notice_ids: list[str]) -> dict[str, Any]:
    if not notice_ids:
        return {}
    return {r.notice_id: r for r in conn.execute(select(table).where(table.c.notice_id.in_(notice_ids)))}


def _effective_due(conn, opps: dict[str, Any]) -> dict[str, tuple[Optional[datetime], str]]:
    """notice_id -> (effective DUE deadline, source), with the same precedence as scanner/deadlines.py.

    1. Julio's hand-entered due date (`notice_watch.manual_deadline`). deadlines.sync_notice and
       set_manual treat it as the manual DUE, and the watcher uses it ahead of SAM's date.
    2. An active manual DUE row in `notice_deadlines` (slot ""), for a notice with no watch row.
       With a watch row present, manual_deadline is authoritative: an empty one means the
       manual DUE was cleared and sync_notice is about to supersede that row.
    3. The posted response deadline (`opportunities.response_deadline`), with a wrong
       year from SAM corrected (scanner/effective_deadline.py).
    """
    ids = list(opps)
    if not ids:
        return {}
    watch = {r.notice_id: r.manual_deadline for r in conn.execute(
        select(notice_watch.c.notice_id, notice_watch.c.manual_deadline)
        .where(notice_watch.c.notice_id.in_(ids)))}
    rows = {r.notice_id: r.at for r in conn.execute(
        select(notice_deadlines.c.notice_id, notice_deadlines.c.at).where(
            notice_deadlines.c.notice_id.in_(ids), notice_deadlines.c.kind == "DUE",
            func.coalesce(notice_deadlines.c.slot, "") == "", notice_deadlines.c.active.is_(True),
            notice_deadlines.c.source == "manual"))}
    out: dict[str, tuple[Optional[datetime], str]] = {}
    for nid, opp in opps.items():
        posted = as_utc(effective_deadline.of(opp)[0])
        posted_src = "gpr" if (getattr(opp, "source", None) or "") == "gpr" else "sam"
        if watch.get(nid) is not None:
            out[nid] = (as_utc(watch[nid]), "manual")
        elif nid not in watch and rows.get(nid) is not None:
            out[nid] = (as_utc(rows[nid]), "manual")
        else:
            out[nid] = (posted, posted_src if posted is not None else "none")
    return out


def _iso(v: Optional[datetime]) -> Optional[str]:
    return as_utc(v).isoformat() if v else None


def _checklist(state, quote_statuses: list[str], hardware: bool = False) -> dict:
    get = (lambda k: getattr(state, k)) if state is not None else (lambda k: None)
    override = get("distributor_quote_override")
    auto = bool(quote_statuses)
    effective = override if override is not None else auto
    n = len(quote_statuses)
    if override is not None:
        source = "manual"
        note = (f"Set by hand to {'done' if override else 'not done'}"
                + (f" ({n} open quote{'s' if n != 1 else ''} on the Distributors page)" if n else ""))
    elif auto:
        source, note = "auto", f"Found {n} open distributor quote{'s' if n != 1 else ''} on the Distributors page"
    else:
        source, note = "none", "No open distributor quote on the Distributors page"
    flags = {k: bool(get(k)) for k in FLAG_FIELDS}
    flags["has_distributor_quote"] = bool(effective)
    hw = {k: bool(get(k)) for k in HARDWARE_FLAGS}
    if hardware:
        flags.update(hw)
    done = sum(flags.values())
    total = CHECKLIST_TOTAL + (len(HARDWARE_FLAGS) if hardware else 0)
    return {
        **flags,
        **hw,
        "hardware_steps": hardware,
        "distributor_quote_auto_detected": auto,
        "distributor_quote_override": override,
        "distributor_quote_source": source,
        "distributor_quote_note": note,
        "distributor_quote_count": n,
        "distributor_quote_statuses": sorted(set(quote_statuses)),
        "notes": get("notes"),
        "readiness_completed": done,
        "readiness_total": total,
        "readiness_score": f"{done}/{total}",
        "is_fully_ready": done == total,
    }


def _badge(code: str, label: str, severity: str, detail: str) -> dict:
    return {"code": code, "label": label, "severity": severity, "detail": detail}


def _badges(status: Optional[str], hours: Optional[float], submitted: bool, sam_cancelled: bool,
            live_quotes: int, ever_active: bool) -> list[dict]:
    out = []
    word = STATUS_TEXT.get(status or "", status or "no status")
    if status in ACTIVE_STATUSES:
        if hours is not None and hours < 0:
            if submitted:
                out.append(_badge("past_deadline_active", "Expired / Past-Deadline", "info",
                                  "The deadline has passed and the bid is marked submitted. Waiting on the award."))
            else:
                out.append(_badge("past_deadline_active", "Expired / Past-Deadline", "critical",
                                  f"The deadline passed while the status is still {word}."))
                if hours <= -STALE_AFTER_HOURS:
                    out.append(_badge("stale_status", f"Stale status: still {word}", "warning",
                                      f"Still {word} {_span(hours)} after the deadline and not marked "
                                      "submitted. Mark it submitted, set a final status, or archive it from "
                                      "Readiness."))
        if sam_cancelled:
            out.append(_badge("stale_status", f"Cancelled on SAM.gov, still {word}", "warning",
                              f"SAM.gov cancelled this notice but its status is still {word}."))
    elif status in CLOSED_STATUSES:
        if live_quotes:
            out.append(_badge("stale_status", f"{word}, quote still open", "warning",
                              f"The status is {word} but {live_quotes} distributor quote"
                              f"{'s are' if live_quotes != 1 else ' is'} still open. Cancel the quote or "
                              "change the status."))
        if submitted:
            out.append(_badge("stale_status", f"{word}, marked submitted", "warning",
                              f"The status is {word} but the bid is marked submitted."))
        if ever_active and (hours is None or hours < 0):
            out.append(_badge("stale_status", f"Stale status: {word}", "warning",
                              f"Was in the bid queue earlier, now {word}, and the deadline has passed. "
                              "Archive it from Readiness once you have checked it."))
    return out


def _item(opp, fb, state, quote_statuses: list[str], submitted: bool, ever_active: bool, now: datetime,
          due: Optional[tuple[Optional[datetime], str]] = None, hardware: bool = False,
          quick: Optional[dict] = None) -> dict:
    raw = fb.label if fb is not None else None
    status = normalize_status(raw)
    posted, corrected = effective_deadline.of(opp)
    posted = as_utc(posted)
    deadline, deadline_source = due if due is not None else (posted, "sam" if posted is not None else "none")
    exact = _exact_hours(deadline, now)
    archived = bool(state is not None and state.hygiene_archived)
    badges = _badges(status, exact, submitted, opp.sam_cancelled_at is not None, len(quote_statuses), ever_active)
    return {
        "notice_id": opp.notice_id,
        "sam_notice_id": opp.sam_notice_id,
        "title": opp.title,
        "agency": " / ".join(x for x in (opp.department, opp.subtier) if x) or None,
        "solicitation_number": opp.solicitation_number,
        "link": f"#/opp/{opp.notice_id}",
        "status": raw,
        "status_normalized": status,
        "status_label": STATUS_TEXT.get(status or "", raw or "No status"),
        "is_active_status": status in ACTIVE_STATUSES,
        "status_by": fb.author if fb is not None else None,
        "status_at": _iso(fb.created_at) if fb is not None else None,
        # The effective DUE date (your hand-entered due date wins over the posted one).
        "response_deadline": _iso(deadline),
        "deadline_source": deadline_source,
        "is_manual_deadline": deadline_source == "manual",
        "posted_response_deadline": _iso(posted),
        **effective_deadline.api_fields(opp.response_deadline, corrected and deadline_source != "manual"),
        "deadline_et": format_et(deadline),
        "hours_to_deadline": hours_to_deadline(deadline, now),
        "countdown_label": countdown_label(deadline, now),
        "urgency_bucket": urgency_bucket(exact),
        "is_expired": exact is not None and exact < 0,
        "submitted": submitted,
        "sam_cancelled": opp.sam_cancelled_at is not None,
        **_checklist(state, quote_statuses, hardware),
        # Same-day quote lane: a hardware bid due within 72 hours, with what it
        # takes to price it today (sourcing verdict, staged quote requests,
        # compliance flags). None for any other bid.
        "quick_quote": quick if hardware and exact is not None and 0 <= exact <= QUICK_QUOTE_HOURS else None,
        "hygiene_badges": badges,
        "is_hygiene_archived": archived,
        "archived_at": _iso(state.archived_at) if archived else None,
        "archived_at_et": format_et(state.archived_at) if archived else None,
        "archived_by": state.archived_by if archived else None,
        "archive_reason": state.archive_reason if archived else None,
        "archived_previous_status": state.archived_prev_status if archived else None,
        "_exact_hours": exact,
    }


def _public(item: dict) -> dict:
    item.pop("_exact_hours", None)
    return item


def _build(conn, notice_ids: list[str], labels: dict, pid: str, now: datetime) -> list[dict]:
    if not notice_ids:
        return []
    opps = _rows_by_id(conn, opportunities, notice_ids)
    states = _rows_by_id(conn, opportunity_readiness, notice_ids)
    quotes = _live_quotes(conn, notice_ids)
    subm = set(conn.execute(select(submitted_bids.c.notice_id)
                            .where(submitted_bids.c.notice_id.in_(notice_ids))).scalars())
    ever = set(conn.execute(select(feedback.c.notice_id).distinct().where(
        feedback.c.profile_id == pid, feedback.c.notice_id.in_(notice_ids), feedback.c.undone_at.is_(None),
        func.lower(feedback.c.label).in_(_match_words(ACTIVE_STATUSES)))).scalars())
    dues = _effective_due(conn, opps)
    tracks = {r.notice_id: (r.track, r.flags) for r in conn.execute(
        select(scores.c.notice_id, scores.c.track, scores.c.flags)
        .where(scores.c.profile_id == pid, scores.c.notice_id.in_(notice_ids)))}
    hw_ids = [n for n in notice_ids if (tracks.get(n) or (None,))[0] in HARDWARE_TRACKS]
    quick = _quick(conn, hw_ids, tracks)
    from . import portal_guard
    guard = portal_guard.blocks(conn, [n for n in notice_ids if n in labels and n not in subm
                                       and normalize_status(labels[n].label) in portal_guard.PURSUED], now)
    from .db import contract_blockers as cb
    blockers: dict[str, list[str]] = {}
    for r in conn.execute(select(cb.c.notice_id, cb.c.text).where(cb.c.notice_id.in_(notice_ids),
                                                                 cb.c.cleared_at.is_(None)).order_by(cb.c.id)):
        blockers.setdefault(r.notice_id, []).append(r.text)
    out = []
    for n in notice_ids:
        if n not in opps:
            continue
        i = _item(opps[n], labels.get(n), states.get(n), quotes.get(n, []), n in subm, n in ever, now,
                  due=dues.get(n), hardware=n in quick, quick=quick.get(n))
        i["open_blockers"] = blockers.get(n, [])     # Dec 26: blocked bids show red and sort first
        i["portal_guard"] = guard.get(n)             # bids not sent yet: is the portal login confirmed?
        out.append(i)
    return out


def _quick(conn, ids: list[str], tracks: dict) -> dict[str, dict]:
    """What a same-day hardware quote needs, per notice: the sourcing verdict,
    staged supplier quote requests in Approvals, and the compliance flags."""
    if not ids:
        return {}
    from . import sourcing
    from .db import action_items
    try:
        verdicts = sourcing.for_notices(ids)
    except Exception:            # a broken line card never breaks Readiness
        verdicts = {}
    staged: dict[str, list[str]] = {}
    for r in conn.execute(select(action_items.c.notice_id, action_items.c.status)
                          .where(action_items.c.notice_id.in_(ids), action_items.c.action_type == "supplier_rfq",
                                 action_items.c.archived_at.is_(None))):
        staged.setdefault(r.notice_id, []).append(r.status)
    out = {}
    for n in ids:
        flags = [f for f in (tracks.get(n) or (None, None))[1] or [] if f in QUICK_FLAGS]
        v = verdicts.get(n)
        out[n] = {"sourcing": {"status": v["status"], "label": v["label"], "note": v["note"]} if v else None,
                  "quote_requests": len(staged.get(n, [])),
                  "quote_requests_waiting": sum(1 for st in staged.get(n, []) if st == "pending"),
                  "compliance_flags": flags}
    return out


def get_item(notice_id: str, profile_id: Optional[str] = None, now: Optional[datetime] = None, conn=None) -> dict:
    now, pid = _now(now), _profile(profile_id)
    if conn is None:
        with engine.connect() as c:
            return get_item(notice_id, pid, now, conn=c)
    labels = _latest_labels(conn, pid, now, [notice_id])
    items = _build(conn, [notice_id], labels, pid, now)
    if not items:
        raise ReadinessError(404, "notice not found")
    return label_untrusted(_public(items[0]), UNTRUSTED_ITEM_FIELDS)


def board(profile_id: Optional[str] = None, now: Optional[datetime] = None, urgency: Optional[str] = None,
          include_archived: bool = True, include_stale: bool = True, audit_limit: int = AUDIT_LIMIT) -> dict:
    """The Readiness page: active bids by countdown, archived bids, stale candidates, recent history.
    `urgency` narrows `items` only; the summary always counts everything."""
    now, pid = _now(now), _profile(profile_id)
    if urgency and urgency not in BUCKETS:
        raise ReadinessError(422, f"urgency must be one of: {', '.join(BUCKETS)}")
    with engine.connect() as conn:
        labels = _latest_labels(conn, pid, now)
        archived_ids = set(conn.execute(select(opportunity_readiness.c.notice_id)
                                        .where(opportunity_readiness.c.hygiene_archived.is_(True))).scalars())
        hidden = backfill.hidden_ids(conn)          # E-Rate catch-up leads not shown yet
        labels = {n: r for n, r in labels.items() if n not in hidden}
        archived_ids -= hidden
        active_words = set(_match_words(ACTIVE_STATUSES))
        closed_words = set(_match_words(CLOSED_STATUSES))
        active_ids, closed_ids = [], []
        for nid, r in labels.items():
            word = (r.label or "").strip().lower().replace("-", "_").replace(" ", "_")
            if nid in archived_ids:
                continue
            if word in active_words:
                active_ids.append(nid)
            elif word in closed_words:
                closed_ids.append(nid)
        # Closed leads worth a second look: ones that were bids, or carry checklist work,
        # an open quote, or a submitted mark. Everything else closed stays out of the way.
        if closed_ids:
            interesting = set(conn.execute(select(feedback.c.notice_id).distinct().where(
                feedback.c.profile_id == pid, feedback.c.notice_id.in_(closed_ids),
                feedback.c.undone_at.is_(None),
                func.lower(feedback.c.label).in_(sorted(active_words)))).scalars())
            interesting |= set(conn.execute(select(opportunity_readiness.c.notice_id)
                                            .where(opportunity_readiness.c.notice_id.in_(closed_ids))).scalars())
            interesting |= set(_live_quotes(conn, closed_ids))
            interesting |= set(conn.execute(select(submitted_bids.c.notice_id)
                                            .where(submitted_bids.c.notice_id.in_(closed_ids))).scalars())
            closed_ids = [n for n in closed_ids if n in interesting]
        active = sorted(_build(conn, active_ids, labels, pid, now),
                        key=lambda i: (not i["open_blockers"], *sort_key(i)))
        stale = sorted((i for i in _build(conn, closed_ids, labels, pid, now) if i["hygiene_badges"]), key=sort_key)
        archived = _build(conn, sorted(archived_ids), labels, pid, now)
        archived.sort(key=lambda i: (i["archived_at"] or "", i["notice_id"]), reverse=True)
        audit = history(conn=conn, limit=audit_limit)
    buckets = [i["urgency_bucket"] for i in active]
    summary = {
        "active_count": len(active),
        "past_deadline_count": buckets.count("expired"),
        "due_under_24h_count": buckets.count("critical_<24h"),
        # Due in the next 72 hours, including the next 24.
        "due_under_72h_count": buckets.count("critical_<24h") + buckets.count("urgent_<72h"),
        "fully_ready_count": sum(1 for i in active if i["is_fully_ready"]),
        "hygiene_archived_count": len(archived),
        "stale_candidate_count": len(stale),
        "stale_status_active_count": sum(1 for i in active
                                         if any(b["code"] == "stale_status" for b in i["hygiene_badges"])),
    }
    if urgency:
        active = [i for i in active if i["urgency_bucket"] == urgency]
    out = {
        "profile": pid,
        "generated_at": now.isoformat(),
        "generated_at_et": format_et(now),
        "timezone": "America/New_York",
        "summary": summary,
        "items": [_public(i) for i in active],
        "archived_items": [_public(i) for i in archived] if include_archived else [],
        "stale_items": [_public(i) for i in stale] if include_stale else [],
        "recent_audit": audit,
        "note": ARCHIVE_NOTE,
    }
    return label_untrusted(out, [f"{part}[].{f}" for part in ("items", "archived_items", "stale_items")
                                 for f in UNTRUSTED_ITEM_FIELDS] + ["recent_audit[].title"])


def history(notice_id: Optional[str] = None, limit: int = AUDIT_LIMIT, conn=None) -> list[dict]:
    """Readiness audit entries, newest first."""
    if conn is None:
        with engine.connect() as c:
            return history(notice_id, limit, conn=c)
    a = opportunity_hygiene_audit
    q = select(a, opportunities.c.title).join(opportunities, opportunities.c.notice_id == a.c.notice_id,
                                              isouter=True)
    if notice_id:
        q = q.where(a.c.notice_id == notice_id)
    rows = conn.execute(q.order_by(a.c.id.desc()).limit(max(1, min(int(limit), 500)))).all()
    return [{
        "id": r.id, "notice_id": r.notice_id, "title": r.title, "action": r.action, "actor": r.actor,
        "actor_kind": r.actor_kind, "previous_status": r.previous_status, "reason": r.reason,
        "detail": r.detail, "created_at": _iso(r.created_at), "created_at_et": format_et(r.created_at),
    } for r in rows]


# --------------------------------------------------------------- writing ---

def _require(conn, notice_id: str) -> None:
    if conn.execute(select(opportunities.c.notice_id).where(opportunities.c.notice_id == notice_id)).first() is None:
        raise ReadinessError(404, "notice not found")


def _insert_state_if_missing(conn, notice_id: str, now: datetime, actor: str) -> None:
    """Create the notice's readiness row unless it exists. Two first-time requests racing each
    other (a checklist PATCH and an archive, say) both succeed: the loser's insert is a no-op
    (ON CONFLICT DO NOTHING on Postgres and SQLite), never a primary-key error."""
    values = dict(notice_id=notice_id, hygiene_archived=False, updated_by=actor, created_at=now, updated_at=now)
    dialect = conn.dialect.name
    if dialect == "postgresql":
        stmt = pg_insert(opportunity_readiness).values(**values).on_conflict_do_nothing(
            index_elements=["notice_id"])
    elif dialect == "sqlite":
        stmt = sqlite_insert(opportunity_readiness).values(**values).on_conflict_do_nothing(
            index_elements=["notice_id"])
    else:                                    # other engines: a savepoint absorbs the duplicate
        from sqlalchemy.exc import IntegrityError
        try:
            with conn.begin_nested():
                conn.execute(insert(opportunity_readiness).values(**values))
        except IntegrityError:
            pass
        return
    conn.execute(stmt)


def _state_row(conn, notice_id: str, now: datetime, actor: str):
    row = conn.execute(select(opportunity_readiness).where(opportunity_readiness.c.notice_id == notice_id)).first()
    if row is None:
        _insert_state_if_missing(conn, notice_id, now, actor)
        row = conn.execute(select(opportunity_readiness)
                           .where(opportunity_readiness.c.notice_id == notice_id)).one()
    return row


def _current_status(conn, notice_id: str, pid: str, now: datetime) -> Optional[str]:
    """The stored status word, exactly as the lead carries it (e.g. `bid`, `BID_APPROVED`)."""
    fb = _latest_labels(conn, pid, now, [notice_id]).get(notice_id)
    return fb.label if fb is not None else None


def _audit(conn, notice_id: str, action: str, actor: str, actor_kind: Optional[str], previous_status: Optional[str],
           reason: Optional[str], now: datetime, detail: Optional[dict] = None) -> None:
    conn.execute(insert(opportunity_hygiene_audit).values(
        notice_id=notice_id, action=action, actor=actor, actor_kind=actor_kind, previous_status=previous_status,
        reason=reason, detail=detail, created_at=now))


def _clean_reason(reason: Optional[str]) -> Optional[str]:
    reason = (reason or "").strip()
    return reason[:1000] or None


def update_checklist(notice_id: str, changes: dict, actor: str, actor_kind: Optional[str] = None,
                     profile_id: Optional[str] = None, now: Optional[datetime] = None) -> dict:
    """Set any of the checklist flags or notes. has_distributor_quote=None goes back to auto-detection."""
    now, pid = _now(now), _profile(profile_id)
    changes = dict(changes)
    unknown = set(changes) - set(PATCH_FIELDS)
    if unknown:
        raise ReadinessError(422, f"unknown field(s): {', '.join(sorted(unknown))}. "
                                  f"Send any of: {', '.join(PATCH_FIELDS)}")
    for k in FLAG_FIELDS + HARDWARE_FLAGS:
        if k in changes and not isinstance(changes[k], bool):
            raise ReadinessError(422, f"{k} must be true or false")
    if "has_distributor_quote" in changes:
        v = changes.pop("has_distributor_quote")
        if v not in (True, False, None):
            raise ReadinessError(422, "has_distributor_quote must be true, false, or null (follow the quotes)")
        changes["distributor_quote_override"] = v
    if "notes" in changes and changes["notes"] is not None:
        changes["notes"] = str(changes["notes"]).strip()[:4000] or None
    with engine.begin() as conn:
        _require(conn, notice_id)
        row = _state_row(conn, notice_id, now, actor)
        diff = {k: [getattr(row, k), v] for k, v in changes.items() if getattr(row, k) != v}
        if diff:
            conn.execute(update(opportunity_readiness).where(opportunity_readiness.c.notice_id == notice_id)
                         .values(**{k: v[1] for k, v in diff.items()}, updated_by=actor, updated_at=now))
            _audit(conn, notice_id, "checklist", actor, actor_kind, _current_status(conn, notice_id, pid, now),
                   None, now, detail=diff)
        out = get_item(notice_id, pid, now, conn=conn)
    out["changed"] = bool(diff)
    return out


def archive(notice_id: str, actor: str, actor_kind: Optional[str] = None, reason: Optional[str] = None,
            profile_id: Optional[str] = None, now: Optional[datetime] = None) -> dict:
    """Take a bid out of the Readiness queue. The lead and its status are not touched.
    Archiving an archived bid changes nothing and writes no second audit row."""
    now, pid = _now(now), _profile(profile_id)
    reason = _clean_reason(reason)
    with engine.begin() as conn:
        _require(conn, notice_id)
        row = _state_row(conn, notice_id, now, actor)
        changed = not row.hygiene_archived
        if changed:
            prev = _current_status(conn, notice_id, pid, now)
            conn.execute(update(opportunity_readiness).where(opportunity_readiness.c.notice_id == notice_id).values(
                hygiene_archived=True, archived_at=now, archived_by=actor, archive_reason=reason,
                archived_prev_status=prev, updated_by=actor, updated_at=now))
            _audit(conn, notice_id, "archive", actor, actor_kind, prev, reason, now)
        out = get_item(notice_id, pid, now, conn=conn)
    out["changed"] = changed
    out["message"] = ("Archived from Readiness. The lead is unchanged and still in Opportunities."
                      if changed else "Already archived from Readiness. Nothing changed.")
    return out


def restore(notice_id: str, actor: str, actor_kind: Optional[str] = None, reason: Optional[str] = None,
            profile_id: Optional[str] = None, now: Optional[datetime] = None) -> dict:
    """Bring an archived bid back to the Readiness queue. Restoring one that isn't archived changes nothing."""
    now, pid = _now(now), _profile(profile_id)
    reason = _clean_reason(reason)
    with engine.begin() as conn:
        _require(conn, notice_id)
        row = conn.execute(select(opportunity_readiness)
                           .where(opportunity_readiness.c.notice_id == notice_id)).first()
        changed = bool(row is not None and row.hygiene_archived)
        if changed:
            conn.execute(update(opportunity_readiness).where(opportunity_readiness.c.notice_id == notice_id).values(
                hygiene_archived=False, restored_at=now, restored_by=actor, updated_by=actor, updated_at=now))
            _audit(conn, notice_id, "restore", actor, actor_kind, _current_status(conn, notice_id, pid, now),
                   reason, now)
        out = get_item(notice_id, pid, now, conn=conn)
    out["changed"] = changed
    out["message"] = ("Restored to the Readiness queue." if changed
                      else "Not archived from Readiness. Nothing changed.")
    return out
