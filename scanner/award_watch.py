"""Bid tracking part 2: Award watch.

Daily, for each bid Julio marked submitted: did the agency award it, and to whom?

1. SAM.gov first. The award notice reaches us in the bulk CSV the scanner
   already downloads; the ingest folds it into the stored notice (same
   solicitation number) with the awardee, award number, date and amount. So this
   step makes no SAM call and uses none of the 10 keyed calls a day.
2. Then USAspending.gov (no key, polite, capped per run): the award whose
   solicitation identifier is this notice's (or whose PIID is the one SAM gave).
   It adds what SAM doesn't say: the winner's UEI if missing, the amount, and how
   many offers the agency received. USAspending often lags SAM by weeks.

It then suggests Won (the winner is Pardo Digital: same UEI, else same name) or
Lost, for Julio to confirm. Nothing changes the bid's status until he does: the
watch stops once his own Won or Lost label is on the bid. No AI is used and
nothing here spends API credit.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

from sqlalchemy import insert, or_, select, update

from .awards import BudgetExhausted
from .db import award_watch, engine, opportunities, submitted_bids, utcnow

RECHECK_HOURS = 20          # once a day, with slack for the 3-hour scan cycle
WATCH_DAYS = 365            # stop looking a year after the bid went in
MAX_CANDIDATES = 25         # USAspending rows per search (details already read come from the cache)
MAX_NEW_DETAILS = 8         # award details fetched (not cached) per notice per day
FINAL = ("confirmed", "dismissed")


def _norm(s: Optional[str]) -> str:
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


_SUFFIX = re.compile(r"\b(LLC|L\.L\.C\.|INC|INCORPORATED|CORP|CORPORATION|CO|COMPANY|LTD|LLP|PLLC)\b\.?", re.I)


def _name_key(s: Optional[str]) -> str:
    """Company name without punctuation, legal suffix or the address after the first comma."""
    first = (s or "").split(",")[0]
    return _norm(_SUFFIX.sub("", first))


def suggest(winner: Optional[str], winner_uei: Optional[str], profile: dict) -> tuple[Optional[str], str]:
    """(won | lost | None, why). UEI decides when both sides have one; else the name."""
    ours_uei, ours_name = _norm(profile.get("uei")), _name_key(profile.get("name"))
    if winner_uei and ours_uei:
        if _norm(winner_uei) == ours_uei:
            return "won", "The award names your UEI."
        return "lost", "The award names another company's UEI."
    if winner and ours_name:
        if _name_key(winner) == ours_name:
            return "won", "The award names your company."
        return "lost", "The award names another company."
    return None, "The award doesn't say who won yet."


def _num(v) -> Optional[float]:
    if v in (None, ""):
        return None
    try:
        return float(re.sub(r"[^0-9.\-]", "", str(v)) or "x")
    except ValueError:
        return None


def _day(v) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, datetime):
        from .deadlines import ET
        v = v if v.tzinfo else v.replace(tzinfo=timezone.utc)
        utc = v.astimezone(timezone.utc)
        if (utc.hour, utc.minute, utc.second) == (0, 0, 0):    # a date-only value: keep its calendar day
            return utc.date().isoformat()
        return v.astimezone(ET).date().isoformat()
    return str(v)[:10] or None


def _is(award: dict, skip: Optional[str]) -> bool:
    """Is this the award Julio already said isn't his bid's?"""
    if not skip:
        return False
    return _norm(skip) in (_norm(award.get("award_number")) or None, _norm(award.get("winner")) or None)


def from_sam(opp: dict) -> Optional[dict]:
    """The award SAM posted for this notice, if the ingest has folded one in."""
    if not (opp.get("award_date") or opp.get("awardee") or opp.get("award_number")):
        return None
    return {"winner": opp.get("awardee"), "winner_uei": opp.get("awardee_uei"),
            "award_number": opp.get("award_number"), "award_date": _day(opp.get("award_date")),
            "amount": _num(opp.get("award_amount"))}


def from_usaspending(usa, opp: dict, sb: dict, sam: Optional[dict], cfg: dict, now: datetime,
                     skip: Optional[str] = None) -> Optional[dict]:
    """The USAspending award for this solicitation, or None. Raises on network
    trouble (the caller records it and tries again tomorrow)."""
    from . import award_intel
    sol = _norm(opp.get("solicitation_number"))
    piid = _norm((sam or {}).get("award_number"))
    if not sol and not piid:
        return None
    start = (date.fromisoformat(sb["submitted_on"]) - timedelta(days=30)).isoformat()
    filters: dict = {"time_period": [{"start_date": start, "end_date": now.date().isoformat()}]}
    if piid:
        filters["award_ids"] = [(sam or {}).get("award_number")]
    else:
        agency = usa.agency_filter(opp.get("department"), opp.get("subtier"))
        if agency:
            filters["agencies"] = [agency]
        if opp.get("naics"):
            filters["naics_codes"] = [str(opp["naics"])]
    rows = usa.awards(filters, limit=MAX_CANDIDATES)
    fetched = 0
    for row in rows:
        gid = row.get("generated_id")
        if not gid:
            continue
        if not _cached(gid, cfg, now):
            if fetched >= MAX_NEW_DETAILS:
                continue                  # tomorrow's pass reads the rest (these stay cached)
            fetched += 1
        d = award_intel.detail(usa, gid, cfg, now, origin="award_watch")
        hit = (sol and _norm(d.get("solicitation_identifier")) == sol) or (piid and _norm(d.get("award_id")) == piid)
        if not hit or _is({"award_number": d.get("award_id"), "winner": d.get("recipient_name")}, skip):
            continue
        return {"winner": d.get("recipient_name"), "winner_uei": d.get("recipient_uei"),
                "award_number": d.get("award_id"), "award_date": d.get("start_date"),
                "amount": d.get("potential_total_value") or d.get("obligated"),
                "offers": d.get("number_of_offers"), "award_url": d.get("url")}
    return None


def _cached(gid: str, cfg: dict, now: datetime) -> bool:
    from . import award_intel
    from .db import award_details
    with engine.connect() as c:
        r = c.execute(select(award_details.c.detail, award_details.c.error, award_details.c.fetched_at)
                      .where(award_details.c.generated_id == gid)).first()
    return bool(r and r.detail and not r.error and award_intel._fresh(r.fetched_at, cfg, now))


def _same_award(a: dict, b: dict) -> bool:
    for k in ("award_number", "winner_uei", "winner"):
        if a.get(k) and b.get(k):
            return _norm(a[k]) == _norm(b[k])
    return False


def _merge(sam: Optional[dict], usa: Optional[dict]) -> Optional[dict]:
    if not sam and not usa:
        return None
    out = {**(usa or {})}
    for k, v in (sam or {}).items():     # SAM's notice is the agency's own word: it leads
        if v is not None:
            out[k] = v
    for k in ("winner_uei", "offers", "award_url", "amount"):
        if out.get(k) is None and usa and usa.get(k) is not None:
            out[k] = usa[k]
    out["source"] = "+".join(s for s, x in (("sam", sam), ("usaspending", usa)) if x)
    return out


def _row(conn, notice_id: str) -> Optional[dict]:
    r = conn.execute(select(award_watch).where(award_watch.c.notice_id == notice_id)).first()
    return dict(r._mapping) if r else None


def _save(conn, notice_id: str, values: dict) -> None:
    values = {**values, "updated_at": utcnow()}
    if _row(conn, notice_id):
        conn.execute(update(award_watch).where(award_watch.c.notice_id == notice_id).values(**values))
    else:
        conn.execute(insert(award_watch).values(notice_id=notice_id, **values))


def _settled(conn, notice_id: str) -> Optional[str]:
    """Julio's own Won or Lost (or a bot's on his say-so that counts), if any."""
    from .bidrecord import julio_status
    st = julio_status(conn, notice_id)
    return st["status"] if st and st.get("status") in ("won", "lost") else None


def check(notice_id: str, profile: dict, usa=None, cfg: Optional[dict] = None,
          now: Optional[datetime] = None) -> dict:
    """Check one submitted bid now. Returns its watch row."""
    from . import award_intel
    now = now or datetime.now(timezone.utc)
    cfg = cfg or award_intel.config(profile)
    with engine.connect() as c:
        sb = c.execute(select(submitted_bids).where(submitted_bids.c.notice_id == notice_id)).first()
        opp = c.execute(select(opportunities).where(opportunities.c.notice_id == notice_id)).first()
        row = _row(c, notice_id)
        settled = _settled(c, notice_id)
    if sb is None or opp is None:
        raise LookupError("not a submitted bid")
    sb, opp = dict(sb._mapping), dict(opp._mapping)
    base = {"profile_id": sb.get("profile_id"), "checked_at": now}
    if settled:
        with engine.begin() as c:
            _save(c, notice_id, {**base, "state": "confirmed", "suggestion": settled})
            return _row(c, notice_id)
    if row and row.get("state") == "dismissed":
        return row
    skip = (row or {}).get("dismissed_award")
    sam = from_sam(opp)
    if sam and _is(sam, skip):
        sam = None
    found_usa, error = None, None
    if usa is not None and not (row and row.get("offers") is not None and row.get("winner_uei")):
        try:
            found_usa = from_usaspending(usa, opp, sb, sam, cfg, now, skip=skip)
        except BudgetExhausted:
            raise                 # the runner stops; this bid stays due for the next scan
        except Exception as e:    # a USAspending outage never loses what SAM said
            error = f"USAspending: {type(e).__name__}: {e}"[:500]
    found = _merge(sam, found_usa)
    prev = ({k: row.get(k) for k in ("winner", "winner_uei", "award_number", "award_date", "amount",
                                     "offers", "award_url", "source")}
            if row and row.get("state") == "found" else None)
    if found is None:
        found = prev
    elif prev and found_usa is None and _same_award(found, prev):
        for k in ("winner_uei", "offers", "award_url", "amount", "award_date"):   # keep what USAspending added before
            if found.get(k) is None and prev.get(k) is not None:
                found[k] = prev[k]
        if "usaspending" in (prev.get("source") or ""):
            found["source"] = prev["source"]
    values = {**base, "error": error}
    if found:
        suggestion, why = suggest(found.get("winner"), found.get("winner_uei"), profile)
        values.update(state="found", suggestion=suggestion, why=why,
                      **{k: found.get(k) for k in ("winner", "winner_uei", "award_number", "award_date",
                                                   "amount", "offers", "award_url", "source")})
        if not (row and row.get("found_at")):
            values["found_at"] = now
    else:
        values.update(state="watching")
    for k in ("winner", "winner_uei", "award_number", "source", "why"):
        if values.get(k) is not None:
            values[k] = str(values[k])[:255 if k != "why" else 1000]
    with engine.begin() as c:
        _save(c, notice_id, values)
        return _row(c, notice_id)


def due(now: Optional[datetime] = None) -> list[str]:
    """Submitted bids to look at now: not settled, not dismissed, not checked in
    the last RECHECK_HOURS, and sent within WATCH_DAYS. Market research responses are
    skipped (no award comes from them); stale bids are still watched."""
    from .db import as_utc
    now = now or datetime.now(timezone.utc)
    cutoff = (now.date() - timedelta(days=WATCH_DAYS)).isoformat()
    out = []
    with engine.connect() as c:
        rows = c.execute(select(submitted_bids.c.notice_id, award_watch.c.state, award_watch.c.checked_at)
                         .select_from(submitted_bids.outerjoin(
                             award_watch, award_watch.c.notice_id == submitted_bids.c.notice_id))
                         .where(submitted_bids.c.submitted_on >= cutoff,
                                or_(submitted_bids.c.kind.is_(None), submitted_bids.c.kind != "response"))
                         .order_by(submitted_bids.c.submitted_on)).all()
    for r in rows:
        if r.state in FINAL:
            continue
        if r.checked_at and now - as_utc(r.checked_at) < timedelta(hours=RECHECK_HOURS):
            continue
        out.append(r.notice_id)
    return out


def run(profiles: dict, usa=None, now: Optional[datetime] = None,
        echo: Optional[Callable[[str], None]] = None) -> dict:
    """The daily pass (from the scan cycle). Cheap when nothing is due."""
    from . import award_intel, awards
    now = now or datetime.now(timezone.utc)
    ids = due(now)
    if not ids:
        return {"checked": 0}
    profile, cfg = award_intel.profile_config(profiles)
    usa = usa if usa is not None else awards.client_for(cfg)
    out = {"checked": 0, "found": 0, "errors": 0}
    for nid in ids:
        try:
            r = check(nid, profile, usa, cfg, now)
        except awards.BudgetExhausted:
            out["stopped"] = "USAspending request cap reached; the rest wait for the next scan"
            break
        out["checked"] += 1
        if r and r.get("state") == "found":
            out["found"] += 1
        if r and r.get("error"):
            out["errors"] += 1
        if echo:
            echo(f"{nid}: {r.get('state') if r else '?'}")
    out["usaspending_requests"] = usa.requests
    return out


def get(notice_id: str) -> Optional[dict]:
    with engine.begin() as c:
        r = _row(c, notice_id)
        if not r:
            return None
        settled = _settled(c, notice_id)
        if settled and r.get("state") != "confirmed":    # he answered: the watch ends now, not tomorrow
            _save(c, notice_id, {"state": "confirmed", "suggestion": settled})
            r = _row(c, notice_id)
    for k in ("checked_at", "found_at", "updated_at"):
        r[k] = r[k].isoformat() if r.get(k) else None
    return r


def dismiss(notice_id: str) -> Optional[dict]:
    """Julio: the award found isn't this bid's. Forget it and keep watching for another."""
    with engine.begin() as c:
        r = _row(c, notice_id)
        if not r:
            return None
        _save(c, notice_id, {"state": "watching", "dismissed_award": r.get("award_number") or r.get("winner"),
                             "winner": None, "winner_uei": None, "award_number": None, "award_date": None,
                             "amount": None, "offers": None, "award_url": None, "suggestion": None, "why": None,
                             "source": None, "found_at": None, "checked_at": None})
    return get(notice_id)


def stop(notice_id: str) -> Optional[dict]:
    """Julio: stop watching this bid (cancelled, or he knows the result some other way)."""
    with engine.begin() as c:
        if not _row(c, notice_id):
            _save(c, notice_id, {"state": "dismissed"})
        else:
            c.execute(update(award_watch).where(award_watch.c.notice_id == notice_id)
                      .values(state="dismissed", updated_at=utcnow()))
    return get(notice_id)
