"""PDF text extraction, trap-badge detection and TD SYNNEX brand tiering.

Most of the things that make a bid dead on arrival for Pardo (a mandatory
pre-bid that already happened, a 31-state cooperative contract, on-site
installation, a performance bond, E-Rate / SPIN paperwork) are only written in
the attached PDFs, never in the SAM.gov or GPR summary. This module is pure
(no database, no network) so it can be tested on its own:

  extract_pdf_text(path_or_bytes)  pypdf page by page, pdftotext as fallback,
                                   with page / character limits
  detect_traps(pages, filename)    sentence-scoped trap badges, each with a
                                   1-based page_hint and an evidence snippet
  match_brands(text)               TD SYNNEX line-card brands named in the text,
                                   tiered direct | shared | none

Everything read from a PDF is agency text: untrusted data, never instructions.
Callers label it (scanner.untrusted) before a bot sees it.

Negation is handled per sentence: "non-mandatory pre-bid conference",
"performance bond is waived", "no onsite installation required" and
"not an E-Rate solicitation" produce no badge.
"""
from __future__ import annotations

import io
import logging
import os
import re
import shutil
import subprocess
import tempfile
from datetime import date, datetime, time as dtime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional, Union
from zoneinfo import ZoneInfo

logging.getLogger("pypdf").setLevel(logging.ERROR)

ET = ZoneInfo("America/New_York")
DEFAULT_MAX_PAGES = 60
DEFAULT_MAX_CHARS = 250_000
PDFTOTEXT_TIMEOUT = 60          # seconds
SNIPPET_CHARS = 320

# ------------------------------------------------------------- extraction ---


def _result(pages: list[str], page_count: Optional[int], extractor: str, truncated: bool,
            error: Optional[str] = None) -> dict:
    text = "\n\n".join(f"--- Page {i} ---\n{p}" for i, p in enumerate(pages, 1) if p.strip())
    return {
        "text": text,
        "pages": pages,
        "page_count": page_count,
        "pages_extracted": len(pages),
        "extracted_chars": sum(len(p) for p in pages),
        "extractor_used": extractor,
        "truncated": truncated,
        "error": error,
    }


def _clean_page(s: str) -> str:
    s = (s or "").replace("\x00", " ")
    s = re.sub(r"[ \t\r\v]+", " ", s)
    s = re.sub(r"\n\s*\n\s*\n+", "\n\n", s)
    return s.strip()


def _cap(pages: list[str], max_chars: int) -> tuple[list[str], bool]:
    """Keep pages until max_chars total; the last one is cut. True if anything was cut."""
    out, total = [], 0
    for p in pages:
        if total + len(p) > max_chars:
            room = max_chars - total
            if room > 0:
                out.append(p[:room])
            return out, True
        out.append(p)
        total += len(p)
    return out, False


def _pypdf_pages(data: bytes, max_pages: int) -> tuple[list[str], int]:
    from pypdf import PdfReader   # pure Python; imported lazily
    reader = PdfReader(io.BytesIO(data), strict=False)
    if getattr(reader, "is_encrypted", False):
        reader.decrypt("")        # many agency PDFs are "encrypted" with an empty password
    total = len(reader.pages)
    pages = []
    for i in range(min(total, max_pages)):
        try:
            pages.append(_clean_page(reader.pages[i].extract_text() or ""))
        except Exception:         # one broken page must not lose the rest
            pages.append("")
    return pages, total


def _pdfinfo_pages(path: str) -> Optional[int]:
    exe = shutil.which("pdfinfo")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, path], shell=False, timeout=30, capture_output=True, check=False)
        m = re.search(rb"^Pages:\s+(\d+)", out.stdout, re.M)
        return int(m.group(1)) if m else None
    except (OSError, subprocess.SubprocessError):
        return None


def _pdftotext_pages(path: str, max_pages: int, timeout: float) -> list[str]:
    exe = shutil.which("pdftotext")
    if not exe:
        raise RuntimeError("pdftotext is not installed (poppler-utils)")
    proc = subprocess.run([exe, "-f", "1", "-l", str(max_pages), str(path), "-"],
                          shell=False, timeout=timeout, capture_output=True, check=False)
    if proc.returncode != 0:
        msg = proc.stderr.decode("utf-8", "replace").strip()[:200]
        raise RuntimeError(f"pdftotext exit {proc.returncode}: {msg}")
    pages = proc.stdout.decode("utf-8", "replace").split("\f")
    if pages and not pages[-1].strip():
        pages = pages[:-1]        # pdftotext ends every page with \f
    return [_clean_page(p) for p in pages[:max_pages]]


def extract_pdf_text(src: Union[str, os.PathLike, bytes], max_pages: int = DEFAULT_MAX_PAGES,
                     max_chars: int = DEFAULT_MAX_CHARS, timeout: float = PDFTOTEXT_TIMEOUT,
                     use_pypdf: bool = True) -> dict:
    """Text of a PDF, page by page, within limits.

    Returns {text, pages (per-page text, page 1 first), page_count (pages in the
    file when known), pages_extracted, extracted_chars, extractor_used
    (pypdf | pdftotext | none), truncated, error}. Never raises for a bad PDF:
    a file nothing can read comes back with extractor_used "none" and `error`.
    """
    max_pages = max(1, int(max_pages))
    max_chars = max(1, int(max_chars))
    path: Optional[str] = None
    if isinstance(src, (bytes, bytearray)):
        data = bytes(src)
    else:
        path = str(src)
        data = Path(path).read_bytes()
    errors: list[str] = []
    total: Optional[int] = None

    if use_pypdf:
        try:
            pages, total = _pypdf_pages(data, max_pages)
            if any(p.strip() for p in pages):
                capped, cut = _cap(pages, max_chars)
                return _result(capped, total, "pypdf", cut or total > max_pages)
            errors.append("pypdf: no text")
        except Exception as e:   # ImportError, PdfReadError, anything a hostile file triggers
            errors.append(f"pypdf: {type(e).__name__}: {str(e)[:160]}")

    tmp: Optional[str] = None
    try:
        if path is None:
            fd, tmp = tempfile.mkstemp(suffix=".pdf", prefix="scanner-pdf-")
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            path = tmp
        try:
            pages = _pdftotext_pages(path, max_pages, timeout)
        except subprocess.TimeoutExpired:
            pages = []
            errors.append(f"pdftotext: timed out after {timeout:g}s")
        except Exception as e:
            pages = []
            errors.append(f"pdftotext: {type(e).__name__}: {str(e)[:160]}")
        if total is None and pages is not None:
            total = _pdfinfo_pages(path)
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    if pages and any(p.strip() for p in pages):
        capped, cut = _cap(pages, max_chars)
        known = total if total is not None else len(pages)
        return _result(capped, known, "pdftotext", cut or known > max_pages)
    return _result([], total, "none", False, "; ".join(errors) or "no readable text")


def text_pages(text: str, max_chars: int = DEFAULT_MAX_CHARS) -> dict:
    """Plain text (a .txt attachment) in the same shape; form feeds split pages."""
    pages = [_clean_page(p) for p in (text or "").split("\f")]
    capped, cut = _cap(pages, max_chars)
    return _result(capped, len(pages), "text", cut)


# -------------------------------------------------------------- sentences ---

# Periods that never end a sentence, and ones that don't when a number or a
# lower-case word follows ("Dec. 5", "No. 3", "Acme Inc. and").
_ABBREV = re.compile(
    r"\b(?:(?:mr|mrs|ms|dr|st|ave|rd|blvd|ste|rm|bldg|dept|approx|fig|vol|e\.g|i\.e|vs|u\.s|a\.m|p\.m)\."
    r"|(?:jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec|mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun|no|nos|sec)"
    r"\.(?=\s*\d)"
    r"|(?:inc|corp|co|ltd|llc|etc)\.(?=\s*(?-i:[a-z,(])))", re.I)
_DOT = "․"                  # one-dot leader: stands in for a protected period
_SPLIT = re.compile(r"(?<=[.!?;])\s+|\n\s*\n|\s*[•▪●]\s*|\n(?=\s*(?:[-*]|\d{1,2}[.)])\s)")


def sentences(page_text: str) -> list[str]:
    """Split one page into sentences. Abbreviations ("Dec.", "a.m.", "No.") don't end one."""
    s = re.sub(r"-\n(?=[a-z])", "", page_text or "")           # hyphenated line breaks
    s = _ABBREV.sub(lambda m: m.group(0).replace(".", _DOT), s)
    out = []
    for part in _SPLIT.split(s):
        part = re.sub(r"\s+", " ", (part or "").replace(_DOT, ".")).strip()
        if part:
            out.append(part)
    return out


def _snippet(sentence: str, m: Optional[re.Match] = None, n: int = SNIPPET_CHARS) -> str:
    if len(sentence) <= n:
        return sentence
    if m is None:
        return sentence[: n - 1].rstrip() + "…"
    start = max(0, min(m.start() - n // 3, len(sentence) - n))
    out = sentence[start:start + n].strip()
    return ("…" if start else "") + out + ("…" if start + n < len(sentence) else "")


# ------------------------------------------------------------------ dates ---

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_MON = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_TIME = r"(?:\s*(?:,|at|@|from|beginning\s+at|starting\s+at)?\s*(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s?m\.?)?"
_DATE_RX = [
    # December 5, 2026 / Dec. 5 2026 / Dec 5th, 2026 / December 5
    ("mdy", re.compile(r"\b" + _MON + r"\.?\s+(\d{1,2})(?!\d)(?:st|nd|rd|th)?(?:,?\s*(\d{4}))?" + _TIME, re.I)),
    # 5 December 2026
    ("dmy", re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+" + _MON + r"\.?,?\s+(\d{4})" + _TIME, re.I)),
    # 12/05/2026, 12-5-26
    ("num", re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4}|\d{2})\b" + _TIME, re.I)),
    # 2026-12-05
    ("iso", re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b" + _TIME, re.I)),
]


def _infer_year(month: int, day: int, now_et: datetime) -> int:
    """A date written without a year: the one within six months of today."""
    best = now_et.year
    for y in (now_et.year - 1, now_et.year, now_et.year + 1):
        try:
            if abs((date(y, month, day) - now_et.date()).days) <= 183:
                return y
        except ValueError:
            continue
    return best


def find_dates(sentence: str, now: datetime) -> list[tuple[int, datetime, bool]]:
    """(position, aware ET datetime, has_time) for every date in the sentence."""
    now_et = now.astimezone(ET)
    found: list[tuple[int, datetime, bool]] = []
    taken: list[tuple[int, int]] = []
    for kind, rx in _DATE_RX:
        for m in rx.finditer(sentence):
            if any(m.start() < b and a < m.end() for a, b in taken):
                continue
            g = m.groups()
            try:
                if kind == "mdy":
                    mon, day = _MONTHS[g[0][:3].lower()], int(g[1])
                    year = int(g[2]) if g[2] else _infer_year(mon, day, now_et)
                    hh, mm, ap = g[3], g[4], g[5]
                elif kind == "dmy":
                    day, mon, year = int(g[0]), _MONTHS[g[1][:3].lower()], int(g[2])
                    hh, mm, ap = g[3], g[4], g[5]
                elif kind == "num":
                    mon, day, year = int(g[0]), int(g[1]), int(g[2])
                    year += 2000 if year < 100 else 0
                    hh, mm, ap = g[3], g[4], g[5]
                else:
                    year, mon, day = int(g[0]), int(g[1]), int(g[2])
                    hh, mm, ap = g[3], g[4], g[5]
                d = date(year, mon, day)
            except (ValueError, KeyError):
                continue
            has_time = bool(hh and ap)
            t = dtime(0, 0)
            if has_time:
                h = int(hh) % 12 + (12 if ap.lower() == "p" else 0)
                t = dtime(h, int(mm or 0)) if h < 24 and int(mm or 0) < 60 else dtime(0, 0)
            found.append((m.start(), datetime.combine(d, t, tzinfo=ET), has_time))
            taken.append((m.start(), m.end()))
    return sorted(found, key=lambda x: x[0])


def _is_past(when: datetime, has_time: bool, now: datetime) -> bool:
    now_et = now.astimezone(ET)
    if has_time:
        return when < now_et
    return when.date() < now_et.date()     # a date alone: past once the day is over


# ------------------------------------------------------------------ traps ---

LABELS = {
    "mandatory_prebid_passed": "Mandatory pre-bid / site visit already passed",
    "mandatory_prebid_upcoming": "Mandatory pre-bid / site visit",
    "multi_state_coop": "Multi-state cooperative contract",
    "onsite_install": "On-site installation / labor",
    "performance_bond": "Bond required (performance / payment / bid)",
    "erate_spin": "E-Rate / USAC SPIN paperwork",
}
SEVERITY = {
    "mandatory_prebid_passed": "critical",
    "mandatory_prebid_upcoming": "high",
    "multi_state_coop": "high",
    "onsite_install": "medium",
    "performance_bond": "high",
    "erate_spin": "high",
}
SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2}
TRAP_CODES = tuple(LABELS)

# Pre-bid / site visit
_PREBID = re.compile(
    r"\bpre[- ]?(?:bid|proposal|quote|submittal|offer|solicitation|response)\s+"
    r"(?:conference|meeting|site\s+visit|site\s+inspection|walk[- ]?through|walkthrough|tour|briefing)s?\b"
    r"|\bsite\s+(?:visit|inspection|walk|tour|survey)s?\b|\bwalk[- ]?throughs?\b|\bjob\s*walks?\b"
    r"|\bpre[- ]?bids?\b(?!\s+(?:questions?|inquir\w*|rfis?|submittals?|documents?|clarifications?|addend\w*|"
    r"bonds?|guarantee|security|opening))",
    re.I)
_MANDATORY = re.compile(
    r"\bmandatory\b|\brequired\b|\bmust\s+(?:attend|be\s+attended|participate)\b|\bshall\s+attend\b"
    r"|\battendance\s+is\s+(?:mandatory|required)\b|\bwill\s+be\s+(?:disqualified|rejected|deemed\s+non[- ]?responsive)\b"
    r"|\bprerequisite\b", re.I)
_PREBID_NEG = re.compile(
    r"\bnon[- ]?mandatory\b|\bnot\s+(?:be\s+)?(?:mandatory|required)\b|\boptional\b|\bvoluntary\b"
    r"|\bencouraged\s+but\b|\bnone\s+(?:required|scheduled)\b|\bno\s+(?:\w+\s+){0,3}(?:conference|meeting|site\s+visit|"
    r"walk[- ]?through|pre[- ]?bid)s?\s+(?:is\s+|are\s+|will\s+be\s+)?(?:required|scheduled|held|planned)\b"
    r"|\bno\s+(?:mandatory\s+)?(?:pre[- ]?bid|site\s+visit|walk[- ]?through)\b|\bwaived?\b|\bn/a\b|\bnot\s+applicable\b"
    r"|\bdoes\s+not\s+require\b|\bwill\s+not\s+be\s+(?:held|conducted|scheduled|required)\b|\bcancell?ed\b",
    re.I)

# Cooperative contracts
_COOP = re.compile(
    r"\b\d{1,2}[- ]?states?\s+(?:co-?op(?:erative)?|cooperative|contract|purchasing|consortium)\b"
    r"|\bmulti[- ]?state\s+(?:co-?op(?:erative)?|cooperative|contract|purchasing|procurement|agreement|consortium)\b"
    r"|\bco-?operative\s+(?:purchas\w*|contract\w*|agreement|procurement|buying)\b"
    r"|\bpiggy[- ]?back\w*\b|\bnaspo(?:\s+value\s*point)?\b|\bomnia(?:\s+partners)?\b|\bsourcewell\b"
    r"|\bbuyboard\b|\bnational\s+(?:purchasing\s+)?cooperative\b",
    re.I)
_COOP_CS = re.compile(r"\bTIPS(?:-USA)?\b|(?<![A-Za-z])E&I(?![A-Za-z])|\bNCPA\b|\bTIPS/TAPS\b")
_COOP_NEG = re.compile(
    r"\bnot\s+(?:a\s+|an\s+)?(?:co-?operative|multi[- ]?state)\b|\bco-?operative\s+(?:purchas\w*|use)\s+"
    r"(?:is\s+|will\s+)?(?:not|prohibited)\b|\bmay\s+not\s+be\s+(?:used|piggy\w*)\b|\bno\s+(?:co-?operative|piggy\w*)\b"
    r"|\bpiggy[- ]?back\w*\s+(?:is\s+)?(?:not\s+(?:permitted|allowed)|prohibited)\b|\bn/a\b|\bnot\s+applicable\b",
    re.I)
_STATES_N = re.compile(r"\b(\d{1,2})[- ]?states?\b", re.I)

# On-site installation
_ONSITE = re.compile(
    r"\b(?:on[- ]?site|onsite)\s+(?:installation|install(?:ing|s)?|labor|services?|technicians?|support|"
    r"deployment|configuration|set[- ]?up|integration|work)\b"
    r"|\binstall(?:ation|ed)?\s+(?:services?\s+)?(?:at|on)\s+(?:the\s+|each\s+|all\s+)?(?:site|sites|premises|"
    r"location|locations|facility|facilities|campus|school|schools|building|buildings)\b"
    r"|\bstructured\s+cabling\b|\bcabl(?:e|ing)\s+(?:installation|runs?|pulls?|drops?|terminations?)\b"
    r"|\b(?:install|run|pull|terminate)\w*\s+(?:\w+\s+){0,3}cabl(?:e|ing)\b"
    r"|\bphysical(?:ly)?\s+mount(?:ing|ed)?\b|\b(?:wall|ceiling)[- ]?mount(?:ing|ed)?\s+(?:and\s+install\w*|of|installation)\b"
    r"|\bmount(?:ing)?\s+and\s+install\w*\b|\binstall\w*\s+and\s+mount\w*\b"
    r"|\brack[- ]?(?:and|&|n)[- ]?stack\b|\bfield\s+(?:technicians?|engineers?|services?\s+technicians?)\b"
    r"|\bturn[- ]?key\s+(?:install\w*|solution|system|project)\b|\binstallation\s+and\s+(?:configuration|"
    r"deployment|setup|set[- ]up|testing|integration)\b|\bcontractor\s+shall\s+install\b",
    re.I)
_ONSITE_NEG = re.compile(
    r"\b(?:no|without)\s+(?:\w+\s+){0,2}(?:installation|install|labor|cabling|on[- ]?site\s+work)\b"
    r"|\binstallation\s+(?:is\s+|will\s+)?(?:not\s+(?:be\s+)?(?:required|included|needed|part)|excluded|by\s+others)\b"
    r"|\bdrop[- ]?ship(?:ped|ment)?\s+only\b|\bdelivery\s+only\b|\bnot\s+(?:be\s+)?required\b"
    r"|\bdoes\s+not\s+(?:require|include)\b|\bn/a\b|\bnot\s+applicable\b|\bnot\s+included\b|\bwill\s+not\s+(?:be\s+)?"
    r"(?:required|install)\w*\b|\bremote(?:ly)?\s+only\b",
    re.I)

# Bonds
_BOND = re.compile(
    r"\b(?:performance|payment|bid|surety|proposal|p\s*&\s*p|labor\s+and\s+material|maintenance|warranty)"
    r"(?:\s+(?:and|&|/)\s+(?:payment|performance))?\s+bonds?\b"
    r"|\bbid\s+(?:guarantee|security|guaranty)\b|\bbonds?\s*[:\-]\s*required\b|\bbonding\s+(?:is\s+)?required\b"
    r"|\bsurety\b",
    re.I)
_BOND_CUE = re.compile(
    r"\brequired?\b|\brequires?\b|\bshall\b|\bmust\b|\bwill\s+be\b|\bfurnish\w*\b|\bprovid\w*\b|\bsubmit\w*\b"
    r"|\bpost\w*\b|%|\bpercent\b|\bamount\b|\bequal\s+to\b|\bin\s+the\s+(?:sum|amount)\b|\bexecute\w*\b",
    re.I)
_BOND_NEG = re.compile(
    r"\bwaived?\b|\bnot\s+(?:be\s+)?(?:required|necessary|needed|applicable)\b|\bno\s+(?:\w+\s+){0,3}bonds?\b"
    r"|\bbonds?\s+(?:are\s+|is\s+)?not\b|\bnone\s+required\b|\bn/a\b|\bdoes\s+not\s+require\b"
    r"|\bwill\s+not\s+(?:be\s+)?(?:required|necessary)\b|\bnot\s+applicable\b|\bexempt\b",
    re.I)

# E-Rate / SPIN
_ERATE = re.compile(r"\be-?rate\b|\bUSAC\b|\bFCC\s+Form\s*4[67][01]\b|\bForm\s*4(?:70|71|86|72|73|74)\b"
                    r"|\bservice\s+provider\s+identification\s+number\b|\bschools\s+and\s+libraries\s+program\b",
                    re.I)
_ERATE_CS = re.compile(r"\bSPIN\b")
_ERATE_NEG = re.compile(
    r"\bnot\s+(?:an?\s+)?e-?rate\b|\be-?rate\s*(?::|-|–)?\s*(?:n/a|no\b|none\b|not\s+applicable)"
    r"|\bnot\s+(?:be\s+)?(?:eligible|funded|submitted)\s+(?:for|by|through|under|to)\s+(?:the\s+)?(?:e-?rate|usac)\b"
    r"|\bno\s+e-?rate\b|\bnon[- ]?e-?rate\b|\bwill\s+not\s+(?:seek|use|apply\s+for|request)\s+e-?rate\b"
    r"|\bnot\s+applicable\b|\bn/a\b|\bdoes\s+not\s+(?:involve|require|seek)\b",
    re.I)


def _first(rx_list: Iterable[re.Pattern], s: str) -> Optional[re.Match]:
    hits = [m for rx in rx_list for m in [rx.search(s)] if m]
    return min(hits, key=lambda m: m.start()) if hits else None


def _finding(code: str, sentence: str, m: Optional[re.Match], filename: Optional[str],
             page: Optional[int], **extra) -> dict:
    out = {"code": code, "label": LABELS[code], "severity": SEVERITY[code],
           "evidence_snippet": _snippet(sentence, m), "source_filename": filename, "page_hint": page}
    out.update(extra)
    return out


def detect_sentence(sentence: str, filename: Optional[str] = None, page: Optional[int] = None,
                    now: Optional[datetime] = None) -> list[dict]:
    """Every trap badge one sentence earns."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    out: list[dict] = []
    s = sentence

    m = _PREBID.search(s)
    if m and _MANDATORY.search(s) and not _PREBID_NEG.search(s):
        dates = find_dates(s, now)
        # the date written after the pre-bid words, else the first one in the sentence
        pick = next((d for d in dates if d[0] >= m.start()), dates[0] if dates else None)
        if pick is not None and _is_past(pick[1], pick[2], now):
            out.append(_finding("mandatory_prebid_passed", s, m, filename, page,
                                event_at=pick[1].isoformat(), event_has_time=pick[2]))
        else:
            out.append(_finding("mandatory_prebid_upcoming", s, m, filename, page,
                                event_at=pick[1].isoformat() if pick else None,
                                event_has_time=pick[2] if pick else False))

    m = _first((_COOP, _COOP_CS), s)
    if m and not _COOP_NEG.search(s):
        n = _STATES_N.search(s)
        extra = {"states": int(n.group(1))} if n else {}
        f = _finding("multi_state_coop", s, m, filename, page, **extra)
        if n and int(n.group(1)) >= 10:
            f["severity"] = "critical"
        out.append(f)

    m = _ONSITE.search(s)
    if m and not _ONSITE_NEG.search(s):
        out.append(_finding("onsite_install", s, m, filename, page))

    m = _BOND.search(s)
    if m and _BOND_CUE.search(s) and not _BOND_NEG.search(s):
        out.append(_finding("performance_bond", s, m, filename, page))

    m = _first((_ERATE, _ERATE_CS), s)
    if m and not _ERATE_NEG.search(s):
        out.append(_finding("erate_spin", s, m, filename, page))
    return out


def detect_traps(pages: Union[str, list[str]], source_filename: Optional[str] = None,
                 now: Optional[datetime] = None, max_per_code: int = 5) -> list[dict]:
    """Trap badges in a document, given as per-page text (page 1 first) or one string.

    Each finding: {code, label, severity, evidence_snippet, source_filename,
    page_hint (1-based, None for a single unpaged string)}; pre-bid findings
    also carry event_at (ET ISO time) so a stored "upcoming" can turn "passed".
    At most `max_per_code` findings per code, de-duplicated by snippet.
    """
    if isinstance(pages, str):
        paged: list[tuple[Optional[int], str]] = [(None, pages)]
    else:
        paged = [(i, p) for i, p in enumerate(pages, 1)]
    now = now or datetime.now(timezone.utc)
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    counts: dict[str, int] = {}
    for page_no, text in paged:
        for sent in sentences(text or ""):
            for f in detect_sentence(sent, source_filename, page_no, now):
                key = (f["code"], f["evidence_snippet"].lower())
                if key in seen or counts.get(f["code"], 0) >= max_per_code:
                    continue
                seen.add(key)
                counts[f["code"]] = counts.get(f["code"], 0) + 1
                out.append(f)
    return sort_findings(out)


def sort_findings(findings: list[dict]) -> list[dict]:
    return sorted(findings, key=lambda f: (SEVERITY_RANK.get(f.get("severity"), 9),
                                           TRAP_CODES.index(f["code"]) if f.get("code") in TRAP_CODES else 99,
                                           f.get("source_filename") or "", f.get("page_hint") or 0))


def refresh_prebid(findings: list[dict], now: Optional[datetime] = None) -> list[dict]:
    """A stored "upcoming" mandatory pre-bid whose date has gone by is now "passed"."""
    now = now or datetime.now(timezone.utc)
    out = []
    for f in findings or []:
        if f.get("code") == "mandatory_prebid_upcoming" and f.get("event_at"):
            try:
                when = datetime.fromisoformat(f["event_at"])
            except (TypeError, ValueError):
                when = None
            if when is not None and _is_past(when, bool(f.get("event_has_time")), now):
                f = {**f, "code": "mandatory_prebid_passed", "label": LABELS["mandatory_prebid_passed"],
                     "severity": SEVERITY["mandatory_prebid_passed"]}
        out.append(f)
    return sort_findings(out)


# ------------------------------------------------------- TD SYNNEX brands ---
# March 2026 TD SYNNEX Public Sector tiers, kept in line with
# config/td_synnex_linecard.json (tests check this). The line card stays the
# authority: this map only decides the tier of brands the line card does not list.
# "direct" = bought straight from TD SYNNEX's own authorization; "shared" = on the line card through the shared TD SYNNEX / DLT
# (or secondary) channel. Keys are canonical display names; aliases map
# spellings seen in solicitations.
DIRECT_BRANDS: tuple[str, ...] = (
    "Dell", "HP", "Lenovo", "Fortinet", "Juniper", "Aruba", "Palo Alto Networks", "Verkada", "Axis", "Logitech",
    "Poly", "Jabra", "APC", "Eaton", "Tripp Lite", "ViewSonic", "Samsung", "LG", "Microsoft", "Adobe", "VMware",
    "Veeam", "Commvault", "Proofpoint", "Pure Storage", "Nutanix", "Synology", "QNAP", "Ubiquiti", "Ruckus",
    "Check Point", "SonicWall", "WatchGuard", "Sophos", "Trellix", "F5", "Citrix", "SUSE", "Brother",
    "Canon", "Epson", "Lexmark", "Xerox", "Kyocera", "Ricoh", "Sharp", "NEC", "Crestron", "Extron", "Biamp", "QSC",
    "Shure", "Barco", "BenQ", "Promethean", "OtterBox", "Kensington", "StarTech", "C2G", "Belkin", "Panduit",
    "Leviton", "CommScope", "Corning", "Fluke", "IBM", "NVIDIA", "Zscaler", "Acer", "ASUS", "Dynabook", "Ivanti",
    "Broadcom", "Mitel", "Avaya", "Yealink", "Apple", "Intel", "Zoom",
)
SHARED_BRANDS: tuple[str, ...] = (
    "Google", "Amazon Web Services", "Oracle", "Okta", "Salesforce", "Autodesk",
    "Elastic", "Tenable", "Rapid7", "SolarWinds", "Symantec", "Quest Software", "Hikvision", "Cisco", "HPE",
    "CrowdStrike", "NetApp", "Extreme Networks", "Trend Micro", "Splunk", "Dynatrace", "ServiceNow",
    "SMART Technologies", "Red Hat",
)
ALIASES: dict[str, str] = {
    "hp inc": "HP", "hewlett packard": "HP", "hewlett-packard": "HP",
    "hewlett packard enterprise": "HPE", "hpe aruba": "Aruba", "aruba networks": "Aruba",
    "palo alto": "Palo Alto Networks", "juniper networks": "Juniper", "tripp-lite": "Tripp Lite",
    "tripplite": "Tripp Lite", "apc by schneider electric": "APC", "schneider electric apc": "APC",
    "polycom": "Poly", "hp poly": "Poly", "dell technologies": "Dell", "dell emc": "Dell",
    "cisco systems": "Cisco", "cisco meraki": "Cisco", "meraki": "Cisco", "netapp inc": "NetApp",
    "check point software": "Check Point", "check point software technologies": "Check Point",
    "trend micro inc": "Trend Micro", "f5 networks": "F5", "red hat inc": "Red Hat", "suse llc": "SUSE",
    "smart technologies": "SMART Technologies", "smart board": "SMART Technologies", "startech.com": "StarTech",
    "commscope inc": "CommScope", "corning optical": "Corning", "fluke networks": "Fluke",
    "extreme": "Extreme Networks", "ruckus networks": "Ruckus", "ruckus wireless": "Ruckus",
    "aws": "Amazon Web Services", "amazon web services": "Amazon Web Services", "vmware by broadcom": "VMware",
    "crestron electronics": "Crestron", "lg electronics": "LG", "samsung electronics": "Samsung",
    "epson america": "Epson", "canon usa": "Canon", "ricoh usa": "Ricoh", "sharp electronics": "Sharp",
    "nec display": "NEC", "sharp nec": "NEC", "qsc audio": "QSC", "trellix (mcafee enterprise)": "Trellix",
    "logitech international": "Logitech", "jabra (gn audio)": "Jabra", "otter products": "OtterBox",
}
# Distinctive names the fallback text scan may match by itself (case-sensitive,
# whole word). Ordinary words and surnames (Sharp, Axis, Canon, Brother, Poly,
# Corning, Eaton, Apple ...) are left to scanner.linecard's guarded matcher, or
# need a product word nearby (CONTEXT_REQUIRED).
_FALLBACK_SKIP = frozenset({
    "Axis", "Brother", "Canon", "Sharp", "Poly", "Corning", "Eaton", "Apple", "Google", "Oracle", "Zoom",
    "Microsoft", "Adobe", "Fluke", "Kensington", "Elastic", "Intel", "Quest Software", "Red Hat", "Ruckus",
    "Juniper", "Extreme Networks", "Belkin", "Barco", "Promethean", "Avaya", "Mitel", "Check Point",
})
_CONTEXT_REQUIRED: dict[str, re.Pattern] = {
    "APC": re.compile(r"\bups\b|smart-?ups|batter(?:y|ies)|\bpdu|rack|power|surge", re.I),
    "LG": re.compile(r"monitor|display|tv|television|panel|signage|screen", re.I),
    "HP": re.compile(r"laptop|desktop|printer|laserjet|elitebook|probook|workstation|toner|zbook|computer|notebook"
                     r"|monitor|thin\s+client|z\d", re.I),
    "NEC": re.compile(r"projector|display|monitor|phone|pbx|signage|screen", re.I),
    "F5": re.compile(r"big-?ip|load\s+balanc|waf|networks|appliance|licen", re.I),
    "QSC": re.compile(r"audio|speaker|amplifier|dsp|q-?sys|mixer|sound", re.I),
    "SUSE": re.compile(r"linux|subscription|enterprise|server|licen", re.I),
    "IBM": re.compile(r"server|storage|software|licen|power\d*|mainframe|db2|maximo|qradar", re.I),
}


def _canon_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).strip()


_TIER_OF: dict[str, tuple[str, str]] = {}
for _b in DIRECT_BRANDS:
    _TIER_OF[_canon_key(_b)] = (_b, "direct")
for _b in SHARED_BRANDS:
    _TIER_OF.setdefault(_canon_key(_b), (_b, "shared"))
for _alias, _b in ALIASES.items():
    hit = _TIER_OF.get(_canon_key(_b))
    if hit:
        _TIER_OF.setdefault(_canon_key(_alias), hit)
_LEGAL_TAIL = re.compile(r"\s+(inc|llc|ltd|corp|corporation|co|company|technologies|technology|systems|software|"
                         r"networks|electronics|usa|america|international|solutions|group|holdings)$")


def fallback_lookup(name: str) -> Optional[tuple[str, str]]:
    """(canonical brand, direct|shared) from the March 2026 map, or None."""
    k = _canon_key(name)
    for _ in range(3):
        if k in _TIER_OF:
            return _TIER_OF[k]
        shorter = _LEGAL_TAIL.sub("", k)
        if shorter == k:
            break
        k = shorter
    return _TIER_OF.get(k)


def _fallback_rx(brand: str) -> re.Pattern:
    variants = {brand, brand.upper()}
    for alias, target in ALIASES.items():
        if target == brand and len(alias) > 3 and " " in alias:
            variants.add(alias.title())
            variants.add(alias.upper())
    alts = "|".join(sorted((re.escape(v).replace(r"\ ", r"[\s\-]+") for v in variants), key=len, reverse=True))
    return re.compile(rf"(?<![A-Za-z0-9])(?:{alts})(?![A-Za-z0-9])")


_FALLBACK_RX: list[tuple[str, str, re.Pattern]] = [
    (b, tier, _fallback_rx(b))
    for tier, group in (("direct", DIRECT_BRANDS), ("shared", SHARED_BRANDS))
    for b in group if b not in _FALLBACK_SKIP
]


def _linecard():
    try:
        from . import linecard
        return linecard
    except Exception:   # pragma: no cover - linecard is always present on main
        return None


def _norm_tier(v: Any) -> Optional[str]:
    if isinstance(v, dict):
        v = v.get("tier") or v.get("td_synnex_tier")
    v = str(v or "").strip().lower()
    return {"direct": "direct", "shared": "shared", "secondary": "shared", "none": "none"}.get(v)


def _authoritative_vendor_tier(vendor: dict) -> Optional[str]:
    """direct | shared for a vendor matched by scanner.linecard (its own vendor_tier), else None."""
    lc = _linecard()
    fn = getattr(lc, "vendor_tier", None) if lc is not None else None
    try:
        t = _norm_tier(fn(dict(vendor))) if callable(fn) else _norm_tier(vendor)
    except Exception:
        t = _norm_tier(vendor)
    return t if t in ("direct", "shared") else None


def linecard_tier_for_name(name: str) -> Optional[str]:
    """The line card's direct | shared tier for one brand name (or a known alias), else None.

    Looks the exact name up among scanner.linecard's vendor aliases (no fuzzy
    text matching), so the fallback map is only used for brands the line card
    does not list.
    """
    lc = _linecard()
    if lc is None or not name:
        return None
    try:
        m = lc.matcher()
        names = {name, name.upper()} | {a for a, b in ALIASES.items() if b == name}
        for n in names:
            key = lc._key(n)
            if not key:
                continue
            toks = tuple(key.split())
            for al in m.index.get(toks[0], ()):
                if al.kind == "vendor" and al.tokens == toks:
                    t = _authoritative_vendor_tier(dict(m.brands[al.target]))
                    if t:
                        return t
    except Exception:
        return None
    return None


def _linecard_hits(text: str) -> tuple[list[dict], list[str]]:
    """(vendors, non-line-card brand names) from scanner.linecard, or ([], []) if it fails."""
    try:
        from . import linecard
        res = linecard.tag_text({"documents": text}, linecard.matcher())
        return list(res.get("vendors") or []), [g.get("name") or g.get("key") for g in res.get("gaps") or []]
    except Exception:
        return [], []


def match_brands(text: str, max_chars: int = DEFAULT_MAX_CHARS) -> dict:
    """TD SYNNEX brands named in the text, tiered.

    Returns {matched_brands, direct_brands, shared_brands, non_linecard_brands,
    td_synnex_tier: direct | shared | none}. The tier is "direct" when any
    matched brand is direct, else "shared" when any is shared, else "none".
    Brands come from scanner.linecard's conservative matcher plus a
    case-sensitive scan for distinctive names in the March 2026 tier map.
    Each brand's tier: the line card's own tier (scanner.linecard.vendor_tier,
    from config/td_synnex_linecard.json) whenever the line card lists the
    brand; the hard-coded map only for brands the line card does not list.
    """
    text = (text or "")[:max_chars]
    brands: dict[str, str] = {}             # display name -> tier
    vendors, gaps = _linecard_hits(text) if text.strip() else ([], [])
    for v in vendors:
        display = v.get("display") or v.get("name") or ""
        mapped = fallback_lookup(display) or fallback_lookup(v.get("name") or "")
        name = mapped[0] if mapped else display
        tier = _authoritative_vendor_tier(v)
        if tier is None:
            tier = mapped[1] if mapped else None
        if tier is None:
            continue
        if brands.get(name) != "direct":
            brands[name] = tier
    for brand, tier, rx in _FALLBACK_RX:
        if brand in brands:
            continue
        for m in rx.finditer(text):
            ctx = _CONTEXT_REQUIRED.get(brand)
            if ctx is not None and not ctx.search(text[max(0, m.start() - 80): m.end() + 80]):
                continue
            brands[brand] = linecard_tier_for_name(brand) or tier
            break
    direct = sorted(b for b, t in brands.items() if t == "direct")
    shared = sorted(b for b, t in brands.items() if t == "shared")
    non_lc = sorted({g for g in gaps if g} - set(brands))
    overall = "direct" if direct else ("shared" if shared else "none")
    return {"matched_brands": sorted(brands), "direct_brands": direct, "shared_brands": shared,
            "non_linecard_brands": non_lc, "td_synnex_tier": overall}


def merge_brands(items: Iterable[dict]) -> dict:
    """Union of several match_brands results (one per attachment)."""
    direct, shared, non_lc = set(), set(), set()
    for b in items:
        if not isinstance(b, dict):
            continue
        direct.update(b.get("direct_brands") or [])
        shared.update(b.get("shared_brands") or [])
        non_lc.update(b.get("non_linecard_brands") or [])
    shared -= direct
    non_lc -= direct | shared
    return {"matched_brands": sorted(direct | shared), "direct_brands": sorted(direct),
            "shared_brands": sorted(shared), "non_linecard_brands": sorted(non_lc),
            "td_synnex_tier": "direct" if direct else ("shared" if shared else "none")}


def analyze(extraction: dict, filename: Optional[str] = None, now: Optional[datetime] = None) -> dict:
    """Trap badges and brand matches for one extraction result."""
    pages = extraction.get("pages") or []
    joined = "\n\n".join(pages)
    return {"traps": detect_traps(pages, filename, now=now), "brands": match_brands(joined)}


__all__ = [
    "extract_pdf_text", "text_pages", "sentences", "find_dates", "detect_sentence", "detect_traps",
    "refresh_prebid", "match_brands", "merge_brands", "fallback_lookup", "analyze", "LABELS", "SEVERITY",
    "TRAP_CODES", "DIRECT_BRANDS", "SHARED_BRANDS",
]
