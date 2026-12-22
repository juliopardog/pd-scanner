"""Weight proposals from Julio's labels (Dec 22). Nothing changes on its own.

The tuning page compares each labelled lead with the score the rules alone
would give it. From that comparison this proposes concrete changes, by lane:

* ``lower_keyword``  a keyword (or NAICS) that lifted at least MIN_CASES leads
                     Julio passed on, and few he wanted: halve its weight;
* ``review_rule``    a hard rule that rejected at least MIN_CASES leads he
                     wanted: look at the rule.

Julio accepts or dismisses each one (tuning_proposals). Accepting records the
decision only; the profile change itself is a reviewed pull request, so the
scoring never moves without one. A dismissed proposal stays hidden until more
leads back it than when it was dismissed.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import insert, select, update

from .db import as_utc, engine, tuning_proposals, utcnow

MIN_CASES = 3
NEW_DAYS = 7
_KW = re.compile(r"^\+(\d+(?:\.\d+)?) '([^']+)' in (?:title|description|documents)")
_NAICS = re.compile(r"^\+(\d+(?:\.\d+)?) NAICS (\d{6})$")


def _drivers(reasons) -> set[tuple[str, str]]:
    """(kind, item) pairs that added points: ('keyword', 'switch'), ('naics', '334118')."""
    out = set()
    for r in reasons or []:
        if not isinstance(r, str):
            continue
        m = _KW.match(r)
        if m:
            out.add(("keyword", m.group(2).lower()))
            continue
        m = _NAICS.match(r)
        if m:
            out.add(("naics", m.group(2)))
    return out


def _weight(profile: dict, track: Optional[str], kind: str, item: str) -> Optional[float]:
    t = ((profile or {}).get("tracks") or {}).get(track or "") or {}
    if kind == "naics":
        v = (t.get("naics") or {}).get(item) or (t.get("naics") or {}).get(int(item) if item.isdigit() else item)
        return float(v) if v is not None else None
    for block in ("keywords", "guarded_keywords"):
        for w, p in (t.get(block) or {}).items():
            if str(w).lower() == item:
                return float(p)
    return None


def key_of(kind: str, track: Optional[str], item: str) -> str:
    return hashlib.sha256(f"{kind}|{track or ''}|{item}".encode()).hexdigest()[:16]


def _recent(rows: list[dict], now: datetime) -> int:
    n = 0
    for r in rows:
        at = r.get("labelled_at")
        try:
            when = as_utc(datetime.fromisoformat(at)) if isinstance(at, str) else as_utc(at)
        except ValueError:
            when = None
        if when and now - when <= timedelta(days=NEW_DAYS):
            n += 1
    return n


def build(false_positives: list[dict], hits: list[dict], misses: list[dict], profile: dict,
          now: Optional[datetime] = None) -> list[dict]:
    """Proposals from the tuning comparison. Pure."""
    now = now or datetime.now(timezone.utc)
    out: list[dict] = []
    fp_by: dict[tuple, list[dict]] = {}
    hit_by: dict[tuple, int] = {}
    for d in false_positives:
        for kind, item in _drivers(d.get("rules_reasons") or d.get("reasons")):
            fp_by.setdefault((d.get("track"), kind, item), []).append(d)
    for d in hits:
        for kind, item in _drivers(d.get("rules_reasons") or d.get("reasons")):
            hit_by[(d.get("track"), kind, item)] = hit_by.get((d.get("track"), kind, item), 0) + 1
    for (track, kind, item), rows in fp_by.items():
        good = hit_by.get((track, kind, item), 0)
        if len(rows) < MIN_CASES or good * 3 > len(rows):
            continue
        w = _weight(profile, track, kind, item)
        if w is None or w <= 0:
            continue
        new = max(1.0, round(w / 2))
        if new >= w:                         # already at the floor: nothing to propose
            continue
        what = f"'{item}'" if kind == "keyword" else f"NAICS {item}"
        out.append({"key": key_of("lower_" + kind, track, item), "kind": "lower_keyword", "track": track,
                    "item": item, "lanes": sorted({str(r.get("lane")) for r in rows if r.get("lane")}),
                    "current": w, "proposed": new, "cases": len(rows), "good_cases": good,
                    "new_this_week": _recent(rows, now),
                    "text": f"Lower {what} on {track or 'its track'} from {w:g} to {new:g}: it lifted "
                            f"{len(rows)} leads you passed on and {good} you wanted.",
                    "examples": [{"notice_id": r["notice_id"], "title": r.get("title")} for r in rows[:3]]})
    miss_by: dict[tuple, list[dict]] = {}
    for d in misses:
        rule = d.get("rules_rejected_by")
        if rule:
            miss_by.setdefault((d.get("track"), rule), []).append(d)
    for (track, rule), rows in miss_by.items():
        if len(rows) < MIN_CASES:
            continue
        out.append({"key": key_of("review_rule", track, rule), "kind": "review_rule", "track": track,
                    "item": rule, "lanes": sorted({str(r.get("lane")) for r in rows if r.get("lane")}),
                    "current": None, "proposed": None, "cases": len(rows), "good_cases": len(rows),
                    "new_this_week": _recent(rows, now),
                    "text": f"Review the '{rule.replace('_', ' ')}' rule on {track or 'all tracks'}: it rejected "
                            f"{len(rows)} leads you wanted.",
                    "examples": [{"notice_id": r["notice_id"], "title": r.get("title")} for r in rows[:3]]})
    out.sort(key=lambda p: (-p["new_this_week"], -p["cases"], p["key"]))
    return out


def with_decisions(profile_id: str, props: list[dict]) -> list[dict]:
    """Attach Julio's decision; drop a dismissed one unless more leads back it now."""
    with engine.connect() as conn:
        dec = {r.key: r for r in conn.execute(select(tuning_proposals).where(
            tuning_proposals.c.profile_id == profile_id))}
    out = []
    for p in props:
        d = dec.get(p["key"])
        if d is not None and d.decision == "dismissed" and p["cases"] <= (d.cases or 0):
            continue
        p["decision"] = d.decision if d is not None and not (d.decision == "dismissed") else None
        p["decided_at"] = as_utc(d.decided_at).isoformat() if d is not None and d.decided_at and p["decision"] else None
        out.append(p)
    return out


def decide(profile_id: str, key: str, decision: str, actor: str, cases: int,
           text: Optional[str] = None, note: Optional[str] = None) -> dict[str, Any]:
    if decision not in ("accepted", "dismissed"):
        raise ValueError("decision must be accepted or dismissed")
    now = utcnow()
    values = {"decision": decision, "decided_by": actor[:64], "decided_at": now, "cases": cases,
              "text": (text or "")[:1000] or None, "note": (note or "")[:1000] or None}
    with engine.begin() as conn:
        got = conn.execute(select(tuning_proposals.c.key).where(tuning_proposals.c.profile_id == profile_id,
                                                                 tuning_proposals.c.key == key)).first()
        if got:
            conn.execute(update(tuning_proposals).where(tuning_proposals.c.profile_id == profile_id,
                                                        tuning_proposals.c.key == key).values(**values))
        else:
            conn.execute(insert(tuning_proposals).values(profile_id=profile_id, key=key, **values))
    return {"key": key, **{k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in values.items()}}
