"""The response deadline the scanner acts on, when SAM.gov carries the wrong year.

Around New Year contracting officers type the old year: a notice posted 2026-12-28
with offers due 2026-01-08. SAM.gov repeats what they typed. The rule, and the only
place it lives:

    The deadline is before the posting date, and one calendar year later it is after
    the posting date by 120 days or less: the effective deadline is one year later.
    Anything else (including a missing date): the effective deadline is SAM's date.

`opportunities.response_deadline` always keeps SAM's raw value, so ingest, amendment
detection and the version history compare what SAM really said. Nothing here is
stored: the value is worked out on every read, so a later SAM sync cannot undo it.

* Python: `effective(raw, posted_at)`, `apply(row_dict)`, `of(row)`.
* SQL: `DUE` stands in for `opportunities.c.response_deadline` in a select, filter or
  sort. `API_COLUMNS` is DUE plus the two fields the API adds.

Applying it twice is safe: a corrected deadline is after the posting date, so the
rule no longer matches. A hand-entered deadline is not touched here; the callers
that honor one (deadlines, readiness, work record, watcher) put it first.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Optional

from sqlalchemy import DateTime, case
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.functions import FunctionElement

from .db import as_utc, opportunities

MAX_DAYS_AFTER_POSTED = 120
NOTE = "year corrected from SAM"


def _next_year(dt: datetime) -> datetime:
    try:
        return dt.replace(year=dt.year + 1)
    except ValueError:                      # Feb 29 has no match next year
        return dt.replace(year=dt.year + 1, day=28)


def effective(raw: Optional[datetime], posted_at: Optional[datetime]) -> tuple[Optional[datetime], bool]:
    """(effective deadline, was the year corrected). `raw` comes back as given when it was not."""
    if raw is None or posted_at is None:
        return raw, False
    due, posted = as_utc(raw), as_utc(posted_at)
    if due >= posted:
        return raw, False
    fixed = _next_year(due)
    if posted < fixed <= posted + timedelta(days=MAX_DAYS_AFTER_POSTED):
        return fixed, True
    return raw, False


def apply(row: dict) -> dict:
    """A copy of an opportunity dict with the effective `response_deadline`, plus
    `raw_response_deadline` (SAM's own value) and `deadline_year_corrected`.
    For reading only: never write the result back to `opportunities`."""
    if "raw_response_deadline" in row:
        return dict(row)
    raw = row.get("response_deadline")
    due, corrected = effective(raw, row.get("posted_at"))
    return {**row, "response_deadline": due, "raw_response_deadline": raw, "deadline_year_corrected": corrected}


def of(row: Any) -> tuple[Optional[datetime], bool]:
    """effective() for a database row that has response_deadline and posted_at."""
    return effective(row.response_deadline, row.posted_at)


def api_fields(raw: Optional[datetime], corrected: bool) -> dict:
    """The two fields that go next to every deadline the API returns."""
    raw = as_utc(raw)
    return {"deadline_year_corrected": bool(corrected), "raw_response_deadline": raw.isoformat() if raw else None}


def row_fields(row: Any) -> dict:
    """api_fields() for a row selected with API_COLUMNS."""
    return api_fields(row.raw_response_deadline, row.deadline_year_corrected)


# ---------------------------------------------------------------- in SQL ---

class _Effective(FunctionElement):
    """effective(deadline, posted_at) as a SQL expression. tests/test_deadline_year_typo.py
    checks it against the Python function."""
    type = DateTime(timezone=True)
    name = "effective_deadline"
    inherit_cache = True


@compiles(_Effective, "postgresql")
def _pg(element, compiler, **kw):
    due, posted = (compiler.process(c, **kw) for c in element.clauses)
    # In UTC, so neither the session time zone nor daylight saving moves the time.
    fixed = f"((({due}) AT TIME ZONE 'UTC' + INTERVAL '1 year') AT TIME ZONE 'UTC')"
    limit = f"(({posted}) + INTERVAL '{MAX_DAYS_AFTER_POSTED * 24} hours')"
    return f"(CASE WHEN {due} < {posted} AND {fixed} > {posted} AND {fixed} <= {limit} THEN {fixed} ELSE {due} END)"


@compiles(_Effective, "sqlite")
def _sqlite(element, compiler, **kw):
    # SQLite holds these as text, 'YYYY-MM-DD HH:MM:SS.ffffff' in UTC, compared as text.
    due, posted = (compiler.process(c, **kw) for c in element.clauses)
    fixed = (f"((substr({due}, 1, 4) + 1) || CASE WHEN substr({due}, 5, 6) = '-02-29' "
             f"THEN '-02-28' || substr({due}, 11) ELSE substr({due}, 5) END)")
    limit = f"(datetime(substr({posted}, 1, 19), '+{MAX_DAYS_AFTER_POSTED} days') || substr({posted}, 20))"
    return f"(CASE WHEN {due} < {posted} AND {fixed} > {posted} AND {fixed} <= {limit} THEN {fixed} ELSE {due} END)"


_raw = opportunities.c.response_deadline
_due = _Effective(_raw, opportunities.c.posted_at)
DUE = _due.label("response_deadline")
API_COLUMNS = (DUE, _raw.label("raw_response_deadline"),
               case((_due != _raw, True), else_=False).label("deadline_year_corrected"))
