"""POST /opportunities/manual: pin a lead a person or bot is tracking by hand.

Sources Sought / RFIs, email-sourced SLED bids and vendor-portal postings can be
missing from the scanner, or stored under an id the bots don't expect. This
call stores the lead if it is new (through the same intake as
POST /opportunities/ingest, so it is scored and recognized by notice id or
solicitation number next time), then pins it:

- `label` becomes the lead's status (bid, research; market_research and
  tracking are accepted as research and interested). A bot needs the same lane
  as for POST /opportunities/{id}/feedback; a bot outside it gets the lead
  stored and `label_result` says why the label was not set.
- `bot_note` becomes a note on the lead under the caller's name.

Pins live in feedback and annotations, which scans never write, so the daily
SAM file, a rescore or an amendment cannot clear them. A lead labelled bid or
research is never rejected on judgement by the scorer (scoring.KEEP_LABELS) and
stays in the default lists when SAM's date has passed (list_opportunities, PINNED_LABELS).

Safe to repeat: an existing lead is matched by notice id or solicitation number
and never rewritten; the same label or the same note twice is stored once.
"""
from __future__ import annotations

from typing import Any, Optional

from sqlalchemy import insert, select

from .db import annotations, engine

SOURCES = {
    "sam": ("sam", "SAM.gov"), "sam_rfi": ("sam", "SAM.gov"),
    "fedconnect": ("fedconnect", "FedConnect"), "gpr": ("gpr", "Georgia Procurement Registry"),
    "dibbs": ("dibbs", "DIBBS"),
    "email": ("other", "Email"), "sled_manual": ("other", "SLED (by hand)"),
    "vendor_portal": ("other", "Vendor portal"), "other": ("other", "Other"),
}
NOTICE_TYPES = {
    "rfi": "Sources Sought", "sources_sought": "Sources Sought",
    "rfq": "Combined Synopsis/Solicitation", "rfb": "Solicitation", "rfp": "Solicitation",
    "other": None,
}
LABELS = {"bid": "bid", "research": "research", "market_research": "research", "tracking": "interested"}


class PinError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _ingest_payload(body: dict) -> dict:
    src = (body.get("source") or "").strip().lower()
    if src not in SOURCES:
        raise PinError(422, f"source: one of {', '.join(SOURCES)}")
    origin, portal = SOURCES[src]
    ntype = (body.get("notice_type") or "").strip().lower() or None
    if ntype is not None and ntype not in NOTICE_TYPES:
        raise PinError(422, f"notice_type: one of {', '.join(NOTICE_TYPES)}")
    out: dict[str, Any] = {
        "source": origin, "portal": portal,
        "notice_id": body.get("notice_id"), "solicitation_number": body.get("solicitation_number"),
        "title": body.get("title"), "agency": body.get("agency"), "deadline": body.get("due_date"),
        "url": body.get("url"), "naics": body.get("naics"), "set_aside_code": body.get("set_aside"),
        # Bots send what they know; a SAM.gov search only when asked (it has a small daily allowance).
        "lookup": bool(body.get("lookup")),
    }
    if ntype and NOTICE_TYPES[ntype]:
        out["notice_type"] = NOTICE_TYPES[ntype]
    return {k: v for k, v in out.items() if v is not None}


def _label(notice_id: str, label: Optional[str], who, note: Optional[str]) -> dict:
    if not label:
        return {"set": False, "reason": "no label sent"}
    status = LABELS[label]
    from . import bidrecord
    with engine.connect() as conn:
        now = bidrecord.julio_status(conn, notice_id)
    if now and now["status"] == status:
        return {"set": False, "status": status, "reason": "already the lead's status"}
    why = note or f"Pinned by hand ({label})."
    if who.is_owner:
        bidrecord.set_status(notice_id, status, who.name, why)
    else:
        try:
            bidrecord.set_status_by_bot(notice_id, status, who.name, why)
        except bidrecord.RecordError as e:
            return {"set": False, "status": status, "reason": e.message, "http_status": e.status}
    return {"set": True, "status": status}


def _note(notice_id: str, body: Optional[str], author: str) -> dict:
    if not body:
        return {"added": False}
    from .recheck import current_version
    from .bidrecord import _profile_id
    with engine.begin() as conn:
        last = conn.execute(select(annotations.c.body).where(annotations.c.notice_id == notice_id,
                                                             annotations.c.author == author)
                            .order_by(annotations.c.id.desc()).limit(1)).scalar()
        if last == body:
            return {"added": False, "reason": "same as your latest note"}
        aid = conn.execute(insert(annotations).values(
            notice_id=notice_id, profile_id=_profile_id(), author=author, kind="other", body=body,
            notice_version=current_version(conn, notice_id))).inserted_primary_key[0]
    return {"added": True, "id": aid}


def pin(body: dict, who) -> tuple[int, dict]:
    """Store (if new) and pin one lead. Returns (201 new | 200 existing, payload)."""
    label = (body.get("label") or "").strip().lower() or None
    if label is not None and label not in LABELS:
        raise PinError(422, f"label: one of {', '.join(LABELS)}")
    from .manual_ingest import IngestError, ingest_lead
    try:
        code, out = ingest_lead(_ingest_payload(body), who.name)
    except IngestError as e:
        raise PinError(e.status, e.message) from None
    notice_id = out["notice_id"]
    note = (body.get("bot_note") or "").strip() or None
    out["label_result"] = _label(notice_id, label, who, note)
    out["note_result"] = _note(notice_id, note, who.name)
    out["pinned"] = bool(out["label_result"].get("set") or out["label_result"].get("reason") == "already the lead's status")
    return code, out
