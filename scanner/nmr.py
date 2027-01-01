"""SBA Nonmanufacturer Rule sweet spot (13 CFR 121.406(d)).

Dec 22 tightening: a notice counts as IT hardware only when it names an IT
product AND carries an IT product code (PSC 70xx / 7A-7K, or an IT hardware
NAICS). DLA spare-part titles coded by FSC ("59--SWITCH,PRESSURE") never count,
because their nouns ("switch", "monitor", "firewall") collide with IT words.

An open-market Total Small Business set-aside under the $350,000 Simplified
Acquisition Threshold is automatically exempt from the Nonmanufacturer Rule, so
a small reseller may supply a large OEM's hardware without an SBA waiver.
SDVOSB and VOSB set-asides are not automatically exempt.

This is computed from the notice and the value ladder. It never rewrites a lead.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Optional

from sqlalchemy import select

from .db import engine, opportunities, scores, value_estimates
from .erate.backfill import visible_clause
from .linecard import parse_amount

SAT = 350_000.0

# SAM's code for a total small-business set-aside, plus the same thing written
# out when a portal did not send the code. Partial (SBP) and socioeconomic
# programs are not this exemption.
SBA_CODES = frozenset({"SBA"})
SBA_TEXT = (
    "total small business",
    "small business set-aside",
    "small business set aside",
)

# Hardware, product, IT and AV NAICS called out for the sweet spot. 334220
# (radio and antenna parts), 335311 (transformers) and 339940 (office supplies)
# were dropped Dec 22: in real digests they lifted DLA parts, not IT buys.
HARDWARE_NAICS = frozenset({
    "334111", "334112", "334118", "334210", "334310", "423430",
})

# IT product codes: legacy FSC 70 and the 2020 IT product PSCs 7A..7K.
_IT_PSC = re.compile(r"^(70|7[A-K])", re.I)
# A DLA-style title that starts with its FSC: "59--SWITCH,PRESSURE", "25 -- PLATE,FIREWALL".
_FSC_TITLE = re.compile(r"^\s*(\d{2})\s*-{2}")

# A product buy filed under some other NAICS. Ordinary words like "equipment"
# are left out so a flooring job is not pulled in.
_HARDWARE = re.compile(
    r"\b(?:hardware|laptops?|notebooks?|desktops?|workstations?|servers?|printers?|"
    r"chromebooks?|monitors?|firewalls?|switches|routers?|"
    r"ups|pdu|pdus|nas|"
    r"audio[- ]visual|audiovisual|av equipment|"
    r"it equipment|computer equipment|network equipment|"
    r"computers?|tablets?|ipads?|access points?|wireless|storage|peripherals?|"
    r"docking stations?|barcode|scanners?|projectors?|software licen[cs]es?)\b",
    re.I,
)

_REASON_KNOWN = (
    "Total Small Business set-aside under the $350,000 SAT. "
    "Under 13 CFR 121.406(d) it is exempt from the Nonmanufacturer Rule."
)
_REASON_UNKNOWN = (
    "Total Small Business set-aside for hardware or IT, and no amount is posted. "
    "Under 13 CFR 121.406(d), an open-market SBA set-aside below the $350,000 SAT "
    "is exempt from the Nonmanufacturer Rule."
)


def is_total_small_business(code: Optional[str], text: Optional[str] = None) -> bool:
    """True only for Total Small Business (SBA), not SDVOSB, VOSB, partial, or open."""
    c = (code or "").strip().upper()
    if c in SBA_CODES:
        return True
    if c:
        return False
    blob = (text or "").strip().lower()
    if not blob or "partial" in blob:
        return False
    if any(x in blob for x in ("sdvosb", "vosb", "veteran", "8(a)", "hubzone", "wosb")):
        return False
    return any(p in blob for p in SBA_TEXT)


# 541519 covers both reseller purchases and services. A product mentioned
# in a labor scope needs evidence that the buyer is acquiring it.
_PRODUCT = re.compile(
    r"\b(?:printers?|ups|kvms?|monitors?|workstations?|laptops?|servers?|switch(?:es)?|"
    r"scanners?|barcodes?|projectors?|displays?|docking|toners?)\b", re.I)
_SERVICE = re.compile(
    r"\b(?:staff(?:ing)?|augmentation|help[- ]?desk|labor|ftes?|consult(?:ing|ants?)|"
    r"development|services?|support|administration|maintenance|repair|monitoring|"
    r"manage(?:d|ment)?|troubleshooting|migration|training|monitor (?:network|system|server)|"
    r"technicians?|administrators?|existing|software|licenses?)\b", re.I)
_DELIVERY = re.compile(
    r"\b(?:deliver(?:y|ing)?|supply|furnish|purchase|procure(?:ment)?|acquire|"
    r"provide|new|replacement|buy)\b(?:[ -]+[\w-]+){0,5}[ -]+$", re.I)
_SERVICE_SUFFIX = re.compile(
    r"[ -]+(?:support|maintenance|administration|services?|repair|monitoring|management|labor|staff)\b", re.I)


def reseller_product(title: Optional[str], description: Optional[str]) -> bool:
    text = f"{title or ''} {description or ''}"
    service = _SERVICE.search(text)
    for product in _PRODUCT.finditer(text):
        if not service:
            return True
        # Bound the context so repeated product mentions stay cheap on long notices.
        prefix = text[max(0, product.start() - 100):product.start()]
        delivery = _DELIVERY.search(prefix)
        if not delivery or _SERVICE.search(delivery.group()):
            continue
        if not _SERVICE_SUFFIX.match(text, product.end()):
            return True
    return False


def it_code(naics: Optional[str], psc: Optional[str]) -> bool:
    """IT product PSC (70xx, 7A-7K) or an IT hardware / reseller NAICS."""
    code = (naics or "").strip()
    return bool(_IT_PSC.match((psc or "").strip())) or code in HARDWARE_NAICS or code == "541519"


def fsc_part_title(title: Optional[str]) -> Optional[str]:
    """The FSC group of a DLA-style part title ("59" for "59--SWITCH,PRESSURE"),
    or None. FSC 70 (IT equipment) is not a part title."""
    m = _FSC_TITLE.match(title or "")
    return m.group(1) if m and m.group(1) != "70" else None


def is_hardware(naics: Optional[str], title: Optional[str] = None,
                description: Optional[str] = None, notice_type: Optional[str] = None,
                psc: Optional[str] = None) -> bool:
    """An IT product purchase: an IT product word in the title or description AND
    an IT product code (PSC or NAICS). FSC-coded part titles never count."""
    if fsc_part_title(title):
        return False
    code = (naics or "").strip()
    if code == "541519":
        return reseller_product(title, description)
    if not it_code(code, psc):
        return False
    blob = " ".join(x or "" for x in (title, description, notice_type))
    # Outside product NAICS, "desktop support" alone is not a delivery.
    if _HARDWARE.search(blob) and (code in HARDWARE_NAICS or not _SERVICE.search(blob)):
        return True
    return reseller_product(title, description)


def _known_amount(est: Optional[dict], award_amount: Any) -> Optional[float]:
    """The high end we should compare to the SAT, or None when nothing is posted.

    A value-ladder estimate wins over SAM's award amount. A range counts as the
    high end, so a job that might reach the SAT is not called exempt.
    """
    if est and est.get("rung") not in (None, "unknown") and est.get("est_value_low") is not None:
        high = est.get("est_value_high")
        return float(high if high is not None else est["est_value_low"])
    amt = parse_amount(award_amount)
    if amt is not None and amt > 0:
        return amt
    return None


def assess(set_aside_code: Optional[str], naics: Optional[str], *,
           set_aside: Optional[str] = None, title: Optional[str] = None,
           description: Optional[str] = None, notice_type: Optional[str] = None,
           est: Optional[dict] = None, award_amount: Any = None, psc: Optional[str] = None) -> dict:
    """`nmr_exempt_sweet_spot` and a short `nmr_exempt_reason` (or null)."""
    no = {"nmr_exempt_sweet_spot": False, "nmr_exempt_reason": None}
    if not is_total_small_business(set_aside_code, set_aside):
        return no
    if not is_hardware(naics, title, description, notice_type, psc=psc):
        return no
    amount = _known_amount(est, award_amount)
    if amount is not None and amount >= SAT:
        return no
    reason = _REASON_UNKNOWN if amount is None else _REASON_KNOWN
    return {"nmr_exempt_sweet_spot": True, "nmr_exempt_reason": reason}


def _est(row) -> Optional[dict]:
    if row.rung is None and row.est_value_low is None:
        return None
    return {"rung": row.rung, "est_value_low": row.est_value_low, "est_value_high": row.est_value_high}


def _from_row(row) -> dict:
    return assess(
        row.set_aside_code, row.naics, set_aside=row.set_aside, title=row.title,
        description=row.description, notice_type=row.type, est=_est(row),
        award_amount=row.award_amount, psc=row.psc,
    )


_COLS = (
    opportunities.c.notice_id, opportunities.c.set_aside_code, opportunities.c.set_aside,
    opportunities.c.naics, opportunities.c.psc, opportunities.c.title, opportunities.c.description,
    opportunities.c.type, opportunities.c.award_amount,
    value_estimates.c.rung, value_estimates.c.est_value_low, value_estimates.c.est_value_high,
)


def _query(ids: Optional[Iterable[str]] = None, profile_id: Optional[str] = None):
    q = select(*_COLS).select_from(
        opportunities.outerjoin(value_estimates, value_estimates.c.notice_id == opportunities.c.notice_id))
    if profile_id is not None:
        q = q.join(scores, scores.c.notice_id == opportunities.c.notice_id).where(scores.c.profile_id == profile_id)
    if ids is not None:
        q = q.where(opportunities.c.notice_id.in_(list(ids)))
    return q


def for_ids(ids: list[str]) -> dict[str, dict]:
    if not ids:
        return {}
    with engine.connect() as conn:
        rows = conn.execute(_query(ids)).all()
    return {r.notice_id: _from_row(r) for r in rows}


def sweet_spot_ids(ids: list[str]) -> list[str]:
    return [nid for nid, row in for_ids(ids).items() if row["nmr_exempt_sweet_spot"]]


def attach(items: list[dict]) -> None:
    """Add the two NMR fields onto opportunity list items. Missing ids stay false."""
    found = for_ids([it["notice_id"] for it in items if it.get("notice_id")])
    blank = {"nmr_exempt_sweet_spot": False, "nmr_exempt_reason": None}
    for it in items:
        row = found.get(it.get("notice_id"), blank)
        it["nmr_exempt_sweet_spot"] = row["nmr_exempt_sweet_spot"]
        it["nmr_exempt_reason"] = row["nmr_exempt_reason"]


def for_notice(notice_id: str) -> dict:
    return for_ids([notice_id]).get(notice_id, {"nmr_exempt_sweet_spot": False, "nmr_exempt_reason": None})


def count_for_profile(profile_id: str) -> int:
    with engine.connect() as conn:
        rows = conn.execute(_query(profile_id=profile_id).where(visible_clause())).all()
    return sum(1 for r in rows if _from_row(r)["nmr_exempt_sweet_spot"])
