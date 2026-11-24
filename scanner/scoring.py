"""Rule-based scoring: transparent, cheap, and tunable from YAML.

Every point is explained in `reasons`, so you (and your bots) can see exactly
why a notice landed where it did and propose a precise rule change.

score = relevance (NAICS + PSC + keywords − negatives, per business track)
      + context  (set-aside + notice type + geography − tight deadline)
clamped to 0..100. Hard filters short-circuit to "not_useful".
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from functools import lru_cache

from sqlalchemy import insert, select, update

from . import geo
from .db import engine, opportunities, score_history, scores, utcnow

MAX_KEYWORD_POINTS = 40
MAX_NEGATIVE_POINTS = 60


def profile_hash(profile: dict) -> str:
    clean = {k: v for k, v in profile.items() if not k.startswith("_")}
    return hashlib.sha256(json.dumps(clean, sort_keys=True, default=str).encode()).hexdigest()[:16]


@lru_cache(maxsize=4096)
def _kw_rx(word: str) -> re.Pattern:
    return re.compile(r"(?<![a-z0-9])" + re.escape(word.lower()) + r"(?![a-z0-9])")


def _score_track(opp: dict, track: dict, title: str, body: str) -> tuple[float, list[str]]:
    pts, why = 0.0, []
    naics = (opp.get("naics") or "").strip()
    naics_map = {str(k): v for k, v in (track.get("naics") or {}).items()}
    if naics in naics_map:
        pts += naics_map[naics]; why.append(f"+{naics_map[naics]} NAICS {naics}")
    else:
        # 5-digit family (541511~541512), not 4 (238330 flooring != 238320 painting)
        prefix = next((k for k in naics_map if naics and k[:5] == naics[:5]), None)
        if prefix:
            half = naics_map[prefix] / 2
            pts += half; why.append(f"+{half:g} NAICS family {naics[:5]}x")
    psc = (opp.get("psc") or "").upper()
    for prefix, p in sorted((track.get("psc_prefixes") or {}).items(), key=lambda kv: -len(kv[0])):
        if psc.startswith(str(prefix).upper()):
            pts += p; why.append(f"+{p} PSC {psc}")
            break
    kw_pts = 0.0
    for word, p in (track.get("keywords") or {}).items():
        rx = _kw_rx(str(word))
        if rx.search(title):
            kw_pts += 2 * p; why.append(f"+{2 * p} '{word}' in title")
        elif rx.search(body):
            kw_pts += p; why.append(f"+{p} '{word}' in description")
    if kw_pts > MAX_KEYWORD_POINTS:
        why.append(f"(keywords capped at {MAX_KEYWORD_POINTS})")
        kw_pts = MAX_KEYWORD_POINTS
    neg = 0.0
    for word, p in (track.get("negative_keywords") or {}).items():
        if _kw_rx(str(word)).search(title) or _kw_rx(str(word)).search(body):
            neg += p; why.append(f"-{p} '{word}'")
    neg = min(neg, MAX_NEGATIVE_POINTS)
    return pts + kw_pts - neg, why


def score_notice(opp: dict, profile: dict, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    reasons: list[str] = []
    targets = {str(k).upper(): v for k, v in (profile.get("geography", {}).get("states") or {}).items()}
    loc = geo.resolve(opp, set(targets))
    result = {
        "score": 0.0, "bucket": "not_useful", "track": None, "reasons": reasons,
        "rejected_by": None, "resolved_state": loc["state"], "location_basis": loc["basis"],
    }

    def reject(rule: str, why: str) -> dict:
        reasons.append(f"REJECTED ({rule}): {why}")
        result["rejected_by"] = rule
        return result

    # ---- hard filters --------------------------------------------------
    set_asides = profile.get("set_asides") or {}
    code = opp.get("set_aside_code")
    if code not in set_asides:
        return reject("set_aside", f"set-aside {code or 'none'} not targeted")
    if (opp.get("active") or "Yes").lower() not in ("yes", "true"):
        return reject("inactive", "notice is archived/inactive")
    types = profile.get("notice_types") or {}
    # SAM keeps the ORIGINAL type in BaseType: a presolicitation that was later
    # awarded has BaseType=Presolicitation, Type=Award Notice. Judge by the
    # current type unless it's the generic amendment type.
    current_type = opp.get("type") or ""
    base_type = opp.get("base_type") or current_type
    effective = base_type if current_type.startswith("Modification") else current_type
    if effective not in types:
        return reject("notice_type", f"type '{effective}' not targeted")
    base_type = effective
    title = (opp.get("title") or "").lower()
    body = (opp.get("description") or "").lower()
    if "cancel" in (opp.get("type") or "").lower() and re.search(r"\bcancel", title):
        return reject("cancelled", "notice appears cancelled")
    deadline = opp.get("response_deadline")
    days_left = None
    if deadline is not None:
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        days_left = (deadline - now).total_seconds() / 86400
        if days_left < 0:
            return reject("deadline_passed", f"response deadline {deadline:%Y-%m-%d} passed")
        if days_left < profile.get("min_days_to_respond", 0):
            return reject("deadline_too_close", f"only {days_left:.1f} days to respond")

    # ---- per-track relevance ------------------------------------------
    min_relevance = profile.get("min_relevance", 15)
    best = None
    for track_id, track in (profile.get("tracks") or {}).items():
        rel, why = _score_track(opp, track, title, body)
        # geography is track-specific (IT can be remote, flooring can't)
        geo_pts, geo_why, geo_reject = 0, None, None
        state, basis = loc["state"], loc["basis"]
        if state in targets and basis in ("pop", "text"):
            geo_pts, geo_why = targets[state], f"+{targets[state]} {state} ({'place of performance' if basis == 'pop' else 'named in text'})"
        elif loc["remote"] and track.get("remote_ok"):
            geo_why = "+0 remote/nationwide work"
        elif state in targets and basis == "office":
            geo_pts, geo_why = 2, f"+2 location unconfirmed; contracting office in {state}"
        elif basis in ("office", "unknown") and track.get("remote_ok"):
            geo_pts, geo_why = -5, "-5 location unknown (may be remote)"
        elif basis in ("office", "unknown"):
            geo_reject = "location unknown and track requires on-site work"
        else:
            geo_reject = f"work is in {state}, outside target states"
        cand = {"track": track_id, "rel": rel, "why": why, "geo_pts": geo_pts,
                "geo_why": geo_why, "geo_reject": geo_reject}
        rank = (geo_reject is None and rel >= min_relevance, rel + geo_pts)
        if best is None or rank > best["rank"]:
            cand["rank"] = rank
            best = cand

    if best is None:
        return reject("no_tracks", "profile has no tracks")
    result["track"] = best["track"]
    reasons.extend(best["why"])
    if best["rel"] < min_relevance:
        return reject("not_relevant", f"relevance {best['rel']:g} < {min_relevance} for best track '{best['track']}'")
    if best["geo_reject"]:
        return reject("geography", best["geo_reject"])

    # ---- context bonuses ----------------------------------------------
    total = best["rel"]
    total += set_asides[code]; reasons.append(f"+{set_asides[code]} set-aside {code}")
    total += types[base_type]; reasons.append(f"+{types[base_type]} {base_type}")
    total += best["geo_pts"]; reasons.append(best["geo_why"])
    if days_left is not None and days_left < profile.get("tight_deadline_days", 0):
        total -= 10; reasons.append(f"-10 tight deadline ({days_left:.1f} days)")

    total = max(0.0, min(100.0, total))
    th = profile.get("thresholds") or {}
    result["score"] = round(total, 1)
    result["bucket"] = ("interested" if total >= th.get("interested", 60)
                        else "maybe" if total >= th.get("maybe", 35) else "not_useful")
    return result


def score_all(profiles: dict[str, dict], rescore: bool = False) -> dict:
    """Score every stored notice for every profile; skip ones already current."""
    stats = {}
    with engine.begin() as conn:
        opps = [dict(r._mapping) for r in conn.execute(select(opportunities))]
        # Agencies often post one solicitation as several notices (pre-sol,
        # solicitation, re-posts). Keep the newest per solicitation number.
        newest: dict[str, dict] = {}
        for o in opps:
            sol = (o.get("solicitation_number") or "").strip().upper()
            if not sol:
                continue
            cur = newest.get(sol)
            key = (o.get("posted_at") or datetime.min.replace(tzinfo=timezone.utc), o["notice_id"])
            if cur is None or key > (cur.get("posted_at") or datetime.min.replace(tzinfo=timezone.utc), cur["notice_id"]):
                newest[sol] = o
        superseded = {o["notice_id"]: newest[s]["notice_id"] for o in opps
                      if (s := (o.get("solicitation_number") or "").strip().upper()) and newest[s]["notice_id"] != o["notice_id"]}
        for pid, profile in profiles.items():
            phash = profile_hash(profile)
            current = {
                r.notice_id: (r.id, r.notice_version, r.profile_hash, r.bucket, r.score)
                for r in conn.execute(select(scores.c.id, scores.c.notice_id, scores.c.notice_version,
                                             scores.c.profile_hash, scores.c.bucket, scores.c.score)
                                      .where(scores.c.profile_id == pid))
            }
            counts = {"interested": 0, "maybe": 0, "not_useful": 0, "skipped": 0}
            inserts, history = [], []
            for opp in opps:
                prev = current.get(opp["notice_id"])
                # Live matches are always re-checked (deadlines move); rejected,
                # unchanged notices under an unchanged profile are skipped.
                if (not rescore and prev and prev[1] == opp["version"] and prev[2] == phash
                        and prev[3] == "not_useful"):
                    counts["skipped"] += 1
                    continue
                s = score_notice(opp, profile)
                if opp["notice_id"] in superseded and s["bucket"] != "not_useful":
                    s.update(bucket="not_useful", rejected_by="duplicate")
                    s["reasons"] = s["reasons"] + [f"REJECTED (duplicate): newer notice {superseded[opp['notice_id']]} for same solicitation"]
                row = {
                    "notice_id": opp["notice_id"], "profile_id": pid, "score": s["score"],
                    "bucket": s["bucket"], "track": s["track"], "resolved_state": s["resolved_state"],
                    "location_basis": s["location_basis"], "reasons": s["reasons"],
                    "rejected_by": s["rejected_by"], "notice_version": opp["version"],
                    "profile_hash": phash, "scored_at": utcnow(),
                }
                counts[s["bucket"]] += 1
                # Score history: every change of score or bucket (and every new
                # match), so the dashboard can show trends and drop-outs.
                prev_bucket, prev_score = (prev[3], prev[4]) if prev else (None, None)
                if (prev_bucket != row["bucket"] or prev_score is None
                        or round(prev_score, 1) != round(row["score"], 1)):
                    if prev or row["bucket"] != "not_useful":
                        history.append({
                            "notice_id": row["notice_id"], "profile_id": pid,
                            "notice_version": row["notice_version"], "score": row["score"],
                            "bucket": row["bucket"], "prev_score": prev_score,
                            "prev_bucket": prev_bucket, "rejected_by": row["rejected_by"],
                            "scored_at": row["scored_at"]})
                if prev:
                    conn.execute(update(scores).where(scores.c.id == prev[0]).values(**row))
                else:
                    inserts.append(row)
            if inserts:
                conn.execute(insert(scores), inserts)
            if history:
                conn.execute(insert(score_history), history)
            stats[pid] = counts
    return stats
