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

from .config import BULK_CSV_URL, SAM_API_URL, ingest_set_asides, load_profiles, settings
from .db import engine, opportunities, opportunity_versions, runs, utcnow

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
        "set_aside_code": _clean(r.get("SetASideCode")),
        "set_aside": _clean(r.get("SetASide")),
        "response_deadline": parse_dt(r.get("ResponseDeadLine")),
        "naics": _clean(r.get("NaicsCode")),
        "psc": _clean(r.get("ClassificationCode")),
        "pop_city": _clean(r.get("PopCity")),
        "pop_state": _state(r.get("PopState")),
        "pop_zip": _clean(r.get("PopZip")),
        "office_state": _state(r.get("State")),
        "active": _clean(r.get("Active")),
        "contact_name": _clean(r.get("PrimaryContactFullname")),
        "contact_email": _clean(r.get("PrimaryContactEmail")),
        "contact_phone": _clean(r.get("PrimaryContactPhone")),
        "link": _clean(r.get("Link")) or f"https://sam.gov/opp/{r.get('NoticeId')}/view",
        "description": _clean(r.get("Description")),
        "source": "bulk_csv",
    }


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
        "set_aside_code": _clean(r.get("typeOfSetAside") or r.get("setAsideCode")),
        "set_aside": _clean(r.get("typeOfSetAsideDescription") or r.get("setAside")),
        "response_deadline": parse_dt(r.get("responseDeadLine") or r.get("reponseDeadLine")),
        "naics": _clean(r.get("naicsCode")),
        "psc": _clean(r.get("classificationCode")),
        "pop_city": _clean((pop.get("city") or {}).get("name")),
        "pop_state": _state((pop.get("state") or {}).get("code")),
        "pop_zip": _clean(pop.get("zip")),
        "office_state": _state(office.get("state")),
        "active": _clean(r.get("active")),
        "contact_name": _clean(poc.get("fullName") or poc.get("fullname")),
        "contact_email": _clean(poc.get("email")),
        "contact_phone": _clean(poc.get("phone")),
        "link": _clean(r.get("uiLink")) or f"https://sam.gov/opp/{r.get('noticeId')}/view",
        # The API returns a URL here, not text. We keep whatever the CSV gave us
        # if we already have it (see upsert) and fetch text only for shortlisted notices.
        "description": None,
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


def upsert(rows: Iterable[dict], allowed_set_asides: set[str]) -> dict:
    """Insert new notices, bump version on changed ones. Returns stats."""
    rows = (_fit(r) for r in rows)
    stats = {"seen": 0, "kept": 0, "new": 0, "updated": 0, "unchanged": 0}
    with engine.begin() as conn:
        existing = {
            r.notice_id: (r.content_hash, r.version, r.description)
            for r in conn.execute(select(
                opportunities.c.notice_id, opportunities.c.content_hash,
                opportunities.c.version, opportunities.c.description))
        }
        to_insert: list[dict] = []
        now = utcnow()
        for row in rows:
            stats["seen"] += 1
            if not row.get("notice_id") or row.get("set_aside_code") not in allowed_set_asides:
                continue
            stats["kept"] += 1
            prev = existing.get(row["notice_id"])
            if prev and row["description"] is None:
                row["description"] = prev[2]          # API rows don't carry text
            row["content_hash"] = content_hash(row)
            if prev is None:
                row.update(version=1, first_seen_at=now, updated_at=now)
                to_insert.append(row)
                existing[row["notice_id"]] = (row["content_hash"], 1, row["description"])
                stats["new"] += 1
                if len(to_insert) >= 500:
                    conn.execute(insert(opportunities), to_insert)
                    to_insert.clear()
            elif prev[0] != row["content_hash"]:
                _snapshot(conn, row["notice_id"], now)
                row.update(version=prev[1] + 1, updated_at=now)
                conn.execute(update(opportunities)
                             .where(opportunities.c.notice_id == row["notice_id"])
                             .values(**row))
                existing[row["notice_id"]] = (row["content_hash"], prev[1] + 1, row["description"])
                stats["updated"] += 1
            else:
                stats["unchanged"] += 1
        if to_insert:
            conn.execute(insert(opportunities), to_insert)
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
    stats = upsert(iter_csv(path), allowed)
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
    stats = upsert(rows, allowed)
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
