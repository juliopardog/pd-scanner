"""The ready check for contract drafts, and what an approval is locked to (Dec 30).

A bot marks a draft `ready` only when it passes these. The same check runs again
when Julio (or Geoffrey) approves it and right before the scanner sends it, so a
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

Nothing here sends anything. scanner/send_approve.py and scanner/send_worker.py use it.
"""
from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

import yaml
from sqlalchemy import select

from .config import settings
from .db import action_files, action_items, distributor_quotes, opportunities, outreach_contacts

RULES = 1                      # bump when the checks below change meaning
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
