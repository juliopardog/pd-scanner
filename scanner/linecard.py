"""TD SYNNEX line-card tags.

Pardo quotes hardware through TD SYNNEX. A notice whose title or description
names a brand or product on that line card gets a badge on the board. Tags
do not change the fit score: scoring stays the profile's own points.
"""
from __future__ import annotations

import re

_EDGE = r"(?<![a-z0-9])"
_END = r"(?![a-z0-9])"


def match_tags(title: str | None, description: str | None, profile: dict) -> list[dict]:
    """Brands/products on the profile line card, in profile order, one each."""
    card = profile.get("line_card") if isinstance(profile, dict) else None
    if not isinstance(card, dict):
        return []
    distributor = str(card.get("distributor") or "TD SYNNEX").strip() or "TD SYNNEX"
    text = f"{title or ''}\n{description or ''}".lower()
    found: list[dict] = []
    for item in card.get("items") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        aliases = {name.lower()}
        for alias in item.get("aliases") or []:
            word = str(alias or "").strip().lower()
            if word:
                aliases.add(word)
        if any(re.search(_EDGE + re.escape(word) + _END, text) for word in aliases):
            found.append({"distributor": distributor, "brand": name})
    return found
