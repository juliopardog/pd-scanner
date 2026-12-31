"""Push one lead into the pipeline (POST /opportunities/ingest).

BidSculper and Partner Finder find notices the daily SAM file has not stored
yet: a SAM.gov notice id, a solicitation number, or a posting on FedConnect,
the Georgia Procurement Registry, or DIBBS. This stores that lead, scores it
with the same rules as a scan, and tags TD SYNNEX line-card brands.

A lead we already have is returned as-is. Nothing here deletes, archives, or
rewrites an existing notice, its score, or anyone's bid / no-bid.
"""
from __future__ import annotations

import hashlib
import html
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from . import ingest, samcalls, watcher
from .config import SAM_API_URL, load_profiles, settings
from .db import engine, notice_aliases, opportunities, scores, utcnow
from .effective_deadline import api_fields, apply
from .identity import solicitation_number_key
from .merge import remember_alias
from .scoring import normalize_set_aside, score_notice, store_score
from .untrusted import label

# Portal names bots actually send, folded to the value we store.
_ORIGINS = {
    "sam": "sam", "samgov": "sam", "sam gov": "sam",
    "fedconnect": "fedconnect", "fed connect": "fedconnect",
    "gpr": "gpr", "georgia": "gpr", "georgia gpr": "gpr",
    "georgia procurement registry": "gpr", "doas": "gpr",
    "dibbs": "dibbs",
    "other": "other",
}
_PORTAL_LABEL = {
    "sam": "SAM.gov",
    "fedconnect": "FedConnect",
    "gpr": "Georgia Procurement Registry",
    "dibbs": "DIBBS",
    "other": "Other",
}
# Keyless SAM detail uses one-letter type codes. The scorer wants the words.
_PTYPE = {
    "o": "Solicitation",
    "k": "Combined Synopsis/Solicitation",
    "p": "Presolicitation",
    "r": "Sources Sought",
    "s": "Special Notice",
    "a": "Award Notice",
    "u": "Justification",
    "g": "Sale of Surplus Property",
}
_SAM_NOTICE = re.compile(r"^[0-9a-f]{32}$", re.I)
_MERGE_FIELDS = (
    "title", "solicitation_number", "department", "subtier", "office", "description",
    "type", "base_type", "set_aside_code", "set_aside", "naics", "psc",
    "pop_city", "pop_state", "pop_zip", "pop_country", "response_deadline", "posted_at",
    "link", "active", "contact_name", "contact_email", "contact_phone",
    # An award date makes score_notice reject the notice as already awarded.
    "award_date", "award_amount", "awardee", "awardee_uei", "award_number",
)


class IngestError(Exception):
    def __init__(self, status: int, message: str):
        self.status, self.message = status, message


def canonical_origin(value: str | None) -> str | None:
    raw = (value or "").strip().lower().replace("_", " ").replace(".", "")
    raw = re.sub(r"\s+", " ", raw).strip()
    return _ORIGINS.get(raw)


def _want_lookup(origin: str, flag) -> bool:
    if flag is False:
        return False
    if flag is True:
        return True
    return origin == "sam"


def _present(value) -> bool:
    if value is None:
        return False
    if isinstance(value, str) and not value.strip():
        return False
    return True


def _clip(value, n: int) -> str | None:
    if not _present(value):
        return None
    return str(value).strip()[:n]


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _plain(fragment: str | None) -> str | None:
    if not fragment:
        return None
    text = html.unescape(re.sub(r"<[^>]+>", " ", fragment))
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def _ptype(value) -> str | None:
    v = (value or "").strip()
    if not v:
        return None
    return _PTYPE.get(v.lower(), v)


def _posted_window(now: datetime | None = None) -> tuple[str, str]:
    """SAM search dates (mm/dd/yyyy) in Eastern time, today and one year back.

    The opportunities API rejects a postedFrom/postedTo span longer than a year.
    """
    local = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(settings.tz))
    start = local - timedelta(days=364)
    return start.strftime("%m/%d/%Y"), local.strftime("%m/%d/%Y")


def _profile() -> tuple[str, dict]:
    profiles = load_profiles()
    pid = next(iter(profiles))
    return pid, profiles[pid]


# --------------------------------------------------------- SAM enrichment ---

def from_keyless_detail(body: dict) -> dict | None:
    """One public SAM notice (the amendment watcher's detail payload) as a row."""
    if not isinstance(body, dict):
        return None
    d2 = body.get("data2") if isinstance(body.get("data2"), dict) else {}
    notice_id = ingest._clean(body.get("opportunityId") or body.get("id"))
    if not notice_id:
        return None
    sol = d2.get("solicitation") if isinstance(d2.get("solicitation"), dict) else {}
    deadlines = sol.get("deadlines") if isinstance(sol.get("deadlines"), dict) else {}
    due, _confidence, _note = watcher.parse_deadline(deadlines.get("response"), deadlines.get("responseTz"))
    naics = None
    raw_naics = d2.get("naics")
    if isinstance(raw_naics, list) and raw_naics and isinstance(raw_naics[0], dict):
        code = raw_naics[0].get("code")
        naics = ingest._clean(code[0] if isinstance(code, list) and code else code)
    elif isinstance(raw_naics, str):
        naics = ingest._clean(raw_naics)
    pop = d2.get("placeOfPerformance") if isinstance(d2.get("placeOfPerformance"), dict) else {}
    state = pop.get("state") if isinstance(pop.get("state"), dict) else {}
    city = pop.get("city") if isinstance(pop.get("city"), dict) else {}
    country = pop.get("country") if isinstance(pop.get("country"), dict) else {}
    pocs = d2.get("pointOfContact") if isinstance(d2.get("pointOfContact"), list) else []
    poc = pocs[0] if pocs and isinstance(pocs[0], dict) else {}
    bodies = []
    for part in body.get("description") or []:
        if isinstance(part, dict) and part.get("body"):
            bodies.append(part["body"])
    kind = _ptype(d2.get("type"))
    cancelled = bool(body.get("cancelled") or body.get("deleted") or body.get("archived"))
    return {
        "notice_id": notice_id,
        "solicitation_number": ingest._clean(d2.get("solicitationNumber")),
        "title": ingest._clean(d2.get("title")),
        "department": ingest._clean(d2.get("organizationName") or d2.get("department")),
        "type": kind,
        "base_type": kind,
        "set_aside_code": normalize_set_aside(sol.get("setAside")),
        "response_deadline": due,
        "naics": naics,
        "psc": ingest._clean(d2.get("classificationCode")),
        "pop_city": ingest._clean(city.get("name")),
        "pop_state": ingest._state(state.get("code")),
        "pop_zip": ingest._clean(pop.get("zip")),
        "pop_country": ingest._clean(country.get("code")),
        "posted_at": watcher.parse_sam_dt(body.get("postedDate")),
        "description": _plain("\n".join(bodies)),
        "active": "No" if cancelled else "Yes",
        "contact_name": ingest._clean(poc.get("fullName") or poc.get("fullname")),
        "contact_email": ingest._clean(poc.get("email")),
        "contact_phone": ingest._clean(poc.get("phone")),
        "link": f"https://sam.gov/opp/{notice_id}/view",
        "award_date": ingest._api_award_date(d2),
        "award_amount": ingest.parse_award(ingest._api_award(d2)),
        **ingest._api_awardee(d2),
        "source": "api",
    }


def _search_row(item: dict) -> dict | None:
    row = ingest.normalize_api_row(item)
    if not row.get("notice_id"):
        return None
    raw = item.get("description")
    if isinstance(raw, str) and raw and not raw.lower().startswith("http"):
        row["description"] = ingest._clean(raw)
    return row


def lookup_sam(notice_id: str | None, solicitation_number: str | None, *, want: bool) -> dict:
    """Fill a SAM lead from SAM.gov. Never raises for a network or HTTP failure.

    A 32-character notice id uses the public (keyless) notice page. A solicitation
    number uses one keyed search, and only when the key is set and today's
    allowance is not used up. The key is never included in the returned text.
    """
    if not want:
        return {"ok": True, "status": "skipped", "detail": "SAM.gov lookup was not requested.", "row": None}
    notice_id = (notice_id or "").strip() or None
    solicitation_number = (solicitation_number or "").strip() or None
    try:
        if notice_id and _SAM_NOTICE.fullmatch(notice_id):
            row, status = _keyless_detail(notice_id)
            if row is not None:
                return {"ok": True, "status": "enriched",
                        "detail": "Filled from the public SAM.gov notice.", "row": row}
            if status == "unavailable" and not solicitation_number:
                return {"ok": False, "status": "unavailable",
                        "detail": "SAM.gov could not be reached. Stored the fields you sent.", "row": None}
        if solicitation_number or (notice_id and not _SAM_NOTICE.fullmatch(notice_id or "")):
            return _keyed_search(solicitation_number or notice_id)
    except httpx.HTTPError:
        return {"ok": False, "status": "unavailable",
                "detail": "SAM.gov could not be reached. Stored the fields you sent.", "row": None}
    return {"ok": True, "status": "not_found",
            "detail": "SAM.gov had no matching notice. Stored the fields you sent.", "row": None}


def _keyless_detail(notice_id: str) -> tuple[dict | None, str]:
    counter = samcalls.CallCounter(samcalls.KEYLESS)
    url = watcher.DETAIL_URL.format(id=notice_id)
    try:
        resp = httpx.get(url, headers={"Accept": watcher.ACCEPT}, timeout=20, follow_redirects=True)
    except httpx.HTTPError:
        counter.record("detail", ok=False)
        return None, "unavailable"
    ok = resp.status_code == 200
    counter.record("detail", ok=ok or resp.status_code == 404)
    if not ok:
        return None, "not_found" if resp.status_code == 404 else "unavailable"
    try:
        row = from_keyless_detail(resp.json())
    except ValueError:
        return None, "unavailable"
    return (row, "enriched") if row else (None, "not_found")


def _keyed_search(solicitation_number: str) -> dict:
    blocked = samcalls.key_block()
    if blocked:
        kind, _why = blocked
        if kind == "no_key":
            detail = ("SAM.gov lookup by solicitation number needs an API key, and none is set. "
                      "Stored the fields you sent.")
        else:
            detail = "SAM.gov lookup is paused (the API key was rejected or rate-limited). Stored the fields you sent."
        return {"ok": False, "status": "unavailable", "detail": detail, "row": None}
    budget = ingest.api_budget()
    if budget["left"] <= 0:
        return {"ok": False, "status": "unavailable",
                "detail": "SAM.gov lookup skipped: today's API allowance is used up. Stored the fields you sent.",
                "row": None}
    posted_from, posted_to = _posted_window()
    counter = samcalls.CallCounter(samcalls.KEYED)
    try:
        with httpx.Client(timeout=20) as client:
            resp = client.get(SAM_API_URL, params={
                "api_key": settings.sam_api_key,
                "solnum": solicitation_number,
                "postedFrom": posted_from,
                "postedTo": posted_to,
                "limit": 10,
            })
    except httpx.HTTPError:
        counter.record("search", ok=False)
        return {"ok": False, "status": "unavailable",
                "detail": "SAM.gov could not be reached. Stored the fields you sent.", "row": None}
    counter.record("search", ok=resp.status_code in (200, 404))
    samcalls.record_key_response(resp.status_code, resp.headers)
    if resp.status_code == 404:
        return {"ok": True, "status": "not_found",
                "detail": "SAM.gov had no matching notice. Stored the fields you sent.", "row": None}
    if resp.status_code != 200:
        return {"ok": False, "status": "unavailable",
                "detail": f"SAM.gov lookup did not succeed (HTTP {resp.status_code}). Stored the fields you sent.",
                "row": None}
    try:
        batch = resp.json().get("opportunitiesData") or []
    except ValueError:
        return {"ok": False, "status": "unavailable",
                "detail": "SAM.gov returned something that was not a notice. Stored the fields you sent.",
                "row": None}
    rows = [r for item in batch if (r := _search_row(item))]
    if not rows:
        return {"ok": True, "status": "not_found",
                "detail": "SAM.gov had no matching notice. Stored the fields you sent.", "row": None}
    rows.sort(key=lambda r: r.get("posted_at") or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return {"ok": True, "status": "enriched", "detail": "Filled from the SAM.gov search.", "row": rows[0]}


# ----------------------------------------------------------------- dedup ---

def _sol_keys(*values) -> set[str]:
    keys = set()
    for value in values:
        key = solicitation_number_key(value)
        if key:
            keys.add(key)
    return keys


def find_existing(conn, notice_ids: list[str], solicitation_numbers: list[str]) -> tuple[str, str] | None:
    """(canonical notice id, matched_on) or None. Reads only.

    notice_id matches the stored id, the current SAM id, or an older alias.
    solicitation_number matches after the same normalization the scanner uses
    for amendments (case, spaces, and -_/ ignored).
    """
    ids = []
    for raw in notice_ids:
        text = (raw or "").strip()
        if text and text not in ids:
            ids.append(text)
    keys = _sol_keys(*solicitation_numbers, *ids)
    if ids:
        hit = conn.execute(select(opportunities.c.notice_id)
                           .where(opportunities.c.notice_id.in_(ids))).scalar()
        if hit:
            return hit, "notice_id"
        hit = conn.execute(select(opportunities.c.notice_id)
                           .where(opportunities.c.sam_notice_id.in_(ids))).scalar()
        if hit:
            return hit, "notice_id"
        hit = conn.execute(select(notice_aliases.c.notice_id)
                           .where(notice_aliases.c.sam_notice_id.in_(ids))).scalar()
        if hit:
            return hit, "notice_id"
    if not keys:
        return None
    hits = []
    for row in conn.execute(select(opportunities.c.notice_id, opportunities.c.solicitation_number,
                                   opportunities.c.posted_at)):
        if solicitation_number_key(row.solicitation_number) in keys or solicitation_number_key(row.notice_id) in keys:
            hits.append(row)
    if not hits:
        return None

    def posted(row):
        stamp = row.posted_at
        if stamp is None:
            return datetime.min.replace(tzinfo=timezone.utc)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp

    return max(hits, key=posted).notice_id, "solicitation_number"


def _choose_notice_id(origin: str, caller_id: str | None, sam_id: str | None, solicitation: str | None) -> str:
    if sam_id and sam_id.strip():
        return sam_id.strip()[:64]
    if caller_id and caller_id.strip():
        return caller_id.strip()[:64]
    key = solicitation_number_key(solicitation) or re.sub(r"\s+", "", solicitation or "")
    raw = f"{origin}-{key}"
    if len(raw) <= 64:
        return raw
    # A plain clip would make two long solicitation numbers that share a prefix
    # the same id, and the second would be reported as a duplicate.
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"{raw[:64 - len(digest) - 1]}-{digest}"


def _pipeline_source(origin: str, enriched: bool) -> str:
    """What `opportunities.source` stores. A SAM hit uses `api` so a later scan
    can fold amendments into this same row. Other portals keep their own name.
    `gpr` stays a lead source, so a full rescore will not drop a state bid."""
    if origin == "sam":
        return "api" if enriched else "sam"
    if origin == "other":
        return "portal"
    return origin


def _caller_row(payload: dict) -> dict:
    department = payload.get("department") if _present(payload.get("department")) else payload.get("agency")
    kind = _clip(payload.get("notice_type"), 64)
    return {
        "title": _clip(payload.get("title"), 4000),
        "solicitation_number": _clip(payload.get("solicitation_number"), 128),
        "department": _clip(department, 255),
        "subtier": _clip(payload.get("subtier"), 255),
        "office": _clip(payload.get("office"), 255),
        "description": _clip(payload.get("description"), 20000),
        "type": kind,
        "base_type": kind,
        "set_aside_code": normalize_set_aside(payload.get("set_aside_code")) if _present(payload.get("set_aside_code")) else None,
        "set_aside": _clip(payload.get("set_aside"), 128),
        "naics": _clip(payload.get("naics"), 8),
        "psc": _clip(payload.get("psc"), 8),
        "pop_city": _clip(payload.get("pop_city"), 128),
        "pop_state": ingest._state(payload.get("pop_state")),
        "pop_zip": _clip(payload.get("pop_zip"), 16),
        "pop_country": _clip(payload.get("pop_country"), 32),
        "response_deadline": _utc(payload.get("deadline")),
        "posted_at": _utc(payload.get("posted_at")),
        "link": _clip(payload.get("url"), 2000),
        "active": None,
        "contact_name": None,
        "contact_email": None,
        "contact_phone": None,
    }


def _merge(caller: dict, sam: dict | None) -> dict:
    """Caller-supplied fields win. SAM fills whatever the caller left out."""
    sam = sam or {}
    out = {}
    for key in _MERGE_FIELDS:
        out[key] = caller.get(key) if _present(caller.get(key)) else sam.get(key)
    return out


def _iso(value) -> str | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    return None


def _flag(value) -> bool | None:
    if value is None:
        return None
    return bool(value)


def _notice_view(row: dict) -> dict:
    row = apply(row)
    return {
        "notice_id": row.get("notice_id"),
        "solicitation_number": row.get("solicitation_number"),
        "title": row.get("title"),
        "source": row.get("source"),
        "department": row.get("department"),
        "link": row.get("link"),
        "type": row.get("type"),
        "naics": row.get("naics"),
        "set_aside_code": row.get("set_aside_code"),
        "response_deadline": _iso(row.get("response_deadline")),
        **api_fields(row["raw_response_deadline"], row["deadline_year_corrected"]),
        "ingest_origin": row.get("ingest_origin"),
        "ingest_portal": row.get("ingest_portal"),
        "manual_ingest": _flag(row.get("manual_ingest")),
        "ingested_by": row.get("ingested_by"),
        "ingested_at": _iso(row.get("ingested_at")),
    }


def _score_view(row) -> dict | None:
    if row is None:
        return None
    data = row._mapping if hasattr(row, "_mapping") else row
    return {
        "score": data.get("score"), "bucket": data.get("bucket"), "track": data.get("track"),
        "lane": data.get("lane"), "pursuit": data.get("pursuit"),
        "flags": list(data.get("flags") or []), "rejected_by": data.get("rejected_by"),
    }


def _load(conn, notice_id: str) -> dict | None:
    row = conn.execute(select(opportunities).where(opportunities.c.notice_id == notice_id)).first()
    return dict(row._mapping) if row else None


def _payload(row: dict, score: dict | None, *, created: bool, matched_on: str | None,
             sam_lookup: str, sam_detail: str) -> dict:
    body = {
        "ok": True,
        "created": created,
        "duplicate": not created,
        "notice_id": row.get("notice_id"),
        "solicitation_number": row.get("solicitation_number"),
        "source": row.get("source"),
        "ingest_origin": row.get("ingest_origin"),
        "ingest_portal": row.get("ingest_portal"),
        "manual_ingest": _flag(row.get("manual_ingest")),
        "ingested_by": row.get("ingested_by"),
        "sam_lookup": sam_lookup,
        "sam_lookup_detail": sam_detail,
        "score": score,
        "notice": _notice_view(row),
    }
    if not created:
        body["matched_on"] = matched_on
        body["message"] = "Already in the scanner. Nothing was changed."
    return label(body, ("notice.title", "notice.solicitation_number", "notice.department",
                        "solicitation_number"))


def _duplicate(conn, notice_id: str, matched_on: str, sam_lookup: str, sam_detail: str) -> dict:
    row = _load(conn, notice_id)
    if row is None:
        raise IngestError(404, "That lead was matched and then could not be read. Try the notice id again.")
    pid, _profile_row = _profile()
    score = conn.execute(select(scores.c.score, scores.c.bucket, scores.c.track, scores.c.lane,
                                scores.c.pursuit, scores.c.flags, scores.c.rejected_by)
                         .where(scores.c.notice_id == notice_id, scores.c.profile_id == pid)).first()
    return _payload(row, _score_view(score), created=False, matched_on=matched_on,
                    sam_lookup=sam_lookup, sam_detail=sam_detail)


def ingest_lead(payload: dict, actor: str) -> tuple[int, dict]:
    origin = canonical_origin(payload.get("source") if isinstance(payload, dict) else None)
    if origin is None:
        raise IngestError(
            422,
            "source must be a portal we know: sam, fedconnect, gpr, dibbs, or other "
            f"(got {payload.get('source')!r}). Georgia GPR / DOAS counts as gpr.",
        )
    caller_notice = _clip(payload.get("notice_id"), 64)
    caller_sol = _clip(payload.get("solicitation_number"), 128)
    if not caller_notice and not caller_sol:
        raise IngestError(422, "Send a notice_id or a solicitation_number so this lead can be stored and recognized next time.")
    # A lead we already have must not spend a SAM.gov search (the daily key
    # allowance is small). Enrichment runs only for a notice that is new.
    with engine.connect() as conn:
        already = find_existing(conn, [caller_notice or ""], [caller_sol or ""])
    if already:
        with engine.connect() as conn:
            dup = _duplicate(conn, already[0], already[1], "skipped",
                             "Already in the scanner, so SAM.gov was not queried.")
        return 200, _with_linecard(dup, already[0], store=False)
    want = _want_lookup(origin, payload.get("lookup"))
    try:
        looked = lookup_sam(caller_notice, caller_sol, want=want)
    except Exception:
        looked = {"status": "unavailable",
                  "detail": "SAM.gov could not be reached. Stored the fields you sent.", "row": None}
    sam_row = looked.get("row") if looked.get("status") == "enriched" else None
    merged = _merge(_caller_row(payload), sam_row if isinstance(sam_row, dict) else None)
    sam_id = (sam_row or {}).get("notice_id") if isinstance(sam_row, dict) else None
    notice_id = _choose_notice_id(origin, caller_notice, sam_id, merged.get("solicitation_number") or caller_sol)
    if not merged.get("solicitation_number"):
        merged["solicitation_number"] = caller_sol or notice_id
    if not merged.get("title"):
        merged["title"] = merged.get("solicitation_number") or notice_id
    if not merged.get("type"):
        merged["type"] = "Solicitation"
    if not merged.get("base_type"):
        merged["base_type"] = merged["type"]
    if not merged.get("active"):
        merged["active"] = "Yes"
    now = utcnow()
    # Leave an unknown posted date empty. Stamping "now" makes a later SAM
    # file look older (ingest.is_older_posting) and the real notice id is never
    # adopted.
    if not merged.get("link") and origin == "sam":
        merged["link"] = f"https://sam.gov/opp/{notice_id}/view"
    enriched = looked.get("status") == "enriched"
    portal = _clip(payload.get("portal"), 64) or _PORTAL_LABEL[origin]
    pid, profile = _profile()
    sam_lookup = looked.get("status") or "unavailable"
    sam_detail = looked.get("detail") or ""

    with engine.begin() as conn:
        found = find_existing(
            conn,
            [caller_notice or "", sam_id or "", notice_id],
            [caller_sol or "", merged.get("solicitation_number") or "", (sam_row or {}).get("solicitation_number") or ""],
        )
        if found:
            # Read-only. A second push must not touch the row, the score, or a label.
            dup_id, dup = found[0], _duplicate(conn, found[0], found[1], sam_lookup, sam_detail)
            created_payload = None
        else:
            dup_id, dup = None, None
            row = {
                "notice_id": notice_id,
                "sam_notice_id": (sam_id or notice_id)[:64],
                "source": _pipeline_source(origin, enriched),
                "version": 1,
                "alert_version": 1,
                "first_seen_at": now,
                "updated_at": now,
                "manual_ingest": True,
                "ingested_by": (actor or "")[:64] or None,
                "ingested_at": now,
                "ingest_origin": origin,
                "ingest_portal": portal,
                **merged,
            }
            row = ingest._fit(row)
            row["content_hash"] = ingest.content_hash(row)
            try:
                with conn.begin_nested():
                    conn.execute(opportunities.insert().values(**{k: v for k, v in row.items()
                                                                  if k in opportunities.c}))
            except IntegrityError:
                again = find_existing(conn, [notice_id, caller_notice or "", sam_id or ""],
                                      [row.get("solicitation_number") or ""])
                if not again:
                    raise
                dup_id, dup = again[0], _duplicate(conn, again[0], again[1], sam_lookup, sam_detail)
                created_payload = None
            else:
                if caller_notice and caller_notice != notice_id:
                    remember_alias(conn, caller_notice, notice_id)
                if sam_id and sam_id != notice_id:
                    remember_alias(conn, sam_id, notice_id)
                scored = score_notice(row, profile)
                score = store_score(conn, row, profile, pid, scored)
                stored = _load(conn, notice_id) or row
                created_payload = _payload(stored, score, created=True, matched_on=None,
                                           sam_lookup=sam_lookup, sam_detail=sam_detail)
    if dup is not None:
        return 200, _with_linecard(dup, dup_id, store=False)
    return 201, _with_linecard(created_payload, notice_id, store=True)


def _with_linecard(payload: dict, notice_id: str, *, store: bool) -> dict:
    """Run the existing TD SYNNEX line-card tagger. A duplicate only reads it."""
    from . import linecard
    if store:
        payload["linecard"] = linecard.refresh(notice_id, force=True)
    else:
        payload["linecard"] = linecard.for_notice(notice_id, fresh=False)
    return payload
