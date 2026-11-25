"""Turn a fit assessment's recommendation into a bid / lean / no-bid call.

The rater writes free text ("Recommendation: LEAN BID (conditional)") and may
also set a structured field on the note's data. The call is read from that
field when it is one we know, otherwise from the recommendation line. A call
we can't pin down stays unmarked so we never show the wrong emoji.

🟢 BID — a straight bid, including "recommended bid"
🟡 LEAN BID — lean bid, conditional, or review
🔴 NO-BID — no-bid, or pass
"""
from __future__ import annotations

import json
import re

BID = "bid"
LEAN = "lean"
NO_BID = "no_bid"

EMOJI = {BID: "🟢", LEAN: "🟡", NO_BID: "🔴"}
LABEL = {BID: "BID", LEAN: "LEAN BID", NO_BID: "NO-BID"}

# Opening of the recommendation. A second, different call this close means the
# line is ambiguous ("BID or NO-BID") and we show nothing.
_OPENING = 16
_WINDOW = 48

_DATA_KEYS = ("bid_call", "recommendation", "verdict", "decision", "recommended_action")

# Recommendation: / Bid recommendation: / Verdict: / Bid call:, with optional **bold**.
_MARKER = re.compile(
    r"(?i)(?:\*\*|__)?"
    r"(\b(?:bid\s+)?recommendation\b|\brecommend\b|\bverdict\b|\bbid\s*call\b)"
    r"(?:\*\*|__)?\s*:\s*"
)

# Longer, more specific phrases are listed before the bare "bid" word.
# The bare word ignores "no-bid", "lean bid", "suggested bid", and "not a bid".
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (NO_BID, re.compile(r"\bno[\s\-_]?bids?\b", re.I)),
    (NO_BID, re.compile(r"\bnot\s+(?:a\s+)?bids?\b", re.I)),
    (NO_BID, re.compile(r"\bdo\s+not\s+bid\b", re.I)),
    (NO_BID, re.compile(r"\bdon['’]?t\s+bid\b", re.I)),
    (NO_BID, re.compile(r"\bdo\s+not\s+recommend\b", re.I)),
    (NO_BID, re.compile(r"\bdon['’]?t\s+recommend\b", re.I)),
    (NO_BID, re.compile(r"\brecommend\s+against\b", re.I)),
    (NO_BID, re.compile(r"\bhard\s+pass\b", re.I)),
    (NO_BID, re.compile(r"\bpass\b", re.I)),
    (LEAN, re.compile(r"\blean[\s\-_]*bids?\b", re.I)),
    (LEAN, re.compile(r"\bconditional\b", re.I)),
    (LEAN, re.compile(r"\breview\b", re.I)),
    (BID, re.compile(r"\brecommend(?:ed)?\s+(?:a\s+)?bids?\b", re.I)),
    (BID, re.compile(
        r"(?i)"
        r"(?<!suggested )"
        r"(?<!conditional )"
        r"(?<!recommended )"
        r"(?<!do not )"
        r"(?<!don't )"
        r"(?<!don’t )"
        r"(?<!not a )"
        r"(?<!not )"
        r"(?<!no )"
        r"(?<!no-)"
        r"(?<!no_)"
        r"(?<!lean )"
        r"(?<!lean-)"
        r"(?<!lean_)"
        r"\bbids?\b"
    )),
)


def badge(call: str | None) -> str | None:
    """'🟡 LEAN BID', or None when there is no call."""
    if call not in EMOJI:
        return None
    return f"{EMOJI[call]} {LABEL[call]}"


def classify(body: str | None, data: dict | None = None) -> str | None:
    """'bid', 'lean', 'no_bid', or None when the call isn't clear."""
    found = _from_data(data)
    if found:
        return found
    if body is None:
        return None
    text = str(body)
    if not text.strip():
        return None
    matches = list(_MARKER.finditer(text))
    if matches:
        return _classify_clause(text[matches[-1].end():])
    # A one-line note that is itself the call ("LEAN BID", "pass"). A longer
    # writeup with no recommendation line is not searched: "bid", "pass" and
    # "review" show up in ordinary scope text.
    if len(text) <= 120:
        return _classify_clause(text, max_start=0)
    return None


def decorate(body: str | None, call: str | None) -> str | None:
    """Emoji right after the recommendation marker. The text is unchanged when
    there is no call, or no recommendation line that says that call."""
    if body is None or not call or call not in EMOJI:
        return body
    emoji = EMOJI[call]
    matches = list(_MARKER.finditer(body))
    if matches:
        m = matches[-1]
        rest = body[m.end():]
        if _classify_clause(rest) != call or any(rest.startswith(e) for e in EMOJI.values()):
            return body
        return body[:m.end()] + emoji + " " + rest
    stripped = body.lstrip()
    if any(stripped.startswith(e) for e in EMOJI.values()):
        return body
    if len(body) <= 120 and _classify_clause(body, max_start=0) == call:
        leading = body[:len(body) - len(body.lstrip())]
        return leading + emoji + " " + body.lstrip()
    return body


def apply_annotation(row: dict) -> dict:
    """Add bid_call / bid_emoji / bid_label / display_body. `body` stays as written."""
    if row.get("kind") != "fit_assessment":
        row["bid_call"] = None
        row["bid_emoji"] = None
        row["bid_label"] = None
        row["display_body"] = row.get("body")
        return row
    call = classify(row.get("body"), row.get("data"))
    row["bid_call"] = call
    row["bid_emoji"] = EMOJI.get(call) if call else None
    row["bid_label"] = LABEL.get(call) if call else None
    row["display_body"] = decorate(row.get("body"), call)
    return row


def apply_opportunity(item: dict) -> dict:
    """Same call, for a list row that carries the latest fit assessment.

    `_fit_body_full` and `_fit_data` are query-only and are not returned.
    """
    full = item.pop("_fit_body_full", None)
    data = item.pop("_fit_data", None)
    call = classify(full if full is not None else item.get("fit_body"), data)
    item["fit_bid_call"] = call
    item["fit_bid_emoji"] = EMOJI.get(call) if call else None
    item["fit_bid_label"] = LABEL.get(call) if call else None
    if item.get("fit_body"):
        item["fit_body"] = decorate(item["fit_body"], call)
    return item


def _coerce_data(data) -> dict | None:
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except json.JSONDecodeError:
            return None
    if not isinstance(data, dict):
        return None
    return data


def _from_data(data) -> str | None:
    data = _coerce_data(data)
    if not data:
        return None
    dicts = [data]
    for value in data.values():
        if isinstance(value, dict):
            dicts.append(value)
    for blob in dicts:
        for key in _DATA_KEYS:
            raw = blob.get(key)
            if not isinstance(raw, str) or not raw.strip():
                continue
            found = _classify_clause(raw.replace("_", " "))
            if found:
                return found
    return None


def _strip_emoji(text: str) -> str:
    for emoji in EMOJI.values():
        if text.startswith(emoji):
            return text[len(emoji):].strip()
    return text


def _lead(text: str) -> str:
    """The call itself: before a spaced dash or a new line, and the first sentence."""
    text = _strip_emoji(text.strip())
    text = re.split(r"\s+[-–—]\s+|\n", text, maxsplit=1)[0].strip()
    depth = 0
    for i, ch in enumerate(text):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch in ".!?" and depth == 0 and (i + 1 == len(text) or text[i + 1].isspace()):
            return text[:i + 1].strip()
    return text[:200].strip()


def _classify_clause(text: str | None, *, max_start: int = _OPENING) -> str | None:
    if text is None or not str(text).strip():
        return None
    lead = _lead(str(text))
    hits: list[tuple[int, str]] = []
    for call, rx in _PATTERNS:
        m = rx.search(lead)
        if m and m.start() <= _WINDOW:
            hits.append((m.start(), call))
    if not hits:
        return None
    hits.sort()
    opening = {call for start, call in hits if start <= max_start}
    if len(opening) != 1:
        return None
    for start, call in hits:
        if start <= max_start and call in opening:
            return call
    return None
