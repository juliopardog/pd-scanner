"""Two-step review (Dec 22): what the brief tells BidSculper before it opens files.

Step 1 is the brief: the scanner's own job summary (scanner.summaries, Claude
Haiku, written from the notice and the attachment text the scanner read) plus
how much of the attachments were read. Step 2, reading `/documents`, costs a bot
run most of its tokens, so the brief says when it is worth it:

- the lead is a likely bid (marked bid or research, or scoring 65 or more);
- there is no summary yet, or it is older than the notice or its files;
- the scanner did not read every attachment;
- the summary leaves a requirement unknown ("not stated").

Otherwise the summary covers the files, and the bot opens them only if it leans
bid. Read-only: nothing here writes the database.
"""
from __future__ import annotations

from typing import Optional

from sqlalchemy import func, or_, select

from .db import document_checks, notice_documents, notice_summaries

LIKELY_BID_SCORE = 65
LIKELY_BID_LABELS = ("bid", "research")
# Summary fields that are requirements (who can bid, what to send, where, when);
# a "not stated" in one of them is a reason to read the files.
REQUIREMENT_FIELDS = ("where", "when", "who_can_bid")
PRODUCT_FIELDS = ("brand_or_equal", "delivery")      # only when the notice lists line items
BLOCKER_NAMES = {"clearance_required": "security clearance", "locked_channel": "authorized-reseller only",
                 "bonding_required": "bonding", "taa_required": "Trade Agreements Act",
                 "section_889": "Section 889"}
LIST_MAX = 6


def _unknown(value) -> bool:
    """True when the whole field is missing or says "not stated" (a field that
    states its main fact and misses a side detail is not unknown)."""
    if value is None:
        return True
    text = (" ".join(value) if isinstance(value, list) else str(value)).strip().lower().rstrip(".")
    return not text or text.startswith("not stated")


def documents_state(conn, notice_id: str, version: Optional[int]) -> dict:
    """How much of the attachments the scanner read: state is read, partly read,
    out of date (read on an older version), not read, or none (no files)."""
    chk = conn.execute(select(document_checks).where(document_checks.c.notice_id == notice_id)).first()
    if chk is not None:
        rows = conn.execute(select(notice_documents.c.status, func.count())
                            .where(notice_documents.c.notice_id == notice_id,
                                   or_(notice_documents.c.kind.is_(None), notice_documents.c.kind != "link"))
                            .group_by(notice_documents.c.status)).all()
        by = {s: int(n) for s, n in rows}
        read = by.get("ok", 0)
        not_read = by.get("no_text", 0) + by.get("error", 0)
        files = read + not_read + by.get("skipped", 0)
        if files == 0 and chk.status == "none":
            state = "none"
        elif version is not None and chk.notice_version is not None and int(chk.notice_version) < int(version):
            state = "out of date"
        elif read == 0:
            state = "not read"
        elif not_read:
            state = "partly read"
        else:
            state = "read"
        return {"state": state, "files": files, "read": read, "not_read": not_read,
                "skipped_boilerplate": by.get("skipped", 0), "chars": int(chk.chars or 0),
                "checked_at": chk.checked_at.isoformat() if chk.checked_at else None}
    from .jev import lead_doc_chars      # GPR / hand-added leads keep their files elsewhere
    chars = lead_doc_chars(conn, [notice_id]).get(notice_id, 0)
    return {"state": "read" if chars else "not read", "files": None, "read": None, "not_read": None,
            "skipped_boilerplate": None, "chars": chars, "checked_at": None}


def summary_block(conn, notice_id: str, version: Optional[int], doc_chars: int) -> Optional[dict]:
    """The scanner's job summary, trimmed for the brief, or None when none was written."""
    from .summaries import prompt_hash
    r = conn.execute(select(notice_summaries).where(notice_summaries.c.notice_id == notice_id)).first()
    if r is None or not r.summary:
        return None
    s = dict(r.summary)
    outdated = []
    if version is not None and r.notice_version is not None and int(r.notice_version) < int(version):
        outdated.append("the notice was amended after it")
    if doc_chars > int(r.doc_chars or 0):
        outdated.append("more attachment text was read after it")
    if r.prompt_hash and r.prompt_hash != prompt_hash():
        outdated.append("written with older instructions")
    items = s.get("line_items") or []
    unknown = [f for f in REQUIREMENT_FIELDS if _unknown(s.get(f))]
    if items:
        unknown += [f for f in PRODUCT_FIELDS if _unknown(s.get(f))]
    b = s.get("blockers") or {}
    blockers = [label for key, label in BLOCKER_NAMES.items() if b.get(key)]
    if b.get("restricted_vehicle"):
        blockers.append(f"only {b['restricted_vehicle']} holders")
    return {
        "current": not outdated, "outdated_why": outdated,
        "written_at": r.created_at.isoformat() if r.created_at else None, "model": r.model,
        "one_sentence": s.get("one_sentence"), "the_job": (s.get("the_job") or [])[:LIST_MAX],
        "where": s.get("where"), "when": s.get("when"), "how_big": s.get("how_big"),
        "who_can_bid": s.get("who_can_bid"), "what_to_send": (s.get("what_to_send") or [])[:LIST_MAX],
        "watch_out": (s.get("watch_out") or [])[:LIST_MAX], "fit_for_pardo": s.get("fit_for_pardo"),
        "line_items": items[:10], "line_items_more": max(len(items) - 10, 0),
        "brand_or_equal": s.get("brand_or_equal"), "sourcing_clauses": (s.get("sourcing_clauses") or [])[:LIST_MAX],
        "delivery": s.get("delivery"), "warranty": s.get("warranty"),
        "blockers": blockers, "unknown": unknown,
    }


def plan(score: Optional[float], label: Optional[str], docs: dict, summary: Optional[dict]) -> dict:
    """{"open_attachments": bool, "why": [...]}: whether step 2 (GET /documents) is needed."""
    why = []
    if label in LIKELY_BID_LABELS:
        why.append(f"likely bid: marked {label}")
    elif score is not None and score >= LIKELY_BID_SCORE:
        why.append(f"likely bid: scores {round(score)}")
    if summary is None:
        why.append("no job summary yet")
    elif not summary["current"]:
        why.append("job summary is out of date (" + "; ".join(summary["outdated_why"]) + ")")
    if docs["state"] in ("not read", "partly read", "out of date"):
        why.append(f"attachments {docs['state']} by the scanner")
    if summary and summary["unknown"]:
        why.append("summary leaves unknown: " + ", ".join(f.replace("_", " ") for f in summary["unknown"]))
    return {"open_attachments": bool(why),
            "why": why or ["the job summary covers the attachments; open them only if you lean bid"]}


def brief_lines(b: dict) -> tuple[list[str], list[str]]:
    """(lines inside the agency-text fence, lines outside it) for the text brief."""
    inside: list[str] = []
    s = b.get("job_summary")
    if s:
        inside.append(f"JOB SUMMARY (scanner, {s.get('model') or 'Claude'}"
                      + ("" if s["current"] else ", OUT OF DATE") + f"): {s.get('one_sentence') or ''}")
        for label, key in (("job", "the_job"), ("where", "where"), ("when", "when"), ("size", "how_big"),
                           ("who can bid", "who_can_bid"), ("send", "what_to_send"), ("watch out", "watch_out"),
                           ("fit", "fit_for_pardo"), ("brand", "brand_or_equal"), ("sourcing", "sourcing_clauses"),
                           ("delivery", "delivery"), ("warranty", "warranty")):
            v = s.get(key)
            if v:
                inside.append(f"  {label}: " + ("; ".join(v) if isinstance(v, list) else str(v)))
        for it in s.get("line_items") or []:
            inside.append(f"  item: {it.get('item')} x {it.get('quantity')}")
        if s.get("line_items_more"):
            inside.append(f"  (+{s['line_items_more']} more line items)")
        inside.append("  blockers stated: " + (", ".join(s["blockers"]) if s["blockers"] else "none"))
    outside: list[str] = []
    d = b.get("documents")
    if d:
        if d.get("files") is not None:
            outside.append(f"DOCUMENTS: {d['state']} ({d['read']} of {d['files']} files read, {d['chars']:,} chars)")
        else:
            outside.append(f"DOCUMENTS: {d['state']} ({d['chars']:,} chars)")
    p = b.get("review_plan")
    if p:
        outside.append(("OPEN ATTACHMENTS: yes, " if p["open_attachments"] else "OPEN ATTACHMENTS: no, ")
                       + "; ".join(p["why"]))
    return inside, outside
