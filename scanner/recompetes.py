"""Expiring-contract re-compete radar, from USAspending.gov.

Pardo's verified Georgia and VA VISN 7 forecast: federal contracts (award types
A–D) in the target NAICS, roughly $10k–$150k, whose current period of
performance ends inside the next 180 days (or a window you pass). VISN 7
(office 36C247) is also kept when the place of performance is Alabama or
South Carolina. National DLA parts orders that only show up in Georgia because
the vendor's place of performance is there are left out.

This is not part of the SAM.gov scan cycle. A USAspending outage is stored on
`recompete_sync_runs` and returned; it does not raise into the scanner, and it
never deletes or rewrites a lead. Rows already stored stay when a later sync
does not see them again.

The description, incumbent and office names are agency text. API payloads name
them in `untrusted_fields`.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import func, insert, or_, select, update

from .config import settings
from .db import as_utc, engine, recompete_sync_runs, recompetes, utcnow
from .untrusted import label

log = logging.getLogger(__name__)

AWARD_TYPES = ["A", "B", "C", "D"]
DEFAULT_DAYS = 180
DEFAULT_MIN_AMOUNT = 10_000.0
DEFAULT_MAX_AMOUNT = 150_000.0
MAX_DAYS = 1825
LOOKBACK_DAYS = 365 * 10
PAGE_LIMIT = 100
MAX_PAGES = 15
MAX_DETAILS = 300
OUTAGE_STREAK = 3
SITE = "https://www.usaspending.gov"

# Pardo's verified target NAICS for this radar. Flooring / facilities is the
# construction pair; the rest is IT hardware, AV and related services.
FLOORING_NAICS = frozenset({"238330", "236220"})
DEFAULT_NAICS = [
    "334111", "334112", "334118", "334210", "334220", "334310", "335311", "339940",
    "423430", "541511", "541512", "541519", "238330", "236220",
]
IT_NAICS = frozenset(DEFAULT_NAICS) - FLOORING_NAICS

POP_STATES = ("GA", "AL", "SC")
VISN7 = "36C247"

# Canonical buying-office buckets. The first match on the PIID / office code wins.
OFFICES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("VA_NCO7", "VA NCO 7", ("36C247",)),
    ("ROBINS_AFB", "Robins AFB", ("FA8501", "FA8579", "FA8578", "FA6643")),
    ("CDC_ATLANTA", "CDC", ("75D301",)),
    ("FLETC_GLYNCO", "FLETC", ("70LGLY",)),
    ("KINGS_BAY_NAVY", "Kings Bay", ("N64709", "N44466", "N68836")),
    ("FORT_MOORE", "Fort Moore", ("W911SF",)),
    ("FORT_EISENHOWER", "Fort Eisenhower", ("W91249",)),
    ("FORT_STEWART", "Fort Stewart", ("W9124M",)),
    ("MOODY_AFB", "Moody AFB", ("FA4830",)),
    ("OTHER_GA_FED", "Other GA Fed", ()),
)
OFFICE_LABELS = {key: label for key, label, _ in OFFICES}
CODE_TO_GROUP = {code: key for key, _, codes in OFFICES for code in codes}

# Name hints used only when the PIID does not carry a known office code.
_NAME_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("VA_NCO7", ("network contract office 7", "visn 7", "nco 7", "36c247")),
    ("ROBINS_AFB", ("robins",)),
    ("CDC_ATLANTA", ("centers for disease control", "cdc atlanta", "75d301")),
    ("FLETC_GLYNCO", ("fletc", "glynco", "70lgly")),
    ("KINGS_BAY_NAVY", ("kings bay", "king's bay")),
    ("FORT_MOORE", ("fort moore", "fort benning")),
    ("FORT_EISENHOWER", ("fort eisenhower", "fort gordon")),
    ("FORT_STEWART", ("fort stewart",)),
    ("MOODY_AFB", ("moody afb", "moody air force")),
)

DOLLAR_BANDS = ("under_25k", "25k_to_75k", "75k_to_150k", "over_150k")
LANES = ("it_hw_av", "flooring_facilities", "other")
TIERS = ("direct", "shared", "none")
WINDOWS = (30, 60, 90, 180)

# Agency / incumbent / place text. Codes and amounts are ours.
UNTRUSTED = (
    "description", "incumbent_name", "awarding_agency", "awarding_sub_agency",
    "awarding_office", "pop_city",
)

_NAMED_DLA = ("dla aviation", "dla weapons support", "dla troop support")
_NSN = re.compile(r"\b\d{4}-\d{2}-\d{3}-\d{4}\b")
_NSN_WORD = re.compile(r"\bNSN\b", re.I)
_OEM = re.compile(r"\bOEM\b|\bnational stock\b|\bpart number\b", re.I)
_GID = re.compile(r"^[A-Za-z0-9_\-]{8,128}$")

SEARCH_FIELDS = [
    "Award ID", "Recipient Name", "Award Amount", "Start Date", "End Date",
    "Awarding Agency", "Awarding Sub Agency", "Description", "NAICS", "PSC",
    "Place of Performance State Code", "Recipient UEI", "generated_internal_id",
]


class RecompeteError(Exception):
    def __init__(self, status: int, message: str):
        self.status = status
        self.message = message
        super().__init__(message)


def client():
    """Polite USAspending client. Tests replace this; the default never runs in pytest."""
    from . import awards
    return awards.Usa(spacing=awards.SPACING_SECONDS, retries=awards.MAX_RETRIES, max_requests=500)


def business_today(now: Optional[datetime] = None) -> date:
    """Atlanta's calendar day. A contract ending today is still open this evening."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(ZoneInfo(settings.tz)).date()


def resolve_window(today: date, *, days: int = DEFAULT_DAYS,
                   start: Optional[date] = None, end: Optional[date] = None) -> tuple[date, date]:
    if days < 1 or days > MAX_DAYS:
        raise RecompeteError(422, f"days must be a whole number from 1 to {MAX_DAYS}.")
    start_d = start or today
    end_d = end or (start_d + timedelta(days=days))
    if end_d < start_d:
        raise RecompeteError(422, "end-date must be on or after start-date.")
    return start_d, end_d


def parse_date(value: Any, name: str) -> Optional[date]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        raise RecompeteError(422, f"{name} must be YYYY-MM-DD.") from None


def dollar_band(amount: Optional[float]) -> Optional[str]:
    if amount is None:
        return None
    if amount < 25_000:
        return "under_25k"
    if amount < 75_000:
        return "25k_to_75k"
    if amount <= 150_000:
        return "75k_to_150k"
    return "over_150k"


def lane_for(naics: Optional[str]) -> str:
    code = (naics or "").strip()
    if code in FLOORING_NAICS:
        return "flooring_facilities"
    if code in IT_NAICS:
        return "it_hw_av"
    return "other"


def outreach_window(days_to_expiry: Optional[int]) -> Optional[str]:
    """Tightest outreach bucket that still contains this end date."""
    if days_to_expiry is None:
        return None
    if days_to_expiry < 0:
        return "expired"
    if days_to_expiry <= 30:
        return "30d"
    if days_to_expiry <= 60:
        return "60d"
    if days_to_expiry <= 90:
        return "90d"
    if days_to_expiry <= 180:
        return "180d"
    return "later"


def office_code_of(award_id: Optional[str]) -> Optional[str]:
    from .awards import office_code
    return office_code(award_id)


def office_group_for(award_id: Optional[str], *names: Optional[str]) -> tuple[Optional[str], str]:
    """(office code, canonical bucket). Unknown Georgia offices land in OTHER_GA_FED."""
    code = office_code_of(award_id)
    if code and code in CODE_TO_GROUP:
        return code, CODE_TO_GROUP[code]
    blob = " ".join(n for n in names if n).lower()
    for known, group in CODE_TO_GROUP.items():
        if known.lower() in blob:
            return known, group
    for group, hints in _NAME_HINTS:
        if any(h in blob for h in hints):
            return code, group
    return code, "OTHER_GA_FED"


def is_visn7(award_id: Optional[str], *names: Optional[str]) -> bool:
    code, group = office_group_for(award_id, *names)
    return group == "VA_NCO7" or code == VISN7


def in_geography(state: Optional[str], award_id: Optional[str], *names: Optional[str]) -> bool:
    """Georgia (any buying office) plus VA VISN 7 in Alabama and South Carolina."""
    st = (state or "").strip().upper()
    if st == "GA":
        return True
    if st in ("AL", "SC") and is_visn7(award_id, *names):
        return True
    return False


def is_dla_noise(agency: Optional[str], sub: Optional[str], office: Optional[str],
                 description: Optional[str]) -> bool:
    """DLA Aviation, Weapons Support, Troop Support, and national DLA NSN/OEM parts.

    A Defense Logistics Agency buy with no parts language is kept: it may be a
    real local service, not a national stock order that only looks Georgian
    because the vendor's place of performance is in Georgia.
    """
    blob = " ".join(x or "" for x in (agency, sub, office)).lower()
    if any(name in blob for name in _NAMED_DLA):
        return True
    if "defense logistics agency" not in blob and not re.search(r"\bdla\b", blob):
        return False
    text = description or ""
    return bool(_NSN.search(text) or _NSN_WORD.search(text) or _OEM.search(text))


def set_aside_code(code: Optional[str], description: Optional[str]) -> str:
    c = re.sub(r"\s+", " ", (code or "")).strip().upper()
    if c in {"NONE", "N/A", "NA", "NO SET ASIDE USED"} or c.startswith("NO SET"):
        return "NONE"
    if c:
        return c[:32]
    d = (description or "").upper()
    if not d or "NO SET ASIDE" in d:
        return "NONE"
    if "SERVICE DISABLED" in d or "SDVOSB" in d:
        return "SDVOSBS" if "SOLE" in d else "SDVOSBC"
    if "8(A)" in d or re.search(r"\b8A\b", d):
        return "8A"
    if "HUBZONE" in d:
        return "HZC"
    if "WOSB" in d or "WOMEN-OWNED" in d or "WOMEN OWNED" in d:
        return "WOSB"
    if "VETERAN" in d:
        return "VSA"
    if "PARTIAL" in d and "SMALL" in d:
        return "SBP"
    if "SMALL BUSINESS" in d:
        return "SBA"
    return "NONE"


def tag_synnex(description: Optional[str]) -> dict:
    """TD SYNNEX line-card match on the contract description.

    `direct` is a brand whose channel is TD SYNNEX alone. `shared` is a brand
    on both TD SYNNEX and DLT. A direct brand wins when both are named. DLT-only
    brands are not a TD SYNNEX match.
    """
    text = (description or "").strip()
    if not text:
        return {"match": False, "tier": "none", "brands": []}
    from . import linecard
    tagged = linecard.tag_text({"description": text}, linecard.matcher())
    brands = []
    saw_direct = saw_shared = False
    for v in tagged.get("vendors") or []:
        ch = v.get("channel")
        if ch == "td_synnex":
            saw_direct = True
        elif ch == "shared":
            saw_shared = True
        else:
            continue
        brands.append({"name": v.get("name"), "display": v.get("display"), "channel": ch})
    tier = "direct" if saw_direct else "shared" if saw_shared else "none"
    return {"match": tier != "none", "tier": tier, "brands": brands}


def _num(v: Any) -> Optional[float]:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    try:
        return float(str(v).replace(",", "").replace("$", ""))
    except (TypeError, ValueError):
        return None


def _day(v: Any) -> Optional[date]:
    if v is None or v == "":
        return None
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def _iso(v: Any) -> Optional[str]:
    d = _day(v)
    return d.isoformat() if d else None


def _code(v: Any) -> Optional[str]:
    if isinstance(v, dict):
        v = v.get("code") or v.get("naics") or v.get("value")
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _clip(v: Any, n: int) -> Optional[str]:
    s = re.sub(r"\s+", " ", str(v or "")).strip()
    return s[:n] or None


def _pop(detail: Optional[dict]) -> dict:
    if not isinstance(detail, dict):
        return {}
    pop = detail.get("place_of_performance")
    return pop if isinstance(pop, dict) else {}


def _state_from(detail: Optional[dict], search: dict) -> Optional[str]:
    pop = _pop(detail)
    state = pop.get("state_code") or pop.get("state")
    if isinstance(state, dict):
        state = state.get("code") or state.get("state_code") or state.get("name")
    if not state:
        state = search.get("Place of Performance State Code")
    s = str(state or "").strip().upper()
    return s[:8] or None


def _city_from(detail: Optional[dict]) -> Optional[str]:
    pop = _pop(detail)
    city = pop.get("city_name") or pop.get("city")
    if isinstance(city, dict):
        city = city.get("name") or city.get("city_name")
    return _clip(city, 128)


def _agencies(detail: Optional[dict], search: dict) -> tuple[Optional[str], Optional[str], Optional[str]]:
    aw = (detail or {}).get("awarding_agency") if isinstance(detail, dict) else None
    aw = aw if isinstance(aw, dict) else {}
    top = aw.get("toptier_agency") if isinstance(aw.get("toptier_agency"), dict) else {}
    sub = aw.get("subtier_agency") if isinstance(aw.get("subtier_agency"), dict) else {}
    agency = _clip(top.get("name") or search.get("Awarding Agency"), 400)
    sub_name = _clip(sub.get("name") or search.get("Awarding Sub Agency"), 400)
    office = _clip(aw.get("office_agency_name"), 400)
    return agency, sub_name, office


def _tx(detail: Optional[dict]) -> dict:
    if not isinstance(detail, dict):
        return {}
    tx = detail.get("latest_transaction_contract_data")
    return tx if isinstance(tx, dict) else {}


def normalize(search: dict, detail: Optional[dict]) -> dict:
    """One verified award, ready to store. Dates are ISO days. Brands are a list."""
    detail = detail if isinstance(detail, dict) else {}
    gid = str(search.get("generated_internal_id") or detail.get("generated_unique_award_id") or "").strip()
    award_id = _clip(detail.get("piid") or search.get("Award ID"), 64) or ""
    agency, sub, office = _agencies(detail, search)
    tx = _tx(detail)
    naics = _code(tx.get("naics")) or _code(search.get("NAICS"))
    naics = (naics or "")[:8] or None
    psc = _code(tx.get("product_or_service_code")) or _code(search.get("PSC"))
    psc = (psc or "")[:8] or None
    desc = _clip(detail.get("description") or search.get("Description"), 2000)
    pop_end = {}
    perf = detail.get("period_of_performance")
    if isinstance(perf, dict):
        pop_end = perf
    amount = _num(detail.get("total_obligation"))
    if amount is None:
        amount = _num(search.get("Award Amount"))
    rec = detail.get("recipient") if isinstance(detail.get("recipient"), dict) else {}
    code, group = office_group_for(award_id, office, agency, sub)
    syn = tag_synnex(desc)
    raw = {
        "search": {k: search.get(k) for k in (
            "Award ID", "Award Amount", "Start Date", "End Date", "Awarding Agency",
            "Awarding Sub Agency", "NAICS", "PSC", "Place of Performance State Code",
            "generated_internal_id")},
        "detail_id": detail.get("generated_unique_award_id"),
        "description": desc,
    }
    return {
        "award_id": award_id,
        "generated_internal_id": gid,
        "usaspending_url": f"{SITE}/award/{gid}" if gid else None,
        "office_code": code,
        "office_group": group,
        "awarding_agency": agency,
        "awarding_sub_agency": sub,
        "awarding_office": office,
        "pop_city": _city_from(detail),
        "pop_state": _state_from(detail, search),
        "naics_code": naics,
        "psc_code": psc,
        "set_aside": set_aside_code(tx.get("type_set_aside"), tx.get("type_set_aside_description")),
        "lane": lane_for(naics),
        "award_amount": amount,
        "dollar_band": dollar_band(amount),
        "start_date": _iso(pop_end.get("start_date")) or _iso(search.get("Start Date")),
        "end_date": _iso(pop_end.get("end_date")) or _iso(search.get("End Date")),
        "incumbent_name": _clip(rec.get("recipient_name") or search.get("Recipient Name"), 400),
        "incumbent_uei": _clip(rec.get("recipient_uei") or search.get("Recipient UEI"), 32),
        "description": desc,
        "td_synnex_match": syn["match"],
        "td_synnex_brands": syn["brands"],
        "td_synnex_tier": syn["tier"],
        "raw_json": json.dumps(raw, default=str)[:20000],
    }


def _in_window(end: Optional[str], start: date, stop: date) -> bool:
    d = _day(end)
    return bool(d and start <= d <= stop)


def _in_amount(amount: Optional[float], lo: float, hi: float) -> bool:
    return amount is not None and lo <= amount <= hi


def _search_body(today: date, locations: list[dict], naics: list[str], lo: float, hi: float, page: int) -> dict:
    return {
        "filters": {
            "award_type_codes": list(AWARD_TYPES),
            "time_period": [{
                "start_date": (today - timedelta(days=LOOKBACK_DAYS)).isoformat(),
                "end_date": today.isoformat(),
            }],
            "naics_codes": list(naics),
            "award_amounts": [{"lower_bound": lo, "upper_bound": hi}],
            "place_of_performance_locations": locations,
        },
        "fields": list(SEARCH_FIELDS),
        "sort": "End Date",
        "order": "desc",
        "limit": PAGE_LIMIT,
        "page": page,
        "subawards": False,
    }


def _has_next(payload: dict) -> bool:
    meta = payload.get("page_metadata") if isinstance(payload, dict) else None
    if not isinstance(meta, dict):
        return False
    if "hasNext" in meta:
        return bool(meta.get("hasNext"))
    return bool(meta.get("has_next"))


def _fetch_pages(usa, today: date, not_before: date, naics: list[str], lo: float, hi: float) -> tuple[list[dict], dict]:
    locations = [{"country": "USA", "state": st} for st in POP_STATES]
    rows: list[dict] = []
    pages = 0
    truncated = False
    for page in range(1, MAX_PAGES + 1):
        payload = usa.post("/search/spending_by_award/", _search_body(today, locations, naics, lo, hi, page))
        pages += 1
        if not isinstance(payload, dict):
            break
        batch = [r for r in (payload.get("results") or []) if isinstance(r, dict)]
        rows.extend(batch)
        ends = [d for d in (_day(r.get("End Date")) for r in batch) if d]
        if not batch or not _has_next(payload):
            break
        # Newest end dates come first. Once a whole page ended before the window, stop.
        if ends and max(ends) < not_before:
            break
        if page == MAX_PAGES and _has_next(payload):
            truncated = True
    return rows, {"pages": pages, "truncated_search": truncated}


def _detail(usa, gid: str) -> dict:
    payload = usa.get(f"/awards/{gid}/")
    if not isinstance(payload, dict):
        raise RecompeteError(502, "USAspending returned an award page that was not a record.")
    return payload


def _outage(exc: BaseException) -> bool:
    import httpx
    if isinstance(exc, (httpx.TransportError, httpx.HTTPStatusError)):
        if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
            return exc.response.status_code in (408, 429, 500, 502, 503, 504)
        return isinstance(exc, httpx.TransportError)
    name = type(exc).__name__
    return name in {"ConnectError", "ReadTimeout", "ConnectTimeout", "TimeoutException", "RemoteProtocolError"}


def _err(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:500]


def _upsert(conn, rec: dict, now: datetime) -> str:
    """Insert or update one radar row. Returns 'inserted' or 'updated'. Never deletes."""
    brands = json.dumps(rec.get("td_synnex_brands") or [], default=str)
    values = {
        "award_id": rec["award_id"][:64],
        "usaspending_url": rec.get("usaspending_url"),
        "office_code": rec.get("office_code"),
        "office_group": rec.get("office_group"),
        "awarding_agency": rec.get("awarding_agency"),
        "awarding_sub_agency": rec.get("awarding_sub_agency"),
        "awarding_office": rec.get("awarding_office"),
        "pop_city": rec.get("pop_city"),
        "pop_state": rec.get("pop_state"),
        "naics_code": rec.get("naics_code"),
        "psc_code": rec.get("psc_code"),
        "set_aside": rec.get("set_aside"),
        "lane": rec.get("lane"),
        "award_amount": rec.get("award_amount"),
        "dollar_band": rec.get("dollar_band"),
        "start_date": rec.get("start_date"),
        "end_date": rec.get("end_date"),
        "incumbent_name": rec.get("incumbent_name"),
        "incumbent_uei": rec.get("incumbent_uei"),
        "description": rec.get("description"),
        "td_synnex_match": bool(rec.get("td_synnex_match")),
        "td_synnex_brands": brands,
        "td_synnex_tier": rec.get("td_synnex_tier") or "none",
        "raw_json": rec.get("raw_json"),
        "last_seen_at": now,
        "updated_at": now,
    }
    gid = rec["generated_internal_id"]
    existing = conn.execute(
        select(recompetes.c.id).where(recompetes.c.generated_internal_id == gid)
    ).first()
    if existing:
        conn.execute(update(recompetes).where(recompetes.c.id == existing.id).values(**values))
        return "updated"
    conn.execute(insert(recompetes).values(
        generated_internal_id=gid, first_seen_at=now, **values,
    ))
    return "inserted"


def remember(rec: dict, now: Optional[datetime] = None) -> str:
    """Upsert one already-normalized record. Does not touch notices."""
    now = now or utcnow()
    with engine.begin() as conn:
        return _upsert(conn, rec, now)


def _save_run(run: dict) -> dict:
    detail = json.dumps(run.get("detail") or {}, default=str)
    with engine.begin() as conn:
        res = conn.execute(insert(recompete_sync_runs).values(
            started_at=run["started_at"],
            finished_at=run["finished_at"],
            status=run["status"],
            window_start=run.get("window_start"),
            window_end=run.get("window_end"),
            fetched_count=run.get("fetched_count") or 0,
            filtered_dla_count=run.get("filtered_dla_count") or 0,
            upserted_count=run.get("upserted_count") or 0,
            error=run.get("error"),
            detail_json=detail,
        ))
        run["id"] = int(res.inserted_primary_key[0])
    return run


def _run(started: datetime, status: str, window: tuple[date, date], **extra) -> dict:
    finished = utcnow()
    return {
        "id": None,
        "started_at": started,
        "finished_at": finished,
        "status": status,
        "window_start": window[0].isoformat(),
        "window_end": window[1].isoformat(),
        "fetched_count": extra.get("fetched_count", 0),
        "filtered_dla_count": extra.get("filtered_dla_count", 0),
        "upserted_count": extra.get("upserted_count", 0),
        "error": extra.get("error"),
        "detail": extra.get("detail") or {},
    }


def sync(*, days: int = DEFAULT_DAYS, start_date: Any = None, end_date: Any = None,
         min_amount: float = DEFAULT_MIN_AMOUNT, max_amount: float = DEFAULT_MAX_AMOUNT,
         naics: Optional[list[str]] = None, dry_run: bool = False,
         now: Optional[datetime] = None, usa=None) -> dict:
    """Pull, verify, and upsert. On an outage, store the failed run and return it.

    A successful --dry-run writes nothing (not even a sync row). A failure is
    always recorded. Existing radar rows are never deleted.
    """
    started_clock = now or utcnow()
    today = business_today(started_clock)
    start = parse_date(start_date, "start-date")
    end = parse_date(end_date, "end-date")
    try:
        lo = float(min_amount)
        hi = float(max_amount)
    except (TypeError, ValueError):
        raise RecompeteError(422, "min-amount and max-amount must be numbers.") from None
    if lo < 0 or hi < 0 or lo > hi:
        raise RecompeteError(422, "min-amount must be zero or more and not above max-amount.")
    window = resolve_window(today, days=int(days), start=start, end=end)
    codes = [str(c).strip() for c in (naics or DEFAULT_NAICS) if str(c).strip()]
    usa = usa or client()
    counts = {"filtered_dla_count": 0, "skipped_geo": 0, "skipped_window": 0,
              "skipped_amount": 0, "skipped_id": 0, "detail_errors": 0, "upserted_count": 0,
              "inserted": 0, "updated": 0}
    try:
        raw_rows, page_info = _fetch_pages(usa, today, window[0], codes, lo, hi)
    except Exception as exc:
        log.error("USAspending recompete search failed: %s", _err(exc))
        run = _run(started_clock, "failed", window, fetched_count=0, error=_err(exc),
                   detail={"stage": "search"})
        return _public_run(_save_run(run))
    seen: set[str] = set()
    unique: list[dict] = []
    for row in raw_rows:
        gid = str(row.get("generated_internal_id") or "").strip()
        if not gid or not _GID.match(gid) or gid.startswith(("ASST_", "AGG_")):
            counts["skipped_id"] += 1
            continue
        if gid in seen:
            continue
        seen.add(gid)
        unique.append(row)
    # USAspending pages come back newest-end first so we can stop once a page
    # falls behind the window. The detail cap then walks soonest-end first, so
    # a contract expiring in 30 days is not dropped to save one expiring in 180.
    queue: list[dict] = []
    for row in unique:
        agency = row.get("Awarding Agency")
        sub = row.get("Awarding Sub Agency")
        desc = row.get("Description")
        award_id = row.get("Award ID")
        state = row.get("Place of Performance State Code")
        if is_dla_noise(agency, sub, None, desc):
            counts["filtered_dla_count"] += 1
            continue
        if not _geo_prefilter(state, award_id, agency, sub):
            counts["skipped_geo"] += 1
            continue
        search_end = _day(row.get("End Date"))
        if search_end and not (window[0] <= search_end <= window[1]):
            counts["skipped_window"] += 1
            continue
        queue.append(row)
    queue.sort(key=lambda r: (_day(r.get("End Date")) is None, _day(r.get("End Date")) or date.max))
    streak = 0
    kept: list[dict] = []
    outage_error = None
    last_detail_error = None
    detail_attempted = 0
    detail_ok = 0
    for row in queue:
        if len(kept) >= MAX_DETAILS:
            counts["truncated_details"] = True
            break
        agency = row.get("Awarding Agency")
        sub = row.get("Awarding Sub Agency")
        desc = row.get("Description")
        gid = str(row.get("generated_internal_id")).strip()
        detail_attempted += 1
        try:
            detail = _detail(usa, gid)
            detail_ok += 1
            streak = 0
        except Exception as exc:
            counts["detail_errors"] += 1
            last_detail_error = _err(exc)
            if _outage(exc):
                streak += 1
                outage_error = last_detail_error
                if streak >= OUTAGE_STREAK:
                    log.error("USAspending recompete detail failed: %s", outage_error)
                    break
            continue
        if is_dla_noise(*_agencies(detail, row), detail.get("description") or desc):
            counts["filtered_dla_count"] += 1
            continue
        rec = normalize(row, detail)
        if not in_geography(rec.get("pop_state"), rec.get("award_id"), rec.get("awarding_office"),
                            rec.get("awarding_agency"), rec.get("awarding_sub_agency")):
            counts["skipped_geo"] += 1
            continue
        if not _in_window(rec.get("end_date"), *window):
            counts["skipped_window"] += 1
            continue
        if not _in_amount(rec.get("award_amount"), lo, hi):
            counts["skipped_amount"] += 1
            continue
        if not rec.get("award_id"):
            counts["skipped_id"] += 1
            continue
        kept.append(rec)
    if not dry_run:
        for rec in kept:
            with engine.begin() as conn:
                kind = _upsert(conn, rec, started_clock)
            counts["upserted_count"] += 1
            counts["inserted" if kind == "inserted" else "updated"] += 1
    else:
        counts["upserted_count"] = len(kept)
    counts["detail_attempted"] = detail_attempted
    counts["detail_ok"] = detail_ok
    # Every award page we tried failed: do not call that a successful sync.
    all_details_failed = detail_attempted >= 1 and detail_ok == 0
    outage_stopped = bool(outage_error and streak >= OUTAGE_STREAK)
    if all_details_failed:
        status = "error"
        err = last_detail_error or "Every award page failed. Nothing was verified."
    elif outage_stopped:
        status = "failed"
        err = outage_error
    elif dry_run:
        status = "dry_run"
        err = None
    else:
        status = "ok"
        err = None
    detail = {**page_info, **counts, "naics": codes, "min_amount": lo, "max_amount": hi,
              "candidates": len(unique)}
    if status in ("error", "failed"):
        detail["stage"] = "detail"
    run = _run(started_clock, status, window,
               fetched_count=len(raw_rows), filtered_dla_count=counts["filtered_dla_count"],
               upserted_count=counts["upserted_count"],
               error=err, detail=detail)
    if status == "dry_run":
        return _public_run(run)
    if status in ("error", "failed"):
        log.error("USAspending recompete sync %s after %s upserts: %s", status, counts["upserted_count"], err)
    return _public_run(_save_run(run))


def _is_va(agency: Optional[str], sub: Optional[str]) -> bool:
    blob = f"{agency or ''} {sub or ''}".lower()
    return any(name in blob for name in ("veterans affairs", "veterans health", "department of veterans"))


def _geo_prefilter(state: Optional[str], award_id: Optional[str],
                   agency: Optional[str] = None, sub: Optional[str] = None) -> bool:
    """Georgia always. Alabama and South Carolina only for VISN 7 or a VA buyer.

    A VA award in AL/SC whose PIID does not start with 36C247 still goes to the
    award page. The VISN 7 office check happens after that page comes back.
    """
    st = str(state or "").strip().upper()
    if not st:
        return True
    if st == "GA":
        return True
    if st in ("AL", "SC"):
        return is_visn7(award_id) or _is_va(agency, sub)
    return False


def _iso_dt(v: Any) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, datetime):
        return as_utc(v).isoformat()
    return str(v)


def _public_run(run: dict) -> dict:
    return {
        "id": run.get("id"),
        "started_at": _iso_dt(run.get("started_at")),
        "finished_at": _iso_dt(run.get("finished_at")),
        "status": run.get("status"),
        "window_start": run.get("window_start"),
        "window_end": run.get("window_end"),
        "fetched_count": int(run.get("fetched_count") or 0),
        "filtered_dla_count": int(run.get("filtered_dla_count") or 0),
        "upserted_count": int(run.get("upserted_count") or 0),
        "error": run.get("error"),
        "detail": run.get("detail") or {},
    }


def _brands(raw: Any) -> list:
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _item(row, today: date) -> dict:
    d = dict(row._mapping)
    end = _day(d.get("end_date"))
    days = (end - today).days if end else None
    brands = _brands(d.get("td_synnex_brands"))
    return {
        "id": d["id"],
        "award_id": d["award_id"],
        "generated_internal_id": d["generated_internal_id"],
        "usaspending_url": d.get("usaspending_url"),
        "office_code": d.get("office_code"),
        "office_group": d.get("office_group"),
        "office_label": OFFICE_LABELS.get(d.get("office_group") or "", d.get("office_group")),
        "awarding_agency": d.get("awarding_agency"),
        "awarding_sub_agency": d.get("awarding_sub_agency"),
        "awarding_office": d.get("awarding_office"),
        "pop_city": d.get("pop_city"),
        "pop_state": d.get("pop_state"),
        "naics_code": d.get("naics_code"),
        "psc_code": d.get("psc_code"),
        "set_aside": d.get("set_aside"),
        "lane": d.get("lane"),
        "award_amount": d.get("award_amount"),
        "dollar_band": d.get("dollar_band"),
        "start_date": d.get("start_date"),
        "end_date": d.get("end_date"),
        "days_to_expiry": days,
        "outreach_window": outreach_window(days),
        "incumbent_name": d.get("incumbent_name"),
        "incumbent_uei": d.get("incumbent_uei"),
        "description": d.get("description"),
        "td_synnex_match": bool(d.get("td_synnex_match")),
        "td_synnex_brands": brands,
        "td_synnex_tier": d.get("td_synnex_tier") or "none",
        "first_seen_at": _iso_dt(d.get("first_seen_at")),
        "last_seen_at": _iso_dt(d.get("last_seen_at")),
        "updated_at": _iso_dt(d.get("updated_at")),
    }


def _like(term: str) -> str:
    esc = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{esc}%"


def _truthy(v: Any) -> bool:
    return str(v or "").strip().lower() in {"1", "true", "yes", "on"}


def list_recompetes(*, office: Optional[str] = None, window: Optional[str] = None,
                    dollar_band_name: Optional[str] = None, min_amount: Optional[float] = None,
                    max_amount: Optional[float] = None, incumbent: Optional[str] = None,
                    td_synnex_direct: Any = None, lane: Optional[str] = None,
                    set_aside: Optional[str] = None, q: Optional[str] = None,
                    now: Optional[datetime] = None, limit: int = 500) -> dict:
    today = business_today(now)
    stmt = select(recompetes)
    if office and office.strip():
        key = office.strip()
        if len(key) > 64:
            raise RecompeteError(422, "office is too long.")
        stmt = stmt.where(or_(
            func.upper(recompetes.c.office_group) == key.upper(),
            func.upper(recompetes.c.office_code) == key.upper(),
        ))
    if window not in (None, ""):
        try:
            n = int(window)
        except (TypeError, ValueError):
            n = -1
        if n not in WINDOWS:
            raise RecompeteError(422, "window must be 30, 60, 90 or 180.")
        stmt = stmt.where(
            recompetes.c.end_date >= today.isoformat(),
            recompetes.c.end_date <= (today + timedelta(days=n)).isoformat(),
        )
    if dollar_band_name not in (None, ""):
        if dollar_band_name not in DOLLAR_BANDS:
            raise RecompeteError(422, "dollar_band must be under_25k, 25k_to_75k, 75k_to_150k or over_150k.")
        stmt = stmt.where(recompetes.c.dollar_band == dollar_band_name)
    if min_amount is not None:
        stmt = stmt.where(recompetes.c.award_amount >= float(min_amount))
    if max_amount is not None:
        stmt = stmt.where(recompetes.c.award_amount <= float(max_amount))
    if incumbent and incumbent.strip():
        if len(incumbent) > 200:
            raise RecompeteError(422, "incumbent is too long.")
        stmt = stmt.where(recompetes.c.incumbent_name.ilike(_like(incumbent.strip()), escape="\\"))
    if _truthy(td_synnex_direct):
        stmt = stmt.where(recompetes.c.td_synnex_tier == "direct")
    if lane not in (None, ""):
        if lane not in ("it_hw_av", "flooring_facilities"):
            raise RecompeteError(422, "lane must be it_hw_av or flooring_facilities.")
        stmt = stmt.where(recompetes.c.lane == lane)
    if set_aside not in (None, ""):
        code = set_aside.strip().upper()
        if len(code) > 32:
            raise RecompeteError(422, "set_aside is too long.")
        stmt = stmt.where(func.upper(recompetes.c.set_aside) == code)
    if q and q.strip():
        if len(q) > 200:
            raise RecompeteError(422, "q is too long.")
        pat = _like(q.strip())
        stmt = stmt.where(or_(
            recompetes.c.award_id.ilike(pat, escape="\\"),
            recompetes.c.description.ilike(pat, escape="\\"),
            recompetes.c.incumbent_name.ilike(pat, escape="\\"),
            recompetes.c.awarding_office.ilike(pat, escape="\\"),
            recompetes.c.awarding_agency.ilike(pat, escape="\\"),
            recompetes.c.office_group.ilike(pat, escape="\\"),
            recompetes.c.naics_code.ilike(pat, escape="\\"),
        ))
    stmt = stmt.order_by(recompetes.c.end_date.asc(), recompetes.c.award_id.asc())
    with engine.connect() as conn:
        rows = conn.execute(stmt).all()
    items = [_item(r, today) for r in rows]
    summary = _summary(items)
    shown = items[: max(1, min(int(limit or 500), 500))]
    return label({
        "items": shown,
        "summary": summary,
        "as_of": today.isoformat(),
        "truncated": len(items) > len(shown),
    }, [f"items[].{name}" for name in UNTRUSTED])


def _summary(items: list[dict]) -> dict:
    by_office: dict[str, int] = {}
    by_window = {str(n): 0 for n in WINDOWS}
    obligation = 0.0
    direct = 0
    for it in items:
        group = it.get("office_group") or "OTHER_GA_FED"
        by_office[group] = by_office.get(group, 0) + 1
        if it.get("award_amount") is not None:
            obligation += float(it["award_amount"])
        if it.get("td_synnex_tier") == "direct":
            direct += 1
        days = it.get("days_to_expiry")
        if isinstance(days, int) and days >= 0:
            for n in WINDOWS:
                if days <= n:
                    by_window[str(n)] += 1
    return {
        "total": len(items),
        "total_obligation": round(obligation, 2),
        "by_office": by_office,
        "by_window": by_window,
        "td_synnex_direct_count": direct,
    }


def get_recompete(award_id: str, now: Optional[datetime] = None) -> dict:
    key = (award_id or "").strip()
    if not key or len(key) > 128:
        raise RecompeteError(404, "No re-compete with that award id.")
    today = business_today(now)
    with engine.connect() as conn:
        rows = conn.execute(
            select(recompetes).where(or_(
                func.upper(recompetes.c.award_id) == key.upper(),
                recompetes.c.generated_internal_id == key,
            )).order_by(recompetes.c.last_seen_at.desc(), recompetes.c.id.desc())
        ).all()
    if not rows:
        raise RecompeteError(404, f"No re-compete with award id {key}.")
    return label(_item(rows[0], today), UNTRUSTED)


def latest_status(now: Optional[datetime] = None) -> dict:
    today = business_today(now)
    with engine.connect() as conn:
        run = conn.execute(
            select(recompete_sync_runs).order_by(recompete_sync_runs.c.id.desc()).limit(1)
        ).first()
        rows = conn.execute(select(
            recompetes.c.end_date, recompetes.c.td_synnex_tier, recompetes.c.award_amount,
        )).all()
    stored = len(rows)
    expiring_90 = 0
    direct = 0
    obligation = 0.0
    horizon = (today + timedelta(days=90)).isoformat()
    today_s = today.isoformat()
    for r in rows:
        if r.td_synnex_tier == "direct":
            direct += 1
        if r.award_amount is not None:
            obligation += float(r.award_amount)
        if r.end_date and today_s <= r.end_date <= horizon:
            expiring_90 += 1
    latest = None
    if run:
        detail = {}
        if run.detail_json:
            try:
                detail = json.loads(run.detail_json)
            except ValueError:
                detail = {}
        latest = _public_run({
            "id": run.id,
            "started_at": run.started_at,
            "finished_at": run.finished_at,
            "status": run.status,
            "window_start": run.window_start,
            "window_end": run.window_end,
            "fetched_count": run.fetched_count,
            "filtered_dla_count": run.filtered_dla_count,
            "upserted_count": run.upserted_count,
            "error": run.error,
            "detail": detail if isinstance(detail, dict) else {},
        })
    return {
        "latest": latest,
        "counts": {
            "stored": stored,
            "expiring_90d": expiring_90,
            "td_synnex_direct": direct,
            "total_obligation": round(obligation, 2),
        },
        "as_of": today.isoformat(),
    }
