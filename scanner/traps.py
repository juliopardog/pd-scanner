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

import copy
import hashlib
import re
from datetime import date, datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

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
# "non-mandatory" and "not mandatory" still contain the word mandatory. Optional
# and negated wording in the same clause is not a missed mandatory visit.
_VISIT_NEGATED = re.compile(
    rf"\bnon[- ]mandatory\b"
    rf"|\bnot\s+(?:a\s+)?mandatory\b"
    rf"|\b(?:is|are|was|were)\s+not\s+(?:a\s+)?(?:mandatory|required)\b"
    rf"|\b(?:isn't|aren't|wasn't|weren't)\s+(?:a\s+)?(?:mandatory|required)\b"
    rf"|\boptional\b(?:\s+\w+){{0,4}}\s+(?:{_VISIT})\b"
    rf"|\b(?:{_VISIT})\b(?:\s+\w+){{0,8}}\s+optional\b"
    rf"|\b(?:{_VISIT})\b(?:\s+\w+){{0,10}}\s+not\s+required\b"
    rf"|\bnot\s+required\b(?:\s+\w+){{0,6}}\s+(?:{_VISIT})\b",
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
# Words before a bond mention that cancel it ("No performance bond").
_BOND_BEFORE = re.compile(r"\b(?:no|without)\s*$", re.I)
# Words after a bond mention that cancel it ("is not required", "waived", "N/A").
_BOND_AFTER = re.compile(
    r"^(?:\s*[:\-]\s*|\s+)(?:\w+\s+){0,5}(?:not\s+required|is\s+not\s+required|"
    r"isn't\s+required|are\s+not\s+required|waived|waiver|n/?a|not\s+applicable)\b",
    re.I,
)
_CLAUSE_BREAK = re.compile(r"(?<=[.!?;])\s+|\n+")
# "Issued December 1" is the notice date, not the visit date.
_ISSUE_DATE = re.compile(r"\b(?:issued|posted|dated|published|amended)\s*$", re.I)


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


def _clause_span(text: str, pos: int) -> tuple[int, int]:
    """The sentence or semicolon-clause that contains pos."""
    start = 0
    for m in _CLAUSE_BREAK.finditer(text):
        if m.start() > pos:
            return start, m.start()
        start = m.end()
    return start, len(text)


def _issue_date(clause: str, date_start: int) -> bool:
    prefix = clause[max(0, date_start - 24):date_start]
    return bool(_ISSUE_DATE.search(prefix))


def _visit_date(clause: str):
    """The date attached to the visit in this clause, not an earlier issue date.

    A date at or after the visit phrase wins. A date a few words before it
    counts only when it is not the issued/posted date ("On March 2 a mandatory
    site visit was held").
    """
    from .gate import find_dates

    dates = [d for d in find_dates(clause) if d[2] is not None and not _issue_date(clause, d[0])]
    if not dates:
        return None
    visit = re.search(_VISIT, clause, re.I)
    anchor = visit.start() if visit else 0
    after = [d for d in dates if d[0] >= anchor]
    if after:
        return after[0]
    before = [d for d in dates if 0 <= anchor - d[1] <= 40]
    return before[-1] if before else None


def _bond_waived(clause: str, rel_start: int, rel_end: int) -> bool:
    before = clause[max(0, rel_start - 24):rel_start]
    after = clause[rel_end:rel_end + 60]
    return bool(_BOND_BEFORE.search(before) or _BOND_AFTER.search(after))


def _bond(text: str) -> Optional[dict]:
    for m in _BOND.finditer(text):
        start, end = _clause_span(text, m.start())
        clause = text[start:end]
        if _bond_waived(clause, m.start() - start, m.end() - start):
            continue
        return _hit("performance_bond", text, m.start(), m.end())
    return None


def _prebid(text: str, today: date) -> Optional[dict]:
    """Flag only a mandatory visit that is already in the past.

    The date has to sit in the same sentence as the visit. An issued or posted
    date in the previous sentence is not the visit. A future date on the visit
    itself is not "passed", and optional or negated wording is not mandatory.
    """
    found = None
    for m in _MANDATORY.finditer(text):
        start, end = _clause_span(text, m.start())
        clause = text[start:end]
        if _VISIT_NEGATED.search(clause):
            continue
        when = _visit_date(clause)
        if when is not None:
            if when[2] >= today:
                continue
            found = _hit("prebid_passed", text, m.start(), m.end())
            break
        if _PASSED.search(clause):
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


# Dec 26: every lead list re-read the full text of every attached document of
# every lead on the page and ran these patterns over it, on every request. The
# result is kept per lead and reused while the lead's title, description and
# document list (id, name, status, text length) and the day are the same.
_CACHE: dict[str, tuple[tuple, list[dict]]] = {}
_CACHE_MAX = 5000


def clear_cache() -> None:
    _CACHE.clear()


def _fingerprint(title: str, description: str, docs: list, today: date) -> tuple:
    body = hashlib.sha256(f"{title}\0{description}".encode("utf-8", "replace")).hexdigest()
    return (today.isoformat(), body, tuple(sorted(docs)))


def for_ids(ids: list[str], today: Optional[date] = None) -> dict[str, list[dict]]:
    if not ids:
        return {}
    today = today or today_et()
    ids = list(dict.fromkeys(ids))
    with engine.connect() as conn:
        notices = conn.execute(select(
            opportunities.c.notice_id, opportunities.c.title, opportunities.c.description,
        ).where(opportunities.c.notice_id.in_(ids))).all()
        meta: dict[str, list] = {}
        for d in conn.execute(select(
            notice_documents.c.notice_id, notice_documents.c.id, notice_documents.c.name,
            notice_documents.c.status, func.length(notice_documents.c.text).label("chars"),
        ).where(notice_documents.c.notice_id.in_(ids))):
            meta.setdefault(d.notice_id, []).append((d.id, d.name or "", d.status or "", d.chars or 0))
        prints = {n.notice_id: _fingerprint(n.title or "", n.description or "", meta.get(n.notice_id, []), today)
                  for n in notices}
        need = [nid for nid, fp in prints.items() if (_CACHE.get(nid) or (None,))[0] != fp]
        docs = conn.execute(select(
            notice_documents.c.notice_id, notice_documents.c.name, notice_documents.c.text,
        ).where(notice_documents.c.notice_id.in_(need))).all() if need else []
    names: dict[str, list[str]] = {}
    texts: dict[str, list[str]] = {}
    for d in docs:
        if d.name:
            names.setdefault(d.notice_id, []).append(d.name)
        if d.text:
            texts.setdefault(d.notice_id, []).append(d.text)
    wanted = set(need)
    if len(_CACHE) + len(wanted) > _CACHE_MAX:
        _CACHE.clear()
    out = {}
    for n in notices:
        if n.notice_id in wanted:
            found = _bundle(n.title or "", n.description or "",
                            names.get(n.notice_id, []), texts.get(n.notice_id, []), today)
            _CACHE[n.notice_id] = (prints[n.notice_id], found)
        out[n.notice_id] = copy.deepcopy(_CACHE[n.notice_id][1])
    return out


def flagged_ids(ids: list[str], today: Optional[date] = None) -> list[str]:
    return [nid for nid, traps in for_ids(ids, today).items() if traps]


def attach(items: list[dict], today: Optional[date] = None) -> None:
    found = for_ids([it["notice_id"] for it in items if it.get("notice_id")], today)
    for it in items:
        it["traps"] = found.get(it.get("notice_id"), [])


def for_notice(notice_id: str, today: Optional[date] = None) -> list[dict]:
    return for_ids([notice_id], today).get(notice_id, [])
