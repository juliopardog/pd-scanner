"""Work out where a notice's work happens.

≈54% of veteran set-aside notices leave place-of-performance blank, so we fall
back to the title/description text, then (weakly) the contracting office.
"""
from __future__ import annotations

import re

STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia",
    "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
    "PR": "Puerto Rico", "GU": "Guam", "VI": "Virgin Islands",
}

# Places that identify a target-region state without naming it. Extend freely.
PLACES = {
    "atlanta": "GA", "savannah": "GA", "augusta": "GA", "macon": "GA", "columbus, ga": "GA",
    "fort moore": "GA", "fort benning": "GA", "fort stewart": "GA", "fort gordon": "GA",
    "fort eisenhower": "GA", "robins afb": "GA", "robins air force base": "GA",
    "moody afb": "GA", "kings bay": "GA", "dobbins": "GA", "decatur va": "GA",
    "birmingham": "AL", "huntsville": "AL", "redstone arsenal": "AL", "maxwell afb": "AL",
    "fort novosel": "AL", "fort rucker": "AL", "montgomery, al": "AL", "tuskegee": "AL",
    "tampa": "FL", "orlando": "FL", "jacksonville, fl": "FL", "miami": "FL", "pensacola": "FL",
    "eglin": "FL", "macdill": "FL", "tyndall": "FL", "patrick sfb": "FL", "gainesville, fl": "FL",
    "charleston, sc": "SC", "columbia, sc": "SC", "fort jackson": "SC", "shaw afb": "SC",
    "parris island": "SC", "beaufort": "SC",
    "fort bragg": "NC", "fort liberty": "NC", "camp lejeune": "NC", "durham": "NC",
    "fayetteville, nc": "NC", "asheville": "NC", "salisbury, nc": "NC", "charlotte": "NC",
    "nashville": "TN", "memphis": "TN", "knoxville": "TN", "chattanooga": "TN",
    "fort campbell": "TN", "murfreesboro": "TN", "mountain home": "TN", "oak ridge": "TN",
    "jackson, ms": "MS", "biloxi": "MS", "gulfport": "MS", "keesler": "MS", "columbus afb": "MS",
    "nas meridian": "MS", "meridian, ms": "MS", "hattiesburg": "MS", "camp shelby": "MS",
    "stennis": "MS", "vicksburg": "MS", "pascagoula": "MS",
}

_STATE_NAME_RX = re.compile(
    r"\b(" + "|".join(sorted((re.escape(n) for n in STATES.values()), key=len, reverse=True)) + r")\b",
    re.I,
)
# "Atlanta, GA 30303" / ", GA" / "GA 30303" — two-letter codes only with address context.
_STATE_CODE_RX = re.compile(r"(?:,\s*|\b)(" + "|".join(STATES) + r")\s+\d{5}\b|,\s*(" + "|".join(STATES) + r")\b")
_PLACE_RX = re.compile(r"\b(" + "|".join(re.escape(p) for p in sorted(PLACES, key=len, reverse=True)) + r")\b", re.I)
_NAME_TO_CODE = {v.lower(): k for k, v in STATES.items()}

REMOTE_RX = re.compile(
    r"\b(remote(ly)?|telework|virtual(ly)?|nationwide|conus|various locations|"
    r"contractor'?s? (facility|site|location)|off-?site)\b",
    re.I,
)

# Words that make "Washington"/"Georgia" etc. false positives.
_FALSE_POSITIVE_RX = re.compile(r"\b(george washington|washington,? d\.?c\.?|georgia tech)\b", re.I)


def states_in_text(text: str) -> list[str]:
    """All states mentioned, in order of first appearance."""
    if not text:
        return []
    text = _FALSE_POSITIVE_RX.sub(" ", text)
    found: list[tuple[int, str]] = []
    for m in _STATE_NAME_RX.finditer(text):
        found.append((m.start(), _NAME_TO_CODE[m.group(1).lower()]))
    for m in _STATE_CODE_RX.finditer(text):
        found.append((m.start(), m.group(1) or m.group(2)))
    for m in _PLACE_RX.finditer(text):
        found.append((m.start(), PLACES[m.group(1).lower()]))
    seen: list[str] = []
    for _, code in sorted(found):
        if code not in seen:
            seen.append(code)
    return seen


def resolve(opp: dict, targets: set[str]) -> dict:
    """Return {state, basis, remote, mentioned} for one notice."""
    text = f"{opp.get('title') or ''}\n{opp.get('description') or ''}"
    remote = bool(REMOTE_RX.search(text))
    pop = opp.get("pop_state")
    if pop in STATES:
        return {"state": pop, "basis": "pop", "remote": remote, "mentioned": [pop]}
    mentioned = states_in_text(text)
    hit = next((s for s in mentioned if s in targets), None)
    if hit:
        return {"state": hit, "basis": "text", "remote": remote, "mentioned": mentioned}
    if mentioned:
        return {"state": mentioned[0], "basis": "text", "remote": remote, "mentioned": mentioned}
    office = opp.get("office_state")
    if office in STATES:
        return {"state": office, "basis": "office", "remote": remote, "mentioned": []}
    return {"state": None, "basis": "unknown", "remote": remote, "mentioned": []}
