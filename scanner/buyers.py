"""Buying offices that award small IT hardware buys to veteran-owned firms (Dec 22).

Agencies don't have to post buys under $25,000 on SAM.gov, and VA can award
directly to SDVOSBs under Vets First, so much small hardware work goes to
vendors a buying office already knows. This ranks the offices worth knowing,
from USAspending.gov (no key, never SAM.gov's quota):

* contracts (award types A-D) signed in the last LOOKBACK_YEARS years,
* in IT hardware NAICS codes (NAICS below),
* between MIN_AMOUNT and MAX_AMOUNT,
* won by a service-disabled veteran-owned or veteran-owned business.

Offices are grouped by the six-character office code at the start of the
contract number (36C247 = VA Network Contracting Office 7). Ranked by number
of awards, then total dollars. At most PAGES pages are read, newest award
first; when the filters match more, the page says how far back it reaches
(window_start). The list is refreshed at most once every
REFRESH_DAYS days by the scan cycle (or on demand); a USAspending outage keeps
the last list. Agency text (descriptions, names) is untrusted.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import func, insert, select, update

from .db import as_utc, buyer_offices, engine, utcnow

NAICS = ["334111", "334112", "334118", "334210", "334290", "334310", "423430", "541519"]
VET_TYPES = ["service_disabled_veteran_owned_business", "veteran_owned_business"]
LOOKBACK_YEARS = 3
MIN_AMOUNT, MAX_AMOUNT = 1_000, 250_000
PAGES = 25                 # 100 awards a page; newest first
REFRESH_DAYS = 7
RECENT_PER_OFFICE = 5


def last_refresh() -> Optional[datetime]:
    with engine.connect() as conn:
        return as_utc(conn.execute(select(func.max(buyer_offices.c.refreshed_at))).scalar())


def due(now: Optional[datetime] = None) -> bool:
    now = now or datetime.now(timezone.utc)
    last = last_refresh()
    return last is None or now - last >= timedelta(days=REFRESH_DAYS)


def _body(today: datetime, page: int) -> dict:
    from .awards import CONTRACTS, FIELDS
    return {"filters": {"award_type_codes": CONTRACTS,
                        "time_period": [{"start_date": (today - timedelta(days=365 * LOOKBACK_YEARS)).date().isoformat(),
                                         "end_date": today.date().isoformat()}],
                        "naics_codes": NAICS,
                        "award_amounts": [{"lower_bound": MIN_AMOUNT, "upper_bound": MAX_AMOUNT}],
                        "recipient_type_names": VET_TYPES},
            "fields": FIELDS, "sort": "Start Date", "order": "desc", "limit": 100, "page": page,
            "subawards": False}


def group(awards: list[dict]) -> list[dict]:
    """Awards -> offices, ranked. Pure."""
    from .awards import office_code
    offices: dict[str, dict] = {}
    for a in awards:
        code = office_code(a.get("award_id"))
        if not code:
            continue
        o = offices.setdefault(code, {"office_code": code, "agency": a.get("agency"), "awards": 0,
                                      "total_amount": 0.0, "last_award_date": None, "recent": [],
                                      "recipients": set()})
        o["awards"] += 1
        amt = a.get("amount")
        if isinstance(amt, (int, float)):
            o["total_amount"] += float(amt)
        date = a.get("award_date") or a.get("start")
        if date and (o["last_award_date"] is None or str(date) > o["last_award_date"]):
            o["last_award_date"] = str(date)
        if a.get("recipient"):
            o["recipients"].add(a["recipient"])
        o["recent"].append({"award_id": a.get("award_id"), "recipient": a.get("recipient"), "amount": amt,
                            "date": date, "description": (a.get("description") or "")[:200],
                            "naics": a.get("naics"), "url": a.get("url")})
    out = []
    for o in offices.values():
        o["recent"] = sorted(o["recent"], key=lambda r: str(r.get("date") or ""), reverse=True)[:RECENT_PER_OFFICE]
        o["vendors"] = len(o.pop("recipients"))
        o["total_amount"] = round(o["total_amount"], 2)
        out.append(o)
    out.sort(key=lambda o: (-o["awards"], -o["total_amount"], o["office_code"]))
    return out


def refresh(usa=None, now: Optional[datetime] = None) -> dict:
    """Pull the awards and store the ranked offices. Keeps the old list on failure."""
    from .awards import Usa
    now = now or datetime.now(timezone.utc)
    from .awards import _award
    usa = usa or Usa(max_requests=PAGES * 2)
    awards: list[dict] = []
    complete = False
    try:
        for page in range(1, PAGES + 1):
            payload = usa.post("/search/spending_by_award/", _body(now, page))
            rows = [_award(r) for r in payload.get("results") or []]
            awards += rows
            if not (payload.get("page_metadata") or {}).get("hasNext") or len(rows) < 100:
                complete = True
                break
    except Exception as e:
        if not awards:
            return {"error": f"{type(e).__name__}: {e}"[:300], "kept": True}
        # keep what came back; the window below says how far back it reaches
    dates = [str(a.get("award_date") or a.get("start")) for a in awards if a.get("award_date") or a.get("start")]
    window = None if complete else (min(dates) if dates else None)
    ranked = group(awards)
    stamp = utcnow()
    with engine.begin() as conn:
        have = set(conn.execute(select(buyer_offices.c.office_code)).scalars())
        for rank, o in enumerate(ranked, 1):
            values = {"agency": (o["agency"] or "")[:255] or None, "awards": o["awards"],
                      "total_amount": o["total_amount"], "vendors": o["vendors"],
                      "last_award_date": o["last_award_date"], "recent": o["recent"], "rank": rank,
                      "window_start": window, "refreshed_at": stamp}
            if o["office_code"] in have:
                conn.execute(update(buyer_offices).where(buyer_offices.c.office_code == o["office_code"])
                             .values(**values))
            else:
                conn.execute(insert(buyer_offices).values(office_code=o["office_code"], **values))
    return {"awards": len(awards), "offices": len(ranked), "complete": complete, "window_start": window,
            "requests": getattr(usa, "requests", None)}


def run_if_due(now: Optional[datetime] = None) -> dict:
    if not due(now):
        return {"skipped": f"refreshed {last_refresh().date().isoformat()}; next after {REFRESH_DAYS} days"}
    return refresh(now=now)


def listing(limit: int = 50) -> dict:
    """The offices from the latest refresh, ranked."""
    from .untrusted import label
    last = last_refresh()
    items: list[dict[str, Any]] = []
    if last is not None:
        with engine.connect() as conn:
            rows = conn.execute(select(buyer_offices).where(buyer_offices.c.refreshed_at == last)
                                .order_by(buyer_offices.c.rank).limit(limit)).all()
        for r in rows:
            d = dict(r._mapping)
            d["refreshed_at"] = as_utc(d["refreshed_at"]).isoformat() if d.get("refreshed_at") else None
            items.append(d)
    window = items[0].get("window_start") if items else None
    return label({"items": items, "refreshed_at": last.isoformat() if last else None, "window_start": window,
                  "scope": {"naics": NAICS, "years": LOOKBACK_YEARS, "min_amount": MIN_AMOUNT,
                            "max_amount": MAX_AMOUNT, "winners": "service-disabled veteran-owned or veteran-owned"}},
                 ("items[].agency", "items[].recent[].description", "items[].recent[].recipient"))
