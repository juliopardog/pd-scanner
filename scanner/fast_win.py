"""Purchase estimates and ranking signals shared by scoring and the board."""
import json
import math
import re

LIMIT = 25_000
SIGNAL = re.compile(r"\b(?:micro[\s-]?purchase[s]?|purchase[ -]cards?|GPC)\b", re.I)
CAP = re.compile(r"\b(?:under|below|sub|not to exceed|up to)[ -]*\$\s*([\d,]+(?:\.\d+)?)\s*(k)?\b", re.I)


def metadata(opp):
    raw = opp.get("raw_json")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, RecursionError):
            return {}
    return raw if isinstance(raw, dict) else {}


def amount(value):
    match = re.fullmatch(r"\$?\s*(\d+(?:,\d{3})*(?:\.\d+)?)\s*([kK]?)", str(value).strip())
    if match:
        number = float(match[1].replace(",", "")) * (1000 if match[2] else 1)
        if math.isfinite(number):
            return number
    return None


def estimate(opp, raw):
    for data in (opp, raw, raw.get("metadata")):
        if isinstance(data, dict):
            for key in ("estimated_value", "estimatedValue", "EstimatedValue", "Estimated Value", "estimated_amount", "estimatedAmount",
                        "estimated_contract_value", "estimatedCost"):
                if key not in data:
                    continue
                value = amount(data[key])
                if value is not None:
                    return value
    return None


def reason(opp, limit):
    raw = metadata(opp)
    value = estimate(opp, raw)
    if value:
        return f"estimated at ${value:,.2f}" if value <= limit else None
    text = " ".join(str(opp.get(k) or "") for k in
                    ("title", "description", "solicitation_number", "solicitation")) + " " + str(raw)
    if SIGNAL.search(text):
        return "micro-purchase or purchase card mentioned"
    for match in CAP.finditer(text):
        cap = amount(match[1] + (match[2] or ""))
        if cap and cap <= limit:
            return "stated purchase limit within credit line"
    return None


def enrich(opp, flags):
    raw = metadata(opp)
    value = estimate(opp, raw)
    opp["estimated_value"] = value
    opp["fast_win"] = "FAST_WIN" in (flags or []) or (value is not None and 0 < value <= LIMIT)
    if isinstance(raw.get("erate_bom"), dict):
        opp["erate_bom"] = raw["erate_bom"]
    return opp
