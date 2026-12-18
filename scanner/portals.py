"""Non-sensitive registration details, independent of leads and credit lines."""
import re
from urllib.parse import urlsplit

from pydantic import HttpUrl
from sqlalchemy import select

from .db import engine, portals, utcnow
from .sensitive import FORBIDDEN, SENSITIVE as SENSITIVE, contains_secret, has_secret_params

CATEGORIES = ("federal", "state", "local", "distributor", "oem")
STATUSES = ("approved", "pending", "action_needed")
LIMITS = {"name": 200, "category": 20, "state_region": 100, "status": 20,
          "supplier_account_id": 200, "naics_nigp_loaded": 2000,
          "email_alert_status": 100, "portal_url": 2048, "notes": 4000}
SEARCH = ("name", "state_region", "supplier_account_id", "naics_nigp_loaded", "notes", "portal_url")
POLICY = "Zero-secrets policy: keep credentials in Julio’s Vault. Use only non-sensitive portal fields."


def enum(value, field, choices):
    normalized = value.strip().lower() if isinstance(value, str) else ""
    if normalized not in choices:
        raise ValueError(f"Choose {field} from {', '.join(choices)}.")
    return normalized


def validate_url(value):
    try:
        parts = urlsplit(value)
        if has_secret_params(value):
            raise ValueError
        if (re.match(r"^https?://", value, re.I) and parts.hostname and "@" not in parts.netloc
                and not re.search(r"[\s\\]", value) and HttpUrl(value).host):
            return
    except ValueError:
        pass
    raise ValueError("Use an http:// or https:// portal URL with a host and no credentials.")


def validate(data, create=False):
    if any(FORBIDDEN.search(key) for key in data):
        raise ValueError(POLICY)
    if data.keys() - LIMITS.keys():
        raise ValueError("Unknown portal field. " + POLICY)
    if create:
        data = {"name": None, "category": None, "status": "pending", **data}
    if not data:
        raise ValueError("Supply at least one portal field.")
    values = {}
    for key, value in data.items():
        if value is not None and not isinstance(value, str):
            raise ValueError("Portal fields must be plain text. " + POLICY)
        value = (value or "").strip() or None
        if value:
            if len(value) > LIMITS[key] or "\x00" in value:
                raise ValueError(f"Use up to {LIMITS[key]} text characters for {key}.")
            if contains_secret(value):
                raise ValueError(POLICY)
        values[key] = value
    if "name" in values and not values["name"]:
        raise ValueError("Enter a portal name.")
    if "category" in values:
        values["category"] = enum(values["category"], "category", CATEGORIES)
    if "status" in values:
        values["status"] = enum(values["status"], "status", STATUSES)
    if values.get("portal_url"):
        validate_url(values["portal_url"])
    return values


def registry(category=None, status=None, state_region=None, q=None):
    """One snapshot for global totals and Unicode case-insensitive filtering on both engines."""
    if category is not None:
        category = enum(category, "category", CATEGORIES)
    if status is not None:
        status = enum(status, "status", STATUSES)
    region = (state_region or "").strip().casefold()
    query = (q or "").strip().casefold()
    categories = dict.fromkeys(CATEGORIES, 0)
    statuses = dict.fromkeys(STATUSES, 0)
    items = []
    with engine.connect() as conn:
        for row in conn.execute(select(portals).order_by(portals.c.id)).mappings():
            categories[row["category"]] += 1
            statuses[row["status"]] += 1
            if category and row["category"] != category:
                continue
            if status and row["status"] != status:
                continue
            if region and (row["state_region"] or "").casefold() != region:
                continue
            if query and not any(query in (row[k] or "").casefold() for k in SEARCH):
                continue
            items.append(dict(row))
    items.sort(key=lambda item: item["name"].casefold())
    return {"items": items, "filtered_count": len(items),
            "summary": {"total": sum(statuses.values()), "by_status": statuses, "by_category": categories}}


def one(statement):
    with engine.begin() as conn:
        row = conn.execute(statement).mappings().first()
        if row is None:
            raise LookupError("Portal not found.")
        return dict(row)


def get(portal_id):
    return one(select(portals).where(portals.c.id == portal_id))


def save(data, portal_id=None):
    values = validate(data, create=portal_id is None)
    now = utcnow().isoformat()
    if portal_id is None:
        stmt = portals.insert().values(created_at=now)
    else:
        stmt = portals.update().where(portals.c.id == portal_id)
    return one(stmt.values(**values, updated_at=now).returning(portals))


def remove(portal_id):
    one(portals.delete().where(portals.c.id == portal_id).returning(portals.c.id))
    return {"deleted": True, "id": portal_id}
