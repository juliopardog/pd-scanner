"""Add Form 470s to the board by application number (POST /opportunities/erate-470).

For a bot or Julio naming exact forms, so the daily sync's hardware filter does not
apply. A lead we already have is returned as it is: nothing is filled, rescored or
rewritten. Each call is logged in `runs` (job "erate-intake").
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from typing import Any, Iterable, Optional

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .. import effective_deadline, ingest, linecard
from ..config import load_profiles
from ..db import as_utc, engine, opportunities as opp, utcnow
from . import backfill, runner
from .client import UsacClient
from .filters import ET, build_lead, latest_rows, norm, parse_when, text

log = logging.getLogger(__name__)

JOB = "erate-intake"
MAX_NUMBERS = 50
_NUMBER = re.compile(r"[0-9]{9,10}")
DUE_TIME_NOTE = ("USAC lists only the allowable contract date, with no time of day, so this is midnight "
                 "Eastern at the start of that date. The real bid deadline is in the applicant's RFP. "
                 "Read it there and set it as `due` on the work record "
                 "(PATCH /opportunities/{notice_id}/work-record).")


def _result(number: str, outcome: str, message: str, row: Optional[dict] = None,
            verified: Optional[bool] = None) -> dict:
    row = row or {}
    due = as_utc(row.get("response_deadline"))
    return {
        "number": number,
        "notice_id": runner.notice_id_for(number) if outcome != "invalid" else None,
        "outcome": outcome,
        "title": row.get("title"), "department": row.get("department"), "pop_state": row.get("pop_state"),
        "due_at": due.astimezone(ET).isoformat() if due else None,
        "due_time_verified": verified, "link": row.get("link"), "message": message,
    }


def _existing(number: str) -> Optional[dict]:
    """The result for a lead we already have, or None. Reads only."""
    with engine.connect() as conn:
        row = conn.execute(select(opp).where(opp.c.notice_id == runner.notice_id_for(number))).mappings().first()
    if row is None:
        return None
    try:
        raw = json.loads(row["raw_json"] or "{}")
    except ValueError:
        raw = {}
    verified = raw.get("due_time_verified") if isinstance(raw, dict) else None
    message = "Already in the scanner. Nothing was changed."
    if backfill.is_hidden_backfill(row):
        message += (" It is an E-Rate catch-up lead, so it is left out of the default lists and alerts: "
                    "GET /opportunities?backfill=only shows it.")
    return _result(number, "exists", message,
                   effective_deadline.apply(dict(row)), verified)


def _by_application(rows: list[dict]) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = {}
    for row in rows:
        groups.setdefault(text(row.get("application_number")) or "", []).append(row)
    return {app: latest_rows(items) for app, items in groups.items()}


def _add(number: str, forms: list[dict], services: list[dict], who: str, profiles: dict,
         now: datetime) -> dict:
    """Store one form that is not on the board yet, if it is certified and still open."""
    if not forms:
        return _result(number, "not_found", "USAC has no Form 470 with this number. Check the number; "
                                            "a form certified today may show up tomorrow.")
    basic = forms[0]
    if norm(basic.get("f470_status")) != "certified":
        return _result(number, "not_certified", "This Form 470 is not certified at USAC, so it is not open for bids.")
    acd = parse_when(basic.get("allowable_contract_date"))
    if acd is None:
        return _result(number, "error", "USAC lists no allowable contract date for this form, so it was not added.")
    day = acd.astimezone(ET).date()
    if day < now.astimezone(ET).date():
        return _result(number, "closed", f"The allowable contract date ({day.isoformat()}) has passed, "
                                         "so it was not added.")
    services = [r for r in services if norm(r.get("service_category")) == "category 2"] or services
    year = text(basic.get("funding_year")) or ""
    lead = build_lead(basic, services, year)
    raw = runner._raw(lead, basic, services, year, profiles, now, extra={
        "due_time_verified": False, "due_time_note": DUE_TIME_NOTE,
        "added_by": who, "added_via": "intake", "added_at": now.isoformat()})
    fields = dict(lead["fields"], raw_json=raw)
    nid = runner.notice_id_for(number)
    try:
        with engine.begin() as conn:
            runner._insert(conn, nid, fields, profiles, now)
    except IntegrityError:
        found = _existing(number)           # someone else added it while we read USAC
        if found is None:
            raise
        return found
    try:
        linecard.refresh(nid)
    except Exception:                       # the lead is stored; the lead page recomputes the tags
        log.exception("line card refresh failed for %s", nid)
    return _result(number, "created", "Added. The due time is not verified: read the deadline in the RFP "
                                      "and set `due` on the work record.", fields, False)


def intake(numbers: Iterable[Any], who: str, *, client: Optional[UsacClient] = None,
           now: Optional[datetime] = None) -> list[dict]:
    """One result per distinct number, in the order sent. Never raises for a USAC failure."""
    now = now or utcnow()
    wanted = list(dict.fromkeys(str(n).strip() for n in numbers))
    if not 1 <= len(wanted) <= MAX_NUMBERS:
        raise ValueError(f"send 1 to {MAX_NUMBERS} Form 470 numbers")
    results: dict[str, dict] = {}
    for n in wanted:
        if not _NUMBER.fullmatch(n):
            results[n] = _result(n, "invalid", "A Form 470 number is 9 or 10 digits, like 270008789.")
        elif found := _existing(n):
            results[n] = found
    new = [n for n in wanted if n not in results]
    status, error = "ok", None
    if new:
        try:
            client = client or UsacClient()
            forms = _by_application(client.basic_info(new))
            services = _by_application(client.services_for(forms)) if forms else {}
            profiles = load_profiles()
        except httpx.HTTPStatusError as exc:
            error = f"USAC Open Data answered HTTP {exc.response.status_code}"
        except Exception as exc:
            error = f"USAC Open Data unavailable ({type(exc).__name__})"
        if error:
            status = "failed"
            results.update({n: _result(n, "error", f"{error}. Nothing was added; try again later.") for n in new})
        else:
            for n in new:
                try:
                    results[n] = _add(n, forms.get(n, []), services.get(n, []), who, profiles, now)
                except Exception as exc:
                    log.exception("Form 470 %s intake failed", n)
                    status, error = "partial", f"Form 470 {n} failed ({type(exc).__name__})"
                    results[n] = _result(n, "error", f"Could not add this form ({type(exc).__name__}). "
                                                     "Nothing was stored for it.")
    out = [results[n] for n in wanted]
    try:
        ingest._log_run(JOB, now, status, {
            "who": who, "error": error,
            "results": [{k: r[k] for k in ("number", "notice_id", "outcome")} for r in out]})
    except Exception:                       # the leads are stored either way
        log.exception("could not record the E-Rate intake run")
    return out
