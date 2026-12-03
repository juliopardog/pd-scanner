"""Work out where a notice's work happens.

≈54% of veteran set-aside notices leave place-of-performance blank, so we fall
back, in order, to:

1. the place-of-performance ZIP (basis ``zip``, HIGH confidence),
2. state names / "City, GA 30303" / known bases in the title and description
   (basis ``text``, MEDIUM: "inferred from description"),
3. a ZIP written in the description ("Zip Code: 30303") mapped by ZIP3 range
   (basis ``zip``, MEDIUM),
4. the contracting office's state (basis ``office``, LOW: "contracting office,
   verify").

Every answer records its basis, a confidence and a plain-English note so the
dashboard can say how sure the location is. A place-of-performance country
other than the US is reported as ``overseas``.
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

# ZIP3 prefix ranges -> state (inclusive). The profile can override this under
# geography.zip3; these are the target-region defaults.
DEFAULT_ZIP3 = {
    "GA": [[300, 319], [398, 399]], "SC": [[290, 299]], "FL": [[320, 349]],
    "TN": [[370, 385]], "AL": [[350, 369]], "NC": [[270, 289]], "MS": [[386, 397]],
}
_TEXT_ZIP_RX = re.compile(r"\bzip(?:\s*code)?\s*[:#]?\s*(\d{5})(?:-\d{4})?\b", re.I)
US_COUNTRIES = {"US", "USA", "UNITED STATES", "UNITED STATES OF AMERICA"}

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


def state_for_zip(zip_code: str | None, zip3: dict | None = None) -> str | None:
    """State for a ZIP by its first three digits (None if not in the table)."""
    digits = re.sub(r"\D", "", str(zip_code or ""))[:5]
    if len(digits) < 3:
        return None
    z = int(digits[:3])
    for state, ranges in (zip3 if zip3 is not None else DEFAULT_ZIP3).items():
        for lo, hi in ranges:
            if int(lo) <= z <= int(hi):
                return str(state).upper()
    return None


def is_overseas(opp: dict) -> bool:
    """Place of performance is in another country (blank = not overseas)."""
    country = (opp.get("pop_country") or "").strip().upper()
    return bool(country) and country not in US_COUNTRIES


# Foreign places for reading the description when SAM leaves the place of
# performance blank (e.g. a State Dept buy "F.O.B. Destination at ..., Mexico
# City"). "Georgia" is left out on purpose (it is also a US state) and "Mexico"
# never matches inside "New Mexico".
FOREIGN_PLACES = (
    "mexico", "mexico city", "canada", "guatemala", "honduras", "el salvador", "nicaragua",
    "costa rica", "panama", "colombia", "venezuela", "ecuador", "peru", "bolivia", "brazil",
    "chile", "argentina", "paraguay", "uruguay", "cuba", "haiti", "dominican republic",
    "jamaica", "bahamas", "barbados", "trinidad", "belize", "guyana", "suriname",
    "united kingdom", "england", "scotland", "ireland", "germany", "france", "italy", "spain",
    "portugal", "belgium", "netherlands", "luxembourg", "switzerland", "austria", "poland",
    "czech republic", "czechia", "slovakia", "hungary", "romania", "bulgaria", "greece",
    "turkey", "türkiye", "norway", "sweden", "denmark", "finland", "iceland", "estonia",
    "latvia", "lithuania", "ukraine", "moldova", "serbia", "kosovo", "bosnia", "croatia",
    "slovenia", "albania", "north macedonia", "montenegro", "cyprus", "malta", "israel",
    "jordan", "lebanon", "syria", "iraq", "iran", "kuwait", "bahrain", "qatar",
    "united arab emirates", "uae", "saudi arabia", "oman", "yemen", "egypt", "libya",
    "tunisia", "algeria", "morocco", "afghanistan", "pakistan", "india", "bangladesh",
    "sri lanka", "nepal", "kazakhstan", "uzbekistan", "kyrgyzstan", "tajikistan",
    "turkmenistan", "azerbaijan", "armenia", "china", "hong kong", "taiwan", "japan",
    "okinawa", "south korea", "republic of korea", "korea", "mongolia", "philippines",
    "vietnam", "thailand", "cambodia", "laos", "myanmar", "burma", "malaysia", "singapore",
    "indonesia", "timor-leste", "australia", "new zealand", "papua new guinea", "fiji",
    "palau", "micronesia", "marshall islands", "kwajalein", "diego garcia", "djibouti",
    "kenya", "ethiopia", "somalia", "uganda", "tanzania", "rwanda", "nigeria", "ghana",
    "senegal", "mali", "niger", "chad", "cameroon", "south africa", "mozambique",
    "zimbabwe", "zambia", "botswana", "namibia", "angola", "liberia", "sierra leone",
    "cote d'ivoire", "ivory coast", "sudan", "south sudan", "congo", "madagascar",
    "greenland", "bermuda",
)
_FOREIGN_RX = "|".join(sorted((re.escape(p) for p in FOREIGN_PLACES), key=len, reverse=True))
# a foreign place close after a delivery / performance cue, or a foreign
# government / US mission abroad as the customer or site
_OVERSEAS_TEXT_RX = re.compile(
    r"(?:f\.?\s?o\.?\s?b\.?\s+destination|deliver(?:y|ed|ies)?\s+(?:to|at|address|location)"
    r"|ship(?:ped|ping)?\s+to|place\s+of\s+performance|performed\s+(?:at|in)|install(?:ed|ation)\s+(?:at|in)"
    r"|work\s+site|job\s+site|u\.?s\.?\s+(?:embassy|consulate|mission)|embassy|consulate)"
    r"[^.;\n]{0,120}?(?<!new )\b(" + _FOREIGN_RX + r")\b"
    r"|\bgovernment\s+of\s+(?:the\s+)?(" + _FOREIGN_RX + r")\b",
    re.I)


def overseas_from_text(text: str) -> dict | None:
    """Foreign delivery / performance site stated in free text, or None.

    Returns {"place", "snippet"}. Used only when SAM gives no place of
    performance, so a stated US POP always wins.
    """
    text = re.sub(r"<[^>]+>", " ", text or "")
    for m in _OVERSEAS_TEXT_RX.finditer(text):
        place = (m.group(1) or m.group(2)).strip()
        after = text[m.end():m.end() + 30]
        # a US town with a foreign name: "Panama City, FL", "Lebanon, PA", "Peru, Indiana"
        if _US_STATE_AFTER_RX.match(after):
            continue
        s = max(0, m.start() - 40)
        return {"place": place.title(), "snippet": re.sub(r"\s+", " ", text[s:m.end() + 40]).strip()}
    return None


_US_STATE_AFTER_RX = re.compile(
    r"(?:\s+(?:city|beach))?\s*,?\s*(?-i:" + "|".join(STATES) + r")\b(?!\w)"   # "FL", never "in"
    r"|(?:\s+(?:city|beach))?\s*,\s*(?:" + "|".join(re.escape(n) for n in STATES.values()) + r")\b",
    re.I)


def resolve(opp: dict, targets: set[str], zip3: dict | None = None) -> dict:
    """Return {state, basis, confidence, note, remote, mentioned, overseas} for one notice."""
    text = f"{opp.get('title') or ''}\n{opp.get('description') or ''}"
    remote = bool(REMOTE_RX.search(text))
    overseas = is_overseas(opp)
    overseas_note = f"place of performance country {opp.get('pop_country')}" if overseas else None
    if (not overseas and not (opp.get("pop_country") or "").strip()
            and opp.get("pop_state") not in STATES and not opp.get("pop_zip")):
        hit = overseas_from_text(text)
        if hit:
            overseas = True
            overseas_note = f"{hit['place']} (inferred from description: \"{hit['snippet']}\")"

    def out(state, basis, confidence, note, mentioned):
        return {"state": state, "basis": basis, "confidence": confidence, "note": note,
                "remote": remote, "mentioned": mentioned, "overseas": overseas,
                "overseas_note": overseas_note}

    pop = opp.get("pop_state")
    if pop in STATES:
        return out(pop, "pop", "HIGH", "place of performance", [pop])
    z = state_for_zip(opp.get("pop_zip"), zip3)
    if z:
        return out(z, "zip", "HIGH", f"place-of-performance ZIP {opp.get('pop_zip')}", [z])
    mentioned = states_in_text(text)
    hit = next((s for s in mentioned if s in targets), None)
    if hit or mentioned:
        return out(hit or mentioned[0], "text", "MEDIUM", "inferred from description", mentioned)
    for m in _TEXT_ZIP_RX.finditer(text):
        z = state_for_zip(m.group(1), zip3)
        if z:
            return out(z, "zip", "MEDIUM", f"inferred from ZIP {m.group(1)} in description", [z])
    office = opp.get("office_state")
    if office in STATES:
        return out(office, "office", "LOW", "contracting office, verify", [])
    return out(None, "unknown", None, "not stated", [])
