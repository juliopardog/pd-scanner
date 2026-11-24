from datetime import datetime, timedelta, timezone

import pytest

from scanner import geo
from scanner.config import load_profiles
from scanner.scoring import score_notice

NOW = datetime(2026, 11, 16, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def profile():
    return load_profiles()["pardo-digital"]


def notice(**kw):
    base = {
        "notice_id": "x", "title": "", "description": "", "type": "Solicitation",
        "base_type": "Solicitation", "set_aside_code": "SDVOSBC", "naics": None, "psc": None,
        "pop_state": None, "office_state": None, "active": "Yes",
        "response_deadline": NOW + timedelta(days=20),
    }
    base.update(kw)
    return base


def test_ga_flooring_sdvosb_is_interested(profile):
    s = score_notice(notice(title="Replace Flooring in Building 10", naics="238330", psc="Z2DA",
                            pop_state="GA", description="Remove VCT and install luxury vinyl tile."), profile, NOW)
    assert s["bucket"] == "interested", s["reasons"]
    assert s["track"] == "flooring"


def test_remote_cloud_work_with_blank_location_is_kept(profile):
    s = score_notice(notice(title="AWS Cloud Migration Support", naics="541512", psc="DA01",
                            description="Work will be performed remotely at the contractor's facility."),
                     profile, NOW)
    assert s["bucket"] == "interested", s["reasons"]
    assert s["location_basis"] == "unknown"


def test_flooring_outside_region_rejected_for_geography(profile):
    s = score_notice(notice(title="Flooring Replacement Services", naics="238330", pop_state="TX"), profile, NOW)
    assert s["rejected_by"] == "geography"


def test_award_notice_rejected_even_if_base_type_is_presolicitation(profile):
    s = score_notice(notice(title="Repair & Replace Flooring", naics="238330", pop_state="GA",
                            type="Award Notice", base_type="Presolicitation"), profile, NOW)
    assert s["rejected_by"] == "notice_type"


def test_amendment_judged_by_base_type(profile):
    s = score_notice(notice(title="Replace Carpet Tile", naics="238330", pop_state="GA",
                            type="Modification/Amendment/Cancel", base_type="Solicitation"), profile, NOW)
    assert s["bucket"] in ("interested", "maybe")


def test_medical_equipment_noise_rejected(profile):
    s = score_notice(notice(title="Dental Vacuum Pump Replacement", naics="811210", pop_state="GA"), profile, NOW)
    assert s["rejected_by"] == "not_relevant"


def test_painting_does_not_borrow_flooring_naics(profile):
    s = score_notice(notice(title="Spillway Machinery Painting", naics="238320", pop_state="TN"), profile, NOW)
    assert s["rejected_by"] == "not_relevant"


def test_passed_and_tight_deadlines(profile):
    passed = score_notice(notice(title="Flooring", naics="238330", pop_state="GA",
                                 response_deadline=NOW - timedelta(days=1)), profile, NOW)
    assert passed["rejected_by"] == "deadline_passed"
    close = score_notice(notice(title="Flooring", naics="238330", pop_state="GA",
                                response_deadline=NOW + timedelta(days=1)), profile, NOW)
    assert close["rejected_by"] == "deadline_too_close"


def test_untargeted_set_aside_rejected(profile):
    s = score_notice(notice(title="Flooring", naics="238330", pop_state="GA", set_aside_code="8A"), profile, NOW)
    assert s["rejected_by"] == "set_aside"


@pytest.mark.parametrize("text,expected", [
    ("Work at 1670 Clairmont Rd, Decatur, GA 30033", "GA"),
    ("Charlie Norwood VAMC, Augusta", "GA"),
    ("Fort Liberty", "NC"),
    ("George Washington Memorial Parkway", None),
    ("Place of performance: Tampa", "FL"),
])
def test_state_from_text(text, expected):
    found = geo.states_in_text(text)
    assert (found[0] if found else None) == expected
