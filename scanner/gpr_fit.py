"""GPR fit filter, settings, and the GPR-vs-PDF close-time check.

An event "fits" when it is not on the exclusion list and its points reach
`gpr.fit.min_points`:

  category points   the GPR "Category Type" (e.g. Information Technology)
  NIGP points       best matching NIGP code: 5-digit exact, or 3-digit class
  keyword points    words in the title (x2), description and NIGP descriptions,
                    capped at `keyword_cap`

Jev (optional) gives a second opinion on borderline and keyword-matched
events: fit >= promote_at makes an event fit; fit < drop_below drops a
keyword-only match. All lists live in the profile YAML under `gpr:`.
"""
from __future__ import annotations

import copy
import re
from datetime import datetime, timezone
from typing import Any, Optional

from .gpr import ET

DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "schedule": {"time": "07:40", "weekdays_only": True},
    "prebid_alert": {"business_days": 3, "scope": "not_excluded", "optional_conferences": True},
    "fit": {
        "min_points": 15,
        "keyword_cap": 40,
        "category_types": {},
        "nigp": {},
        "keywords": {},
        "exclude": [],
        "jev": {"enabled": False, "promote_at": 75, "drop_below": 25, "min_points": 5, "max_per_run": 60},
    },
    "pdf_check": {"enabled": True, "max_files": 3, "max_mb": 8},
    "keep_html_days": 45,
    "refetch_tracked": True,
    # summary = one "gpr.daily" webhook per run (default); per_event = one per item; off
    "webhook": "summary",
}
WEBHOOK_MODES = ("summary", "per_event", "off")
SCOPES = ("all", "not_excluded", "fit")
GPR_KEYS = set(DEFAULTS)
FIT_KEYS = set(DEFAULTS["fit"])
JEV_KEYS = set(DEFAULTS["fit"]["jev"])


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict) and k not in ("category_types", "nigp", "keywords"):
            out[k] = _merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def settings_of(profile: dict) -> dict:
    """The profile's `gpr:` block with defaults filled in."""
    return _merge(DEFAULTS, (profile or {}).get("gpr") or {})


def gpr_profile(profiles: dict[str, dict]) -> tuple[Optional[str], Optional[dict]]:
    """The first profile with `gpr.enabled: true` (GPR is one shared feed)."""
    for pid, p in profiles.items():
        if ((p or {}).get("gpr") or {}).get("enabled"):
            return pid, p
    return None, None


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def check_config(cfg: Any) -> tuple[list[str], list[str]]:
    """(errors, warnings) for the `gpr:` block; used by check-profile."""
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(cfg, dict):
        return ["'gpr' must be a mapping"], []
    for k in cfg:
        if k not in GPR_KEYS:
            errors.append(f"unknown key gpr.{k} (known: {', '.join(sorted(GPR_KEYS))})")
    if "enabled" in cfg and not isinstance(cfg["enabled"], bool):
        errors.append(f"gpr.enabled must be true or false, got {cfg['enabled']!r}")
    if "webhook" in cfg and cfg["webhook"] not in WEBHOOK_MODES:
        errors.append(f"gpr.webhook must be one of {', '.join(WEBHOOK_MODES)}, got {cfg['webhook']!r}")
    sched = cfg.get("schedule")
    if sched is not None:
        if not isinstance(sched, dict):
            errors.append("gpr.schedule must be a mapping (time, weekdays_only)")
        else:
            t = str(sched.get("time", "07:40"))
            if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", t):
                errors.append(f"gpr.schedule.time must be HH:MM (24h, Eastern), got {t!r}")
            if "weekdays_only" in sched and not isinstance(sched["weekdays_only"], bool):
                errors.append("gpr.schedule.weekdays_only must be true or false")
    pa = cfg.get("prebid_alert")
    if pa is not None:
        if not isinstance(pa, dict):
            errors.append("gpr.prebid_alert must be a mapping")
        else:
            bd = pa.get("business_days", 3)
            if not isinstance(bd, int) or isinstance(bd, bool) or not 0 <= bd <= 15:
                errors.append(f"gpr.prebid_alert.business_days must be a whole number 0-15, got {bd!r}")
            if pa.get("scope", "not_excluded") not in SCOPES:
                errors.append(f"gpr.prebid_alert.scope must be one of {', '.join(SCOPES)}")
    fit = cfg.get("fit")
    if fit is not None:
        if not isinstance(fit, dict):
            errors.append("gpr.fit must be a mapping")
        else:
            for k in fit:
                if k not in FIT_KEYS:
                    errors.append(f"unknown key gpr.fit.{k} (known: {', '.join(sorted(FIT_KEYS))})")
            for k in ("min_points", "keyword_cap"):
                if k in fit and not _num(fit[k]):
                    errors.append(f"gpr.fit.{k} must be a number, got {fit[k]!r}")
            for k in ("category_types", "nigp", "keywords"):
                m = fit.get(k)
                if m is None:
                    continue
                if not isinstance(m, dict):
                    errors.append(f"gpr.fit.{k} must be a mapping of value: points")
                    continue
                for key, pts in m.items():
                    if not _num(pts):
                        errors.append(f"gpr.fit.{k}.{key} must be a number of points, got {pts!r}")
                    if k == "nigp" and not re.fullmatch(r"\d{3}|\d{5}", str(key)):
                        errors.append(f"gpr.fit.nigp: '{key}' must be a 3-digit class or 5-digit code (quote it)")
                    if k == "keywords" and (not isinstance(key, str) or not key.strip()):
                        errors.append(f"gpr.fit.keywords: {key!r} must be a word or phrase")
            ex = fit.get("exclude")
            if ex is not None:
                if not isinstance(ex, list):
                    errors.append("gpr.fit.exclude must be a list of words or regular expressions")
                else:
                    for pat in ex:
                        try:
                            re.compile(str(pat), re.I)
                        except re.error as e:
                            errors.append(f"gpr.fit.exclude: {pat!r} is not a valid pattern ({e})")
            jev = fit.get("jev")
            if jev is not None:
                if not isinstance(jev, dict):
                    errors.append("gpr.fit.jev must be a mapping")
                else:
                    for k in jev:
                        if k not in JEV_KEYS:
                            warnings.append(f"unknown key gpr.fit.jev.{k} is ignored")
                    for k in ("promote_at", "drop_below"):
                        if k in jev and (not _num(jev[k]) or not 0 <= jev[k] <= 100):
                            errors.append(f"gpr.fit.jev.{k} must be a number from 0 to 100")
            if not (fit.get("keywords") or fit.get("nigp") or fit.get("category_types")):
                warnings.append("gpr.fit has no keywords, NIGP codes or category types: nothing can fit")
    pc = cfg.get("pdf_check")
    if pc is not None and not isinstance(pc, dict):
        errors.append("gpr.pdf_check must be a mapping (enabled, max_files, max_mb)")
    kd = cfg.get("keep_html_days")
    if kd is not None and (not isinstance(kd, int) or isinstance(kd, bool) or kd < 1):
        errors.append(f"gpr.keep_html_days must be a whole number of days, got {kd!r}")
    return errors, warnings


# ------------------------------------------------------------------- fit ---

_RX_CACHE: dict[str, re.Pattern] = {}


def _kw_rx(word: str) -> re.Pattern:
    rx = _RX_CACHE.get(word)
    if rx is None:
        rx = re.compile(r"(?<![a-z0-9])" + re.escape(word.lower()).replace(r"\ ", r"[\s-]+") + r"(?![a-z0-9])")
        _RX_CACHE[word] = rx
    return rx


def _ex_rx(pat: str) -> re.Pattern:
    key = "ex:" + pat
    rx = _RX_CACHE.get(key)
    if rx is None:
        rx = re.compile(pat, re.I)
        _RX_CACHE[key] = rx
    return rx


def evaluate(event: dict, fit_cfg: dict) -> dict:
    """Rule-based fit. `event` needs title, description, category_type, nigp."""
    title = (event.get("title") or "").lower()
    desc = (event.get("description") or "").lower()
    nigp = event.get("nigp") or []
    nigp_text = " ".join((n.get("description") or "") for n in nigp).lower()
    reasons: list[str] = []
    excluded = None
    for pat in fit_cfg.get("exclude") or []:
        if _ex_rx(str(pat)).search(event.get("title") or ""):
            excluded = str(pat)
            reasons.append(f"excluded: title matches '{pat}'")
            break

    points = 0.0
    cat = (event.get("category_type") or "").strip()
    cat_pts = 0.0
    for name, pts in (fit_cfg.get("category_types") or {}).items():
        if cat and cat.lower() == str(name).lower():
            cat_pts = float(pts)
            if pts:
                reasons.append(f"{pts:+g} category {cat}")
    points += cat_pts

    best_nigp, best_label = 0.0, None
    nigp_map = {str(k): float(v) for k, v in (fit_cfg.get("nigp") or {}).items()}
    for n in nigp:
        code = str(n.get("code") or "")
        for key in (code, code[:3]):
            if key in nigp_map and nigp_map[key] > best_nigp:
                best_nigp, best_label = nigp_map[key], f"NIGP {code} {n.get('description') or ''}".strip()
    if best_label:
        reasons.append(f"{best_nigp:+g} {best_label}")
    points += best_nigp

    kw_pts = 0.0
    hits: list[str] = []
    for word, pts in sorted((fit_cfg.get("keywords") or {}).items(), key=lambda kv: -float(kv[1])):
        rx = _kw_rx(str(word))
        p = 0.0
        if rx.search(title):
            p = 2 * float(pts)
            hits.append(f"'{word}' in title")
        elif rx.search(desc):
            p = float(pts)
            hits.append(f"'{word}'")
        elif rx.search(nigp_text):
            p = float(pts) / 2
            hits.append(f"'{word}' in NIGP")
        kw_pts += p
    cap = float(fit_cfg.get("keyword_cap") or 40)
    if kw_pts:
        reasons.append(f"{min(kw_pts, cap):+g} keywords: {', '.join(hits[:8])}")
    points += min(kw_pts, cap)

    min_points = float(fit_cfg.get("min_points") or 15)
    fit = excluded is None and points >= min_points
    return {"fit": fit, "points": round(points, 1), "reasons": reasons, "excluded_by": excluded,
            "keyword_points": round(min(kw_pts, cap), 1), "lanes": lanes(title + " " + desc + " " + nigp_text)}


LANE_RX = {
    "flooring": re.compile(r"\b(floor|flooring|carpet|lvt|lvp|vinyl|vct|resilient|terrazzo|epoxy floor|tile)\b"),
    "painting_finishes": re.compile(r"\b(paint|painting|drywall|finishes|interior renovation|wall ?covering)\b"),
    "it_software": re.compile(r"\b(software|website|web development|web design|cloud|hosting|saas|"
                              r"information technology|cyber ?security|it services|database)\b"),
    "hardware_av": re.compile(r"\b(computers?|laptops?|desktops?|servers?|printers?|hardware|audio[- ]?visual|"
                              r"audiovisual|av system|displays?)\b"),
    "cabling_telecom": re.compile(r"\b(structured cabling|cabling|low voltage|fiber optic|telecom\w*|"
                                  r"telephone|voip|phone system|network)\b"),
}


def lanes(text: str) -> list[str]:
    t = text.lower()
    return [name for name, rx in LANE_RX.items() if rx.search(t)]


def jev_state(event: dict) -> str:
    nigp = "; ".join(f"{n.get('code')} {n.get('description')}" for n in event.get("nigp") or [])
    return "\n".join([
        f"TITLE: {event.get('title') or ''}",
        f"AGENCY: {event.get('agency_name') or ''} ({event.get('government_type') or 'Georgia'})",
        "SOURCE: Georgia Procurement Registry (state/local government bid, not federal)",
        f"CATEGORY: {event.get('category_type') or '-'}",
        f"NIGP CODES: {nigp or '-'}",
        "PLACE OF PERFORMANCE: Georgia",
        "",
        "DESCRIPTION:",
        (event.get("description") or "(none)")[:6000],
    ])


# --------------------------------------------------- GPR vs PDF close time ---

_MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september",
           "october", "november", "december"]
_TIME_RX = re.compile(r"\b(1[0-2]|0?[1-9])(?::([0-5]\d))?\s*(a\.?\s?m\.?|p\.?\s?m\.?)(?![a-z])|\b(noon)\b", re.I)
_DUE_RX = re.compile(r"due|deadline|receiv|submi|no later than|bid opening|opened|closing|close[sd]?\b", re.I)


def _date_patterns(local: datetime) -> list[re.Pattern]:
    m, d, y = local.month, local.day, local.year
    full, abbr = _MONTHS[m - 1], _MONTHS[m - 1][:3]
    month = rf"(?:{full}|{abbr}\.?)"
    return [
        re.compile(rf"\b{month}\s+0?{d}(?:st|nd|rd|th)?,?\s+{y}\b", re.I),
        re.compile(rf"\b0?{d}(?:st|nd|rd|th)?\s+(?:day\s+of\s+)?{month},?\s+{y}\b", re.I),
        re.compile(rf"\b0?{m}[/.-]0?{d}[/.-](?:{y}|{y % 100:02d})\b"),
    ]


def _to_minutes(m: re.Match) -> int:
    if m.group(4):
        return 12 * 60
    h = int(m.group(1)) % 12
    mi = int(m.group(2) or 0)
    if m.group(3).lower().startswith("p"):
        h += 12
    return h * 60 + mi


def _fmt_minutes(t: int) -> str:
    h, mi = divmod(t, 60)
    return f"{h % 12 or 12}:{mi:02d} {'PM' if h >= 12 else 'AM'}"


def find_pdf_close_time(text: str, closing_at: Optional[datetime]) -> Optional[dict]:
    """The time the document gives for the GPR closing DATE, near due/receipt wording.

    Returns {time: "1:00 PM", minutes, snippet} or None when the document never
    names that date with a time (we then show only the GPR time).
    """
    if not text or closing_at is None:
        return None
    if closing_at.tzinfo is None:
        closing_at = closing_at.replace(tzinfo=timezone.utc)
    local = closing_at.astimezone(ET)
    flat = re.sub(r"\s+", " ", text)
    best: Optional[tuple[int, int, str]] = None   # (distance, minutes, snippet)
    for rx in _date_patterns(local):
        for dm in rx.finditer(flat):
            lo, hi = max(0, dm.start() - 200), min(len(flat), dm.end() + 200)
            window = flat[lo:hi]
            if not _DUE_RX.search(window):
                continue
            for tm in _TIME_RX.finditer(window):
                pos = lo + tm.start()
                dist = abs(pos - dm.start())
                if dist > 160:
                    continue
                if best is None or dist < best[0]:
                    best = (dist, _to_minutes(tm), window.strip())
    if best is None:
        return None
    return {"time": _fmt_minutes(best[1]), "minutes": best[1], "snippet": best[2][:400]}


def discrepancy(closing_at: Optional[datetime], pdf: Optional[dict]) -> Optional[str]:
    """'GPR 8:00 AM ET vs PDF 1:00 PM ET' when the times differ; None otherwise."""
    if closing_at is None or not pdf or pdf.get("minutes") is None:
        return None
    if closing_at.tzinfo is None:
        closing_at = closing_at.replace(tzinfo=timezone.utc)
    local = closing_at.astimezone(ET)
    gpr_minutes = local.hour * 60 + local.minute
    if gpr_minutes == pdf["minutes"]:
        return None
    where = f" ({pdf['file']})" if pdf.get("file") else ""
    return (f"Close time differs: GPR says {_fmt_minutes(gpr_minutes)} ET, the solicitation document says "
            f"{pdf['time']}{where}. Verify with the buyer; use the earlier time.")
