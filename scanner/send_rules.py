"""The ready check for contract drafts, and what an approval is locked to (Dec 30).

A bot marks a draft `ready` only when it passes these. The same check runs again
when Julio (or Geoffrey for him) approves it and right before the scanner sends it, so a
rule that changed in between still counts.

Basic (always): a To address, a subject, a body, no [blank] left to fill in.
Full (SCANNER_READY_CHECK=full, the default, and always for a send):
- the email names its contract (the solicitation number, or the title when the
  notice has none);
- every To and Cc address is on file for this contract: the notice's contact, an
  outreach contact on it, or a pardodigital.com address;
- every dollar amount matches a written quote on file for this contract
  (a distributor quote or an outreach contact's quote);
- no em dash, and nothing from the banned list in config/email_style.yaml
  (taken from the "How Julio writes" style guide);
- a new email (not a reply in a thread) stays under the cold-email word limit;
- any attached files belong to this contract.

The flag check (`flags`) runs on every draft too: Julio's list of what comes to him
first (EMAIL_WRITING_RULE section 2). A flag keeps a draft out of the small-reply lane
(scanner/send_lane.py) and is shown on the approval screen; it never blocks Julio.

Nothing here sends anything. scanner/send_approve.py, scanner/send_lane.py and
scanner/send_worker.py use it.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import re
import threading
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Optional

import yaml
from sqlalchemy import select

from .config import settings
from .db import (
    action_files, action_items, contract_drafts, distributor_lines, distributor_quotes, draft_sends, inbound_emails,
    opportunities, outreach_contacts, outreach_messages,
)

RULES = 2                      # bump when the checks below change meaning
TEAM_DOMAIN_FALLBACK = "pardodigital.com"
MAX_ATTACH_BYTES = 20 * 1024 * 1024

# Em dash, horizontal bar, two- and three-em dashes; an en dash or "--" used as a dash.
DASHES = re.compile(r"[\u2014\u2015\u2E3A\u2E3B]|\s\u2013\s|\s--\s")
MONEY = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})+|\d+)(\.\d{1,2})?(?!\d)")
QUOTED_STATES = ("quoted", "committed", "ordered", "paid")

# A typed signature block: lines like these at the end of a body are dropped,
# because the scanner adds Julio's branded footer. A bare "Julio" sign-off stays.
_SIG_LINE = re.compile(
    r"^\s*(--\s*|julio\s+pardo\b.*|pardo\s+digital\b.*|owner\b.*|founder\b.*|ceo\b.*|president\b.*|"
    r".*\b(sdvosb|vosb|uei|cage)\b.*|(\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}\s*|"
    r"\S+@\S+\.\S+|(https?://|www\.)\S+|sent from my .*)$", re.I)


class RuleError(Exception):
    pass


# ---------------------------------------------------------------- style ---

_style_cache: dict[str, Any] = {}


def style() -> dict:
    """config/email_style.yaml, read again whenever the file changes. A missing or
    broken file is an error for sending (fail closed), not an empty list."""
    path = Path(settings.email_style_file)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        raise RuleError(f"the style rules file {path.name} is missing") from None
    if _style_cache.get("key") != (str(path), mtime):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as e:
            raise RuleError(f"the style rules file {path.name} is not valid YAML: {e}") from None
        if not isinstance(data, dict):
            raise RuleError(f"the style rules file {path.name} must be a mapping")
        raw = path.read_bytes()
        _style_cache.update(key=(str(path), mtime), data={
            "version": data.get("version", 1),
            "cold_email_max_words": int(data.get("cold_email_max_words") or 120),
            "banned_phrases": [str(p) for p in data.get("banned_phrases") or [] if str(p).strip()],
            "banned_openers": [str(p) for p in data.get("banned_openers") or [] if str(p).strip()],
            "digest": hashlib.sha256(raw).hexdigest()[:8],
        })
    return _style_cache["data"]


def rule_version() -> str:
    """Which rules a draft was checked under, for the send log."""
    try:
        st = style()
        return f"rules{RULES}/style{st['version']}-{st['digest']}"
    except RuleError:
        return f"rules{RULES}/style-missing"


def _norm(text: str) -> str:
    return (text or "").replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"') \
        .replace("\u201d", '"').lower()


def _phrase_rx(phrase: str) -> re.Pattern:
    p = _norm(phrase).strip()
    body = re.escape(p).replace(r"\ ", r"\s+")
    lead = r"\b" if p[:1].isalnum() else ""
    tail = r"\b" if p[-1:].isalnum() else ""
    return re.compile(lead + body + tail)


def strip_signature(body: str) -> str:
    """The body without a typed signature block at the end."""
    lines = (body or "").rstrip().split("\n")
    while lines and (not lines[-1].strip() or _SIG_LINE.match(lines[-1])):
        lines.pop()
    return "\n".join(lines).rstrip()


def words(text: str) -> int:
    return len(re.findall(r"[A-Za-z0-9$][\w'$.,/-]*", text or ""))


def is_reply(d: dict) -> bool:
    return bool(d.get("reply_to_message_id") or d.get("gmail_thread_id"))


def is_cold(d: dict) -> bool:
    """A first email to someone: a new email, not a reply, a question or a follow-up."""
    return (d.get("kind") or "email") == "email" and not is_reply(d)


def style_problem(d: dict) -> Optional[str]:
    st = style()
    subject, body = d.get("subject") or "", strip_signature(d.get("body") or "")
    text = f"{subject}\n{body}"
    if DASHES.search(text):
        return "it has an em dash (Julio never uses them; use a period or a comma)"
    low = _norm(text)
    for p in st["banned_phrases"]:
        if _phrase_rx(p).search(low):
            return f"it uses \"{p.strip()}\", which is on the style guide's banned list"
    for p in st["banned_openers"]:
        rx = re.compile(r"(^|[.!?]\s+|\n\s*)" + re.escape(_norm(p).strip()))
        if rx.search(low):
            return f"it opens a sentence with \"{p.strip()}\", which is on the style guide's banned list"
    if is_cold(d):
        n = words(body)
        if n > st["cold_email_max_words"]:
            return f"it's a first email of {n} words; keep it under {st['cold_email_max_words']}"
    return None


# ------------------------------------------------------------- contract ---

def _team_domain() -> str:
    return (settings.team_email_domain or TEAM_DOMAIN_FALLBACK).lower()


def contacts_on_file(conn, notice_id: str) -> set[str]:
    out: set[str] = set()
    r = conn.execute(select(opportunities.c.contact_email).where(opportunities.c.notice_id == notice_id)).first()
    if r and r.contact_email:
        out.update(a.strip().lower() for a in re.split(r"[,;\s]+", r.contact_email) if "@" in a)
    for (e,) in conn.execute(select(outreach_contacts.c.email).where(outreach_contacts.c.notice_id == notice_id)):
        if e and "@" in e:
            out.add(e.strip().lower())
    return out


def quotes_on_file(conn, notice_id: str) -> set[Decimal]:
    out: set[Decimal] = set()
    for (amt,) in conn.execute(select(distributor_quotes.c.quote_amount).where(
            distributor_quotes.c.notice_id == notice_id, distributor_quotes.c.status.in_(QUOTED_STATES),
            distributor_quotes.c.quote_amount.isnot(None))):
        out.add(Decimal(str(amt)).quantize(Decimal("0.01")))
    for (cents,) in conn.execute(select(outreach_contacts.c.quote_cents).where(
            outreach_contacts.c.notice_id == notice_id, outreach_contacts.c.quote_cents.isnot(None))):
        out.add((Decimal(int(cents)) / 100).quantize(Decimal("0.01")))
    return out


def amounts(text: str) -> list[Decimal]:
    out = []
    for m in MONEY.finditer(text or ""):
        try:
            out.append(Decimal(m.group(1).replace(",", "") + (m.group(2) or "")).quantize(Decimal("0.01")))
        except InvalidOperation:
            continue
    return out


def attachments(conn, notice_id: str, ids: Any) -> list[dict]:
    """The files a draft attaches: action files on this contract, not archived."""
    ids = [int(i) for i in (ids or [])]
    if not ids:
        return []
    rows = {r.id: r for r in conn.execute(
        select(action_files.c.id, action_files.c.filename, action_files.c.content_type, action_files.c.size_bytes,
               action_files.c.sha256, action_files.c.local_path, action_files.c.archived_at, action_items.c.notice_id)
        .join(action_items, action_items.c.id == action_files.c.action_id)
        .where(action_files.c.id.in_(ids)))}
    out = []
    for i in ids:
        r = rows.get(i)
        if r is None or r.notice_id != notice_id or r.archived_at is not None:
            raise RuleError(f"file {i} isn't a current file on this contract")
        out.append({"id": r.id, "filename": r.filename, "content_type": r.content_type,
                    "size_bytes": r.size_bytes, "sha256": r.sha256, "local_path": r.local_path})
    if sum(int(a["size_bytes"] or 0) for a in out) > MAX_ATTACH_BYTES:
        raise RuleError("the attached files are over 20 MB together")
    return out


def contract_problem(conn, notice_id: str, d: dict) -> Optional[str]:
    opp = conn.execute(select(opportunities.c.solicitation_number, opportunities.c.title)
                       .where(opportunities.c.notice_id == notice_id)).first()
    if opp is None:
        return "its contract is not in the scanner"
    subject, body = d.get("subject") or "", d.get("body") or ""
    sol = (opp.solicitation_number or "").strip()
    flat = lambda s: re.sub(r"\s+", " ", s or "").strip().lower()   # noqa: E731
    if sol:
        where = f"{subject}\n{body}" if is_reply(d) else subject
        if sol.lower() not in where.lower():
            return (f"it doesn't name its contract: put {sol} in the subject" if not is_reply(d)
                    else f"it doesn't name its contract: mention {sol}")
    elif not (opp.title and flat(opp.title) in flat(f"{subject} {body}")) and notice_id.lower() not in \
            f"{subject} {body}".lower():
        return "it doesn't name its contract: the notice has no solicitation number, so use its title"
    known = contacts_on_file(conn, notice_id)
    team = "@" + _team_domain()
    for a in list(d.get("to_addrs") or []) + list(d.get("cc_addrs") or []):
        a = a.strip().lower()
        if a not in known and not a.endswith(team):
            return (f"{a} isn't a contact on file for this contract; add them as an outreach contact on it "
                    "first (POST /opportunities/{notice_id}/outreach), or use the notice's contact")
    got = amounts(f"{subject}\n{body}")
    if got:
        quotes = quotes_on_file(conn, notice_id)
        for amt in got:
            if amt not in quotes:
                return (f"it names ${amt:,.2f}, which isn't a written quote on file for this contract "
                        "(a distributor quote or an outreach contact's quote)")
    try:
        attachments(conn, notice_id, d.get("attachment_ids"))
    except RuleError as e:
        return str(e)
    return None


def ready_problem(conn, notice_id: str, d: dict, basic_gap: Optional[str], full: Optional[bool] = None) -> Optional[str]:
    """Why a draft can't be ready, or None. `basic_gap` is contract_items' own check."""
    if basic_gap:
        return basic_gap
    if full is None:
        full = settings.ready_check != "basic"
    if not full:
        return None
    try:
        return style_problem(d) or contract_problem(conn, notice_id, d)
    except RuleError as e:
        return str(e)


# ------------------------------------------------- goes to Julio: flags ---
# Section 2's list, checked with plain patterns so the answer is the same every time.
# They lean toward asking Julio: a wrong flag costs him a tap, a missed one is an email
# he never saw. English and Spanish, because replies in Spanish go out in Spanish.

_NUM_WORD = (r"(?:two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty|thirty|forty|fifty|"
             r"sixty|seventy|eighty|ninety|hundred|thousand|dozen|dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez|"
             r"doce|veinte|treinta|cincuenta|cien|cientos|mil|docena)")
_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|"
          r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|enero|febrero|marzo|abril|mayo|junio|julio(?=\s+\d)|agosto|"
          r"septiembre|octubre|noviembre|diciembre)")
_WEEKDAY = (r"(?:mon|tues?|wed(?:nes)?|thu(?:rs)?|fri|sat(?:ur)?|sun)(?:day)?|"
            r"lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo")
_WHEN = (rf"(?:(?:{_MONTH})\.?\s+\d{{1,2}}|\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+|de\s+)?{_MONTH}|{_WEEKDAY}|"
         r"\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?|\d{4}-\d{2}-\d{2}|(?:the\s+)?\d{1,2}(?:st|nd|rd|th)|"
         r"today|tonight|tomorrow|noon|midnight|\d{1,2}(?::\d{2})?\s*(?:am|pm|a\.m\.|p\.m\.)|"
         r"(?:the\s+)?(?:end|close)\s+of\s+(?:the\s+|this\s+|next\s+)?(?:business|day|week|month|today)|eod|cob|eow|"
         r"(?:this|next)\s+(?:week|month|morning|afternoon|evening)|hoy|ma[nñ]ana|esta\s+semana|"
         r"la\s+pr[oó]xima\s+semana|el\s+d[ií]a\s+\d{1,2})")

FLAG_CHECKS: tuple[tuple[str, str, re.Pattern], ...] = tuple((c, why, re.compile(rx, re.I)) for c, why, rx in (
    ("price", "it mentions a price or dollar amount",
     r"[$€£]\s?\d|\b\d{1,3}(?:,\d{3})+(?:\.\d+)?\b|\b\d+\.\d{2}\b|\b\d+(?:\.\d+)?\s?(?:%|percent\b|k\b|usd\b|dollars?\b)|"
     r"\b(?:usd|dollars?|pric(?:e|es|ed|ing)|costs?|discounts?|invoices?|per\s+unit|net[\s-]?\d+|"
     r"our\s+(?:quote|bid|offer|proposal)|precios?|costos?|d[oó]lares|descuentos?|cotizaci[oó]n(?:es)?|factura)\b"),
    ("quantity", "it mentions a quantity",
     r"\b(?:qty|quantit(?:y|ies)|cantidad(?:es)?)\b|\b\d[\d,]*\s*(?:x|ea|each|units?|pcs?|pieces?|sets?|box(?:es)?|"
     r"cases?|pairs?|sq\.?\s?f(?:t|eet)|sf|unidades?|piezas?|cajas?)\b|\bx\s?\d+\b|"
     rf"\b(?:\d{{1,6}}|{_NUM_WORD})\s+(?:of\s+(?:the|them|these|those)\b|(?:[a-záéíóúñ-]+\s+){{0,2}}(?!this\b|is\b|was\b)[a-záéíóúñ-]{{2,}}s\b)"),
    ("delivery", "it mentions delivery or a delivery date",
     r"\b(?:deliver(?:y|ies|s|ed|ing|able|ables)?|lead[\s-]?times?|ship(?:s|ped|ping|ment|ments)?|eta|arriv(?:e|es|al|ing)|"
     r"install(?:ed|ation)?\s+(?:date|by|on)|in\s+stock|entregas?|entregar(?:emos)?|env[ií]os?|plazo)\b"),
    ("promise", "it promises something (\"we will\")",
     r"\b(?:we|i|julio|pardo\s+digital|(?:our|my)\s+(?:team|company))\s*(?:'ll\b|\s(?:\w+ly\s+|also\s+|both\s+)?"
     r"(?:will|shall|guarantee|commit|promise|agree\s+to)\b)|\b(?:we|i)(?:'re|'m|\s+are|\s+am)\s+(?:going\s+to|committed)\b|"
     r"\b(?:we|i)\s+(?:\w+ly\s+)?can\s+(?:\w+ly\s+)?(?:deliver|provide|supply|ship|meet|do|have|get|send|install|offer|support|"
     r"handle|start|commit|match|beat)\b|\b(?:you'll|you\s+will)\s+(?:have|get|receive)\b|\b(?:will|shall)\s+(?:be|have|send|get|do)\b|"
     r"\bvamos\s+a\b|\b(?:le|les|te)\s+(?:enviar[eé]|mandar[eé])\b|\b\w{2,}(?:ar|er|ir)emos\b|\bpodemos\s+(?:entregar|proveer|"
     r"enviar|ofrecer|cumplir)\b|\b(?:garantizamos|prometemos|nos\s+comprometemos)\b"),
    ("teaming", "it mentions teaming, a partner or a supplier",
     r"\b(?:teaming|team(?:ed)?\s+(?:up|with)|teammates?|partner(?:s|ed|ing|ship|ships)?|sub[\s-]?contract\w*|suppliers?|vendors?|"
     r"distributors?|distribution|resellers?|manufacturers?|oems?|joint\s+venture|jv|mentor|prot[eé]g[eé]|"
     r"prime\s+contractor|letters?\s+of\s+(?:supply|authorization)|socios?|proveedor(?:es)?|distribuidor(?:es)?|"
     r"subcontratistas?|fabricantes?)\b"),
    ("certification", "it makes a certification, set-aside, size or past-performance claim",
     r"\b(?:sdvosb|vosb|e?d?wosb|sdb|hub\s?zone|sba|cmmc|fedramp|cpars|iso\s?\d{4,5})\b|\b8\s?\(?a\)|\b8a\b|"
     r"\bset[\s-]?asides?\b|\b(?:small|disadvantaged)\s+business\w*|\bsize\s+standards?\b|"
     r"\b(?:veteran|women|woman|minority|service[\s-]disabled)[\s-]+(?:owned|disabled|veteran)\b|\bservice[\s-]disabled\b|"
     r"\bcertif\w+|\bpast[\s-]+performance\b|\b(?:similar|previous|prior|past)\s+(?:work|projects?|contracts?|experience)\b|"
     r"\bwe(?:'ve|\s+have)\s+(?:done|completed|performed|delivered|worked|supported)\b|\bpeque[nñ]a\s+empresa\b|"
     r"\bempresa\s+de\s+veteranos\b|\bdesempe[nñ]o\s+(?:previo|pasado)\b"),
    ("rfi", "it answers an RFI or sources-sought notice",
     r"\brfis?\b|\bsources[\s-]sought\b|\brequests?\s+for\s+information\b|\bcapabilit(?:y|ies)\s+statements?\b|"
     r"\bmarket\s+research\b"),
    ("asks_date", "it asks someone to meet a date",
     rf"\b(?:by|before|until|till|no\s+later\s+than|not\s+later\s+than|due(?:\s+(?:on|by))?|para|antes\s+de(?:l)?|hasta)\s+"
     rf"(?:el\s+|la\s+|this\s+|next\s+|on\s+)?(?:{_WHEN}|{_MONTH}|then|(?:the|that|your)\s+(?:deadline|due\s+date|date))\b|\b(?:no|not)\s+later\s+than\b|\bnlt\b|\basap\b|"
     r"\bas\s+soon\s+as\s+(?:possible|you\s+can)\b|\blo\s+antes\s+posible\b|\bwithin\s+(?:the\s+next\s+)?\w+\s+(?:business\s+)?"
     r"(?:hours?|days?|weeks?)\b|\bin\s+the\s+next\s+(?:\w+\s+)?(?:hours?|days?|weeks?)\b|"
     rf"\b(?:can|could|would|will)\s+you\b[^.?!\n]*\b{_WHEN}\b|\b(?:please|need|por\s+favor|puede)\b[^.?!\n]*\b{_WHEN}\b"),
))

_AI_WORDS = (r"\bA\.\s?I\.|\bai\b|\bartificial\s+intelligence\b|\bbots?\b|\bchat\s?bots?\b|\brobots?\b|\brobotic\b|"
             r"\bautomat(?:ed|ion|ic|ically)\b|\bauto[\s-]generated\b|\b(?:large\s+)?language\s+models?\b|\bllms?\b|"
             r"\bmachine\s+learning\b|\bchat\s?gpt\b|\bgpt(?:-?\d\w*)?\b|\bopenai\b|\banthropic\b|\bclaude\b|\bgemini\b|"
             r"\bcopilot\b|\bgrok\b|\bvirtual\s+assistant\b|\binteligencia\s+artificial\b|\bautom[aá]tic[oa]s?\b|"
             r"\bautomatizad[oa]s?\b|\bmodelo\s+de\s+lenguaje\b")
AI = re.compile(_AI_WORDS, re.I)
_HUMAN = (r"\b(?:real|actual|live)\s+(?:person|human|people)\b|\bhuman(?:\s+being)?\b|\bpersona\s+(?:real|de\s+verdad)\b|"
          r"\bser\s+humano\b|\bhumano\b|\ba\s+machine\b|\ba\s+computer\b")
_ASKS_ABOUT_US = re.compile(r"\b(?:you|your|yours|you're|this|these|it|i|i'm|we|anyone|someone|who|usted|eres|es|esto|estoy|tu)\b", re.I)
_AI_OR_HUMAN = re.compile(f"{_AI_WORDS}|{_HUMAN}", re.I)
_ASKING = re.compile(r"\?|\b(?:wonder(?:ing)?|curious|confirm|tell\s+me|let\s+me\s+know|know\s+(?:if|whether)|sounds?\s+like|"
                     r"seems?\s+(?:like|to)|feels?\s+like|looks?\s+like|prefer|rather|speak|talk|are\s+you|is\s+this|am\s+i|eres|es\s+usted)\b", re.I)


def flag(code: str, reason: str, urgent: bool = False) -> dict:
    return {"code": code, "reason": reason, "urgent": urgent}


def asks_if_ai(text: str) -> bool:
    """Someone asked whether we're AI, a bot, automated or a real person."""
    for s in re.findall(r"[^.?!\n]+[.?!\n]*", re.sub(r"\bA\.\s?I\.?", "AI", _plain(text))):
        if _AI_OR_HUMAN.search(s) and _ASKS_ABOUT_US.search(s) and _ASKING.search(s):
            return True
    return False


def _plain(text: str) -> str:
    """Straight quotes, single spaces inside lines, case kept."""
    t = (text or "").replace("\u2019", "'").replace("\u2018", "'").replace("\u00a0", " ").replace("\u200b", "")
    return re.sub(r"[ \t]+", " ", t)


def _without_contract_name(text: str, sol: Optional[str], title: Optional[str]) -> str:
    """Naming the contract isn't a claim: take its number and full title out before the
    checks, so "SDVOSB Set-Aside: 40 Switches" in the subject isn't read as ours."""
    for name in (sol, title):
        name = _plain(name or "").strip()
        if len(name) >= 5 and (name is sol or len(name) >= 12 or re.search(r"\d", name)):
            text = re.sub(re.escape(name), " (contract) ", text, flags=re.I)
    return text


_LEGAL = re.compile(r"[,.]?\s+(?:inc|llc|l\.l\.c|ltd|corp|corporation|co|company|incorporated|lp|llp)\.?$", re.I)


def supplier_names(conn) -> set[str]:
    """Distributors we know (their page and the seed list) and every supplier,
    installer or teaming partner on file as an outreach contact, lower case."""
    from .distributors import SEED_LINES
    names = {line["name"] for line in SEED_LINES}
    names.update(n for (n,) in conn.execute(select(distributor_lines.c.name)) if n)
    names.update(n for (n,) in conn.execute(select(outreach_contacts.c.company).where(
        outreach_contacts.c.role.in_(("Supplier", "Installer", "Teaming"))).distinct()) if n)
    out = set()
    for n in names:
        n = _norm(n).strip()
        out.update(x for x in (n, _LEGAL.sub("", n).strip()) if len(x) >= 3)
    return out


@lru_cache(maxsize=4)
def _names_rx(names: tuple[str, ...]) -> re.Pattern:
    """One pattern for every known name, so a long queue doesn't recompile hundreds."""
    return re.compile("|".join(f"(?:{_phrase_rx(n).pattern})" for n in names) or r"(?!)")


def is_team(addr: str) -> bool:
    return addr.strip().lower().endswith("@" + _team_domain())


def known_contact(conn, addr: str) -> bool:
    """We've emailed this address, or it has emailed us, on any contract."""
    from sqlalchemy import func
    a = addr.strip().lower()
    if is_team(a):
        return True
    if conn.execute(select(inbound_emails.c.id).where(inbound_emails.c.from_addr == a).limit(1)).first():
        return True
    if conn.execute(select(outreach_messages.c.id).join(
            outreach_contacts, outreach_contacts.c.id == outreach_messages.c.contact_id).where(
            func.lower(outreach_contacts.c.email) == a).limit(1)).first():
        return True
    for (got,) in conn.execute(select(draft_sends.c.recipients).where(
            draft_sends.c.state == "sent", draft_sends.c.dry_run.is_(False))):
        if a in {x.strip().lower() for x in (got or {}).get("to", []) + (got or {}).get("cc", [])}:
            return True
    return False


def inbound_on_thread(conn, thread_id: Optional[str]) -> list:
    if not thread_id:
        return []
    return conn.execute(select(inbound_emails).where(inbound_emails.c.gmail_thread_id == thread_id.strip().lower())
                        .order_by(inbound_emails.c.received_at, inbound_emails.c.id)).all()


def flags(conn, notice_id: str, d: dict) -> list[dict]:
    """Everything on this draft that Julio's rules send to him first, as
    [{"code", "reason", "urgent"}], urgent ones first. Reads only."""
    opp = conn.execute(select(opportunities.c.solicitation_number, opportunities.c.title, opportunities.c.type,
                              opportunities.c.base_type).where(opportunities.c.notice_id == notice_id)).first()
    sol, title = (opp.solicitation_number, opp.title) if opp else (None, None)
    text = _without_contract_name(_plain(f"{d.get('subject') or ''}\n{strip_signature(d.get('body') or '')}"), sol, title)
    out = [flag(code, why) for code, why, rx in FLAG_CHECKS if rx.search(text)]
    codes = {f["code"] for f in out}
    if "teaming" not in codes:
        hit = _names_rx(tuple(sorted(supplier_names(conn), key=lambda n: (-len(n), n)))).search(_norm(text))
        if hit:
            out.append(flag("teaming", f"it names a supplier or partner ({hit.group(0)})"))
    if "rfi" not in codes and (d.get("kind") == "rfi_answer" or (opp and _is_rfi(opp))):
        out.append(flag("rfi", "it's for an RFI or sources-sought notice"))
    if d.get("attachment_ids"):
        out.append(flag("attachment", "it has an attachment"))
    for a in dict.fromkeys(x.strip().lower() for x in list(d.get("to_addrs") or []) + list(d.get("cc_addrs") or [])):
        if not known_contact(conn, a):
            out.append(flag("new_contact", f"{a} is a new contact we've never emailed or heard from"))
    if AI.search(text):
        out.append(flag("ai_words", "it mentions AI, a bot or automation"))
    inbound = list(inbound_on_thread(conn, d.get("gmail_thread_id")))
    if d.get("reply_to_message_id"):
        inbound += conn.execute(select(inbound_emails).where(
            inbound_emails.c.message_id == d["reply_to_message_id"])).all()
    texts = [f"{m.subject or ''}\n{m.body or ''}" for m in inbound]
    if any(asks_if_ai(t) for t in texts):
        out.append(flag("asked_if_ai", "they asked whether we're AI; only Julio answers that", urgent=True))
    elif any(AI.search(_without_contract_name(_plain(t), sol, title)) for t in texts):
        out.append(flag("inbound_ai_words", "their email mentions AI, a bot or automation"))
    return sorted(out, key=lambda f: not f["urgent"])


def _is_rfi(opp) -> bool:
    return bool(re.search(r"sources[\s-]sought|request\s+for\s+information|\brfi\b",
                          " ".join(x or "" for x in (opp.type, opp.base_type, opp.title)), re.I))


# ----------------------------------------- optional classifier (off by default) ---

def _load_classifier() -> Optional[Callable]:
    spec = (settings.send_classifier or "").strip()
    if not spec or spec.lower() in ("off", "0", "none"):
        return None
    mod, _, fn = spec.partition(":")
    f = getattr(importlib.import_module(mod), fn)
    if not callable(f):
        raise TypeError(f"{spec} is not a function")
    return f


def classifier_flags(d: dict, inbound_text: str = "") -> list[dict]:
    """Ask the optional classifier whether a draft is sensitive or unsure. It gets a copy
    of the draft plus `inbound_text`, and returns reasons (a string or a list of strings;
    None or empty = nothing to add). It can only add reasons: it never sees or clears the
    checks above. An error, an answer of another kind or a timeout goes to Julio."""
    unsure = [flag("classifier_unsure", "the extra check couldn't say whether it's safe to send")]
    try:
        fn = _load_classifier()
    except Exception:
        return unsure
    if fn is None:
        return []
    box: dict = {}

    def run() -> None:
        try:
            box["out"] = fn({**json.loads(json.dumps(d, default=str)), "inbound_text": inbound_text})
        except Exception as e:
            box["error"] = e
    t = threading.Thread(target=run, name="send-classifier", daemon=True)
    t.start()
    t.join(settings.send_classifier_timeout)
    if t.is_alive() or "out" not in box:
        return unsure
    got = box["out"]
    if got is None:
        return []
    if isinstance(got, str):
        got = [got] if got.strip() else []
    if not isinstance(got, (list, tuple)) or not all(isinstance(r, str) and r.strip() for r in got):
        return unsure
    return [flag("classifier", " ".join(r.split())[:200]) for r in got]


# ----------------------------------------------- section 1, for the lane ---

# Any dash used as punctuation: em dash, bar, or an en dash, figure dash, minus sign or
# hyphen standing between words. A range (8\u201317) and a compound word stay fine.
LANE_DASHES = re.compile(r"[\u2014\u2015\u2E3A\u2E3B\uFE58]|(?<!\d)\s*[\u2012\u2013\u2212]|[\u2012\u2013\u2212]\s*(?!\d)|"
                         r"\s-{1,3}\s|\w--+\w|&[mn]dash;")
_GREETING = re.compile(r"^\s*(?:hi|hello|hey|dear|good\s+(?:morning|afternoon|evening)|hola|buen[oa]s?\s+(?:d[ií]as?|tardes|noches)|"
                       r"estimad[oa]s?)\b(?:\b(?:mr|ms|mrs|dr|sr|sra)\.|[^,:!.\n])*(?:[,:!.\n]\s*|$)", re.I)
_ES = {"el", "la", "los", "las", "que", "de", "del", "por", "para", "con", "una", "un", "usted", "su", "nos", "muchas",
       "muy", "recibimos", "recibido", "correo", "favor", "es", "está", "esta", "se", "lo", "le", "y", "en", "hola", "buenos"}
_EN = {"the", "and", "you", "your", "for", "is", "are", "we", "of", "to", "it", "this", "that", "got", "have", "with",
       "in", "on", "our", "i", "hi", "hello", "thank", "email", "received"}


def _core(body: str) -> list[str]:
    """The body's non-empty lines without a typed signature block."""
    return [ln.strip() for ln in strip_signature(body).split("\n") if ln.strip()]


def is_spanish(body: str) -> bool:
    toks = re.findall(r"[a-záéíóúñü]+", _norm("\n".join(_core(body)[:-2] or _core(body))))
    es, en = sum(t in _ES for t in toks), sum(t in _EN for t in toks)
    return es >= 2 and es > en


def opening(body: str) -> str:
    """The first sentence after the greeting, letters and digits only, to compare openings."""
    lines = _core(body)
    if len(lines) >= 2 and lines[-1].lower() == "julio":
        lines = lines[:-2]
    text = _GREETING.sub("", _norm("\n".join(lines)), count=1).strip()
    first = re.split(r"(?<=[.!?])\s+|\n", text, maxsplit=1)[0] if text else ""
    return " ".join(re.findall(r"\w+", first))


def opening_used(conn, d: dict, dry_run: bool = False) -> bool:
    """Whether an email that already went out (or is on its way) opens the same way."""
    mine = opening(d.get("body") or "")
    states = ("queued", "sending", "sent") + (("dry_run",) if dry_run else ())
    q = select(contract_drafts.c.body).join(draft_sends, draft_sends.c.draft_id == contract_drafts.c.id).where(
        draft_sends.c.state.in_(states), contract_drafts.c.id != (d.get("id") or 0))
    if not dry_run:
        q = q.where(draft_sends.c.dry_run.is_(False))
    return any(opening(b or "") == mine for (b,) in conn.execute(q.distinct()))


def lane_style(conn, d: dict, dry_run: bool = False) -> list[dict]:
    """Section 1's checks for an email nobody reads before it goes."""
    out = []
    body = strip_signature(d.get("body") or "")
    if LANE_DASHES.search(f"{d.get('subject') or ''}\n{body}"):
        out.append(flag("style", "it uses a dash as punctuation (Julio never does; use a period or a comma)"))
    else:
        try:
            why = style_problem(d)
        except RuleError as e:
            why = str(e)
        if why:
            out.append(flag("style", why))
    lines = _core(d.get("body") or "")
    end = lines[-2:]
    if end != ["Thanks,", "Julio"] and not (end == ["Gracias,", "Julio"] and is_spanish(d.get("body") or "")):
        out.append(flag("sign_off", "it doesn't end with \"Thanks,\" and \"Julio\""))
    if not opening(d.get("body") or ""):
        out.append(flag("opening", "it has no opening line"))
    elif opening_used(conn, d, dry_run):
        out.append(flag("opening", "its opening line was already used in an earlier email"))
    return out


# ---------------------------------------------------------------- locks ---

def content_hash(d: dict, files: Optional[list[dict]] = None) -> str:
    """What an approval is locked to: recipients, subject, body, files, thread, contract.
    Any change gives a new hash, and an approval for the old one no longer counts."""
    payload = {
        "notice_id": d.get("notice_id"), "for_person": d.get("for_person"),
        "to": [a.strip().lower() for a in d.get("to_addrs") or []],
        "cc": [a.strip().lower() for a in d.get("cc_addrs") or []],
        "subject": d.get("subject") or "", "body": d.get("body") or "",
        "reply_to": d.get("reply_to_message_id") or "", "thread": d.get("gmail_thread_id") or "",
        "files": [[f["id"], f.get("sha256") or ""] for f in files or []],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
