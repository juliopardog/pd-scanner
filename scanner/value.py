"""Contract value scoping ladder (Gap 5): never fabricate a number.

For each notice that matters we fill `est_value_low/high/basis/confidence` from
the first rung that matches, in this order:

1. ``stated``      a magnitude stated in the notice / attachments (the document
                   gate's extraction, Gap 4) -> HIGH.
2. ``predecessor`` linked predecessor award(s): contract numbers the notice cites
                   as the current / previous contract, or the award the history
                   lookup flags as "possibly the current contract" -> min..max, MEDIUM.
3. ``office_psc``  same buying office (6-character code / solicitation prefix) +
                   same PSC, last 5 years, >= 3 awards -> p25..p75, MEDIUM at >= 8
                   awards, else LOW.
4. ``agency_psc``  same sub-agency + PSC, >= 5 awards -> p25..p75, LOW, labelled
                   "agency-wide proxy, not this office".
5. ``unknown``     with what is needed to price it (capture: IGCE / magnitude from
                   the CO or attachments; bid: quantities / line items or a quote).

A historical rung whose range spans too widely (high / low above
``value_ladder.max_spread_ratio``, e.g. $152 to $4.5M) is shown as "history, not
an estimate" and the value stays unknown; the ladder stops there rather than
falling to a weaker proxy. Resells (lane C / track resell_supply) only take a
stated magnitude; otherwise they stay unknown with a cash-to-front note.

All inputs are local (award_lookups from awards.py, document_gates from gate.py,
scores, attachment text), so this never calls the network and is cheap to
recompute. Rows live in `value_estimates`.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Callable, Optional

from sqlalchemy import insert, or_, select, update

from .db import (
    as_utc, award_lookups, document_gates, engine, opportunities, scores, utcnow, value_estimates,
)

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "max_spread_ratio": 20,            # historical high / low above this -> "history, not an estimate"
    "office_min_awards": 3,
    "office_medium_awards": 8,
    "agency_min_awards": 5,
    "predecessor_from_likely_current": True,
    "resell_lanes": ["C"],
    "resell_tracks": ["resell_supply"],
    "needed": {
        "capture": "IGCE/magnitude from CO or attachments",
        "bid": "quantities/line items or vendor quote",
        "resell": "distributor quote for the line items",
    },
    "resell_note": "Cash to front: unknown until distributor pricing",
}
HISTORY_LABEL = "history, not an estimate"
AGENCY_LABEL = "agency-wide proxy, not this office"
CAPTURE_TYPES = ("Sources Sought", "Presolicitation", "Special Notice")


# ------------------------------------------------------------------ config / rounding

def config(profile: Optional[dict]) -> Optional[dict]:
    """The profile's value_ladder block merged over DEFAULTS (None when disabled)."""
    raw = (profile or {}).get("value_ladder")
    raw = raw if isinstance(raw, dict) else {}
    if not raw.get("enabled", True):
        return None
    cfg = {**DEFAULTS, **raw}
    cfg["needed"] = {**DEFAULTS["needed"], **(raw.get("needed") or {})}
    return cfg


def _step(v: float) -> int:
    a = abs(v)
    return 100_000 if a >= 1_000_000 else 10_000 if a >= 100_000 else 1_000 if a >= 10_000 else 100


def round_value(v: Optional[float]) -> Optional[float]:
    """>= $1M to $100K, >= $100K to $10K, >= $10K to $1K, else to $100 (half up)."""
    if v is None:
        return None
    step = _step(v)
    return float((Decimal(str(v)) / step).quantize(Decimal(1), rounding=ROUND_HALF_UP) * step)


def fmt(v: Optional[float]) -> str:
    """A rounded amount as people say it: $1.2M, $450K, $12K, $1,200."""
    if v is None:
        return "?"
    v = round_value(v)
    if v >= 1_000_000:
        s = f"{v / 1_000_000:.1f}".rstrip("0").rstrip(".")
        return f"${s}M"
    if v >= 10_000:
        return f"${v / 1000:,.0f}K"
    return f"${v:,.0f}"


def fmt_range(low: Optional[float], high: Optional[float]) -> str:
    if low is None and high is None:
        return "unknown"
    lo, hi = fmt(low if low is not None else high), fmt(high if high is not None else low)
    return lo if lo == hi else f"{lo}–{hi}"


# ------------------------------------------------------------------ the ladder (pure)

def _amounts(awards: list[dict]) -> list[float]:
    return [float(a["amount"]) for a in awards
            if isinstance(a, dict) and isinstance(a.get("amount"), (int, float)) and a["amount"] > 0]


def _predecessors(aw: dict, cfg: dict) -> tuple[list[dict], str]:
    """Linked predecessor awards: cited contract numbers first, else the likely current contract."""
    pre = (aw.get("predecessors") or {})
    found = [a for a in (pre.get("awards") or []) if _amounts([a])]
    if found:
        return found, "cited in the notice as the current/previous contract: " + \
            ", ".join(a.get("award_id") or "?" for a in found)
    cur = aw.get("likely_current")
    if cfg.get("predecessor_from_likely_current", True) and cur and _amounts([cur]):
        return [cur], f"possibly the current contract {cur.get('award_id') or ''} ({cur.get('why') or 'title match'})"
    return [], ""


def _history(rung: str, low: float, high: float, n: int, basis: str, ev: dict) -> dict:
    lo, hi = ev.get("min", low), ev.get("max", high)
    return {"label": HISTORY_LABEL, "rung": rung, "low": low, "high": high, "n": n,
            "range": fmt_range(low, high), "span": fmt_range(lo, hi), "basis": basis}


def ladder(magnitude: Optional[dict], aw: Optional[dict], pursuit: str, resell: bool, cfg: dict) -> dict:
    """The estimate for one notice. Pure: no DB, no network.

    magnitude: the gate's {low, high, snippet} or None. aw: the stored award
    lookup result (awards.lookup) or None. pursuit: bid | capture.
    """
    aw = aw or {}
    ratio = float(cfg["max_spread_ratio"])
    need_key = "resell" if resell else ("capture" if pursuit == "capture" else "bid")
    out: dict = {"est_value_low": None, "est_value_high": None, "est_value_basis": "unknown",
                 "est_value_confidence": "UNKNOWN", "rung": "unknown", "needed": cfg["needed"][need_key],
                 "history": None, "note": cfg.get("resell_note") if resell else None, "evidence": None}

    def hit(rung: str, low: float, high: float, conf: str, basis: str, evidence: dict) -> dict:
        lo, hi = round_value(min(low, high)), round_value(max(low, high))
        out.update(est_value_low=lo, est_value_high=hi, est_value_basis=basis, est_value_confidence=conf,
                   rung=rung, needed=None, evidence=evidence)
        return out

    # 1. stated magnitude (an official number: no spread test)
    if magnitude and isinstance(magnitude.get("low"), (int, float)) and isinstance(magnitude.get("high"), (int, float)):
        return hit("stated", float(magnitude["low"]), float(magnitude["high"]), "HIGH",
                   "stated magnitude in the notice/attachments",
                   {"snippet": magnitude.get("snippet")})

    # 2-4: history. Each rung: (name, low, high, n, confidence, basis, evidence)
    rungs: list[tuple] = []
    pre, why = _predecessors(aw, cfg)
    if pre:
        vals = _amounts(pre)
        rungs.append(("predecessor", min(vals), max(vals), len(vals), "MEDIUM",
                      f"linked predecessor award{'s' if len(vals) > 1 else ''} (min..max): {why}",
                      {"award_ids": [a.get("award_id") for a in pre]}))
    op = aw.get("office_psc") or {}
    st = op.get("amounts") or {}
    if (st.get("n") or 0) >= int(cfg["office_min_awards"]):
        conf = "MEDIUM" if st["n"] >= int(cfg["office_medium_awards"]) else "LOW"
        rungs.append(("office_psc", st["p25"], st["p75"], st["n"], conf,
                      f"same office {op.get('code')} + PSC {op.get('psc')}, last {aw.get('years') or 5} years: "
                      f"middle half (p25..p75) of {st['n']} awards",
                      {"n": st["n"], "min": st.get("min"), "max": st.get("max"), "median": st.get("median")}))
    ag = aw.get("agency_psc") or {}
    st = ag.get("amounts") or {}
    if (st.get("n") or 0) >= int(cfg["agency_min_awards"]):
        rungs.append(("agency_psc", st["p25"], st["p75"], st["n"], "LOW",
                      f"{AGENCY_LABEL}: {ag.get('agency')} + PSC {ag.get('psc')}, last {aw.get('years') or 5} years: "
                      f"middle half (p25..p75) of {st['n']} awards",
                      {"n": st["n"], "min": st.get("min"), "max": st.get("max"), "median": st.get("median")}))
    if not rungs:
        return out
    name, low, high, n, conf, basis, ev = rungs[0]        # stop at the first rung with data
    if resell:     # never guess a resell from history; show it for context only
        out["history"] = _history(name, low, high, n, basis, ev)
        return out
    if low <= 0 or high / low > ratio:
        out["history"] = {**_history(name, low, high, n, basis, ev),
                          "why": f"spans {fmt(low)} to {fmt(high)} (more than {ratio:g}x): too wide to call an estimate"}
        return out
    return hit(name, low, high, conf, basis, ev)


def describe(est: dict) -> str:
    """One line for emails / notes."""
    if est.get("rung") == "unknown" or est.get("est_value_low") is None:
        s = f"Value unknown: need {est.get('needed') or 'more information'}"
        if est.get("history"):
            h = est["history"]
            s += f" (awards {h['range']}: {HISTORY_LABEL})"
    else:
        s = f"Est. value {fmt_range(est['est_value_low'], est['est_value_high'])} " \
            f"({est['est_value_confidence']}, {est['est_value_basis']})"
    if est.get("note"):
        s += f". {est['note']}"
    return s


# ------------------------------------------------------------------ storage

def _hash(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, default=str, sort_keys=True).encode()).hexdigest()


def _inputs(conn, notice_id: str, profiles: dict[str, dict]) -> Optional[dict]:
    """Everything the ladder needs for one notice, read from the database."""
    opp = conn.execute(select(opportunities).where(opportunities.c.notice_id == notice_id)).first()
    if opp is None:
        return None
    opp = dict(opp._mapping)
    sc = conn.execute(select(scores.c.profile_id, scores.c.pursuit, scores.c.lane, scores.c.track)
                      .where(scores.c.notice_id == notice_id, scores.c.profile_id.in_(list(profiles)))
                      .order_by(scores.c.score.desc())).first()
    pid = sc.profile_id if sc else next(iter(profiles), None)
    cfg = config(profiles.get(pid) if pid else None)
    if cfg is None:
        return None
    g = conn.execute(select(document_gates.c.magnitude, document_gates.c.evaluated_at)
                     .where(document_gates.c.notice_id == notice_id)).first()
    magnitude = g.magnitude if g else None
    if g is None:          # gate not run yet: extract the stated magnitude ourselves
        from . import gate
        from .documents import document_text
        gcfg = gate.config(profiles.get(pid) or {})
        if gcfg and gcfg.get("magnitude"):
            text = f"{opp.get('title') or ''}\n{opp.get('description') or ''}\n{document_text(conn, notice_id) or ''}"
            magnitude = gate.magnitude(text, gcfg["magnitude"], "bid")
    aw = conn.execute(select(award_lookups.c.result, award_lookups.c.fetched_at)
                      .where(award_lookups.c.notice_id == notice_id)).first()
    pursuit = (sc.pursuit if sc else None) or \
        ("capture" if (opp.get("base_type") or opp.get("type")) in CAPTURE_TYPES else "bid")
    lane, track = (sc.lane if sc else None), (sc.track if sc else None)
    resell = (lane in (cfg.get("resell_lanes") or [])) or (track in (cfg.get("resell_tracks") or []))
    return {"profile_id": pid, "cfg": cfg, "magnitude": magnitude, "awards": aw.result if aw else None,
            "pursuit": pursuit, "resell": resell, "lane": lane, "track": track}


def compute(notice_id: str, profiles: Optional[dict] = None) -> Optional[dict]:
    """The ladder for one notice from local data, without storing it."""
    if profiles is None:
        from .config import load_profiles
        profiles = load_profiles()
    with engine.connect() as conn:
        i = _inputs(conn, notice_id, profiles)
    if i is None:
        return None
    est = ladder(i["magnitude"], i["awards"], i["pursuit"], i["resell"], i["cfg"])
    est["display"] = fmt_range(est["est_value_low"], est["est_value_high"])
    est["profile_id"] = i["profile_id"]
    est["input_hash"] = _hash(i["magnitude"], i["awards"], i["pursuit"], i["resell"], i["cfg"])
    return est


def _store(notice_id: str, est: dict) -> None:
    cols = {c.name for c in value_estimates.columns} - {"notice_id"}
    values = {k: v for k, v in est.items() if k in cols}
    values["evaluated_at"] = utcnow()
    with engine.begin() as conn:
        if conn.execute(select(value_estimates.c.notice_id).where(value_estimates.c.notice_id == notice_id)).first():
            conn.execute(update(value_estimates).where(value_estimates.c.notice_id == notice_id).values(**values))
        else:
            conn.execute(insert(value_estimates).values(notice_id=notice_id, **values))


def refresh(notice_id: str, profiles: Optional[dict] = None, force: bool = False) -> Optional[dict]:
    """Recompute and store one notice's estimate (skipped when inputs are unchanged)."""
    est = compute(notice_id, profiles)
    if est is None:
        return None
    with engine.connect() as conn:
        prev = conn.execute(select(value_estimates.c.input_hash)
                            .where(value_estimates.c.notice_id == notice_id)).scalar()
    if force or prev != est["input_hash"]:
        _store(notice_id, est)
    return get(notice_id)


def candidates(profiles: dict[str, dict], now: Optional[datetime] = None) -> list[str]:
    """Open notices that matter: labelled interested/bid, or scoring interested/maybe,
    plus anything with an award lookup or a document gate (cheap: all local)."""
    from .gate import _latest_labels
    now = now or datetime.now(timezone.utc)
    out: list[str] = []
    with engine.connect() as conn:
        open_ = or_(opportunities.c.response_deadline.is_(None),
                    opportunities.c.response_deadline >= now - timedelta(days=1))
        for pid in profiles:
            labels = _latest_labels(conn, pid)
            for r in conn.execute(select(scores.c.notice_id, scores.c.bucket, scores.c.rejected_by)
                                  .join(opportunities, opportunities.c.notice_id == scores.c.notice_id)
                                  .where(scores.c.profile_id == pid, open_)):
                label = labels.get(r.notice_id)
                if label in ("interested", "bid") or (
                        label is None and r.rejected_by is None and r.bucket in ("interested", "maybe")):
                    if r.notice_id not in out:
                        out.append(r.notice_id)
        for table in (award_lookups, document_gates):
            for (nid,) in conn.execute(select(table.c.notice_id)
                                       .join(opportunities, opportunities.c.notice_id == table.c.notice_id)
                                       .where(open_)):
                if nid not in out:
                    out.append(nid)
    return out


def run(profiles: dict[str, dict], notice_ids: Optional[list[str]] = None, force: bool = False,
        echo: Optional[Callable[[str], None]] = None) -> dict:
    stats = {"candidates": 0, "updated": 0, "unchanged": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0, "UNKNOWN": 0}
    if not any(config(p) for p in profiles.values()):
        return {**stats, "disabled": True}
    todo = notice_ids if notice_ids is not None else candidates(profiles)
    stats["candidates"] = len(todo)
    with engine.connect() as conn:
        prev = dict(conn.execute(select(value_estimates.c.notice_id, value_estimates.c.input_hash)).all())
    for nid in todo:
        est = compute(nid, profiles)
        if est is None:
            continue
        stats[est["est_value_confidence"]] += 1
        if not force and prev.get(nid) == est["input_hash"]:
            stats["unchanged"] += 1
            continue
        _store(nid, est)
        stats["updated"] += 1
        if echo:
            echo(f"{nid}: {describe(est)}")
    return stats


def get(notice_id: str) -> Optional[dict]:
    with engine.connect() as conn:
        r = conn.execute(select(value_estimates).where(value_estimates.c.notice_id == notice_id)).first()
    if r is None:
        return None
    d = dict(r._mapping)
    d["evaluated_at"] = as_utc(d["evaluated_at"]).isoformat() if d.get("evaluated_at") else None
    d.pop("input_hash", None)
    d["summary"] = describe(d)
    return d


def current(notice_id: str, profiles: Optional[dict] = None) -> Optional[dict]:
    """Stored estimate, or one computed (and stored) now if missing."""
    return get(notice_id) or refresh(notice_id, profiles)


def summary(notice_id: str) -> Optional[dict]:
    """The compact block for webhook payloads."""
    d = current(notice_id)
    if d is None:
        return None
    return {k: d.get(k) for k in ("est_value_low", "est_value_high", "est_value_basis", "est_value_confidence",
                                  "rung", "needed", "display", "history", "note", "summary")}
