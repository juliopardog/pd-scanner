"""TD SYNNEX line card tags and the "$25K Credit Fit" badge.

Two questions for every notice, answered from local data only (no SAM.gov call,
no network at all):

1. **Which brands does the notice name, and can Pardo buy them through TD
   SYNNEX?** The notice title, description and attachment file names are
   matched against the TD SYNNEX Public Sector line card
   (``config/td_synnex_linecard.json``, parsed once from the March 2026 PDF by
   ``ops/parse_td_synnex_linecard.py``) and against a hand-kept list of OEMs
   that are *not* on it (``non_linecard_gaps``: Zebra, Bogen, ...).
2. **Does the job fit the $25K TD SYNNEX credit line?** From the value ladder's
   estimate (``value_estimates``), else SAM's award amount, else award history
   when the ladder has not run. Never a made-up number: no value means
   "Credit Fit Unknown".

Matching is deliberately conservative. A missed brand costs a glance at the
notice; a false "TD SYNNEX: Bridge" on a bridge-repair job teaches Julio to
ignore the badge. So:

* Whole words only, never substrings ("deluxe" is not Dell, "San Francisco"
  is not Cisco).
* Every alias gets one of five match modes:
    - ``any_case``  distinctive brand words (Cisco, Fortinet, Synology).
    - ``proper``    multi-word names must be Capitalized or UPPER CASE
                    ("Juniper Networks", not "juniper networks").
    - ``guarded``   brand names that are ordinary words, places or surnames
                    (Apple, Oracle, Axis, Canon, Zebra): Capitalized or UPPER
                    and a product word or a model number within two words
                    ("Axis P3265 camera", "Oracle database licenses").
    - ``acronym``   exact upper case only (IBM, PNY, HPE).
    - ``acronym_guarded`` exact upper case, not after a number ("10 HP motor"),
                    and a product word within two words (HP, AWS, NEC, SAP, LG).
* Names that collide with procurement or plain English no matter how they are
  written are never matched on their own (SOLE SOURCE, STRATEGIC SOURCING,
  SOURCE CODE, BRIDGE, CODE, SQUARE, CA, CTO ...). See BLOCKED below.

Rows live in ``notice_linecard_tags``; they never touch a lead's status,
score, bucket or labels, and nothing is deleted.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from sqlalchemy import func, insert, select, update

from .config import ROOT
from .db import (
    as_utc, award_lookups, engine, notice_documents, notice_linecard_tags, opportunities, utcnow,
    value_estimates,
)
from .erate.backfill import hidden_select

LINECARD_PATH = ROOT / "config" / "td_synnex_linecard.json"
MATCHER_VERSION = 3          # bump when the matching rules change, so every notice is re-tagged

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "credit_threshold": 25_000,
    "include_attachment_text": False,   # file names only by default; attachment text is long and noisy
    "max_per_cycle": 20_000,            # a scan cycle tags at most this many changed notices (0 = no limit)
    "extra_gaps": [],                   # same shape as non_linecard_gaps in the JSON file
    "extra_aliases": {},                # line-card vendor name -> [other names to look for]
}

CHANNEL_SHORT = {"td_synnex": "TD SYNNEX", "dlt": "DLT Solutions", "shared": "TD SYNNEX and DLT"}
# March 2026 PDF text colours (ops/parse_td_synnex_linecard.py):
#   #005758 td_synnex -> direct   (TD SYNNEX Direct)
#   #08bed5 shared    -> shared   (Shared TD SYNNEX and DLT)
#   #923a7f dlt       -> shared   (DLT Solutions column: on the card, not "none")
# A notice's line_card_tier is direct if any Direct brand matched, else shared
# if any Shared or DLT brand matched, else none.
CHANNEL_TIER = {"td_synnex": "direct", "shared": "shared", "dlt": "shared"}
TIER_LABEL = {
    "direct": "TD SYNNEX Direct",
    "shared": "TD SYNNEX Shared (DLT)",
    "none": "Not on card",
}
TIERS = ("direct", "shared", "none")
CREDIT_STATUSES = ("fits", "borderline", "over", "unknown")

# ------------------------------------------------------------------ policy
# Single words and phrases from the line card that are never matched on their
# own. Most are ordinary English, place names or procurement jargon; the short
# ones are ambiguous abbreviations (CA = California, CTO = Chief Technology
# Officer, STL = St. Louis ...). A vendor here can still match through an
# explicit alias in EXTRA_ALIASES ("CA Technologies", "Check Point").
BLOCKED = frozenset({
    # short / ambiguous abbreviations
    "ade", "ale", "bmg", "bsc", "ca", "ccx", "cig", "ctl", "cto", "eve", "gcx", "hsm", "idm", "ior", "isi",
    "nsx", "scm", "stl", "stm", "tms", "tpv", "zvt",
    # ordinary words, places and names
    "arlington", "armor", "aurora", "bridge", "canvas", "cato", "champion", "clever", "code", "constellation",
    "converged", "cornerstone", "daikon", "devo", "edge", "elite", "esker", "fantasia", "flashpoint", "frontier",
    "galvanize", "garland", "hall", "indeed", "inland", "innovative", "integration", "lind", "matias", "meta",
    "meter", "microchip", "micron", "morpheus", "neat", "nimbus", "nitro", "ontario", "packaging", "patriot",
    "ping", "polarity", "prestige", "progress", "proline", "promise", "quantum", "reciprocity", "ribbon",
    "riverside", "samson", "scala", "scale", "scooter", "seagull", "shuttle", "sierra", "smart", "socket",
    "square", "squirrels", "summa", "supersonic", "tangent", "thule", "titus", "tunny", "turing", "uinta",
    "vault", "veracity", "vivacity", "wilson", "winston", "checkpoint", "overland", "allot", "mohawk", "polaris",
    "stellar", "alta", "zewa", "infor",
    # phrases that are procurement or plain English
    "sole source", "strategic sourcing", "source code", "access data", "tech data", "data products",
    "key source", "advanced technologies", "advanced programs", "advanced input devices",
    "advanced electronic design", "global technology", "global scanning", "global cellular",
    "global knowledge", "critical start", "rapid deploy", "deployable systems", "component design",
    "component specialties", "one identity", "static control", "static control components", "mobile tech",
    "mobile demand", "mobile international", "mobile edge", "first mobile", "object first", "print finishing",
    "print manager company", "vision systems", "server technology", "uniform industrial",
    "facility management planners", "fast lane", "park place", "computer instruments",
    "protect computer products", "business machine security", "intelligent computer solutions",
    "exclusive fulfillment", "logistics plus", "assoc blind visually", "memory express", "metro business",
    "class technologies", "one stop systems", "united digital", "silicon power", "rugged protection",
    "refreshed tech", "rack solutions", "tech defenders", "embedded works", "eastern data", "data sales company",
    "definitive technology group", "dynamic lifecycle innovations", "creative mounting solutions",
    "wholesale computer exchange", "star printer", "corner products", "channel tools", "team group",
    "nice north america", "siblings investment", "click go and buy", "individual soft", "group iii",
    "22 miles", "203 trading", "snx mfr pc returns reman",
})

# Ordinary words, places and surnames that are also brands: matched only when
# Capitalized or UPPER CASE with a product word or model number within two words.
GUARDED = frozenset({
    "absolute", "adobe", "alta", "apple", "appian", "arlo", "asana", "axiom", "axis", "blackberry",
    "blackboard", "bluefin", "brady", "brocade", "brother", "caldera", "canon", "cherry", "corning", "dassault",
    "draper", "dropbox", "elmo", "elora", "embarcadero", "epos", "expel", "furman", "garner", "harman",
    "hitachi", "hyundai", "incase", "intel", "intermedia", "iport", "istar", "jaco", "jefa", "kramer",
    "lifesize", "oberon", "onyx", "oracle", "paragon", "parallels", "polaris", "quark", "quicken", "raritan",
    "recast", "retrospect", "riverbed", "sage", "sato", "schneider", "sharp", "sketch", "sonnet", "stellar",
    "stonefly", "topaz", "transcend", "verbatim", "versa", "vivo", "wasabi", "wasp", "workwell", "xebec",
    "yamaha", "zoom", "juniper", "barracuda", "ruckus", "veritas", "kingston", "gigabyte", "eaton", "bosch",
    "chatsworth", "areca", "atera", "tripwire", "acco", "advantech", "ericsson", "thales", "philips",
    "hubbell", "mettler", "pny", "toshiba", "sony", "fujifilm", "samsung", "panasonic",
    # multi-word names that read as ordinary phrases
    "palo alto", "red hat", "red sky", "red gate", "black box", "eagle point", "bull creek", "american well",
    "learned hand", "clear touch", "cable matters", "arctic cooling", "mobile mark", "infinite group",
    "modus operandi",
})

# Short acronyms that are safe in UPPER CASE alone. Every other short name needs
# UPPER CASE, no number in front, and a product word nearby (or is BLOCKED).
UNIQUE_ACRONYMS = frozenset({"ibm", "c2g", "hpe"})
SAFE_ACRONYMS = frozenset({"8x8", "amd", "aws", "bmc", "f5", "htc", "lg", "msi", "nec", "sap", "hp", "pny"}) \
    | UNIQUE_ACRONYMS

# Office tools that notices name as a file format or meeting link ("submit in
# Microsoft Word format", "Adobe Acrobat (pdf)", "the Zoom link", "Google Form").
# These count only next to a purchase word and away from submission words.
TOOLS = frozenset({"microsoft", "adobe", "google", "zoom", "dropbox", "docusign"})
PURCHASE = [
    "license", "licenses", "licensing", "licence", "licences", "subscription", "subscriptions", "renewal",
    "renewals", "seats", "enterprise agreement", "ela", "software", "saas", "cloud", "azure", "m365", "o365",
    "365", "dynamics", "sharepoint", "exchange", "windows server", "sql server", "intune", "entra", "defender",
    "creative cloud", "workspace", "gcp", "chromebook", "chromebooks", "rooms", "hardware", "upgrade",
    "migration", "implementation", "tenant", "copilot", "surface", "hololens", "pixel", "maintenance",
    "support", "acrobat pro", "workplace", "brand name", "purchase", "procure", "procurement",
]
BOILER = frozenset({
    "format", "formats", "formatted", "file", "files", "readable", "compatible", "compatibility", "viewed", "view",
    "viewable", "viewer", "reader", "document", "documents", "form", "forms", "link", "links", "invite",
    "invitation", "join", "attend", "call", "meet", "meeting", "meetings", "email", "submit", "submitted",
    "submission", "submissions", "response", "responses", "proposal", "proposals", "quote", "quotes", "word",
    "excel", "powerpoint", "pdf", "maps", "earth", "docs", "drive", "folder", "upload", "uploaded",
})

# Words that cancel a single-word brand right before it (people, ships) or
# right after it (an address: "Arista Place", "Cherry Point").
BEFORE_DENY = frozenset({"poc", "contact", "mr", "mrs", "ms", "dr", "attn", "usns", "uss", "cgc", "mv", "usav",
                         "usnv", "hotel", "mcas", "fort", "ft", "lake", "mount", "mt", "port", "camp"})
AFTER_DENY = frozenset({
    "point", "creek", "river", "lake", "valley", "park", "street", "st", "road", "rd", "avenue", "ave", "blvd",
    "boulevard", "drive", "dr", "lane", "ln", "place", "pl", "way", "court", "suite", "county", "city",
    "heights", "springs", "hills", "island", "bay", "beach", "harbor", "airport", "depot", "national",
    "cemetery", "dam", "reservoir", "school", "elementary", "high", "university", "college",
})
STATES = frozenset({
    "al", "ak", "az", "ar", "ca", "co", "ct", "de", "dc", "fl", "ga", "hi", "id", "il", "in", "ia", "ks", "ky",
    "la", "me", "md", "ma", "mi", "mn", "ms", "mo", "mt", "ne", "nv", "nh", "nj", "nm", "ny", "nc", "nd", "oh",
    "ok", "or", "pa", "ri", "sc", "sd", "tn", "tx", "ut", "vt", "va", "wa", "wv", "wi", "wy", "pr", "gu",
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware", "florida",
    "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine",
    "maryland", "massachusetts", "michigan", "minnesota", "mississippi", "missouri", "montana", "nebraska",
    "nevada", "new", "north", "south", "ohio", "oklahoma", "oregon", "pennsylvania", "rhode", "tennessee",
    "texas", "utah", "vermont", "virginia", "washington", "west", "wisconsin", "wyoming", "puerto", "guam",
})
# Brand names in medical equipment (CT, MRI, ultrasound) are a different division
# from what TD SYNNEX sells.
MEDICAL = frozenset({"ct", "mri", "mr", "ultrasound", "xray", "x", "ray", "radiology", "patient", "patients",
                     "cytometry", "cytometer", "sorter", "aquilion", "endoscope", "endoscopy", "sonosite",
                     "cath", "fluoroscopy", "mammography", "biomedical", "hemodynamic", "healthcare", "dental",
                     "imaging", "scanner"})
NEXT_NUMBER_DENY = frozenset({"amd", "nec", "msi", "bmc", "sap"})

# Other ways notices name a line-card brand. Keyed by the vendor name exactly as
# it appears in the March 2026 line card. Mode is chosen by the same rules as
# the card's own names.
EXTRA_ALIASES: dict[str, list[str]] = {
    "CISCO": ["Cisco Systems", "Meraki"],
    "DELL": ["Dell Technologies", "Dell EMC", "PowerEdge", "OptiPlex"],
    "HP INC": ["HP", "Hewlett-Packard", "Hewlett Packard", "LaserJet", "EliteBook", "ProBook"],
    # Aruba is not listed separately from HPE. Do not treat "Aruba" / "Aruba Networks"
    # as a shared-tier hit; it is a non-line-card gap (see the JSON gaps).
    "HP ENTERPRISE": ["HPE", "Hewlett Packard Enterprise", "Hewlett-Packard Enterprise", "ProLiant"],
    "PALO ALTO": ["Palo Alto Networks"],
    "LENOVO": ["ThinkPad", "ThinkCentre", "ThinkStation"],
    "FORTINET": ["FortiGate"],
    "MICROSOFT": ["Microsoft 365"],
    "AWS": ["Amazon Web Services"],
    "CA": ["CA Technologies"],
    "TRENDMICRO": ["Trend Micro"],
    "TMOBILE": ["T-Mobile"],
    "CHECKPOINT": ["Check Point Software", "Check Point"],
    "GIGA-BYTE": ["Gigabyte"],
    "SMART": ["SMART Technologies", "SMART Board"],
    "QUANTUM": ["Quantum Corporation"],
    "MICRON": ["Micron Technology"],
    "MICROCHIP": ["Microchip Technology"],
    "JUNIPER NETWORKS": ["Juniper"],
    "BARRACUDA NETWORKS": ["Barracuda"],
    "RUCKUS WIRELESS": ["Ruckus"],
    "VERITAS TECHNOLOGIES": ["Veritas"],
    "KINGSTON TECHNOLOGY": ["Kingston"],
    "AXIS": ["Axis Communications"],
    "ABSOLUTE": ["Absolute Software"],
    "PROGRESS": ["Progress Software"],
    "SIERRA": ["Sierra Wireless"],
    "FRONTIER": ["Frontier Communications"],
    "OVERLAND": ["Overland Tandberg"],
    "CORNERSTONE": ["Cornerstone OnDemand"],
    "ARLINGTON": ["Arlington Industries"],
    "META": ["Meta Quest", "Meta Platforms"],
    "NITRO": ["Nitro PDF", "Nitro Software"],
    "SEAGULL": ["Seagull Scientific"],
    "CATO": ["Cato Networks"],
    "WILSON": ["Wilson Electronics"],
    "LIND": ["Lind Electronics"],
    "SAMSON": ["Samson Technologies"],
    "PATRIOT": ["Patriot Memory"],
    "PING": ["Ping Identity"],
    "SCALE": ["Scale Computing"],
    "ZOOM": ["Zoom Video Communications"],
    "SCHNEIDER": ["Schneider Electric"],
    "RING CENTRAL": ["RingCentral"],
    "PEERLESS INDUSTRIES": ["Peerless-AV"],
    "LG": ["LG Electronics"],
    "F5": ["F5 Networks"],
    "INCASE DESIGNED BY MICROSOFT": ["Incase"],
    "NEXENTA BY DDN INC": ["Nexenta"],
}

# Words that cancel a guarded match nearby (another meaning of the same word).
DENY: dict[str, frozenset[str]] = {
    "hp": frozenset({"horsepower", "motor", "motors", "pump", "pumps", "engine", "engines", "compressor",
                     "blower", "fan", "fans", "hydraulic", "boiler", "generator", "outboard"}),
    "aws": frozenset({"weld", "welds", "welding", "welder", "welders", "d1", "cwi", "inspector"}),
    "nec": frozenset({"electrical", "code", "article", "nfpa", "electrician", "wiring", "conduit"}),
    "sap": frozenset({"special", "access", "program", "programs", "sapf", "sapco"}),
    "amd": frozenset({"macular", "degeneration", "retina", "retinal", "eye", "ophthalmology", "army", "medical"}),
    "lg": frozenset({"size", "sizes", "sm", "md", "xl", "xxl", "small", "medium", "large", "shirt", "shirts",
                     "uniform", "uniforms", "glove", "gloves"}),
    "f5": frozenset({"key", "tornado", "fujita"}),
    "msi": frozenset({"minority", "serving", "institution", "institutions", "hbcu", "moisture"}),
    "bmc": frozenset({"medical", "hospital", "boston"}),
    "palo alto": frozenset({"health", "care", "healthcare", "hospital", "medical", "va", "vamc", "california",
                            "ca", "city", "university", "veterans"}),
    "apple": frozenset({"juice", "orchard", "orchards", "valley", "tree", "trees", "pie", "fruit"}),
    "oracle": frozenset({"delphi"}),
    "zoom": frozenset({"lens", "lenses", "optical", "binocular", "binoculars", "telescope"}),
    "canon": frozenset({"law", "church"}),
    "intel": frozenset({"analyst", "analysts", "analysis", "officer", "intelligence", "military", "army",
                        "navy", "marine", "briefing"}),
    "juniper": frozenset({"tree", "trees", "berries", "berry", "shrub", "shrubs", "plant", "plants"}),
    "kingston": frozenset({"ny", "new", "jamaica", "ontario", "street", "road"}),
    "adobe": frozenset({"brick", "bricks", "wall", "walls", "building", "structure", "structures", "plaster",
                        "mud", "historic", "restoration", "repair", "stabilization"}),
    "hyundai": frozenset({"excavator", "excavators", "forklift", "forklifts", "loader", "loaders", "truck",
                          "trucks", "vehicle", "vehicles", "sedan"}),
    "yamaha": frozenset({"outboard", "outboards", "motor", "motors", "atv", "atvs", "boat", "boats",
                         "marine", "piano", "pianos"}),
    "polaris": frozenset({"atv", "atvs", "ranger", "rzr", "utv", "utvs", "vehicle", "vehicles", "snowmobile"}),
    "brother": frozenset({"sister", "family"}),
    "cherry": frozenset({"point", "picker", "pickers", "tree", "trees", "wood", "hardwood", "veneer", "blossom"}),
    "axis": frozenset({"mill", "mills", "milling", "cnc", "machining", "rotary", "lathe", "gimbal"}),
    "advantech": frozenset({"subfloor", "subflooring", "osb", "strand", "tongue", "groove", "huber", "decking",
                            "sheathing", "panel", "panels", "flooring", "plywood", "underlayment", "woods"}),
    "honeywell": frozenset({"aerospace", "aircraft", "avionics", "turbine", "engine", "engines", "cage"}),
    "dassault": frozenset({"falcon", "aircraft", "jet", "rafale", "aviation", "aviat"}),
    "ericsson": frozenset({"usns", "john", "ship", "vessel"}),
    "sage": frozenset({"publications", "publishing", "journal", "journals", "brush", "grouse"}),
    "bosch": frozenset({"engine", "sensor", "spark", "plug", "plugs", "injector", "brake", "automotive", "vehicle",
                        "dishwasher", "appliance", "appliances", "tool", "tools", "drill"}),
    "eaton": frozenset({"strainer", "hydraulic", "hydraulics", "hose", "hoses", "valve", "valves", "aerospace",
                        "fitting", "fittings", "transmission", "clutch"}),
    "acco": frozenset({"louden", "crane", "cranes", "hoist", "hoists", "chain"}),
    "tripwire": frozenset({"grapnel", "mine", "trap", "trip", "wire", "flare"}),
    "pny": frozenset({"navy", "yard", "philadelphia"}),
    "mettler": frozenset({"toledo"}) - frozenset({"toledo"}),
}
for _b in ("canon", "toshiba", "philips", "hitachi", "fujifilm", "sony", "samsung"):
    DENY[_b] = DENY.get(_b, frozenset()) | MEDICAL
DENY["hitachi"] |= {"xrf", "analyzer", "analyzers", "fluorescence", "battery", "batteries", "excavator",
                    "elevator", "elevators", "chemical", "microscope"}
DENY["canon"] |= {"law", "church"}

# Product words that make a guarded match count. Multi-word entries must appear
# in that order. "IT", "AV", "PA" and "PC" only count in UPPER CASE.
CONTEXT = [
    "computer", "computers", "computing", "laptop", "laptops", "notebook", "notebooks", "desktop", "desktops",
    "workstation", "workstations", "server", "servers", "storage", "nas", "san", "network", "networks",
    "networking", "switch", "switches", "router", "routers", "firewall", "firewalls", "wireless", "wifi",
    "access point", "access points", "ethernet", "software", "license", "licenses", "licensing", "licence",
    "licences", "subscription", "subscriptions", "saas", "cloud", "hardware", "it", "ict", "cyber",
    "cybersecurity", "printer", "printers", "printing", "toner", "cartridge", "cartridges", "copier", "copiers",
    "mfp", "multifunction", "scanner", "scanners", "barcode", "monitor", "monitors", "display", "displays",
    "projector", "projectors", "tablet", "tablets", "ipad", "ipads", "iphone", "iphones", "mac", "macbook",
    "macbooks", "imac", "smartphone", "smartphones", "voip", "telephony", "headset", "headsets", "webcam",
    "webcams", "camera", "cameras", "video", "conferencing", "av", "ups", "pdu", "pdus", "rack", "racks",
    "datacenter", "data center", "backup", "virtualization", "database", "databases", "erp", "crm", "endpoint",
    "endpoints", "antivirus", "appliance", "appliances", "keyboard", "keyboards", "mouse", "peripherals",
    "docking", "dock", "docks", "memory", "ssd", "ssds", "hdd", "processor", "processors", "cpu", "gpu",
    "linux", "java", "email", "pc", "pcs", "chromebook", "chromebooks", "oem", "brand", "manufacturer", "mfr",
    "model", "models", "sku", "equal", "reseller", "distributor", "warranty", "renewal", "renewals",
    "fiber", "cabling", "intercom", "paging", "speaker", "speakers", "amplifier", "amplifiers", "whiteboard",
    "kvm", "ssl", "vpn", "sd", "wan", "lan", "transceiver", "transceivers", "edr", "siem", "soc", "plm", "cad",
    "acrobat", "imagerunner", "imageclass", "eos", "xeon", "webinar", "webinars", "ebs", "fusion",
    "peoplesoft", "weblogic", "exadata", "label printer", "label printers", "govcloud", "hosting", "ec2", "s3",
    "cabinet", "cabinets", "pos", "point of sale", "raid", "controller", "controllers",
]
UPPER_ONLY_CONTEXT = frozenset({"it", "av", "pa", "pc", "pcs", "sd", "soc", "san", "nas"})
WINDOW = 2              # product word within this many words of a guarded name
DENY_WINDOW = 4

DISPLAY: dict[str, str] = {
    "HP INC": "HP", "HP ENTERPRISE": "HPE", "PALO ALTO": "Palo Alto Networks", "NETAPP": "NetApp",
    "VMWARE": "VMware", "SERVICENOW": "ServiceNow", "CROWDSTRIKE": "CrowdStrike", "TRENDMICRO": "Trend Micro",
    "TMOBILE": "T-Mobile", "D-LINK": "D-Link", "TP-LINK": "TP-Link", "GIGA-BYTE": "Gigabyte",
    "SONICWALL": "SonicWall", "WATCHGUARD": "WatchGuard", "CHECKPOINT": "Check Point", "STARTECH": "StarTech",
    "VIEWSONIC": "ViewSonic", "TRENDNET": "TRENDnet", "CYBERPOWER": "CyberPower", "LASTPASS": "LastPass",
    "NINJAONE": "NinjaOne", "DOCUSIGN": "DocuSign", "OTTERBOX": "OtterBox", "BRIGHTSIGN": "BrightSign",
    "CONNECTWISE": "ConnectWise", "TEAMVIEWER": "TeamViewer", "JETBRAINS": "JetBrains", "DIGICERT": "DigiCert",
    "HASHICORP": "HashiCorp", "CYBERARK": "CyberArk", "LOGRHYTHM": "LogRhythm", "LOGICMONITOR": "LogicMonitor",
    "AUTODESK": "Autodesk", "MCAFEE": "McAfee", "SUPERMICRO": "Supermicro", "IXSYSTEMS": "iXsystems",
    "IROBOT": "iRobot", "FIVE9": "Five9", "8X8": "8x8", "AT&T": "AT&T", "ZSCALER": "Zscaler", "QNAP": "QNAP",
    "SAP": "SAP", "IBM": "IBM", "AMD": "AMD", "AWS": "AWS", "LG": "LG", "NEC": "NEC", "MSI": "MSI", "PNY": "PNY",
    "HTC": "HTC", "BMC": "BMC", "C2G": "C2G", "F5": "F5", "ASUS": "ASUS", "BENQ": "BenQ", "IOGEAR": "IOGEAR",
    "CISCO": "Cisco", "DELL": "Dell", "SMART": "SMART Technologies", "RED HAT": "Red Hat", "RED SKY": "Red Sky",
    "RED GATE": "Redgate", "BLACK BOX": "Black Box", "HP INC.": "HP",
}
_LEGAL = re.compile(
    r"[\s,&]+(?:INC\.?|INCORPORATED|INCL|LLC\.?|L\.L\.C\.|CORP\.?|CORPORATION|CO\.?|LTD\.?|LIMITED|GMBH|PBC\.?"
    r"|SPA|OU|PTY|APS|NV|AG|USA|US|\(US\)|UK)\s*$", re.I)
_TOKEN = re.compile(r"[A-Za-z0-9]+")
_CHUNK = re.compile(r"\S+")
_MODEL_SKIP = re.compile(r"^(?:\d+(?:st|nd|rd|th)|fy\d+|q[1-4]|\d+x\d+|\d+(?:k|m|mm|cm|in|ft|lb|lbs|oz|gb|tb)?)$",
                         re.I)


# ------------------------------------------------------------------ the line card file

@lru_cache(maxsize=4)
def _load(path: str, mtime: float) -> dict:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def load(path: Optional[Path] = None) -> dict:
    """The parsed line card (cached in memory; re-read if the file changes)."""
    p = Path(path or LINECARD_PATH)
    return _load(str(p), p.stat().st_mtime)


@lru_cache(maxsize=4)
def _file_version(path: str, mtime: float) -> str:
    return hashlib.sha256(json.dumps(_load(path, mtime), sort_keys=True).encode()).hexdigest()[:16]


def data_version(data: Optional[dict] = None) -> str:
    if data is None:
        # cached per file and mtime: scoring asks for it on every supply notice
        p = LINECARD_PATH
        return _file_version(str(p), p.stat().st_mtime)
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]


def config(profile: Optional[dict]) -> Optional[dict]:
    """The profile's linecard block over DEFAULTS (None when disabled)."""
    raw = (profile or {}).get("linecard")
    raw = raw if isinstance(raw, dict) else {}
    if raw.get("enabled", True) is False:
        return None
    return {**DEFAULTS, **raw}


def config_from(profiles: Optional[dict]) -> Optional[dict]:
    """One setting for the whole scanner: the first profile with a linecard block
    (else the defaults). None when that profile turns it off."""
    if profiles is None:
        from .config import load_profiles
        profiles = load_profiles()
    for p in profiles.values():
        if isinstance(p.get("linecard"), dict):
            return config(p)
    return dict(DEFAULTS)


# ------------------------------------------------------------------ text helpers

def _norm(text: str) -> str:
    t = unicodedata.normalize("NFKC", text or "")
    return t.replace("’", "'").replace("‘", "'")


def _key(text: str) -> str:
    return " ".join(t.lower() for t in _TOKEN.findall(_norm(text)))


def display_name(name: str) -> str:
    """How a line-card name reads in the dashboard: 'CISCO' -> 'Cisco'."""
    if name in DISPLAY:
        return DISPLAY[name]
    words = {"THE", "AND", "FOR", "BY", "OF", "ONE", "TOP", "JOY", "MAN", "MEN", "MAX", "SKY", "RED", "BOX", "GO",
             "BUY", "CAN", "AM", "AT", "IN", "MY", "OWL", "RAM", "NEW", "BIG", "CO"}
    out = []
    for w in name.split(" "):
        core = re.sub(r"[^A-Za-z0-9]", "", w)
        if len(core) <= 3 and core.upper() not in words:
            out.append(w)
        else:
            out.append("-".join(p[:1].upper() + p[1:].lower() for p in w.split("-")))
    return " ".join(out)


def _strip_legal(name: str) -> str:
    prev = None
    s = name.strip()
    while prev != s:
        prev = s
        s = _LEGAL.sub("", s).strip(" ,&")
    return s


def name_aliases(name: str) -> list[str]:
    """Names to look for, from one line-card entry: legal suffixes dropped,
    "DBA" split into both names, "(...)" dropped."""
    n = _norm(name)
    parts = re.split(r"\s*\(?\bDBA\b:?\s*", n, flags=re.I)
    out: list[str] = []
    for p in parts:
        p = re.sub(r"\([^)]*\)?", " ", p)           # "(ESD)", "(US)", a dangling "(" from DBA
        p = re.sub(r"\s+", " ", p.replace(")", " ")).strip(" ,")
        p = _strip_legal(p)
        if not p:
            continue
        out.append(p)
    seen, uniq = set(), []
    for a in out:
        k = _key(a)
        if k and k not in seen:
            seen.add(k)
            uniq.append(a)
    return uniq


def mode_for(alias: str) -> Optional[str]:
    """How strictly one alias is matched (None = never on its own)."""
    toks = _TOKEN.findall(_norm(alias))
    if not toks:
        return None
    key = " ".join(t.lower() for t in toks)
    if key in BLOCKED:
        return None
    if len(toks) == 1:
        t = toks[0].lower()
        if len(t) <= 3:
            if t not in SAFE_ACRONYMS:
                return None
            return "acronym" if t in UNIQUE_ACRONYMS else "acronym_guarded"
        return "guarded" if t in GUARDED else "any_case"
    if key in GUARDED:
        return "guarded"
    return "proper"


def _sep_pattern(sep: str) -> str:
    core = sep.strip()
    if core in ("", "-", "/"):
        return r"[\s\-/]+" if core else r"[\s\-]+"
    return r"\s*" + "".join(re.escape(c) + r"?" if c == "." else re.escape(c) for c in core) + r"\s*"


@dataclass(frozen=True)
class Alias:
    text: str
    tokens: tuple[str, ...]
    exact: tuple[str, ...]          # tokens as written (acronym modes compare these)
    mode: str
    kind: str                       # vendor | gap
    target: str                     # brand key (vendor) or gap key
    pattern: re.Pattern = field(compare=False)
    context: tuple[tuple[str, ...], ...] = ()
    deny: frozenset = frozenset()


def _alias(text: str, mode: str, kind: str, target: str, context=(), deny=frozenset()) -> Alias:
    t = _norm(text)
    spans = list(_TOKEN.finditer(t))
    pat = re.escape(spans[0].group())
    for a, b in zip(spans, spans[1:]):
        pat += _sep_pattern(t[a.end():b.start()]) + re.escape(b.group())
    return Alias(text=text, tokens=tuple(m.group().lower() for m in spans),
                 exact=tuple(m.group() for m in spans), mode=mode, kind=kind, target=target,
                 pattern=re.compile(pat, re.I), context=tuple(context), deny=frozenset(deny))


def _phrases(words: Iterable[str]) -> list[tuple[str, ...]]:
    return [tuple(_key(w).split()) for w in words if _key(w)]


CONTEXT_PHRASES = _phrases(CONTEXT)


@dataclass
class Matcher:
    """Every alias, indexed by its first word."""
    brands: dict[str, dict]                          # brand key -> {name, display, channel, channels, listed_as}
    gaps: dict[str, dict]                            # gap key -> gap entry
    index: dict[str, list[Alias]]

    def match(self, text: str) -> list[tuple[Alias, str]]:
        """(alias, matched text) for every match in one piece of text, longest first."""
        t = _norm(text)
        toks = list(_TOKEN.finditer(t))
        if not toks:
            return []
        low = [m.group().lower() for m in toks]
        model = _model_flags(t, toks)
        hits: list[tuple[int, int, Alias]] = []
        for i, w in enumerate(low):
            for al in self.index.get(w, ()):
                n = len(al.tokens)
                if tuple(low[i:i + n]) != al.tokens:
                    continue
                span = t[toks[i].start():toks[i + n - 1].end()]
                if not al.pattern.fullmatch(span):
                    continue
                if _accept(al, toks, low, model, i, i + n):
                    hits.append((i, i + n, al))
        hits.sort(key=lambda h: (-(h[1] - h[0]), h[0]))
        taken: list[tuple[int, int]] = []
        out = []
        for a, b, al in hits:
            if any(a < y and x < b for x, y in taken):
                continue
            taken.append((a, b))
            out.append((al, t[toks[a].start():toks[b - 1].end()]))
        return out


def _model_flags(t: str, toks: list) -> list[bool]:
    """True for words that are part of a model or part number ("P3265", "PA-440", "ZT411")."""
    flags = [False] * len(toks)
    j = 0
    for ch in _CHUNK.finditer(t):
        c = ch.group().strip(".,;:()[]\"'")
        is_model = bool(re.search(r"[A-Za-z]", c) and re.search(r"\d", c)) and len(c) >= 3 and not _MODEL_SKIP.match(c)
        while j < len(toks) and toks[j].start() < ch.end():
            if toks[j].start() >= ch.start():
                flags[j] = is_model
            j += 1
    return flags


def _proper(toks: list, a: int, b: int) -> bool:
    """Every word starts with a capital letter (or a digit): Title Case or UPPER CASE."""
    return all(not toks[k].group()[0].isalpha() or toks[k].group()[0].isupper() for k in range(a, b))


def _near(low: list[str], a: int, b: int, n: int) -> tuple[int, int]:
    """Token range reaching n words before a and after b; bare numbers ("LG 55 inch") don't count."""
    lo, left = a, n
    while lo > 0 and left:
        lo -= 1
        left -= 0 if low[lo].isdigit() else 1
    hi, right = b, n
    while hi < len(low) and right:
        right -= 0 if low[hi].isdigit() else 1
        hi += 1
    return lo, hi


def _has_context(al: Alias, toks: list, low: list[str], model: list[bool], a: int, b: int) -> bool:
    lo, hi = _near(low, a, b, WINDOW)
    idx = [k for k in range(lo, hi) if not a <= k < b]
    if any(model[k] for k in idx):
        return True
    phrases = CONTEXT_PHRASES + list(al.context)
    for k in idx:
        for ph in phrases:
            n = len(ph)
            if tuple(low[k:k + n]) != ph or k + n > hi or (k < a < k + n):
                continue
            if n == 1 and ph[0] in UPPER_ONLY_CONTEXT and not toks[k].group().isupper():
                continue
            return True
    return False


def _denied(al: Alias, low: list[str], a: int, b: int) -> bool:
    if not al.deny:
        return False
    lo, hi = max(0, a - DENY_WINDOW), min(len(low), b + DENY_WINDOW)
    return any(low[k] in al.deny for k in range(lo, hi) if not a <= k < b)


def _after_number(low: list[str], a: int) -> bool:
    return a > 0 and (low[a - 1].isdigit() or low[a - 1] in ("one", "two", "three", "half"))


def _hp_followed_by_enterprise(al: Alias, low: list[str], b: int) -> bool:
    """'HP Enterprise' / 'HP E' is HPE (shared), never the HP Inc alias 'HP'."""
    return (al.kind == "vendor" and al.tokens == ("hp",) and b < len(low)
            and low[b] in {"enterprise", "e"})


def _accept(al: Alias, toks: list, low: list[str], model: list[bool], a: int, b: int) -> bool:
    if _hp_followed_by_enterprise(al, low, b):
        return False
    m = al.mode
    if m == "any_case":
        return True
    if m in ("acronym", "acronym_guarded"):
        if tuple(toks[k].group() for k in range(a, b)) != tuple(e.upper() for e in al.exact):
            return False
        if _after_number(low, a):
            return False
        if m == "acronym":
            return True
        return _has_context(al, toks, low, model, a, b) and not _denied(al, low, a, b)
    if not _proper(toks, a, b):
        return False
    if m == "proper":
        return not _denied(al, low, a, b)
    return _has_context(al, toks, low, model, a, b) and not _denied(al, low, a, b)


def build_matcher(data: dict, extra_gaps: Optional[list] = None,
                  extra_aliases: Optional[dict] = None) -> Matcher:
    """Index every line-card name and gap alias (pure: no DB)."""
    brands: dict[str, dict] = {}
    by_name: dict[str, str] = {}
    for v in data.get("vendors") or []:
        names = name_aliases(v["name"])
        if not names:
            continue
        key = _key(names[0])
        b = brands.setdefault(key, {"name": v["name"], "display": display_name(v["name"]), "channels": [],
                                    "listed_as": [], "aliases": []})
        if v["channel"] not in b["channels"]:
            b["channels"].append(v["channel"])
        b["listed_as"].append(v["name"])
        by_name[v["name"]] = key
        for a in names:
            if a not in b["aliases"]:
                b["aliases"].append(a)
    for b in brands.values():
        chans = b["channels"]
        b["channel"] = "shared" if ("shared" in chans or len(chans) > 1) else chans[0]
    extras = {**EXTRA_ALIASES}
    for name, more in (extra_aliases or {}).items():
        extras[name] = list(extras.get(name, [])) + [m for m in (more or []) if isinstance(m, str)]
    index: dict[str, list[Alias]] = {}

    def add(al: Alias) -> None:
        lst = index.setdefault(al.tokens[0], [])
        if not any(x.tokens == al.tokens and x.target == al.target for x in lst):
            lst.append(al)

    for key, b in brands.items():
        for a in b["aliases"]:
            mode = mode_for(a)
            if mode:
                add(_alias(a, mode, "vendor", key, deny=DENY.get(_key(a), frozenset())))
    for name, more in extras.items():
        key = by_name.get(name)
        if key is None:
            continue
        for a in more:
            if not _key(a):
                continue
            mode = mode_for(a)
            if mode:
                add(_alias(a, mode, "vendor", key, deny=DENY.get(_key(a), frozenset())))
    gaps: dict[str, dict] = {}
    for g in list(data.get("non_linecard_gaps") or []) + list(extra_gaps or []):
        if not isinstance(g, dict) or not g.get("key"):
            continue
        gk = str(g["key"])
        gaps[gk] = g
        ctx = _phrases(g.get("context_words") or [])
        deny = frozenset(_key(w) for w in (g.get("deny_words") or []) if _key(w))
        for a in g.get("aliases") or []:
            if _key(a):
                add(_alias(a, "any_case" if len(_key(a).split()) > 1 else "proper", "gap", gk, deny=deny))
        for a in g.get("context_aliases") or []:
            if _key(a):
                add(_alias(a, "guarded", "gap", gk, context=ctx, deny=deny))
    return Matcher(brands=brands, gaps=gaps, index=index)


@lru_cache(maxsize=8)
def _matcher_cached(version: str, extra_gaps: str, extra_aliases: str) -> Matcher:
    return build_matcher(load(), json.loads(extra_gaps), json.loads(extra_aliases))


def matcher(cfg: Optional[dict] = None) -> Matcher:
    cfg = cfg or DEFAULTS
    return _matcher_cached(data_version(), json.dumps(cfg.get("extra_gaps") or [], sort_keys=True),
                           json.dumps(cfg.get("extra_aliases") or {}, sort_keys=True))


# ------------------------------------------------------------------ tagging (pure)

def vendor_tier(v: dict) -> str:
    """direct / shared / none for one matched vendor. Channel stays as parsed."""
    t = v.get("tier")
    if t in TIERS:
        return t
    return CHANNEL_TIER.get(v.get("channel") or "", "none")


def split_tiers(vendors: list[dict]) -> tuple[str, list[dict], list[dict]]:
    """Overall tier, Direct brands, Shared/DLT brands. Direct wins when both match."""
    direct: list[dict] = []
    shared: list[dict] = []
    for v in vendors:
        t = vendor_tier(v)
        v["tier"] = t
        if t == "direct":
            direct.append(v)
        elif t == "shared":
            shared.append(v)
    overall = "direct" if direct else "shared" if shared else "none"
    return overall, direct, shared


# Submission and meeting boilerplate that names a brand without buying it:
# "submit in Microsoft Word or Adobe PDF", "pricing in Microsoft Excel", "a
# Microsoft Teams call", "Google Chrome". Removed before matching unless a
# purchase word follows within three words ("Microsoft Office 365 licenses").
_PURCHASE = r"(?!(?:[\s\-/]+[\w.+]+){0,3}?[\s\-/]+(?:licen[cs]es?|subscriptions?|seats?|renewals?|software|users?|upgrades?|maintenance|support)\b)"
_BOILERPLATE = re.compile(
    r"\b(?:Microsoft|MS)\s+(?:Word|Excel|PowerPoint|Teams|Outlook|Edge|Forms|Office)\b" + _PURCHASE
    + r"|\bAdobe\s+(?:Acrobat\s+)?(?:Reader|PDF|Acrobat)\b" + _PURCHASE
    + r"|\bGoogle\s+(?:Chrome|Meet|Docs|Drive|Maps|Forms|Earth)\b" + _PURCHASE,
    re.I)
DOC_TEXT_MAX = 200_000          # attachment text read per notice (the start of each file first)
SCRUBBED_FIELDS = ("description", "documents")


def scrub_boilerplate(text: str) -> str:
    """Text with submission / meeting boilerplate brand mentions blanked out."""
    return _BOILERPLATE.sub(" ", text or "")


def tag_text(fields: dict[str, str], m: Matcher) -> dict:
    """Line-card vendors and gaps named in these pieces of text ({source: text})."""
    vendors: dict[str, dict] = {}
    gaps: dict[str, dict] = {}
    for source, text in fields.items():
        if not text:
            continue
        if source in SCRUBBED_FIELDS:      # a title or a line item is the thing bought
            text = scrub_boilerplate(text)
        for al, said in m.match(text):
            if al.kind == "vendor":
                b = m.brands[al.target]
                tier = CHANNEL_TIER.get(b["channel"], "none")
                v = vendors.setdefault(al.target, {
                    "name": b["name"], "display": b["display"], "channel": b["channel"],
                    "tier": tier,
                    "channel_label": CHANNEL_SHORT.get(b["channel"], b["channel"]), "channels": list(b["channels"]),
                    "listed_as": list(b["listed_as"]), "matched_as": [], "sources": []})
            else:
                g = m.gaps[al.target]
                v = gaps.setdefault(al.target, {
                    "key": al.target, "name": g.get("name") or al.target, "note": g.get("note") or "",
                    "matched_as": [], "sources": []})
            if al.text not in v["matched_as"]:
                v["matched_as"].append(al.text)
            if source not in v["sources"]:
                v["sources"].append(source)
    order = {"title": 0, "description": 1, "line_items": 2, "documents": 3}
    rank = lambda v: (min(order.get(s, 9) for s in v["sources"]), v.get("display") or v["name"])  # noqa: E731
    ranked = sorted(vendors.values(), key=rank)
    tier, direct, shared = split_tiers(ranked)
    return {"vendors": ranked, "gaps": sorted(gaps.values(), key=rank),
            "line_card_tier": tier, "matched_direct": direct, "matched_shared": shared}


def parse_amount(v: Any) -> Optional[float]:
    """SAM's Award$ text ("$1,234.56") as a number; None when blank or not a number."""
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = re.sub(r"[^0-9.\-]", "", str(v))
    try:
        return float(s) if s not in ("", ".", "-") else None
    except ValueError:
        return None


def _money(v: float) -> str:
    return f"${v:,.0f}"


def credit_fit(est: Optional[dict], award_amount: Any, awards_result: Optional[dict],
               threshold: float = 25_000, value_cfg: Optional[dict] = None) -> dict:
    """Does the job fit the TD SYNNEX credit line? Pure; never invents a number.

    est: the value_estimates row (or None when the ladder has not run).
    Order: the ladder's estimate, else SAM's award amount, else award history
    (only when there is no ladder row at all; the ladder's own "unknown" stands).
    """
    from . import value
    thr = float(threshold)
    t = value.fmt(thr)
    low = high = None
    basis = confidence = source = None
    display = None
    if est and est.get("rung") not in (None, "unknown") and est.get("est_value_low") is not None:
        low = float(est["est_value_low"])
        high = float(est["est_value_high"]) if est.get("est_value_high") is not None else low
        basis, confidence, source = est.get("est_value_basis"), est.get("est_value_confidence"), "value_estimate"
        display = value.fmt_range(low, high)
    else:
        amt = parse_amount(award_amount)
        if amt is not None and amt > 0:
            low = high = amt
            basis, confidence, source = "award amount posted on SAM.gov", "HIGH", "award_amount"
            display = _money(amt)
        elif est is None and awards_result:
            e = value.ladder(None, awards_result, "bid", False, value_cfg or value.config({}) or value.DEFAULTS)
            if e.get("rung") != "unknown" and e.get("est_value_low") is not None:
                low, high = float(e["est_value_low"]), float(e["est_value_high"])
                basis = f"award history: {e['est_value_basis']}"
                confidence, source = e["est_value_confidence"], "award_history"
                display = value.fmt_range(low, high)
    if low is None:
        status, label = "unknown", "Credit Fit Unknown"
        summary = f"No value yet, so the {t} TD SYNNEX credit fit is unknown."
    elif high <= thr:
        status, label = "fits", f"{t} Credit Fit"
        summary = f"Fits the {t} TD SYNNEX credit line ({display})."
    elif low <= thr:
        status, label = "borderline", f"Near {t} Credit Limit"
        summary = f"May go past the {t} TD SYNNEX credit line ({display})."
    else:
        status, label = "over", f"Over {t} Credit"
        summary = f"Over the {t} TD SYNNEX credit line ({display})."
    return {"threshold": thr, "threshold_display": t, "status": status, "label": label,
            "value_low": low, "value_high": high, "display": display or "unknown", "basis": basis,
            "confidence": confidence or "UNKNOWN", "source": source, "summary": summary}


# ------------------------------------------------------------------ storage

def _inputs(conn, notice_id: str, cfg: dict) -> Optional[dict]:
    o = conn.execute(select(opportunities.c.title, opportunities.c.description, opportunities.c.award_amount,
                            opportunities.c.content_hash, opportunities.c.version)
                     .where(opportunities.c.notice_id == notice_id)).first()
    if o is None:
        return None
    docs = conn.execute(select(notice_documents.c.name, notice_documents.c.text, notice_documents.c.status)
                        .where(notice_documents.c.notice_id == notice_id)
                        .order_by(notice_documents.c.id)).all()
    est = conn.execute(select(value_estimates.c.rung, value_estimates.c.est_value_low,
                              value_estimates.c.est_value_high, value_estimates.c.est_value_basis,
                              value_estimates.c.est_value_confidence)
                       .where(value_estimates.c.notice_id == notice_id)).first()
    aw = conn.execute(select(award_lookups.c.result).where(award_lookups.c.notice_id == notice_id)).scalar()
    if not docs:
        # GPR / hand-added leads: the files scanner.attachments downloaded (Excel BOMs too)
        from .db import lead_attachments
        docs = [type("Doc", (), {"name": r.filename, "text": r.extracted_text, "status": "ok"})()
                for r in conn.execute(select(lead_attachments.c.filename, lead_attachments.c.extracted_text)
                                      .where(lead_attachments.c.notice_id == notice_id,
                                             lead_attachments.c.status == "parsed")
                                      .order_by(lead_attachments.c.id))]
    doc_text = "\n".join(d.name or "" for d in docs)
    if cfg.get("include_attachment_text"):
        texts = [(d.text or "") for d in docs if d.status == "ok" and d.text]
        per = max(DOC_TEXT_MAX // max(len(texts), 1), 5_000)
        doc_text = (doc_text + "\n" + "\n".join(t[:per] for t in texts))[:DOC_TEXT_MAX + 10_000]
    fields = {"title": o.title or "", "description": o.description or "", "documents": doc_text}
    items = summary_items(conn, notice_id, o.version)
    if items:
        fields["line_items"] = items
    return {"fields": fields,
            "est": dict(est._mapping) if est else None, "award_amount": o.award_amount, "awards": aw}


def summary_items(conn, notice_id: str, version: Optional[int] = None) -> str:
    """The summary's line items and brand-or-equal answer as one text ('' if none).
    Only a summary of the current notice version counts."""
    from .db import notice_summaries
    r = conn.execute(select(notice_summaries.c.summary, notice_summaries.c.notice_version)
                     .where(notice_summaries.c.notice_id == notice_id)).first()
    if not r or not isinstance(r.summary, dict) or (version is not None and r.notice_version != version):
        return ""
    lines = []
    for it in r.summary.get("line_items") or []:
        if isinstance(it, dict) and it.get("item"):
            lines.append(str(it["item"])[:300])
    boe = r.summary.get("brand_or_equal")
    if lines and isinstance(boe, str) and boe and boe != "not stated":
        lines.append(boe)
    return "\n".join(lines[:200])


def _hash(i: dict, cfg: dict, vcfg: Optional[dict]) -> str:
    parts = [MATCHER_VERSION, data_version(), {k: cfg.get(k) for k in sorted(DEFAULTS) if k != "max_per_cycle"},
             vcfg, i["fields"], i["est"], i["award_amount"], i["awards"]]
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


def value_config(profiles: Optional[dict] = None) -> Optional[dict]:
    """The value ladder settings (its spread rule also guards award-history credit fits)."""
    from . import value
    if profiles is None:
        from .config import load_profiles
        profiles = load_profiles()
    return next((c for c in (value.config(p) for p in profiles.values()) if c), None)


def _row(notice_id: str, i: dict, cfg: dict, vcfg: Optional[dict]) -> dict:
    tags = tag_text(i["fields"], matcher(cfg))
    fit = credit_fit(i["est"], i["award_amount"], i["awards"], cfg.get("credit_threshold", 25_000), vcfg)
    return {"notice_id": notice_id, "linecard_match": bool(tags["vendors"]), "has_gap": bool(tags["gaps"]),
            "line_card_tier": tags["line_card_tier"],
            "matched_vendors": tags["vendors"], "non_linecard_gaps": tags["gaps"],
            "credit_fit_status": fit["status"], "credit_fit": fit, "input_hash": _hash(i, cfg, vcfg),
            "computed_at": utcnow()}


def compute(notice_id: str, cfg: Optional[dict] = None, conn=None, vcfg: Any = "load") -> Optional[dict]:
    """The tag row for one notice from local data, without storing it."""
    cfg = cfg if cfg is not None else (config_from(None) or dict(DEFAULTS))
    if vcfg == "load":
        vcfg = value_config()
    if conn is None:
        with engine.connect() as c:
            i = _inputs(c, notice_id, cfg)
    else:
        i = _inputs(conn, notice_id, cfg)
    return None if i is None else _row(notice_id, i, cfg, vcfg)


def _store(conn, row: dict) -> None:
    values = {k: v for k, v in row.items() if k != "notice_id"}
    if conn.execute(select(notice_linecard_tags.c.notice_id)
                    .where(notice_linecard_tags.c.notice_id == row["notice_id"])).first():
        conn.execute(update(notice_linecard_tags)
                     .where(notice_linecard_tags.c.notice_id == row["notice_id"]).values(**values))
    else:
        conn.execute(insert(notice_linecard_tags).values(**row))


# Dec 26: rows computed for a read-only list but not saved, reused while the
# notice's inputs (same hash as the stored rows use) are unchanged.
_FRESH: dict[str, tuple[str, dict]] = {}
_FRESH_MAX = 5000


def clear_cache() -> None:
    _FRESH.clear()


def _fresh_row(conn, notice_id: str, cfg: dict, vcfg: Optional[dict]) -> Optional[dict]:
    i = _inputs(conn, notice_id, cfg)
    if i is None:
        return None
    h = _hash(i, cfg, vcfg)
    hit = _FRESH.get(notice_id)
    if hit is not None and hit[0] == h:
        return copy.deepcopy(hit[1])
    row = _row(notice_id, i, cfg, vcfg)
    if len(_FRESH) >= _FRESH_MAX:
        _FRESH.clear()
    _FRESH[notice_id] = (h, copy.deepcopy(row))
    return row


def refresh(notice_id: str, cfg: Optional[dict] = None, force: bool = False, vcfg: Any = "load") -> Optional[dict]:
    """Recompute one notice and store it if anything changed. Returns the API item.

    Dec 26: the lead page calls this on every view. When the stored row was made
    from the same inputs, it is returned as stored and the matcher does not run."""
    cfg = cfg if cfg is not None else config_from(None)
    if cfg is None:
        return None
    if vcfg == "load":
        vcfg = value_config()
    with engine.connect() as conn:
        i = _inputs(conn, notice_id, cfg)
        if i is None:
            return None
        stored = conn.execute(select(notice_linecard_tags)
                              .where(notice_linecard_tags.c.notice_id == notice_id)).first()
    if (not force and stored is not None and stored.input_hash == _hash(i, cfg, vcfg)
            and stored.line_card_tier in TIERS):
        return item(dict(stored._mapping), stored=True)
    row = _row(notice_id, i, cfg, vcfg)
    with engine.begin() as conn:
        _store(conn, row)
    _FRESH.pop(notice_id, None)
    return item(row, stored=True)


def run(profiles: Optional[dict] = None, notice_ids: Optional[list[str]] = None, force: bool = False,
        limit: Optional[int] = None, echo: Optional[Callable[[str], None]] = None) -> dict:
    """Tag every notice whose inputs changed (all of them with force=True).

    Newest notices first. A scan cycle stops at ``max_per_cycle`` changed
    notices; the rest are picked up next cycle. Never touches the lead itself."""
    cfg = config_from(profiles)
    stats = {"notices": 0, "updated": 0, "unchanged": 0, "linecard_match": 0, "has_gap": 0,
             **{s: 0 for s in CREDIT_STATUSES}, **{f"tier_{s}": 0 for s in TIERS}}
    if cfg is None:
        return {**stats, "disabled": True}
    cap = limit if limit is not None else int(cfg.get("max_per_cycle") or 0)
    vcfg = value_config(profiles)
    with engine.connect() as conn:
        if notice_ids is None:
            ids = list(conn.execute(select(opportunities.c.notice_id)
                                    .order_by(opportunities.c.updated_at.desc(), opportunities.c.notice_id))
                       .scalars())
        else:
            ids = list(notice_ids)
        prev = dict(conn.execute(select(notice_linecard_tags.c.notice_id, notice_linecard_tags.c.input_hash)).all())
        for nid in ids:
            if cap and stats["updated"] >= cap:
                stats["deferred"] = len(ids) - stats["notices"]
                break
            stats["notices"] += 1
            i = _inputs(conn, nid, cfg)
            if i is None:
                continue
            if not force and prev.get(nid) == _hash(i, cfg, vcfg):
                stats["unchanged"] += 1
                continue
            row = _row(nid, i, cfg, vcfg)
            with engine.begin() as w:
                _store(w, row)
            stats["updated"] += 1
            stats["linecard_match"] += int(row["linecard_match"])
            stats["has_gap"] += int(row["has_gap"])
            stats[row["credit_fit_status"]] += 1
            stats[f"tier_{row['line_card_tier']}"] += 1
            if echo:
                echo(f"{nid}: {summary_line(item(row))}")
    return stats


# ------------------------------------------------------------------ reading

def _with_tiers(base: dict, vendors: list[dict]) -> dict:
    tier, direct, shared = split_tiers(vendors)
    base["vendors"] = vendors
    base["line_card_tier"] = tier
    base["matched_direct"] = direct
    base["matched_shared"] = shared
    return base


def item(row: Optional[dict], stored: bool = True) -> dict:
    """The `linecard` block in API responses (clean defaults when row is None).

    `linecard_match`, `vendors`, `gaps`, `channel` and `credit_fit` stay as they
    were. `line_card_tier`, `matched_direct` and `matched_shared` are added.
    """
    if row is None:
        fit = credit_fit(None, None, None, DEFAULTS["credit_threshold"])
        return _with_tiers(
            {"linecard_match": False, "has_gap": False, "gaps": [],
             "credit_fit": fit, "computed": False, "computed_at": None}, [])
    at = row.get("computed_at")
    return _with_tiers(
        {"linecard_match": bool(row.get("linecard_match")), "has_gap": bool(row.get("has_gap")),
         "gaps": list(row.get("non_linecard_gaps") or []),
         "credit_fit": row.get("credit_fit") or credit_fit(None, None, None, DEFAULTS["credit_threshold"]),
         "computed": bool(stored),
         "computed_at": as_utc(at).isoformat() if isinstance(at, datetime) else at},
        list(row.get("matched_vendors") or []))


def _rows(conn, ids: list[str]) -> dict[str, dict]:
    if not ids:
        return {}
    return {r.notice_id: dict(r._mapping) for r in conn.execute(
        select(notice_linecard_tags).where(notice_linecard_tags.c.notice_id.in_(ids)))}


def for_notices(ids: list[str]) -> dict[str, dict]:
    """Stored blocks for a page of notices.

    A notice with no row, or a row from before `line_card_tier` was stored, is
    computed for the response and not saved. Saving stays on the scan, on
    refresh, and on a filtered list (`ensure_tagged`), so a read-only call such
    as the command center does not write.
    """
    cfg = config_from(None)
    vcfg = value_config() if cfg is not None else None
    with engine.connect() as conn:
        rows = _rows(conn, list(ids))
        out = {}
        for nid in ids:
            row = rows.get(nid)
            if row is not None and row.get("line_card_tier") in TIERS:
                out[nid] = item(row)
            elif cfg is None:
                out[nid] = item(None)
            else:
                fresh = _fresh_row(conn, nid, cfg, vcfg)
                out[nid] = item(fresh, stored=False) if fresh else item(None)
    return out


def for_notice(notice_id: str, fresh: bool = True) -> dict:
    """One notice's block. With fresh=True a stale or missing row is recomputed
    and stored (cheap, local), like the value ladder on the lead page."""
    cfg = config_from(None)
    if cfg is None:
        return {**item(None), "enabled": False}
    if fresh:
        got = refresh(notice_id, cfg)
        if got is not None:
            return got
    return for_notices([notice_id]).get(notice_id) or item(None)


# How many notice ids are looked up and refreshed at a time. The opportunities
# filter has to finish every candidate before it applies line_card_tier, so this
# is a batch size, not a cap on the total.
TIER_BACKFILL_BATCH = 500


def ensure_tagged(ids: list[str], limit: Optional[int] = None) -> int:
    """Store tags for every notice in `ids` that has none yet, or no tier yet.

    A tier filter calls this with no limit, in batches, so a database tagged
    before `line_card_tier` existed is fully backfilled before the filter runs.
    Passing `limit` stops after that many writes for a caller that will continue
    later. Never rewrites the lead.
    """
    cfg = config_from(None)
    if cfg is None or not ids:
        return 0
    vcfg = value_config()
    pending = list(dict.fromkeys(ids))
    done = 0
    while pending:
        if limit is not None and done >= limit:
            break
        chunk = pending[:TIER_BACKFILL_BATCH]
        pending = pending[TIER_BACKFILL_BATCH:]
        with engine.connect() as conn:
            have = dict(conn.execute(
                select(notice_linecard_tags.c.notice_id, notice_linecard_tags.c.line_card_tier)
                .where(notice_linecard_tags.c.notice_id.in_(chunk))).all())
        todo = [i for i in chunk if have.get(i) not in TIERS]
        if limit is not None:
            todo = todo[:max(0, limit - done)]
        for nid in todo:
            # force: a row tagged before this column existed can share a hash once
            # the matcher is current and still have a null tier. Leads are not touched.
            refresh(nid, cfg, force=True, vcfg=vcfg)
        done += len(todo)
    return done


def summary_line(b: dict) -> str:
    """One plain-English line, e.g. for the CLI and the bots' brief."""
    parts = []
    if b.get("vendors"):
        parts.append("TD SYNNEX line card: " + ", ".join(
            f"{v['display']} ({v['channel_label']})" for v in b["vendors"]))
    if b.get("gaps"):
        parts.append("Not on TD SYNNEX: " + ", ".join(g["name"] for g in b["gaps"]))
    fit = b.get("credit_fit") or {}
    parts.append(fit.get("summary") or "Credit fit unknown.")
    return ". ".join(p.rstrip(".") for p in parts) + "."


def brief_lines(b: Optional[dict]) -> list[str]:
    """Plain-text lines for the bots' brief (scanner's own words, not agency text)."""
    if not b:
        return []
    meta = load().get("metadata") or {}
    when = meta.get("effective_date") or ""
    lines = []
    if b.get("vendors"):
        lines.append(f"LINE CARD (TD SYNNEX {when}): " + ", ".join(
            f"{v['display']} [{TIER_LABEL.get(v.get('tier') or vendor_tier(v), v.get('channel_label'))}]"
            for v in b["vendors"]))
        if b.get("line_card_tier"):
            lines.append(f"LINE CARD TIER: {TIER_LABEL.get(b['line_card_tier'], b['line_card_tier'])}.")
    if b.get("gaps"):
        for g in b["gaps"]:
            lines.append(f"NOT ON LINE CARD: {g['name']}. {g.get('note') or ''}".rstrip())
    fit = b.get("credit_fit") or {}
    lines.append(f"CREDIT FIT ({fit.get('threshold_display', '$25K')} TD SYNNEX credit): {fit.get('label')}"
                 + (f", {fit['display']} ({fit.get('confidence')})" if fit.get("status") != "unknown" else ""))
    if b.get("vendors") or b.get("gaps"):
        lines.append("These are sourcing hints from brand names in the notice, not a bid decision.")
    return lines


def info() -> dict:
    """What the line card is (for GET /linecard and the detail page)."""
    d = load()
    meta = dict(d.get("metadata") or {})
    cfg = config_from(None)
    return {"metadata": meta, "enabled": cfg is not None,
            "credit_threshold": (cfg or DEFAULTS).get("credit_threshold"),
            "channels": {k: {"label": CHANNEL_SHORT.get(k, k), "description": v}
                         for k, v in (meta.get("channels") or {}).items()},
            "non_linecard_gaps": [{"key": g.get("key"), "name": g.get("name"), "note": g.get("note")}
                                  for g in (d.get("non_linecard_gaps") or []) + list((cfg or {}).get("extra_gaps") or [])
                                  if isinstance(g, dict)]}


def stats() -> dict:
    tiers = {t: 0 for t in TIERS}
    shown = notice_linecard_tags.c.notice_id.notin_(hidden_select())
    with engine.connect() as conn:
        n = conn.execute(select(func.count()).select_from(notice_linecard_tags).where(shown)).scalar() or 0
        m = conn.execute(select(func.count()).select_from(notice_linecard_tags)
                         .where(notice_linecard_tags.c.linecard_match.is_(True), shown)).scalar() or 0
        for t, c in conn.execute(select(notice_linecard_tags.c.line_card_tier, func.count()).where(shown)
                                 .group_by(notice_linecard_tags.c.line_card_tier)):
            if t in tiers:
                tiers[t] = c
    return {"tagged": n, "linecard_match": m, "by_tier": tiers}
