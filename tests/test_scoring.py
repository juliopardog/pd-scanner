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
    assert s["pursuit"] == "bid"


def test_solicitation_that_was_a_presolicitation_is_a_bid_again(profile):
    """Current type wins. BaseType often stays Presolicitation after SAM posts the solicitation."""
    s = score_notice(notice(title="Replace Flooring in Building 10", naics="238330", pop_state="GA",
                            type="Solicitation", base_type="Presolicitation",
                            description="Remove VCT and install luxury vinyl tile."), profile, NOW)
    assert s["pursuit"] == "bid"


def test_modification_of_a_presolicitation_stays_capture(profile):
    s = score_notice(notice(title="OPTIC sustainment", type="Modification/Amendment/Cancel",
                            base_type="Presolicitation"), profile, NOW)
    assert s["pursuit"] == "capture"


def test_combined_synopsis_stays_a_bid_even_if_the_body_mentions_an_rfi(profile):
    filler = "Install carpet tile in the clinic building. " * 40
    assert len(filler) > 800
    s = score_notice(notice(
        title="Replace Flooring in Building 10", naics="238330", pop_state="GA",
        type="Combined Synopsis/Solicitation", base_type="Combined Synopsis/Solicitation",
        description=filler + " Questions were collected under an earlier request for information.",
    ), profile, NOW)
    assert s["pursuit"] == "bid"


def test_special_notice_is_always_capture(profile):
    s = score_notice(notice(
        notice_id="36C10B27Q0168", solicitation_number="36C10B27Q0168",
        title="National Cemetery Administration nationwide IT support",
        type="Special Notice", base_type="Special Notice",
        description="Schedule a site visit at the cemetery offices.",
    ), profile, NOW)
    assert s["pursuit"] == "capture"


def test_rfi_worded_solicitation_is_capture(profile):
    s = score_notice(notice(
        notice_id="36C10B27Q0168", solicitation_number="36C10B27Q0168",
        title="R799--National Cemetery Administration (NCA) Nationwide IT Support Services",
        type="Solicitation", base_type="Solicitation",
        description="<p>Request for Information # 36C10B27Q0168. Department of Veterans Affairs. "
                    "National Cemetery Administration device support.</p>",
    ), profile, NOW)
    assert s["pursuit"] == "capture"


@pytest.mark.parametrize("description", [
    "Request&nbsp;for Information # 36C10B27Q0168. National Cemetery Administration.",
    "Request&#160;for Information # 36C10B27Q0168. National Cemetery Administration.",
])
def test_rfi_phrase_matches_when_the_space_is_an_html_entity(profile, description):
    s = score_notice(notice(
        title="National Cemetery Administration nationwide IT support",
        type="Solicitation", base_type="Solicitation", description=description,
    ), profile, NOW)
    assert s["pursuit"] == "capture"


def test_white_paper_and_cso_wording_are_capture_prototype_and_ota_are_not(profile):
    paper = score_notice(notice(
        title="BES Marketplace white paper", type="Solicitation", base_type="Solicitation",
    ), profile, NOW)
    cso = score_notice(notice(
        title="Follow-on support", type="Solicitation", base_type="Solicitation",
        description="Commercial Solutions Opening for software sustainment.",
    ), profile, NOW)
    proto = score_notice(notice(
        title="Prototype cloud hosting support", naics="541512", type="Solicitation",
        description="Remote AWS cloud hosting and migration support.",
    ), profile, NOW)
    ota = score_notice(notice(
        title="OTA for AWS cloud migration support", naics="541512", type="Solicitation",
        description="Remote cloud migration support services.",
    ), profile, NOW)
    assert paper["pursuit"] == "capture"
    assert cso["pursuit"] == "capture"
    assert proto["pursuit"] == "bid"
    assert ota["pursuit"] == "bid"


def test_known_market_research_notices_are_capture(profile):
    optic = score_notice(notice(
        notice_id="W912HQ27S0008", solicitation_number="W912HQ27S0008",
        title="USACE Aviation Program Office OPTIC application development and sustainment",
        type="Sources Sought", base_type="Sources Sought",
        description="This is a sources sought announcement for planning purposes only.",
    ), profile, NOW)
    bes = score_notice(notice(
        notice_id="FA8771-26-S-C0001", solicitation_number="FA8771-26-S-C0001",
        title="Department of the Air Force Program Business and Enterprise Systems",
        type="Presolicitation", base_type="Presolicitation",
        description="Commercial Solutions Opening. Call 0001 invites a white paper for the BES Marketplace.",
    ), profile, NOW)
    assert optic["pursuit"] == "capture"
    assert bes["pursuit"] == "capture"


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
