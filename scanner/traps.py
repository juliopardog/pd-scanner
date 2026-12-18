"""Auto-trap badges read from notice text. Nothing on the lead is rewritten.

Three deterministic warnings, off as a filter unless someone asks:

* ``erate_spin`` — E-Rate / Form 470 / SPIN / USAC
* ``prebid_passed`` — a mandatory pre-bid, site visit, or walk-through whose
  date is before today (Eastern), or that the notice itself says has passed.
  A future mandatory date is not flagged.
* ``performance_bond`` — performance, payment, or bid bond, or the Miller Act

Evidence snippets are agency text. The API lists them in ``untrusted_fields``.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy import select

from .db import engine, notice_documents, opportunities, utcnow

ET = ZoneInfo("America/New_York")

LABELS = {
    "erate_spin": "E-Rate SPIN Required",
    "prebid_passed": "Mandatory Pre-Bid Passed",
    "performance_bond": "Performance Bond Required",
}
ORDER = ("erate_spin", "prebid_passed", "performance_bond")

_ERATE = re.compile(
    r"\be-rate\b|\berate\b|\bform\s*470\b|\busac\b|\bschools and libraries\b|"
    r"\bservice provider identification number\b",
    re.I,
)
# Upper case only, so "spin up a server" is not an E-Rate SPIN.
_SPIN = re.compile(r"\bSPIN\b")

_VISIT = r"pre[- ]?bids?(?:\s+conference|\s+meeting)?|site[- ]visits?|walk[- ]?throughs?|walk[- ]?thrus?"
_MANDATORY = re.compile(
    rf"\b(?:mandatory|required|must attend)\b[^\n]{{0,80}}?\b(?:{_VISIT})\b"
    rf"|\b(?:{_VISIT})\b[^\n]{{0,80}}?\b(?:mandatory|required|must attend)\b",
    re.I,
)
_PASSED = re.compile(
    r"\b(?:has passed|have passed|already (?:been )?held|was held|were held|"
    r"already occurred|has already occurred|already took place|date has passed)\b",
    re.I,
)
_BOND = re.compile(
    r"\b(?:performance|payment|bid)[-_\s]+bonds?\b|\bmiller[-_\s]+act\b|"
    r"\bbonding[-_\s]+(?:requirement|requirements|required)\b",
    re.I,
)


def today_et(now: Optional[datetime] = None) -> date:
    """The Eastern calendar day. A passed pre-bid is compared to this, not UTC midnight."""
    now = now or utcnow()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(ET).date()


def _snip(text: str, start: int, end: int) -> str:
    s = max(0, start - 60)
    e = min(len(text), end + 80)
    return re.sub(r"\s+", " ", text[s:e]).strip()[:180]


def _hit(code: str, text: str, start: int, end: int) -> dict:
    return {"code": code, "label": LABELS[code], "evidence": _snip(text, start, end)}


def _erate(text: str) -> Optional[dict]:
    m = _ERATE.search(text) or _SPIN.search(text)
    if not m:
        return None
    return _hit("erate_spin", text, m.start(), m.end())


def _bond(text: str) -> Optional[dict]:
    m = _BOND.search(text)
    if not m:
        return None
    return _hit("performance_bond", text, m.start(), m.end())


def _prebid(text: str, today: date) -> Optional[dict]:
    """Flag only a mandatory visit that is already in the past.

    A future date on the same mention wins over past-tense wording, so a
    conference scheduled for next month is not marked passed.
    """
    from .gate import find_dates

    found = None
    for m in _MANDATORY.finditer(text):
        w0 = max(0, m.start() - 40)
        w1 = min(len(text), m.end() + 160)
        window = text[w0:w1]
        dates = [d for d in find_dates(window) if d[2] is not None]
        if dates:
            when = dates[0][2]
            if when >= today:
                continue
            found = _hit("prebid_passed", text, m.start(), m.end())
            break
        if _PASSED.search(window):
            found = _hit("prebid_passed", text, m.start(), m.end())
            break
    return found


def detect(text: str, today: Optional[date] = None) -> list[dict]:
    """Traps in one piece of text, in a stable order. Empty text yields none."""
    if not text:
        return []
    today = today or today_et()
    found = {}
    for code, hit in (
        ("erate_spin", _erate(text)),
        ("prebid_passed", _prebid(text, today)),
        ("performance_bond", _bond(text)),
    ):
        if hit:
            found[code] = hit
    return [found[c] for c in ORDER if c in found]


def detect_fields(fields: dict[str, str], today: Optional[date] = None) -> list[dict]:
    """Scan each field on its own so a date in the title cannot pair with a visit in an attachment."""
    found: dict[str, dict] = {}
    for text in fields.values():
        for hit in detect(text or "", today):
            found.setdefault(hit["code"], hit)
    return [found[c] for c in ORDER if c in found]


def _bundle(title: str, description: str, names: list[str], texts: list[str],
            today: Optional[date] = None) -> list[dict]:
    fields = {"title": title or "", "description": description or ""}
    if names:
        # File names use underscores where the notice would use spaces ("Miller_Act_Bond.pdf").
        fields["filenames"] = "\n".join(n.replace("_", " ") for n in names)
    if texts:
        fields["documents"] = "\n".join(texts)
    return detect_fields(fields, today)


def for_ids(ids: list[str], today: Optional[date] = None) -> dict[str, list[dict]]:
    if not ids:
        return {}
    today = today or today_et()
    with engine.connect() as conn:
        notices = conn.execute(select(
            opportunities.c.notice_id, opportunities.c.title, opportunities.c.description,
        ).where(opportunities.c.notice_id.in_(list(ids)))).all()
        docs = conn.execute(select(
            notice_documents.c.notice_id, notice_documents.c.name, notice_documents.c.text,
        ).where(notice_documents.c.notice_id.in_(list(ids)))).all()
    names: dict[str, list[str]] = {}
    texts: dict[str, list[str]] = {}
    for d in docs:
        if d.name:
            names.setdefault(d.notice_id, []).append(d.name)
        if d.text:
            texts.setdefault(d.notice_id, []).append(d.text)
    out = {}
    for n in notices:
        out[n.notice_id] = _bundle(n.title or "", n.description or "",
                                   names.get(n.notice_id, []), texts.get(n.notice_id, []), today)
    return out


def flagged_ids(ids: list[str], today: Optional[date] = None) -> list[str]:
    return [nid for nid, traps in for_ids(ids, today).items() if traps]


def attach(items: list[dict], today: Optional[date] = None) -> None:
    found = for_ids([it["notice_id"] for it in items if it.get("notice_id")], today)
    for it in items:
        it["traps"] = found.get(it.get("notice_id"), [])


def for_notice(notice_id: str, today: Optional[date] = None) -> list[dict]:
    return for_ids([notice_id], today).get(notice_id, [])
