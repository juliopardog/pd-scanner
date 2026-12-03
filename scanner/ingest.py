"""Getting notices out of SAM.gov.

Two sources, one normalized shape:

1. Bulk CSV extract (primary). SAM.gov republishes every active notice daily
   (~04:30 UTC) as one ~200 MB CSV on S3: no API key, no rate limit, and it
   carries the full description text. We skip the download if the ETag hasn't
   changed since the last run.

2. Opportunities API v2 (optional delta). Needs SAM_API_KEY. Useful for
   catching notices posted since this morning's extract. The API caps requests
   per day (low for keys without an entity role), so we only ask for the last
   N days, one set-aside at a time, 1000 rows per page.
"""
from __future__ import annotations

import csv
import hashlib
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator

import httpx
from sqlalchemy import insert, select, update

from .config import (BULK_CSV_URL, SAM_API_URL, ingest_notice_types, ingest_set_asides, load_profiles,
                     settings)
from .db import engine, opportunities, opportunity_versions, runs, utcnow
from .identity import is_older_posting, key_for_row, material_changed, origin_key, parse_award

csv.field_size_limit(min(sys.maxsize, 2**31 - 1))

HASH_FIELDS = (
    "title", "type", "set_aside_code", "response_deadline", "naics", "psc",
    "pop_state", "pop_city", "description", "active",
)


# ---------------------------------------------------------------- parsing ---

def parse_dt(value: str | None) -> datetime | None:
    """Parse SAM dates and convert to UTC. Everything is stored as UTC because
    SQLite drops offsets (a 3pm EST deadline would otherwise become 3pm UTC)."""
    if not value or not value.strip():
        return None
    v = value.strip().replace("Z", "+00:00")
    for candidate in (v, v.replace(" ", "T")):
        try:
            dt = datetime.fromisoformat(candidate)
            dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            pass
    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(v[:10], fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def _clean(v) -> str | None:
    if v is None:
        return None
    v = str(v).strip()
    return v or None


def _state(v) -> str | None:
    """SAM uses 'GA' in most places but 'US-GA' / 'SZ-HH' style codes in some."""
    v = _clean(v)
    if not v:
        return None
    if "-" in v:
        prefix, _, rest = v.partition("-")
        return rest.upper() if prefix.upper() == "US" else v.upper()
    return v.upper()


def _set_aside(v) -> str | None:
    """'["SBA"]' -> 'SBA'; blank, NONE and '[""]' -> None (no set-aside)."""
    from .scoring import normalize_set_aside
    return normalize_set_aside(_clean(v))


def content_hash(row: dict) -> str:
    h = hashlib.sha256()
    for f in HASH_FIELDS:
        h.update(str(row.get(f) or "").encode("utf-8", "replace"))
        h.update(b"\x1f")
    return h.hexdigest()


def normalize_csv_row(r: dict) -> dict:
    return {
        "notice_id": _clean(r.get("NoticeId")),
        "solicitation_number": _clean(r.get("Sol#")),
        "title": _clean(r.get("Title")),
        "department": _clean(r.get("Department/Ind.Agency")),
        "subtier": _clean(r.get("Sub-Tier")),
        "office": _clean(r.get("Office")),
        "posted_at": parse_dt(r.get("PostedDate")),
        "type": _clean(r.get("Type")),
        "base_type": _clean(r.get("BaseType")) or _clean(r.get("Type")),
        "set_aside_code": _set_aside(r.get("SetASideCode")),
        "set_aside": _clean(r.get("SetASide")),
        "response_deadline": parse_dt(r.get("ResponseDeadLine")),
        "naics": _clean(r.get("NaicsCode")),
        "psc": _clean(r.get("ClassificationCode")),
        "pop_city": _clean(r.get("PopCity")),
        "pop_state": _state(r.get("PopState")),
        "pop_zip": _clean(r.get("PopZip")),
        "pop_country": _clean(r.get("PopCountry")),
        "office_state": _state(r.get("State")),
        "active": _clean(r.get("Active")),
        "contact_name": _clean(r.get("PrimaryContactFullname")),
        "contact_email": _clean(r.get("PrimaryContactEmail")),
        "contact_phone": _clean(r.get("PrimaryContactPhone")),
        "link": _clean(r.get("Link")) or f"https://sam.gov/opp/{r.get('NoticeId')}/view",
        "description": _clean(r.get("Description")),
        "award_amount": parse_award(r.get("Award$") or r.get("AwardAmount")),
        "source": "bulk_csv",
    }


def _api_award(raw: dict):
    award = raw.get("award")
    if isinstance(award, dict) and award.get("amount") not in (None, ""):
        return award.get("amount")
    return raw.get("awardAmount")


def normalize_api_row(r: dict) -> dict:
    pop = r.get("placeOfPerformance") or {}
    office = r.get("officeAddress") or {}
    poc = (r.get("pointOfContact") or [{}])[0] or {}
    path = (r.get("fullParentPathName") or "").split(".")
    return {
        "notice_id": _clean(r.get("noticeId")),
        "solicitation_number": _clean(r.get("solicitationNumber")),
        "title": _clean(r.get("title")),
        "department": _clean(path[0] if path else None),
        "subtier": _clean(path[1] if len(path) > 1 else None),
        "office": _clean(path[-1] if path else None),
        "posted_at": parse_dt(r.get("postedDate")),
        "type": _clean(r.get("type")),
        "base_type": _clean(r.get("baseType")) or _clean(r.get("type")),
        "set_aside_code": _set_aside(r.get("typeOfSetAside") or r.get("setAsideCode")),
        "set_aside": _clean(r.get("typeOfSetAsideDescription") or r.get("setAside")),
        "response_deadline": parse_dt(r.get("responseDeadLine") or r.get("reponseDeadLine")),
        "naics": _clean(r.get("naicsCode")),
        "psc": _clean(r.get("classificationCode")),
        "pop_city": _clean((pop.get("city") or {}).get("name")),
        "pop_state": _state((pop.get("state") or {}).get("code")),
        "pop_zip": _clean(pop.get("zip")),
        "pop_country": _clean((pop.get("country") or {}).get("code")),
        "office_state": _state(office.get("state")),
        "active": _clean(r.get("active")),
        "contact_name": _clean(poc.get("fullName") or poc.get("fullname")),
        "contact_email": _clean(poc.get("email")),
        "contact_phone": _clean(poc.get("phone")),
        "link": _clean(r.get("uiLink")) or f"https://sam.gov/opp/{r.get('noticeId')}/view",
        # The API returns a URL here, not text. We keep whatever the CSV gave us
        # if we already have it (see upsert) and fetch text only for shortlisted notices.
        "description": None,
        "award_amount": parse_award(_api_award(r)),
        "source": "api",
    }


# ----------------------------------------------------------------- upsert ---

_MAXLEN = {c.name: c.type.length for c in opportunities.columns
           if getattr(c.type, "length", None)}


def _fit(row: dict) -> dict:
    """Trim over-long text to the column size (Postgres enforces it; SQLite doesn't)."""
    for k, n in _MAXLEN.items():
        v = row.get(k)
        if isinstance(v, str) and len(v) > n:
            row[k] = v[:n]
    return row


def _jsonable(v):
    return v.isoformat() if isinstance(v, datetime) else v


def _snapshot(conn, notice_id: str, now: datetime) -> None:
    """Keep the content an amendment is about to overwrite (amendment history)."""
    old = conn.execute(select(opportunities.c.version, *[opportunities.c[f] for f in HASH_FIELDS])
                       .where(opportunities.c.notice_id == notice_id)).first()
    if old is None:
        return
    d = dict(old._mapping)
    version = d.pop("version") or 1
    if isinstance(d.get("response_deadline"), datetime) and d["response_deadline"].tzinfo is None:
        d["response_deadline"] = d["response_deadline"].replace(tzinfo=timezone.utc)
    conn.execute(insert(opportunity_versions).values(
        notice_id=notice_id, version=version, captured_at=now,
        snapshot={k: _jsonable(v) for k, v in d.items()}))


def _assignable(row: dict) -> dict:
    from .merge import UPDATABLE
    return {k: row[k] for k in UPDATABLE if k in row}


def _effective_type(row: dict) -> str:
    current = row.get("type") or ""
    return (row.get("base_type") or current) if current.startswith("Modification") else current


def upsert(rows: Iterable[dict], allowed_set_asides: set[str],
           notice_types: set[str] | None = None) -> dict:
    """Insert new solicitations. A new SAM notice id for one we already have
    (same solicitation number and agency) updates that row instead of inserting
    another. Description-only edits bump `version` but not `alert_version`.

    A row is kept when its set-aside is one a profile targets, or (intake
    widening) when its notice type is one a profile targets, whatever the
    set-aside (`notice_types`; scoring then decides), or when it updates a notice
    we already store (an award or cancellation of a tracked notice)."""
    notice_types = notice_types or set()
    from .merge import merge_duplicate_solicitations, remember_alias

    rows = (_fit(r) for r in rows)
    stats = {"seen": 0, "kept": 0, "new": 0, "updated": 0, "unchanged": 0, "linked": 0}
    with engine.begin() as conn:
        stored = {r.notice_id: dict(r._mapping) for r in conn.execute(select(opportunities))}
        sol_index: dict[tuple, str] = {}
        for rec in stored.values():
            key = key_for_row(rec)
            if key is None:
                continue
            current = sol_index.get(key)
            if current is None or origin_key(rec) < origin_key(stored[current]):
                sol_index[key] = rec["notice_id"]
        to_insert: list[dict] = []
        now = utcnow()

        def flush() -> None:
            if to_insert:
                conn.execute(insert(opportunities), to_insert)
                to_insert.clear()

        for row in rows:
            stats["seen"] += 1
            if not row.get("notice_id"):
                continue
            key = key_for_row(row)
            canonical_id = row["notice_id"] if row["notice_id"] in stored else None
            if canonical_id is None and key is not None:
                canonical_id = sol_index.get(key)
            if (canonical_id is None and row.get("set_aside_code") not in allowed_set_asides
                    and _effective_type(row) not in notice_types):
                continue
            stats["kept"] += 1
            for carry in ("version", "alert_version", "first_seen_at", "updated_at"):
                row.pop(carry, None)

            if canonical_id is None:
                row["content_hash"] = content_hash(row)
                row["sam_notice_id"] = row["notice_id"]
                values = _assignable(row)
                values.update(notice_id=row["notice_id"], version=1, alert_version=1,
                              sam_notice_id=row["notice_id"], first_seen_at=now, updated_at=now)
                to_insert.append(values)
                stored[row["notice_id"]] = dict(values)
                if key is not None:
                    sol_index[key] = row["notice_id"]
                stats["new"] += 1
                if len(to_insert) >= 500:
                    flush()
                continue

            prev = stored[canonical_id]
            same_notice = canonical_id == row["notice_id"]
            if not same_notice and is_older_posting(row.get("posted_at"), prev.get("posted_at")):
                remember_alias(conn, row["notice_id"], canonical_id)
                stats["linked"] += 1
                stats["unchanged"] += 1
                continue
            # The original notice id stays in later CSV extracts. Once a newer
            # posting is the record, don't let that older row overwrite it.
            if (same_notice and prev.get("sam_notice_id") not in (None, "", row["notice_id"])
                    and is_older_posting(row.get("posted_at"), prev.get("posted_at"))):
                stats["unchanged"] += 1
                continue
            if row.get("description") is None:
                row["description"] = prev.get("description")
            # The search API omits award dollars. An empty value there is "not
            # in this payload", not "the award was withdrawn". The bulk CSV is
            # the full record, so an empty Award$ there is real.
            if row.get("award_amount") is None and (row.get("source") == "api" or "award_amount" not in row):
                row["award_amount"] = prev.get("award_amount")
            row["content_hash"] = content_hash(row)
            row["sam_notice_id"] = row["notice_id"]
            hash_changed = prev.get("content_hash") != row["content_hash"]
            material = material_changed(prev, row)
            # The daily CSV repeats an amendment we already folded in. Same
            # notice id, same text: nothing to do. A different notice id with
            # the same text still counts (its files may be new).
            already = (not same_notice and prev.get("sam_notice_id") == row["notice_id"]
                       and not hash_changed and not material)
            if not hash_changed and not material and (same_notice or already):
                # pop_country is not hashed (adding it would re-version every
                # stored notice); fill it in quietly when SAM provides it.
                if same_notice and row.get("pop_country") and prev.get("pop_country") != row["pop_country"]:
                    conn.execute(update(opportunities).where(opportunities.c.notice_id == canonical_id)
                                 .values(pop_country=row["pop_country"]))
                    prev["pop_country"] = row["pop_country"]
                stats["unchanged"] += 1
                continue
            flush()
            _snapshot(conn, canonical_id, now)
            version = (prev.get("version") or 1) + 1
            alert = (prev.get("alert_version") or prev.get("version") or 1) + (1 if material else 0)
            values = _assignable(row)
            values.update(version=version, alert_version=alert, updated_at=now,
                          sam_notice_id=row["sam_notice_id"])
            conn.execute(update(opportunities).where(opportunities.c.notice_id == canonical_id).values(**values))
            if not same_notice:
                remember_alias(conn, row["notice_id"], canonical_id)
                stats["linked"] += 1
            stored[canonical_id] = {**prev, **values, "notice_id": canonical_id}
            if key is not None:
                sol_index[key] = canonical_id
            stats["updated"] += 1
        flush()
    merged = merge_duplicate_solicitations()
    stats["duplicates_merged"] = merged["removed"]
    return stats


# --------------------------------------------------------------- bulk CSV ---

def _last_etag() -> str | None:
    with engine.connect() as conn:
        row = conn.execute(
            select(runs.c.source_etag)
            .where(runs.c.job == "ingest_bulk", runs.c.status == "ok")
            .order_by(runs.c.id.desc()).limit(1)
        ).first()
    return row[0] if row else None


def iter_csv(path: Path) -> Iterator[dict]:
    # The extract is mostly UTF-8 with some Windows-1252 bytes; never crash on it.
    with open(path, "r", encoding="utf-8", errors="replace", newline="") as fh:
        for r in csv.DictReader(fh):
            yield normalize_csv_row(r)


def ingest_bulk(force: bool = False, local_file: Path | None = None) -> dict:
    profiles = load_profiles()
    allowed = ingest_set_asides(profiles)
    types = ingest_notice_types(profiles)
    started = utcnow()
    etag = None
    path = local_file
    if path is None:
        head = httpx.head(BULK_CSV_URL, timeout=60)
        head.raise_for_status()
        etag = head.headers.get("etag", "").strip('"')
        if not force and etag and etag == _last_etag():
            _log_run("ingest_bulk", started, "skipped", {"reason": "etag unchanged"}, etag)
            return {"skipped": "extract unchanged since last run", "etag": etag}
        path = settings.data_dir / "ContractOpportunitiesFullCSV.csv"
        tmp = path.with_suffix(".part")
        with httpx.stream("GET", BULK_CSV_URL, timeout=600) as resp:
            resp.raise_for_status()
            with open(tmp, "wb") as out:
                for chunk in resp.iter_bytes(1 << 20):
                    out.write(chunk)
        tmp.replace(path)
    stats = upsert(iter_csv(path), allowed, types)
    stats["file"] = str(path)
    _log_run("ingest_bulk", started, "ok", stats, etag)
    return stats


# -------------------------------------------------------------------- API ---

def api_budget() -> dict:
    """How many SAM.gov API calls the scanner has used today (UTC) and may still use.

    The daily bulk CSV is the backbone; the API only adds same-day freshness, so it
    gets a small fixed allowance (SAM_API_DAILY_CALLS) spread across the day. That
    keeps the rest of a shared key's quota free for the bots.
    """
    now = datetime.now(timezone.utc)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    limit = max(settings.sam_api_daily_calls, 0)
    used, last = 0, None
    with engine.connect() as conn:
        for started, stats in conn.execute(
            select(runs.c.started_at, runs.c.stats).where(runs.c.job == "ingest_api")
            .order_by(runs.c.id.desc()).limit(200)
        ):
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            n = (stats or {}).get("requests", 0)
            if n and last is None:
                last = started
            if started >= day_start:
                used += n
    return {"limit": limit, "used": used, "left": max(limit - used, 0), "last_call": last}


def ingest_api(days: int = 1) -> dict:
    """One unfiltered query per run (set-asides are filtered locally), within budget."""
    if not settings.sam_api_key:
        return {"skipped": "SAM_API_KEY not set"}
    budget = api_budget()
    if budget["left"] <= 0:
        return {"skipped": f"daily API allowance used ({budget['used']}/{budget['limit']})"}
    # Spread the allowance over the day instead of burning it on the first runs.
    gap = timedelta(hours=24 / budget["limit"])
    if budget["last_call"] and datetime.now(timezone.utc) - budget["last_call"] < gap:
        return {"skipped": f"last API call under {gap.total_seconds() / 3600:g}h ago",
                "used_today": f"{budget['used']}/{budget['limit']}"}
    profiles = load_profiles()
    allowed = ingest_set_asides(profiles)
    types = ingest_notice_types(profiles)
    started = utcnow()
    today = datetime.now(timezone.utc)
    params_base = {
        "api_key": settings.sam_api_key,
        "postedFrom": (today - timedelta(days=days)).strftime("%m/%d/%Y"),
        "postedTo": today.strftime("%m/%d/%Y"),
        "limit": 1000,
    }
    rows: list[dict] = []
    requests_made = 0
    offset = 0
    with httpx.Client(timeout=60) as client:
        while requests_made < budget["left"]:
            resp = client.get(SAM_API_URL, params={**params_base, "offset": offset})
            requests_made += 1
            if resp.status_code == 404:
                break
            if resp.status_code == 429:
                _log_run("ingest_api", started, "rate_limited", {"requests": requests_made})
                raise RuntimeError("SAM.gov API daily limit reached; bulk CSV still covers you")
            resp.raise_for_status()
            body = resp.json()
            batch = body.get("opportunitiesData") or []
            rows.extend(normalize_api_row(r) for r in batch)
            offset += 1
            if len(batch) < 1000 or offset * 1000 >= body.get("totalRecords", 0):
                break
            time.sleep(1)
    stats = upsert(rows, allowed, types)
    stats["requests"] = requests_made
    _log_run("ingest_api", started, "ok", stats)
    return stats


def fetch_description(notice_id: str, desc_url: str) -> str | None:
    """API descriptions are a URL that needs the key appended."""
    if not settings.sam_api_key:
        return None
    resp = httpx.get(desc_url, params={"api_key": settings.sam_api_key}, timeout=60)
    if resp.status_code != 200:
        return None
    try:
        return resp.json().get("description")
    except ValueError:
        return resp.text


def _log_run(job: str, started, status: str, stats: dict, etag: str | None = None) -> None:
    with engine.begin() as conn:
        conn.execute(insert(runs).values(
            job=job, started_at=started, finished_at=utcnow(),
            status=status, stats=stats, source_etag=etag))
