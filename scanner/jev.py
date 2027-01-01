"""Jev (TypeSafe AI's decision model) as a second opinion on candidate notices.

Jev reads a "state" (here: the notice plus excerpts of its attachments) and
answers typed questions with calibrated probabilities, in ~0.1-0.3 s, for
$0.042 per million input tokens. For each candidate notice we ask:

  fit            Score  how well the job fits Pardo Digital (0-100)
  flooring_main  Noul   is commercial flooring the MAIN work? (0-1)
  it_remote      Noul   is this IT work a small firm can do remotely? (0-1)
  cots_it        Noul   is it a commercial off-the-shelf IT product a reseller can
                        source from a distributor? (0-1)
  line           Choice flooring | cloud_it | it_hardware | other

Shadow mode (profile `jev.mode: shadow`, the default): answers are stored and
shown next to the rule score, and `report()` compares them with the rules and
with Julio's labels. They do not change scores or alerts, with one exception:
`jev.remote_it_pass` lets a remote-capable IT notice listed in another state
pass the geography rule (see scoring.score_notice).

Candidates are the same notices whose attachments the scanner reads (current
matches + "not relevant" rejects whose codes point at a track), once their
documents have been checked, so Jev judges the real scope, not a one-liner.
A notice is re-assessed when it is amended or its documents change.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

import httpx
from sqlalchemy import delete, func, insert, or_, select, update

from . import documents
from .config import settings
from .db import (
    as_utc, document_checks, engine, feedback, jev_assessments, lead_attachments, notice_documents,
    opportunities, scores, utcnow,
)
from .effective_deadline import API_COLUMNS, DUE, effective, row_fields
from .erate.backfill import visible_clause
from .scoring import rescue_worthy

PRICE_PER_M_INPUT = 0.042            # USD, TypeSafe list price; output tokens are free
MAX_PER_CYCLE = 150
DESCRIPTION_CHARS = 6_000
DOC_CHARS_TOTAL = 30_000             # Jev: irrelevant text lowers accuracy; keep the scope
DOC_CHARS_PER_FILE = 12_000
SCOPE_NAME = re.compile(r"\b(sow|pws|soo|statement of (work|objectives)|performance work|scope|"
                        r"specification|requirements?|rfq|rfp|solicitation|combined)\b", re.I)
# Amendments and Q&A change or answer what the original files say (due date, price range,
# removed clauses), so they are read before the original scope files.
AMENDMENT_NAME = re.compile(r"amend|\bamdt?\b|\bamd[\s_-]*\d|\bsf[\s_-]?30\b|\bmod(ification)?\b|"
                            r"q\s*&\s*a|\bq\s*and\s*a\b|\bqa\b|questions?|answers?|clarification|"
                            r"responses?\s+to", re.I)

DEFAULT_COMPANY = (
    "Pardo Digital LLC is a small, service-disabled veteran-owned business (SDVOSB) in Atlanta, GA "
    "with three lines of work: (1) Commercial IT hardware and software resale: new, factory-sealed "
    "products bought from authorized US distributors such as TD SYNNEX and delivered anywhere in the "
    "US: computers, laptops, tablets, servers, storage, networking (switches, routers, firewalls, "
    "wireless access points), printers, barcode and label printers, scanners, monitors, peripherals, "
    "audio-visual equipment, UPS and software licenses. (2) Cloud & IT services: AWS cloud, cloud "
    "migration, DevOps and infrastructure as code, web and software development, databases, IT help "
    "desk; performed remotely for clients anywhere in the US; no security clearances. (3) Commercial "
    "flooring: installing, repairing and replacing carpet, carpet tile, luxury vinyl (LVT/LVP), VCT, "
    "resilient flooring and rubber base, on site in GA, AL, FL, SC, NC, TN and MS. It does not supply "
    "specialized military spare parts ordered by NSN, weapon-system spares, medical or laboratory "
    "equipment, or repair and overhaul work, and it does not do other construction trades as the main "
    "work (electrical, HVAC, plumbing, roofing, paving, demolition), classified work, or specialized "
    "defense systems."
)

# How the answers are used in scoring (scoring.JEV_LINE_TRACKS, scoring.COTS_IT_MIN):
# line "it_hardware" stands for the resell_supply track, and a low fit on that
# track only moves a lead down when cots_it says it is not a commercial IT product.


def brief_hash(profile: dict) -> str:
    """Changes whenever the questions Jev is asked change (company text, lines,
    menu). An answer given under another brief is re-asked."""
    import hashlib
    import json
    return hashlib.sha256(json.dumps(questions(profile), sort_keys=True).encode()).hexdigest()[:16]


def questions(profile: dict) -> dict:
    company = ((profile.get("jev") or {}).get("company") or DEFAULT_COMPANY).strip()
    qs = _base_questions(company)
    m = menu(profile)
    if m:
        qs["lane"] = {
            "type": "choice",
            "instructions": f"{company}\n\nWhat should Pardo Digital do with this contract opportunity?",
            "criteria": m["lanes"],
        }
    return qs


def _base_questions(company: str) -> dict:
    return {
        "fit": {
            "type": "score",
            "instructions": f"{company}\n\nHow well does this contract opportunity fit Pardo Digital, "
                            "judged by the actual work required?",
            "criteria": [
                "Not a fit: the work is outside all of Pardo's lines",
                "Weak fit: loosely related, but the main work is something Pardo does not do",
                "Possible fit: one of Pardo's lines is a real, sizable part of the work",
                "Strong fit: the core work is exactly one of Pardo's lines",
            ],
        },
        "flooring_main": {
            "type": "noul",
            "instructions": "Is commercial flooring (carpet, carpet tile, vinyl/LVT/LVP, VCT, resilient "
                            "flooring, rubber base) installation, repair or replacement the MAIN work of "
                            "this contract?",
            "criteria": {"true": "Flooring is the main scope of work",
                         "false": "Flooring is absent, or only a minor part of other work"},
        },
        "it_remote": {
            "type": "noul",
            "instructions": "Is this information technology work (software, cloud, web, data, IT support "
                            "services) that a small contractor could perform mostly remotely, without "
                            "security clearances or deep expertise in a specialized military system?",
            "criteria": {"true": "Remote-capable IT services a small firm could deliver",
                         "false": "Not IT services, or needs on-site staff, clearances, hardware, or "
                                  "specialized defense-system expertise"},
        },
        "cots_it": {
            "type": "noul",
            "instructions": "Is this a purchase of commercial off-the-shelf IT products (computers, servers, "
                            "storage, networking, printers, peripherals, audio-visual equipment or software "
                            "licenses) that a reseller can source from a distributor such as TD SYNNEX and "
                            "deliver, as opposed to a military spare part ordered by NSN, a repair or "
                            "overhaul, or work done on site?",
            "criteria": {"true": "A commercial IT product purchase a reseller can source and deliver",
                         "false": "Not a commercial IT product: a military or industrial part, a repair, "
                                  "services, construction or other on-site work"},
        },
        "line": {
            "type": "choice",
            "instructions": "Which kind of work is this contract mainly for?",
            "criteria": {
                "flooring": "Commercial flooring installation, repair or replacement",
                "cloud_it": "IT services: cloud, software, web, data or IT support",
                "it_hardware": "Commercial IT products to deliver: computers, servers, storage, networking, "
                               "printers, peripherals, audio-visual equipment or software licenses",
                "other": "Anything else (other construction trades, military or industrial spare parts, "
                         "medical or laboratory equipment, other supplies, services)",
            },
        },
    }


# Menu with abstain (review doc section 6, idea 3). Shadow mode only for now: Jev
# also picks a lane, the answers are stored and compared with the score, and
# nothing moves. The cutoffs start empty (no abstain) and are set from the
# decision log; until then the Needs you list stays empty.
DEFAULT_LANES = {
    "bid": "Pardo should prepare a bid: the main work is one of its lines and it can qualify",
    "watch": "Worth following but not ready to bid (early notice, sources sought, or the files are not out)",
    "research": "Could fit, but something must be checked first (unclear scope, staffing, bonding, site visit)",
    "no_bid": "Pardo should pass: not its work, it can't qualify, or the deadline is too close",
}


def menu(profile: dict) -> Optional[dict]:
    """The profile's jev.menu settings, or None when the menu is off."""
    m = (profile.get("jev") or {}).get("menu")
    if not isinstance(m, dict) or not m.get("enabled", True):
        return None
    lanes = m.get("lanes") or DEFAULT_LANES
    return {"mode": m.get("mode", "shadow"), "lanes": dict(lanes),
            "abstain_below": m.get("abstain_below"), "abstain_margin": m.get("abstain_margin")}


def abstains(lane_confidence: Optional[float], lane_margin: Optional[float], m: Optional[dict]) -> Optional[bool]:
    """Would the menu abstain (put the notice on Needs you)? None while no cutoff is set."""
    if not m or (m.get("abstain_below") is None and m.get("abstain_margin") is None):
        return None
    if lane_confidence is None:
        return None
    if m.get("abstain_below") is not None and lane_confidence < float(m["abstain_below"]):
        return True
    if m.get("abstain_margin") is not None and lane_margin is not None and lane_margin < float(m["abstain_margin"]):
        return True
    return False


def _settings(profile: dict) -> Optional[dict]:
    j = profile.get("jev")
    if not isinstance(j, dict) or not j.get("enabled", True):
        return None
    return {"mode": j.get("mode", "shadow"), "max_per_cycle": int(j.get("max_per_cycle", MAX_PER_CYCLE))}


# ---------------------------------------------------------------- state ---

WORK_NAME = re.compile(r"\b(sow|pws|soo|statement of (work|objectives)|performance work|scope|"
                       r"specification)", re.I)


# The line-item schedule (SF-1449, price / bid schedule, CLINs, bill of
# materials) says what is actually bought and how many. Dec 22: read right after
# amendments, before the statement of work, so a hardware buy's items fit the budget.
SCHEDULE_NAME = re.compile(r"\bsf[\s_-]?1449\b|schedule|\bclins?\b|line[\s_-]?items?|\bbom\b|"
                           r"bill[\s_-]+of[\s_-]+materials?|price[\s_-]+(list|sheet)|pricing|quote[\s_-]+sheet|"
                           r"salient", re.I)


SCHEDULE_CHARS = 8_000


def _excerpt_rank(name: str) -> int:
    if AMENDMENT_NAME.search(name):
        return 0
    if SCHEDULE_NAME.search(name):
        return 1
    if WORK_NAME.search(name):
        return 2
    return 3 if SCOPE_NAME.search(name) else 4


def lead_doc_chars(conn, notice_ids: Optional[list[str]] = None) -> dict[str, int]:
    """Characters of attachment text read for GPR / hand-added leads
    (scanner.attachments -> lead_attachments), per notice. These leads have no
    notice_documents or document_checks rows (scanner.documents reads SAM.gov
    files only), so this is what tells Jev and the summaries that their files
    were read, and when more were."""
    q = (select(lead_attachments.c.notice_id, func.sum(lead_attachments.c.extracted_chars))
         .where(lead_attachments.c.status == "parsed", lead_attachments.c.extracted_chars > 0)
         .group_by(lead_attachments.c.notice_id))
    if notice_ids is not None:
        q = q.where(lead_attachments.c.notice_id.in_(list(notice_ids)))
    return {nid: int(n or 0) for nid, n in conn.execute(q)}


def doc_chars_for(conn, notice_id: str) -> int:
    """Attachment text read for one notice: SAM.gov files, else a lead's own files."""
    row = conn.execute(select(document_checks.c.chars).where(document_checks.c.notice_id == notice_id)).first()
    if row is not None:          # a SAM notice scanner.documents checked, even one with 0 chars
        return int(row.chars or 0)
    return lead_doc_chars(conn, [notice_id]).get(notice_id, 0)


def _doc_excerpts(conn, notice_id: str, total: int = DOC_CHARS_TOTAL,
                  per_file: int = DOC_CHARS_PER_FILE) -> str:
    rows = conn.execute(select(notice_documents.c.name, notice_documents.c.text)
                        .where(notice_documents.c.notice_id == notice_id,
                               notice_documents.c.status == "ok")
                        .order_by(notice_documents.c.posted_at.desc(), notice_documents.c.id)).all()
    if not rows:
        # GPR / hand-added leads: the files scanner.attachments downloaded and read
        rows = conn.execute(select(lead_attachments.c.filename.label("name"),
                                   lead_attachments.c.extracted_text.label("text"))
                            .where(lead_attachments.c.notice_id == notice_id,
                                   lead_attachments.c.status == "parsed")
                            .order_by(lead_attachments.c.id)).all()
    # amendments and Q&A first, then the statement of work / spec, then the solicitation
    # itself, then the rest (newest first within each), so a long solicitation can't
    # crowd the scope out of a small budget
    rows = sorted(rows, key=lambda r: _excerpt_rank(r.name or ""))
    parts, budget = [], total
    for r in rows:
        if budget <= 500:
            break
        # a price sheet read cell by cell can be long: its share stays small,
        # so the statement of work still fits for services jobs
        cap = min(per_file, SCHEDULE_CHARS) if _excerpt_rank(r.name or "") == 1 else per_file
        text = re.sub(r"\s+\n", "\n", (r.text or ""))[: min(cap, budget)]
        parts.append(f"=== {r.name} ===\n{text}")
        budget -= len(text)
    return "\n\n".join(parts)


def build_state(opp: dict, docs: str, description_chars: int = DESCRIPTION_CHARS) -> str:
    place = ", ".join(x for x in (opp.get("pop_city"), opp.get("pop_state")) if x) or "not stated"
    dl = as_utc(effective(opp.get("response_deadline"), opp.get("posted_at"))[0])
    lines = [
        f"TITLE: {opp.get('title') or ''}",
        f"AGENCY: {' / '.join(x for x in (opp.get('department'), opp.get('subtier'), opp.get('office')) if x)}",
        f"NOTICE TYPE: {opp.get('type') or ''}",
        f"SET-ASIDE: {opp.get('set_aside') or opp.get('set_aside_code') or 'none'}",
        f"NAICS: {opp.get('naics') or '-'}   PSC: {opp.get('psc') or '-'}",
        f"PLACE OF PERFORMANCE: {place}",
        f"RESPONSE DEADLINE: {dl:%Y-%m-%d}" if dl else "RESPONSE DEADLINE: not stated",
        "",
        "DESCRIPTION:",
        (opp.get("description") or "(none)")[:description_chars],
    ]
    if docs:
        lines += ["", "ATTACHMENTS (excerpts):", docs]
    return "\n".join(lines)


# ----------------------------------------------------------------- call ---

def ask(state: str, qs: dict, client: httpx.Client) -> dict:
    body = {"model": settings.jev_model, "state": state, "questions": qs}
    headers = {"Authorization": f"Bearer {settings.jev_api_key}"}
    for attempt in range(3):
        resp = client.post(settings.jev_url, json=body, headers=headers)
        if resp.status_code in (429, 529) and attempt < 2:
            time.sleep(2 * (attempt + 1))
            continue
        if resp.status_code >= 400:
            raise RuntimeError(f"Jev HTTP {resp.status_code}: {resp.text[:200]}")
        return resp.json()
    raise RuntimeError("Jev: too many retries")


def parse(answers: dict) -> dict:
    a = answers or {}
    fit = a.get("fit") or {}
    n_levels = max(len(fit.get("legend") or {}), 4)
    out = {
        "fit": round(100 * float(fit["score"]) / (n_levels - 1), 1) if fit.get("score") is not None else None,
        "flooring_main": (a.get("flooring_main") or {}).get("noul"),
        "it_remote": (a.get("it_remote") or {}).get("noul"),
        "cots_it": (a.get("cots_it") or {}).get("noul"),
        "line": (a.get("line") or {}).get("choice"),
        "lane": None, "lane_confidence": None, "lane_margin": None,
    }
    lane = a.get("lane") or {}
    if lane.get("choice"):
        probs = sorted((float(v) for v in (lane.get("probabilities") or {}).values()), reverse=True)
        conf = lane.get("confidence")
        out.update(lane=str(lane["choice"])[:16],
                   lane_confidence=float(conf) if conf is not None else (probs[0] if probs else None),
                   lane_margin=round(probs[0] - probs[1], 4) if len(probs) >= 2 else None)
    return out


# ------------------------------------------------------------ candidates ---

def candidates(profiles: dict[str, dict], now: Optional[datetime] = None) -> list[tuple[str, str]]:
    """(notice_id, profile_id) pairs to (re)assess, matches first."""
    now = now or datetime.now(timezone.utc)
    active = {pid for pid, p in profiles.items() if _settings(p)}
    if not active:
        return []
    eligible = documents.eligible({pid: profiles[pid] for pid in active}, now)
    # An answer given under an older brief (company text, lines, menu) is
    # re-asked: after a brief change every open candidate is asked again.
    briefs = {pid: brief_hash(profiles[pid]) for pid in active}
    with engine.connect() as conn:
        checks = {r.notice_id: (r.notice_version, r.chars or 0) for r in conn.execute(select(document_checks))}
        lead_chars = lead_doc_chars(conn)
        done = {r.notice_id: (r.notice_version, r.doc_chars or 0, r.error, r.brief_hash) for r in conn.execute(
            select(jev_assessments.c.notice_id, jev_assessments.c.notice_version,
                   jev_assessments.c.doc_chars, jev_assessments.c.error, jev_assessments.c.brief_hash))}
    out, seen = [], set()
    for nid, version, pid, _key in eligible:
        chk = checks.get(nid)
        if not chk or chk[0] != version:
            continue                      # wait until its documents have been read
        seen.add(nid)
        prev = done.get(nid)
        if prev and prev[0] == version and prev[1] == chk[1] and not prev[2] and prev[3] == briefs[pid]:
            continue                      # already assessed on the same text and brief
        out.append((nid, pid))
    # Then every other open notice that passed the hard filters (set-aside,
    # type, deadline) on its description alone, so Jev can catch what the
    # keywords miss. Re-asked when the notice changes or its documents are read.
    with engine.connect() as conn:
        rest = conn.execute(
            select(scores.c.notice_id, scores.c.profile_id, opportunities.c.version,
                   scores.c.rejected_by, opportunities.c.set_aside_code)
            .join(opportunities, opportunities.c.notice_id == scores.c.notice_id)
            .where(scores.c.profile_id.in_(list(active)),
                   or_(scores.c.rejected_by.is_(None),
                       scores.c.rejected_by.in_(["not_relevant", "geography", "jev"])),
                   or_(DUE.is_(None),
                       DUE >= now), visible_clause())
            .order_by(opportunities.c.posted_at.desc())).all()
    for r in rest:
        if r.notice_id in seen:
            continue
        if r.rejected_by is not None and not rescue_worthy(r.set_aside_code, profiles[r.profile_id]):
            continue                      # unrestricted/uncertified rejects: only kept ones are asked
        seen.add(r.notice_id)
        prev = done.get(r.notice_id)
        chk = checks.get(r.notice_id)
        if chk and chk[0] == r.version:
            continue                      # handled above once documents are read
        if prev and prev[0] == r.version and not prev[2] and prev[3] == briefs[r.profile_id] \
                and prev[1] >= lead_chars.get(r.notice_id, 0):
            continue                      # (a lead's own files read since: ask again with them)
        out.append((r.notice_id, r.profile_id))
    return out


# ------------------------------------------------------------------- run ---

def run(profiles: dict[str, dict], client: Optional[httpx.Client] = None,
        echo: Optional[Callable[[str], None]] = None,
        notice_ids: Optional[list[str]] = None) -> dict:
    if not settings.jev_api_key:
        return {"skipped": "no JEV_API_KEY"}
    if notice_ids is not None:
        pid = next(iter(profiles))
        todo = [(n, pid) for n in notice_ids]
    else:
        todo = candidates(profiles)
    limit = min((_settings(p) or {}).get("max_per_cycle", MAX_PER_CYCLE) for p in profiles.values())
    stats = {"candidates": len(todo), "assessed": 0, "errors": 0, "input_tokens": 0}
    todo = todo[:limit]
    if not todo:
        return stats
    own = client is None
    client = client or httpx.Client(timeout=45)
    try:
        for nid, pid in todo:
            with engine.connect() as conn:
                opp = conn.execute(select(opportunities).where(opportunities.c.notice_id == nid)).first()
                if not opp:
                    continue
                opp = dict(opp._mapping)
                docs = _doc_excerpts(conn, nid)
                doc_chars = doc_chars_for(conn, nid)
            row = {"notice_id": nid, "profile_id": pid, "notice_version": opp["version"],
                   "doc_chars": doc_chars, "model": None, "answers": None, "input_tokens": None,
                   "latency_ms": None, "error": None, "assessed_at": utcnow(),
                   "fit": None, "flooring_main": None, "it_remote": None, "cots_it": None, "line": None,
                   "lane": None, "lane_confidence": None, "lane_margin": None,
                   "brief_hash": brief_hash(profiles[pid])}
            started = time.monotonic()
            try:
                res = ask(build_state(opp, docs), questions(profiles[pid]), client)
                row.update(parse(res.get("answers")), model=str(res.get("model") or "")[:32],
                           answers=res.get("answers"),
                           input_tokens=(res.get("usage") or {}).get("input_tokens"))
                stats["assessed"] += 1
                stats["input_tokens"] += row["input_tokens"] or 0
            except Exception as e:
                row["error"] = f"{type(e).__name__}: {e}"[:500]
                stats["errors"] += 1
            row["latency_ms"] = int(1000 * (time.monotonic() - started))
            with engine.begin() as conn:
                conn.execute(delete(jev_assessments).where(jev_assessments.c.notice_id == nid))
                conn.execute(insert(jev_assessments).values(**row))
                from .decisions import jev_call
                jev_call(conn, row=row, profile=profiles[pid])
                if row["fit"] is not None or row["it_remote"] is not None:
                    # Jev's answers feed the score (remote IT, promote/drop):
                    # rescore this notice in the same cycle
                    res = conn.execute(update(scores).where(scores.c.notice_id == nid)
                                       .values(profile_hash="stale"))
                    stats["rescore"] = stats.get("rescore", 0) + (res.rowcount or 0)
            if echo:
                echo(f"{nid}: fit={row['fit']} flooring_main={row['flooring_main']} "
                     f"it_remote={row['it_remote']} cots_it={row['cots_it']} line={row['line']} "
                     f"{row['error'] or ''}")
            if stats["errors"] >= 5 and stats["assessed"] == 0:
                stats["stopped"] = "5 errors in a row; check JEV_API_KEY / service status"
                break
    finally:
        if own:
            client.close()
    stats["est_cost_usd"] = round(stats["input_tokens"] * PRICE_PER_M_INPUT / 1e6, 5)
    return stats


# ---------------------------------------------------------------- report ---

def report(profile_id: str, now: Optional[datetime] = None) -> dict:
    """How Jev's answers compare with the rules and with Julio's labels."""
    now = now or datetime.now(timezone.utc)
    j, s, o = jev_assessments, scores, opportunities
    with engine.connect() as conn:
        rows = conn.execute(
            select(j.c.notice_id, j.c.fit, j.c.flooring_main, j.c.it_remote, j.c.line, j.c.assessed_at,
                   j.c.error, j.c.lane, j.c.lane_confidence, j.c.lane_margin, s.c.bucket, s.c.score, s.c.track, s.c.rejected_by, o.c.title,
                   o.c.set_aside_code, *API_COLUMNS, o.c.pop_state)
            .join(s, (s.c.notice_id == j.c.notice_id) & (s.c.profile_id == profile_id))
            .join(o, o.c.notice_id == j.c.notice_id)).all()
        tokens_30d = conn.execute(select(func.coalesce(func.sum(j.c.input_tokens), 0))
                                  .where(j.c.assessed_at >= now - timedelta(days=30))).scalar() or 0
        labels = {}
        for f in conn.execute(select(feedback.c.notice_id, feedback.c.label, feedback.c.author)
                              .where(feedback.c.profile_id == profile_id, feedback.c.undone_at.is_(None))
                              .order_by(feedback.c.id)):
            if f.author == settings.dashboard_user:
                labels[f.notice_id] = f.label

    def item(r):
        return {"notice_id": r.notice_id, "title": r.title, "fit": r.fit, "line": r.line,
                "flooring_main": r.flooring_main, "it_remote": r.it_remote, "bucket": r.bucket,
                "score": r.score, "rejected_by": r.rejected_by, "set_aside_code": r.set_aside_code,
                "pop_state": r.pop_state, "response_deadline": r.response_deadline.isoformat()
                if r.response_deadline else None, **row_fields(r), "label": labels.get(r.notice_id),
                "lane": r.lane, "lane_confidence": r.lane_confidence, "lane_margin": r.lane_margin}

    ok = [r for r in rows if r.fit is not None]
    open_ = [r for r in ok if as_utc(r.response_deadline) is None or as_utc(r.response_deadline) >= now]
    rescues = sorted([r for r in open_ if r.bucket == "not_useful" and r.fit >= 60],
                     key=lambda r: -r.fit)
    doubts = sorted([r for r in open_ if r.bucket != "not_useful" and r.fit < 40], key=lambda r: r.fit)
    good = {"interested", "bid", "won"}
    bad = {"not_interested", "no_bid"}
    lab = [(labels[r.notice_id], r.fit) for r in ok if r.notice_id in labels]

    def avg(xs):
        return round(sum(xs) / len(xs), 1) if xs else None
    return {
        "assessed": len(ok), "errors": len(rows) - len(ok),
        "input_tokens_30d": int(tokens_30d),
        "est_cost_30d_usd": round(tokens_30d * PRICE_PER_M_INPUT / 1e6, 4),
        "rescues": [item(r) for r in rescues[:25]],
        "doubts": [item(r) for r in doubts[:25]],
        "labels": {"count": len(lab),
                   "avg_fit_when_interested": avg([f for l, f in lab if l in good]),
                   "avg_fit_when_not": avg([f for l, f in lab if l in bad])},
        "menu": _menu_report(profile_id, ok, open_, labels, item),
    }


def _bucket(v: Optional[float]) -> Optional[str]:
    if v is None:
        return None
    lo = min(int(v * 10), 9) / 10
    return f"{lo:.1f}-{lo + 0.1:.1f}"


def _menu_report(profile_id: str, ok, open_, labels: dict, item) -> dict:
    """Menu with abstain, shadow mode: Jev's lane picks next to today's score and
    Julio's labels, and how its confidence and top-two gap spread, to set the cutoffs."""
    from .config import load_profiles
    m = menu(load_profiles().get(profile_id) or {})
    picked = [r for r in ok if r.lane]
    lanes: dict[str, int] = {}
    vs_score: dict[str, dict[str, int]] = {}
    vs_labels: dict[str, dict[str, int]] = {}
    conf: dict[str, int] = {}
    margin: dict[str, int] = {}
    for r in picked:
        lanes[r.lane] = lanes.get(r.lane, 0) + 1
        b = vs_score.setdefault(r.lane, {})
        b[r.bucket] = b.get(r.bucket, 0) + 1
        if r.notice_id in labels:
            lb = vs_labels.setdefault(r.lane, {})
            lb[labels[r.notice_id]] = lb.get(labels[r.notice_id], 0) + 1
        for hist, v in ((conf, r.lane_confidence), (margin, r.lane_margin)):
            k = _bucket(v)
            if k:
                hist[k] = hist.get(k, 0) + 1
    needs = [r for r in open_ if r.lane and r.notice_id not in labels
             and abstains(r.lane_confidence, r.lane_margin, m)]
    return {"enabled": m is not None, "mode": m["mode"] if m else None,
            "cutoffs": {"abstain_below": m["abstain_below"], "abstain_margin": m["abstain_margin"]} if m else None,
            "picked": len(picked), "lanes": lanes, "lane_vs_score": vs_score, "lane_vs_labels": vs_labels,
            "confidence": dict(sorted(conf.items())), "margin": dict(sorted(margin.items())),
            "needs_you": [item(r) for r in sorted(needs, key=lambda r: r.lane_confidence or 0)[:50]]}
