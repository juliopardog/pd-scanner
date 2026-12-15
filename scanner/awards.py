"""Award history ("Who won this before"), from USAspending.gov.

For a notice we answer three questions with past federal contract awards:

1. **This buying office.** Contract numbers start with the 6-character code of the
   office that awarded them (the same code starts the solicitation number), so
   awards whose number starts with that code and share the notice's NAICS are
   what this office bought before, from whom, and for how much.
2. **Possibly the current contract.** An award from (1), or failing that from (3),
   that ends within ~6 months before / 18 months after today and whose
   description shares words with the notice title. A recompete often is that
   contract coming up again; the winner is the incumbent to beat.
3. **Same kind of work.** Same NAICS in the same state (place of performance),
   or, when the work is remote / the state is unknown, at the same agency.
   Gives a price range (median and middle half), how many went to SDVOSBs, and
   who wins most.

For the contract value ladder (Gap 5, `value.py`) the lookup also collects
same-office + same-PSC awards, same-sub-agency + same-PSC awards, and the
awards for any contract number the notice cites as the current / previous
contract ("linked predecessors").

USAspending's API is free and needs no key. Each lookup is about eight requests.
Results are stored per notice (`award_lookups`) and refreshed when the notice
is amended or after REFRESH_DAYS.
"""
from __future__ import annotations

import re
import statistics
import time
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

import httpx
from sqlalchemy import delete, insert, or_, select

from .db import as_utc, award_lookups, engine, feedback, opportunities, scores, utcnow

API = "https://api.usaspending.gov/api/v2"
SITE = "https://www.usaspending.gov"
YEARS = 5
MAX_PER_CYCLE = 20
REFRESH_DAYS = 7
RETRY_ERROR_HOURS = 12
# Politeness (USAspending publishes no hard limit; be a good citizen). The
# per-cycle cap and spacing can be changed in the profile's award_intel block.
SPACING_SECONDS = 0.5      # at least this long between two requests
MAX_RETRIES = 3            # retries on 429 / 5xx / network error (so at most 4 tries)
BACKOFF_SECONDS = 2.0      # 2, 4, 8 s ... (or the server's Retry-After)
MAX_BACKOFF_SECONDS = 60.0
MAX_REQUESTS_PER_CYCLE = 400
RETRY_STATUS = (429, 500, 502, 503, 504)
EST_REQUESTS_PER_NOTICE = 24   # lookup (~8) + award intel (details, recipients, subawards)
CONTRACTS = ["A", "B", "C", "D"]          # BPA call, purchase order, delivery order, definitive contract
FIELDS = ["Award ID", "Recipient Name", "Award Amount", "Start Date", "End Date",
          "Awarding Agency", "Awarding Sub Agency", "Description", "NAICS", "PSC",
          "Place of Performance State Code", "recipient_id", "Recipient UEI"]
SDVOSB = "service_disabled_veteran_owned_business"
SCHEMA = 3           # bump when lookup() gains pools; older stored results are re-looked up
                     # (3: award intelligence - incumbents with confidence, recipients, subawards)
MAX_CITED = 3        # predecessor contract numbers looked up per notice
# A contract number the notice cites as the one it replaces / follows on.
CITE_CONTEXT = re.compile(r"(incumbent|current contract|existing contract|previous contract|prior contract|"
                          r"predecessor|follow[- ]on|recompete|re-compete|replaces? contract|contract (number|no\.?|#))",
                          re.I)
PIID = re.compile(r"\b([A-Z0-9]{6}-?\d{2}-?[A-Z]-?[A-Z0-9]{4,8})\b")

STOPWORDS = set("""
the and for with from this that will are was services service support supports contract contracts
requirement requirements provide providing project projects base bases building buildings
federal government agency department office station center facility facilities various
annual year years option options period periods new replace replacement repair repairs
install installation maintenance sources sought notice solicitation request quote quotes
rfq rfp rfi idiq bpa task order award amendment pre presolicitation combined synopsis
""".split())


# ---------------------------------------------------------------- matching helpers

def office_code(solicitation_number: Optional[str]) -> Optional[str]:
    """Office code from a uniform contract number: 6 letters/digits, then a
    2-digit fiscal year, then the type letter (e.g. 36C24726Q0123 -> 36C247)."""
    s = re.sub(r"[^A-Z0-9]", "", (solicitation_number or "").upper())
    if len(s) >= 9 and s[6:8].isdigit() and s[8].isalpha():   # all-digit codes are valid too (USDA: 124451)
        return s[:6]
    return None


def agency_name(sam_name: Optional[str]) -> Optional[str]:
    """SAM's "AGRICULTURE, DEPARTMENT OF" / "DEPT OF THE AIR FORCE" style ->
    USAspending's "Department of Agriculture" / "Department of the Air Force"."""
    n = re.sub(r"\s+", " ", (sam_name or "")).strip()
    if not n:
        return None
    n = re.sub(r"\bDEPT\b\.?", "DEPARTMENT", n, flags=re.I)
    m = re.match(r"^(.*?),\s*(DEPARTMENT OF(?: THE)?)$", n, flags=re.I)
    if m:
        n = f"{m.group(2)} {m.group(1)}"
    small = {"of", "the", "and", "for", "on", "in", "to"}
    words = n.lower().split()
    return " ".join(w if (i and w in small) else w[:1].upper() + w[1:] for i, w in enumerate(words))


def words(text: Optional[str]) -> set[str]:
    return {w for w in re.findall(r"[a-z]{4,}", (text or "").lower()) if w not in STOPWORDS}


def _day(v) -> Optional[date]:
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def _award(r: dict) -> dict:
    naics = r.get("NAICS") or {}
    psc = r.get("PSC") or {}
    rid = r.get("recipient_id")
    gid = r.get("generated_internal_id")
    return {
        "award_id": r.get("Award ID"),
        "recipient": r.get("Recipient Name"),
        "recipient_url": f"{SITE}/recipient/{rid}/latest" if rid else None,
        "amount": r.get("Award Amount"),
        "start": r.get("Start Date"),
        "end": r.get("End Date"),
        "agency": r.get("Awarding Sub Agency") or r.get("Awarding Agency"),
        "description": (r.get("Description") or "")[:400],
        "naics": naics.get("code") if isinstance(naics, dict) else naics,
        "psc": psc.get("code") if isinstance(psc, dict) else psc,
        "state": r.get("Place of Performance State Code"),
        "url": f"{SITE}/award/{gid}" if gid else None,
        "generated_id": gid,
        "uei": r.get("Recipient UEI"),
    }


def cited_contracts(text: Optional[str], own: Optional[str] = None, width: int = 160) -> list[str]:
    """Contract numbers (uniform PIIDs) the text cites near "incumbent / current
    contract / follow-on ..." words, normalized, own solicitation excluded."""
    text = (text or "").upper()
    me = re.sub(r"[^A-Z0-9]", "", (own or "").upper())
    out: list[str] = []
    for c in CITE_CONTEXT.finditer(text):
        for m in PIID.finditer(text, max(0, c.start() - width // 2), min(len(text), c.end() + width)):
            pid = re.sub(r"[^A-Z0-9]", "", m.group(1))
            if pid != me and pid not in out and office_code(pid):
                out.append(pid)
    return out[:MAX_CITED]


def amount_stats(awards: list[dict]) -> Optional[dict]:
    vals = sorted(a["amount"] for a in awards if isinstance(a.get("amount"), (int, float)) and a["amount"] > 0)
    if not vals:
        return None
    q = statistics.quantiles(vals, n=4) if len(vals) >= 4 else [vals[0], statistics.median(vals), vals[-1]]
    return {"n": len(vals), "median": round(statistics.median(vals), 2), "p25": round(q[0], 2),
            "p75": round(q[-1], 2), "min": vals[0], "max": vals[-1]}


def likely_current(title: str, awards: list[dict], today: date) -> Optional[dict]:
    """The award that is most likely the contract this notice replaces."""
    tw = words(title)
    if not tw:
        return None
    best, best_n = None, 0
    for a in awards:
        end = _day(a.get("end"))
        if not end or not (today - timedelta(days=180) <= end <= today + timedelta(days=540)):
            continue
        shared = tw & words(a.get("description"))
        if len(shared) > best_n:
            best, best_n = (a, sorted(shared)), len(shared)
    if not best or best_n < min(2, len(tw)):
        return None
    a, shared = best
    return {**a, "shared_words": shared,
            "why": f"ends {a['end']} and its description shares {', '.join(shared[:5])} with this notice"}


# ---------------------------------------------------------------- USAspending client

class BudgetExhausted(RuntimeError):
    """The per-cycle USAspending request cap is used up (polite, not an outage)."""


class Usa:
    """Tiny, polite USAspending client (no key; never touches SAM.gov or its quota).

    - spacing: at least `spacing` seconds between two requests;
    - max_requests: hard cap for this client's life (one cycle) -> BudgetExhausted;
    - retries: bounded retries on 429 / 5xx / network errors, exponential backoff
      (honours a numeric Retry-After, capped at MAX_BACKOFF_SECONDS).
    `sleep` and `clock` are injectable so tests never really wait."""

    def __init__(self, client: Optional[httpx.Client] = None, *, spacing: float = SPACING_SECONDS,
                 max_requests: Optional[int] = None, retries: int = MAX_RETRIES,
                 sleep: Optional[Callable[[float], None]] = None, clock: Optional[Callable[[], float]] = None):
        self.client = client or httpx.Client(timeout=60, headers={"User-Agent": "opportunity-scanner/1.0"})
        self.requests = 0
        self.retried = 0
        self.spacing = max(0.0, float(spacing or 0))
        self.max_requests = max_requests
        self.retries = max(0, int(retries))
        self.sleep = sleep or time.sleep
        self.clock = clock or time.monotonic
        self._last: Optional[float] = None

    def remaining(self) -> Optional[int]:
        return None if self.max_requests is None else max(0, self.max_requests - self.requests)

    def _space(self) -> None:
        if self._last is not None and self.spacing:
            wait = self.spacing - (self.clock() - self._last)
            if wait > 0:
                self.sleep(wait)

    @staticmethod
    def _backoff(attempt: int, resp: Optional[httpx.Response]) -> float:
        ra = resp.headers.get("Retry-After") if resp is not None else None
        if ra and ra.strip().isdigit():
            return min(float(ra), MAX_BACKOFF_SECONDS)
        return min(BACKOFF_SECONDS * (2 ** attempt), MAX_BACKOFF_SECONDS)

    def _send(self, method: str, path: str, body: Optional[dict] = None) -> dict:
        for attempt in range(self.retries + 1):
            if self.max_requests is not None and self.requests >= self.max_requests:
                raise BudgetExhausted(f"USAspending request cap reached ({self.max_requests} per cycle)")
            self._space()
            self.requests += 1
            try:
                r = (self.client.post(f"{API}{path}", json=body) if method == "POST"
                     else self.client.get(f"{API}{path}"))
            except httpx.TransportError:
                self._last = self.clock()
                if attempt < self.retries:
                    self.retried += 1
                    self.sleep(self._backoff(attempt, None))
                    continue
                raise
            self._last = self.clock()
            if r.status_code in RETRY_STATUS and attempt < self.retries:
                self.retried += 1
                self.sleep(self._backoff(attempt, r))
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError("unreachable")

    def post(self, path: str, body: dict) -> dict:
        return self._send("POST", path, body)

    def get(self, path: str) -> dict:
        return self._send("GET", path)

    def awards(self, filters: dict, limit: int = 100, sort: str = "Start Date") -> list[dict]:
        body = {"filters": {"award_type_codes": CONTRACTS, **filters}, "fields": FIELDS,
                "sort": sort, "order": "desc", "limit": limit, "page": 1}
        return [_award(r) for r in self.post("/search/spending_by_award/", body).get("results") or []]

    def count(self, filters: dict) -> int:
        body = {"filters": {"award_type_codes": CONTRACTS, **filters}}
        return int((self.post("/search/spending_by_award_count/", body).get("results") or {}).get("contracts") or 0)

    def top_recipients(self, filters: dict, limit: int = 5) -> list[dict]:
        body = {"filters": {"award_type_codes": CONTRACTS, **filters}, "limit": limit, "page": 1}
        out = []
        for r in self.post("/search/spending_by_category/recipient/", body).get("results") or []:
            rid = r.get("recipient_id")
            out.append({"name": r.get("name"), "amount": r.get("amount"), "uei": r.get("uei"),
                        "url": f"{SITE}/recipient/{rid}/latest" if rid else None})
        return out

    _toptier: Optional[dict] = None

    def agency_filter(self, department: Optional[str], subtier: Optional[str]) -> Optional[dict]:
        """USAspending `agencies` filter for the notice's agency (sub-agency when it
        has its own, e.g. Department of the Air Force), or None if unknown."""
        if Usa._toptier is None:
            res = self.get("/references/toptier_agencies/").get("results") or []
            Usa._toptier = {a["agency_name"].lower(): a["agency_name"] for a in res}
        top = Usa._toptier.get((agency_name(department) or "").lower())
        sub = agency_name(subtier)
        if sub and (not top or sub.lower() != top.lower()):
            res = self.post("/autocomplete/awarding_agency/", {"search_text": sub, "limit": 10}).get("results") or []
            for a in res:
                s, t = (a.get("subtier_agency") or {}), (a.get("toptier_agency") or {})
                if (s.get("name") or "").lower() == sub.lower() and (not top or t.get("name") == top):
                    return {"type": "awarding", "tier": "subtier", "name": s["name"], "toptier_name": t.get("name")}
        if top:
            return {"type": "awarding", "tier": "toptier", "name": top}
        return None


# ---------------------------------------------------------------- the lookup

def lookup(opp: dict, score: Optional[dict], usa: Usa, today: Optional[date] = None,
           doc_text: str = "") -> dict:
    today = today or datetime.now(timezone.utc).date()
    naics = (opp.get("naics") or "").strip()
    if not naics:
        raise ValueError("the notice has no NAICS code")
    cache: dict = {}
    period = [{"start_date": (today - timedelta(days=365 * YEARS)).isoformat(), "end_date": today.isoformat()}]
    base = {"naics_codes": [naics], "time_period": period}
    out: dict = {"schema": SCHEMA, "naics": naics, "years": YEARS, "period": period[0], "office": None,
                 "similar": None, "likely_current": None, "psc": None, "office_psc": None, "agency_psc": None,
                 "predecessors": None}

    code = office_code(opp.get("solicitation_number"))
    if code:
        rows = usa.awards({**base, "keywords": [code]}, limit=100)
        mine = [a for a in rows if (a["award_id"] or "").upper().startswith(code)]
        out["office"] = {"code": code, "name": opp.get("office"), "awards": mine[:15], "shown": min(len(mine), 15),
                         "count": len(mine), "more": len(rows) == 100, "amounts": amount_stats(mine)}

    state = (score or {}).get("resolved_state") or opp.get("pop_state")
    basis = (score or {}).get("location_basis")
    if state and basis in (None, "pop", "text") and len(state) == 2:
        where = {"place_of_performance_locations": [{"country": "USA", "state": state}]}
        label = f"NAICS {naics} work in {state}"
    else:
        ag = _agency(usa, opp, cache)
        where = {"agencies": [ag]} if ag else {}
        label = f"NAICS {naics} work at {ag['name']}" if ag else f"NAICS {naics} work nationwide"
    f = {**base, **where}
    sample = usa.awards(f, limit=100)
    total = usa.count(f) if sample else 0
    sdv = usa.count({**f, "recipient_type_names": [SDVOSB]}) if sample else 0
    out["similar"] = {"label": label, "filters": where, "count": total, "sdvosb_count": sdv,
                      "amounts": amount_stats(sample), "sample_size": len(sample),
                      "awards": sample[:10], "top_winners": usa.top_recipients(f) if sample else []}

    pool = (out["office"] or {}).get("awards") or []
    out["likely_current"] = likely_current(opp.get("title") or "", pool, today) or \
        likely_current(opp.get("title") or "", sample, today)
    _value_pools(opp, usa, out, code, period, today, doc_text, cache)
    out["agency_filter"] = cache.get("ag")      # reused by award_intel (no second agency lookup)
    return out


def _agency(usa: Usa, opp: dict, cache: dict) -> Optional[dict]:
    """agency_filter once per lookup (it costs a request or two)."""
    if "ag" not in cache:
        cache["ag"] = usa.agency_filter(opp.get("department"), opp.get("subtier"))
    return cache["ag"]


def _pool(rows: list[dict], **extra) -> dict:
    return {**extra, "count": len(rows), "more": len(rows) == 100, "amounts": amount_stats(rows),
            "awards": rows[:15], "shown": min(len(rows), 15)}


def _value_pools(opp: dict, usa: Usa, out: dict, code: Optional[str], period: list[dict], today: date,
                 doc_text: str, cache: dict) -> None:
    """Pools for the value ladder: office + PSC, sub-agency + PSC, cited predecessors."""
    psc = (opp.get("psc") or "").strip().upper()
    out["psc"] = psc or None
    if psc:
        base = {"psc_codes": [psc], "time_period": period}
        if code:
            rows = usa.awards({**base, "keywords": [code]}, limit=100)
            mine = [a for a in rows if (a["award_id"] or "").upper().startswith(code)]
            out["office_psc"] = _pool(mine, code=code, psc=psc)
        ag = _agency(usa, opp, cache)
        if ag:
            rows = usa.awards({**base, "agencies": [ag]}, limit=100)
            out["agency_psc"] = _pool(rows, psc=psc, agency=ag["name"], tier=ag["tier"])
    cited = cited_contracts(f"{opp.get('title') or ''}\n{opp.get('description') or ''}\n{doc_text or ''}",
                            opp.get("solicitation_number"))
    if cited:
        wide = [{"start_date": (today - timedelta(days=365 * 15)).isoformat(), "end_date": today.isoformat()}]
        found: list[dict] = []
        for pid in cited:
            for a in usa.awards({"keywords": [pid], "time_period": wide}, limit=25):
                if re.sub(r"[^A-Z0-9]", "", (a["award_id"] or "").upper()) == pid and \
                        a["award_id"] not in {f["award_id"] for f in found}:
                    found.append(a)
        out["predecessors"] = {"cited": cited, "awards": found}


def client_for(cfg: dict) -> Usa:
    """A polite client with the profile's limits (award_intel block)."""
    usa = Usa()
    usa.spacing = max(0.0, float(cfg.get("request_spacing_seconds", SPACING_SECONDS)))
    usa.retries = max(0, int(cfg.get("max_retries", MAX_RETRIES)))
    usa.max_requests = int(cfg.get("max_requests_per_cycle") or MAX_REQUESTS_PER_CYCLE)
    return usa


def refresh(notice_id: str, usa: Optional[Usa] = None, profiles: Optional[dict] = None,
            today: Optional[date] = None) -> dict:
    """Look up (or re-look up) one notice's award history + award intel and store it.

    State / local leads are "not applicable": no request, nothing stored. Raises
    BudgetExhausted (nothing stored, the previous lookup is kept) when the
    per-cycle request cap runs out in the middle of the base lookup."""
    from . import award_intel
    with engine.connect() as conn:
        o = conn.execute(select(opportunities).where(opportunities.c.notice_id == notice_id)).first()
        if not o:
            raise KeyError(notice_id)
        sc = conn.execute(select(scores.c.resolved_state, scores.c.location_basis)
                          .where(scores.c.notice_id == notice_id).order_by(scores.c.score.desc())).first()
    opp = dict(o._mapping)
    fed, why = award_intel.applicability(opp)
    if not fed:
        return {"notice_id": notice_id, "status": award_intel.NOT_APPLICABLE, "reason": why, "result": None,
                "error": None, "requests": 0}
    prof, cfg = award_intel.profile_config(profiles)
    usa = usa or client_for(cfg)
    row = {"notice_id": notice_id, "notice_version": opp["version"], "result": None, "error": None,
           "requests": 0, "fetched_at": utcnow()}
    started, before = time.monotonic(), usa.requests
    try:
        from .documents import document_text
        with engine.connect() as conn:
            docs = document_text(conn, notice_id) or ""
        row["result"] = lookup(opp, dict(sc._mapping) if sc else None, usa, today=today, doc_text=docs[:200_000])
    except BudgetExhausted:
        raise
    except Exception as e:
        row["error"] = f"{type(e).__name__}: {e}"[:500]
    if row["result"] is not None and cfg.get("enabled", True):
        try:   # award intel: each part fails on its own; never fails the lookup
            row["result"]["intel"] = award_intel.build(opp, row["result"], usa, cfg,
                                                       award_intel.pardo_naics(prof, cfg), today=today)
        except Exception as e:
            row["result"]["intel"] = {"version": award_intel.INTEL_VERSION, "status": "error", "applicable": True,
                                      "error": f"{type(e).__name__}: {e}"[:500]}
    row["latency_ms"] = int(1000 * (time.monotonic() - started))
    row["requests"] = usa.requests - before
    with engine.begin() as conn:
        conn.execute(delete(award_lookups).where(award_lookups.c.notice_id == notice_id))
        conn.execute(insert(award_lookups).values(**row))
    return {**row, "status": "error" if row["error"] else "ok"}


def candidates(profiles: dict, now: Optional[datetime] = None) -> list[str]:
    """Open matches and notices Julio marked interested/bid, whose lookup is
    missing, for an older version, stale, or failed a while ago (award intel
    that failed or was cut short counts as failed). Federal notices only: state /
    local leads are not applicable and never cost a request."""
    from . import award_intel
    _, cfg = award_intel.profile_config(profiles)
    fresh_days = float(cfg.get("cache_days") or REFRESH_DAYS)
    intel_on = cfg.get("enabled", True)
    now = now or datetime.now(timezone.utc)
    cols = (opportunities.c.version, opportunities.c.source, opportunities.c.department,
            opportunities.c.solicitation_number)
    with engine.connect() as conn:
        open_ = or_(opportunities.c.response_deadline.is_(None), opportunities.c.response_deadline >= now)
        rows = conn.execute(
            select(scores.c.notice_id, *cols)
            .join(opportunities, opportunities.c.notice_id == scores.c.notice_id)
            .where(scores.c.profile_id.in_(list(profiles)), scores.c.bucket.in_(["interested", "maybe"]), open_)
            .order_by(scores.c.score.desc())).all()
        labeled = conn.execute(
            select(feedback.c.notice_id, *cols)
            .join(opportunities, opportunities.c.notice_id == feedback.c.notice_id)
            .where(feedback.c.label.in_(["interested", "bid"]), open_)).all()
        done = {r.notice_id: r for r in conn.execute(
            select(award_lookups.c.notice_id, award_lookups.c.notice_version,
                   award_lookups.c.error, award_lookups.c.fetched_at, award_lookups.c.result))}
    out: list[str] = []
    for r in [*labeled, *rows]:
        if r.notice_id in out or not award_intel.applicability(dict(r._mapping))[0]:
            continue
        prev = done.get(r.notice_id)
        if prev:
            age = now - as_utc(prev.fetched_at)
            if prev.error and age < timedelta(hours=RETRY_ERROR_HOURS):
                continue
            current = isinstance(prev.result, dict) and (prev.result.get("schema") or 1) >= SCHEMA
            if not prev.error and current and prev.notice_version == r.version and age < timedelta(days=fresh_days):
                if not (intel_on and award_intel.needs_retry(prev.result)):
                    continue
                # award intel failed or was cut short: retry, but not every cycle
                if age < timedelta(hours=RETRY_ERROR_HOURS):
                    continue
        out.append(r.notice_id)
    return out


def run(profiles: dict, usa: Optional[Usa] = None, echo: Optional[Callable[[str], None]] = None) -> dict:
    """Look up candidates (capped per cycle), then the recompete-watch sweep.
    Never raises for USAspending trouble: errors are counted and stored."""
    from . import award_intel
    prof, cfg = award_intel.profile_config(profiles)
    todo = candidates(profiles)
    stats: dict = {"candidates": len(todo), "looked_up": 0, "errors": 0, "requests": 0}
    usa = usa or client_for(cfg)
    before = usa.requests
    for nid in todo[:MAX_PER_CYCLE]:
        left = usa.remaining()
        if left is not None and left < EST_REQUESTS_PER_NOTICE:
            stats["stopped"] = "USAspending request cap reached for this cycle"
            break
        try:
            row = refresh(nid, usa, profiles)
        except BudgetExhausted:
            stats["stopped"] = "USAspending request cap reached for this cycle"
            break
        if row["error"]:
            stats["errors"] += 1
            if echo:
                echo(f"  awards {nid}: {row['error']}")
            if stats["errors"] >= 3 and not stats["looked_up"]:
                stats["stopped"] = "3 errors in a row (USAspending down?)"
                break
        else:
            stats["looked_up"] += 1
    if cfg.get("enabled", True) and "stopped" not in stats:
        try:   # recompete watch: a few requests per Pardo NAICS, cached for cache_days
            stats["recompete_sweep"] = award_intel.sweep(usa, prof, cfg)
        except Exception as e:
            stats["recompete_sweep"] = f"error: {type(e).__name__}: {e}"[:300]
    stats["requests"] = usa.requests - before
    if usa.retried:
        stats["retries"] = usa.retried
    return stats


def get(notice_id: str) -> Optional[dict]:
    with engine.connect() as conn:
        r = conn.execute(select(award_lookups).where(award_lookups.c.notice_id == notice_id)).first()
    if not r:
        return None
    d = dict(r._mapping)
    d["fetched_at"] = as_utc(d["fetched_at"]).isoformat() if d.get("fetched_at") else None
    return d
