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
import html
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


# ---------------------------------------------------------------- intake ---
# Gap 1 (intake widening): lanes, capture leads, review flags. All rules live in
# the profile's `intake:` block; a profile without one scores exactly as before
# (tracks only, set-asides from `set_asides`).

NONE_SET_ASIDE = "NONE"
STRONG_BASES = ("pop", "zip", "text")


def normalize_set_aside(code) -> str | None:
    """SAM writes 'no set-aside' as blank, NONE, null or '[""]', and sometimes
    wraps a code as '["SBA"]'. Returns the bare code, or None for no set-aside."""
    if code is None:
        return None
    c = str(code).strip().strip("[]").strip().strip('"').strip()
    if not c or c.upper() in ("NONE", "NULL", "N/A"):
        return None
    return c


@lru_cache(maxsize=512)
def _rx(pattern: str) -> re.Pattern:
    return re.compile(pattern, re.I)


def _intake(profile: dict) -> dict:
    v = profile.get("intake")
    return v if isinstance(v, dict) else {}


_HTML_TAG = re.compile(r"<[^>]+>")


def _marked_capture(opp: dict, intake: dict) -> bool:
    """True when the title or the opening of the description uses a market-research
    phrase from the profile (RFI, white paper, commercial solutions opening).

    SAM has no RFI type, so a notice typed Solicitation can still be research.
    A mention past the opening stays a bid: real solicitations often refer to an
    earlier RFI deep in the statement of work. Prototype / OTA are not phrases.
    """
    phrases = [str(p).strip().casefold() for p in (intake.get("capture_phrases") or []) if str(p).strip()]
    if not phrases:
        return False
    try:
        opening = int(intake.get("capture_phrase_opening_chars") or 800)
    except (TypeError, ValueError):
        opening = 800
    if opening < 1:
        opening = 800
    title = html.unescape(opp.get("title") or "").casefold()
    # CSV descriptions keep entities such as &nbsp; and &#160;. Decode them
    # before the whitespace collapse, or the opening window is spent on the
    # entity text and "request for information" never matches.
    desc = html.unescape(opp.get("description") or "")
    desc = _HTML_TAG.sub(" ", desc)
    desc = re.sub(r"\s+", " ", desc).strip().casefold()[:opening]
    return any(p in title or p in desc for p in phrases)


def _set_aside_status(code: str | None, profile: dict) -> str:
    """eligible | none | uncertified | untargeted"""
    set_asides = profile.get("set_asides") or {}
    if code is None:
        return "none" if NONE_SET_ASIDE in set_asides else "untargeted"
    if code in set_asides:
        return "eligible"
    uncertified = {str(c).upper() for c in (_intake(profile).get("uncertified_set_asides") or [])}
    return "uncertified" if code.upper() in uncertified else "untargeted"


def rescue_worthy(code, profile: dict) -> bool:
    """A rejected notice is worth reading attachments / asking Jev about only when
    its set-aside is one you are certified for. Unrestricted and uncertified
    notices (tens of thousands since the intake widening) count only when the
    rules already kept them."""
    return _set_aside_status(normalize_set_aside(code), profile) == "eligible"


def _lane_family(intake: dict, track_id: str) -> list[str]:
    return [lid for lid, cfg in (intake.get("lanes") or {}).items()
            if isinstance(cfg, dict) and cfg.get("track") == track_id]


def _is_construction(opp: dict, rule: dict) -> bool:
    naics = (opp.get("naics") or "").strip()
    psc = (opp.get("psc") or "").strip().upper()
    return (any(naics.startswith(str(p)) for p in rule.get("construction_naics_prefixes") or ["23"])
            or any(psc.startswith(str(p).upper()) for p in rule.get("construction_psc_prefixes") or ["Y", "Z"]))


def lane_for(opp: dict, track_id: str, profile: dict) -> str | None:
    """The lane a notice is in when scored on this track (None = no lanes set up).

    The NAICS plan wins when it names a lane of this track's family. A
    construction/facility notice (NAICS 23..., PSC Y/Z) on a family with a
    flooring-dominant lane goes to that lane (A+). Otherwise the family's
    plain lane (A for flooring, B for IT ...)."""
    intake = _intake(profile)
    family = _lane_family(intake, track_id)
    if not family:
        return None
    lanes = intake.get("lanes") or {}
    naics = (opp.get("naics") or "").strip()
    excluded = {str(n) for n in intake.get("excluded_naics") or []}
    plan = None if naics in excluded else (intake.get("naics_lanes") or {}).get(naics)
    if plan in family:
        return plan
    dominant = [lid for lid in family if lanes[lid].get("flooring_dominant")]
    if dominant and _is_construction(opp, intake.get("flooring_rule") or {}):
        planned = set((intake.get("naics_lanes") or {}).values())
        return next((lid for lid in dominant if lid not in planned), dominant[0])
    return next((lid for lid in family if not lanes[lid].get("flooring_dominant")), family[0])


def flooring_dominant(title: str, body: str, rule: dict, docs: str = "") -> tuple[bool, str]:
    """Flooring is the main work: flooring word in the title, or at least N in the
    description (or, when the description says little, N in the attachments)
    while the title is not a renovation/construction/HVAC job."""
    rx = _rx(rule.get("title_regex") or r"\b(floor|flooring|carpet)\b")
    m = rx.search(title)
    if m:
        return True, f"'{m.group(0)}' in title"
    n = len(rx.findall(body))
    need = int(rule.get("min_description_matches", 3))
    excl = rule.get("exclude_title_regex")
    bad = _rx(excl).search(title) if excl else None
    if n >= need and not bad:
        return True, f"flooring mentioned {n}x in description"
    nd = len(rx.findall(docs)) if docs else 0
    if nd >= need and not bad:
        return True, f"flooring mentioned {nd}x in documents"
    if bad:
        return False, f"title says '{bad.group(0)}' (construction/renovation, not a flooring job)"
    return False, f"no flooring word in title and only {n} in description (need {need})"


def _geography(mode: str, lane_cfg: dict, loc: dict, targets: dict, title: str, text: str,
               remote_pass: float | None, jev_it_remote: float | None) -> tuple[float, str | None, str | None]:
    """(points, reason, reject reason) for one lane's location rule."""
    state, basis = loc["state"], loc["basis"]
    strong = basis in STRONG_BASES
    where = ("place of performance" if basis == "pop" else "named in text" if basis == "text"
             else loc.get("note") or basis)
    if mode == "states":
        allowed = {str(s).upper() for s in lane_cfg.get("states") or []}
        if strong and state in allowed:
            pts = targets.get(state, 0)
            return pts, f"+{pts:g} {state} ({where}; in this lane's states)", None
        if strong:
            return 0, None, f"work is in {state}, outside this lane's states"
        return 0, "+0 no place of performance stated", None
    if strong and state in targets:
        return targets[state], f"+{targets[state]} {state} ({where})", None
    if mode == "delivery":
        rx = lane_cfg.get("delivery_regex")
        m = _rx(rx).search(title) if rx else None
        if m:
            return 0, f"+0 delivery-only goods ('{m.group(0)}' in title): ships anywhere", None
    if mode == "remote":
        rx = lane_cfg.get("remote_regex")
        m = _rx(rx).search(text) if rx else None
        if loc["remote"] or m:
            sig = f" ('{m.group(0)}')" if m else ""
            return 0, f"+0 remote/nationwide work{sig}", None
    if state in targets and basis == "office":
        return 2, f"+2 location unconfirmed; contracting office in {state} (verify)", None
    if basis in ("office", "unknown"):
        if mode in ("remote", "delivery"):
            return -5, "-5 location unknown (may be remote)", None
        return 0, None, "location unknown and track requires on-site work"
    if mode == "remote" and remote_pass is not None and jev_it_remote is not None and jev_it_remote >= remote_pass:
        # The listed state is often just where the agency sits; Jev read the
        # work and says it can be done remotely.
        return -5, f"-5 listed in {state}, but Jev rates it remote-capable IT ({jev_it_remote:.0%})", None
    why = f"work is in {state}, outside target states"
    if mode == "remote" and jev_it_remote is not None:
        why += f" (Jev: remote-capable IT {jev_it_remote:.0%})"
    return 0, None, why


# Your latest label on a notice beats the judgement filters (relevance, flooring,
# geography, capability, short deadline, Jev): it is flagged, never dropped.
# Facts still reject: ineligible set-aside, inactive, awarded, cancelled,
# overseas, deadline passed, duplicate.
KEEP_LABELS = ("interested", "bid")


def score_notice(opp: dict, profile: dict, now: datetime | None = None, doc_text: str = "",
                 jev: dict | None = None, label: str | None = None) -> dict:
    """jev: the notice's latest Jev answers {fit, it_remote, line} (optional).

    Result keys: score, bucket (interested|maybe|not_useful), track, lane,
    pursuit (bid|capture: Sources Sought, Presolicitation, Special Notice, and
    RFI / white-paper / CSO wording are capture leads, "not a bid yet"),
    flags (review flags such as CERTIFICATION, LARGE_VEHICLE),
    reasons, rejected_by, resolved_state, location_basis, location_confidence,
    location_note."""
    now = now or datetime.now(timezone.utc)
    jev = jev or {}
    jev_it_remote, jev_fit = jev.get("it_remote"), jev.get("fit")
    keep = label in KEEP_LABELS
    reasons: list[str] = []
    flags: list[str] = []
    intake = _intake(profile)
    lanes_cfg = intake.get("lanes") or {}
    geo_cfg = profile.get("geography") or {}
    targets = {str(k).upper(): v for k, v in (geo_cfg.get("states") or {}).items()}
    loc = geo.resolve(opp, set(targets), geo_cfg.get("zip3"))
    result = {
        "score": 0.0, "bucket": "not_useful", "track": None, "lane": None, "pursuit": None,
        "flags": flags, "reasons": reasons, "rejected_by": None, "resolved_state": loc["state"],
        "location_basis": loc["basis"], "location_confidence": loc.get("confidence"),
        "location_note": loc.get("note"),
    }

    def reject(rule: str, why: str) -> dict:
        reasons.append(f"REJECTED ({rule}): {why}")
        result["rejected_by"] = rule
        return result

    def flag(name: str, why: str) -> None:
        if name not in flags:
            flags.append(name)
        reasons.append(f"⚑ {name}: {why}")

    # ---- hard filters --------------------------------------------------
    set_asides = profile.get("set_asides") or {}
    code = normalize_set_aside(opp.get("set_aside_code"))
    sa_status = _set_aside_status(code, profile)
    if sa_status == "untargeted":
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
    if opp.get("award_date"):
        # the bulk CSV keeps the original type on some awarded notices; an
        # award date means the contract went out already
        return reject("awarded", f"already awarded ({str(opp['award_date'])[:10]}); "
                                 f"the type still says {effective}")
    base_type = effective
    capture_types = intake.get("capture_types") or []
    # Type first (Special Notice is always capture). Phrases catch an RFI or
    # white-paper call that SAM typed as a solicitation. A later amendment whose
    # current type is Solicitation, and whose opening does not use those phrases,
    # scores as a bid again.
    pursuit = "capture" if base_type in capture_types or _marked_capture(opp, intake) else "bid"
    result["pursuit"] = pursuit
    if sa_status == "uncertified":
        if pursuit == "bid":
            return reject("set_aside", f"set-aside {code} is one you are not certified for")
        flag("CERTIFICATION", f"set-aside {code} is one you are not certified for; "
                              "capture lead only (teaming angle?)")
    title = (opp.get("title") or "").lower()
    body = (opp.get("description") or "").lower()
    if "cancel" in (opp.get("type") or "").lower() and re.search(r"\bcancel", title):
        return reject("cancelled", "notice appears cancelled")
    if loc.get("overseas"):
        return reject("overseas", "place of performance is outside the US "
                                  f"({loc.get('overseas_note') or opp.get('pop_country')})")
    deadline = opp.get("response_deadline")
    days_left = None
    if deadline is not None:
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        days_left = (deadline - now).total_seconds() / 86400
        if days_left < 0:
            return reject("deadline_passed", f"response deadline {deadline:%Y-%m-%d} passed")
    excluded_naics = {str(n) for n in intake.get("excluded_naics") or []}
    naics = (opp.get("naics") or "").strip()

    # ---- per-track relevance ------------------------------------------
    min_relevance = profile.get("min_relevance", 15)
    doc_cfg = _doc_settings(profile)
    docs = doc_text.lower() if doc_cfg and doc_text else ""
    remote_pass = _jev_remote_pass(profile)
    promote_at, drop_below = _jev_gates(profile)
    promote = promote_at is not None and jev_fit is not None and jev_fit >= promote_at
    text = f"{title}\n{body}"
    best, cands = None, {}
    for track_id, track in (profile.get("tracks") or {}).items():
        rel, why = _score_track(opp, track, title, body, docs, doc_cfg)
        lane = lane_for(opp, track_id, profile)
        lane_cfg = lanes_cfg.get(lane) or {}
        block = None
        if code is None and not track.get("no_set_aside"):
            block = ("set_aside", f"no set-aside, and the '{track_id}' track only takes set-asides "
                                  f"(tracks.{track_id}.no_set_aside)")
        elif code is None and naics in excluded_naics:
            block = ("set_aside", f"no set-aside, and NAICS {naics} is deliberately outside the NAICS plan")
        elif lane_cfg.get("title_regex") and not _rx(lane_cfg["title_regex"]).search(title):
            block = ("not_relevant", f"lane {lane} needs a matching word in the title")
        dominant_why = None
        if block is None and lane_cfg.get("flooring_dominant"):
            ok, dominant_why = flooring_dominant(title, body, intake.get("flooring_rule") or {}, docs)
            if not ok:
                block = ("not_flooring", f"lane {lane}: flooring is not the main work ({dominant_why})")
        # geography is lane/track-specific (IT can be remote, flooring can't)
        mode = lane_cfg.get("geography") or ("remote" if track.get("remote_ok") else "onsite")
        geo_pts, geo_why, geo_reject = _geography(mode, lane_cfg, loc, targets, title, text,
                                                  remote_pass, jev_it_remote)
        if block is None and geo_reject:
            block = ("geography", geo_reject)
        cand = {"track": track_id, "lane": lane, "rel": rel, "why": why, "geo_pts": geo_pts,
                "geo_why": geo_why, "block": block, "dominant_why": dominant_why}
        cand["rank"] = (block is None and rel >= min_relevance, rel + geo_pts)
        cands[track_id] = cand
        if best is None or cand["rank"] > best["rank"]:
            best = cand

    if best is None:
        return reject("no_tracks", "profile has no tracks")
    promoted_track = False
    if best["rel"] < min_relevance and promote:
        # Keywords missed it but Jev rates it a strong fit: use the track Jev
        # names (if its rules allow), else any track that allows it.
        order = sorted(cands.values(), key=lambda c: (c["track"] != jev.get("line"), -c["rel"]))
        alt = next((c for c in order if c["block"] is None), None)
        if alt is not None:
            best, promoted_track = alt, True
    result["track"] = best["track"]
    result["lane"] = best["lane"]
    lane_cfg = lanes_cfg.get(best["lane"]) or {}
    never_no_bid = bool(lane_cfg.get("never_no_bid"))
    reasons.extend(best["why"])
    if best["rel"] < min_relevance and not promoted_track:
        why = f"relevance {best['rel']:g} < {min_relevance} for best track '{best['track']}'"
        if not keep:
            result["lane"] = None       # no lane for work that is not in any track
            return reject("not_relevant", why)
        flag("KEPT_BY_LABEL", f"{why}; kept because you labelled it {label}")
    if best["block"]:
        if not keep:
            return reject(*best["block"])
        flag("KEPT_BY_LABEL", f"{best['block'][1]}; kept because you labelled it {label}")
    if best["lane"]:
        reasons.append(f"lane {best['lane']}: {lane_cfg.get('label') or best['lane']}")
    if best["dominant_why"]:
        reasons.append(f"flooring is the main work ({best['dominant_why']})")

    # ---- out-of-capability & review flags (title) -------------------
    hits = [(name, m.group(0)) for name, rx in (intake.get("out_of_capability") or {}).items()
            if (m := _rx(str(rx)).search(title))]
    hard = [(n, w) for n, w in hits if n == "clearance" or not never_no_bid]
    if hard and pursuit == "bid" and not keep:
        return reject("out_of_capability", "title looks like work outside your capability: "
                      + ", ".join(f"{n.replace('_', ' ')} ('{w}')" for n, w in hard))
    for name, word in hits:
        flag("CLEARANCE" if name == "clearance" else "OUT_OF_CAPABILITY",
             f"title suggests {name.replace('_', ' ')} ('{word}'); review")
    for name, rx in (intake.get("review_flags") or {}).items():
        m = _rx(str(rx)).search(title)
        if m:
            flag(str(name), f"'{m.group(0)}' in title; review")
            if pursuit == "capture" and name == "LARGE_VEHICLE":
                flag("SIZE", "may be large; capture leads are never rejected for size")
    if days_left is not None and days_left < profile.get("min_days_to_respond", 0):
        if not never_no_bid and not keep:
            return reject("deadline_too_close", f"only {days_left:.1f} days to respond")
        kept = f"you labelled it {label}" if keep else f"lane {best['lane']} is never auto-no-bid"
        flag("DEADLINE", f"only {days_left:.1f} days to respond (kept: {kept})")

    # ---- context bonuses ----------------------------------------------
    total = best["rel"]
    if code is None:
        pts = set_asides.get(NONE_SET_ASIDE, 0)
        total += pts
        reasons.append(f"+{pts} No set-aside: competing with large businesses")
        if "NO_SET_ASIDE" not in flags:
            flags.append("NO_SET_ASIDE")
    elif sa_status == "uncertified":
        reasons.append(f"+0 set-aside {code} (not certified)")
    else:
        total += set_asides[code]; reasons.append(f"+{set_asides[code]} set-aside {code}")
    total += types[base_type]; reasons.append(f"+{types[base_type]} {base_type}")
    if pursuit == "capture":
        reasons.append("capture lead: not a bid yet")
    total += best["geo_pts"]; reasons.append(best["geo_why"])
    if loc.get("confidence") in ("MEDIUM", "LOW") and loc["basis"] in ("text", "zip", "office"):
        reasons.append(f"location {loc['confidence']} confidence: {loc.get('note')}")
    if days_left is not None and days_left < profile.get("tight_deadline_days", 0):
        total -= 10; reasons.append(f"-10 tight deadline ({days_left:.1f} days)")

    total = max(0.0, min(100.0, total))
    th = profile.get("thresholds") or {}
    if promote and total < jev_fit:
        reasons.append(f"↑ raised from {total:g} to {jev_fit:.0f}: Jev rates it a strong fit "
                       f"({jev_fit:.0f} ≥ {promote_at:g})")
        total = float(jev_fit)
    result["score"] = round(total, 1)
    bucket = ("interested" if total >= th.get("interested", 60)
              else "maybe" if total >= th.get("maybe", 35) else "not_useful")
    floor = lane_cfg.get("min_bucket")
    if floor == "maybe" and bucket == "not_useful":
        reasons.append(f"kept as maybe: lane {best['lane']} is never auto-no-bid (score {total:g})")
        bucket = "maybe"
    if keep and bucket == "not_useful":
        reasons.append(f"kept as maybe: you labelled it {label} (score {total:g})")
        bucket = "maybe"
    if "CERTIFICATION" in flags and bucket == "interested":
        reasons.append("capped at maybe: set-aside you are not certified for")
        bucket = "maybe"
    result["bucket"] = bucket
    if (drop_below is not None and jev_fit is not None and jev_fit < drop_below
            and result["bucket"] != "not_useful"):
        protected = {normalize_set_aside(c) for c in (profile.get("jev") or {}).get("never_drop_set_asides") or []}
        if keep:
            flag("JEV_LOW_FIT", f"Jev rates it not Pardo's work (fit {jev_fit:.0f} < {drop_below:g}); "
                                f"kept because you labelled it {label}")
        elif code is not None and code in protected:
            flag("JEV_LOW_FIT", f"Jev rates it not Pardo's work (fit {jev_fit:.0f} < {drop_below:g}); "
                                f"kept for review because Jev may not drop {code} set-asides")
            result["bucket"] = "maybe"
        elif never_no_bid:
            flag("JEV_LOW_FIT", f"Jev rates it not Pardo's work (fit {jev_fit:.0f} < {drop_below:g}); "
                                f"kept for review because lane {best['lane']} is never auto-no-bid")
            result["bucket"] = "maybe"
        else:
            reject("jev", f"Jev rates it not Pardo's work (fit {jev_fit:.0f} < {drop_below:g}); rules gave {total:g}")
            result["bucket"] = "not_useful"
    return result


def score_all(profiles: dict[str, dict], rescore: bool = False) -> dict:
    """Score every stored notice for every profile; skip ones already current."""
    from .documents import document_text  # local: documents imports db only
    from .gate import _latest_labels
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

        # Hand-added and GPR leads are not SAM notices. Leave their score and
        # label alone, and don't let their solicitation number win a SAM duplicate.
        from .leads import LEAD_SOURCES
        sam_opps = [o for o in opps if (o.get("source") or "") not in LEAD_SOURCES]
        # Agencies often post one solicitation as several notices (pre-sol,
        # solicitation, re-posts). Keep the newest per solicitation number.
        newest: dict[str, dict] = {}
        for o in sam_opps:
            sol = (o.get("solicitation_number") or "").strip().upper()
            if not sol:
                continue
            cur = newest.get(sol)
            key = (o.get("posted_at") or datetime.min.replace(tzinfo=timezone.utc), o["notice_id"])
            if cur is None or key > (cur.get("posted_at") or datetime.min.replace(tzinfo=timezone.utc), cur["notice_id"]):
                newest[sol] = o
        superseded = {o["notice_id"]: newest[s]["notice_id"] for o in sam_opps
                      if (s := (o.get("solicitation_number") or "").strip().upper()) and newest[s]["notice_id"] != o["notice_id"]}
        for pid, profile in profiles.items():
            phash = profile_hash(profile)
            labels = _latest_labels(conn, pid)
            current = {
                r.notice_id: (r.id, r.notice_version, r.profile_hash, r.bucket, r.score)
                for r in conn.execute(select(scores.c.id, scores.c.notice_id, scores.c.notice_version,
                                             scores.c.profile_hash, scores.c.bucket, scores.c.score)
                                      .where(scores.c.profile_id == pid))
            }
            counts = {"interested": 0, "maybe": 0, "not_useful": 0, "skipped": 0}
            inserts, history = [], []
            for opp in opps:
                if (opp.get("source") or "") in LEAD_SOURCES:
                    counts["skipped"] += 1
                    continue
                prev = current.get(opp["notice_id"])
                # Live matches are always re-checked (deadlines move); rejected,
                # unchanged notices under an unchanged profile are skipped, unless
                # you labelled one since: the label can bring it back.
                label = labels.get(opp["notice_id"])
                if (not rescore and prev and prev[1] == opp["version"] and prev[2] == phash
                        and prev[3] == "not_useful" and label not in KEEP_LABELS):
                    counts["skipped"] += 1
                    continue
                s = score_notice(opp, profile, doc_text=docs_for(opp["notice_id"])
                                 if _doc_settings(profile) else "",
                                 jev=jev_by_id.get(opp["notice_id"]), label=label)
                if opp["notice_id"] in superseded and s["bucket"] != "not_useful":
                    s.update(bucket="not_useful", rejected_by="duplicate")
                    s["reasons"] = s["reasons"] + [f"REJECTED (duplicate): newer notice {superseded[opp['notice_id']]} for same solicitation"]
                row = {
                    "notice_id": opp["notice_id"], "profile_id": pid, "score": s["score"],
                    "bucket": s["bucket"], "track": s["track"], "resolved_state": s["resolved_state"],
                    "location_basis": s["location_basis"], "reasons": s["reasons"],
                    "lane": s.get("lane"), "pursuit": s.get("pursuit"), "flags": s.get("flags") or [],
                    "location_confidence": s.get("location_confidence"),
                    "location_note": (s.get("location_note") or "")[:128] or None,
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
