"""Outreach & Quotes: who we asked for what on one bid, where each answer
stands, and what is blocking the bid (docs/bots.md section 5).

- One contact row per company/person on a bid (installer, supplier, teaming
  partner, buyer) with what we asked for, the contact's status, any quote and
  terms, flags, who has the ball and when we follow up.
- A one-line email trail under each contact (outbound / inbound, with the
  Outlook thread id). Append-only.
- An optional explicit kill gate per bid (the go / no-go cut-off).
- `summarize()` turns all that into one "Waiting on / kill gate" line plus
  structured parts; the lead page, GET .../outreach/summary and the bid brief
  (text and JSON) all show it.

Rules: nothing here reads or writes the lead's status or any lead field, and no
row is ever deleted. A contact's own status (Quoted, No-bid ...) is not the
bid's status; only Julio sets that.

Quotes in = contacts whose status is Quoted or Selected, out of the contacts
asked for a price: role Installer, Supplier or Teaming, minus No-bid ones (those
are counted apart as `no_bid`). Buyer contacts are the agency side and are
never counted as quotes.
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import insert, select, update

from .config import settings
from .db import (
    as_utc, engine, opportunities, outreach_contacts, outreach_gates, outreach_messages, utcnow,
)

ROLES = ("Installer", "Supplier", "Teaming", "Buyer")
STATUSES = ("Sent", "Waiting", "Replied", "Quoted", "Blocked", "No-bid", "Selected")
DIRECTIONS = ("outbound", "inbound")
QUOTE_ROLES = ("Installer", "Supplier", "Teaming")   # asked for a price
QUOTES_IN = ("Quoted", "Selected")
OUT_OF_RACE = ("No-bid",)        # no follow-ups, not in the quotes denominator
EVENT = "outreach.updated"

MAX = {"company": 200, "contact_name": 200, "email": 254, "ask": 300, "net_terms": 64, "flag": 40,
       "flags": 10, "waiting_on": 300, "next_step": 300, "summary": 500, "outlook_thread_id": 512,
       "note": 300}
MAX_PRICE = Decimal("100000000000")          # $100B: anything above is a typo
CONTACT_FIELDS = ("company", "contact_name", "email", "role", "ask", "status", "quote_price", "net_terms",
                  "flags", "waiting_on", "next_step", "follow_up")
REQUIRED = ("company", "role", "status")
EMAIL = re.compile(r"^[^@\s<>\"',;]+@[^@\s<>\"',;]+\.[^@\s<>\"',;]+$")
DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class OutreachError(Exception):
    """A refused write. `status` is the HTTP status the API returns."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _tz(tz=None) -> ZoneInfo:
    if isinstance(tz, ZoneInfo):
        return tz
    return ZoneInfo(tz or settings.tz)


# ------------------------------------------------------------ validation ---

def _key(v: Any) -> str:
    return re.sub(r"[^a-z]", "", str(v).lower())


_ROLE_KEYS = {_key(r): r for r in ROLES}
_STATUS_KEYS = {_key(s): s for s in STATUSES}
_DIRECTION_KEYS = {"outbound": "outbound", "out": "outbound", "sent": "outbound",
                   "inbound": "inbound", "in": "inbound", "received": "inbound"}


def _enum(v: Any, table: dict, field: str, allowed) -> str:
    if v is None or not isinstance(v, str) or _key(v) not in table:
        raise OutreachError(422, f"{field} must be one of: {', '.join(allowed)} (any case)")
    return table[_key(v)]


def norm_role(v: Any) -> str:
    return _enum(v, _ROLE_KEYS, "role", ROLES)


def norm_status(v: Any) -> str:
    return _enum(v, _STATUS_KEYS, "status", STATUSES)


def norm_direction(v: Any) -> str:
    return _enum(v, _DIRECTION_KEYS, "direction", DIRECTIONS)


def norm_text(v: Any, field: str, required: bool = False) -> Optional[str]:
    """Whitespace collapsed; blank = None; over the cap = 422 (never cut silently)."""
    if v is None:
        t = ""
    elif isinstance(v, str):
        t = " ".join(v.split())
    else:
        raise OutreachError(422, f"{field} must be text")
    if not t:
        if required:
            raise OutreachError(422, f"{field} is required")
        return None
    if len(t) > MAX[field]:
        raise OutreachError(422, f"{field} is {len(t)} characters; the cap is {MAX[field]}")
    return t


def norm_email(v: Any) -> Optional[str]:
    t = norm_text(v, "email")
    if t is None:
        return None
    if not EMAIL.match(t):
        raise OutreachError(422, "email does not look like an address (name@example.com)")
    return t


def norm_flags(v: Any) -> list[str]:
    """A list of short labels (a comma-separated string works too). Duplicates
    (any case) are dropped; the first spelling wins."""
    if v is None:
        return []
    if isinstance(v, str):
        v = v.split(",")
    if not isinstance(v, (list, tuple)):
        raise OutreachError(422, "flags must be a list of short labels")
    out: list[str] = []
    seen = set()
    for f in v:
        t = norm_text(f, "flag")
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    if len(out) > MAX["flags"]:
        raise OutreachError(422, f"at most {MAX['flags']} flags")
    return out


def price_to_cents(v: Any) -> Optional[int]:
    """12500, 12500.5, "12,500.50" or "$12,500" -> cents. Negative, not a
    number, or over $100B = 422. Rounded half-up to the cent."""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if isinstance(v, bool):
        raise OutreachError(422, "quote_price must be a number")
    try:
        d = Decimal(v.replace("$", "").replace(",", "").strip()) if isinstance(v, str) else Decimal(str(v))
    except (InvalidOperation, ValueError, TypeError):
        raise OutreachError(422, "quote_price must be a number, e.g. 12500 or \"12,500.00\"") from None
    if not d.is_finite():
        raise OutreachError(422, "quote_price must be a number")
    if d < 0:
        raise OutreachError(422, "quote_price must be 0 or more")
    if d > MAX_PRICE:
        raise OutreachError(422, "quote_price is too large")
    return int(d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) * 100)


def parse_when(v: Any, field: str, tz=None) -> tuple[Optional[datetime], Optional[bool]]:
    """(UTC instant, all_day). "2026-12-15" = that whole day in Eastern time
    (stored as 11:59:59 PM that day, so it is overdue only once the day is
    over). A date-time without an offset is UTC, like everywhere in the API."""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None, None
    tzi = _tz(tz)
    if isinstance(v, datetime):
        dt = v
    elif isinstance(v, date):
        return _end_of_day(v, tzi), True
    elif isinstance(v, str):
        s = v.strip()
        if DATE_ONLY.match(s):
            try:
                return _end_of_day(date.fromisoformat(s), tzi), True
            except ValueError:
                raise OutreachError(422, f"{field}: not a real date") from None
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError:
            raise OutreachError(422, f"{field} must be a date (2026-12-15) or an ISO date-time "
                                     "(2026-12-15T15:00:00-05:00)") from None
    else:
        raise OutreachError(422, f"{field} must be a date or an ISO date-time")
    return as_utc(dt), False


def _end_of_day(d: date, tzi: ZoneInfo) -> datetime:
    return datetime.combine(d, time(23, 59, 59), tzinfo=tzi).astimezone(timezone.utc)


def clean_contact(raw: dict, partial: bool = False, tz=None) -> dict:
    """Validated, canonical column values for the fields present in `raw`.
    On create (partial=False) company, role and status are required. An
    explicit null clears an optional field (not company, role or status)."""
    unknown = sorted(set(raw) - set(CONTACT_FIELDS))
    if unknown:
        raise OutreachError(422, f"unknown field(s): {', '.join(unknown)}")
    if not partial:
        missing = [f for f in REQUIRED if raw.get(f) is None]
        if missing:
            raise OutreachError(422, f"required: {', '.join(missing)}")
    out: dict = {}
    for f, v in raw.items():
        if f in REQUIRED and v is None:
            raise OutreachError(422, f"{f} cannot be cleared")
        if f == "role":
            out["role"] = norm_role(v)
        elif f == "status":
            out["status"] = norm_status(v)
        elif f == "company":
            out["company"] = norm_text(v, "company", required=True)
        elif f == "email":
            out["email"] = norm_email(v)
        elif f == "flags":
            out["flags"] = norm_flags(v)
        elif f == "quote_price":
            out["quote_cents"] = price_to_cents(v)
        elif f == "follow_up":
            out["follow_up_at"], out["follow_up_all_day"] = parse_when(v, "follow_up", tz)
        else:
            out[f] = norm_text(v, f)
    return out


def clean_message(raw: dict, now: Optional[datetime] = None) -> dict:
    unknown = sorted(set(raw) - {"direction", "summary", "outlook_thread_id", "sent_at"})
    if unknown:
        raise OutreachError(422, f"unknown field(s): {', '.join(unknown)}")
    sent_at, all_day = parse_when(raw.get("sent_at"), "sent_at")
    if all_day:
        raise OutreachError(422, "sent_at needs a time (ISO date-time), not just a date")
    thread = raw.get("outlook_thread_id")
    if thread is not None and not isinstance(thread, str):
        raise OutreachError(422, "outlook_thread_id must be text")
    thread = (thread or "").strip() or None
    if thread and len(thread) > MAX["outlook_thread_id"]:
        raise OutreachError(422, f"outlook_thread_id is over {MAX['outlook_thread_id']} characters")
    return {"direction": norm_direction(raw.get("direction")),
            "summary": norm_text(raw.get("summary"), "summary", required=True),
            "outlook_thread_id": thread,
            "sent_at": sent_at or now or utcnow()}


# ------------------------------------------------------------ formatting ---

def _dt(v) -> Optional[datetime]:
    if v is None:
        return None
    if isinstance(v, str):
        return as_utc(datetime.fromisoformat(v))
    return as_utc(v)


def _iso(v) -> Optional[str]:
    d = _dt(v)
    return d.isoformat() if d else None


def fmt_when(v, all_day: bool = False, tz=None) -> Optional[str]:
    """"Tue Dec 15 3:00 PM" (or "Tue Dec 15" for a whole day), Eastern time."""
    d = _dt(v)
    if d is None:
        return None
    loc = d.astimezone(_tz(tz))
    day = f"{loc:%a} {loc:%b} {loc.day}"
    if all_day:
        return day
    return f"{day} {loc.hour % 12 or 12}:{loc:%M} {'AM' if loc.hour < 12 else 'PM'}"


def money(cents: Optional[int]) -> Optional[str]:
    if cents is None:
        return None
    whole, c = divmod(int(cents), 100)
    return f"${whole:,}" + (f".{c:02d}" if c else "")


def contact_dict(r, messages: Optional[list] = None, tz=None) -> dict:
    d = dict(r._mapping) if hasattr(r, "_mapping") else dict(r)
    cents = d.pop("quote_cents", None)
    all_day = bool(d.get("follow_up_all_day"))
    at = _dt(d.get("follow_up_at"))
    out = {
        "id": d["id"], "notice_id": d["notice_id"], "company": d["company"],
        "contact_name": d.get("contact_name"), "email": d.get("email"), "role": d["role"], "ask": d.get("ask"),
        "status": d["status"],
        "quote_price": (cents / 100 if cents is not None else None),
        "quote_display": money(cents), "net_terms": d.get("net_terms"), "flags": list(d.get("flags") or []),
        "waiting_on": d.get("waiting_on"), "next_step": d.get("next_step"),
        "follow_up": (at.astimezone(_tz(tz)).date().isoformat() if at and all_day else _iso(at)),
        "follow_up_at": _iso(at), "follow_up_all_day": all_day,
        "follow_up_display": fmt_when(at, all_day, tz),
        "created_by": d.get("created_by"), "updated_by": d.get("updated_by"),
        "created_at": _iso(d.get("created_at")), "updated_at": _iso(d.get("updated_at")),
    }
    if messages is not None:
        out["messages"] = messages
        out["message_count"] = len(messages)
        out["last_message"] = messages[-1] if messages else None
    return out


def message_dict(r, tz=None) -> dict:
    d = dict(r._mapping) if hasattr(r, "_mapping") else dict(r)
    return {"id": d["id"], "contact_id": d["contact_id"], "notice_id": d["notice_id"],
            "sent_at": _iso(d["sent_at"]), "sent_display": fmt_when(d["sent_at"], tz=tz),
            "direction": d["direction"], "summary": d["summary"], "outlook_thread_id": d.get("outlook_thread_id"),
            "created_by": d.get("created_by"), "created_at": _iso(d.get("created_at"))}


def gate_dict(r, tz=None) -> Optional[dict]:
    if r is None:
        return None
    d = dict(r._mapping) if hasattr(r, "_mapping") else dict(r)
    if d.get("kill_gate_at") is None and not d.get("note"):
        return None
    all_day = bool(d.get("kill_gate_all_day"))
    return {"kill_gate_at": _iso(d.get("kill_gate_at")), "all_day": all_day,
            "display": fmt_when(d.get("kill_gate_at"), all_day, tz), "note": d.get("note"),
            "updated_by": d.get("updated_by"), "updated_at": _iso(d.get("updated_at"))}


# --------------------------------------------------------------- summary ---

def _waiting_text(t: str) -> str:
    return re.sub(r"^\s*waiting\s+on\s*:?\s*", "", t, flags=re.I)


def summarize(contacts: list[dict], gate: Optional[dict], now: datetime, tz=None) -> dict:
    """Pure: the "Waiting On / Kill Gate" summary of one bid's outreach.

    `contacts` are contact_dict()s (datetimes may be ISO strings), `gate` a
    gate_dict() or None, `now` an aware datetime. Same input, same output.
    """
    now = as_utc(now)
    tzi = _tz(tz)
    counts = {s: 0 for s in STATUSES}
    by_role = {r: 0 for r in ROLES}
    q_by_role: dict[str, dict] = {}
    selected, blocked, waiting, follow_ups = [], [], [], []
    no_bid = 0
    for c in sorted(contacts, key=lambda c: c["id"]):
        st, role = c["status"], c["role"]
        counts[st] = counts.get(st, 0) + 1
        by_role[role] = by_role.get(role, 0) + 1
        if st in OUT_OF_RACE:
            no_bid += 1
            continue
        if role in QUOTE_ROLES:
            q = q_by_role.setdefault(role, {"in": 0, "asked": 0})
            q["asked"] += 1
            q["in"] += st in QUOTES_IN
        at = _dt(c.get("follow_up_at"))
        all_day = bool(c.get("follow_up_all_day"))
        fu = None
        if at is not None:
            fu = {"kind": "follow_up", "at": at.isoformat(), "display": fmt_when(at, all_day, tzi),
                  "overdue": at < now, "contact_id": c["id"], "company": c["company"],
                  "label": c.get("next_step") or c.get("waiting_on") or "follow up"}
            follow_ups.append((at, c["id"], fu))
        if st == "Selected":
            selected.append({"contact_id": c["id"], "company": c["company"], "role": role,
                             "quote_display": c.get("quote_display")})
        if st == "Blocked":
            why = ", ".join(c.get("flags") or []) or c.get("waiting_on") or c.get("next_step") or "no reason given"
            blocked.append({"contact_id": c["id"], "company": c["company"], "contact_name": c.get("contact_name"),
                            "why": why, "flags": list(c.get("flags") or [])})
        elif c.get("waiting_on"):
            waiting.append({"contact_id": c["id"], "company": c["company"], "role": role,
                            "waiting_on": c["waiting_on"], "next_step": c.get("next_step"),
                            "follow_up_at": fu["at"] if fu else None,
                            "follow_up_display": fu["display"] if fu else None,
                            "overdue": bool(fu and fu["overdue"]), "_sort": (at is None, at or now, c["id"])})
    waiting.sort(key=lambda w: w.pop("_sort"))

    asked = sum(q["asked"] for q in q_by_role.values())
    got = sum(q["in"] for q in q_by_role.values())
    roles = [r for r in QUOTE_ROLES if r in q_by_role]
    if not asked:
        q_text = None
    elif len(roles) == 1:
        q_text = f"{got}/{asked} {roles[0].lower()} quote{'s' if asked != 1 else ''} in"
    else:
        q_text = (f"{got}/{asked} quotes in ("
                  + ", ".join(f"{r.lower()} {q_by_role[r]['in']}/{q_by_role[r]['asked']}" for r in roles) + ")")
    if no_bid:
        q_text = f"{q_text} · " if q_text else ""
        q_text += f"{no_bid} no-bid"

    kill = None
    deadlines = [fu for _, _, fu in sorted(follow_ups, key=lambda x: (x[0], x[1]))]
    if gate and gate.get("kill_gate_at"):
        gat = _dt(gate["kill_gate_at"])
        kill = {"kind": "kill_gate", "at": gat.isoformat(), "all_day": bool(gate.get("all_day")),
                "display": fmt_when(gat, bool(gate.get("all_day")), tzi), "overdue": gat < now,
                "passed": gat < now, "note": gate.get("note"), "label": gate.get("note") or "kill gate"}
        # The gate wins a tie with a follow-up at the same instant.
        deadlines.append(kill)
        deadlines.sort(key=lambda d: (_dt(d["at"]), d["kind"] != "kill_gate", d.get("contact_id") or 0))
    nxt = deadlines[0] if deadlines else None
    overdue = [d for d in deadlines if d["kind"] == "follow_up" and d["overdue"]]

    parts: list[str] = []
    if q_text:
        parts.append(q_text)
    if selected:
        parts.append("Selected: " + ", ".join(
            s["company"] + (f" ({s['quote_display']})" if s["quote_display"] else "") for s in selected))
    if blocked:
        parts.append("Blocked: " + ", ".join(f"{b['company']} ({b['why']})" for b in blocked))
    if waiting:
        w = waiting[0]
        parts.append(f"Waiting on {_waiting_text(w['waiting_on'])}"
                     + (f" (+{len(waiting) - 1} more)" if len(waiting) > 1 else ""))
    if overdue:              # always shown, even when the kill gate comes first
        o1 = overdue[0]
        parts.append(f"OVERDUE follow-up {o1['display']} ({o1['company']})"
                     + (f" (+{len(overdue) - 1} more overdue)" if len(overdue) > 1 else ""))
    elif nxt and nxt["kind"] == "follow_up":
        parts.append(f"next follow-up {nxt['display']} ({nxt['company']})")
    if kill:
        parts.append(f"kill gate {'PASSED ' if kill['passed'] else ''}{kill['display']}")
    empty = not contacts and not (gate and (gate.get("kill_gate_at") or gate.get("note")))
    line = " · ".join(parts) if parts else ("No outreach logged yet." if empty else
                                            f"{len(contacts)} contact{'s' if len(contacts) != 1 else ''}, "
                                            "nothing waiting")
    return {
        "empty": empty, "line": line, "total": len(contacts),
        "counts": counts, "by_role": by_role,
        "quotes": {"in": got, "asked": asked, "no_bid": no_bid, "text": q_text,
                   "by_role": {r: q_by_role[r] for r in roles}},
        "selected": selected, "blocked": blocked, "waiting_on": waiting,
        "kill_gate": kill, "next_deadline": nxt, "overdue": overdue, "deadlines": deadlines,
        "gate_note": (gate or {}).get("note"),
    }


# -------------------------------------------------------------- database ---

def _require_notice(conn, notice_id: str) -> None:
    if not conn.execute(select(opportunities.c.notice_id).where(opportunities.c.notice_id == notice_id)).first():
        raise OutreachError(404, "notice not found")


def _contact_row(conn, notice_id: str, contact_id: int):
    r = conn.execute(select(outreach_contacts).where(outreach_contacts.c.id == contact_id)).first()
    if r is None or r.notice_id != notice_id:
        raise OutreachError(404, f"contact {contact_id} not found on this notice")
    return r


def _messages(conn, notice_id: str, contact_id: Optional[int] = None, tz=None) -> list[dict]:
    q = select(outreach_messages).where(outreach_messages.c.notice_id == notice_id)
    if contact_id is not None:
        q = q.where(outreach_messages.c.contact_id == contact_id)
    return [message_dict(r, tz) for r in conn.execute(
        q.order_by(outreach_messages.c.sent_at, outreach_messages.c.id))]


def load(conn, notice_id: str, tz=None) -> tuple[list[dict], Optional[dict]]:
    """(contacts each with `messages` oldest first, gate) for one notice."""
    msgs: dict[int, list] = {}
    for m in _messages(conn, notice_id, tz=tz):
        msgs.setdefault(m["contact_id"], []).append(m)
    contacts = [contact_dict(r, msgs.get(r.id, []), tz) for r in conn.execute(
        select(outreach_contacts).where(outreach_contacts.c.notice_id == notice_id)
        .order_by(outreach_contacts.c.id))]
    gate = gate_dict(conn.execute(select(outreach_gates).where(outreach_gates.c.notice_id == notice_id)).first(), tz)
    return contacts, gate


def for_notice(notice_id: str, now: Optional[datetime] = None, conn=None) -> dict:
    def run(c):
        _require_notice(c, notice_id)
        contacts, gate = load(c, notice_id)
        return {"notice_id": notice_id, "contacts": contacts, "gate": gate,
                "summary": summarize(contacts, gate, now or utcnow())}
    if conn is not None:
        return run(conn)
    with engine.connect() as c:
        return run(c)


def _emit(conn, notice_id: str, actor: str, action: str, **payload) -> None:
    from .subscriptions import emit
    contacts, gate = load(conn, notice_id)
    s = summarize(contacts, gate, utcnow())
    emit(conn, EVENT, notice_id, actor, payload={"action": action, **payload, "summary_line": s["line"]})


def _compact(c: dict) -> dict:
    return {k: c.get(k) for k in ("id", "company", "contact_name", "role", "status", "ask", "quote_display",
                                  "net_terms", "flags", "waiting_on", "next_step", "follow_up")}


def create_contact(notice_id: str, actor: str, raw: dict) -> dict:
    vals = clean_contact(raw)
    vals.setdefault("flags", [])
    now = utcnow()
    with engine.begin() as conn:
        _require_notice(conn, notice_id)
        cid = conn.execute(insert(outreach_contacts).values(
            notice_id=notice_id, created_by=actor, updated_by=actor, created_at=now, updated_at=now,
            **vals)).inserted_primary_key[0]
        out = contact_dict(_contact_row(conn, notice_id, cid), [])
        _emit(conn, notice_id, actor, "contact.created", contact=_compact(out))
    return out


def update_contact(notice_id: str, contact_id: int, actor: str, raw: dict) -> dict:
    if not raw:
        raise OutreachError(422, f"nothing to update; send any of: {', '.join(CONTACT_FIELDS)}")
    vals = clean_contact(raw, partial=True)
    if "flags" in vals and vals["flags"] is None:
        vals["flags"] = []
    with engine.begin() as conn:
        _require_notice(conn, notice_id)
        before = contact_dict(_contact_row(conn, notice_id, contact_id))
        conn.execute(update(outreach_contacts).where(outreach_contacts.c.id == contact_id)
                     .values(updated_by=actor, updated_at=utcnow(), **vals))
        out = contact_dict(_contact_row(conn, notice_id, contact_id), _messages(conn, notice_id, contact_id))
        changed = sorted(k for k in raw if before.get(k) != out.get(k))
        _emit(conn, notice_id, actor, "contact.updated", contact=_compact(out), changed=changed,
              **({"status_from": before["status"]} if before["status"] != out["status"] else {}))
    return out


def get_contact(notice_id: str, contact_id: int) -> dict:
    with engine.connect() as conn:
        _require_notice(conn, notice_id)
        return contact_dict(_contact_row(conn, notice_id, contact_id), _messages(conn, notice_id, contact_id))


def list_messages(notice_id: str, contact_id: int) -> list[dict]:
    with engine.connect() as conn:
        _require_notice(conn, notice_id)
        _contact_row(conn, notice_id, contact_id)
        return _messages(conn, notice_id, contact_id)


def add_message(notice_id: str, contact_id: int, actor: str, raw: dict) -> dict:
    vals = clean_message(raw)
    with engine.begin() as conn:
        _require_notice(conn, notice_id)
        c = _contact_row(conn, notice_id, contact_id)
        mid = conn.execute(insert(outreach_messages).values(
            contact_id=contact_id, notice_id=notice_id, created_by=actor, created_at=utcnow(),
            **vals)).inserted_primary_key[0]
        out = message_dict(conn.execute(select(outreach_messages).where(outreach_messages.c.id == mid)).one())
        _emit(conn, notice_id, actor, "message.logged", contact={"id": c.id, "company": c.company},
              message={k: out[k] for k in ("id", "sent_at", "direction", "summary", "outlook_thread_id")})
    return out


def set_gate(notice_id: str, actor: str, kill_gate: Any, note: Any) -> Optional[dict]:
    """Set (or with kill_gate null, clear) the explicit kill gate and its note."""
    at, all_day = parse_when(kill_gate, "kill_gate_at")
    note = norm_text(note, "note")
    with engine.begin() as conn:
        _require_notice(conn, notice_id)
        vals = {"kill_gate_at": at, "kill_gate_all_day": all_day, "note": note,
                "updated_by": actor, "updated_at": utcnow()}
        if conn.execute(select(outreach_gates.c.notice_id).where(outreach_gates.c.notice_id == notice_id)).first():
            conn.execute(update(outreach_gates).where(outreach_gates.c.notice_id == notice_id).values(**vals))
        else:
            conn.execute(insert(outreach_gates).values(notice_id=notice_id, **vals))
        gate = gate_dict(conn.execute(select(outreach_gates).where(outreach_gates.c.notice_id == notice_id)).first())
        _emit(conn, notice_id, actor, "gate.set", gate=gate)
    return gate


# ----------------------------------------------------------------- brief ---

def brief_block(conn, notice_id: str, now: datetime) -> Optional[dict]:
    """The brief's `outreach` object, or None when nothing was logged. Holds
    no timestamps of its own, so it only changes when the outreach does or a
    deadline passes (it feeds the brief's fingerprint)."""
    contacts, gate = load(conn, notice_id)
    if not contacts and not gate:
        return None
    s = summarize(contacts, gate, now)
    s.pop("deadlines", None)
    rows = []
    for c in contacts:
        r = {k: v for k, v in _compact(c).items() if v not in (None, [], "")}
        r["email"] = c.get("email")
        r["follow_up_display"] = c.get("follow_up_display")
        r["messages"] = c["message_count"]
        if c["last_message"]:
            m = c["last_message"]
            r["last_message"] = {k: m[k] for k in ("sent_at", "direction", "summary", "outlook_thread_id")}
        rows.append({k: v for k, v in r.items() if v is not None})
    return {"summary": s, "contacts": rows}


def brief_lines(o: Optional[dict]) -> list[str]:
    """The brief's plain-text "Outreach & Quotes" section ([] when empty)."""
    if not o:
        return []
    s = o["summary"]
    lines = [f"OUTREACH / WAITING ON / KILL GATE: {s['line']}"]
    if s.get("gate_note"):
        lines.append(f"  gate note: {s['gate_note']}")
    for c in o["contacts"]:
        who = "; ".join(x for x in (c.get("role"), c.get("contact_name"), c.get("email")) if x)
        bits = [f"- #{c['id']} {c['company']} ({who}) [{c['status']}]"]
        if c.get("ask"):
            bits.append(f"ask: {c['ask']}")
        if c.get("quote_display") or c.get("net_terms"):
            bits.append("quote " + " ".join(x for x in (c.get("quote_display"), c.get("net_terms")) if x))
        if c.get("flags"):
            bits.append("flags: " + ", ".join(c["flags"]))
        if c.get("waiting_on"):
            bits.append(f"waiting on: {_waiting_text(c['waiting_on'])}")
        if c.get("next_step") or c.get("follow_up_display"):
            bits.append("next: " + " ".join(x for x in (c.get("next_step"),
                                                         c.get("follow_up_display") and f"by {c['follow_up_display']}")
                                            if x))
        lm = c.get("last_message")
        if lm:
            bits.append(f"{c['messages']} email{'s' if c['messages'] != 1 else ''}, last {lm['direction']} "
                        f"{fmt_when(lm['sent_at'])}: {lm['summary']}")
        lines.append(" · ".join(bits))
    return lines
