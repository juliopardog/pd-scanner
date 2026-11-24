"""Rule-based scoring: transparent, cheap, and tunable from YAML.

Every point is explained in `reasons`, so you (and your bots) can see exactly
why a notice landed where it did and propose a precise rule change.

score = relevance (NAICS + PSC + keywords − negatives, per business track)
      + context  (set-aside + notice type + geography − tight deadline)
clamped to 0..100. Hard filters short-circuit to "not_useful".

Attachment text (statement of work etc., see scanner.documents) counts too when
the profile has a `documents:` block, but more cautiously than the description:
a keyword must appear `min_mentions` times, earns `weight` x its points, and all
document points together are capped at `max_points` (contract boilerplate
mentions "website", "network", "floor" ... once or twice everywhere). Negative
keywords found only in documents are shown as flags ("top secret" mentioned 29x)
but subtract nothing unless `negative_weight` > 0: big solicitations mention
almost everything somewhere, and real-data trials dropped good notices.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from functools import lru_cache

from sqlalchemy import insert, select, update

from . import geo
from .db import document_checks, engine, jev_assessments, opportunities, score_history, scores, utcnow

MAX_KEYWORD_POINTS = 40
MAX_NEGATIVE_POINTS = 60


def profile_hash(profile: dict) -> str:
    clean = {k: v for k, v in profile.items() if not k.startswith("_")}
    return hashlib.sha256(json.dumps(clean, sort_keys=True, default=str).encode()).hexdigest()[:16]


@lru_cache(maxsize=4096)
def _kw_rx(word: str) -> re.Pattern:
    return re.compile(r"(?<![a-z0-9])" + re.escape(word.lower()) + r"(?![a-z0-9])")


def _doc_settings(profile: dict) -> dict | None:
    d = profile.get("documents")
    if not isinstance(d, dict) or not d.get("enabled", True):
        return None
    return {"weight": float(d.get("weight", 0.5)), "min_mentions": int(d.get("min_mentions", 3)),
            "max_points": float(d.get("max_points", 15)),
            "negative_weight": float(d.get("negative_weight", 0))}


def _score_track(opp: dict, track: dict, title: str, body: str,
                 docs: str = "", doc_cfg: dict | None = None) -> tuple[float, list[str]]:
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
    use_docs = bool(docs and doc_cfg)
    kw_pts, doc_pts = 0.0, 0.0
    for word, p in (track.get("keywords") or {}).items():
        rx = _kw_rx(str(word))
        if rx.search(title):
            kw_pts += 2 * p; why.append(f"+{2 * p} '{word}' in title")
        elif rx.search(body):
            kw_pts += p; why.append(f"+{p} '{word}' in description")
        elif use_docs and doc_pts < doc_cfg["max_points"]:
            n = len(rx.findall(docs))
            if n >= doc_cfg["min_mentions"]:
                add = min(p * doc_cfg["weight"], doc_cfg["max_points"] - doc_pts)
                doc_pts += add; why.append(f"+{add:g} '{word}' in documents ({n}x)")
    kw_pts += doc_pts
    if kw_pts > MAX_KEYWORD_POINTS:
        why.append(f"(keywords capped at {MAX_KEYWORD_POINTS})")
        kw_pts = MAX_KEYWORD_POINTS
    neg = 0.0
    for word, p in (track.get("negative_keywords") or {}).items():
        rx = _kw_rx(str(word))
        if rx.search(title) or rx.search(body):
            neg += p; why.append(f"-{p} '{word}'")
        elif use_docs:
            n = len(rx.findall(docs))
            if n >= doc_cfg["min_mentions"]:
                sub = p * doc_cfg["negative_weight"]
                if sub > 0:
                    neg += sub; why.append(f"-{sub:g} '{word}' in documents ({n}x)")
                else:
                    why.append(f"⚑ '{word}' mentioned in documents ({n}x)")
    neg = min(neg, MAX_NEGATIVE_POINTS)
    return pts + kw_pts - neg, why


def _jev_remote_pass(profile: dict) -> float | None:
    """Jev 'remote-capable IT' probability at which a remote_ok track ignores an
    out-of-state place of performance (None = rule off)."""
    cfg = profile.get("jev") or {}
    if not cfg.get("enabled"):
        return None
    v = cfg.get("remote_it_pass")
    return float(v) if v is not None else None


def _jev_gates(profile: dict) -> tuple[float | None, float | None]:
    """(promote_at, drop_below) when Jev is in active mode, else (None, None)."""
    cfg = profile.get("jev") or {}
    if not cfg.get("enabled") or cfg.get("mode") != "active":
        return None, None
    up, down = cfg.get("promote_at"), cfg.get("drop_below")
    return (float(up) if up is not None else None, float(down) if down is not None else None)


def score_notice(opp: dict, profile: dict, now: datetime | None = None, doc_text: str = "",
                 jev: dict | None = None) -> dict:
    """jev: the notice's latest Jev answers {fit, it_remote, line} (optional)."""
    now = now or datetime.now(timezone.utc)
    jev = jev or {}
    jev_it_remote, jev_fit = jev.get("it_remote"), jev.get("fit")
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
    doc_cfg = _doc_settings(profile)
    docs = doc_text.lower() if doc_cfg and doc_text else ""
    remote_pass = _jev_remote_pass(profile)
    promote_at, drop_below = _jev_gates(profile)
    promote = promote_at is not None and jev_fit is not None and jev_fit >= promote_at
    best, cands = None, {}
    for track_id, track in (profile.get("tracks") or {}).items():
        rel, why = _score_track(opp, track, title, body, docs, doc_cfg)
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
        elif (track.get("remote_ok") and remote_pass is not None and jev_it_remote is not None
              and jev_it_remote >= remote_pass):
            # The listed state is often just where the agency sits; Jev read the
            # work and says it can be done remotely.
            geo_pts, geo_why = -5, f"-5 listed in {state}, but Jev rates it remote-capable IT ({jev_it_remote:.0%})"
        else:
            geo_reject = f"work is in {state}, outside target states"
            if track.get("remote_ok") and jev_it_remote is not None:
                geo_reject += f" (Jev: remote-capable IT {jev_it_remote:.0%})"
        cand = {"track": track_id, "rel": rel, "why": why, "geo_pts": geo_pts,
                "geo_why": geo_why, "geo_reject": geo_reject}
        cands[track_id] = cand
        rank = (geo_reject is None and rel >= min_relevance, rel + geo_pts)
        if best is None or rank > best["rank"]:
            cand["rank"] = rank
            best = cand

    if best is None:
        return reject("no_tracks", "profile has no tracks")
    promoted_track = False
    if best["rel"] < min_relevance and promote:
        # Keywords missed it but Jev rates it a strong fit: use the track Jev
        # names (if its location rules allow), else any track that allows it.
        order = sorted(cands.values(), key=lambda c: (c["track"] != jev.get("line"), -c["rel"]))
        alt = next((c for c in order if c["geo_reject"] is None), None)
        if alt is not None:
            best, promoted_track = alt, True
    result["track"] = best["track"]
    reasons.extend(best["why"])
    if best["rel"] < min_relevance and not promoted_track:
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
    if promote and total < jev_fit:
        reasons.append(f"↑ raised from {total:g} to {jev_fit:.0f}: Jev rates it a strong fit "
                       f"({jev_fit:.0f} ≥ {promote_at:g})")
        total = float(jev_fit)
    result["score"] = round(total, 1)
    result["bucket"] = ("interested" if total >= th.get("interested", 60)
                        else "maybe" if total >= th.get("maybe", 35) else "not_useful")
    if (drop_below is not None and jev_fit is not None and jev_fit < drop_below
            and result["bucket"] != "not_useful"):
        reject("jev", f"Jev rates it not Pardo's work (fit {jev_fit:.0f} < {drop_below:g}); rules gave {total:g}")
        result["bucket"] = "not_useful"
    return result


def score_all(profiles: dict[str, dict], rescore: bool = False) -> dict:
    """Score every stored notice for every profile; skip ones already current."""
    from .documents import document_text  # local: documents imports db only
    stats = {}
    with engine.begin() as conn:
        opps = [dict(r._mapping) for r in conn.execute(select(opportunities))]
        with_docs = {r.notice_id for r in conn.execute(
            select(document_checks.c.notice_id).where(document_checks.c.chars > 0))}
        jev_by_id = {r.notice_id: {"fit": r.fit, "it_remote": r.it_remote, "line": r.line}
                     for r in conn.execute(
                         select(jev_assessments.c.notice_id, jev_assessments.c.fit,
                                jev_assessments.c.it_remote, jev_assessments.c.line)
                         .where(jev_assessments.c.error.is_(None)))}

        def docs_for(notice_id: str) -> str:
            # read per notice (not cached): full rescores would otherwise hold
            # every notice's attachment text in memory at once
            return document_text(conn, notice_id) if notice_id in with_docs else ""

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
                s = score_notice(opp, profile, doc_text=docs_for(opp["notice_id"])
                                 if _doc_settings(profile) else "",
                                 jev=jev_by_id.get(opp["notice_id"]))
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
