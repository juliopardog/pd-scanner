"""Plain-English job summaries ("What this job is"), written by Claude.

SAM.gov notices are written in contracting language and the real scope is
usually buried in attachments. For each current match (and on demand for any
notice) Claude reads the notice plus its attachment text and answers, in plain
words: what they want done, where, when, how big, who can bid, what to send,
what to watch out for, and whether it fits Pardo Digital.

Needs ANTHROPIC_API_KEY in .env (set it with set-secret.sh). Without a key the
step is skipped. Model: SUMMARY_MODEL (default claude-haiku-5-5: ~40x cheaper than Opus, nearly as good here).

A summary is redone when the notice is amended or more attachment text is read.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Callable, Optional

from pydantic import BaseModel, Field
from sqlalchemy import delete, insert, or_, select

from .config import settings
from .db import (
    as_utc, document_checks, engine, notice_summaries, opportunities, scores, utcnow,
)
from .jev import _doc_excerpts, build_state

MAX_PER_CYCLE = 30
DOC_CHARS_TOTAL = 150_000        # ~40k tokens: the scope files first, then the rest
DOC_CHARS_PER_FILE = 60_000
DESCRIPTION_CHARS = 20_000
# $ per million tokens, for the cost estimate shown in the app
PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0), "claude-haiku-5-5": (0.10, 0.50)}

SYSTEM = """You explain U.S. federal contract notices to a small-business owner who is not a \
contracting expert. The business is Pardo Digital LLC, a service-disabled veteran-owned small \
business (SDVOSB) based in Georgia with two lines of work: (1) commercial flooring (carpet, \
carpet tile, LVT/LVP, VCT, resilient flooring, removal and install) in GA, AL, FL, SC, NC, TN \
and MS; (2) cloud and IT services done remotely (cloud migration, hosting, SaaS, help desk, \
data/database work, cybersecurity support).

Write like you are explaining it to a friend: short sentences, everyday words, no acronyms \
unless you explain them in the same sentence. Say what is actually being bought and what the \
winning company would physically or actually do day to day. Use concrete numbers (square feet, \
rooms, buildings, users, dollar values, dates) when the text gives them; when it doesn't, say \
"not stated" rather than guessing. Only use facts from the notice text and attachments. If the \
text is thin or unclear, say so plainly.

When the notice names key personnel or staffing requirements, state each one exactly as \
written: the role, the years and kind of experience, and any degree, license or certification \
(for example "Program manager: 15+ years of DoD cost analysis, PMP"). Never shorten these to \
"years of experience"; they decide whether the business can staff the job."""


class Term(BaseModel):
    term: str = Field(description="jargon or acronym that appears in the notice")
    meaning: str = Field(description="what it means, in one short plain sentence")


class Summary(BaseModel):
    one_sentence: str = Field(description="What they are buying, in one plain sentence (max ~30 words).")
    the_job: list[str] = Field(description="3-6 short bullets: what the winning company would actually do.")
    where: str = Field(description="Exact place(s) the work happens, or 'remote', or 'not stated'.")
    when: str = Field(description="Key dates in plain words: questions due, site visit, bid due, work start/finish or contract length.")
    how_big: str = Field(description="Size: quantities, square feet, number of sites/users, estimated dollar value, or 'not stated'.")
    who_can_bid: str = Field(description="Set-aside and any license, clearance, or experience requirements, in plain words. "
                                         "List every key personnel requirement exactly: role, years and kind of "
                                         "experience, degrees, licenses and certifications.")
    what_to_send: list[str] = Field(description="What goes in the bid package (price sheet, forms, past performance, etc.).")
    watch_out: list[str] = Field(description="Gotchas: bonding, insurance, security clearance, wage rates, tight timelines, site visit required, brand-name products, etc. Empty if none.")
    fit_for_pardo: str = Field(description="1-2 sentences: is this realistically Pardo Digital's kind of work, and why.")
    jargon: list[Term] = Field(description="Up to 6 terms from the notice the owner may not know, explained.")


def enabled() -> bool:
    return bool(settings.anthropic_api_key)


def _client():
    import anthropic  # imported lazily: the scanner runs without it when no key is set
    return anthropic.Anthropic(api_key=settings.anthropic_api_key, max_retries=3, timeout=180.0)


def state_for(conn, opp: dict) -> tuple[str, int]:
    docs = _doc_excerpts(conn, opp["notice_id"], total=DOC_CHARS_TOTAL, per_file=DOC_CHARS_PER_FILE)
    doc_chars = conn.execute(select(document_checks.c.chars)
                             .where(document_checks.c.notice_id == opp["notice_id"])).scalar() or 0
    return build_state(opp, docs, description_chars=DESCRIPTION_CHARS), doc_chars


def write(opp: dict, state: str, client=None) -> tuple[dict, dict]:
    """Ask Claude for the summary. Returns (summary dict, usage dict)."""
    client = client or _client()
    resp = client.messages.parse(
        model=settings.summary_model,
        max_tokens=8000,
        output_config={"effort": "low"},
        system=SYSTEM,
        messages=[{"role": "user", "content":
                   "Explain this federal notice in plain English.\n\n" + state}],
        output_format=Summary,
    )
    if resp.stop_reason == "refusal" or resp.parsed_output is None:
        raise RuntimeError(f"no summary (stop_reason={resp.stop_reason})")
    u = resp.usage
    return resp.parsed_output.model_dump(), {"input_tokens": u.input_tokens, "output_tokens": u.output_tokens,
                                             "model": resp.model}


def _cost(model: str, inp: int, out: int) -> float:
    pi, po = PRICES.get(model, PRICES["claude-opus-5-5"])
    return (inp * pi + out * po) / 1e6


def summarize(notice_id: str, client=None) -> dict:
    """Write (or rewrite) one notice's summary and store it. Returns the stored row."""
    with engine.connect() as conn:
        o = conn.execute(select(opportunities).where(opportunities.c.notice_id == notice_id)).first()
        if not o:
            raise KeyError(notice_id)
        opp = dict(o._mapping)
        state, doc_chars = state_for(conn, opp)
    row = {"notice_id": notice_id, "notice_version": opp["version"], "doc_chars": doc_chars,
           "model": settings.summary_model, "summary": None, "input_tokens": None,
           "output_tokens": None, "cost_usd": None, "error": None, "created_at": utcnow()}
    started = time.monotonic()
    try:
        summary, usage = write(opp, state, client)
        row.update(summary=summary, input_tokens=usage["input_tokens"], output_tokens=usage["output_tokens"],
                   model=str(usage["model"] or settings.summary_model)[:40],
                   cost_usd=round(_cost(settings.summary_model, usage["input_tokens"], usage["output_tokens"]), 5))
    except Exception as e:
        row["error"] = f"{type(e).__name__}: {e}"[:500]
    row["latency_ms"] = int(1000 * (time.monotonic() - started))
    with engine.begin() as conn:
        conn.execute(delete(notice_summaries).where(notice_summaries.c.notice_id == notice_id))
        conn.execute(insert(notice_summaries).values(**row))
    return row


def candidates(profiles: dict, now: Optional[datetime] = None) -> list[str]:
    """Open matches (interested/maybe) and anything Julio labeled, whose summary is
    missing, failed, or out of date (notice amended / more documents read)."""
    now = now or datetime.now(timezone.utc)
    with engine.connect() as conn:
        rows = conn.execute(
            select(scores.c.notice_id, scores.c.score, opportunities.c.version, opportunities.c.response_deadline)
            .join(opportunities, opportunities.c.notice_id == scores.c.notice_id)
            .where(scores.c.profile_id.in_(list(profiles)), scores.c.bucket.in_(["interested", "maybe"]),
                   or_(opportunities.c.response_deadline.is_(None), opportunities.c.response_deadline >= now))
            .order_by(scores.c.score.desc())).all()
        checks = {r.notice_id: (r.notice_version, r.chars or 0) for r in conn.execute(select(document_checks))}
        done = {r.notice_id: (r.notice_version, r.doc_chars or 0, r.error) for r in conn.execute(
            select(notice_summaries.c.notice_id, notice_summaries.c.notice_version,
                   notice_summaries.c.doc_chars, notice_summaries.c.error))}
    out = []
    for r in rows:
        if r.notice_id in out:
            continue
        chk = checks.get(r.notice_id)
        if not chk or chk[0] != r.version:
            continue                  # wait for this version's attachments to be read
        prev = done.get(r.notice_id)
        if prev and prev[0] == r.version and prev[1] == chk[1] and not prev[2]:
            continue
        out.append(r.notice_id)
    return out


def run(profiles: dict, client=None, echo: Optional[Callable[[str], None]] = None) -> dict:
    if not enabled():
        return {"skipped": "no ANTHROPIC_API_KEY"}
    todo = candidates(profiles)
    stats = {"candidates": len(todo), "written": 0, "errors": 0, "cost_usd": 0.0}
    client = client or (_client() if todo else None)
    for nid in todo[:MAX_PER_CYCLE]:
        row = summarize(nid, client)
        if row["error"]:
            stats["errors"] += 1
            if echo:
                echo(f"  summary {nid}: {row['error']}")
            if stats["errors"] >= 3 and not stats["written"]:
                stats["stopped"] = "3 errors in a row"
                break
        else:
            stats["written"] += 1
            stats["cost_usd"] += row["cost_usd"] or 0
    stats["cost_usd"] = round(stats["cost_usd"], 4)
    return stats


def get(notice_id: str) -> Optional[dict]:
    with engine.connect() as conn:
        r = conn.execute(select(notice_summaries).where(notice_summaries.c.notice_id == notice_id)).first()
    if not r:
        return None
    d = dict(r._mapping)
    d["created_at"] = as_utc(d["created_at"]).isoformat() if d.get("created_at") else None
    return d
