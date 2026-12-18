"""Sprint 10: non-fit trade screen (intake.non_fit_trades) and the E-Rate
SPIN_REQUIRED flag (intake.spin_required), on the real Pardo Digital profile.

Clock-safe: score_notice gets now= explicitly; DB rows use utcnow() + offset.
"""
import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from sqlalchemy import insert, select

from scanner import scoring
from scanner.config import load_profiles
from scanner.db import engine, feedback, metadata, opportunities, scores
from scanner.profile_check import check
from scanner.scoring import non_fit_trade, score_notice

NOW = datetime.now(timezone.utc)


@pytest.fixture(scope="module")
def profile():
    return load_profiles()["pardo-digital"]


@pytest.fixture(scope="module")
def off(profile):
    """The same profile with both Sprint 10 rules switched off."""
    p = copy.deepcopy(profile)
    p["intake"]["non_fit_trades"]["enabled"] = False
    p["intake"]["spin_required"] = {"enabled": False}
    return p


def notice(**kw):
    base = {
        "notice_id": "x", "title": "", "description": "", "type": "Solicitation",
        "base_type": "Solicitation", "set_aside_code": "SDVOSBC", "naics": None, "psc": None,
        "pop_state": "GA", "office_state": None, "active": "Yes",
        "response_deadline": NOW + timedelta(days=20),
    }
    base.update(kw)
    return base


def s(profile, **kw):
    return score_notice(notice(**kw), profile, NOW)


# ------------------------------------------------- (a) non-fit trades screened ---

# Each of these would be shown (maybe/interested) without the new rule: the
# descriptions carry enough IT / flooring keywords to pass relevance.
SCREENED = [
    ("janitorial", "Janitorial and Floor Care Services", "561720", None,
     "Strip and wax VCT floors, carpet cleaning, floor care, flooring upkeep."),
    ("janitorial", "Custodial Services - Carpet Tile Cleaning", "561720", "S201",
     "Clean flooring, carpet tile and vinyl floor areas."),
    ("staffing", "Temporary Staffing Services - Administrative", "561320", None,
     "Staff for the information technology office: software, cloud, aws."),
    ("catering_food", "Catering Services for Conference", "722320", None,
     "Event at the agency; website, software and cloud teams attend."),
    ("catering_food", "Catering for Social Network Launch Event", "722320", None,
     "Launch of the agency website; software and cloud aws teams attend."),
    ("landscaping", "Landscaping and Grounds Maintenance", "561730", None,
     "Grounds near the data hall; computer software cloud aws staff on site."),
]


@pytest.mark.parametrize("trade,title,naics,psc,desc", SCREENED)
def test_non_fit_trades_are_screened(profile, off, trade, title, naics, psc, desc):
    before = s(off, title=title, naics=naics, psc=psc, description=desc)
    assert before["bucket"] != "not_useful", before["reasons"]      # the rule is what screens it
    r = s(profile, title=title, naics=naics, psc=psc, description=desc)
    assert r["bucket"] == "not_useful"
    assert r["rejected_by"] == "non_fit_trade"
    assert {"NON_FIT_TRADE", "NEGATIVE_KEYWORD"} <= set(r["flags"])
    why = next(x for x in r["reasons"] if x.startswith("REJECTED (non_fit_trade)"))
    assert trade.replace("_", " ") in why and "'" in why                # names the trade and the word


@pytest.mark.parametrize("trade,title", [
    ("roofing", "Roofing Repairs Building 4"), ("plumbing", "Plumbing Services"),
    ("hvac_mechanical", "HVAC Preventive Maintenance"), ("paving", "Parking Lot Paving"),
    ("landscaping", "Lawn Mowing Services"), ("janitorial", "Custodial Services"),
    ("medical_clinical", "Nursing Services for Clinic"), ("dental", "Dental Services"),
    ("staffing", "Staff Augmentation - Laborers"), ("catering_food", "Food Service Contract"),
    ("vehicle_fleet", "Fleet Maintenance Services"), ("vehicle_fleet", "Purchase of Pickup Trucks"),
    ("construction", "Renovate Building 12 Restrooms"),
    ("construction", "Construction of a New Warehouse"),
])
def test_trade_detector_names_each_trade(profile, trade, title):
    assert non_fit_trade(notice(title=title, naics="999999"), profile)[0] == trade


def test_it_staffing_under_it_naics_is_still_staffing(profile):
    """Staffing / body-shop work is labor services even under 541512 (strict trade)."""
    r = s(profile, title="IT Staffing - Help Desk Staff Augmentation", naics="541512", psc="DA01",
          description="aws cloud help desk", set_aside_code=None)
    assert r["rejected_by"] == "non_fit_trade" and r["bucket"] == "not_useful", r["reasons"]


def test_staffing_with_it_hardware_title_is_kept(profile):
    assert non_fit_trade(notice(title="Staffing for Laptop and Server Refresh Deployment"), profile) is None


def test_capture_leads_are_screened_too(profile):
    r = s(profile, title="Janitorial Services", type="Sources Sought", base_type="Sources Sought",
          naics="561720", description="Floor care for carpet and flooring and vinyl areas.")
    assert r["rejected_by"] in ("non_fit_trade", "not_relevant")
    assert r["bucket"] == "not_useful"


def test_earlier_hard_filter_keeps_its_reason(profile):
    # already rejected for an untargeted set-aside: no second, confusing reason
    r = s(profile, title="Janitorial Services", naics="561720", set_aside_code="8A",
          type="Solicitation")
    assert r["rejected_by"] == "set_aside"
    assert "NON_FIT_TRADE" not in r["flags"]
    # out_of_capability (roofing in title) still wins over the trade screen
    r = s(profile, title="Roofing Replacement", naics="238330", description="flooring carpet vinyl")
    assert r["rejected_by"] != "non_fit_trade"


def test_label_keeps_and_flags(profile):
    for label in scoring.KEEP_LABELS:
        r = score_notice(notice(title="Catering Services for Conference", naics="722320",
                                description="website software cloud"), profile, NOW, label=label)
        assert r["bucket"] != "not_useful" and r["rejected_by"] is None
        assert "NON_FIT_TRADE" in r["flags"]
        assert any("kept because you labelled it" in x for x in r["reasons"])


def test_keep_visible_flags_instead_of_hiding(profile):
    r = score_notice(notice(title="Catering Services for Conference", naics="722320",
                            description="website software cloud"), profile, NOW, keep_visible=True)
    assert r["bucket"] != "not_useful" and r["rejected_by"] is None
    assert "NON_FIT_TRADE" in r["flags"]


def test_rule_off_when_disabled_or_missing(profile, off):
    kw = dict(title="Catering Services for Conference", naics="722320", description="website software cloud")
    assert s(off, **kw)["rejected_by"] is None
    p = copy.deepcopy(profile)
    del p["intake"]["non_fit_trades"]
    assert s(p, **kw)["rejected_by"] is None


def test_trades_can_be_word_lists(profile):
    p = copy.deepcopy(profile)
    p["intake"]["non_fit_trades"]["trades"] = {"pest_control": ["pest control", "exterminator"]}
    assert non_fit_trade(notice(title="Pest Control Services"), p) == ("pest_control", "pest control")
    assert non_fit_trade(notice(title="Pest Controller Software"), p) is None


# --------------------------------------- (b) real Pardo leads never excluded ---

KEPT = [
    # VA medical center buying laptops / servers
    dict(title="Laptop Computers for VA Medical Center", naics="334111", psc="7010",
         description="Deliver 200 Dell laptops to the medical center."),
    dict(title="Medical Center Equipment", naics="334111", psc="7021", description="Deliver servers."),
    # flooring inside a construction project
    dict(title="Carpet and LVT Installation - Building 12 Construction Phase 2", naics="238330",
         description="Install carpet tile and LVT."),
    # vehicle-mounted IT
    dict(title="Vehicle Mounted Rugged Laptops", naics="334111", description="Deliver laptops."),
    # E-Rate school network equipment / cabling
    dict(title="School District Network Switches (E-rate Funded)", naics="423430",
         description="Cisco switches and access points.", set_aside_code=None, source="erate"),
    dict(title="E-Rate Category 2 Network Equipment", naics="423430",
         description="Switches, access points. Form 470 posted with USAC.", set_aside_code=None),
    # cloud / software
    dict(title="AWS Cloud Migration Support", naics="541512", psc="DA01", description="Remote work."),
    dict(title="Food Service Software License Renewal", naics="511210",
         description="License renewal for the cafeteria point-of-sale software."),
    # plain flooring
    dict(title="Replace Flooring in Building 10", naics="238330", psc="Z2DA",
         description="Remove VCT and install luxury vinyl tile."),
]


@pytest.mark.parametrize("kw", KEPT, ids=[k["title"][:40] for k in KEPT])
def test_real_pardo_leads_are_not_screened(profile, off, kw):
    r = s(profile, **kw)
    assert r["rejected_by"] != "non_fit_trade", r["reasons"]
    assert "NON_FIT_TRADE" not in r["flags"]
    before = s(off, **kw)
    assert (r["bucket"], r["score"], r["rejected_by"]) == (before["bucket"], before["score"], before["rejected_by"])
    assert r["bucket"] != "not_useful", r["reasons"]


@pytest.mark.parametrize("title,extra", [
    ("Structured Cabling and Wi-Fi Access Points - Library Renovation", {}),
    ("Network Switches for Hospital Nursing Wing", {}),
    ("Fiber Optic Backbone - Building Construction Phase 1", {}),
    ("Rugged Mobile Data Terminals for Police Vehicles", {}),
    ("Firewall Replacement - Dental Clinic", {}),
    ("Server Room HVAC Monitoring Software", {}),
    ("Flooring Replacement for Dining Facility", {}),
    ("Carpet Tile Replacement - Custodial Closets", {}),
    ("Help Desk Support for Fleet Management System", {"naics": "541513"}),   # IT NAICS
    ("Vehicle Telematics Services", {"psc": "DA10"}),                        # IT PSC
    ("Trucks and Equipment Lot 4", {"description": "Deliver 40 Dell laptops and 10 servers."}),  # hardware delivery
])
def test_protection_rules(profile, title, extra):
    assert non_fit_trade(notice(title=title, **extra), profile) is None, title


def test_social_network_is_not_a_network(profile):
    assert non_fit_trade(notice(title="Catering for Social Network Event"), profile)[0] == "catering_food"
    assert non_fit_trade(notice(title="Catering Network Event"), profile) is None


def test_janitorial_floor_words_do_not_count_as_flooring(profile):
    for t in ("Floor Care Services", "VCT Stripping and Waxing", "Carpet Cleaning Services"):
        assert non_fit_trade(notice(title=t), profile)[0] == "janitorial", t


def test_description_trade_words_do_not_screen(profile):
    r = s(profile, title="Laptop Refresh", naics="334111",
          description="Deliver to the VA medical center; janitorial staff will clear the dock; "
                      "parking lot and catering areas closed.")
    assert r["rejected_by"] is None and "NON_FIT_TRADE" not in r["flags"]


# ---------------------------------------------------- (c) SPIN_REQUIRED flag ---

@pytest.mark.parametrize("kw", [
    dict(title="E-Rate Category 2 Wireless Upgrade"),
    dict(title="Erate network equipment"),
    dict(title="Network refresh", description="Bids per FCC Form 470 #12345."),
    dict(title="Network refresh", description="Vendor files Form 471 paperwork."),
    dict(title="Switches", description="Funded through USAC."),
    dict(title="Switches", description="Provide your SPIN with the bid."),
    dict(title="Switches", description="Universal Service Administrative Company rules apply."),
    dict(title="Network switches", source="erate"),
])
def test_spin_required_flag(profile, off, kw):
    kw = dict(dict(naics="423430", set_aside_code=None), **kw)
    r = s(profile, **kw)
    before = s(off, **kw)
    assert "SPIN_REQUIRED" in r["flags"]
    assert any(x.startswith("⚑ SPIN_REQUIRED") for x in r["reasons"])
    # non-destructive: score, bucket and reject reason unchanged
    assert (r["score"], r["bucket"], r["rejected_by"]) == (before["score"], before["bucket"], before["rejected_by"])


@pytest.mark.parametrize("kw", [
    dict(title="Spin up AWS servers for USACE Savannah District", naics="541512", psc="DA01",
         description="Moderate workload; spin-off of an older system; spinning disks."),
    dict(title="USACE Mobile District laptops", naics="334111"),
    dict(title="Exchange rate data feed", naics="541512"),
    dict(title="Network refresh", description="Form 4700 is not a thing."),
])
def test_spin_false_positives(profile, kw):
    assert "SPIN_REQUIRED" not in s(profile, **kw)["flags"]


def test_spin_on_rejected_notice_keeps_reject(profile, off):
    kw = dict(title="E-Rate wireless upgrade", naics="423430", set_aside_code="8A")  # untargeted
    r, before = s(profile, **kw), s(off, **kw)
    assert r["rejected_by"] == before["rejected_by"] == "set_aside"
    assert r["bucket"] == "not_useful" and "SPIN_REQUIRED" in r["flags"]
    kw = dict(title="E-Rate wireless upgrade", naics="423430", response_deadline=NOW - timedelta(days=1))
    r = s(profile, **kw)
    assert r["rejected_by"] == "deadline_passed" and "SPIN_REQUIRED" in r["flags"]


def test_spin_with_non_fit_trade_screen_both_apply(profile):
    r = s(profile, title="Custodial Services", naics="561720",
          description="E-Rate funded school; floor care for carpet, flooring and vinyl areas.")
    assert "SPIN_REQUIRED" in r["flags"] and r["bucket"] == "not_useful"


def test_spin_default_on_without_config_and_can_be_disabled(profile):
    p = copy.deepcopy(profile)
    del p["intake"]["spin_required"]
    assert "SPIN_REQUIRED" in s(p, title="E-Rate switches", naics="423430")["flags"]
    p["intake"]["spin_required"] = False
    assert "SPIN_REQUIRED" not in s(p, title="E-Rate switches", naics="423430")["flags"]


# --------------------------------------------------------------- profile check ---

@pytest.fixture
def raw():
    return yaml.safe_load(Path(load_profiles()["pardo-digital"]["_path"]).read_text(encoding="utf-8"))


def test_shipped_profile_passes_check(raw):
    assert check(raw)[0] == []


@pytest.mark.parametrize("mutate,needle", [
    (lambda nf, sp: nf.update(bogus=1), "unknown key intake.non_fit_trades.bogus"),
    (lambda nf, sp: nf.update(enabled="yes"), "non_fit_trades.enabled"),
    (lambda nf, sp: nf.update(trades={}), "non_fit_trades.trades"),
    (lambda nf, sp: nf["trades"].update(roofing="(unclosed"), "non_fit_trades.trades.roofing"),
    (lambda nf, sp: nf["trades"].update(BadName="x"), "lower_snake_case"),
    (lambda nf, sp: nf.update(protect_regex="[bad"), "non_fit_trades.protect_regex"),
    (lambda nf, sp: nf.update(protect_naics=[541512]), "non_fit_trades.protect_naics"),
    (lambda nf, sp: nf.update(protect_naics=["54x"]), "protect_naics"),
    (lambda nf, sp: nf.update(strict_trades=["nope"]), "strict_trades"),
    (lambda nf, sp: sp.update(regex="(bad"), "spin_required.regex"),
    (lambda nf, sp: sp.update(sources="erate"), "spin_required.sources"),
    (lambda nf, sp: sp.update(other=1), "unknown key intake.spin_required.other"),
])
def test_profile_check_validates_new_blocks(raw, mutate, needle):
    mutate(raw["intake"]["non_fit_trades"], raw["intake"]["spin_required"])
    errors = check(raw)[0]
    assert any(needle in e for e in errors), errors


# ------------------------------------------------- score_all: never hide or drop ---

@pytest.fixture
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    yield
    metadata.drop_all(engine)
    metadata.create_all(engine)


def _row(nid, **kw):
    o = notice(notice_id=nid, **kw)
    o.update(solicitation_number=f"SOL-{nid}", posted_at=NOW - timedelta(days=1),
             source=kw.get("source", "bulk_csv"), version=1, link=f"https://sam.gov/opp/{nid}/view",
             response_deadline=datetime.now(timezone.utc) + timedelta(days=20))
    return o


def test_score_all_never_deletes_and_keeps_visible_leads(fresh_db):
    profiles = load_profiles()
    cater = dict(title="Catering Services for Conference", naics="722320", description="website software cloud")
    rows = [_row("visible", **cater), _row("new", **cater), _row("labelled", **cater),
            _row("laptops", title="Laptop Computers for VA Medical Center", naics="334111", psc="7010",
                 description="Deliver 200 Dell laptops."),
            _row("erate", title="Network Switches", naics="423430", set_aside_code=None,
                 description="E-Rate Category 2; Form 470 posted.")]
    with engine.begin() as conn:
        conn.execute(insert(opportunities), rows)
        # "visible" is already on the board from an older profile version
        conn.execute(insert(scores), [{"notice_id": "visible", "profile_id": "pardo-digital", "score": 50.0,
                                       "bucket": "maybe", "reasons": ["old"], "flags": [], "notice_version": 1,
                                       "profile_hash": "old-profile"}])
        conn.execute(insert(feedback), [{"notice_id": "labelled", "profile_id": "pardo-digital",
                                         "label": "interested", "author": "julio"}])
    for rescore in (False, True):
        scoring.score_all(profiles, rescore=rescore)
        with engine.connect() as conn:
            got = {r.notice_id: r for r in conn.execute(select(scores))}
            assert {r.notice_id for r in conn.execute(select(opportunities))} == {r["notice_id"] for r in rows}
        assert set(got) == {r["notice_id"] for r in rows}                 # nothing dropped
        assert got["new"].bucket == "not_useful" and got["new"].rejected_by == "non_fit_trade"
        assert got["visible"].bucket != "not_useful" and "NON_FIT_TRADE" in got["visible"].flags
        assert got["labelled"].bucket != "not_useful" and "NON_FIT_TRADE" in got["labelled"].flags
        assert got["laptops"].bucket == "interested" and "NON_FIT_TRADE" not in got["laptops"].flags
        assert "SPIN_REQUIRED" in got["erate"].flags and got["erate"].bucket != "not_useful"
