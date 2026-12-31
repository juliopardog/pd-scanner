"""Partner Finder owns outside logins (Julio, Dec 31 2026).

A bot's question_for_julio that asks for a login, credentials, portal access or a
download from an outside site is refused unless it notes that Partner Finder tried
first. Julio's own questions, and every other kind of fact, are never gated.
"""
from __future__ import annotations

import re
from typing import Optional

REFUSAL = ("Ask Partner Finder first: Partner Finder owns outside logins. "
           "Re-submit noting what Partner Finder tried.")
NOTE_MAX = 1000
PARTNER_FINDER = ("partner-finder", "gw-partner-finder")

# Compared with case, spaces, hyphens and underscores removed.
_TOPICS = {"login", "credentials", "portalaccess", "download"}

# Whole words only, so "logistics" and "blog" don't match. The ink exception keeps
# "must be signed in blue ink" from reading as a sign-in.
_LOGIN = re.compile(r"""(?<![a-z0-9])(?:
      log(?:ged|ging)?[\s_-]*in(?:s|to)?
    | sign(?:ed|ing)?[\s_-]*in(?:s|to)?(?!\s+(?:\w+\s+)?ink\b)
    | credentials?
    | passwords?
    | (?:account|portal)[\s_-]+access
    | access\s+to\s+(?:[\w.-]+\s+){0,4}(?:portal|account)
    | download(?:s|ed|ing|able)?
    | contract\s+reporter
    )(?![a-z0-9])""", re.IGNORECASE | re.VERBOSE)
_TRIED = re.compile(r"(?<![a-z0-9])partner[\s_-]*finder\s+tried(?![a-z0-9])", re.IGNORECASE)


class LoginGateError(ValueError):
    pass


def is_login_question(text: Optional[str], topic: Optional[str] = None) -> bool:
    """True when the topic says so, or the words ask for a login or a download."""
    if re.sub(r"[\s_-]+", "", topic or "").lower() in _TOPICS:
        return True
    return bool(_LOGIN.search(text or ""))


def tried_in_text(text: Optional[str]) -> Optional[str]:
    """The sentence that says "Partner Finder tried ...", if there is one."""
    for sentence in re.split(r"(?<=[.!?])\s+", " ".join((text or "").split())):
        if _TRIED.search(sentence):
            return sentence[:NOTE_MAX]
    return None


def check(kind: str, text: str, author: str, is_owner: bool = False, topic: Optional[str] = None,
          tried: Optional[str] = None) -> Optional[str]:
    """The "Partner Finder tried" note to store with this fact, or None.
    Raises LoginGateError when a bot must ask Partner Finder first."""
    if kind != "question_for_julio":
        return None
    note = " ".join((tried or "").split()) or None
    if not is_login_question(text, topic):
        return note
    note = note or tried_in_text(text)
    if note or is_owner or (author or "").strip().lower() in PARTNER_FINDER:
        return note
    raise LoginGateError(REFUSAL)
