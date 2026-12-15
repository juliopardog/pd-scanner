"""Award intelligence for federal notices, on top of the award history (awards.py).

For each federal notice the award lookup (`awards.refresh`) adds `result["intel"]`:

1. **Likely incumbent & prior awards.** Candidates come only from real awards
   USAspending returned for this notice (cited predecessor contracts, this buying
   office's awards, same agency + PSC awards, same kind of work). Each carries a
   confidence and a plain reason built from the evidence that matched:

   - HIGH   the notice cites that contract number as the current / previous
            contract; or USAspending lists the award under this notice's
            solicitation number; or the same buying office (office code), same
            NAICS, still running and the description shares 3+ title keywords.
   - MEDIUM same agency (or office) + same NAICS + same PSC + 2+ shared title keywords.
   - LOW    a weaker tie: 1+ shared title keyword plus at least one of
            office / agency / NAICS / PSC.

   No candidate -> "no incumbent found". Nothing is ever guessed or made up; a
   missing field stays null. The top few candidates (max_incumbents, default 3)
   get the award's detail page (GET /api/v2/awards/<generated id>/): recipient
   and UEI, obligated, base + all options, start / current end / potential end,
   extent competed, set-aside, number of offers.
2. **Top recipients** for the notice's NAICS + agency over the last 3 fiscal years
   (spending_by_category/recipient). SDVOSB / VOSB / small flags come only from
   USAspending's recipient-type filters on the same scope: true = USAspending
   flags their awards here that way; false = the filtered list was complete and
   they are not in it (for small: only in the other-than-small list); otherwise
   null (unknown). Never guessed.
3. **Recompete watch.** Awards under Pardo's NAICS (profile) whose potential end
   date is 6-18 months out (configurable). From incumbent candidates' details and
   a small per-NAICS sweep each cycle. Missing potential end date -> not flagged.
4. **Subcontracting / teaming.** Subawards of the incumbent candidates
   (POST /api/v2/subawards/) and, for NAICS + agency + 3 FYs, primes that
   subcontract and their subs (spending_by_award, spending_level=subawards),
   grouped by prime. Subaward data is self-reported by primes (FSRS) and can be
   incomplete.

USAspending covers federal awards only: state / local leads (GPR, and hand-entered
or imported leads without a federal contract number) are "not applicable" and
cost no request. Everything is cached (award_details, usaspending_cache) for
cache_days, goes through the polite rate-limited client (awards.Usa), and never
writes to a lead: no opportunity, score, label or status is touched here.
"""
from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

import httpx
from sqlalchemy import insert, select, update

from . import awards
from .awards import CONTRACTS, SITE, BudgetExhausted, Usa, agency_name, office_code, words
from .db import as_utc, award_details, award_lookups, engine, opportunities, usaspending_cache, utcnow
from .leads import LEAD_SOURCES

INTEL_VERSION = 1
NOT_APPLICABLE = "not applicable"
NO_INCUMBENT = "no incumbent found"
FSRS_NOTE = ("Subaward data is self-reported by prime contractors (FSRS) and is often incomplete; "
             "no subaward listed does not mean the prime does not subcontract.")
CONF_RANK = {"HIGH": 3, "MEDIUM": 2, "LOW": 1}
RECIPIENT_TYPES = {
    "sdvosb": "service_disabled_veteran_owned_business",
    "vosb": "veteran_owned_business",
    "small": "small_business",
    "other_than_small": "other_than_small_business",
}
SUB_FIELDS = ["Sub-Award ID", "Sub-Awardee Name", "Sub-Award Amount", "Sub-Award Date", "Sub-Award Description",
              "Prime Award ID", "Prime Recipient Name", "prime_award_generated_internal_id",
              "Sub-Recipient UEI", "Prime Award Recipient UEI"]
LOCAL_AGENCY = re.compile(r"\b(county|city of|town of|village of|state of|school|board of education|"
                          r"municipal|township|parish|borough|authority of the city)\b", re.I)

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "cache_days": awards.REFRESH_DAYS,              # TTL of lookups, award details and scope answers
    "max_requests_per_cycle": awards.MAX_REQUESTS_PER_CYCLE,
    "request_spacing_seconds": awards.SPACING_SECONDS,
    "max_retries": awards.MAX_RETRIES,
    "max_incumbents": 3,                            # candidates that get the award detail page
    "fiscal_years": 3,
    "top_recipients": 10,
    "recompete_watch": {"enabled": True, "min_months": 6, "max_months": 18, "naics": None,
                        "sweep_pages": 3, "max_details_per_cycle": 15},
    "subawards": {"enabled": True, "per_award_limit": 10, "search_limit": 100, "max_primes": 10,
                  "max_subs_per_prime": 8},
}


# ------------------------------------------------------------------ config

def config(profile: Optional[dict]) -> dict:
    """The profile's award_intel block merged over DEFAULTS (always a dict)."""
    raw = (profile or {}).get("award_intel")
    raw = raw if isinstance(raw, dict) else {}
    cfg = {**DEFAULTS, **{k: v for k, v in raw.items() if k not in ("recompete_watch", "subawards")}}
    for k in ("recompete_watch", "subawards"):
        cfg[k] = {**DEFAULTS[k], **(raw.get(k) if isinstance(raw.get(k), dict) else {})}
    return cfg


def profile_config(profiles: Optional[dict] = None) -> tuple[dict, dict]:
    """(first profile, its award_intel config). The profile with an award_intel block wins."""
    if profiles is None:
        from .config import load_profiles
        profiles = load_profiles()
    prof = next((p for p in profiles.values() if isinstance(p.get("award_intel"), dict)),
                next(iter(profiles.values()), {}))
    return prof, config(prof)


def pardo_naics(profile: Optional[dict], cfg: Optional[dict] = None) -> list[str]:
    """Pardo's NAICS codes, read from the profile: award_intel.recompete_watch.naics
    when given, else the NAICS plan (intake.naics_lanes), else the tracks' 6-digit
    NAICS; minus intake.excluded_naics."""
    profile = profile or {}
    cfg = cfg or config(profile)
    explicit = (cfg.get("recompete_watch") or {}).get("naics")
    intake = profile.get("intake") if isinstance(profile.get("intake"), dict) else {}
    if explicit:
        codes = [str(c) for c in explicit]
    elif isinstance(intake.get("naics_lanes"), dict) and intake["naics_lanes"]:
        codes = [str(c) for c in intake["naics_lanes"]]
    else:
        codes = [str(c) for t in (profile.get("tracks") or {}).values() if isinstance(t, dict)
                 for c in (t.get("naics") or {})]
    excluded = {str(c) for c in (intake.get("excluded_naics") or [])}
    return sorted({c for c in codes if re.fullmatch(r"\d{6}", c) and c not in excluded})


# ------------------------------------------------------------------ applicability

def applicability(opp: dict) -> tuple[bool, str]:
    """(federal?, why). USAspending only covers federal awards."""
    src = (opp.get("source") or "").strip()
    if src == "gpr":
        return False, "state/local source (Georgia Procurement Registry): USAspending covers federal awards only"
    if src in LEAD_SOURCES:
        dept = opp.get("department") or ""
        if LOCAL_AGENCY.search(dept):
            return False, f"state/local buyer ({dept}): USAspending covers federal awards only"
        if not office_code(opp.get("solicitation_number")):
            return False, (f"{src} lead without a federal contract number: "
                           "USAspending covers federal awards only")
    return True, "federal notice (SAM.gov)" if src not in LEAD_SOURCES else "federal contract number"


# ------------------------------------------------------------------ dates

def add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + int(months), 12)
    y, m = d.year + y, m + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def window(today: date, cfg: dict) -> dict:
    rw = cfg.get("recompete_watch") or {}
    lo, hi = int(rw.get("min_months", 6)), int(rw.get("max_months", 18))
    return {"min_months": lo, "max_months": hi, "start": add_months(today, lo).isoformat(),
            "end": add_months(today, hi).isoformat()}


def recompete_status(potential_end: Optional[str], naics: Optional[str], today: date, cfg: dict,
                     pardo: list[str]) -> dict:
    """Is this award a recompete to watch? in_window is None when the potential end
    date is unknown (never guessed)."""
    w = window(today, cfg)
    pe = _day(potential_end)
    in_window = None if pe is None else (w["start"] <= pe.isoformat() <= w["end"])
    ours = bool(naics) and naics in pardo
    months = None
    if pe is not None:
        months = round((pe - today).days / 30.44, 1)
    return {"flag": bool(in_window) and ours, "in_window": in_window, "pardo_naics": ours,
            "potential_end_date": pe.isoformat() if pe else None, "months_out": months,
            "window": w,
            "why": ("potential end date unknown" if pe is None else
                    f"potential end {pe.isoformat()} is {months} months out "
                    f"({'inside' if in_window else 'outside'} the {w['min_months']}-{w['max_months']} month window)"
                    + ("" if ours else f"; NAICS {naics or '?'} is not one of Pardo's"))}


def fiscal_years(today: date, n: int) -> dict:
    """The current federal fiscal year and the n-1 before it (FY starts Oct 1)."""
    fy = today.year + 1 if today.month >= 10 else today.year
    first = fy - n + 1
    return {"start_date": date(first - 1, 10, 1).isoformat(), "end_date": today.isoformat(),
            "label": f"FY{first}–FY{fy} (FY{fy} to date)", "fy_from": first, "fy_to": fy}


def _day(v) -> Optional[date]:
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def _iso(v) -> Optional[str]:
    d = _day(v)
    return d.isoformat() if d else None


def _num(v) -> Optional[float]:
    try:
        return float(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


def _int(v) -> Optional[int]:
    try:
        return int(float(v)) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


def _norm(s: Optional[str]) -> str:
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def award_url(gid: Optional[str]) -> Optional[str]:
    return f"{SITE}/award/{gid}" if gid else None


def _gid(a: dict) -> Optional[str]:
    """The generated award id of a search row (older stored rows only have the url)."""
    if a.get("generated_id"):
        return a["generated_id"]
    u = a.get("url") or ""
    return u.rsplit("/award/", 1)[1] if "/award/" in u else None


# ------------------------------------------------------------------ award detail parsing

def parse_detail(d: Optional[dict]) -> dict:
    """GET /api/v2/awards/<id>/ -> the fields we show. Any missing field -> None."""
    d = d if isinstance(d, dict) else {}
    rec = d.get("recipient") if isinstance(d.get("recipient"), dict) else {}
    pop = d.get("period_of_performance") if isinstance(d.get("period_of_performance"), dict) else {}
    tx = d.get("latest_transaction_contract_data")
    tx = tx if isinstance(tx, dict) else {}
    aw = d.get("awarding_agency") if isinstance(d.get("awarding_agency"), dict) else {}
    top = aw.get("toptier_agency") if isinstance(aw.get("toptier_agency"), dict) else {}
    sub = aw.get("subtier_agency") if isinstance(aw.get("subtier_agency"), dict) else {}
    cats = rec.get("business_categories") if isinstance(rec.get("business_categories"), list) else None
    gid = d.get("generated_unique_award_id")
    nh = d.get("naics_hierarchy") if isinstance(d.get("naics_hierarchy"), dict) else {}
    naics = tx.get("naics") or ((nh.get("base_code") or {}) if isinstance(nh.get("base_code"), dict) else {}).get("code")
    potential = d.get("base_and_all_options")
    if potential is None:
        potential = d.get("base_and_all_options_value")
    return {
        "generated_id": gid,
        "award_id": d.get("piid") or d.get("fain") or d.get("uri"),
        "url": award_url(gid),
        "recipient_name": rec.get("recipient_name"),
        "recipient_uei": rec.get("recipient_uei"),
        "parent_name": rec.get("parent_recipient_name"),
        "obligated": _num(d.get("total_obligation")),
        "potential_total_value": _num(potential),
        "start_date": _iso(pop.get("start_date")) or _iso(d.get("date_signed")),
        "end_date": _iso(pop.get("end_date")),
        "potential_end_date": _iso(pop.get("potential_end_date")),
        "extent_competed": tx.get("extent_competed_description"),
        "set_aside": tx.get("type_set_aside_description"),
        "number_of_offers": _int(tx.get("number_of_offers_received")),
        "solicitation_identifier": tx.get("solicitation_identifier"),
        "naics": str(naics) if naics else None,
        "psc": tx.get("product_or_service_code"),
        "description": (d.get("description") or "")[:400] or None,
        "awarding_agency": top.get("name"),
        "awarding_sub_agency": sub.get("name"),
        "awarding_office": aw.get("office_agency_name"),
        "subaward_count": _int(d.get("subaward_count")),
        "subaward_total": _num(d.get("total_subaward_amount")),
        "business_categories": cats,
        "flags": category_flags(cats),
    }


def category_flags(cats: Optional[list]) -> dict:
    """SDVOSB / VOSB / small from the award's recipient business categories.
    True only when the category is listed; small False only for 'Not Designated a
    Small Business'; everything else None (unknown)."""
    if not cats:
        return {"sdvosb": None, "vosb": None, "small": None}
    c = {str(x).strip().lower() for x in cats}
    small = True if "small business" in c else False if "not designated a small business" in c else None
    return {"sdvosb": True if "service disabled veteran owned business" in c else None,
            "vosb": True if ("veteran owned business" in c or "service disabled veteran owned business" in c) else None,
            "small": small}


# ------------------------------------------------------------------ incumbent matching (pure)

def _current(a: dict, today: date) -> bool:
    end = _day(a.get("end"))
    return bool(end and today - timedelta(days=180) <= end <= today + timedelta(days=540))


def match_incumbents(opp: dict, base: Optional[dict], today: date) -> list[dict]:
    """Rank the awards in a stored lookup as possible incumbents. Every returned
    candidate is a real award from `base` with a confidence and the reason."""
    base = base or {}
    naics = (opp.get("naics") or "").strip()
    psc = (opp.get("psc") or "").strip().upper()
    code = office_code(opp.get("solicitation_number"))
    tw = words(opp.get("title"))
    agencies = {x.lower() for x in (agency_name(opp.get("subtier")), agency_name(opp.get("department"))) if x}
    pre = base.get("predecessors") or {}
    cited = {_norm(p) for p in (pre.get("cited") or [])}
    pools: list[tuple[str, list]] = [("predecessors", pre.get("awards") or [])]
    for key in ("office", "office_psc", "agency_psc", "similar"):
        pools.append((key, (base.get(key) or {}).get("awards") or []))
    seen: dict[str, dict] = {}
    for pool, rows in pools:
        for a in rows:
            if not isinstance(a, dict) or not a.get("award_id"):
                continue
            key = _norm(a["award_id"])
            if key in seen:
                seen[key]["pools"].append(pool)
                continue
            seen[key] = {"award": a, "pools": [pool]}
    out: list[dict] = []
    for key, s in seen.items():
        a = s["award"]
        end = _day(a.get("end"))
        if key not in cited and end and end < today - timedelta(days=365):
            continue                      # ended over a year ago: a prior award, not an incumbent
        shared = sorted(tw & words(a.get("description")))
        same_office = bool(code) and key.startswith(code)
        same_naics = bool(naics) and (a.get("naics") or "") == naics
        same_psc = bool(psc) and (a.get("psc") or "").upper() == psc
        same_agency = (a.get("agency") or "").lower() in agencies if agencies else False
        current = _current(a, today)
        ev = []
        if same_office:
            ev.append(f"same buying office {code}")
        elif same_agency:
            ev.append(f"same agency ({a.get('agency')})")
        if same_naics:
            ev.append(f"same NAICS {naics}")
        if same_psc:
            ev.append(f"same PSC {psc}")
        if shared:
            ev.append("description shares " + ", ".join(shared[:6]))
        if end:
            ev.append(f"{'ends' if end >= today else 'ended'} {end.isoformat()}")
        conf = None
        if key in cited:
            conf = "HIGH"
            ev.insert(0, f"the notice cites contract {a['award_id']} as the current/previous contract")
        elif same_office and same_naics and current and len(shared) >= 3:
            conf = "HIGH"
        elif (same_agency or same_office) and same_naics and same_psc and len(shared) >= 2:
            conf = "MEDIUM"
        elif shared and (same_office or same_agency or same_naics or same_psc):
            conf = "LOW"
        if not conf:
            continue
        out.append({**{k: a.get(k) for k in ("award_id", "recipient", "recipient_url", "amount", "start", "end",
                                               "agency", "naics", "psc", "description", "state", "url", "uei")},
                    "generated_id": _gid(a), "confidence": conf, "reason": "; ".join(ev),
                    "shared_words": shared, "pools": s["pools"]})
    out.sort(key=lambda c: (CONF_RANK[c["confidence"]], len(c["shared_words"]), c.get("end") or ""), reverse=True)
    return out


def upgrade_by_solicitation(c: dict, detail: dict, solicitation_number: Optional[str]) -> None:
    """USAspending lists the award under this notice's own solicitation number -> HIGH."""
    sid, own = _norm(detail.get("solicitation_identifier")), _norm(solicitation_number)
    if sid and own and sid == own:
        c["confidence"] = "HIGH"
        c["reason"] = f"USAspending lists this award under solicitation {solicitation_number}; " + c["reason"]


# ------------------------------------------------------------------ cache helpers

def _fresh(fetched_at, cfg: dict, now: datetime, error: Optional[str] = None) -> bool:
    if not fetched_at:
        return False
    age = now - as_utc(fetched_at)
    if error:
        return age < timedelta(hours=awards.RETRY_ERROR_HOURS)
    return age < timedelta(days=float(cfg.get("cache_days") or awards.REFRESH_DAYS))


def _cache_get(key: str, cfg: dict, now: datetime) -> Optional[dict]:
    with engine.connect() as conn:
        r = conn.execute(select(usaspending_cache).where(usaspending_cache.c.key == key)).first()
    if r and not r.error and _fresh(r.fetched_at, cfg, now):
        return r.result
    return None


def _cache_put(key: str, kind: str, result: Optional[dict], error: Optional[str], requests: int) -> None:
    values = {"kind": kind, "result": result, "error": error, "requests": requests, "fetched_at": utcnow()}
    with engine.begin() as conn:
        if conn.execute(select(usaspending_cache.c.key).where(usaspending_cache.c.key == key)).first():
            conn.execute(update(usaspending_cache).where(usaspending_cache.c.key == key).values(**values))
        else:
            conn.execute(insert(usaspending_cache).values(key=key, **values))


def _scoped(key: str, kind: str, cfg: dict, now: datetime, usa: Usa, fetch) -> dict:
    """A scope answer from the cache (no request) or fetched and stored."""
    hit = _cache_get(key, cfg, now)
    if hit is not None:
        return {**hit, "cached": True}
    before = usa.requests
    try:
        res = fetch()
    except BudgetExhausted:
        raise
    except Exception as e:
        _cache_put(key, kind, None, f"{type(e).__name__}: {e}"[:500], usa.requests - before)
        raise
    _cache_put(key, kind, res, None, usa.requests - before)
    return {**res, "cached": False}


def _upsert_detail(gid: str, values: dict) -> None:
    with engine.begin() as conn:
        if conn.execute(select(award_details.c.generated_id).where(award_details.c.generated_id == gid)).first():
            conn.execute(update(award_details).where(award_details.c.generated_id == gid).values(**values))
        else:
            conn.execute(insert(award_details).values(generated_id=gid, **values))


def detail(usa: Usa, gid: str, cfg: dict, now: datetime, origin: str = "incumbent") -> dict:
    """One award's parsed detail: cached for cache_days, else GET /awards/<gid>/."""
    with engine.connect() as conn:
        r = conn.execute(select(award_details.c.detail, award_details.c.error, award_details.c.fetched_at,
                                award_details.c.origin)
                         .where(award_details.c.generated_id == gid)).first()
    if r and r.detail and not r.error and _fresh(r.fetched_at, cfg, now):
        if origin == "incumbent" and r.origin != "incumbent":
            _upsert_detail(gid, {"origin": "incumbent"})
        return {**r.detail, "cached": True}
    try:
        d = parse_detail(usa.get(f"/awards/{gid}/"))
    except BudgetExhausted:
        raise
    except Exception as e:
        _upsert_detail(gid, {"error": f"{type(e).__name__}: {e}"[:500], "fetched_at": utcnow(),
                             "origin": (r.origin if r and r.origin == "incumbent" else origin)})
        raise
    d["generated_id"] = d.get("generated_id") or gid
    d["url"] = d.get("url") or award_url(gid)
    _upsert_detail(gid, {"award_id": (d.get("award_id") or "")[:64] or None, "naics": (d.get("naics") or "")[:8] or None,
                         "psc": (d.get("psc") or "")[:8] or None,
                         "recipient_name": (d.get("recipient_name") or "")[:255] or None,
                         "recipient_uei": (d.get("recipient_uei") or "")[:32] or None,
                         "potential_end_date": d.get("potential_end_date"), "detail": d, "error": None,
                         "fetched_at": utcnow(),
                         "origin": "incumbent" if origin == "incumbent" or (r and r.origin == "incumbent") else origin})
    return {**d, "cached": False}


# ------------------------------------------------------------------ subawards

def parse_subaward(r: dict) -> dict:
    """One row of POST /api/v2/subawards/ (that endpoint has no UEI -> null)."""
    return {"sub_award_id": r.get("subaward_number"), "name": r.get("recipient_name"),
            "uei": r.get("recipient_uei") or r.get("sub_awardee_or_recipient_uei") or None,
            "amount": _num(r.get("amount")), "action_date": _iso(r.get("action_date")), "description": (r.get("description") or "")[:300] or None}


def award_subawards(usa: Usa, gid: str, det: Optional[dict], cfg: dict, now: datetime) -> dict:
    """Subawards of one prime award, cached on its award_details row."""
    with engine.connect() as conn:
        r = conn.execute(select(award_details.c.subawards, award_details.c.subawards_error,
                                award_details.c.subawards_fetched_at)
                         .where(award_details.c.generated_id == gid)).first()
    if r and r.subawards is not None and not r.subawards_error and _fresh(r.subawards_fetched_at, cfg, now):
        return {**r.subawards, "cached": True}
    if det and det.get("subaward_count") == 0:
        res = {"status": "none found", "count": 0, "items": [],
               "why": "USAspending reports 0 subawards for this award"}
    else:
        limit = int((cfg.get("subawards") or {}).get("per_award_limit") or 10)
        try:
            body = usa.post("/subawards/", {"award_id": gid, "limit": limit, "page": 1, "sort": "amount",
                                            "order": "desc"})
        except BudgetExhausted:
            raise
        except Exception as e:
            if r is not None:
                _upsert_detail(gid, {"subawards_error": f"{type(e).__name__}: {e}"[:500],
                                     "subawards_fetched_at": utcnow()})
            raise
        items = [parse_subaward(x) for x in (body.get("results") or []) if isinstance(x, dict)]
        items = [i for i in items if i["name"] or i["sub_award_id"]]
        more = bool((body.get("page_metadata") or {}).get("hasNext"))
        res = {"status": "found" if items else "none found", "count": len(items), "more": more, "items": items}
    if r is not None:
        _upsert_detail(gid, {"subawards": res, "subawards_error": None, "subawards_fetched_at": utcnow()})
    return {**res, "cached": False}


def group_by_prime(rows: list[dict], max_primes: int = 10, max_subs: int = 8) -> list[dict]:
    """spending_by_award (subawards) rows -> primes, each with its subs."""
    primes: dict[str, dict] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        pgid = r.get("prime_award_generated_internal_id")
        pid, pname = r.get("Prime Award ID"), r.get("Prime Recipient Name")
        sname = r.get("Sub-Awardee Name")
        if not (pgid or pid) or not sname:
            continue
        key = pgid or _norm(pid)
        p = primes.setdefault(key, {
            "prime_name": pname, "prime_uei": r.get("Prime Award Recipient UEI") or None,
            "prime_award_id": pid, "prime_generated_id": pgid, "url": award_url(pgid),
            "sub_total": 0.0, "sub_count": 0, "subs": []})
        amt = _num(r.get("Sub-Award Amount"))
        p["sub_total"] += amt or 0.0
        p["sub_count"] += 1
        p["subs"].append({"name": sname, "uei": r.get("Sub-Recipient UEI") or r.get("sub_awardee_or_recipient_uei") or None,
                          "amount": amt, "action_date": _iso(r.get("Sub-Award Date")),
                          "sub_award_id": r.get("Sub-Award ID"),
                          "description": (r.get("Sub-Award Description") or "")[:200] or None})
    out = sorted(primes.values(), key=lambda p: p["sub_total"], reverse=True)[:max_primes]
    for p in out:
        p["sub_total"] = round(p["sub_total"], 2)
        p["subs"].sort(key=lambda s: s["amount"] or 0, reverse=True)
        p["subs_shown"] = min(len(p["subs"]), max_subs)
        p["subs"] = p["subs"][:max_subs]
    return out


def subaward_search(usa: Usa, filters: dict, limit: int) -> dict:
    """spending_by_award at the subaward level. The current API takes
    spending_level="subawards"; older deployments took "subawards": true."""
    body = {"filters": {"award_type_codes": CONTRACTS, **filters}, "fields": SUB_FIELDS,
            "sort": "Sub-Award Amount", "order": "desc", "limit": limit, "page": 1}
    try:
        return usa.post("/search/spending_by_award/", {**body, "spending_level": "subawards"})
    except httpx.HTTPStatusError as e:
        if e.response is None or e.response.status_code not in (400, 422):
            raise
        return usa.post("/search/spending_by_award/", {**body, "subawards": True})


# ------------------------------------------------------------------ top recipients

def _rkeys(r: dict) -> set[str]:
    return {k for k in (r.get("recipient_id") and f"id:{r['recipient_id']}", r.get("uei") and f"uei:{r['uei']}",
                        r.get("name") and f"name:{_norm(r['name'])}") if k}


FLAG_LIST_LIMIT = 100   # rows per recipient-type flag list (one page)


def top_recipients(usa: Usa, filters: dict, limit: int) -> dict:
    """Top recipients in a scope plus SDVOSB / VOSB / small flags from USAspending's
    recipient-type filters on the same scope. Unknown stays None."""
    base = {"award_type_codes": CONTRACTS, **filters}
    res = usa.post("/search/spending_by_category/recipient/", {"filters": base, "limit": limit, "page": 1})
    top = [r for r in (res.get("results") or []) if isinstance(r, dict)]
    if not top:
        return {"status": "none found", "items": [], "flag_lists": {}}
    lists: dict[str, dict] = {}
    for flag, rtype in RECIPIENT_TYPES.items():
        b = usa.post("/search/spending_by_category/recipient/",
                     {"filters": {**base, "recipient_type_names": [rtype]}, "limit": FLAG_LIST_LIMIT, "page": 1})
        rows = b.get("results") or []
        keys: set[str] = set()
        for r in rows:
            if isinstance(r, dict):
                keys |= _rkeys(r)
        # hasNext is not reliable at the limit (live: 100 rows back with hasNext=False),
        # so a full page is never treated as the complete list.
        has_next = bool((b.get("page_metadata") or {}).get("hasNext"))
        lists[flag] = {"keys": keys, "complete": not has_next and len(rows) < FLAG_LIST_LIMIT}
    items = []
    for r in top:
        k = _rkeys(r)
        flags, basis = {}, {}
        for flag in ("sdvosb", "vosb"):
            L = lists[flag]
            flags[flag] = True if k & L["keys"] else (False if L["complete"] else None)
            basis[flag] = ("USAspending flags their awards here as " + RECIPIENT_TYPES[flag] if flags[flag]
                           else "not in USAspending's complete filtered list for this scope" if flags[flag] is False
                           else "unknown (filtered list incomplete)")
        sm, ots = bool(k & lists["small"]["keys"]), bool(k & lists["other_than_small"]["keys"])
        # "Only one kind" needs the other list to be complete; a truncated list
        # can't show the recipient isn't on it.
        sm_only = sm and not ots and lists["other_than_small"]["complete"]
        ots_only = ots and not sm and lists["small"]["complete"]
        flags["small"] = True if sm_only else False if ots_only else None
        basis["small"] = ("small-business awards only" if flags["small"] else
                          "other-than-small awards only" if flags["small"] is False else
                          "mixed small / other-than-small awards" if sm and ots else
                          "unknown (filtered list incomplete)" if sm or ots else "unknown")
        rid = r.get("recipient_id")
        items.append({"name": r.get("name"), "uei": r.get("uei") or None, "amount": _num(r.get("amount")),
                      "recipient_id": rid, "url": f"{SITE}/recipient/{rid}/latest" if rid else None,
                      **flags, "flag_basis": basis})
    return {"status": "found", "items": items,
            "flag_lists": {f: {"complete": L["complete"], "size": len(L["keys"])} for f, L in lists.items()}}


# ------------------------------------------------------------------ per-notice intel

def _agency_filter(usa: Usa, opp: dict, base: dict) -> Optional[dict]:
    ag = base.get("agency_filter")
    if ag:
        return ag
    for f in ((base.get("similar") or {}).get("filters") or {}).get("agencies") or []:
        return f
    return usa.agency_filter(opp.get("department"), opp.get("subtier"))


def build(opp: dict, base: dict, usa: Usa, cfg: dict, pardo: list[str], today: Optional[date] = None,
          now: Optional[datetime] = None) -> dict:
    """result["intel"] for one federal notice. Each part fails on its own (status
    "error" + message); nothing here raises except BudgetExhausted handling, which
    marks the remaining parts "skipped"."""
    now = now or datetime.now(timezone.utc)
    today = today or now.date()
    naics = (opp.get("naics") or "").strip()
    fy = fiscal_years(today, int(cfg.get("fiscal_years") or 3))
    intel: dict = {"version": INTEL_VERSION, "status": "ok", "applicable": True, "built_at": now.isoformat(),
                   "fiscal_years": fy, "recompete_window": window(today, cfg), "pardo_naics": pardo,
                   "incumbent": None, "top_recipients": None, "subcontracting": None, "recompete_watch": False}
    budget_hit = False

    # 1. likely incumbent
    try:
        cands = match_incumbents(opp, base, today)[: int(cfg.get("max_incumbents") or 3)]
        for c in cands:
            c["detail"], c["detail_error"] = None, None
            gid = c.get("generated_id")
            if gid and not budget_hit:
                try:
                    c["detail"] = detail(usa, gid, cfg, now, "incumbent")
                    upgrade_by_solicitation(c, c["detail"], opp.get("solicitation_number"))
                except BudgetExhausted as e:
                    budget_hit, c["detail_error"] = True, str(e)
                except Exception as e:
                    c["detail_error"] = f"{type(e).__name__}: {e}"[:300]
            d = c["detail"] or {}
            c["recipient_uei"] = d.get("recipient_uei") or c.get("uei")
            c["recompete"] = recompete_status(d.get("potential_end_date"), d.get("naics") or c.get("naics"),
                                              today, cfg, pardo)
        cands.sort(key=lambda c: CONF_RANK[c["confidence"]], reverse=True)
        intel["incumbent"] = ({"status": "found", "candidates": cands} if cands else
                              {"status": "none", "message": NO_INCUMBENT, "candidates": []})
        intel["recompete_watch"] = any(c["recompete"]["flag"] for c in cands)
    except Exception as e:
        intel["incumbent"] = {"status": "error", "error": f"{type(e).__name__}: {e}"[:300], "candidates": []}

    # 2./4. scope parts need the agency filter (one or two requests at most)
    ag, ag_error = None, None
    if not budget_hit:
        try:
            ag = _agency_filter(usa, opp, base)
        except BudgetExhausted as e:
            budget_hit, ag_error = True, str(e)
        except Exception as e:
            ag_error = f"{type(e).__name__}: {e}"[:300]
    scope_filters = {"naics_codes": [naics], "time_period": [{"start_date": fy["start_date"],
                                                              "end_date": fy["end_date"]}]}
    if ag:
        scope_filters["agencies"] = [ag]
    scope = {"naics": naics, "agency": ag.get("name") if ag else None, "agency_tier": ag.get("tier") if ag else None,
             "fiscal_years": fy["label"], "agency_note": (None if ag else
                                                          f"agency not matched in USAspending ({ag_error or 'no match'}); nationwide")}
    akey = f"{ag['tier']}:{ag['name']}" if ag else "all"

    def part(name: str, key: str, kind: str, fetch) -> dict:
        nonlocal budget_hit
        if budget_hit:
            return {"status": "skipped", "error": "USAspending request cap reached this cycle", **scope}
        try:
            return {**_scoped(key, kind, cfg, now, usa, fetch), **scope}
        except BudgetExhausted as e:
            budget_hit = True
            return {"status": "skipped", "error": str(e), **scope}
        except Exception as e:
            return {"status": "error", "error": f"{type(e).__name__}: {e}"[:300], **scope}

    if not naics:
        intel["top_recipients"] = {"status": "error", "error": "the notice has no NAICS code"}
    else:
        n = int(cfg.get("top_recipients") or 10)
        intel["top_recipients"] = part("top_recipients", f"recipients:{naics}:{akey}:{fy['start_date']}",
                                       "recipients", lambda: top_recipients(usa, scope_filters, n))

    # 4. subcontracting / teaming
    sc_cfg = cfg.get("subawards") or {}
    if sc_cfg.get("enabled", True):
        sub: dict = {"note": FSRS_NOTE, "incumbents": [], "scope": None}
        for c in (intel.get("incumbent") or {}).get("candidates") or []:
            gid = c.get("generated_id")
            entry = {"award_id": c.get("award_id"), "prime_name": c.get("recipient"), "url": c.get("url"),
                     "confidence": c.get("confidence"), "generated_id": gid}
            if not gid:
                entry.update(status="error", error="no USAspending award id", items=[])
            elif budget_hit:
                entry.update(status="skipped", error="USAspending request cap reached this cycle", items=[])
            else:
                try:
                    entry.update(award_subawards(usa, gid, c.get("detail"), cfg, now))
                except BudgetExhausted as e:
                    budget_hit = True
                    entry.update(status="skipped", error=str(e), items=[])
                except Exception as e:
                    entry.update(status="error", error=f"{type(e).__name__}: {e}"[:300], items=[])
            sub["incumbents"].append(entry)
        if naics:
            lim = int(sc_cfg.get("search_limit") or 100)
            mp, ms = int(sc_cfg.get("max_primes") or 10), int(sc_cfg.get("max_subs_per_prime") or 8)

            def fetch_scope():
                body = subaward_search(usa, scope_filters, lim)
                rows = [r for r in (body.get("results") or []) if isinstance(r, dict)]
                primes = group_by_prime(rows, mp, ms)
                return {"status": "found" if primes else "none found", "primes": primes,
                        "rows": len(rows), "more": bool((body.get("page_metadata") or {}).get("hasNext"))}
            sub["scope"] = part("subawards", f"subawards:{naics}:{akey}:{fy['start_date']}", "subawards", fetch_scope)
        found = any(e.get("status") == "found" for e in sub["incumbents"]) or \
            (sub["scope"] or {}).get("status") == "found"
        errs = [e for e in [*sub["incumbents"], sub["scope"] or {}] if e.get("status") in ("error", "skipped")]
        sub["status"] = "found" if found else ("error" if errs else "none found")
        intel["subcontracting"] = sub

    parts = [intel["incumbent"], intel["top_recipients"], intel["subcontracting"]]
    # A failure inside a part that still found something (one incumbent's detail,
    # one subaward lookup) keeps what was found but marks the whole lookup partial,
    # so it is retried after 12 hours instead of cached for days.
    inner = [c.get("detail_error") for c in (intel["incumbent"] or {}).get("candidates") or []]
    sub_ = intel["subcontracting"] or {}
    inner += [e.get("status") in ("error", "skipped") for e in [*(sub_.get("incumbents") or []),
                                                                 sub_.get("scope") or {}]]
    if any((p or {}).get("status") == "skipped" for p in parts) or budget_hit:
        intel["status"] = "partial"
    elif any((p or {}).get("status") == "error" for p in parts):
        intel["status"] = "error"
    elif any(inner):
        intel["status"] = "partial"
    return intel


def needs_retry(result: Optional[dict]) -> bool:
    """A stored lookup whose intel is older, failed or was cut short. (A current
    lookup without intel was made while award_intel was disabled; the schema
    rule in awards.candidates re-looks up results from before award intel.)"""
    intel = (result or {}).get("intel") if isinstance(result, dict) else None
    if not isinstance(intel, dict):
        return False
    return (intel.get("version") or 0) < INTEL_VERSION or intel.get("status") in ("error", "partial")


# ------------------------------------------------------------------ recompete sweep

def sweep(usa: Usa, profile: dict, cfg: dict, today: Optional[date] = None, now: Optional[datetime] = None) -> dict:
    """Per Pardo NAICS: page through recent awards by end date (newest end first)
    and fetch the detail (potential end date) of those whose current end is
    between today and the window end. Cached per NAICS for cache_days."""
    now = now or datetime.now(timezone.utc)
    today = today or now.date()
    rw = cfg.get("recompete_watch") or {}
    stats = {"naics": 0, "cached": 0, "pages": 0, "candidates": 0, "details": 0, "errors": 0}
    if not rw.get("enabled", True):
        return {**stats, "disabled": True}
    w = window(today, cfg)
    fy = fiscal_years(today, int(cfg.get("fiscal_years") or 3))
    pages = max(1, int(rw.get("sweep_pages") or 3))
    md = rw.get("max_details_per_cycle")
    max_details = 15 if md is None else max(0, int(md))   # 0 means no detail requests
    todo: list[str] = []
    for naics in pardo_naics(profile, cfg):
        stats["naics"] += 1
        key = f"sweep:{naics}:{fy['start_date']}"

        def fetch(naics=naics):
            found, complete, n = [], False, 0
            for page in range(1, pages + 1):
                body = usa.post("/search/spending_by_award/", {
                    "filters": {"award_type_codes": CONTRACTS, "naics_codes": [naics],
                                "time_period": [{"start_date": fy["start_date"], "end_date": fy["end_date"]}]},
                    "fields": ["Award ID", "Recipient Name", "End Date", "generated_internal_id"],
                    "sort": "End Date", "order": "desc", "limit": 100, "page": page})
                n += 1
                rows = [r for r in (body.get("results") or []) if isinstance(r, dict)]
                for r in rows:
                    end = _day(r.get("End Date"))
                    if end and today <= end <= _day(w["end"]) and r.get("generated_internal_id"):
                        found.append(r["generated_internal_id"])
                ends = [e for e in (_day(r.get("End Date")) for r in rows) if e]
                if not rows or not (body.get("page_metadata") or {}).get("hasNext") or (ends and min(ends) < today):
                    complete = True
                    break
            return {"status": "ok", "candidates": found, "pages": n, "complete": complete,
                    "window_end": w["end"], "naics": naics}
        try:
            res = _scoped(key, "sweep", cfg, now, usa, fetch)
        except BudgetExhausted:
            stats["stopped"] = "USAspending request cap reached"
            break
        except Exception:
            stats["errors"] += 1
            continue
        if res.get("cached"):
            stats["cached"] += 1
        else:
            stats["pages"] += int(res.get("pages") or 0)
        todo += [g for g in res.get("candidates") or [] if g not in todo]
    stats["candidates"] = len(todo)
    for gid in todo:
        if stats["details"] >= max_details:
            stats["more"] = True
            break
        with engine.connect() as conn:
            r = conn.execute(select(award_details.c.fetched_at, award_details.c.error)
                             .where(award_details.c.generated_id == gid)).first()
        if r and _fresh(r.fetched_at, cfg, now, r.error):
            continue
        try:
            detail(usa, gid, cfg, now, "sweep")
            stats["details"] += 1
        except BudgetExhausted:
            stats["stopped"] = "USAspending request cap reached"
            break
        except Exception:
            stats["errors"] += 1
    return stats


# ------------------------------------------------------------------ read side (no network)

def notice_view(notice_id: str, opp: Optional[dict] = None, conn=None) -> dict:
    """What the API / UI / brief show for one notice: status + the stored intel.
    Read-only (pass `conn` to read inside a caller's transaction)."""
    if conn is None:
        with engine.connect() as c:
            return notice_view(notice_id, opp, c)
    if opp is None:
        o = conn.execute(select(opportunities.c.source, opportunities.c.department,
                                opportunities.c.solicitation_number)
                         .where(opportunities.c.notice_id == notice_id)).first()
        opp = dict(o._mapping) if o else {}
    fed, why = applicability(opp)
    if not fed:
        return {"status": NOT_APPLICABLE, "applicable": False, "reason": why}
    r = conn.execute(select(award_lookups.c.result, award_lookups.c.error, award_lookups.c.fetched_at)
                     .where(award_lookups.c.notice_id == notice_id)).first()
    if not r:
        return {"status": "not looked up", "applicable": True, "reason": why}
    if r.error and not r.result:
        return {"status": "error", "applicable": True, "error": r.error}
    intel = (r.result or {}).get("intel")
    if not isinstance(intel, dict):
        return {"status": "not looked up", "applicable": True, "reason": "award history stored before award intel"}
    return intel


def watch_list(profile: Optional[dict] = None, cfg: Optional[dict] = None, today: Optional[date] = None,
               naics: Optional[str] = None, limit: int = 200) -> dict:
    """Recompete watch: cached awards under Pardo's NAICS whose potential end date
    is inside the window, soonest first, with the notices that link to them."""
    if profile is None or cfg is None:
        profile, cfg = profile_config()
    today = today or datetime.now(timezone.utc).date()
    w = window(today, cfg)
    pardo = pardo_naics(profile, cfg)
    codes = [naics] if naics else pardo
    with engine.connect() as conn:
        rows = conn.execute(select(award_details)
                            .where(award_details.c.naics.in_(codes) if codes else award_details.c.naics.is_(None),
                                   award_details.c.potential_end_date >= w["start"],
                                   award_details.c.potential_end_date <= w["end"],
                                   award_details.c.error.is_(None))
                            .order_by(award_details.c.potential_end_date)).all()
        unknown = conn.execute(select(award_details.c.generated_id)
                               .where(award_details.c.naics.in_(codes) if codes else award_details.c.naics.is_(None),
                                      award_details.c.potential_end_date.is_(None),
                                      award_details.c.error.is_(None))).all()
        linked: dict[str, list] = {}
        looks = conn.execute(select(award_lookups.c.notice_id, award_lookups.c.result, opportunities.c.title)
                             .join(opportunities, opportunities.c.notice_id == award_lookups.c.notice_id)).all()
        sweeps = conn.execute(select(usaspending_cache.c.key, usaspending_cache.c.result, usaspending_cache.c.error,
                                     usaspending_cache.c.fetched_at)
                              .where(usaspending_cache.c.kind == "sweep")).all()
    for lk in looks:
        for c in (((lk.result or {}).get("intel") or {}).get("incumbent") or {}).get("candidates") or []:
            if c.get("generated_id"):
                linked.setdefault(c["generated_id"], []).append(
                    {"notice_id": lk.notice_id, "title": lk.title, "confidence": c.get("confidence"),
                     "reason": c.get("reason")})
    items = []
    for r in rows[:limit]:
        d = r.detail or {}
        rc = recompete_status(r.potential_end_date, r.naics, today, cfg, pardo)
        items.append({k: d.get(k) for k in (
            "award_id", "generated_id", "url", "recipient_name", "recipient_uei", "obligated",
            "potential_total_value", "start_date", "end_date", "potential_end_date", "extent_competed",
            "set_aside", "number_of_offers", "naics", "psc", "awarding_agency", "awarding_sub_agency",
            "awarding_office", "description", "flags")}
            | {"months_out": rc["months_out"], "why": rc["why"], "origin": r.origin,
               "fetched_at": as_utc(r.fetched_at).isoformat() if r.fetched_at else None,
               "notices": linked.get(r.generated_id, [])})
    return {"window": w, "pardo_naics": pardo, "naics": codes, "total": len(rows), "items": items,
            "unknown_potential_end": len(unknown),
            "sweeps": [{"key": s.key, "complete": (s.result or {}).get("complete"),
                        "candidates": len((s.result or {}).get("candidates") or []),
                        "error": s.error, "fetched_at": as_utc(s.fetched_at).isoformat() if s.fetched_at else None}
                       for s in sweeps],
            "note": "Potential end date = base + all options. Awards with no potential end date are never flagged."}


# ------------------------------------------------------------------ brief (compact, read-only)

def brief_block(intel: Optional[dict]) -> Optional[dict]:
    """Compact award intel for bots (BidSculper, Bid Writer, Partner Finder)."""
    if not isinstance(intel, dict):
        return None
    if intel.get("status") == NOT_APPLICABLE:
        return {"status": NOT_APPLICABLE, "reason": intel.get("reason")}
    if "incumbent" not in intel:
        return {"status": intel.get("status"), **({"error": intel["error"]} if intel.get("error") else {})}
    inc = intel.get("incumbent") or {}
    out: dict = {"status": intel.get("status"), "recompete_watch": bool(intel.get("recompete_watch"))}
    if inc.get("status") == "found":
        out["incumbent"] = []
        for c in inc.get("candidates") or []:
            d = c.get("detail") or {}
            rc = c.get("recompete") or {}
            out["incumbent"].append({k: v for k, v in {
                "name": d.get("recipient_name") or c.get("recipient"), "uei": c.get("recipient_uei"),
                "award_id": c.get("award_id"), "url": c.get("url"),
                "confidence": c.get("confidence"), "reason": c.get("reason"),
                "obligated": d.get("obligated") if d else c.get("amount"),
                "potential_total_value": d.get("potential_total_value"),
                "end_date": d.get("end_date") or c.get("end"), "potential_end_date": d.get("potential_end_date"),
                "extent_competed": d.get("extent_competed"), "set_aside": d.get("set_aside"),
                "offers": d.get("number_of_offers"), "recompete": rc.get("flag") or None,
            }.items() if v is not None})
    elif inc.get("status") == "none":
        out["incumbent"] = NO_INCUMBENT
    else:
        out["incumbent_error"] = inc.get("error") or inc.get("status")
    tr = intel.get("top_recipients") or {}
    if tr.get("items"):
        out["top_recipients"] = [{"name": i.get("name"), "uei": i.get("uei"), "amount": i.get("amount"),
                                  "sdvosb": i.get("sdvosb"), "vosb": i.get("vosb"), "small": i.get("small")}
                                 for i in tr["items"][:5]]
        out["top_recipients_scope"] = f"NAICS {tr.get('naics')} at {tr.get('agency') or 'all agencies'}, {tr.get('fiscal_years')}"
    elif tr:
        out["top_recipients"] = tr.get("status")
    sc = intel.get("subcontracting")
    if isinstance(sc, dict):
        primes = ((sc.get("scope") or {}).get("primes") or [])[:3]
        inc_subs = [{"prime": e.get("prime_name"), "award_id": e.get("award_id"),
                     "subs": [s.get("name") for s in (e.get("items") or [])[:3]], "status": e.get("status")}
                    for e in sc.get("incumbents") or []]
        out["subcontracting"] = {
            "status": sc.get("status"), "note": FSRS_NOTE,
            "incumbent_subs": inc_subs,
            "top_primes": [{"prime": p.get("prime_name"), "url": p.get("url"), "sub_total": p.get("sub_total"),
                            "subs": [{"name": s.get("name"), "uei": s.get("uei")} for s in (p.get("subs") or [])[:3]]}
                           for p in primes]}
    return out


def brief_lines(block: Optional[dict]) -> list[str]:
    if not block:
        return []
    if block.get("status") == NOT_APPLICABLE:
        return [f"award intel: not applicable ({block.get('reason')})"]
    lines: list[str] = []
    inc = block.get("incumbent")
    if inc == NO_INCUMBENT:
        lines.append("incumbent: no incumbent found (USAspending)")
    elif isinstance(inc, list):
        for c in inc:
            lines.append(f"incumbent? {c.get('name')} [{c.get('confidence')}] {c.get('award_id') or ''}"
                         f"{' UEI ' + c['uei'] if c.get('uei') else ''}"
                         f"{' potential end ' + c['potential_end_date'] if c.get('potential_end_date') else ''}"
                         f"{' RECOMPETE WATCH' if c.get('recompete') else ''} - {c.get('reason')}")
    elif block.get("incumbent_error"):
        lines.append(f"incumbent: lookup incomplete ({block['incumbent_error']})")
    if isinstance(block.get("top_recipients"), list):
        yn = {True: "yes", False: "no", None: "?"}
        lines.append(f"top recipients ({block.get('top_recipients_scope')}): " + "; ".join(
            f"{r['name']} (SDVOSB {yn[r['sdvosb']]}, VOSB {yn[r['vosb']]}, small {yn[r['small']]})"
            for r in block["top_recipients"]))
    sc = block.get("subcontracting")
    if sc:
        bits = [f"{p['prime']} -> {', '.join(s['name'] for s in p['subs']) or 'no subs listed'}"
                for p in sc.get("top_primes") or []]
        bits += [f"{e['prime']} ({e['award_id']}) -> {', '.join(e['subs'])}" for e in sc.get("incumbent_subs") or []
                 if e.get("subs")]
        lines.append(f"subcontracting ({sc.get('status')}): " + ("; ".join(bits) if bits else "none found")
                     + " [self-reported by primes (FSRS); may be incomplete]")
    return lines
