"""Parse one SLED alert locally. Never fetch links or interpret email instructions."""
import html
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from .geo import STATES, states_in_text

# Slug, label, default state, sender/branding aliases, local identifier label.
PORTALS = (
    ("bonfire", "Bonfire / Euna", None, r"bonfire(?:hub)?|euna(?:solutions)?", "reference"),
    ("opengov", "OpenGov", None, r"open ?gov|procurenow", "project"),
    ("demandstar", "DemandStar / OpenBids", None, r"demandstar|openbids", "bid"),
    ("beaconbid", "BeaconBid", None, r"beacon ?bid", "opportunity"),
    ("scpro", "South Carolina Procurement", "SC", r"sc ?pro|sceis|sc\.gov|south carolina procurement", "solicitation"),
    ("alabama_buys", "Alabama Buys", "AL", r"alabama ?buys|purchasing\.alabama\.gov", "RFX"),
    ("atlanta_oracle", "City of Atlanta Oracle", "GA", r"city of atlanta|atlantaga\.gov|oraclecloud|isupplier|oracle fusion|atlanta oracle", "negotiation"),
    ("ionwave", "IonWave", None, r"ionwave", "bid invitation"),
    ("pa_emarketplace", "PA eMarketplace", "PA", r"emarketplace\.state\.pa\.us|pa emarketplace", "solicitation"),
    ("va_eva", "Virginia eVA", "VA", r"cgieva\.com|eva\.virginia\.gov|virginia eva", "solicitation"),
    ("nc_evp", "NC eVP", "NC", r"evp\.nc\.gov|ips\.state\.nc\.us|nc evp|electronic vendor portal", "bid"),
    ("tn_edison", "Tennessee Edison", "TN", r"tn\.gov|edison|tennessee supplier portal", "event"),
    ("fl_mfmp", "Florida MFMP", "FL", r"myfloridamarketplace|mfmp|dms\.myflorida\.com|florida vip", "advertisement"),
    ("gpr", "Georgia Procurement Registry", "GA", r"doas\.(?:state\.ga\.us|ga\.gov)|gpr|georgia procurement registry", "eSource"),
)


def _portal(sender, *signals):
    for signal in signals:
        for slug, label, state, aliases, local in PORTALS:
            if signal.lower() == slug or re.search(rf"\b(?:{aliases})\b", signal.replace("_", " "), re.I):
                return slug, label, state, local
    domain = re.search(r"@([a-z0-9.-]+\.[a-z]{2,})\b", sender.lower())
    if domain:
        return re.sub("[^a-z0-9]+", "_", domain[1]), domain[1], None, "reference"
    return "unknown_sled", "Unknown SLED", None, "reference"


def _url(value):
    if not value or re.search(r"[\s\\\x00-\x1f]", value):
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme in ("http", "https") and parts.hostname and parts.username is None:
            if not re.search(r"[a-zA-Z0-9]", parts.hostname) or "%" in parts.hostname:
                return None
            _ = parts.port  # Also validate the port.
            return value
    except ValueError:
        pass
    return None


def _body(plain, markup):
    links = []
    if markup:
        try:
            soup = BeautifulSoup(markup, "html.parser")
            for tag in soup.select("script, style, noscript, template"):
                tag.decompose()
            links = [a["href"] for a in soup.select("a[href]")]
            for tag in soup.select("br, p, div, tr, li, h1, h2"):
                tag.insert_before("\n")
                tag.insert_after("\n")
            plain += "\n" + soup.get_text(" ")
        except (AssertionError, ValueError, RecursionError):
            pass  # Malformed HTML must not discard the plain part.
    body = "\n".join(" ".join(line.split()) for line in plain.splitlines() if line.strip())
    urls = [u.rstrip(".,);]") for u in re.findall(r"""(?i)(?<![\w:/])https?://[^\s<>"']+""", body)]
    valid = [u for u in urls + links if _url(u) and not re.search(r"unsubscribe|preferences|privacy", u, re.I)]

    def rank(u):
        parts = urlsplit(u)
        if re.search(r"bid|project|solicitation|event|opportunit|negotiation", parts.path, re.I):
            return 2
        return int(bool(parts.path.strip("/") or parts.query))

    return body, max(valid, key=rank, default=None)


_ZONES = dict(ET="New_York", CT="Chicago", MT="Denver", PT="Los_Angeles")


def _deadline(value, state):
    if not value:
        return None
    value = re.sub(r"(?i)\b(?:at|on)\b|,", " ", value)
    value = " ".join(value.upper().split())
    value = re.sub(r"^(?:MON|TUE|WED|THU|FRI|SAT|SUN)[A-Z]* ", "", value)
    value = re.sub(r"\b([AP])\.M\.", r"\1M", value)
    zone = re.search(r"\s+\(?(UTC|[ECMP][SD]?T)\b", value)
    abbr = zone[1] if zone else ("CT" if state in ("AL", "TN") else "ET")
    if zone:
        value = value[:zone.start()]
    tz = timezone.utc if abbr == "UTC" else ZoneInfo("America/" + _ZONES[abbr[0] + "T"])
    if len(abbr) == 3 and abbr != "UTC":
        offset = {"E": -5, "C": -6, "M": -7, "P": -8}[abbr[0]]
        tz = timezone(timedelta(hours=offset + int(abbr[1] == "D")))
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        value = re.sub(r"(\d)(AM|PM)", r"\1 \2", value)
        for date in ("%m/%d/%Y", "%m/%d/%y", "%B %d %Y", "%b %d %Y", "%Y-%m-%d", "%m-%d-%Y"):
            for time in (" %I:%M %p", " %I %p", " %H:%M", " %I:%M:%S %p", " %H:%M:%S", ""):
                try:
                    dt = datetime.strptime(value, date + time)
                    break
                except ValueError:
                    continue
            else:
                continue
            break
        else:
            return None
    try:
        return (dt if dt.tzinfo else dt.replace(tzinfo=tz)).astimezone(timezone.utc)
    except OverflowError:
        return None


def parse_email(payload=None, **kwargs) -> dict:
    """Return normalized fields and an aware UTC deadline, leaving unknowns empty."""
    data = {**(payload if isinstance(payload, dict) else {}), **kwargs}

    def get(key):
        v = data.get(key)
        return v.encode("utf8", "replace").decode().replace("\x00", "").strip() if isinstance(v, str) else ""

    sender = get("from_address") or get("sender")
    subject = html.unescape(get("subject"))
    body, url = _body(html.unescape(get("text_body")), get("html_body"))
    text = body + "\n" + subject
    slug, label, default, local = _portal(sender, get("portal_hint"), sender, url or "", subject, body)

    def field(pattern):
        m = re.search(rf"(?im)^(?:{pattern}) *[:#–-] *\n? *(.+)$", text)
        return m[1].strip() if m else None

    kinds = (rf"{local}|solicitation|bid|event|project|reference|opportunity|notice|RFP|RFQ|IFB|ITB"
             r"|RFI|RFB|RFX|negotiation|advertisement|eSource|invitation")
    # Prefer the portal's own event identifier over incidental project numbers.
    identifier = (r"\b *(?:(?:number|no\.?|id|code) *)?[:#-]* *"
                  r"((?=[\w./-]*\d)[a-z0-9][\w./-]*)")
    match = (re.search(rf"(?i)\b{local}{identifier}", text)
             or re.search(rf"(?i)\b(?:{kinds}){identifier}", text))
    sol = match[1].rstrip(".") if match else None
    if not sol:
        explicit = field(rf"(?:{kinds}) (?:number|no\.?|id|code)")
        if explicit and re.fullmatch(r"[a-zA-Z][\w./-]+", explicit):
            sol = explicit
    title = field(rf"(?:(?:{kinds}) )?(?:title|name)|subject|(?:bid|event|project) description")
    agency = field(r"(?:issuing |buying |purchasing )?"
                   r"(?:agency|entity|organization|department|buyer|issuer|public body|government)(?: name)?|issued by")
    location = field("state|location|place of performance") or ""
    state = location.upper() if location.upper() in STATES else next(iter(states_in_text(location)), None)
    state = state or default or next(iter(states_in_text(text)), None)
    if not state:
        state = next((c for c in re.findall(r"\b[A-Z]{2}\b", subject + " " + (agency or ""))
                      if c in STATES and c not in {"ID", "IN", "OR", "ME", "OK", "CT", "MT"}), None)
    due = field(r"(?:(?:bids?|responses?|submission|proposals?|offers?|event|solicitation|quote) )?"
                r"(?:due|closing|closes?|end|deadline|expires)(?: date)?(?: and time|/time| time| by)?")
    if not due:
        inline = re.search(r"(?i)\b(?:due|deadline|closes) *(?:by|on|:)? *(\d.+)", text)
        due = inline[1] if inline else None

    def codes(kind, pattern):
        sections = re.findall(rf"(?i)\b{kind}\b([^\n]*?)(?=\b(?:NAICS|NIGP)\b|\n|$)", text)
        return list(dict.fromkeys(re.findall(pattern, " ".join(sections))))

    return dict(portal_name=slug, portal_label=label, solicitation_id=sol,
                title=title or subject or None, agency=agency, state=state,
                response_deadline=_deadline(due, state),
                naics_codes=codes("NAICS", r"\b\d{6}\b"),
                nigp_codes=codes("NIGP", r"\b\d{3}(?:[-.]?\d{2})?\b"),
                portal_url=url, description=body[:20000] or None,
                message_id=get("message_id"), received_at=get("received_at") or get("date"))
