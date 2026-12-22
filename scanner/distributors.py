"""Distributor credit lines and the quote requests logged against them.

Pardo buys product through a handful of distributors. TD SYNNEX is the live
Net-30 line ($25,000). Ingram Micro, Carahsoft, BlueStar, Arrow and Climb are
on the list as pending until a limit is entered.

Headroom is computed, never stored:

* **committed** — quotes in ``committed`` or ``ordered`` (the line is in use)
* **pending** — quotes in ``requested`` or ``quoted`` (a price is in the pipeline)
* **remaining** — credit limit minus committed
* **projected** — remaining minus pending
* **over the line** — committed is above the limit
* **tight** — not over, but committed is 80% or more of the limit, or the
  pending quotes would push the line over

``paid``, ``expired``, ``declined`` and ``canceled`` free the line. A quote is
never deleted; cancel or decline it. Nothing here writes a lead's status,
score, bucket or labels.

Dates without a time are Eastern (``SCANNER_TZ``). An expiration date means
the end of that day. A "requested on" date means noon that day.
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import func, insert, select, update
from sqlalchemy.exc import IntegrityError

from .config import settings
from .db import (
    as_utc, distributor_lines, distributor_quotes, engine, notice_aliases, opportunities, utcnow,
)
from .untrusted import label

LINE_STATUSES = ("active", "pending", "inactive")
QUOTE_STATUSES = (
    "requested", "quoted", "committed", "ordered", "paid", "expired", "declined", "canceled",
)
COMMITTED_STATUSES = ("committed", "ordered")
PENDING_STATUSES = ("requested", "quoted")
# These do not consume the line.
RELEASED_STATUSES = ("paid", "expired", "declined", "canceled")
# A quote that has reached a price also records quoted_at when that stamp is empty.
QUOTED_OR_LATER = ("quoted", "committed", "ordered", "paid")

TIGHT_RATIO = Decimal("0.8")
MONEY = Decimal("0.01")
PCT = Decimal("0.1")
MAX_MONEY = Decimal("1000000000")
CENT = Decimal("0.01")

# Seeded once. A later startup inserts a missing slug and leaves every existing
# row alone, including a limit or note Julio already edited.
SEED_LINES: tuple[dict[str, Any], ...] = (
    {"slug": "td-synnex", "name": "TD SYNNEX", "credit_limit": Decimal("25000"), "terms": "Net-30", "status": "active"},
    {"slug": "ingram", "name": "Ingram Micro", "credit_limit": Decimal("0"), "terms": "Net-30", "status": "pending"},
    {"slug": "carahsoft", "name": "Carahsoft", "credit_limit": Decimal("0"), "terms": "Net-30", "status": "pending"},
    {"slug": "bluestar", "name": "BlueStar", "credit_limit": Decimal("0"), "terms": "Net-30", "status": "pending"},
    {"slug": "arrow", "name": "Arrow", "credit_limit": Decimal("0"), "terms": "Net-30", "status": "pending"},
    {"slug": "climb", "name": "Climb", "credit_limit": Decimal("0"), "terms": "Net-30", "status": "pending"},
)

LINE_FIELDS = {
    "name", "slug", "credit_limit", "terms", "status", "account_ref", "rep_name", "rep_email", "notes",
    "brands",
}
MAX_BRANDS = 300
QUOTE_FIELDS = {
    "notice_id", "distributor_id", "distributor_slug", "status", "quote_amount", "terms", "quote_ref",
    "requested_at", "quoted_at", "expires_at", "notes",
}
QUOTE_PATCH_FIELDS = {
    "status", "quote_amount", "terms", "quote_ref", "requested_at", "quoted_at", "expires_at", "notes",
}
_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class DistributorError(Exception):
    def __init__(self, status: int, message: str):
        self.status = status
        self.message = message
        super().__init__(message)


def _tz() -> ZoneInfo:
    try:
        return ZoneInfo(settings.tz or "America/New_York")
    except Exception:
        return ZoneInfo("America/New_York")


def _dec(v: Any) -> Decimal:
    if v is None:
        return Decimal("0")
    if isinstance(v, Decimal):
        return v
    try:
        return Decimal(str(v))
    except (InvalidOperation, ValueError):
        return Decimal("0")


def _money(v: Any) -> Decimal:
    return _dec(v).quantize(MONEY, rounding=ROUND_HALF_UP)


def _money_out(v: Any) -> float:
    return float(_money(v))


def _opt_money_out(v: Any) -> Optional[float]:
    if v is None:
        return None
    return _money_out(v)


def _iso(v: Any) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, str):
        try:
            v = datetime.fromisoformat(v.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError:
            return v
    if isinstance(v, datetime):
        return as_utc(v).isoformat()
    return None


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    return (s[:64] or "line")


def headroom(credit_limit: Any, committed: Any, pending: Any) -> dict[str, Any]:
    """Live Net-30 figures for one line or for the whole portfolio.

    ``utilization_pct`` is null when the limit is zero (there is nothing to
    divide by). ``over_limit`` is committed spend above the limit.
    ``tight_headroom`` is the warning before that: 80% committed, or pending
    quotes that would cross the limit.
    """
    limit = _money(credit_limit)
    committed_d = _money(committed)
    pending_d = _money(pending)
    remaining = (limit - committed_d).quantize(MONEY, rounding=ROUND_HALF_UP)
    projected = (remaining - pending_d).quantize(MONEY, rounding=ROUND_HALF_UP)
    if limit > 0:
        ratio = committed_d / limit
        utilization: Optional[Decimal] = (ratio * Decimal(100)).quantize(PCT, rounding=ROUND_HALF_UP)
    else:
        ratio = None
        utilization = None
    over = committed_d > limit
    tight = (not over) and ((ratio is not None and ratio >= TIGHT_RATIO) or projected < 0)
    return {
        "committed_amount": float(committed_d),
        "pending_amount": float(pending_d),
        "remaining_headroom": float(remaining),
        "projected_headroom": float(projected),
        "utilization_pct": float(utilization) if utilization is not None else None,
        "over_limit": over,
        "tight_headroom": tight,
    }


def _blank(v: Any) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def _text(v: Any, field: str, limit: int, *, required: bool = False) -> Optional[str]:
    if _blank(v):
        if required:
            raise DistributorError(422, f"{field} is required.")
        return None
    if not isinstance(v, str):
        v = str(v)
    s = v.strip()
    if len(s) > limit:
        raise DistributorError(422, f"{field} must be {limit} characters or fewer.")
    return s


def _money_in(v: Any, field: str, *, required: bool = False) -> Optional[Decimal]:
    if _blank(v):
        if required:
            raise DistributorError(422, f"{field} is required.")
        return None
    if isinstance(v, bool):
        raise DistributorError(422, f"{field} must be a number, for example 12500 or \"$12,500.00\".")
    try:
        d = Decimal(v.replace("$", "").replace(",", "").strip()) if isinstance(v, str) else Decimal(str(v))
    except (InvalidOperation, ValueError, TypeError):
        raise DistributorError(422, f"{field} must be a number, for example 12500 or \"$12,500.00\".") from None
    if not d.is_finite():
        raise DistributorError(422, f"{field} must be a number.")
    if d < 0:
        raise DistributorError(422, f"{field} must be 0 or more.")
    if d > MAX_MONEY:
        raise DistributorError(422, f"{field} is too large.")
    return d.quantize(CENT, rounding=ROUND_HALF_UP)


def _status(v: Any, allowed: tuple[str, ...], field: str) -> str:
    if _blank(v) or not isinstance(v, str):
        raise DistributorError(422, f"{field} must be one of: {', '.join(allowed)}.")
    s = v.strip().lower().replace("cancelled", "canceled")
    if s not in allowed:
        raise DistributorError(422, f"{field} must be one of: {', '.join(allowed)}.")
    return s


def _email(v: Any) -> Optional[str]:
    if _blank(v):
        return None
    s = str(v).strip()
    if len(s) > 320 or any(c.isspace() for c in s) or s.count("@") != 1 or s.startswith("@") or s.endswith("@"):
        raise DistributorError(422, "rep_email must look like a name@domain address.")
    return s


def _slug_in(v: Any) -> str:
    s = _text(v, "slug", 64, required=True)
    assert s is not None
    s = s.lower()
    if not _SLUG.match(s):
        raise DistributorError(422, "slug must be lowercase words separated by hyphens, for example td-synnex.")
    return s


def _end_of_day(d: date) -> datetime:
    return datetime.combine(d, time(23, 59, 59), tzinfo=_tz()).astimezone(timezone.utc)


def _noon(d: date) -> datetime:
    return datetime.combine(d, time(12, 0), tzinfo=_tz()).astimezone(timezone.utc)


def parse_when(v: Any, field: str, *, deadline: bool) -> Optional[datetime]:
    """A calendar date is Eastern. Deadlines land at 11:59:59 PM; other dates at noon.

    A date-time with no offset is UTC, matching the rest of the API.
    """
    if _blank(v):
        return None
    if isinstance(v, datetime):
        dt = v
    elif isinstance(v, date):
        return _end_of_day(v) if deadline else _noon(v)
    elif isinstance(v, str):
        s = v.strip()
        if _DATE.match(s):
            try:
                d = date.fromisoformat(s)
            except ValueError:
                raise DistributorError(422, f"{field} is not a real date.") from None
            return _end_of_day(d) if deadline else _noon(d)
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError:
            raise DistributorError(
                422, f"{field} must be a date (2026-12-15) or an ISO date-time (2026-12-15T15:00:00-05:00)."
            ) from None
    else:
        raise DistributorError(422, f"{field} must be a date or an ISO date-time.")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return as_utc(dt)


def clean_line(raw: dict, *, partial: bool) -> dict:
    unknown = sorted(set(raw) - LINE_FIELDS)
    if unknown:
        raise DistributorError(422, f"unknown field(s): {', '.join(unknown)}.")
    if not partial and _blank(raw.get("name")):
        raise DistributorError(422, "name is required, for example TD SYNNEX.")
    out: dict[str, Any] = {}
    for key, value in raw.items():
        if key == "name":
            if _blank(value):
                raise DistributorError(422, "name cannot be cleared.")
            out["name"] = _text(value, "name", 255, required=True)
        elif key == "slug":
            if partial:
                raise DistributorError(422, "slug stays put. Add a new line if the short name should change.")
            if not _blank(value):
                out["slug"] = _slug_in(value)
        elif key == "credit_limit":
            amount = _money_in(value, "credit_limit", required=True)
            if amount is None:
                raise DistributorError(422, "credit_limit is required.")
            out["credit_limit"] = amount
        elif key == "terms":
            if _blank(value):
                raise DistributorError(422, "terms cannot be blank. Net-30 is the usual value.")
            out["terms"] = _text(value, "terms", 32, required=True)
        elif key == "status":
            out["status"] = _status(value, LINE_STATUSES, "status")
        elif key == "account_ref":
            out["account_ref"] = _text(value, "account_ref", 128)
        elif key == "rep_name":
            out["rep_name"] = _text(value, "rep_name", 255)
        elif key == "rep_email":
            out["rep_email"] = _email(value)
        elif key == "notes":
            out["notes"] = _text(value, "notes", 4000)
        elif key == "brands":
            out["brands"] = clean_brands(value)
    if not partial:
        out.setdefault("credit_limit", Decimal("0"))
        out.setdefault("terms", "Net-30")
        out.setdefault("status", "pending")
    return out


def clean_quote(raw: dict, *, partial: bool) -> dict:
    allowed = QUOTE_PATCH_FIELDS if partial else QUOTE_FIELDS
    unknown = sorted(set(raw) - allowed)
    if unknown:
        if any(k in unknown for k in ("notice_id", "distributor_id", "distributor_slug")):
            raise DistributorError(
                422, "A quote stays on its notice and distributor. Set status to canceled and log a new one."
            )
        raise DistributorError(422, f"unknown field(s): {', '.join(unknown)}.")
    if not partial:
        if _blank(raw.get("notice_id")):
            raise DistributorError(422, "notice_id is required.")
        if raw.get("distributor_id") is None and _blank(raw.get("distributor_slug")):
            raise DistributorError(422, "distributor_id is required. GET /api/distributors lists the ids.")
    out: dict[str, Any] = {}
    for key, value in raw.items():
        if key == "notice_id":
            out["notice_id"] = _text(value, "notice_id", 64, required=True)
        elif key == "distributor_id":
            if value is None or value is False or isinstance(value, bool):
                raise DistributorError(422, "distributor_id must be the id from GET /api/distributors.")
            try:
                out["distributor_id"] = int(value)
            except (TypeError, ValueError):
                raise DistributorError(422, "distributor_id must be the id from GET /api/distributors.") from None
            if out["distributor_id"] < 1:
                raise DistributorError(422, "distributor_id must be the id from GET /api/distributors.")
        elif key == "distributor_slug":
            if not _blank(value):
                out["distributor_slug"] = _slug_in(value)
        elif key == "status":
            out["status"] = _status(value, QUOTE_STATUSES, "status")
        elif key == "quote_amount":
            out["quote_amount"] = _money_in(value, "quote_amount")
        elif key == "terms":
            out["terms"] = _text(value, "terms", 32)
        elif key == "quote_ref":
            out["quote_ref"] = _text(value, "quote_ref", 128)
        elif key in ("requested_at", "quoted_at"):
            out[key] = parse_when(value, key, deadline=False)
        elif key == "expires_at":
            out["expires_at"] = parse_when(value, "expires_at", deadline=True)
        elif key == "notes":
            out["notes"] = _text(value, "notes", 4000)
    if not partial:
        out.setdefault("status", "requested")
    if not out and partial:
        raise DistributorError(422, "Send at least one field to change.")
    return out


def _unique_slug(conn, base: str) -> str:
    slug = base[:64] or "line"
    n = 2
    while conn.execute(select(distributor_lines.c.id).where(distributor_lines.c.slug == slug)).first():
        suffix = f"-{n}"
        slug = (base[: 64 - len(suffix)] or "line") + suffix
        n += 1
        if n > 50:
            raise DistributorError(409, "Could not make a unique short name for this distributor.")
    return slug


def _canonical_notice(conn, notice_id: str) -> Optional[str]:
    hit = conn.execute(
        select(opportunities.c.notice_id).where(opportunities.c.notice_id == notice_id)
    ).scalar()
    if hit:
        return hit
    return conn.execute(
        select(notice_aliases.c.notice_id).where(notice_aliases.c.sam_notice_id == notice_id)
    ).scalar()


def _require_notice(conn, notice_id: str) -> str:
    canon = _canonical_notice(conn, notice_id)
    if not canon:
        raise DistributorError(
            404, f"No notice with id {notice_id}. Open the notice in Opportunity Command and use that id."
        )
    return canon


def _line_row(conn, distributor_id: Optional[int] = None, slug: Optional[str] = None):
    if distributor_id is not None:
        row = conn.execute(
            select(distributor_lines).where(distributor_lines.c.id == distributor_id)
        ).first()
        if row is None:
            raise DistributorError(
                404, f"No distributor line with id {distributor_id}. GET /api/distributors lists them."
            )
        if slug and row.slug != slug:
            raise DistributorError(422, "distributor_id and distributor_slug point at different credit lines.")
        return row
    if slug:
        row = conn.execute(select(distributor_lines).where(distributor_lines.c.slug == slug)).first()
        if row is None:
            raise DistributorError(
                404, f"No distributor line with slug {slug}. GET /api/distributors lists them."
            )
        return row
    raise DistributorError(422, "distributor_id is required. GET /api/distributors lists the ids.")


def _status_sums(conn) -> dict[int, dict[str, tuple[Decimal, int]]]:
    """distributor id -> status -> (amount, count). Null amounts add zero."""
    rows = conn.execute(
        select(
            distributor_quotes.c.distributor_id,
            distributor_quotes.c.status,
            func.coalesce(func.sum(distributor_quotes.c.quote_amount), 0),
            func.count(),
        ).group_by(distributor_quotes.c.distributor_id, distributor_quotes.c.status)
    )
    out: dict[int, dict[str, tuple[Decimal, int]]] = {}
    for distributor_id, status, amount, count in rows:
        out.setdefault(int(distributor_id), {})[status] = (_money(amount), int(count))
    return out


def clean_brands(value: Any) -> Optional[str]:
    """Brands a distributor carries, one per line or comma separated, as stored
    text (one per line, duplicates dropped). None or empty clears the list."""
    if value is None:
        return None
    items = value if isinstance(value, list) else re.split(r"[,\n;]+", str(value))
    out: list[str] = []
    seen: set[str] = set()
    for b in items:
        b = re.sub(r"\s+", " ", str(b)).strip()
        if not b:
            continue
        if len(b) > 80:
            raise DistributorError(422, "Each brand name must be 80 characters or fewer.")
        if b.lower() not in seen:
            seen.add(b.lower())
            out.append(b)
    if len(out) > MAX_BRANDS:
        raise DistributorError(422, f"List at most {MAX_BRANDS} brands per distributor.")
    return "\n".join(out) or None


def brand_list(text: Optional[str]) -> list[str]:
    return [b for b in (text or "").split("\n") if b.strip()]


def active_brands() -> dict[str, str]:
    """{brand: distributor name} for every brand an ACTIVE distributor carries.
    A pending or inactive account sources nothing yet."""
    out: dict[str, str] = {}
    with engine.connect() as conn:
        for r in conn.execute(select(distributor_lines.c.name, distributor_lines.c.brands)
                              .where(distributor_lines.c.status == "active")
                              .order_by(distributor_lines.c.id)):
            for b in brand_list(r.brands):
                out.setdefault(b, r.name)
    return out


def _counts(by_status: dict[str, tuple[Decimal, int]]) -> dict[str, int]:
    counts = {s: 0 for s in QUOTE_STATUSES}
    total = 0
    for status, (_amount, count) in by_status.items():
        if status in counts:
            counts[status] = count
        total += count
    counts["total"] = total
    return counts


def _sum_statuses(by_status: dict[str, tuple[Decimal, int]], names: tuple[str, ...]) -> Decimal:
    total = Decimal("0")
    for name in names:
        if name in by_status:
            total += by_status[name][0]
    return total


def _line_dict(row, by_status: dict[str, tuple[Decimal, int]]) -> dict[str, Any]:
    d = dict(row._mapping)
    metrics = headroom(
        d["credit_limit"],
        _sum_statuses(by_status, COMMITTED_STATUSES),
        _sum_statuses(by_status, PENDING_STATUSES),
    )
    return {
        "id": d["id"],
        "slug": d["slug"],
        "name": d["name"],
        "credit_limit": _money_out(d["credit_limit"]),
        "terms": d["terms"],
        "status": d["status"],
        "account_ref": d.get("account_ref"),
        "rep_name": d.get("rep_name"),
        "rep_email": d.get("rep_email"),
        "notes": d.get("notes"),
        "brands": brand_list(d.get("brands")),
        "created_at": _iso(d.get("created_at")),
        "updated_at": _iso(d.get("updated_at")),
        "quote_counts": _counts(by_status),
        **metrics,
    }


def _totals(items: list[dict]) -> dict[str, Any]:
    limit = sum((_dec(i["credit_limit"]) for i in items), Decimal("0"))
    committed = sum((_dec(i["committed_amount"]) for i in items), Decimal("0"))
    pending = sum((_dec(i["pending_amount"]) for i in items), Decimal("0"))
    out = headroom(limit, committed, pending)
    out["credit_limit"] = _money_out(limit)
    out["line_count"] = len(items)
    out["active_count"] = sum(1 for i in items if i["status"] == "active")
    out["quote_count"] = sum(int(i["quote_counts"]["total"]) for i in items)
    return out


def portfolio() -> dict[str, Any]:
    """Every credit line, oldest first, with live headroom and portfolio totals."""
    with engine.connect() as conn:
        rows = list(conn.execute(select(distributor_lines).order_by(distributor_lines.c.id)))
        sums = _status_sums(conn)
    items = [_line_dict(row, sums.get(row.id, {})) for row in rows]
    return {"distributors": items, "totals": _totals(items)}


def get_line(distributor_id: int) -> dict[str, Any]:
    data = portfolio()
    for item in data["distributors"]:
        if item["id"] == distributor_id:
            return item
    raise DistributorError(
        404, f"No distributor line with id {distributor_id}. GET /api/distributors lists them."
    )


def seed_lines() -> int:
    """Insert any seeded distributor that is not already stored. Returns how many were added.

    Safe to run on every startup. An existing slug is left completely alone, so a
    limit, rep or note Julio edited is never reset. Never touches a lead.
    """
    inserted = 0
    with engine.begin() as conn:
        have = {
            row.slug
            for row in conn.execute(select(distributor_lines.c.slug))
        }
        now = utcnow()
        for spec in SEED_LINES:
            if spec["slug"] in have:
                continue
            conn.execute(insert(distributor_lines).values(
                slug=spec["slug"],
                name=spec["name"],
                credit_limit=spec["credit_limit"],
                terms=spec["terms"],
                status=spec["status"],
                created_at=now,
                updated_at=now,
            ))
            inserted += 1
            have.add(spec["slug"])
    return inserted


def create_line(raw: dict) -> dict[str, Any]:
    data = clean_line(raw, partial=False)
    now = utcnow()
    try:
        with engine.begin() as conn:
            slug = data.pop("slug", None)
            if slug:
                if conn.execute(select(distributor_lines.c.id).where(distributor_lines.c.slug == slug)).first():
                    raise DistributorError(
                        409,
                        f"A credit line with slug {slug} already exists. "
                        "PATCH /api/distributors/{id} to change the limit, status or notes.",
                    )
            else:
                slug = _unique_slug(conn, slugify(data["name"]))
            new_id = conn.execute(insert(distributor_lines).values(
                slug=slug,
                name=data["name"],
                credit_limit=data["credit_limit"],
                terms=data["terms"],
                status=data["status"],
                account_ref=data.get("account_ref"),
                rep_name=data.get("rep_name"),
                rep_email=data.get("rep_email"),
                notes=data.get("notes"),
                brands=data.get("brands"),
                created_at=now,
                updated_at=now,
            )).inserted_primary_key[0]
    except IntegrityError:
        raise DistributorError(
            409, "A credit line with that short name already exists. PATCH it instead of adding a second one."
        ) from None
    return get_line(int(new_id))


def update_line(distributor_id: int, raw: dict) -> dict[str, Any]:
    data = clean_line(raw, partial=True)
    if not data:
        raise DistributorError(422, "Send at least one field to change.")
    data["updated_at"] = utcnow()
    with engine.begin() as conn:
        _line_row(conn, distributor_id=distributor_id)
        conn.execute(
            update(distributor_lines).where(distributor_lines.c.id == distributor_id).values(**data)
        )
    return get_line(distributor_id)


def _quote_dict(row) -> dict[str, Any]:
    d = dict(row._mapping)
    return {
        "id": d["id"],
        "notice_id": d["notice_id"],
        "notice_title": d.get("notice_title"),
        "solicitation_number": d.get("solicitation_number"),
        "distributor_id": d["distributor_id"],
        "distributor_name": d.get("distributor_name"),
        "distributor_slug": d.get("distributor_slug"),
        "status": d["status"],
        "quote_amount": _opt_money_out(d.get("quote_amount")),
        "terms": d.get("terms"),
        "quote_ref": d.get("quote_ref"),
        "requested_at": _iso(d.get("requested_at")),
        "quoted_at": _iso(d.get("quoted_at")),
        "expires_at": _iso(d.get("expires_at")),
        "notes": d.get("notes"),
        "created_by": d.get("created_by"),
        "created_at": _iso(d.get("created_at")),
        "updated_at": _iso(d.get("updated_at")),
    }


def _quote_query():
    return (
        select(
            distributor_quotes,
            distributor_lines.c.name.label("distributor_name"),
            distributor_lines.c.slug.label("distributor_slug"),
            opportunities.c.title.label("notice_title"),
            opportunities.c.solicitation_number.label("solicitation_number"),
        )
        .join(distributor_lines, distributor_lines.c.id == distributor_quotes.c.distributor_id)
        .join(opportunities, opportunities.c.notice_id == distributor_quotes.c.notice_id)
    )


def _one_quote(conn, quote_id: int) -> dict[str, Any]:
    row = conn.execute(_quote_query().where(distributor_quotes.c.id == quote_id)).first()
    if row is None:
        raise DistributorError(
            404, f"No quote with id {quote_id}. GET /api/distributor-quotes lists them."
        )
    return label(_quote_dict(row), ("notice_title", "solicitation_number"))


def list_quotes(
    *,
    notice_id: Optional[str] = None,
    distributor_id: Optional[int] = None,
    status: Optional[str] = None,
) -> dict[str, Any]:
    with engine.connect() as conn:
        q = _quote_query()
        if notice_id is not None and str(notice_id).strip():
            canon = _require_notice(conn, str(notice_id).strip())
            q = q.where(distributor_quotes.c.notice_id == canon)
        if distributor_id is not None:
            _line_row(conn, distributor_id=distributor_id)
            q = q.where(distributor_quotes.c.distributor_id == distributor_id)
        if status is not None and str(status).strip():
            q = q.where(distributor_quotes.c.status == _status(status, QUOTE_STATUSES, "status"))
        rows = conn.execute(
            q.order_by(distributor_quotes.c.created_at.desc(), distributor_quotes.c.id.desc())
        ).all()
    items = [_quote_dict(row) for row in rows]
    # Notice title and solicitation number are agency text.
    return label(
        {"quotes": items, "total": len(items)},
        ("quotes[].notice_title", "quotes[].solicitation_number"),
    )


def create_quote(who: str, raw: dict) -> dict[str, Any]:
    data = clean_quote(raw, partial=False)
    now = utcnow()
    status = data["status"]
    with engine.begin() as conn:
        notice_id = _require_notice(conn, data["notice_id"])
        line = _line_row(conn, distributor_id=data.get("distributor_id"), slug=data.get("distributor_slug"))
        requested_at = data.get("requested_at") or now
        quoted_at = data.get("quoted_at")
        if quoted_at is None and status in QUOTED_OR_LATER:
            quoted_at = now
        new_id = conn.execute(insert(distributor_quotes).values(
            notice_id=notice_id,
            distributor_id=line.id,
            status=status,
            quote_amount=data.get("quote_amount"),
            terms=data.get("terms") or line.terms,
            quote_ref=data.get("quote_ref"),
            requested_at=requested_at,
            quoted_at=quoted_at,
            expires_at=data.get("expires_at"),
            notes=data.get("notes"),
            created_by=(who or "")[:64] or None,
            created_at=now,
            updated_at=now,
        )).inserted_primary_key[0]
        out = _one_quote(conn, int(new_id))
    return out


def update_quote(quote_id: int, raw: dict) -> dict[str, Any]:
    data = clean_quote(raw, partial=True)
    with engine.begin() as conn:
        current = conn.execute(
            select(distributor_quotes).where(distributor_quotes.c.id == quote_id)
        ).first()
        if current is None:
            raise DistributorError(
                404, f"No quote with id {quote_id}. GET /api/distributor-quotes lists them."
            )
        status = data.get("status", current.status)
        if status in QUOTED_OR_LATER and current.quoted_at is None and not data.get("quoted_at"):
            data["quoted_at"] = utcnow()
        if status == "requested" and current.requested_at is None and "requested_at" not in data:
            data["requested_at"] = utcnow()
        data["updated_at"] = utcnow()
        conn.execute(update(distributor_quotes).where(distributor_quotes.c.id == quote_id).values(**data))
        out = _one_quote(conn, quote_id)
    return out
