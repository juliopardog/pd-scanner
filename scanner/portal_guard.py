"""Portal-login deadline guard.

On Dec 31, 2026 a bid upload was missed because the portal login was signed out. So
every bid being pursued that needs a portal upload must have its saved login confirmed
before it's due, or Geoffrey and Partner Finder hear about it.

* needs_portal_upload(): does this bid go in through a portal, and which one? What the
  work record says wins; otherwise the notice and its attachments are matched against
  the patterns below. That text is the agency's (untrusted): it is only ever matched,
  and none of it is copied into a reason or a portal name.
* block(): the `portal_guard` block on the work record and the Readiness board.
* run(): each worker cycle and every 15 minutes between cycles. For a bid due within
  SCANNER_PORTAL_GUARD_EARLY_HOURS (72) and again within SCANNER_PORTAL_GUARD_HOURS (24)
  with no valid confirmation, it puts one question on Needs the team. That is an ordinary
  question_for_julio fact, so subscribed bots get the usual fact.added webhook. No email
  is sent. One alert per notice and threshold (portal_login_alerts): a repeat reopens the
  same row, and it closes itself once it no longer applies.
* preview(): GET /api/portal-guard. Writes nothing.

A confirmation counts for SCANNER_PORTAL_LOGIN_VALID_HOURS (48) after it was made.
Nothing here changes a lead, a status, a proposal or anyone else's fact.
"""
from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Iterable, Optional

from fastapi import APIRouter, Depends
from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError

from .config import load_profiles, settings
from .db import (
    as_utc, bid_facts, contract_work_records, engine, opportunities, opportunity_readiness, portal_login_alerts,
    portals, sam_cancelled_ids, submitted_bids, utcnow,
)
from .erate import backfill

log = logging.getLogger(__name__)

AUTHOR = "scanner:portal-guard"
ADDRESSED_TO = ("geoffrey", "partner-finder")
PURSUED = ("bid",)                      # the same label the deadline alerts use
UNNAMED = "Portal not identified (check the solicitation)"


# ------------------------------------------------------------- detection ---

@dataclass(frozen=True)
class Portal:
    name: str
    url: str
    rx: re.Pattern
    # True: the name alone proves nothing (SAM.gov and WAWF are in nearly every notice),
    # so the text must say the offer is submitted there.
    strict: bool = True


def _p(name: str, url: str, rx: str, strict: bool = True) -> Portal:
    return Portal(name, url, re.compile(rx), strict)


# Most specific first. Case-sensitive where the name is also a word or an acronym.
PORTALS = (
    _p("PIEE", "https://piee.eb.mil",
       r"(?i:\bPIEE\b|Procurement Integrated Enterprise Environment|\bsolicitation module\b)", False),
    _p("GSA eBuy", "https://www.ebuy.gsa.gov", r"(?i:\bGSA e-?Buy\b|ebuy\.gsa\.gov)|\be-?Buy\b", False),
    _p("eMaryland Marketplace Advantage (eMMA)", "https://emma.maryland.gov",
       r"\beMMA\b|(?i:\beMaryland Marketplace\b|emma\.maryland\.gov)", False),
    _p("Team Georgia Marketplace", "https://ssl.doas.state.ga.us/gpr/",
       r"(?i:\bTeam Georgia Marketplace\b|\bTeam\s?Works\b|\bGeorgia Procurement Registry\b|doas\.state\.ga\.us)",
       False),
    _p("Bonfire", "https://gobonfire.com", r"\bBonfire\b|(?i:gobonfire\.com|bonfirehub\.com)"),
    _p("NYS Contract Reporter", "https://www.nyscr.ny.gov",
       r"(?i:\b(?:NYS|New York State) Contract Reporter\b|nyscr\.ny\.gov)|\bNYSCR\b"),
    _p("eVA (Virginia)", "https://eva.virginia.gov", r"\beVA\b|(?i:eva\.virginia\.gov)"),
    _p("NC eVP", "https://evp.nc.gov", r"\beVP\b|(?i:evp\.nc\.gov|electronic vendor portal)"),
    _p("MyFloridaMarketPlace", "https://vendor.myfloridamarketplace.com", r"(?i:my\s?florida\s?market\s?place)"),
    _p("PA eMarketplace", "https://www.emarketplace.state.pa.us",
       r"(?i:\bPA e-?Marketplace\b|emarketplace\.state\.pa\.us)"),
    _p("FedConnect", "https://www.fedconnect.net", r"(?i:\bFedConnect\b)"),
    _p("Unison Marketplace", "https://marketplace.unisonglobal.com", r"(?i:\bUnison Marketplace\b|unisonglobal\.com)"),
    _p("DLA DIBBS", "https://www.dibbs.bsm.dla.mil", r"\bDIBBS\b|(?i:dibbs\.bsm\.dla\.mil)"),
    _p("DoD SAFE", "https://safe.apps.mil", r"(?i:\bDoD SAFE\b|safe\.apps\.mil)"),
    _p("PIEE (WAWF)", "https://piee.eb.mil", r"(?i:\bWAWF\b|\bwide area work\s?flow\b)"),
    _p("SAM.gov", "https://sam.gov", r"(?i:\bSAM\.gov\b|\bSystem for Award Management\b)"),
)
_GENERIC = re.compile(r"\b(?:portal|e-?procurement|(?:e-?|electronic )?bidding (?:system|platform|site))\b", re.I)
_ELECTRONIC = re.compile(r"\b(?:electronically submitted|submitted electronically|electronic submission)"
                         r"(?: only)? (?:through|via|using)\b", re.I)

_VERB = re.compile(r"\b(?:submit\w*|submission\w*|upload\w*|respond\w*|receiv\w*|accept\w*)", re.I)
_PREP = re.compile(r"\b(?:via|through|thru|using|to|on|in|into|at|within|by)\b", re.I)
_OFFER_WORDS = r"(?:quot(?:es?|ations?)|offers?|proposals?|bids?|responses?|packages?|submittals?)"
_OFFER = re.compile(rf"\b{_OFFER_WORDS}\b", re.I)
# Things people also send through portals that aren't the bid.
_OTHER = re.compile(r"\b(?:invoic\w*|payments?|receiving reports?|WAWF|wide area work\s?flow|questions?|inquir\w*|"
                    r"RFIs?|SPRS|800-171|CMMC|assessments?|protests?)\b", re.I)
_AND_OFFER = re.compile(rf"\b(?:and|or)\s+(?:\w+\s+)?{_OFFER_WORDS}\b", re.I)
# Between the verb and the portal name: registering or reading there, not submitting.
_LOOKUP = re.compile(r"\b(?:regist\w*|active|account|available|posted|download\w*|obtain\w*|found|view\w*|access\w*)\b",
                     re.I)
_AFTER_LOOKUP = re.compile(r"^\W{0,3}(?:registration|registered|account|record|profile|entity|website for)\b", re.I)
_TO_SUBMIT = re.compile(r"(?<!prior )(?<!before )\b(?:to|for)\s+(?:the\s+)?(?:electronic(?:ally)?\s+)?"
                        r"(?:submit|upload|submission|submitting|uploading)\b", re.I)
_NEGATED = re.compile(r"\b(?:not|never)\s+(?:be\s+)?$", re.I)
_TURNS = re.compile(r"\b(?:must|shall|only|instead|rather)\b", re.I)
_EMAIL = re.compile(r"\be-?mail\w*\b|\belectronic mail\b|[\w.+-]+@[\w-]+\.\w+", re.I)
_ALSO = re.compile(r"\b(?:and|or|also|plus)\b\s+(?:also\s+)?(?:via|through|to|by|in|on|using)\b", re.I)
_SEND = re.compile(r"\b(?:submit\w*|submission\w*|sen[dt]|e-?mail(?:ed)?|accept\w*|receiv\w*)\b", re.I)
_BREAK = re.compile(r";\s|(?<!\bNo)(?<!\bU\.S)[.!?]\s+(?=[A-Z0-9(\"])")
_BEFORE, _AFTER = 240, 160


def _clean(text: Optional[str]) -> str:
    return " ".join(re.sub(r"<[^<>]{1,200}>", " ", text or "").split())


def _around(text: str, start: int, end: int) -> tuple[str, str]:
    """The rest of the sentence before and after a match, bounded."""
    left = text[max(0, start - _BEFORE):start]
    left = left[max((m.end() for m in _BREAK.finditer(left)), default=0):]
    right = text[end:end + _AFTER]
    stop = _BREAK.search(right)
    return left, right[:stop.start()] if stop else right


def _submits_here(left: str, right: str, strict: bool) -> bool:
    """Does this sentence say the offer goes in through the portal between left and right?"""
    offer = bool(_OFFER.search(left) or _OFFER.search(right))
    if _AFTER_LOOKUP.search(right) or (not offer and (strict or _OTHER.search(left + " " + right))):
        return False
    for verb in reversed(list(_VERB.finditer(left))):
        subject, rest = left[:verb.start()], left[verb.end():]
        if not _PREP.search(rest) or _LOOKUP.search(rest) or _OTHER.search(rest):
            continue
        if _NEGATED.search(subject) and not _TURNS.search(rest):
            continue                            # "will not be accepted through ..."
        if _EMAIL.search(rest) and not _ALSO.search(rest):
            continue                            # "submit by email to ..., <portal> ..."
        other = _OTHER.search(subject)
        if other and not _OFFER.search(subject[:other.start()]) and not _AND_OFFER.search(subject[other.end():]):
            continue                            # "Questions about this bid must be submitted through ..."
        return True
    m = _TO_SUBMIT.search(right)                # "Use <portal> to submit quotes"
    return bool(m and not _OTHER.search(right) and not _LOOKUP.search(left[-60:] + right[:m.start()])
                and _OFFER.search(right[m.end():]))


def _strong(text: str) -> tuple[bool, Optional[Portal]]:
    """(the text says to submit through a portal, which one if it's known)."""
    for p in PORTALS:
        if any(_submits_here(*_around(text, *m.span()), p.strict) for m in p.rx.finditer(text)):
            return True, p
    if any(_submits_here(*_around(text, *m.span()), True) for m in _GENERIC.finditer(text)):
        return True, None
    for m in _ELECTRONIC.finditer(text):
        left, right = _around(text, *m.span())
        if not _EMAIL.search(right) and not _OTHER.search(left + right) and _OFFER.search(left + " " + right):
            return True, None
    return False, None


def _mentioned(text: str) -> Optional[Portal]:
    """A bid portal named without saying why, unless it's about invoices and the like."""
    for p in PORTALS:
        for m in () if p.strict else p.rx.finditer(text):
            left, right = _around(text, *m.span())
            negated = any(_NEGATED.search(left[:v.start()]) and not _TURNS.search(left[v.end():])
                          for v in _VERB.finditer(left))
            if not negated and not _OTHER.search(left + " " + right):
                return p
    return None


def _by_email(text: str) -> bool:
    """The text says offers are sent by email."""
    for m in _EMAIL.finditer(text):
        left, right = _around(text, *m.span())
        if (_SEND.search(left) or _SEND.search(m.group())) and _OFFER.search(left + " " + right):
            return True
    return False


_SCANNED: dict[str, tuple] = {}         # text digest -> result; the text rarely changes between checks


def _scan(body: str, attachments: str) -> tuple[bool, Optional[Portal], str]:
    """(needs, portal, reason) from agency text. Attachments carry boilerplate clauses that
    name PIEE and WAWF, so there only an instruction to submit counts, not a mention."""
    key = hashlib.sha256(f"{body}\0{attachments}".encode("utf-8", "replace")).hexdigest()
    if key not in _SCANNED:
        if len(_SCANNED) >= 1000:
            _SCANNED.clear()
        _SCANNED[key] = _scan_now(_clean(body), _clean(attachments))
    return _SCANNED[key]


def _scan_now(body: str, attachments: str) -> tuple[bool, Optional[Portal], str]:
    found = []
    for text, where in ((body, "the notice"), (attachments, "an attachment")):
        needs, p = _strong(text)
        if needs:
            found.append((p, f"{where} says to submit through {p.name if p else 'a portal'}"))
    if found:
        p, why = next((f for f in found if f[0]), found[0])     # a named portal beats "a portal"
        return True, p, why
    if _by_email(body) or _by_email(attachments):
        return False, None, "the notice says to submit by email"
    p = _mentioned(body)
    if p:
        return True, p, f"the notice names {p.name}"
    return False, None, "nothing found that asks for a portal upload"


@dataclass(frozen=True)
class Need:
    needs: bool
    portal: Optional[str] = None
    url: Optional[str] = None
    source: Optional[str] = None        # work_record | notice_text | None
    reason: Optional[str] = None


def _known(text: Optional[str]) -> Optional[Portal]:
    return next((p for p in PORTALS if p.rx.search(text or "")), None)


def _registered_url(registry: Iterable[dict], name: Optional[str], known: Optional[Portal]) -> Optional[str]:
    """The URL on Julio's own portal list (scanner/portals.py) for this portal, if it has one."""
    for r in registry:
        if r.get("portal_url") and ((name and r["name"].casefold() == name.casefold())
                                    or (known and known.rx.search(f"{r['name']} {r['portal_url']}"))):
            return r["portal_url"]
    return None


def _detail_name(detail: str) -> Optional[str]:
    """A portal name typed in submission_detail ("Acme County Bids https://..."). Only a
    short label counts: a note about dates or steps (digits, long text) is not a name."""
    label = re.split(r"https?://", detail, maxsplit=1)[0].strip(" -:,;()")
    if not label or len(label) > 60 or re.search(r"\d", label):
        return None
    return label


def needs_portal_upload(work_record: Optional[dict], notice: Optional[dict], registry: Iterable[dict] = ()) -> Need:
    """Does this bid have to be uploaded to a portal, and which one?

    `work_record`: submission_method, submission_detail, portal_name, portal_url.
    `notice`: title, description, attachment_text. `registry`: rows of the portals table."""
    rec, notice, registry = work_record or {}, notice or {}, list(registry)
    method, detail = rec.get("submission_method"), _clean(rec.get("submission_detail"))
    name, url = rec.get("portal_name"), rec.get("portal_url")

    def need(known: Optional[Portal], source: str, reason: str, fallback: Optional[str] = None) -> Need:
        shown = name or (known.name if known else None) or fallback or UNNAMED
        # A name someone typed decides the address too, not what the text seemed to say.
        named = _known(name) if name else known
        link = url or _registered_url(registry, shown, named) or (named.url if named else None)
        if not link and not name:
            m = re.search(r"https?://[^\s<>\"')]+", detail)
            link = m.group().rstrip(".,;") if m else None
        return Need(True, shown, link, source, reason)

    if method in ("email", "hard_copy"):
        also, known = _strong(detail)           # "email to the CO, and upload the quote to PIEE"
        if also:
            return need(known, "work_record", "the work record also asks for a portal upload")
        return Need(False, source="work_record", reason=f"the work record says {method.replace('_', ' ')}")
    body = f"{notice.get('title') or ''}. {notice.get('description') or ''}"
    if method == "portal":
        known, fallback = _known(detail), _detail_name(detail)
        if not known and not fallback and not name:
            known = _scan(body, notice.get("attachment_text") or "")[1]
        return need(known, "work_record", "the work record says portal", fallback)
    if name or url:
        return need(_known(f"{name or ''} {url or ''}"), "work_record", "the work record names the portal")
    if detail:
        known = _known(detail)
        if known or _strong(detail)[0]:
            return need(known, "work_record", "the work record's submission detail names a portal")
        if _EMAIL.search(detail):
            return Need(False, source="work_record", reason="the work record's submission detail is an email address")
    found, known, why = _scan(body, notice.get("attachment_text") or "")
    return need(known, "notice_text", why) if found else Need(False, reason=why)


# ---------------------------------------------------------- confirmation ---

def login_state(confirmed_at: Optional[datetime], now: datetime) -> tuple[str, Optional[datetime]]:
    """(ok | unconfirmed | expired, when the confirmation runs out)."""
    at = as_utc(confirmed_at)
    if at is None or at > now:                  # a time in the future confirms nothing
        return "unconfirmed", None
    expires = at + timedelta(hours=settings.portal_login_valid_hours)
    return ("ok" if now <= expires else "expired"), expires


def _registry(conn) -> list[dict]:
    return [dict(r) for r in conn.execute(select(portals.c.name, portals.c.portal_url)
                                          .order_by(portals.c.id)).mappings()]


def block(conn, opp: dict, rec: dict, now: Optional[datetime] = None, registry: Optional[list] = None) -> dict:
    """The computed `portal_guard` block for one bid. Reads only."""
    from .documents import document_text
    from .work_record import _et, _iso
    now = as_utc(now) or utcnow()
    need = needs_portal_upload(rec, {**opp, "attachment_text": document_text(conn, opp["notice_id"])},
                               _registry(conn) if registry is None else registry)
    status, expires = login_state(rec.get("portal_login_confirmed_at"), now)
    at = rec.get("portal_login_confirmed_at")
    return {
        "needs_portal_upload": need.needs, "portal_name": need.portal, "portal_url": need.url,
        "detection_source": need.source, "detection_reason": need.reason,
        "login_confirmed": status == "ok",
        "confirmed_at": _iso(at), "confirmed_at_et_display": _et(at)[1], "confirmed_by": rec.get("portal_login_confirmed_by"),
        "expires_at": _iso(expires), "expires_at_et_display": _et(expires)[1],
        "status": status if need.needs else "not_needed",
    }


def blocks(conn, notice_ids: list[str], now: Optional[datetime] = None) -> dict[str, dict]:
    """notice_id -> block(), for a list of bids (the Readiness board)."""
    if not notice_ids:
        return {}
    registry = _registry(conn)
    recs = {r["notice_id"]: dict(r) for r in conn.execute(select(contract_work_records).where(
        contract_work_records.c.notice_id.in_(notice_ids))).mappings()}
    return {o["notice_id"]: block(conn, dict(o), recs.get(o["notice_id"], {}), now, registry)
            for o in conn.execute(select(opportunities).where(opportunities.c.notice_id.in_(notice_ids))).mappings()}


# ------------------------------------------------------------- the check ---

def thresholds() -> tuple[float, float]:
    """(final, early) hours before the due time."""
    return settings.portal_guard_hours, max(settings.portal_guard_early_hours, settings.portal_guard_hours)


def threshold_for(hours_left: Optional[float]) -> Optional[str]:
    """The tightest threshold crossed ("24h", "72h"), or None when it's too early or past due."""
    if hours_left is None or hours_left <= 0:
        return None
    return next((f"{h:g}h" for h in thresholds() if hours_left <= h), None)


def _pursued(conn, profiles: dict, now: datetime, only: Optional[str] = None) -> list[str]:
    """Bids being worked: labelled bid, not submitted, cancelled or archived from Readiness."""
    from .readiness import _latest_labels, normalize_status
    ids = set()
    for pid in profiles:
        for nid, r in _latest_labels(conn, pid, now, [only] if only else None).items():
            if normalize_status(r.label) in PURSUED and (r.label or "").strip().lower() != "submitted":
                ids.add(nid)
    ids -= set(conn.execute(select(submitted_bids.c.notice_id)).scalars())
    ids -= set(conn.execute(select(opportunity_readiness.c.notice_id)
                            .where(opportunity_readiness.c.hygiene_archived.is_(True))).scalars())
    return sorted(ids - sam_cancelled_ids(conn) - backfill.hidden_ids(conn))


def _evaluate(conn, notice_ids: list[str], now: datetime) -> dict[str, dict]:
    """notice_id -> where each bid stands now: its portal, due time, and the alert it calls for."""
    from .work_record import _due_now
    out = {}
    guard = blocks(conn, notice_ids, now)
    for o in conn.execute(select(opportunities).where(opportunities.c.notice_id.in_(notice_ids))).mappings():
        nid, due = o["notice_id"], _due_now(conn, dict(o))
        at = datetime.fromisoformat(due["due_at"]) if due["due_at"] else None
        hours = (at - now).total_seconds() / 3600 if at else None
        g, level = guard[nid], threshold_for(hours)
        out[nid] = {"notice_id": nid, "title": o["title"], "solicitation_number": o["solicitation_number"],
                    "due": at, "due_display": due["due_et_display"], "due_source": due["due_source"],
                    "hours_left": hours, "guard": g, "threshold": level,
                    "alert": bool(level and g["needs_portal_upload"] and not g["login_confirmed"])}
    return out


def _missing(g: dict) -> str:
    return (f"The last confirmation expired at {g['expires_at_et_display']}." if g["status"] == "expired"
            else "No login confirmation on record.")


def _question(e: dict) -> str:
    """Under bidrecord.SUMMARY_MAX. The title is agency text, so it goes last and says so."""
    g = e["guard"]
    title = " ".join((e["title"] or "untitled").split())
    return (f"For Geoffrey and Partner Finder: portal login not confirmed ({e['threshold']} alert). "
            f"Portal: {g['portal_name'][:80]}{' ' + g['portal_url'][:120] if g['portal_url'] else ''}. "
            f"Due {e['due_display']}. {_missing(g)} Partner Finder: check the saved login works, then "
            f"confirm it on the work record. Notice {e['notice_id']}, titled by the agency: "
            f"\"{title[:77] + '...' if len(title) > 80 else title}\"")


def _question_open(conn, fact_id: Optional[int]) -> bool:
    r = conn.execute(select(bid_facts.c.resolved_at, bid_facts.c.superseded_by_id)
                     .where(bid_facts.c.id == fact_id)).first() if fact_id else None
    return r is not None and r.resolved_at is None and r.superseded_by_id is None


def _open_alerts(conn, notice_id: Optional[str] = None) -> list:
    a = portal_login_alerts.c
    q = select(portal_login_alerts).where(a.resolved_at.is_(None)).order_by(a.id)
    return conn.execute(q.where(a.notice_id == notice_id) if notice_id else q).all()


def _resolve(conn, alert, reason: str, now: datetime) -> int:
    """Close one alert and its question on Needs the team. 0 when another run got there first."""
    from .bidrecord import answer_question
    a = portal_login_alerts.c
    if not conn.execute(update(portal_login_alerts).where(a.id == alert.id, a.resolved_at.is_(None))
                        .values(resolved_at=now, resolved_reason=reason[:255])).rowcount:
        return 0
    if _question_open(conn, alert.fact_id):
        answer_question(alert.fact_id, AUTHOR, f"Closed by the scanner: {reason}.", conn=conn)
    return 1


def _raise(conn, e: dict, now: datetime) -> Optional[str]:
    """Open (or reopen) this bid's alert at its threshold: "raised", "reopened" or None."""
    from .bidrecord import add_fact
    a, nid, level = portal_login_alerts.c, e["notice_id"], e["threshold"]
    values = dict(due_at=e["due"], portal_name=e["guard"]["portal_name"], portal_url=e["guard"]["portal_url"],
                  missing=_missing(e["guard"]), opened_at=now, resolved_at=None, resolved_reason=None)
    row = conn.execute(select(portal_login_alerts).where(a.notice_id == nid, a.threshold == level)).first()
    if row is None:
        try:
            with conn.begin_nested():
                aid = conn.execute(insert(portal_login_alerts).values(
                    notice_id=nid, threshold=level, times_opened=1, created_at=now, **values)).inserted_primary_key[0]
        except IntegrityError:                  # another run raised it at the same moment
            return None
    else:
        aid = row.id
        if not conn.execute(update(portal_login_alerts).where(a.id == aid, a.resolved_at.isnot(None))
                            .values(times_opened=row.times_opened + 1, **values)).rowcount:
            return None                         # still open: said once is enough
    # The 24h question replaces the 72h one, so a bid has one open question, not two.
    older = [x for x in _open_alerts(conn, nid) if x.id != aid]
    replaces = next((x.fact_id for x in older if _question_open(conn, x.fact_id)), None)
    fact = add_fact(nid, AUTHOR, "question_for_julio", _question(e), supersedes=replaces, clip=True, conn=conn)
    conn.execute(update(portal_login_alerts).where(a.id == aid).values(fact_id=fact["id"]))
    for x in older:
        _resolve(conn, x, f"replaced by the {level} alert", now)
    return "raised" if row is None else "reopened"


def _why_closed(conn, alert, e: Optional[dict], now: datetime) -> str:
    """Why an open alert no longer applies."""
    if e is None:
        sent = conn.execute(select(submitted_bids.c.notice_id)
                            .where(submitted_bids.c.notice_id == alert.notice_id)).first()
        return "the bid is marked submitted" if sent else "the bid is no longer being pursued"
    g = e["guard"]
    if not g["needs_portal_upload"]:
        return "no portal upload is needed"
    if g["login_confirmed"]:
        return f"login confirmed by {g['confirmed_by'] or 'unknown'} at {g['confirmed_at_et_display']}"
    if e["hours_left"] is not None and e["hours_left"] <= 0:
        return "the due time passed without a confirmed login"
    return "the due date moved"


def run(profiles: Optional[dict] = None, now: Optional[datetime] = None, dry_run: bool = False) -> dict:
    """One check: close what no longer applies, raise what's missing. Running it again changes nothing."""
    if not settings.portal_guard_enabled:
        return {"disabled": True}
    profiles, now = load_profiles() if profiles is None else profiles, as_utc(now) or utcnow()
    with engine.connect() as conn:
        bids = _evaluate(conn, _pursued(conn, profiles, now), now)
        open_ids = {x.notice_id for x in _open_alerts(conn)}
        f = bid_facts.c
        stray = select(f.id, f.notice_id).where(f.author == AUTHOR, f.resolved_at.is_(None),
                                                f.superseded_by_id.is_(None))
        open_ids |= {r.notice_id for r in conn.execute(stray)}
    st = {"checked": len(bids), "raised": 0, "reopened": 0, "resolved": 0, "errors": 0}
    due = {nid for nid, e in bids.items() if e["alert"]}
    if dry_run:
        return {**st, "would_alert": [f"{nid}:{bids[nid]['threshold']}" for nid in sorted(due)]}
    for nid in sorted(open_ids | due):
        try:                                    # one bad record never hides the other bids
            with engine.begin() as conn:
                e = bids.get(nid)
                if nid in due:
                    done = _raise(conn, e, now)
                    if done:
                        st[done] += 1
                else:
                    for x in _open_alerts(conn, nid):
                        st["resolved"] += _resolve(conn, x, _why_closed(conn, x, e, now), now)
                # A merged duplicate can leave its question behind without its alert row.
                keep = {x.fact_id for x in _open_alerts(conn, nid)}
                from .bidrecord import answer_question
                for r in conn.execute(stray.where(f.notice_id == nid)).all():
                    if r.id not in keep:
                        answer_question(r.id, AUTHOR, "Closed by the scanner: another alert covers this bid.",
                                        conn=conn)
        except Exception:
            log.exception("portal guard failed on %s", nid)
            st["errors"] += 1
    return st


def settle(notice_id: str, now: Optional[datetime] = None) -> int:
    """Close this bid's alerts right away when a work-record change settled them. Never raises one."""
    if not settings.portal_guard_enabled:
        return 0
    now = as_utc(now) or utcnow()
    with engine.begin() as conn:
        rows = _open_alerts(conn, notice_id)
        if not rows:
            return 0
        e = _evaluate(conn, _pursued(conn, load_profiles(), now, notice_id), now).get(notice_id)
        if e and e["alert"]:
            return 0
        return sum(_resolve(conn, x, _why_closed(conn, x, e, now), now) for x in rows)


def preview(now: Optional[datetime] = None) -> dict:
    """Pursued bids that need a portal upload and aren't past due, soonest first. Writes nothing."""
    from .untrusted import label
    now = as_utc(now) or utcnow()
    with engine.connect() as conn:
        bids = _evaluate(conn, _pursued(conn, load_profiles(), now), now)
        alerted = {(x.notice_id, x.threshold) for x in _open_alerts(conn)}
    rows = [e for e in bids.values() if e["guard"]["needs_portal_upload"]
            and (e["hours_left"] is None or e["hours_left"] > 0)]
    rows.sort(key=lambda e: (e["due"] is None, e["due"] or now, e["notice_id"]))
    final, early = thresholds()
    return label({
        "enabled": settings.portal_guard_enabled, "checked_at": now.isoformat(),
        "guard_hours": final, "early_hours": early, "login_valid_hours": settings.portal_login_valid_hours,
        "count": len(rows),
        "items": [{
            "notice_id": e["notice_id"], "title": e["title"], "solicitation_number": e["solicitation_number"],
            "due_at": e["due"].isoformat() if e["due"] else None, "due_et_display": e["due_display"],
            "due_source": e["due_source"],
            "hours_left": round(e["hours_left"], 1) if e["hours_left"] is not None else None,
            "would_alert_now": e["alert"] and settings.portal_guard_enabled, "threshold": e["threshold"],
            "alert_open": (e["notice_id"], e["threshold"]) in alerted,
            **e["guard"]} for e in rows],
    }, ["items[].title", "items[].solicitation_number"])


def make_router(auth_readonly: Callable) -> APIRouter:
    r = APIRouter(tags=["portal login guard"])

    @r.get("/api/portal-guard")
    def portal_guard(who=Depends(auth_readonly)) -> dict:
        """Bids being pursued that need a portal upload: the portal, due time, hours left, whether the
        saved login is confirmed, and whether an alert is called for now. Writes nothing."""
        return preview()

    return r
