"""Check a scoring profile before it is used: python -m scanner check-profile [FILE ...]

A typo in config/profiles/*.yaml (a word where a number goes, `treshold:`,
maybe above interested) used to show up as a crash in the worker or as alerts
quietly stopping. This catches it first: in CI on every pull request, and later
before the app applies a profile change.

Errors make the command exit 1. Warnings are printed but pass.
"""
from __future__ import annotations

import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

TOP_LEVEL = {
    "id", "name", "uei", "cage", "set_asides", "notice_types", "min_relevance",
    "min_days_to_respond", "tight_deadline_days", "documents", "jev", "geography",
    "tracks", "thresholds", "notify", "intake", "watch", "document_gate", "site_visit_alerts", "value_ladder",
    "deadlines", "discovery", "award_intel", "linecard", "finalist", "prescreen",
    "gpr",   # Georgia Procurement Registry source (scanner/gpr_fit.py validates it)
}
# reason codes the document gate (Gap 4) can emit; document_gate.fail / .review must use these
GATE_CODES = {
    "SITE_VISIT_CONFLICT", "SITE_VISIT_MISSED", "SITE_VISIT_MULTIPLE_DATES", "SITE_VISIT_MANDATORY",
    "SITE_VISIT_OPTIONAL", "SITE_VISIT_UNCLEAR", "QUESTIONS_DEADLINE", "TOO_LARGE", "SIZE", "SMALL",
    "DAVIS_BACON", "DAVIS_BACON_AMBIGUOUS", "DAVIS_BACON_NOT_APPLICABLE", "SCA", "SCA_AMBIGUOUS",
    "SCA_NOT_APPLICABLE", "TOO_MANY_TRADES", "TEAMING_LEAD", "MULTI_TRADE", "DEADLINE", "DEADLINE_TIGHT",
}
GATE_SECTIONS = {
    "site_visit": ({"keyword", "optional", "mandatory", "stop_at"},
                   {"borrow_sentences": 0, "date_forward_chars": 1, "date_backward_chars": 0}),
    "magnitude": ({"context"}, {"context_chars": 1, "ignore_below": 0, "too_large": 1, "size": 1, "small": 0}),
    "labor_standards": ({"davis_bacon", "sca", "not_applicable", "applies"}, {}),
    "multi_trade": ({"new_building"}, {"doc_min_mentions": 1, "trades_with_size": 1, "min_sf": 0,
                                       "trades_any": 1, "review_at": 1}),
    "deadline": (set(), {"fail_days": 0, "flag_days": 0}),
}
GATE_KEYS = set(GATE_SECTIONS) | {"enabled", "questions", "flags", "fail", "review", "jev_second_opinion"}
SV_ALERT_KEYS = {"enabled", "business_days", "optional"}
WATCH_KEYS = {"enabled", "track_labels", "alert_labels", "sync_labels", "sync_interval_hours", "grace_days",
              "max_notices", "not_found_archive_after"}
VALUE_KEYS = {"enabled", "max_spread_ratio", "office_min_awards", "office_medium_awards", "agency_min_awards",
              "predecessor_from_likely_current", "resell_lanes", "resell_tracks", "resell_note", "needed"}
VALUE_NEEDED = {"capture", "bid", "resell"}
# award intelligence (scanner/award_intel.py DEFAULTS)
AWARD_INTEL_KEYS = {"enabled", "cache_days", "max_requests_per_cycle", "request_spacing_seconds", "max_retries",
                    "max_incumbents", "fiscal_years", "top_recipients", "recompete_watch", "subawards"}
RECOMPETE_KEYS = {"enabled", "min_months", "max_months", "naics", "sweep_pages", "max_details_per_cycle"}
SUBAWARD_KEYS = {"enabled", "per_award_limit", "search_limit", "max_primes", "max_subs_per_prime"}
DEADLINE_KEYS = {"enabled", "alert_labels", "thresholds", "date_only_time", "extract_chars", "extract"}
DEADLINE_EXTRACT = {"ORAL", "AMENDMENT_ACK"}
LINECARD_KEYS = {"enabled", "credit_threshold", "max_per_cycle", "include_attachment_text", "extra_gaps", "extra_aliases"}
WATCH_LABELS = {"interested", "not_interested", "research", "bid", "no_bid", "won", "lost", "cancelled"}
REQUIRED = ("id", "tracks", "thresholds")
TRACK_KEYS = {"label", "remote_ok", "no_set_aside", "naics", "psc_prefixes", "keywords", "negative_keywords",
              "guarded_keywords", "guarded_psc_prefixes", "product_exempt_negatives"}
POINT_MAPS = ("naics", "psc_prefixes", "keywords", "negative_keywords", "guarded_keywords", "guarded_psc_prefixes")
JEV_KEYS = {"enabled", "mode", "promote_at", "drop_below", "max_per_cycle", "remote_it_pass", "company",
            "never_drop_set_asides", "menu", "cots_it_min"}
MENU_KEYS = {"enabled", "mode", "lanes", "abstain_below", "abstain_margin"}
DOC_KEYS = {"enabled", "weight", "min_mentions", "max_points", "negative_weight"}
THRESHOLD_KEYS = {"interested", "maybe", "instant_alert"}
INTAKE_KEYS = {"hardware_only_541519", "sba_hardware_points", "uncertified_set_asides", "capture_types", "capture_phrases",
               "capture_phrase_opening_chars", "lanes", "naics_lanes", "excluded_naics",
               "flooring_rule", "review_flags", "out_of_capability", "non_fit_trades", "spin_required",
               "clearance_text", "restricted_vehicles"}
RESTRICTED_VEHICLE_KEYS = {"enabled", "held", "holders_only_regex", "mention_regex", "not_limited_regex"}
FINALIST_KEYS = {"enabled", "mode", "reject", "demote", "flag"}
FINALIST_BLOCKERS = {"clearance_required", "restricted_vehicle", "locked_channel", "bonding_required",
                     "taa_required", "section_889"}
CLEARANCE_TEXT_KEYS = {"enabled", "regex", "not_required_regex", "documents_flag"}
NON_FIT_KEYS = {"enabled", "trades", "protect_regex", "protect_naics", "protect_psc_prefixes",
                "protect_hardware_delivery", "strict_trades", "strict_protect_regex"}
SPIN_KEYS = {"enabled", "regex", "case_sensitive_regex", "sources"}
LANE_KEYS = {"label", "track", "geography", "flooring_dominant", "never_no_bid", "remote_regex",
             "delivery_regex", "title_regex", "states", "min_bucket",
             "delivery_naics", "delivery_psc_prefixes", "delivery_text_regex", "tight_deadline_days"}
LANE_GEOGRAPHY = {"onsite", "remote", "delivery", "states"}
# discovery re-aim (Dec 12 audit; scanner/scoring.py DISCOVERY_DEFAULTS): sub-block -> its keys
DISCOVERY_BLOCKS = {
    "hardware_psc": {"enabled", "points", "flag", "pscs"},
    "sba_hardware": {"enabled", "points", "flag", "set_aside_codes", "max_value"},
    "vet_set_aside": {"enabled", "points", "codes"},
    "va_nco7": {"enabled", "points", "flag", "solicitation_prefixes", "office_regex", "tracks", "naics"},
    "hubzone_watch": {"enabled", "points", "flag", "set_aside_codes", "text_regex", "tracks"},
    "low_priority_naics": {"enabled", "points", "flag", "naics", "flooring_track"},
    "fast_win": {"enabled", "points", "flag", "max_value"},
    "oem_resale": {"enabled", "points", "flag", "regex", "tracks", "partners_on_file"},
    "linecard_sourcing": {"enabled", "points", "flag", "gap_flag", "oem_points", "tracks"},
    "winnability": {"enabled", "points", "min_value", "max_value", "big_value", "big_points", "flag",
                    "quantity_max", "quantity_points", "delivery_days_ok", "delivery_points",
                    "fast_delivery_days", "fast_flag", "tracks"},
}
FLOORING_RULE_KEYS = {"title_regex", "exclude_title_regex", "min_description_matches",
                      "construction_naics_prefixes", "construction_psc_prefixes"}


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
            zip3 = geo.get("zip3")
            if zip3 is not None:
                errors += _check_zip3(zip3)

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
            nd = jev.get("never_drop_set_asides")
            if nd is not None and not (isinstance(nd, list) and all(isinstance(c, str) for c in nd)):
                errors.append(f"jev.never_drop_set_asides must be a list of set-aside codes, got {nd!r}")
            for k in ("remote_it_pass", "cots_it_min"):
                rp = jev.get(k)
                if rp is not None and (not _num(rp) or not 0 <= rp <= 1):
                    errors.append(f"jev.{k} is a probability from 0 to 1, got {rp!r}")
            mn = jev.get("menu")
            if mn is not None:
                if not isinstance(mn, dict):
                    errors.append("jev.menu must be a mapping")
                else:
                    for k in mn:
                        if k not in MENU_KEYS:
                            warnings.append(f"unknown key jev.menu.{k} is ignored")
                    if mn.get("mode", "shadow") != "shadow":
                        errors.append(f"jev.menu.mode can only be 'shadow' for now, got {mn.get('mode')!r}")
                    lanes = mn.get("lanes")
                    if lanes is not None and not (isinstance(lanes, dict) and len(lanes) >= 2 and all(
                            isinstance(k, str) and isinstance(v, str) and v.strip() for k, v in lanes.items())):
                        errors.append("jev.menu.lanes must map at least two lane names to a description")
                    for k in ("abstain_below", "abstain_margin"):
                        v = mn.get(k)
                        if v is not None and (not _num(v) or not 0 <= v <= 1):
                            errors.append(f"jev.menu.{k} is a probability from 0 to 1, got {v!r}")

    tracks = profile.get("tracks")
    if tracks is not None:
        if not isinstance(tracks, dict) or not tracks:
            errors.append("'tracks' must be a mapping with at least one business line")
        else:
            for tid, t in tracks.items():
                errors += _check_track(tid, t, warnings)

    intake = profile.get("intake")
    if intake is not None:
        errors += _check_intake(profile, intake, warnings)
    sa = profile.get("set_asides") if isinstance(profile.get("set_asides"), dict) else {}
    if "NONE" in sa and isinstance(tracks, dict) and not any(
            isinstance(t, dict) and t.get("no_set_aside") for t in tracks.values()):
        warnings.append("set_asides lists NONE but no track has no_set_aside: true, so no-set-aside "
                        "notices are still rejected")

    watch = profile.get("watch")
    if watch is not None:
        errors += _check_watch(watch)
    if profile.get("document_gate") is not None:
        errors += _check_document_gate(profile["document_gate"])
    if profile.get("deadlines") is not None:
        errors += _check_deadlines(profile["deadlines"])
    if profile.get("discovery") is not None:
        errors += _check_discovery(profile, profile["discovery"])
    if profile.get("value_ladder") is not None:
        errors += _check_value_ladder(profile, profile["value_ladder"])
    if profile.get("award_intel") is not None:
        errors += _check_award_intel(profile["award_intel"])
    if profile.get("linecard") is not None:
        errors += _check_linecard(profile["linecard"])
    if profile.get("finalist") is not None:
        errors += _check_finalist(profile["finalist"])
    if profile.get("site_visit_alerts") is not None:
        e, w = _check_site_visit_alerts(profile["site_visit_alerts"])
        errors += e
        warnings += w

    notify = profile.get("notify")
    if isinstance(notify, dict):
        to = (notify.get("email") or {}).get("to")
        if to is not None and (not isinstance(to, list) or not all(isinstance(a, str) and "@" in a for a in to)):
            errors.append("notify.email.to must be a list of email addresses, e.g. [\"a@x.com\"]")
        ms = (notify.get("webhook") or {}).get("min_score")
        if ms is not None and not _num(ms):
            errors.append(f"notify.webhook.min_score must be a number, got {ms!r}")
        evs = (notify.get("webhook") or {}).get("events")
        if evs is not None:
            from .notify import WEBHOOK_EVENTS
            if not isinstance(evs, list):
                errors.append("notify.webhook.events must be a list of event names")
            else:
                for ev in evs:
                    if ev not in WEBHOOK_EVENTS:
                        errors.append(f"notify.webhook.events: unknown event {ev!r} "
                                      f"(known: {', '.join(sorted(WEBHOOK_EVENTS))})")
        from .alerting import check_alerts_block, check_instant_within
        errors += check_alerts_block((notify.get("email") or {}).get("alerts"))
        errors += check_instant_within((notify.get("email") or {}).get("deadline_instant_within"))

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
    for flag in ("remote_ok", "no_set_aside"):
        if flag in t and not isinstance(t[flag], bool):
            errors.append(f"tracks.{tid}.{flag} must be true or false, got {t[flag]!r}")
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
            if m in ("keywords", "negative_keywords", "guarded_keywords") and (not isinstance(key, str) or not key.strip()):
                errors.append(f"tracks.{tid}.{m}: {key!r} must be a word or phrase (quote numbers)")
    kws = {str(k).lower() for k in (t.get("keywords") or {})}
    negs = {str(k).lower() for k in (t.get("negative_keywords") or {})}
    both = sorted(kws & negs)
    if both:
        warnings.append(f"tracks.{tid}: {', '.join(both)} is both a keyword and a negative keyword")
    pen = t.get("product_exempt_negatives")
    if pen is not None:
        if not (isinstance(pen, list) and all(isinstance(x, str) and x.strip() for x in pen)):
            errors.append(f"tracks.{tid}.product_exempt_negatives must be a list of negative keywords")
        else:
            missing = sorted({x.lower() for x in pen} - negs)
            if missing:
                warnings.append(f"tracks.{tid}.product_exempt_negatives: {', '.join(missing)} is not a negative keyword")
    if not (t.get("naics") or t.get("keywords")):
        warnings.append(f"tracks.{tid} has no NAICS codes and no keywords, so nothing can match it")
    return errors


def _regex_error(where: str, pattern: Any) -> list[str]:
    if not isinstance(pattern, str) or not pattern.strip():
        return [f"{where} must be a regular expression (quote it with single quotes)"]
    try:
        re.compile(pattern)
    except re.error as e:
        return [f"{where} is not a valid regular expression: {e}"]
    return []


def _str_list(where: str, v: Any) -> list[str]:
    if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
        return [f"{where} must be a list of strings, e.g. [\"A\", \"B\"] (quote numbers)"]
    return []


def _check_zip3(zip3: Any) -> list[str]:
    if not isinstance(zip3, dict):
        return ["geography.zip3 must be a mapping of state code: [[low, high], ...] ZIP3 ranges"]
    errors = []
    for code, ranges in zip3.items():
        if not (isinstance(code, str) and len(code) == 2 and code.isalpha()):
            errors.append(f"geography.zip3: '{code}' is not a 2-letter state code")
        ok = isinstance(ranges, list) and all(
            isinstance(r, list) and len(r) == 2 and all(isinstance(x, int) and not isinstance(x, bool)
                                                         and 0 <= x <= 999 for x in r) and r[0] <= r[1]
            for r in ranges)
        if not ok:
            errors.append(f"geography.zip3.{code} must be a list of [low, high] ranges of 3-digit ZIP "
                          f"prefixes (0-999, low <= high), got {ranges!r}")
    return errors


def _check_intake(profile: dict, intake: Any, warnings: list[str]) -> list[str]:
    """The intake widening rules (lanes, capture leads, review flags)."""
    if not isinstance(intake, dict):
        return ["'intake' must be a mapping"]
    errors: list[str] = []
    for k in intake:
        if k not in INTAKE_KEYS:
            errors.append(f"unknown key intake.{k} (known: {', '.join(sorted(INTAKE_KEYS))})")
    tracks = profile.get("tracks") if isinstance(profile.get("tracks"), dict) else {}
    set_asides = profile.get("set_asides") if isinstance(profile.get("set_asides"), dict) else {}
    types = profile.get("notice_types") if isinstance(profile.get("notice_types"), dict) else {}

    if not isinstance(intake.get("hardware_only_541519", False), bool):
        errors.append("intake.hardware_only_541519 must be true or false")
    points = intake.get("sba_hardware_points", 0)
    if not _num(points) or not 0 <= points <= 50:
        errors.append("intake.sba_hardware_points must be a number from 0 to 50")
    unc = intake.get("uncertified_set_asides")
    if unc is not None:
        errors += _str_list("intake.uncertified_set_asides", unc)
        if isinstance(unc, list):
            both = sorted({str(c) for c in unc} & {str(c) for c in set_asides})
            if both:
                errors.append(f"intake.uncertified_set_asides: {', '.join(both)} is also in set_asides "
                              "(certified and not certified at once?)")
    cap = intake.get("capture_types")
    if cap is not None:
        errors += _str_list("intake.capture_types", cap)
        for t in cap if isinstance(cap, list) else []:
            if isinstance(t, str) and t not in types:
                errors.append(f"intake.capture_types: '{t}' is not in notice_types, so it would be rejected first")
    phrases = intake.get("capture_phrases")
    if phrases is not None:
        errors += _str_list("intake.capture_phrases", phrases)
    opening = intake.get("capture_phrase_opening_chars")
    if opening is not None and (not _num(opening) or int(opening) < 1):
        errors.append("intake.capture_phrase_opening_chars must be a positive number")

    lanes = intake.get("lanes")
    lane_ids: set[str] = set()
    if lanes is not None:
        if not isinstance(lanes, dict) or not lanes:
            errors.append("intake.lanes must be a mapping of lane id: settings")
            lanes = {}
        for lid, cfg in lanes.items():
            lane_ids.add(str(lid))
            w = f"intake.lanes.{lid}"
            if not isinstance(cfg, dict):
                errors.append(f"{w} must be a mapping"); continue
            for k in cfg:
                if k not in LANE_KEYS:
                    errors.append(f"unknown key {w}.{k} (known: {', '.join(sorted(LANE_KEYS))})")
            if cfg.get("track") not in tracks:
                errors.append(f"{w}.track must name one of the tracks ({', '.join(tracks)}), got {cfg.get('track')!r}")
            g = cfg.get("geography", "onsite")
            if g not in LANE_GEOGRAPHY:
                errors.append(f"{w}.geography must be one of {', '.join(sorted(LANE_GEOGRAPHY))}, got {g!r}")
            for k in ("flooring_dominant", "never_no_bid"):
                if k in cfg and not isinstance(cfg[k], bool):
                    errors.append(f"{w}.{k} must be true or false, got {cfg[k]!r}")
            for k in ("remote_regex", "delivery_regex", "title_regex", "delivery_text_regex"):
                if k in cfg:
                    errors += _regex_error(f"{w}.{k}", cfg[k])
            for k in ("delivery_naics", "delivery_psc_prefixes"):
                if k in cfg:
                    errors += _str_list(f"{w}.{k}", cfg[k])
            if g == "states":
                st = cfg.get("states")
                if not isinstance(st, list) or not st or not all(
                        isinstance(s, str) and len(s) == 2 and s.isalpha() for s in st):
                    errors.append(f"{w}.states must be a list of 2-letter state codes (geography: states)")
            if g == "delivery" and "delivery_regex" not in cfg:
                warnings.append(f"{w}: geography delivery without delivery_regex acts like on-site")
            if cfg.get("min_bucket") not in (None, "maybe"):
                errors.append(f"{w}.min_bucket can only be 'maybe', got {cfg.get('min_bucket')!r}")
            td = cfg.get("tight_deadline_days")
            if td is not None and (not _num(td) or td < 0):
                errors.append(f"{w}.tight_deadline_days must be a number of days >= 0, got {td!r}")
        laned = {cfg.get("track") for cfg in lanes.values() if isinstance(cfg, dict)}
        for tid in tracks:
            if tid not in laned:
                warnings.append(f"tracks.{tid} has no lane in intake.lanes (scored with its remote_ok rule)")

    plan = intake.get("naics_lanes")
    if plan is not None:
        if not isinstance(plan, dict):
            errors.append("intake.naics_lanes must be a mapping of NAICS code: lane")
            plan = {}
        for code, lane in plan.items():
            if not (isinstance(code, str) and code.isdigit() and len(code) == 6):
                errors.append(f"intake.naics_lanes: '{code}' is not a 6-digit NAICS code (quote it)")
            if lanes is not None and str(lane) not in lane_ids:
                errors.append(f"intake.naics_lanes.{code}: lane {lane!r} is not defined under intake.lanes")
                continue
            tid = (lanes or {}).get(lane, {}).get("track") if isinstance((lanes or {}).get(lane), dict) else None
            if tid in tracks and str(code) not in {str(k) for k in (tracks[tid] or {}).get("naics") or {}}:
                warnings.append(f"intake.naics_lanes.{code} is lane {lane} but tracks.{tid}.naics gives it no "
                                "points, so it only scores on keywords")
    excl = intake.get("excluded_naics")
    if excl is not None:
        errors += _str_list("intake.excluded_naics", excl)
        clash = sorted({str(c) for c in excl or []} & {str(c) for c in (plan or {})}) if isinstance(excl, list) else []
        if clash:
            errors.append(f"intake.excluded_naics: {', '.join(clash)} is also in intake.naics_lanes")

    rule = intake.get("flooring_rule")
    if rule is not None:
        if not isinstance(rule, dict):
            errors.append("intake.flooring_rule must be a mapping")
        else:
            for k in rule:
                if k not in FLOORING_RULE_KEYS:
                    errors.append(f"unknown key intake.flooring_rule.{k} (known: {', '.join(sorted(FLOORING_RULE_KEYS))})")
            errors += _regex_error("intake.flooring_rule.title_regex", rule.get("title_regex"))
            if "exclude_title_regex" in rule:
                errors += _regex_error("intake.flooring_rule.exclude_title_regex", rule["exclude_title_regex"])
            n = rule.get("min_description_matches", 3)
            if not isinstance(n, int) or isinstance(n, bool) or n < 1:
                errors.append(f"intake.flooring_rule.min_description_matches must be a whole number >= 1, got {n!r}")
            for k in ("construction_naics_prefixes", "construction_psc_prefixes"):
                if k in rule:
                    errors += _str_list(f"intake.flooring_rule.{k}", rule[k])
    elif any(isinstance(c, dict) and c.get("flooring_dominant") for c in (lanes or {}).values()):
        warnings.append("a lane uses flooring_dominant but intake.flooring_rule is missing (defaults apply)")

    for key in ("review_flags", "out_of_capability"):
        m = intake.get(key)
        if m is None:
            continue
        if not isinstance(m, dict):
            errors.append(f"intake.{key} must be a mapping of name: regular expression")
            continue
        for name, rx in m.items():
            if key == "review_flags" and not re.fullmatch(r"[A-Z][A-Z0-9_]*", str(name)):
                errors.append(f"intake.review_flags: flag name '{name}' must be UPPER_SNAKE_CASE")
            errors += _regex_error(f"intake.{key}.{name}", rx)
    errors += _check_non_fit(intake.get("non_fit_trades"))
    errors += _check_spin(intake.get("spin_required"))
    errors += _check_clearance_text(intake.get("clearance_text"))
    errors += _check_restricted_vehicles(intake.get("restricted_vehicles"))
    return errors


def _check_finalist(cfg: Any) -> list[str]:
    if not isinstance(cfg, dict):
        return [f"finalist must be a mapping ({', '.join(sorted(FINALIST_KEYS))})"]
    errors = [f"unknown key finalist.{k} (known: {', '.join(sorted(FINALIST_KEYS))})"
              for k in cfg if k not in FINALIST_KEYS]
    if "enabled" in cfg and not isinstance(cfg["enabled"], bool):
        errors.append("finalist.enabled must be true or false")
    if cfg.get("mode", "shadow") not in ("shadow", "active"):
        errors.append(f"finalist.mode must be 'shadow' or 'active', got {cfg.get('mode')!r}")
    for k in ("reject", "demote", "flag"):
        v = cfg.get(k)
        if v is None:
            continue
        if not isinstance(v, list) or [x for x in v if x not in FINALIST_BLOCKERS]:
            errors.append(f"finalist.{k} must list blockers from: {', '.join(sorted(FINALIST_BLOCKERS))}")
    return errors


def _check_restricted_vehicles(cfg: Any) -> list[str]:
    if cfg is None:
        return []
    w = "intake.restricted_vehicles"
    if not isinstance(cfg, dict):
        return [f"{w} must be a mapping ({', '.join(sorted(RESTRICTED_VEHICLE_KEYS))})"]
    errors = [f"unknown key {w}.{k} (known: {', '.join(sorted(RESTRICTED_VEHICLE_KEYS))})"
              for k in cfg if k not in RESTRICTED_VEHICLE_KEYS]
    if "enabled" in cfg and not isinstance(cfg["enabled"], bool):
        errors.append(f"{w}.enabled must be true or false")
    if "held" in cfg and not (isinstance(cfg["held"], list) and all(isinstance(x, str) for x in cfg["held"])):
        errors.append(f"{w}.held must be a list of vehicle names (may be empty: [])")
    for k in ("holders_only_regex", "mention_regex", "not_limited_regex"):
        if k in cfg:
            errors += _regex_error(f"{w}.{k}", cfg[k])
    return errors


def _check_clearance_text(cfg: Any) -> list[str]:
    if cfg is None:
        return []
    w = "intake.clearance_text"
    if not isinstance(cfg, dict):
        return [f"{w} must be a mapping ({', '.join(sorted(CLEARANCE_TEXT_KEYS))})"]
    errors = [f"unknown key {w}.{k} (known: {', '.join(sorted(CLEARANCE_TEXT_KEYS))})"
              for k in cfg if k not in CLEARANCE_TEXT_KEYS]
    for k in ("enabled", "documents_flag"):
        if k in cfg and not isinstance(cfg[k], bool):
            errors.append(f"{w}.{k} must be true or false")
    if not cfg.get("regex"):
        errors.append(f"{w}.regex is required")
    for k in ("regex", "not_required_regex"):
        if k in cfg:
            errors += _regex_error(f"{w}.{k}", cfg[k])
    return errors


def _check_non_fit(cfg: Any) -> list[str]:
    """intake.non_fit_trades (Sprint 10): title trade screen with protect lists."""
    if cfg is None:
        return []
    w = "intake.non_fit_trades"
    if not isinstance(cfg, dict):
        return [f"{w} must be a mapping (enabled, trades, protect_regex ...)"]
    errors = [f"unknown key {w}.{k} (known: {', '.join(sorted(NON_FIT_KEYS))})" for k in cfg if k not in NON_FIT_KEYS]
    for k in ("enabled", "protect_hardware_delivery"):
        if k in cfg and not isinstance(cfg[k], bool):
            errors.append(f"{w}.{k} must be true or false, got {cfg[k]!r}")
    trades = cfg.get("trades")
    if not isinstance(trades, dict) or not trades:
        errors.append(f"{w}.trades must be a mapping of trade name: regular expression or list of words")
        trades = {}
    for name, spec in trades.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]*", str(name)):
            errors.append(f"{w}.trades: trade name '{name}' must be lower_snake_case")
        if isinstance(spec, list):
            errors += _str_list(f"{w}.trades.{name}", spec)
        else:
            errors += _regex_error(f"{w}.trades.{name}", spec)
    for k in ("protect_regex", "strict_protect_regex"):
        if k in cfg:
            errors += _regex_error(f"{w}.{k}", cfg[k])
    for k in ("protect_naics", "protect_psc_prefixes", "strict_trades"):
        if k in cfg:
            errors += _str_list(f"{w}.{k}", cfg[k])
    for code in cfg.get("protect_naics") or [] if isinstance(cfg.get("protect_naics"), list) else []:
        if isinstance(code, str) and not (code.isdigit() and 2 <= len(code) <= 6):
            errors.append(f"{w}.protect_naics: '{code}' must be a NAICS code or prefix (2-6 digits, quoted)")
    for t in cfg.get("strict_trades") or [] if isinstance(cfg.get("strict_trades"), list) else []:
        if t not in trades:
            errors.append(f"{w}.strict_trades: '{t}' is not one of {w}.trades")
    if cfg.get("strict_trades") and "strict_protect_regex" not in cfg:
        errors.append(f"{w}.strict_trades needs strict_protect_regex (the words that still save such a notice)")
    return errors


def _check_spin(cfg: Any) -> list[str]:
    """intake.spin_required (Sprint 10): E-Rate SPIN_REQUIRED flag. All keys optional."""
    if cfg is None or isinstance(cfg, bool):
        return []
    w = "intake.spin_required"
    if not isinstance(cfg, dict):
        return [f"{w} must be true, false, or a mapping (enabled, regex, case_sensitive_regex, sources)"]
    errors = [f"unknown key {w}.{k} (known: {', '.join(sorted(SPIN_KEYS))})" for k in cfg if k not in SPIN_KEYS]
    if "enabled" in cfg and not isinstance(cfg["enabled"], bool):
        errors.append(f"{w}.enabled must be true or false, got {cfg['enabled']!r}")
    for k in ("regex", "case_sensitive_regex"):
        if k in cfg:
            errors += _regex_error(f"{w}.{k}", cfg[k])
    if "sources" in cfg:
        errors += _str_list(f"{w}.sources", cfg["sources"])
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
        sample = f"Deliver new {kw}" if tid == "resell_supply" else f"{kw} services".strip()
        opp = {"notice_id": f"check-{tid}", "title": sample,
               "description": sample if tid == "resell_supply" else f"The contractor shall provide {kw} services.", "type": "Solicitation",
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


def _rx(where: str, v: Any) -> list[str]:
    if not isinstance(v, str) or not v.strip():
        return [f"{where} must be a non-empty regex string"]
    try:
        re.compile(v)
    except re.error as e:
        return [f"{where}: bad regex ({e})"]
    return []


def _check_document_gate(g: Any) -> list[str]:
    """The solicitation-document gate block (Gap 4): regexes compile, thresholds are numbers, codes known."""
    if not isinstance(g, dict):
        return ["'document_gate' must be a mapping"]
    errors = [f"document_gate: unknown key '{k}' (known: {', '.join(sorted(GATE_KEYS))})"
              for k in g if k not in GATE_KEYS]
    for key in ("enabled", "jev_second_opinion"):
        if key in g and not isinstance(g[key], bool):
            errors.append(f"document_gate.{key} must be true or false")
    if not g.get("enabled", True):
        return errors
    for sec, (rxs, nums) in GATE_SECTIONS.items():
        block = g.get(sec)
        if not isinstance(block, dict):
            errors.append(f"document_gate.{sec} is required and must be a mapping")
            continue
        for k in rxs:
            errors += _rx(f"document_gate.{sec}.{k}", block.get(k))
        for k, lo in nums.items():
            v = block.get(k)
            if not _num(v) or v < lo:
                errors.append(f"document_gate.{sec}.{k} must be a number >= {lo}, got {v!r}")
    mag = g.get("magnitude") if isinstance(g.get("magnitude"), dict) else {}
    if all(_num(mag.get(k)) for k in ("small", "size", "too_large")) and not (
            mag["small"] < mag["size"] < mag["too_large"]):
        errors.append("document_gate.magnitude: need small < size < too_large")
    dl = g.get("deadline") if isinstance(g.get("deadline"), dict) else {}
    if _num(dl.get("fail_days")) and _num(dl.get("flag_days")) and dl["fail_days"] > dl["flag_days"]:
        errors.append("document_gate.deadline.fail_days must be <= flag_days")
    mt = g.get("multi_trade") if isinstance(g.get("multi_trade"), dict) else {}
    trades = mt.get("trades")
    if not isinstance(trades, dict) or not trades:
        errors.append("document_gate.multi_trade.trades must be a mapping of trade name -> regex")
    else:
        for name, rx in trades.items():
            errors += _rx(f"document_gate.multi_trade.trades.{name}", rx)
    errors += _rx("document_gate.questions", g.get("questions"))
    flags = g.get("flags") or {}
    if not isinstance(flags, dict):
        errors.append("document_gate.flags must be a mapping of CODE -> regex")
        flags = {}
    for code, rx in flags.items():
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", str(code)):
            errors.append(f"document_gate.flags: code '{code}' must be UPPER_SNAKE_CASE")
        errors += _rx(f"document_gate.flags.{code}", rx)
    known = GATE_CODES | set(flags)
    for key in ("fail", "review"):
        v = g.get(key) or []
        if not isinstance(v, list):
            errors.append(f"document_gate.{key} must be a list of reason codes")
            continue
        bad = [c for c in v if c not in known]
        if bad:
            errors.append(f"document_gate.{key}: unknown code(s) {bad} (known: {', '.join(sorted(known))})")
    both = set(g.get("fail") or []) & set(g.get("review") or []) if all(
        isinstance(g.get(k) or [], list) for k in ("fail", "review")) else set()
    if both:
        errors.append(f"document_gate: code(s) {sorted(both)} are in both fail and review")
    return errors


def _check_site_visit_alerts(c: Any) -> tuple[list[str], list[str]]:
    """Site-visit alert block; when enabled the business-day holiday table must be valid too."""
    if not isinstance(c, dict):
        return ["'site_visit_alerts' must be a mapping (enabled, business_days, optional)"], []
    errors = [f"site_visit_alerts: unknown key '{k}' (known: {', '.join(sorted(SV_ALERT_KEYS))})"
              for k in c if k not in SV_ALERT_KEYS]
    for key in ("enabled", "optional"):
        if key in c and not isinstance(c[key], bool):
            errors.append(f"site_visit_alerts.{key} must be true or false")
    n = c.get("business_days", 3)
    if not isinstance(n, int) or isinstance(n, bool) or not 0 <= n <= 15:
        errors.append("site_visit_alerts.business_days must be a whole number 0-15")
    warnings: list[str] = []
    if c.get("enabled", True):
        from . import business_days
        e, w = business_days.check_file()
        errors += [f"holidays: {x}" for x in e]
        warnings += [f"holidays: {x}" for x in w]
    return errors, warnings


def _check_deadlines(d: Any) -> list[str]:
    """The deadline ladder block (Gap 7)."""
    import re as _re
    if not isinstance(d, dict):
        return ["'deadlines' must be a mapping (enabled, alert_labels, thresholds, ...)"]
    errors = [f"deadlines: unknown key '{k}' (known: {', '.join(sorted(DEADLINE_KEYS))})"
              for k in d if k not in DEADLINE_KEYS]
    if "enabled" in d and not isinstance(d["enabled"], bool):
        errors.append("deadlines.enabled must be true or false")
    al = d.get("alert_labels")
    if al is not None:
        if not isinstance(al, list) or not al or not all(isinstance(x, str) for x in al):
            errors.append("deadlines.alert_labels must be a non-empty list of labels, e.g. [bid]")
        elif [x for x in al if x not in WATCH_LABELS]:
            errors.append(f"deadlines.alert_labels: unknown label(s) {[x for x in al if x not in WATCH_LABELS]} "
                          f"(labels: {', '.join(sorted(WATCH_LABELS))})")
    th = d.get("thresholds")
    if th is not None:
        from .deadlines import parse_threshold
        if not isinstance(th, list) or not th:
            errors.append("deadlines.thresholds must be a non-empty list, e.g. [7d, 72h, 24h, 4h]")
        else:
            seen = set()
            for t in th:
                try:
                    td = parse_threshold(t)
                except ValueError as e:
                    errors.append(f"deadlines.thresholds: {e}")
                    continue
                if td in seen:
                    errors.append(f"deadlines.thresholds: {t!r} repeats another threshold")
                seen.add(td)
    t = d.get("date_only_time")
    if t is not None and not (isinstance(t, str) and _re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t)):
        errors.append(f"deadlines.date_only_time must be \"HH:MM\" (24-hour, quoted), got {t!r}")
    n = d.get("extract_chars")
    if n is not None and (not isinstance(n, int) or isinstance(n, bool) or not 20 <= n <= 2000):
        errors.append("deadlines.extract_chars must be a whole number 20-2000")
    ex = d.get("extract")
    if ex is not None:
        if not isinstance(ex, dict):
            errors.append("deadlines.extract must be a mapping of ORAL / AMENDMENT_ACK -> regex")
        else:
            for k, rx in ex.items():
                if k not in DEADLINE_EXTRACT:
                    errors.append(f"deadlines.extract: unknown kind '{k}' (known: ORAL, AMENDMENT_ACK)")
                else:
                    errors += _rx(f"deadlines.extract.{k}", rx)
    return errors


def _check_value_ladder(profile: dict, v: Any) -> list[str]:
    """The contract value scoping ladder block (Gap 5)."""
    if not isinstance(v, dict):
        return ["'value_ladder' must be a mapping (enabled, max_spread_ratio, office_min_awards, ...)"]
    errors = [f"value_ladder: unknown key '{k}' (known: {', '.join(sorted(VALUE_KEYS))})"
              for k in v if k not in VALUE_KEYS]
    for key in ("enabled", "predecessor_from_likely_current"):
        if key in v and not isinstance(v[key], bool):
            errors.append(f"value_ladder.{key} must be true or false")
    r = v.get("max_spread_ratio", 20)
    if not _num(r) or r <= 1:
        errors.append(f"value_ladder.max_spread_ratio must be a number > 1 (high / low), got {r!r}")
    for key in ("office_min_awards", "office_medium_awards", "agency_min_awards"):
        n = v.get(key)
        if n is not None and (not isinstance(n, int) or isinstance(n, bool) or n < 1):
            errors.append(f"value_ladder.{key} must be a whole number >= 1")
    lo, hi = v.get("office_min_awards", 3), v.get("office_medium_awards", 8)
    if isinstance(lo, int) and isinstance(hi, int) and lo > hi:
        errors.append("value_ladder: office_min_awards must be <= office_medium_awards")
    lanes = set(((profile.get("intake") or {}).get("lanes") or {}).keys()) if isinstance(profile.get("intake"), dict) else set()
    tracks = set((profile.get("tracks") or {}).keys()) if isinstance(profile.get("tracks"), dict) else set()
    for key, known, what in (("resell_lanes", lanes, "intake.lanes"), ("resell_tracks", tracks, "tracks")):
        x = v.get(key)
        if x is None:
            continue
        if not isinstance(x, list) or not all(isinstance(i, str) for i in x):
            errors.append(f"value_ladder.{key} must be a list of names")
        elif known and [i for i in x if i not in known]:
            errors.append(f"value_ladder.{key}: unknown {[i for i in x if i not in known]} (not in {what})")
    if "resell_note" in v and not (isinstance(v["resell_note"], str) and v["resell_note"].strip()):
        errors.append("value_ladder.resell_note must be a non-empty string")
    nd = v.get("needed")
    if nd is not None:
        if not isinstance(nd, dict):
            errors.append("value_ladder.needed must be a mapping of capture/bid/resell -> text")
        else:
            errors += [f"value_ladder.needed: unknown key '{k}' (known: capture, bid, resell)"
                       for k in nd if k not in VALUE_NEEDED]
            errors += [f"value_ladder.needed.{k} must be a non-empty string"
                       for k, t in nd.items() if not (isinstance(t, str) and t.strip())]
    return errors


def _check_watch(w: Any) -> list[str]:
    """The SAM amendment watcher block (Gap 2)."""
    if not isinstance(w, dict):
        return ["'watch' must be a mapping (enabled, track_labels, alert_labels, sync_labels, "
                "sync_interval_hours, grace_days, max_notices)"]
    errors = [f"watch: unknown key '{k}' (known: {', '.join(sorted(WATCH_KEYS))})"
              for k in w if k not in WATCH_KEYS]
    if "enabled" in w and not isinstance(w["enabled"], bool):
        errors.append("watch.enabled must be true or false")
    for key in ("track_labels", "alert_labels", "sync_labels"):
        v = w.get(key)
        if v is None:
            continue
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            errors.append(f"watch.{key} must be a list of labels, e.g. [interested, bid]")
            continue
        bad = [x for x in v if x not in WATCH_LABELS]
        if bad:
            errors.append(f"watch.{key}: unknown label(s) {bad} (labels: {', '.join(sorted(WATCH_LABELS))})")
    for key, lo in (("grace_days", 0), ("max_notices", 1), ("not_found_archive_after", 0)):
        v = w.get(key)
        if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < lo):
            errors.append(f"watch.{key} must be a whole number >= {lo}")
    v = w.get("sync_interval_hours")
    if v is not None and (not isinstance(v, (int, float)) or isinstance(v, bool) or v < 0):
        errors.append("watch.sync_interval_hours must be a number of hours >= 0 (0 = every scan)")
    return errors


def _check_discovery(profile: dict, d: Any) -> list[str]:
    """The discovery re-aim block: points >= 0, lists of strings, regexes compile,
    tracks exist. HUBZone stays watch-only: its codes may not be in set_asides."""
    if not isinstance(d, dict):
        return ["'discovery' must be a mapping (enabled, vet_set_aside, va_nco7, hubzone_watch, "
                "low_priority_naics, oem_resale, fast_win, hardware_psc, sba_hardware)"]
    known = set(DISCOVERY_BLOCKS) | {"enabled"}
    errors = [f"discovery: unknown key '{k}' (known: {', '.join(sorted(known))})" for k in d if k not in known]
    if "enabled" in d and not isinstance(d["enabled"], bool):
        errors.append("discovery.enabled must be true or false")
    tracks = set(profile.get("tracks") or {}) if isinstance(profile.get("tracks"), dict) else set()
    set_asides = {str(c).upper() for c in (profile.get("set_asides") or {})} \
        if isinstance(profile.get("set_asides"), dict) else set()
    for name, keys in DISCOVERY_BLOCKS.items():
        b = d.get(name)
        if b is None:
            continue
        w = f"discovery.{name}"
        if not isinstance(b, dict):
            errors.append(f"{w} must be a mapping")
            continue
        errors += [f"{w}: unknown key '{k}' (known: {', '.join(sorted(keys))})" for k in b if k not in keys]
        if "enabled" in b and not isinstance(b["enabled"], bool):
            errors.append(f"{w}.enabled must be true or false")
        if name in ("fast_win", "sba_hardware"):
            limit = b.get("max_value", 25000)
            if not _num(limit) or not 0 < limit < float("inf"):
                errors.append(f"{w}.max_value must be positive and finite")
            if name == "fast_win" and b.get("flag", "FAST_WIN") != "FAST_WIN":
                errors.append(f"{w}.flag must be FAST_WIN")
        if "points" in b and (not _num(b["points"]) or not 0 <= b["points"] <= 50):
            errors.append(f"{w}.points must be a number from 0 to 50, got {b['points']!r}")
        for nk in ("big_points", "quantity_points", "delivery_points"):
            if nk in b and (not _num(b[nk]) or not 0 <= b[nk] <= 50):
                errors.append(f"{w}.{nk} must be a number from 0 to 50, got {b[nk]!r}")
        for nk in ("min_value", "max_value", "big_value", "quantity_max", "delivery_days_ok", "fast_delivery_days"):
            if nk in b and (not _num(b[nk]) or b[nk] < 0):
                errors.append(f"{w}.{nk} must be a number >= 0, got {b[nk]!r}")
        for fk in ("flag", "gap_flag", "fast_flag"):
            if fk in b and not re.fullmatch(r"[A-Z][A-Z0-9_]*", str(b[fk])):
                errors.append(f"{w}.{fk} '{b[fk]}' must be UPPER_SNAKE_CASE")
        if "oem_points" in b and (not _num(b["oem_points"]) or not 0 <= b["oem_points"] <= 50):
            errors.append(f"{w}.oem_points must be a number from 0 to 50, got {b['oem_points']!r}")
        for k in ("pscs", "codes", "solicitation_prefixes", "set_aside_codes", "naics"):
            if k in b:
                errors += _str_list(f"{w}.{k}", b[k])
        if "partners_on_file" in b and not (isinstance(b["partners_on_file"], list) and all(
                isinstance(x, str) and x.strip() for x in b["partners_on_file"])):
            errors.append(f"{w}.partners_on_file must be a list of brand/OEM names (may be empty: [])")
        if "tracks" in b:
            t = b["tracks"]
            if not isinstance(t, list) or not all(isinstance(x, str) for x in t):
                errors.append(f"{w}.tracks must be a list of track names")
            elif tracks and [x for x in t if x not in tracks]:
                errors.append(f"{w}.tracks: unknown {[x for x in t if x not in tracks]} (not in tracks)")
        if "flooring_track" in b and tracks and b["flooring_track"] not in tracks:
            errors.append(f"{w}.flooring_track must name one of the tracks, got {b['flooring_track']!r}")
        for k in ("office_regex", "text_regex", "regex"):
            if k in b:
                errors += _regex_error(f"{w}.{k}", b[k])
        if isinstance(b.get("naics"), list):
            for code in b["naics"]:
                if not (isinstance(code, str) and code.isdigit() and len(code) == 6):
                    errors.append(f"{w}.naics: '{code}' is not a 6-digit NAICS code (quote it)")
    hz = d.get("hubzone_watch")
    if isinstance(hz, dict):
        codes = hz.get("set_aside_codes", ["HZC", "HZS"])
        clash = sorted({str(c).upper() for c in codes or [] if isinstance(c, str)} & set_asides) \
            if isinstance(codes, list) else []
        if clash:
            errors.append(f"discovery.hubzone_watch: {', '.join(clash)} is in set_asides, which would make HUBZone "
                          "notices eligible. HUBZone is watch-only while certification is pending: keep it under "
                          "intake.uncertified_set_asides")
    return errors


def _whole(v: Any, lo: int, hi: int) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi


def _check_award_intel(v: Any) -> list[str]:
    """USAspending award intelligence: cache TTL, politeness limits, recompete window."""
    if not isinstance(v, dict):
        return ["'award_intel' must be a mapping (enabled, cache_days, recompete_watch, ...)"]
    errors = [f"award_intel: unknown key '{k}' (known: {', '.join(sorted(AWARD_INTEL_KEYS))})"
              for k in v if k not in AWARD_INTEL_KEYS]
    if "enabled" in v and not isinstance(v["enabled"], bool):
        errors.append("award_intel.enabled must be true or false")
    for key, lo, hi in (("cache_days", 1, 90), ("max_requests_per_cycle", 10, 5000), ("max_retries", 0, 6),
                        ("max_incumbents", 1, 10), ("fiscal_years", 1, 10), ("top_recipients", 1, 100)):
        if key in v and not _whole(v[key], lo, hi):
            errors.append(f"award_intel.{key} must be a whole number from {lo} to {hi}, got {v[key]!r}")
    sp = v.get("request_spacing_seconds")
    if sp is not None and (not _num(sp) or not 0 <= sp <= 30):
        errors.append(f"award_intel.request_spacing_seconds must be a number from 0 to 30, got {sp!r}")
    rw = v.get("recompete_watch")
    if rw is not None:
        if not isinstance(rw, dict):
            errors.append("award_intel.recompete_watch must be a mapping (enabled, min_months, max_months, naics)")
        else:
            errors += [f"award_intel.recompete_watch: unknown key '{k}' (known: {', '.join(sorted(RECOMPETE_KEYS))})"
                       for k in rw if k not in RECOMPETE_KEYS]
            if "enabled" in rw and not isinstance(rw["enabled"], bool):
                errors.append("award_intel.recompete_watch.enabled must be true or false")
            lo, hi = rw.get("min_months", 6), rw.get("max_months", 18)
            for key, m in (("min_months", lo), ("max_months", hi)):
                if not _whole(m, 0, 120):
                    errors.append(f"award_intel.recompete_watch.{key} must be a whole number of months "
                                  f"from 0 to 120, got {m!r}")
            if _whole(lo, 0, 120) and _whole(hi, 0, 120) and lo >= hi:
                errors.append(f"award_intel.recompete_watch: min_months ({lo}) must be below max_months ({hi})")
            for key, a, b in (("sweep_pages", 1, 20), ("max_details_per_cycle", 0, 200)):
                if key in rw and not _whole(rw[key], a, b):
                    errors.append(f"award_intel.recompete_watch.{key} must be a whole number from {a} to {b}")
            nc = rw.get("naics")
            if nc is not None and (not isinstance(nc, list) or
                                   not all(isinstance(c, str) and re.fullmatch(r"\d{6}", c) for c in nc)):
                errors.append("award_intel.recompete_watch.naics must be a list of quoted 6-digit NAICS codes "
                              "(leave it out to use intake.naics_lanes)")
    sa = v.get("subawards")
    if sa is not None:
        if not isinstance(sa, dict):
            errors.append("award_intel.subawards must be a mapping (enabled, per_award_limit, ...)")
        else:
            errors += [f"award_intel.subawards: unknown key '{k}' (known: {', '.join(sorted(SUBAWARD_KEYS))})"
                       for k in sa if k not in SUBAWARD_KEYS]
            if "enabled" in sa and not isinstance(sa["enabled"], bool):
                errors.append("award_intel.subawards.enabled must be true or false")
            for key, a, b in (("per_award_limit", 1, 100), ("search_limit", 1, 100), ("max_primes", 1, 50),
                              ("max_subs_per_prime", 1, 50)):
                if key in sa and not _whole(sa[key], a, b):
                    errors.append(f"award_intel.subawards.{key} must be a whole number from {a} to {b}")
    return errors


def _check_linecard(v: Any) -> list[str]:
    """TD SYNNEX line card tagging and $25K credit fit settings (scanner/linecard.py)."""
    if not isinstance(v, dict):
        return ["'linecard' must be a mapping (enabled, credit_threshold, max_per_cycle, ...)"]
    errors = [f"linecard: unknown key '{k}' (known: {', '.join(sorted(LINECARD_KEYS))})"
              for k in v if k not in LINECARD_KEYS]
    for key in ("enabled", "include_attachment_text"):
        if key in v and not isinstance(v[key], bool):
            errors.append(f"linecard.{key} must be true or false")
    thr = v.get("credit_threshold")
    if thr is not None and (not _num(thr) or thr <= 0):
        errors.append(f"linecard.credit_threshold must be a positive number, got {thr!r}")
    cap = v.get("max_per_cycle")
    if cap is not None and (not isinstance(cap, int) or isinstance(cap, bool) or cap < 0):
        errors.append(f"linecard.max_per_cycle must be a whole number >= 0, got {cap!r}")
    eg = v.get("extra_gaps")
    if eg is not None:
        if not isinstance(eg, list) or not all(isinstance(g, dict) and g.get("key") for g in eg):
            errors.append("linecard.extra_gaps must be a list of mappings each with a 'key'")
    ea = v.get("extra_aliases")
    if ea is not None:
        if not isinstance(ea, dict) or not all(
            isinstance(k, str) and isinstance(val, list) and all(isinstance(x, str) for x in val)
            for k, val in ea.items()
        ):
            errors.append("linecard.extra_aliases must be a mapping of vendor name -> list of alias strings")
    return errors
