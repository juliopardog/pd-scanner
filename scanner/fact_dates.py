"""Due and question dates that bots wrote as facts (bid_facts), read back as instants.

Only facts that are about the dates are read, never general requirement text:

- BidSculper's prose: "Due-date check (BidSculper, Dec 31 2026): real due Fri Jan 8, 2027,
  5:00 PM ET. ..." and, inside such a fact, "Questions due Fri Jan 15, 2027, 3:00 PM ET".
- Structured keys in the summary or subject, with an ISO 8601 value that has an offset:
  "due: 2027-01-08T17:00:00-05:00", "qa_deadline=2027-01-04T20:00:00Z".

A date counts only when it is one clear instant. No time, no zone, DISPUTED,
UNVERIFIABLE, a weekday that doesn't match its date, or two sides of a conversion
that disagree: all give nothing, so the caller falls back instead of guessing.
Pure functions; nothing here touches the database.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
_ZONES = {"e": ET, "c": ZoneInfo("America/Chicago"), "m": ZoneInfo("America/Denver"),
          "p": ZoneInfo("America/Los_Angeles"), "a": ZoneInfo("America/Phoenix")}
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

_DOUBT = re.compile(r"\b(?:disputed|unverifiable)\b", re.I)
_CHECK = re.compile(r"\s*due-date check\b\s*(?:\([^)]*\))?\s*:\s*(.*)", re.I | re.S)

_DAY = (r"(?:(?P<{p}wd>mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?,?\s+)?"
        r"(?P<{p}mon>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(?P<{p}d>\d{{1,2}})\b"
        r"(?:,?\s+(?P<{p}y>\d{{4}})\b)?")
_TIME = (r"(?:by\s+)?(?:(?P<{p}h>\d{{1,2}})(?::(?P<{p}mi>\d{{2}}))?\s*(?P<{p}ap>[ap])\.?m\b\.?(?:\s*\(noon\))?"
         r"|(?P<{p}word>noon|midnight))")
_ZONE = r"\s*\(?(?P<{p}z>[ecmp][sd]?t|eastern|central|mountain|pacific|arizona)\b(?:\s+time\b)?\)?"
_START = re.compile(_DAY.format(p="l"), re.I)
_CLOCK = re.compile(r",?\s*" + (_TIME + _ZONE).format(p="l"), re.I)
# "= Sun Jan 24, 2027, 2:59 AM ET", "(= 10:00 AM ET)", "(4:00 PM ET)", with a note allowed before the "=".
_AS_ET = re.compile(r"\s*(?:\([^)=]*\)\s*)?(?:=|\(=?)\s*(?:by\s+)?(?:" + _DAY.format(p="r") + r",?\s*)?"
                    + _TIME.format(p="r") + r"\s*(?:e[sd]?t|eastern)\b", re.I)

_ISO = r"(\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:\s*(?:Z|[+-]\d{2}:?\d{2})\b)?)?)"
# A key counts only where a new entry starts, so "site visit due: ..." isn't the bid's due date.
_KEY = r"(?:^|[\n;|{]|(?<=[\dZz\"']),)\s*[\"']?(?:KEYS)[\"']?\s*[:=]\s*[\"']?" + _ISO
_KEYS = {
    "due": r"due|due[_ -](?:date|at)|response[_ -](?:deadline|due)",
    "qa_deadline": r"(?:qa|questions?)[_ -](?:deadline|due|cutoff)",
}
_KEYED = {k: re.compile(_KEY.replace("KEYS", v), re.I) for k, v in _KEYS.items()}


def _day(m: re.Match, p: str, year: Optional[int] = None) -> Optional[date]:
    """The matched day, or None when it isn't real or its weekday is wrong."""
    y = m[p + "y"] or year
    if not y:
        return None
    try:
        d = date(int(y), _MONTHS.index(m[p + "mon"].lower()) + 1, int(m[p + "d"]))
    except ValueError:
        return None
    return None if m[p + "wd"] and _DAYS[d.weekday()] != m[p + "wd"].lower() else d


def _clock(m: re.Match, p: str) -> Optional[tuple[int, int]]:
    """(hour, minute). None for "midnight": it can mean either end of the day."""
    if m[p + "word"]:
        return (12, 0) if m[p + "word"].lower() == "noon" else None
    h, mi = int(m[p + "h"]), int(m[p + "mi"] or 0)
    if not 1 <= h <= 12 or mi > 59:
        return None
    return h % 12 + (12 if m[p + "ap"].lower() == "p" else 0), mi


def _at(d: date, hm: tuple[int, int], tz: ZoneInfo) -> datetime:
    return datetime(d.year, d.month, d.day, *hm, tzinfo=tz).astimezone(timezone.utc)


def _instant(text: str, day: date, pos: int) -> Optional[datetime]:
    """The instant for `day` given the time written right after it (at `pos`)."""
    m = _CLOCK.match(text, pos)
    if not m:
        return None
    hm, tz = _clock(m, "l"), _ZONES[m["lz"][0].lower()]
    here = _at(day, hm, tz) if hm else None
    if tz is ET and here:
        return here
    r = _AS_ET.match(text, m.end())
    if not r:
        return here
    r_hm = _clock(r, "r")
    if r_hm is None:
        return None
    if r["rmon"]:
        r_day = next((d for d in (_day(r, "r", y) for y in (day.year, day.year + 1))
                      if d and timedelta(0) <= d - day <= timedelta(days=1)), None)
    else:                    # no date on the ET side: the day comes from the converted time
        r_day = here.astimezone(ET).date() if here else None
    if r_day is None:
        return None
    et = _at(r_day, r_hm, ET)
    return et if here is None or here == et else None


def _due_day(body: str) -> tuple[Optional[date], int]:
    lead = re.match(r"(?:real\s+)?due:?\s+", body, re.I)
    m = _START.match(body, lead.end()) if lead else None
    return (_day(m, "l"), m.end()) if m else (None, 0)


def _question_day(m: re.Match, due: Optional[date]) -> Optional[date]:
    """With no year written, the weekday and the due date have to settle it."""
    if m["ly"]:
        return _day(m, "l")
    if not (due and m["lwd"]):
        return None
    return next((d for d in (_day(m, "l", y) for y in (due.year, due.year - 1))
                 if d and timedelta(0) <= due - d < timedelta(days=183)), None)


def _prose(text: str, what: str) -> Optional[datetime]:
    check = _CHECK.match(text)
    if not check:
        return None
    body = check[1]
    due, end = _due_day(body)
    if what == "due":
        return _instant(body, due, end) if due else None
    found = set()
    for q in re.finditer(r"\bquestions due:?\s+", body, re.I):
        m = _START.match(body, q.end())
        d = _question_day(m, due) if m else None
        found.add(_instant(body, d, m.end()) if d else None)
    return found.pop() if len(found) == 1 else None


def _keyed(texts: list[str], what: str) -> Optional[datetime]:
    found = set()
    for t in texts:
        for m in _KEYED[what].finditer(t):
            try:
                at = datetime.fromisoformat(re.sub(r"\s+(?=[Z+-])", "", m[1].upper()))
                found.add(at.astimezone(timezone.utc) if at.tzinfo else None)
            except (ValueError, OverflowError):
                found.add(None)
    return found.pop() if len(found) == 1 else None      # two different values: not clear


def read(what: str, summary: Optional[str], subject: Optional[str] = None) -> Optional[datetime]:
    """The `what` ("due" or "qa_deadline") instant this fact states, in UTC, or None."""
    texts = [t for t in (summary, subject) if t]
    if any(_DOUBT.search(t) for t in texts):
        return None
    return _keyed(texts, what) or _prose(summary or "", what)
