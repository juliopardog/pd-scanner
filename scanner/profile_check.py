"""Check a scoring profile before it is used: python -m scanner check-profile [FILE ...]

A typo in config/profiles/*.yaml (a word where a number goes, `treshold:`,
maybe above interested) used to show up as a crash in the worker or as alerts
quietly stopping. This catches it first: in CI on every pull request, and later
before the app applies a profile change.

Errors make the command exit 1. Warnings are printed but pass.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

TOP_LEVEL = {
    "id", "name", "uei", "cage", "set_asides", "notice_types", "min_relevance",
    "min_days_to_respond", "tight_deadline_days", "documents", "jev", "geography",
    "tracks", "thresholds", "notify",
    "gpr",   # Georgia Procurement Registry source (scanner/gpr_fit.py validates it)
}
REQUIRED = ("id", "tracks", "thresholds")
TRACK_KEYS = {"label", "remote_ok", "naics", "psc_prefixes", "keywords", "negative_keywords"}
POINT_MAPS = ("naics", "psc_prefixes", "keywords", "negative_keywords")
JEV_KEYS = {"enabled", "mode", "promote_at", "drop_below", "max_per_cycle", "remote_it_pass", "company"}
DOC_KEYS = {"enabled", "weight", "min_mentions", "max_points", "negative_weight"}
THRESHOLD_KEYS = {"interested", "maybe", "instant_alert"}


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def check(profile: Any, name: str = "profile") -> tuple[list[str], list[str]]:
    """Return (errors, warnings) for one parsed profile."""
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(profile, dict):
        return [f"{name}: the file must be a YAML mapping (key: value lines)"], []

    for key in REQUIRED:
        if key not in profile:
            errors.append(f"missing required key '{key}'")
    for key in profile:
        if key not in TOP_LEVEL and not str(key).startswith("_"):
            errors.append(f"unknown top-level key '{key}' (typo?). Known keys: {', '.join(sorted(TOP_LEVEL))}")
    if "id" in profile and (not isinstance(profile["id"], str) or not profile["id"].strip()):
        errors.append("'id' must be a non-empty string")

    for key in ("min_relevance", "min_days_to_respond", "tight_deadline_days"):
        if key in profile and not _num(profile[key]):
            errors.append(f"'{key}' must be a number, got {profile[key]!r}")

    for key in ("set_asides", "notice_types"):
        m = profile.get(key)
        if m is None:
            continue
        if not isinstance(m, dict):
            errors.append(f"'{key}' must be a mapping of code: points")
            continue
        for code, pts in m.items():
            if not _num(pts):
                errors.append(f"{key}.{code} must be a number of points, got {pts!r}")
    if not profile.get("set_asides"):
        warnings.append("no set_asides listed: every set-aside notice will be rejected")

    th = profile.get("thresholds")
    if isinstance(th, dict):
        for k, v in th.items():
            if k not in THRESHOLD_KEYS:
                errors.append(f"unknown key thresholds.{k} (known: {', '.join(sorted(THRESHOLD_KEYS))})")
            elif not _num(v) or not 0 <= v <= 100:
                errors.append(f"thresholds.{k} must be a number from 0 to 100, got {v!r}")
        vals = {k: th[k] for k in THRESHOLD_KEYS if _num(th.get(k))}
        if "maybe" in vals and "interested" in vals and vals["maybe"] >= vals["interested"]:
            errors.append(f"thresholds.maybe ({vals['maybe']}) must be below thresholds.interested ({vals['interested']})")
        if "instant_alert" in vals and "interested" in vals and vals["instant_alert"] < vals["interested"]:
            warnings.append(f"thresholds.instant_alert ({vals['instant_alert']}) is below interested "
                            f"({vals['interested']}): only Interested notices are emailed instantly, so the "
                            "effective alert line is the interested threshold")
    elif th is not None:
        errors.append("'thresholds' must be a mapping")

    geo = profile.get("geography")
    if geo is not None:
        states = (geo or {}).get("states") if isinstance(geo, dict) else None
        if not isinstance(geo, dict) or not isinstance(states, dict):
            errors.append("geography.states must be a mapping of state code: points")
        else:
            for code, pts in states.items():
                if not (isinstance(code, str) and len(code) == 2 and code.isalpha()):
                    errors.append(f"geography.states: '{code}' is not a 2-letter state code")
                if not _num(pts):
                    errors.append(f"geography.states.{code} must be a number of points, got {pts!r}")

    docs = profile.get("documents")
    if docs is not None:
        if not isinstance(docs, dict):
            errors.append("'documents' must be a mapping")
        else:
            for k, v in docs.items():
                if k not in DOC_KEYS:
                    warnings.append(f"unknown key documents.{k} is ignored")
                elif k != "enabled" and not _num(v):
                    errors.append(f"documents.{k} must be a number, got {v!r}")

    jev = profile.get("jev")
    if jev is not None:
        if not isinstance(jev, dict):
            errors.append("'jev' must be a mapping")
        else:
            for k in jev:
                if k not in JEV_KEYS:
                    warnings.append(f"unknown key jev.{k} is ignored")
            if jev.get("mode") not in (None, "shadow", "active"):
                errors.append(f"jev.mode must be 'shadow' or 'active', got {jev.get('mode')!r}")
            for k in ("promote_at", "drop_below"):
                if k in jev and jev[k] is not None and (not _num(jev[k]) or not 0 <= jev[k] <= 100):
                    errors.append(f"jev.{k} must be a number from 0 to 100, got {jev[k]!r}")
            if _num(jev.get("promote_at")) and _num(jev.get("drop_below")) and jev["drop_below"] >= jev["promote_at"]:
                errors.append(f"jev.drop_below ({jev['drop_below']}) must be below jev.promote_at ({jev['promote_at']})")
            rp = jev.get("remote_it_pass")
            if rp is not None and (not _num(rp) or not 0 <= rp <= 1):
                errors.append(f"jev.remote_it_pass is a probability from 0 to 1, got {rp!r}")

    tracks = profile.get("tracks")
    if tracks is not None:
        if not isinstance(tracks, dict) or not tracks:
            errors.append("'tracks' must be a mapping with at least one business line")
        else:
            for tid, t in tracks.items():
                errors += _check_track(tid, t, warnings)

    notify = profile.get("notify")
    if isinstance(notify, dict):
        to = (notify.get("email") or {}).get("to")
        if to is not None and (not isinstance(to, list) or not all(isinstance(a, str) and "@" in a for a in to)):
            errors.append("notify.email.to must be a list of email addresses, e.g. [\"a@x.com\"]")
        ms = (notify.get("webhook") or {}).get("min_score")
        if ms is not None and not _num(ms):
            errors.append(f"notify.webhook.min_score must be a number, got {ms!r}")

    # ---- GPR source ----
    if "gpr" in profile:
        errors_gpr, warnings_gpr = _check_gpr(profile["gpr"])
        errors += errors_gpr
        warnings += warnings_gpr
    # ---- end GPR ----

    if not errors:
        warnings += _smoke(profile)
    return errors, warnings


# ---- GPR source (scanner/gpr_fit.py, scanner/business_days.py) ----------------
def _check_gpr(cfg: Any) -> tuple[list[str], list[str]]:
    from .business_days import check_file
    from .gpr_fit import check_config
    errors, warnings = check_config(cfg)
    if isinstance(cfg, dict) and cfg.get("enabled"):
        h_err, h_warn = check_file()
        errors += h_err
        warnings += h_warn
    return errors, warnings
# ---- end GPR -------------------------------------------------------------------


def _check_track(tid: str, t: Any, warnings: list[str]) -> list[str]:
    errors: list[str] = []
    if not isinstance(t, dict):
        return [f"tracks.{tid} must be a mapping"]
    for k in t:
        if k not in TRACK_KEYS:
            errors.append(f"unknown key tracks.{tid}.{k} (known: {', '.join(sorted(TRACK_KEYS))})")
    if "remote_ok" in t and not isinstance(t["remote_ok"], bool):
        errors.append(f"tracks.{tid}.remote_ok must be true or false, got {t['remote_ok']!r}")
    for m in POINT_MAPS:
        v = t.get(m)
        if v is None:
            continue
        if not isinstance(v, dict):
            errors.append(f"tracks.{tid}.{m} must be a mapping of value: points")
            continue
        for key, pts in v.items():
            if not _num(pts):
                errors.append(f"tracks.{tid}.{m}.{key} must be a number of points, got {pts!r}")
            elif pts < 0:
                errors.append(f"tracks.{tid}.{m}.{key} is negative ({pts}); put it under negative_keywords "
                              "with a positive number instead")
            if m == "naics" and not (str(key).isdigit() and 2 <= len(str(key)) <= 6):
                errors.append(f"tracks.{tid}.naics: '{key}' is not a NAICS code (2-6 digits; quote it)")
            if m in ("keywords", "negative_keywords") and (not isinstance(key, str) or not key.strip()):
                errors.append(f"tracks.{tid}.{m}: {key!r} must be a word or phrase (quote numbers)")
    kws = {str(k).lower() for k in (t.get("keywords") or {})}
    negs = {str(k).lower() for k in (t.get("negative_keywords") or {})}
    both = sorted(kws & negs)
    if both:
        warnings.append(f"tracks.{tid}: {', '.join(both)} is both a keyword and a negative keyword")
    if not (t.get("naics") or t.get("keywords")):
        warnings.append(f"tracks.{tid} has no NAICS codes and no keywords, so nothing can match it")
    return errors


def _smoke(profile: dict) -> list[str]:
    """Score a textbook notice for each track: it must not crash, and should be at
    least a 'maybe'. Catches thresholds or min_relevance set so high nothing passes."""
    from .scoring import score_notice
    warnings: list[str] = []
    now = datetime(2026, 1, 15, tzinfo=timezone.utc)
    set_asides = profile.get("set_asides") or {}
    set_aside = max(set_asides, key=lambda k: set_asides[k]) if set_asides else ""
    states = (profile.get("geography") or {}).get("states") or {}
    state = max(states, key=lambda k: states[k]) if states else None
    for tid, t in (profile.get("tracks") or {}).items():
        naics = max(t.get("naics") or {"": 0}, key=lambda k: (t.get("naics") or {}).get(k, 0))
        psc = max(t.get("psc_prefixes") or {"": 0}, key=lambda k: (t.get("psc_prefixes") or {}).get(k, 0))
        kw = max(t.get("keywords") or {"": 0}, key=lambda k: (t.get("keywords") or {}).get(k, 0))
        opp = {"notice_id": f"check-{tid}", "title": f"{kw} services".strip(),
               "description": f"The contractor shall provide {kw} services.", "type": "Solicitation",
               "base_type": "Solicitation", "set_aside_code": set_aside, "naics": str(naics) or None,
               "psc": str(psc) or None, "pop_state": state, "office_state": state, "active": "Yes",
               "response_deadline": now + timedelta(days=30)}
        try:
            s = score_notice(opp, profile, now)
        except Exception as e:  # a crash here would crash every scan
            raise SystemExit(f"scoring crashed on a sample {tid} notice: {type(e).__name__}: {e}")
        if s["bucket"] == "not_useful":
            warnings.append(f"a textbook {tid} notice (NAICS {naics}, '{kw}' in the title, {set_aside}, {state}) "
                            f"scores {s['score']:g} and is 'not useful' ({s['rejected_by'] or 'below maybe'}). "
                            "Thresholds or min_relevance may be too strict.")
    return warnings


def check_file(path: Path) -> tuple[list[str], list[str]]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        return [f"not valid YAML: {e}"], []
    return check(data, path.name)


def main(paths: list[Path] | None = None) -> int:
    from .config import PROFILE_DIR
    paths = paths or sorted(PROFILE_DIR.glob("*.yaml"))
    if not paths:
        print(f"No profiles found in {PROFILE_DIR}")
        return 1
    failed = False
    seen_ids: dict[str, Path] = {}
    for path in paths:
        errors, warnings = check_file(path)
        try:
            pid = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("id")
        except Exception:
            pid = None
        if pid and pid in seen_ids:
            errors.append(f"id '{pid}' is also used by {seen_ids[pid].name}; each profile needs its own id")
        if pid:
            seen_ids.setdefault(pid, path)
        status = "FAIL" if errors else "ok"
        print(f"{status:4}  {path}")
        for e in errors:
            print(f"      error:   {e}")
        for w in warnings:
            print(f"      warning: {w}")
        failed = failed or bool(errors)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main([Path(p) for p in sys.argv[1:]] or None))
