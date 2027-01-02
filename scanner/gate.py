"""Solicitation-document gate (Gap 4) and SAM site-visit alerts.

A rule-based "quick gate" over the SAM description plus the attachment text
documents.py already extracted (nothing is downloaded here). For each open,
useful notice it stores structured fields in `document_gates`:

* site visit / pre-bid: per-sentence class (optional beats mandatory; a
  sentence with neither borrows the next classified sentence's class;
  "mandatory" only counts next to words about the visit or attending it), the
  nearest date (forward N chars, else backward M chars; dates inside a
  "bids are due ..." sentence are skipped), and an outcome:
  none | unknown (no text read) | mandatory (+date) | optional | CONFLICT |
  multiple | SITE_VISIT_MISSED (mandatory + one past date) | mentioned
* questions deadline
* stated magnitude ($ range near magnitude / estimated value / range):
  TOO_LARGE (low end >= 1M on a bid) / SIZE (> 150K) / SMALL (< 5K)
* Davis-Bacon and Service Contract Act: an explicit "does not apply" wins over
  clause references; an explicit "applies" plus "does not apply" = AMBIGUOUS
* other flags: bonding, past performance, 52.219-14, VAAR 852.219-75/-76, licensing, IDIQ minimum,
  and for hardware (Dec 22): TAA, Section 889, Buy American, brand name or equal, new only
* multi-trade / whole-building detector (construction/facility notices only)
* response-deadline rules (< 2 days on a bid = DEADLINE fail, < 7 = flag)

=> result PASS / REVIEW / FAIL with reason codes, plain-English notes and a
confidence (HIGH for deadline fails, MEDIUM when text was read, LOW when only
metadata). Capture notices (Sources Sought / Presolicitation) are never FAIL.
Where the regex is ambiguous (site-visit CONFLICT / unclear, Davis-Bacon
AMBIGUOUS) Jev gives a second opinion, recorded next to the rule result.

All patterns and thresholds come from the profile's `document_gate:` block.

`site_visit_alerts()` alerts on mandatory site visits / pre-bids falling today
or within the next N business days (scanner.business_days, config/holidays.yaml),
once per day while inside the window; optional ones ride along at a lower tier.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import and_, func, insert, select, update
from sqlalchemy.exc import IntegrityError

from . import alerting, business_days, jev, lead_link, notify
from .config import settings
from .db import (
    as_utc, document_gates, engine, feedback, notice_documents, opportunities, scores,
    site_visit_alerts as sv_table, utcnow,
)
from .effective_deadline import DUE, NOTE, effective
from .erate import backfill

ET = ZoneInfo("America/New_York")
CAPTURE_TYPES_DEFAULT = ("Sources Sought", "Presolicitation", "Special Notice")
CONSTRUCTION_LANES = {"A", "A*", "A+"}
SNIPPET = 240

# ------------------------------------------------------------------ dates ---

_MON = (r"(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|"
        r"Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)")
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
DATE_RX = re.compile(
    rf"\b{_MON}\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(20\d{{2}})\b"          # December 3, 2026
    rf"|\b(\d{{1,2}})(?:st|nd|rd|th)?\s+{_MON}\.?,?\s+(20\d{{2}})\b"          # 3 December 2026
    r"|\b(\d{1,2})/(\d{1,2})/(20\d{2}|\d{2})\b"                              # 12/03/2026, 12/3/26
    r"|\b(20\d{2})-(\d{2})-(\d{2})\b",                                       # 2026-12-03
    re.I)
TIME_RX = re.compile(r"[^.\n]{0,25}?\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s?m\b\.?", re.I)


def _date(m: re.Match) -> Optional[date]:
    g = m.groups()
    try:
        if g[0]:
            return date(int(g[2]), MONTHS[g[0][:3].lower()], int(g[1]))
        if g[3]:
            return date(int(g[5]), MONTHS[g[4][:3].lower()], int(g[3]))
        if g[6]:
            y = int(g[8])
            return date(y + 2000 if y < 100 else y, int(g[6]), int(g[7]))
        if g[9]:
            return date(int(g[9]), int(g[10]), int(g[11]))
    except (ValueError, KeyError):
        return None
    return None


def find_dates(text: str) -> list[tuple[int, int, date, Optional[str]]]:
    """[(start, end, date, "9:00 AM" or None)] in text order."""
    out = []
    for m in DATE_RX.finditer(text):
        d = _date(m)
        if d is None:
            continue
        t = TIME_RX.match(text, m.end())
        when = None
        if t:
            when = f"{int(t.group(1))}:{t.group(2) or '00'} {t.group(3).upper()}M"
        out.append((m.start(), m.end(), d, when))
    return out


# -------------------------------------------------------------- sentences ---


def sentences(text: str) -> list[tuple[int, int]]:
    """Sentence spans: split after . ! ? followed by space, and at blank lines."""
    spans, start = [], 0
    for m in re.finditer(r"(?<=[.!?])\s+|\n\s*\n", text):
        if m.start() > start:
            spans.append((start, m.start()))
        start = m.end()
    if start < len(text):
        spans.append((start, len(text)))
    return spans


def _focus(text: str, s: int, e: int, pos: int, width: int = 220) -> str:
    """The sentence, or a window around `pos` when the "sentence" is a huge table row."""
    if e - s <= 2 * width:
        return text[s:e]
    return text[max(s, pos - width):min(e, pos + width)]


def _snip(text: str, s: int, e: int) -> str:
    return re.sub(r"\s+", " ", text[max(0, s):e]).strip()[:SNIPPET]


# ------------------------------------------------------------- site visit ---

# "mandatory" / "is required" must be about the visit, not e.g. "the mandatory
# email subject format": a visit/attendance word this close, or "This is mandatory."
ATTEND_RX = re.compile(r"\battend|\bparticipat", re.I)
PRONOUN_RX = re.compile(r"\s*(this|it|these|they)\s+(is|are)\s+(a\s+)?(mandatory|required)\b", re.I)
ABOUT_BEFORE, ABOUT_AFTER = 120, 60


def site_visit(text: str, cfg: dict, today: date, text_read: bool) -> dict:
    """Outcome for site visits / pre-bid conferences. See module doc."""
    if not text_read:
        return {"status": "unknown", "kind": None, "dates": [], "hits": [],
                "note": "no description or attachment text read: site-visit requirement UNKNOWN"}
    kw = re.compile(cfg["keyword"], re.I)
    opt = re.compile(cfg["optional"], re.I)
    man = re.compile(cfg["mandatory"], re.I)
    stop = re.compile(cfg["stop_at"], re.I)
    fwd, back, borrow = int(cfg["date_forward_chars"]), int(cfg["date_backward_chars"]), int(cfg["borrow_sentences"])
    spans = sentences(text)

    def cls(i: int, pos: Optional[int] = None) -> Optional[str]:
        s, e = spans[i]
        t = _focus(text, s, e, pos if pos is not None else s)
        if opt.search(t):
            return "optional"
        for m in man.finditer(t):
            near = t[max(0, m.start() - ABOUT_BEFORE):m.end() + ABOUT_AFTER]
            if kw.search(near) or ATTEND_RX.search(near) or PRONOUN_RX.match(t):
                return "mandatory"
        return None

    stop_spans = [(s, e) for (s, e) in spans if stop.search(text[s:e]) and not kw.search(text[s:e])]
    dates = [d for d in find_dates(text) if not any(s <= d[0] < e for s, e in stop_spans)]
    hits = []
    for i, (s, e) in enumerate(spans):
        m = kw.search(text, s, e)
        if not m:
            continue
        kind, borrowed = cls(i, m.start()), False
        if kind is None:
            for j in range(i + 1, min(i + 1 + borrow, len(spans))):
                k = cls(j)
                if k:
                    kind, borrowed = k, True
                    break
        pos = m.start()
        # nearest date: forward (to the first "bids due" sentence), else backward
        limit = pos + fwd
        for ss, _ in stop_spans:
            if ss > pos:
                limit = min(limit, ss)
                break
        ahead = [d for d in dates if pos <= d[0] <= limit]
        behind = [d for d in dates if pos - back <= d[1] <= pos]
        found = ahead[0] if ahead else (behind[-1] if behind else None)
        hits.append({"kind": kind or "mentioned", "borrowed": borrowed,
                     "date": found[2].isoformat() if found else None, "time": found[3] if found else None,
                     "snippet": _snip(text, s, e)})
    if not hits:
        return {"status": "none", "kind": None, "dates": [], "hits": [], "note": "no site visit or pre-bid mentioned"}
    kinds = {h["kind"] for h in hits}
    all_dates = sorted({h["date"] for h in hits if h["date"]})
    times = {h["date"]: h["time"] for h in hits if h["date"] and h["time"]}
    out = {"dates": all_dates, "hits": hits[:12], "time": None, "date": None}
    if {"mandatory", "optional"} <= kinds:
        out.update(status="CONFLICT", kind="conflict",
                   note="the notice says the site visit is both mandatory and optional: read it")
    elif "mandatory" in kinds:
        out["kind"] = "mandatory"
        if len(all_dates) > 1:
            out.update(status="multiple", note=f"mandatory site visit; several dates given ({', '.join(all_dates)})")
        elif len(all_dates) == 1:
            d = date.fromisoformat(all_dates[0])
            out.update(date=all_dates[0], time=times.get(all_dates[0]))
            if d < today:
                out.update(status="SITE_VISIT_MISSED", note=f"mandatory site visit was on {d:%b %d, %Y}: missed")
            else:
                out.update(status="mandatory", note=f"MANDATORY site visit {d:%a %b %d, %Y}"
                                                     f"{' ' + out['time'] if out['time'] else ''}")
        else:
            out.update(status="mandatory", note="MANDATORY site visit; date not found in the text")
    elif "optional" in kinds:
        out.update(status="optional", kind="optional",
                   note="optional site visit" + (f" ({', '.join(all_dates)})" if all_dates else ""))
        if len(all_dates) == 1:
            out.update(date=all_dates[0], time=times.get(all_dates[0]))
    else:
        out.update(status="mentioned", kind=None,
                   note="site visit mentioned, attendance not stated" +
                        (f" ({', '.join(all_dates)})" if all_dates else ""))
        if len(all_dates) == 1:
            out.update(date=all_dates[0], time=times.get(all_dates[0]))
    return out


# --------------------------------------------------------------- the rest ---

def questions_deadline(text: str, rx: str, today: date) -> Optional[dict]:
    dates = find_dates(text)
    for m in re.finditer(rx, text, re.I):
        for d in dates:
            if m.start() <= d[0] <= m.end() + 120:
                return {"date": d[2].isoformat(), "time": d[3], "past": d[2] < today,
                        "snippet": _snip(text, m.start(), d[1] + 20)}
    return None


_MONEY = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)\s*(million|mil\b|m\b|thousand|k\b)?", re.I)


def _money(m: re.Match) -> float:
    v = float(m.group(1).replace(",", "") or 0)
    unit = (m.group(2) or "").lower()
    if unit.startswith("m"):
        v *= 1_000_000
    elif unit.startswith(("t", "k")):
        v *= 1_000
    return v


def magnitude(text: str, cfg: dict, pursuit: str) -> Optional[dict]:
    ctx = re.compile(cfg["context"], re.I)
    width, floor = int(cfg["context_chars"]), float(cfg["ignore_below"])
    for c in ctx.finditer(text):
        vals = [(m, _money(m)) for m in _MONEY.finditer(text, c.start(), min(len(text), c.end() + width))]
        vals = [(m, v) for m, v in vals if v >= floor][:2]
        if not vals:
            back = [(m, _money(m)) for m in _MONEY.finditer(text, max(0, c.start() - width // 2), c.start())]
            vals = [(m, v) for m, v in back if v >= floor][-2:]
        if not vals:
            continue
        nums = [v for _, v in vals]
        low, high = min(nums), max(nums)
        flag = None
        if low >= float(cfg["too_large"]):
            flag = "TOO_LARGE" if pursuit == "bid" else "SIZE"
        elif high > float(cfg["size"]):
            flag = "SIZE"
        elif high < float(cfg["small"]):
            flag = "SMALL"
        return {"low": low, "high": high, "flag": flag,
                "snippet": _snip(text, c.start() - 40, vals[-1][0].end() + 20)}
    return None


def labor_standard(text: str, key_rx: str, cfg: dict) -> dict:
    """APPLIES | REFERENCED | NOT_APPLICABLE | AMBIGUOUS | NONE (explicit 'no' beats clause references)."""
    key = re.compile(key_rx, re.I)
    na = re.compile(cfg["not_applicable"], re.I)
    yes = re.compile(cfg["applies"], re.I)
    found = {"no": [], "yes": [], "ref": []}
    for s, e in sentences(text):
        m = key.search(text, s, e)
        if not m:
            continue
        t = _focus(text, s, e, m.start())
        k = "no" if na.search(t) else ("yes" if yes.search(t) else "ref")
        found[k].append(_snip(text, s, e))
    if found["no"] and found["yes"]:
        status = "AMBIGUOUS"
    elif found["no"]:
        status = "NOT_APPLICABLE"
    elif found["yes"]:
        status = "APPLIES"
    elif found["ref"]:
        status = "REFERENCED"
    else:
        status = "NONE"
    return {"status": status, "snippets": (found["no"] + found["yes"] + found["ref"])[:4]}


def other_flags(text: str, patterns: dict) -> dict:
    out = {}
    for code, rx in (patterns or {}).items():
        m = re.search(rx, text, re.I)
        if m:
            out[code] = _snip(text, m.start() - 60, m.end() + 80)
    return out


_SF = re.compile(r"\b(\d{1,3}(?:,\d{3})+|\d{4,7})\s*(?:sf|s\.f\.|gsf|square[- ]f(?:ee|oo)t|sq\.?\s*ft\.?)(?![a-z])",
                 re.I)


def is_facility(opp: dict, lane: Optional[str]) -> bool:
    return (str(opp.get("naics") or "").startswith("23") or str(opp.get("psc") or "")[:1].upper() in ("Y", "Z")
            or lane in CONSTRUCTION_LANES)


def trades(title_desc: str, docs: str, cfg: dict) -> dict:
    counted, detail = [], {}
    for name, rx in (cfg.get("trades") or {}).items():
        r = re.compile(rx, re.I)
        if r.search(title_desc):
            counted.append(name)
            detail[name] = "title/description"
            continue
        n = len(r.findall(docs))
        if n >= int(cfg["doc_min_mentions"]):
            counted.append(name)
            detail[name] = f"attachments x{n}"
    allt = f"{title_desc}\n{docs}"
    sf = max([int(m.group(1).replace(",", "")) for m in _SF.finditer(allt)] or [0])
    new_bldg = bool(re.search(cfg["new_building"], allt, re.I))
    n = len(counted)
    hit = (n >= int(cfg["trades_with_size"]) and (sf >= int(cfg["min_sf"]) or new_bldg)) or n >= int(cfg["trades_any"])
    return {"counted": counted, "where": detail, "count": n, "sf": sf or None, "new_building": new_bldg, "hit": hit}


# ------------------------------------------------------------- evaluate ---

def config(profile: dict) -> Optional[dict]:
    g = profile.get("document_gate")
    if not isinstance(g, dict) or not g.get("enabled", True):
        return None
    return g


def evaluate(opp: dict, docs: str, cfg: dict, pursuit: str = "bid", lane: Optional[str] = None,
             now: Optional[datetime] = None) -> dict:
    """The gate for one notice (pure: no DB, no network)."""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(ET).date()
    title, desc = opp.get("title") or "", opp.get("description") or ""
    text = f"{desc}\n\n{docs}" if docs else desc
    text_read = bool(desc.strip() or docs.strip())
    reasons: list[str] = []
    notes: list[str] = []

    def add(code: str, note: str) -> None:
        if code not in reasons:
            reasons.append(code)
        notes.append(f"{code}: {note}")

    sv = site_visit(text, cfg["site_visit"], today, text_read)
    status = sv["status"]
    if status == "CONFLICT":
        add("SITE_VISIT_CONFLICT", sv["note"])
    elif status == "SITE_VISIT_MISSED":
        add("SITE_VISIT_MISSED", sv["note"])
    elif status == "multiple":
        add("SITE_VISIT_MULTIPLE_DATES", sv["note"])
    elif status == "mandatory":
        add("SITE_VISIT_MANDATORY", sv["note"])
    elif status == "optional":
        add("SITE_VISIT_OPTIONAL", sv["note"])
    elif status == "mentioned" and sv["dates"]:
        add("SITE_VISIT_UNCLEAR", sv["note"])
    elif status == "unknown":
        notes.append(sv["note"])

    q = questions_deadline(text, cfg["questions"], today)
    if q:
        add("QUESTIONS_DEADLINE", f"questions due {q['date']}{' ' + q['time'] if q['time'] else ''}"
                                  f"{' (passed)' if q['past'] else ''}")

    mag = magnitude(text, cfg["magnitude"], pursuit)
    if mag:
        rng = f"${mag['low']:,.0f}" + (f" to ${mag['high']:,.0f}" if mag["high"] != mag["low"] else "")
        if mag["flag"] == "TOO_LARGE":
            add("TOO_LARGE", f"stated magnitude {rng}: too large to bid as prime")
        elif mag["flag"] == "SIZE":
            add("SIZE", f"stated magnitude {rng}: check bonding / capacity")
        elif mag["flag"] == "SMALL":
            add("SMALL", f"stated magnitude {rng}: small job")
        else:
            notes.append(f"stated magnitude {rng}")

    ls = cfg["labor_standards"]
    dba = labor_standard(text, ls["davis_bacon"], ls)
    sca = labor_standard(text, ls["sca"], ls)
    for name, code, res in (("Davis-Bacon", "DAVIS_BACON", dba), ("Service Contract Act", "SCA", sca)):
        st = res["status"]
        if st == "AMBIGUOUS":
            add(f"{code}_AMBIGUOUS", f"{name}: the text says both that it applies and that it does not")
        elif st == "NOT_APPLICABLE":
            add(f"{code}_NOT_APPLICABLE", f"{name} stated as not applicable")
        elif st in ("APPLIES", "REFERENCED"):
            add(code, f"{name} {'applies' if st == 'APPLIES' else 'clause / wage determination referenced'}")

    flags = other_flags(text, cfg.get("flags"))
    labels = {"BONDING": "bonds required", "PAST_PERFORMANCE": "past performance / experience required",
              "LIMITATIONS_ON_SUBCONTRACTING": "limitations on subcontracting (52.219-14)",
              "VA_SUBCONTRACTING_CERT": "VAAR 852.219-75/-76: signed certification due with offer",
              "LICENSING": "license required", "IDIQ_MINIMUM": "IDIQ/BPA minimum stated",
              "TAA": "Trade Agreements Act: products from TAA countries only",
              "SECTION_889": "Section 889: no covered telecom equipment (Huawei, ZTE ...)",
              "BUY_AMERICAN": "Buy American: domestic end products",
              "BRAND_NAME_OR_EQUAL": "brand name or equal: match the salient characteristics",
              "NEW_ONLY": "new, authorized-channel products only (no refurbished or gray market)"}
    for code in flags:
        add(code, labels.get(code, code.lower().replace("_", " ")))

    tr = None
    if is_facility(opp, lane):
        tr = trades(f"{title}\n{desc}", docs, cfg["multi_trade"])
        names = ", ".join(t.replace("_", "/") for t in tr["counted"])
        if tr["hit"]:
            if pursuit == "capture":
                add("TEAMING_LEAD", f"{tr['count']} core trades ({names}): whole-building job; "
                                    "flooring-sub teaming lead")
            else:
                add("TOO_MANY_TRADES", f"{tr['count']} core trades ({names})"
                                       f"{', ' + format(tr['sf'], ',') + ' SF' if tr['sf'] else ''}"
                                       f"{', new building' if tr['new_building'] else ''}: general-contractor job")
        elif tr["count"] >= int(cfg["multi_trade"]["review_at"]):
            add("MULTI_TRADE", f"{tr['count']} core trades ({names}): check who self-performs what")

    dl = as_utc(effective(opp.get("response_deadline"), opp.get("posted_at"))[0])
    deadline_fail = False
    if dl is not None:
        days = (dl - now).total_seconds() / 86400
        dcfg = cfg["deadline"]
        if pursuit == "bid" and days < float(dcfg["fail_days"]):
            add("DEADLINE", f"{max(days, 0):.1f} days to respond")
            deadline_fail = True
        elif days < float(dcfg["flag_days"]):
            add("DEADLINE_TIGHT", f"{max(days, 0):.1f} days to respond")

    fail_codes, review_codes = set(cfg.get("fail") or []), set(cfg.get("review") or [])
    result = "PASS"
    if any(r in review_codes for r in reasons):
        result = "REVIEW"
    if any(r in fail_codes for r in reasons):
        result = "FAIL"
    if result == "FAIL" and pursuit == "capture":
        result = "REVIEW"
        notes.append("capture lead: never FAIL, only REVIEW")
    only_deadline = deadline_fail and not any(r in fail_codes for r in reasons if r != "DEADLINE")
    confidence = "HIGH" if result == "FAIL" and only_deadline else ("MEDIUM" if text_read else "LOW")
    return {
        "result": result, "reasons": reasons, "notes": notes, "confidence": confidence, "text_read": text_read,
        "site_visit": sv, "questions": q, "magnitude": mag, "davis_bacon": dba["status"], "sca": sca["status"],
        "labor_snippets": {"davis_bacon": dba["snippets"], "sca": sca["snippets"]},
        "flags": flags, "trades": tr,
    }


# ------------------------------------------------------------------- Jev ---

JEV_QUESTIONS = {
    "site_visit_mandatory": {
        "type": "noul",
        "instructions": "Is attending the site visit / pre-bid (pre-proposal) conference MANDATORY in order to "
                        "submit an offer for this contract?",
        "criteria": {"true": "Attendance is required; offers from non-attendees may be rejected",
                     "false": "Attendance is optional, encouraged, or there is no site visit"},
    },
    "davis_bacon": {
        "type": "noul",
        "instructions": "Do Davis-Bacon Act prevailing wage requirements apply to this contract?",
        "criteria": {"true": "Davis-Bacon wage rates apply", "false": "Davis-Bacon does not apply"},
    },
}


def second_opinion(opp: dict, g: dict, client: Optional[httpx.Client] = None) -> Optional[dict]:
    """Ask Jev only the questions the regex couldn't settle. None when nothing is ambiguous."""
    qs = {}
    sv = g["site_visit"]
    if sv["status"] in ("CONFLICT",) or (sv["status"] == "mentioned" and sv["dates"]):
        qs["site_visit_mandatory"] = JEV_QUESTIONS["site_visit_mandatory"]
    if g["davis_bacon"] == "AMBIGUOUS":
        qs["davis_bacon"] = JEV_QUESTIONS["davis_bacon"]
    if not qs:
        return None
    if not settings.jev_api_key:
        return {"skipped": "JEV_API_KEY not set"}
    snippets = [h["snippet"] for h in sv.get("hits") or []] + g["labor_snippets"]["davis_bacon"]
    state = jev.build_state(opp, "\n".join(f"- {s}" for s in snippets))
    own = client is None
    client = client or httpx.Client(timeout=30)
    try:
        answers = jev.ask(state, qs, client)
    except Exception as e:      # a second opinion; never blocks the gate
        return {"error": f"{type(e).__name__}: {e}"[:300]}
    finally:
        if own:
            client.close()
    out = {k: (answers.get(k) or {}).get("noul") for k in qs}
    notes = []
    p = out.get("site_visit_mandatory")
    if p is not None:
        notes.append(f"Jev reads the site visit as {'MANDATORY' if p >= 0.5 else 'optional'} (p={p:.2f})")
    p = out.get("davis_bacon")
    if p is not None:
        notes.append(f"Jev reads Davis-Bacon as {'applying' if p >= 0.5 else 'not applying'} (p={p:.2f})")
    return {"answers": out, "notes": notes}


# -------------------------------------------------------------------- run ---

def _docs_text(conn, notice_id: str) -> tuple[str, int]:
    rows = conn.execute(select(notice_documents.c.name, notice_documents.c.text)
                        .where(notice_documents.c.notice_id == notice_id, notice_documents.c.status == "ok")
                        .order_by(notice_documents.c.id)).all()
    parts = [f"=== {r.name} ===\n{r.text or ''}" for r in rows]
    return "\n\n".join(parts), sum(len(r.text or "") for r in rows)


def _latest_labels(conn, pid: str) -> dict[str, str]:
    from .botmoves import counts   # undone rows and held bot no-bids do not count yet
    latest = (select(feedback.c.notice_id, func.max(feedback.c.id).label("fid"))
              .where(feedback.c.profile_id == pid, counts()).group_by(feedback.c.notice_id).subquery())
    return dict(conn.execute(select(feedback.c.notice_id, feedback.c.label)
                             .join(latest, feedback.c.id == latest.c.fid)).all())


def candidates(profiles: dict[str, dict], now: Optional[datetime] = None,
               notice_ids: Optional[list[str]] = None) -> list[tuple[str, str]]:
    """(notice_id, profile_id): open notices that matter (interested/maybe, or labelled interested/bid)."""
    now = now or datetime.now(timezone.utc)
    out: dict[str, str] = {}
    with engine.connect() as conn:
        for pid, profile in profiles.items():
            if config(profile) is None:
                continue
            labels = _latest_labels(conn, pid)
            q = (select(scores.c.notice_id, scores.c.bucket, scores.c.rejected_by, DUE)
                 .join(opportunities, opportunities.c.notice_id == scores.c.notice_id)
                 .where(scores.c.profile_id == pid))
            if notice_ids is not None:
                q = q.where(scores.c.notice_id.in_(notice_ids))
            else:
                q = q.where(backfill.visible_clause())
            for r in conn.execute(q):
                if notice_ids is None:
                    label = labels.get(r.notice_id)
                    wanted = label in ("interested", "bid") or (
                        label is None and r.rejected_by is None and r.bucket in ("interested", "maybe"))
                    dl = as_utc(r.response_deadline)
                    if not wanted or (dl is not None and dl < now - timedelta(days=1)):
                        continue
                out.setdefault(r.notice_id, pid)
    return list(out.items())


def _hash(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, default=str, sort_keys=True).encode()).hexdigest()


def run(profiles: dict[str, dict], notice_ids: Optional[list[str]] = None, force: bool = False,
        now: Optional[datetime] = None, echo: Optional[Callable[[str], None]] = None) -> dict:
    """Evaluate the gate for candidates whose text, deadline, rules or day changed."""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(ET).date()
    stats = {"candidates": 0, "evaluated": 0, "unchanged": 0, "PASS": 0, "REVIEW": 0, "FAIL": 0, "jev": 0}
    todo = candidates(profiles, now, notice_ids)
    stats["candidates"] = len(todo)
    for nid, pid in todo:
        cfg = config(profiles[pid])
        with engine.connect() as conn:
            opp = conn.execute(select(opportunities).where(opportunities.c.notice_id == nid)).first()
            sc = conn.execute(select(scores.c.pursuit, scores.c.lane)
                              .where(scores.c.notice_id == nid, scores.c.profile_id == pid)).first()
            docs, doc_chars = _docs_text(conn, nid)
            prev = conn.execute(select(document_gates.c.input_hash)
                                .where(document_gates.c.notice_id == nid)).scalar()
        if opp is None:
            continue
        opp = dict(opp._mapping)
        pursuit = (sc.pursuit if sc else None) or ("capture" if (opp.get("base_type") or opp.get("type")) in
                                                   CAPTURE_TYPES_DEFAULT else "bid")
        lane = sc.lane if sc else None
        h = _hash(opp.get("title"), opp.get("description"), hashlib.sha256(docs.encode()).hexdigest(),
                  effective(opp.get("response_deadline"), opp.get("posted_at"))[0], pursuit, lane, cfg,
                  today.isoformat())
        if prev == h and not force:
            stats["unchanged"] += 1
            continue
        g = evaluate(opp, docs, cfg, pursuit, lane, now)
        jv = second_opinion(opp, g) if cfg.get("jev_second_opinion", True) and \
            ((profiles[pid].get("jev") or {}).get("enabled", True)) else None
        if jv and jv.get("notes"):
            g["notes"] += jv["notes"]
            stats["jev"] += 1
        sv = g["site_visit"]
        values = dict(
            profile_id=pid, input_hash=h, result=g["result"], reasons=g["reasons"], notes=g["notes"],
            confidence=g["confidence"], text_read=g["text_read"], doc_chars=doc_chars, site_visit=sv,
            site_visit_status=sv["status"],
            site_visit_date=(datetime.combine(date.fromisoformat(sv["date"]), datetime.min.time(), tzinfo=timezone.utc)
                             if sv.get("date") else None),
            questions_deadline=(datetime.combine(date.fromisoformat(g["questions"]["date"]), datetime.min.time(),
                                                 tzinfo=timezone.utc) if g["questions"] else None),
            questions_text=g["questions"]["snippet"] if g["questions"] else None,
            magnitude=g["magnitude"], davis_bacon=g["davis_bacon"], sca=g["sca"],
            flags={**g["flags"], **{"_labor": g["labor_snippets"]}}, trades=g["trades"], jev=jv,
            evaluated_at=utcnow())
        with engine.begin() as conn:
            if prev is not None or conn.execute(select(document_gates.c.notice_id)
                                                .where(document_gates.c.notice_id == nid)).first():
                conn.execute(update(document_gates).where(document_gates.c.notice_id == nid).values(**values))
            else:
                conn.execute(insert(document_gates).values(notice_id=nid, **values))
        stats["evaluated"] += 1
        stats[g["result"]] += 1
        if echo:
            echo(f"{nid}: {g['result']} {', '.join(g['reasons'])}")
    return stats


def get(notice_id: str) -> Optional[dict]:
    with engine.connect() as conn:
        r = conn.execute(select(document_gates).where(document_gates.c.notice_id == notice_id)).first()
    if r is None:
        return None
    d = dict(r._mapping)
    for k in ("site_visit_date", "questions_deadline", "evaluated_at"):
        d[k] = as_utc(d[k]).isoformat() if d.get(k) else None
    if isinstance(d.get("flags"), dict):
        d["flags"] = {k: v for k, v in d["flags"].items() if not k.startswith("_")}
    return d


def summary(notice_id: str) -> Optional[dict]:
    """The compact block for webhook payloads."""
    g = get(notice_id)
    if g is None:
        return None
    sv = g.get("site_visit") or {}
    q = g.get("questions_text")
    return {
        "result": g["result"], "reasons": g["reasons"], "confidence": g["confidence"], "notes": g["notes"],
        "site_visit": {"status": sv.get("status"), "date": sv.get("date"), "time": sv.get("time"),
                       "dates": sv.get("dates")},
        "questions_deadline": (g["questions_deadline"] or "")[:10] or None, "questions_text": q,
        "magnitude": g.get("magnitude"), "davis_bacon": g.get("davis_bacon"), "sca": g.get("sca"),
        "flags": sorted((g.get("flags") or {}).keys()),
        "trades": {k: (g.get("trades") or {}).get(k) for k in ("count", "counted", "hit")} if g.get("trades") else None,
        "evaluated_at": g["evaluated_at"],
    }


# --------------------------------------------------------- site visits ---

def _alert_cfg(profile: dict) -> Optional[dict]:
    c = profile.get("site_visit_alerts")
    if not isinstance(c, dict) or not c.get("enabled", True):
        return None
    return {"business_days": int(c.get("business_days", 3)), "optional": bool(c.get("optional", True))}


def upcoming_site_visits(profiles: dict[str, dict], today: Optional[date] = None) -> list[dict]:
    """Site visits today or within each profile's business-day window, mandatory first."""
    today = today or datetime.now(ET).date()
    out = []
    with engine.connect() as conn:
        rows = conn.execute(select(document_gates.c.notice_id, document_gates.c.profile_id,
                                   document_gates.c.site_visit, document_gates.c.site_visit_status)
                            .where(document_gates.c.site_visit_status.in_(
                                ["mandatory", "optional", "CONFLICT", "multiple", "mentioned"]))).all()
        from .db import sam_cancelled_ids
        cancelled = sam_cancelled_ids(conn)
        hidden = backfill.hidden_ids(conn)
        for r in rows:
            profile = profiles.get(r.profile_id)
            acfg = _alert_cfg(profile) if profile else None
            if acfg is None:
                continue
            labels = _latest_labels(conn, r.profile_id)
            if labels.get(r.notice_id) in ("not_interested", "no_bid", "won", "lost", "cancelled"):
                continue
            if r.notice_id in cancelled:
                continue          # cancelled on SAM.gov: no site visit to go to
            if r.notice_id in hidden:
                continue          # E-Rate catch-up lead not shown yet
            sv = r.site_visit or {}
            end = business_days.window_end(today, acfg["business_days"])
            in_win = [d for d in sv.get("dates") or [] if today <= date.fromisoformat(d) <= end]
            if not in_win:
                continue
            st = r.site_visit_status
            if st == "mentioned" and labels.get(r.notice_id) not in ("interested", "bid"):
                continue                      # attendance not stated: only alerted on notices you labelled
            tier = "optional" if st in ("optional", "mentioned") else "mandatory"
            if tier == "optional" and not acfg["optional"]:
                continue
            d = date.fromisoformat(in_win[0])
            out.append({"notice_id": r.notice_id, "profile_id": r.profile_id, "tier": tier, "status": st,
                        "visit_date": in_win[0], "time": sv.get("time") if sv.get("date") == in_win[0] else None,
                        "business_days_until": business_days.business_days_until(d, today),
                        "snippet": next((h["snippet"] for h in sv.get("hits") or []
                                         if h.get("date") == in_win[0]), None)})
    return sorted(out, key=lambda a: (a["tier"] != "mandatory", a["visit_date"]))


def _sv_line(a: dict, opp: dict) -> str:
    d = date.fromisoformat(a["visit_date"])
    when = f"{d:%a %b} {d.day}" + (f" {a['time']}" if a.get("time") else "")
    days = "TODAY" if a["business_days_until"] == 0 else f"in {a['business_days_until']} business day(s)"
    extra = {"CONFLICT": " (wording conflicts: mandatory AND optional)",
             "multiple": " (several dates listed)",
             "mentioned": " (attendance not stated: check the notice)"}.get(a["status"], "")
    due, corrected = effective(opp.get("response_deadline"), opp.get("posted_at"))
    due = as_utc(due)
    offers = f"offers due {due:%Y-%m-%d}" + (f" ({NOTE})" if corrected else "") if due else "no deadline"
    lines = [f"{a['tier'].upper()} site visit {when} ({days}){extra}: {opp.get('title')}",
             f"    {opp.get('solicitation_number') or ''} · " + offers]
    if a.get("snippet"):
        lines.append(f'    "{a["snippet"]}"')
    lines.append(f"    {opp.get('link') or ''}")
    return "\n".join(lines)


def site_visit_alerts(profiles: dict[str, dict], today: Optional[date] = None, dry_run: bool = False) -> dict:
    """Email + webhook for site visits inside the window; once per notice per day; silent otherwise.

    Mandatory visits trigger the email; optional ones are listed below them at
    a lower tier (and sent to the bots with priority "low"). Email and webhook
    are tracked apart: a failed one is retried alone the same day (capped,
    scanner/alerting.py); the one that went out is not sent again. The email
    can be held for the daily digest or turned off (notify.email.alerts.site_visit)."""
    today = today or datetime.now(ET).date()
    day = today.isoformat()
    now = utcnow()
    todo = upcoming_site_visits(profiles, today)
    stats = {"in_window": len(todo), "mandatory": 0, "optional": 0, "sent": 0, "failed": 0, "already": 0}
    with engine.connect() as conn:
        prev = {(r.notice_id, r.profile_id): r for r in conn.execute(
            select(sv_table).where(sv_table.c.alert_day == day))}

    def retry(r, channel: str) -> bool:
        return alerting.retry_due(getattr(r, f"{channel}_status"), getattr(r, f"{channel}_attempts"),
                                  getattr(r, f"{channel}_at") or r.created_at, now, use_backoff=False)

    by_profile: dict[str, list[tuple[dict, dict]]] = {}
    for a in todo:
        p = prev.get((a["notice_id"], a["profile_id"]))
        a["prev"] = p
        a["email"] = p is None or (a["tier"] == "mandatory" and retry(p, "email"))
        a["webhook"] = p is None or retry(p, "webhook")
        if not (a["email"] or a["webhook"]):
            stats["already"] += 1
            continue
        stats[a["tier"]] += 1
        with engine.connect() as conn:
            row = conn.execute(select(scores, opportunities)
                               .join(opportunities, opportunities.c.notice_id == scores.c.notice_id)
                               .where(scores.c.notice_id == a["notice_id"],
                                      scores.c.profile_id == a["profile_id"])).first()
        if row is not None:
            by_profile.setdefault(a["profile_id"], []).append((a, dict(row._mapping)))
    if dry_run:
        stats["would_alert"] = [a["notice_id"] for items in by_profile.values() for a, _ in items]
        return stats
    if by_profile:       # the corrected link, when someone set one
        lead_link.attach([row for items in by_profile.values() for _, row in items])
    for pid, items in by_profile.items():
        cfg = profiles[pid].get("notify") or {}
        hook_on = notify.webhook_wants(cfg, "opportunity.site_visit")
        email_cfg = cfg.get("email") or {}
        to = email_cfg.get("to") or []
        email_on = bool(email_cfg.get("enabled") and settings.smtp_host and to)
        mode = alerting.email_mode(cfg, "site_visit")
        hook_status: dict[str, str] = {}
        for a, row in items:
            if not a["webhook"]:
                continue
            if not hook_on:
                hook_status[a["notice_id"]] = "off"
                continue
            body = notify.payload(row, pid)
            body.update({"event": "opportunity.site_visit", "alert_label": f"{a['tier'].capitalize()} site visit",
                         "site_visit": {"tier": a["tier"], "status": a["status"], "date": a["visit_date"],
                                        "time": a.get("time"), "business_days_until": a["business_days_until"],
                                        "text": a.get("snippet")},
                         "priority": "high" if a["tier"] == "mandatory" else "low"})
            ok, _ = notify.send_webhook(body)
            hook_status[a["notice_id"]] = "sent" if ok else "failed"
        mandatory = [(a, r) for a, r in items if a["tier"] == "mandatory" and a["email"]]
        optional = [(a, r) for a, r in items if a["tier"] == "optional" and a["prev"] is None]
        if not email_on or mode == "off":
            email_status = "off"
        elif mode == "digest":
            email_status = "digest"          # the daily digest lists the visits in the window
        elif not mandatory:
            email_status = "skipped"
        else:
            body = "\n\n".join(_sv_line(a, r) for a, r in mandatory)
            if optional:
                body += "\n\nOptional site visits (lower priority):\n\n" + "\n\n".join(_sv_line(a, r) for a, r in optional)
            subject = (f"[{pid}] {len(mandatory)} mandatory site visit{'s' if len(mandatory) > 1 else ''} "
                       f"within {_alert_cfg(profiles[pid])['business_days']} business days")
            ok, _ = notify.send_email(to, subject, [r for _, r in mandatory + optional], intro=body)
            email_status = "sent" if ok else "failed"
        for a, _ in items:
            p = a["prev"]
            es = None
            if a["tier"] == "mandatory" and a["email"]:
                es = email_status
            elif a["tier"] == "optional" and p is None:
                es = "listed" if email_status == "sent" else (email_status if email_status in ("off", "digest")
                                                              else "skipped")
            hs = hook_status.get(a["notice_id"])
            stats["failed" if "failed" in (es, hs) else "sent"] += 1
            values: dict[str, Any] = {}
            if es is not None:
                values.update(email_status=es, email_at=now,
                              email_attempts=(((p.email_attempts or 1) if p is not None else 0)
                                              + (1 if es in ("sent", "failed") else 0)))
            if hs is not None:
                values.update(webhook_status=hs, webhook_at=now,
                              webhook_attempts=(((p.webhook_attempts or 1) if p is not None else 0)
                                                + (1 if hs in ("sent", "failed") else 0)))
            with engine.begin() as conn:
                if p is not None:
                    if values:
                        conn.execute(update(sv_table).where(sv_table.c.id == p.id).values(**values))
                    continue
                values.setdefault("email_status", "off")
                values.setdefault("webhook_status", "off")
                values.update(notice_id=a["notice_id"], profile_id=pid, alert_day=day, visit_date=a["visit_date"],
                              tier=a["tier"], created_at=now)
                try:
                    with conn.begin_nested():
                        conn.execute(insert(sv_table).values(**values))
                except IntegrityError:
                    pass
    return stats


def digest_pending(profiles: dict[str, dict], profile_id: str,
                   today: Optional[date] = None) -> tuple[str, Callable[[], None]]:
    """(text, mark) for the daily digest when site-visit emails are set to "digest":
    the visits inside the alert window today (nothing to mark: re-listed daily, like the alert)."""
    items = [a for a in upcoming_site_visits(profiles, today or datetime.now(ET).date())
             if a["profile_id"] == profile_id]
    if not items:
        return "", lambda: None
    with engine.connect() as conn:
        rows = [dict(r._mapping) for r in conn.execute(
            select(opportunities).where(opportunities.c.notice_id.in_({a["notice_id"] for a in items})))]
        opps = {o["notice_id"]: o for o in lead_link.attach(rows, conn)}      # with the link in force
    lines = [_sv_line(a, opps.get(a["notice_id"], {})) for a in items]
    return "Site visits in the alert window:\n\n" + "\n\n".join(lines), lambda: None
