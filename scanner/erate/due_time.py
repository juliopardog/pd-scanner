"""The proposal due time an applicant wrote in a Form 470's restrictions text.

USAC has no field for it, so some applicants state it in their own words:
"Questions must be submitted no later than October 20, 2026, 10:00 AM ET and
proposals no later than November 20, 2026, 10:00 AM ET."

`due_time_line` quotes those words for the lead description. It never makes a date
and nothing here is stored as a deadline. When the text isn't clearly about
proposals (questions, walkthroughs, bid openings, office hours), it gives nothing:
the full text is in the description anyway. Pure functions.
"""
from __future__ import annotations

import re
from typing import Optional

_ZONE = (r"(?:[ecmp][sd]?t|ak[sd]?t|hs?t|eastern|central|mountain|pacific|arizona|alaska|hawaii|local|prevailing)\b"
         r"(?:\s+(?:standard|daylight|prevailing|local))?(?:\s+time\b)?")
_TIME = (r"(?:(?:1[0-2]|0?[1-9])(?::[0-5]\d)?\s*[ap](?:\.\s?m\b\.?|m\b)"      # 2pm, 4:00PM, 10:00 a.m.
         r"|(?:12(?::00)?\s*)?\b(?:noon|midnight)\b"
         r"|(?:[01]?\d|2[0-3]):[0-5]\d\b)"                                     # 14:00, 2:00 EST
         rf"(?:\s*\(?{_ZONE}(?:\s*/\s*{_ZONE})?\)?)?")
_DATE = (r"(?:(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?\b(?:,?\s+\d{4}\b)?"
         r"|\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?\b)")
_WHEN = re.compile(rf"(?<![\w:/.-])(?:(?P<date>{_DATE})|(?P<time>{_TIME}))", re.I)
_RANGE = re.compile(r"\s*(?:-|–|—|to|and|until|till|through)\s*", re.I)
_DATE_AFTER = re.compile(rf"\s*,?\s*(?:on\s+)?(?:(?:mon|tues|wednes|thurs|fri|satur|sun)day,?\s+)?{_DATE}", re.I)
_SENTENCE_END = re.compile(r"[.;!?]\s+(?=\W*[A-Z0-9])")

_PROPOSAL = r"(?:proposals?|bids?|responses?|submissions?|submittals?|quotes?|quotations?|offers?)"
# Nouns whose time isn't the proposal due time. "Bid questions" and "pre-bid meeting" belong here.
_OTHER = (rf"(?:(?:pre-?\s?)?(?:{_PROPOSAL}|vendor)[\s-]+)?"
          r"(?:questions?(?:\s+(?:submissions?|responses?))?|inquir(?:y|ies)|q\s?(?:&|/|and)\s?a|clarifications?|rfis?"
          r"|walk-?\s?throughs?|site\s+(?:visits?|surveys?|inspections?)|tours?"
          r"|conferences?(?!\s+room)|meetings?(?!\s+(?:the|all|our|these)\b)|opened|openings?"
          r"|(?:office|business|school|working|normal)\s+hours|office\s+(?:closes|is\s+open)"
          r"|addend(?:um|a)|interviews?|presentations?|award(?:s|ed)?|performed|work\s+(?:must|shall|will|may)"
          r"|(?:will|shall)\s+be\s+(?:posted|answered))")
_NOUN = re.compile(rf"\b(?:(?P<other>{_OTHER})|(?P<proposal>{_PROPOSAL}))\b", re.I)
# "questions about the bid", "a tour for submitting bids": the proposal is not what is due.
_OBJECT = re.compile(r"\b(?:about|regarding|concerning|relat(?:ed|ing)\s+to|pertaining\s+to|on|for|of|to|with|in|from)"
                     r"(?:\s+(?:the|this|these|any|all|our|your|an?|submitting|\w+ing))*\s*$", re.I)
_CUE = re.compile(r"\b(?:due|deadline|later\s+than|by|before|until|prior\s+to|receiv\w*|submit\w*|accept\w*"
                  r"|after|clos(?:e[sd]?|ing)|deliver\w*)\b|:", re.I)
# With no noun at all, only these words make it the bid's deadline ("Due date: ... 2:00 PM").
_BARE_DUE = re.compile(r"\b(?:due\b(?!\s+to\b)|deadline\b|closing\b)", re.I)
_LABEL_AFTER = re.compile(r"\s*(?:for|is\s+the)\b", re.I)
_MAX_QUOTE = 240


def _subject(clause: str) -> tuple[Optional[str], int]:
    """What a clause is about: ("proposal" | "other" | None, where its words start)."""
    other = False
    found: tuple[Optional[str], int] = (None, 0)
    for m in _NOUN.finditer(clause):
        if m["other"]:
            other, found = True, ("other", 0)
        elif not other and found[0] is None:
            found = ("proposal", 0)
        elif other and not _OBJECT.search(clause[:m.start()]):
            other, found = False, ("proposal", m.start())
    return found


def _quote(text: str, start: int, end: int) -> str:
    words = re.sub(r"^(?:[\s,;:.)•*–—-]|(?:and|but|while)\b)+", "", text[start:end], flags=re.I).rstrip(" ,;")
    words = words if re.search(r"[ap]\.\s?m\.$", words, re.I) else words.rstrip(".")
    return words if len(words) <= _MAX_QUOTE else "..." + words[-_MAX_QUOTE:].split(" ", 1)[-1]


def find_due_time(restrictions: Optional[str]) -> Optional[tuple[str, str]]:
    """(time as written, the words that state it) for proposals, or None."""
    text = re.sub(r"\s+", " ", restrictions or "").strip()
    whens = list(_WHEN.finditer(text))
    in_range = set()                                        # "8:00 AM - 4:00 PM" is opening hours
    for i, (a, b) in enumerate(zip(whens, whens[1:])):
        if a["time"] and b["time"] and _RANGE.fullmatch(text, a.end(), b.start()):
            in_range |= {i, i + 1}

    candidates: list[tuple[str, str]] = []
    role: Optional[str] = None
    start = pos = 0
    for i, when in enumerate(whens):
        ends = list(_SENTENCE_END.finditer(text, pos, when.start()))
        before = role
        if ends:                                            # a new sentence starts afresh
            before = _subject(text[pos:ends[-1].start()])[0] or role
            role, pos = None, ends[-1].end()
        clause = text[pos:when.start()]
        about, offset = _subject(clause)
        if about:
            role, start = about, pos + offset
        elif role is None and before != "other" and _BARE_DUE.search(clause):
            role, start = "proposal", pos

        here, here_start, end = role, start, when.end()
        if when["time"] and (day := _DATE_AFTER.match(text, end)):      # "2:00 PM EST on October 20, 2026"
            end = day.end()
        nxt = next((w.start() for w in whens[i + 1:] if w.start() >= end), len(text))
        stop = _SENTENCE_END.search(text, end, nxt)
        tail_end = stop.start() if stop else nxt
        tail = text[end:tail_end]
        if (label := _LABEL_AFTER.match(tail)) or role is None:
            after = _subject(tail[label.end():] if label else tail)[0]
            if after and (label or _CUE.search(clause + tail)):  # "2:00 PM for bids", "By 2:00 PM, bids must"
                here, here_start, end = after, when.start() if label else pos, tail_end
        pos = when.end()
        if not when["time"] or i in in_range or here != "proposal":
            continue
        if not label and not _CUE.search(text, here_start, end):
            continue
        candidates.append((when["time"].strip(), _quote(text, here_start, end)))
    # A time given with its date beats a general rule ("bids after 4:00 PM count as the next day").
    return next((c for c in candidates if re.search(_DATE, c[1], re.I)), candidates[0] if candidates else None)


def due_time_line(restrictions: Optional[str]) -> Optional[str]:
    found = find_due_time(restrictions)
    return f"Due time stated in restrictions: {found[0]} ({found[1]})" if found else None
