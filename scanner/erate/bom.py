"""Conservative quantity extraction from Form 470 rows and applicant prose."""
import re

BRANDS = {
    "Cisco": "cisco", "Meraki": "meraki", "Aruba": "aruba", "HPE": "hpe|hewlett packard enterprise",
    "Juniper": "juniper", "Mist": "mist", "Ubiquiti": "ubiquiti|unifi", "Fortinet": "fortinet|fortigate",
    "Palo Alto": "palo alto(?: networks)?", "APC": "apc", "Eaton": "eaton", "Tripp Lite": "tripp[ -]?lite",
    "Ruckus": "ruckus", "CommScope": "commscope", "Panduit": "panduit", "Extreme Networks": "extreme networks",
    "Dell": "dell", "SonicWall": "sonicwall", "WatchGuard": "watchguard", "Sophos": "sophos",
    "Vertiv": "vertiv", "Netgear": "netgear",
}
OEM = {name: re.compile(rf"\b(?:{pattern})\b", re.I) for name, pattern in BRANDS.items()}
TYPES = {
    "switches": r"switch(?:es)?", "access_points": r"(?:wireless )?access points?|w?aps?",
    "ups": r"(?:smart[- ]?)?ups|uninterrupt\w* power suppl\w+|battery backup",
    "firewalls": r"firewalls?|fortigate", "routers": r"routers?", "racks": r"racks?",
    "controllers": r"controllers?", "transceivers": r"transceivers?|q?sfp[s]?",
    "cabling_fiber": r"fib(?:er|re)", "cabling": r"cabling|cables?|cat[ -]?[56][ae]?",
}
TYPE = re.compile(r"\b(?:" + "|".join(f"(?P<{k}>{v})" for k, v in TYPES.items()) + r")\b", re.I)
COUNT = re.compile(r"(?<![\w.$-])(\d{1,8}(?:,\d{3})*)(?:\.0+)?\s*(?:x|×|"
                   r"(ft|feet|foot|m|meters?|metres?|each|units?)\b)?\s*", re.I)


def clean(value):
    return str(value).strip() if isinstance(value, (str, float, int)) else ""


def extract_bom(services=None, title="", description=""):
    items, brands, seen = [], set(), {}
    prose = [clean(title), clean(description)]

    def identify(text):
        names = [name for name, pattern in OEM.items() if pattern.search(text)]
        brands.update(names)
        return names

    def add(category, qty, unit, names, source, detail):
        unit = unit.lower()
        unit = "ft" if unit in ("feet", "foot", "ft") else "m" if unit in (
            "m", "meter", "meters", "metre", "metres") else "each"
        key = category, qty, unit
        if not qty:
            return
        # Keep separate service lines. Ignore matching prose unless it
        # explicitly describes another manufacturer.
        previous = seen.setdefault(key, [])
        if source != "service" and any(not names or not old or old.intersection(names) for old in previous):
            return
        previous.append(set(names))
        items.append(dict(category=category, quantity=qty, unit=unit, oem=", ".join(names) or None,
                          source=source, detail=detail[:180]))

    for row in services if isinstance(services, (list, tuple)) else ():
        if not isinstance(row, dict):
            continue
        detail = " ".join(clean(row.get(k)) for k in
                          ("function", "service_type", "manufacturer", "make_model")).strip()
        names = identify(detail)
        narratives = [clean(row.get(k)) for k in ("narrative", "description", "service_description")]
        prose.extend(narratives)
        if not names:
            names = identify(" ".join(narratives))
        kind = TYPE.search(detail) or TYPE.search(" ".join(narratives))
        count = COUNT.fullmatch(clean(row.get("quantity")))
        if kind and count:
            add(kind.lastgroup, int(count[1].replace(",", "")), clean(row.get("unit")) or count[2] or "",
                names, "service", detail)

    for text in prose:
        identify(text)
        for count in COUNT.finditer(text):
            tail = re.split(r"[,;\n.!?]", text[count.end():count.end() + 90], maxsplit=1)[0]
            kind = TYPE.search(tail)
            if not kind or COUNT.search(tail[:kind.start()]):
                continue
            if re.match(r"-?(?:port|gbps|ghz)\b", tail, re.I):
                continue
            detail = count[0] + tail[:kind.end()]
            add(kind.lastgroup, int(count[1].replace(",", "")), count[2] or "",
                identify(detail), "narrative", detail)

    def display(item):
        label = item["category"].replace("_", " ").title()
        suffix = "x" if item["unit"] == "each" else " " + item["unit"]
        return f"{item['quantity']}{suffix} {label if label != 'Ups' else 'UPS'}"

    summary = ", ".join(map(display, items[:6]))
    if len(items) > 6:
        summary += f", +{len(items)-6} more"
    if brands and summary:
        summary += " — " + ", ".join(sorted(brands))
    return dict(items=items, oems=sorted(brands), categories=sorted({i["category"] for i in items}),
                total_units=sum(i["quantity"] for i in items if i["unit"] == "each"), summary=summary)
