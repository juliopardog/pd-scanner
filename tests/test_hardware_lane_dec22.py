"""Dec 22 hardware-lane review, Pass 1 (items 1-6): Jev's brief, the SBA top-up,
lane C geography, clearance in the description, VA NCO 7 for resale, partners
and the TD SYNNEX line card. Each test fails on the scoring before Dec 22."""
import copy
from datetime import datetime, timedelta, timezone

import pytest

from scanner import jev, nmr
from scanner.config import load_profiles
from scanner.scoring import _delivery_goods, clearance_mentions, score_notice

NOW = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)


@pytest.fixture
def profile():
    return copy.deepcopy(load_profiles()["pardo-digital"])


def notice(**kw):
    base = {"notice_id": "x", "solicitation_number": "W912-27-Q-0001", "title": "", "description": "",
            "type": "Combined Synopsis/Solicitation", "active": "Yes", "source": "api",
            "set_aside_code": "SDVOSBC", "naics": None, "psc": None,
            "response_deadline": NOW + timedelta(days=21)}
    return {**base, **kw}


def s(o, p, **kw):
    return score_notice(o, p, NOW, **kw)


# ------------------------------------------------------------ 1. Jev's brief ---

def test_jev_brief_names_hardware_resale_first(profile):
    qs = jev.questions(profile)
    assert "it_hardware" in qs["line"]["criteria"] and "cots_it" in qs
    company = qs["fit"]["instructions"]
    assert company.index("hardware and software resale") < company.index("Cloud & IT services")
    assert "TD SYNNEX" in company and "spare parts" in company
    assert "equipment, supplies" not in qs["line"]["criteria"]["other"]


def test_jev_parse_reads_cots_it():
    out = jev.parse({"fit": {"score": 3}, "cots_it": {"noul": 0.83}, "line": {"choice": "it_hardware"}})
    assert out["cots_it"] == 0.83 and out["line"] == "it_hardware" and out["fit"] == 100.0


def test_brief_hash_follows_the_company_text(profile):
    before = jev.brief_hash(profile)
    profile["jev"]["company"] = "Something else"
    assert jev.brief_hash(profile) != before


LAPTOPS_GA = dict(title="Dell Latitude Laptops", naics="334111", psc="7021", pop_state="GA",
                  description="Deliver 60 new Dell Latitude laptops to the VA medical center.")


def test_low_jev_fit_no_longer_demotes_interested_hardware(profile):
    """Review 3.1: an SDVOSB laptop buy in GA scored 97 and still landed in maybe."""
    r = s(notice(**LAPTOPS_GA), profile, jev={"fit": 10, "it_remote": 0.1, "line": "other"})
    assert r["bucket"] == "interested" and "JEV_LOW_FIT" in r["flags"], r["reasons"]
    assert any("not moved because Jev has not been asked the hardware question" in x for x in r["reasons"])
    yes = s(notice(**LAPTOPS_GA), profile, jev={"fit": 10, "line": "it_hardware", "cots_it": 0.9})
    assert yes["bucket"] == "interested"


def test_jev_saying_not_an_it_product_still_moves_lane_c_down(profile):
    r = s(notice(**LAPTOPS_GA), profile, jev={"fit": 10, "line": "other", "cots_it": 0.1})
    assert r["bucket"] == "maybe" and "JEV_LOW_FIT" in r["flags"]


def test_jev_it_hardware_line_promotes_to_the_supply_track(profile):
    kw = dict(title="FY27 refresh", naics="423430", description="Annual technology refresh.", pop_state="GA")
    r = s(notice(**kw), profile, jev={"fit": 90, "line": "it_hardware", "cots_it": 0.9})
    assert r["track"] == "resell_supply" and r["bucket"] == "interested", r["reasons"]


# ----------------------------------------------------------- 2. SBA top-up ---

@pytest.mark.parametrize("title,naics,psc", [
    ("59--SWITCH,PRESSURE", "335313", "5930"),
    ("25--PLATE,FIREWALL", "336390", "2590"),
    ("66--MONITOR,VOLTAGE DEVIAT", "334515", "6625"),
    ("59--COUPLER,ANTENNA", "334220", "5985"),
    ("Pressure switch", "335313", None),           # IT word, no IT code
])
def test_sba_top_up_skips_dla_parts(profile, title, naics, psc):
    r = s(notice(title=title, naics=naics, psc=psc, set_aside_code="SBA"), profile)
    assert "SBA_NMR_SWEET_SPOT" not in r["flags"] and "SBA_HARDWARE" not in r["flags"], r["reasons"]
    assert not any("meets supply lane minimum" in x for x in r["reasons"])
    assert not nmr.is_hardware(naics, title, psc=psc)


@pytest.mark.parametrize("title,naics,psc", [
    ("Cisco Catalyst switches", "999999", "7B21"),
    ("Laptop computers", "334111", None),
    ("70--COMPUTER,DIGITAL", "334111", "7021"),     # FSC 70 is IT, not a part title
])
def test_sba_top_up_keeps_real_it_buys(profile, title, naics, psc):
    r = s(notice(title=title, naics=naics, psc=psc, set_aside_code="SBA"), profile)
    assert "SBA_NMR_SWEET_SPOT" in r["flags"], r["reasons"]


def test_trimmed_hardware_naics():
    assert {"334220", "335311", "339940"}.isdisjoint(nmr.HARDWARE_NAICS)


# -------------------------------------------------------- 3. lane C geography ---

@pytest.mark.parametrize("kw", [
    dict(title="Cisco Catalyst 9300 Switches", naics="334210", pop_state="OH", set_aside_code="SDVOSBC"),
    dict(title="Zebra Barcode Scanners", naics="334118", pop_state="VA", set_aside_code="VSA"),
    dict(title="iPads and Cases", naics="334111", pop_state="CO", set_aside_code="SDVOSBC"),
])
def test_out_of_state_hardware_is_not_rejected_on_geography(profile, kw):
    r = s(notice(**kw, description="Brand name items, delivered to the site."), profile)
    assert r["rejected_by"] is None and r["lane"] == "C", r["reasons"]
    assert any("delivery-only goods" in x for x in r["reasons"])


def test_delivery_signals(profile):
    lane = profile["intake"]["lanes"]["C"]
    assert _delivery_goods(lane, "annual buy", "annual buy", "", "7B21") == "product PSC 7B21"
    assert _delivery_goods(lane, "annual buy", "annual buy", "334118", "") == "product NAICS 334118"
    assert "description" in _delivery_goods(lane, "annual buy", "annual buy\ndeliver 40 laptops", "", "")
    assert _delivery_goods(lane, "annual buy", "annual buy\ninstall at the site", "", "") is None


# ------------------------------------------------------------- 4. clearance ---

IT_BUY = dict(title="Dell laptops", naics="334111", psc="7021", pop_state="GA")


def test_clearance_in_description_rejects_a_bid(profile):
    r = s(notice(**IT_BUY, description="Delivery personnel must hold a SECRET facility clearance (FCL)."), profile)
    assert r["rejected_by"] == "out_of_capability", r["reasons"]


@pytest.mark.parametrize("text", ["A DD 254 is not required.", "DD Form 254: N/A.",
                                  "No security clearance is required for delivery.",
                                  "Security Clearance: None", "Security clearance required: No",
                                  "DD 254: None"])
def test_clearance_said_not_needed_is_not_a_reject(profile, text):
    r = s(notice(**IT_BUY, description=f"Deliver 24 laptops. {text}"), profile)
    assert r["rejected_by"] is None and "CLEARANCE" not in r["flags"], r["reasons"]


def test_clearance_in_attachments_is_only_a_flag(profile):
    docs = "Section H. A DD Form 254 applies to this contract. " * 3
    r = s(notice(**IT_BUY, description="Deliver 24 laptops."), profile, doc_text=docs)
    assert r["rejected_by"] is None and "CLEARANCE_DOCS" in r["flags"], r["reasons"]


def test_clearance_on_a_capture_lead_is_a_flag(profile):
    r = s(notice(**IT_BUY, type="Sources Sought", description="Personnel need a security clearance."), profile)
    assert r["rejected_by"] is None and "CLEARANCE" in r["flags"]


def test_clearance_title_rule_catches_facility_clearance(profile):
    r = s(notice(title="AFOMIS laptops, SECRET facility clearance", naics="334111", pop_state="GA"), profile)
    assert r["rejected_by"] == "out_of_capability"


def test_clearance_mentions_respects_the_sentence(profile):
    cfg = profile["intake"]["clearance_text"]
    assert clearance_mentions("dd 254 not required. the vendor in china ships.", cfg) == []
    assert clearance_mentions("made in china. top secret clearance required.", cfg) == ["top secret"]


# -------------------------------------------------------- 5. VA NCO 7 resale ---

def test_va_nco7_boosts_hardware(profile):
    kw = dict(title="Desktop Barcode and Mobile Printers", naics="334118", psc="7025", pop_state="GA",
              set_aside_code="SDVOSBC", description="Deliver barcode printers.")
    base = s(notice(**kw), profile)
    va = s(notice(**kw, solicitation_number="36C24727Q0150"), profile)
    assert "VA_NCO7" in va["flags"] and base["track"] == "resell_supply", va["reasons"]


# ------------------------------------------------- 6. partners and line card ---

def test_synology_partner_skips_oem_penalty(profile):
    kw = dict(title="Synology Storage Server", naics="334112", psc="7B20", set_aside_code=None,
              description="Synology RS3621xs+. Offeror must be an authorized dealer.")
    r = s(notice(**kw), profile)
    assert "OEM_AUTHORIZATION" not in r["flags"] and "LINECARD" in r["flags"], r["reasons"]
    assert any("Synology is a partner/distributor on file" in x for x in r["reasons"])


def test_brand_off_the_line_card_is_flagged(profile):
    r = s(notice(title="Zebra ZT411 barcode printers", naics="334118", psc="7025", pop_state="GA",
                 description="Deliver 12 Zebra ZT411 thermal label printers."), profile)
    assert "SECOND_DISTRIBUTOR" in r["flags"] and "LINECARD" not in r["flags"], r["reasons"]


def test_linecard_discount_stays_on_the_supply_track(profile):
    """The line-card OEM discount is for resale; cloud/IT services keep the full penalty."""
    r = s(notice(title="Cloud migration services", naics="541512", set_aside_code=None,
                 description="Migrate the agency to AWS. Offeror must be an authorized partner of Cisco."), profile)
    assert r["track"] == "cloud_it" and "OEM_AUTHORIZATION" in r["flags"], r["reasons"]
    assert not any("TD SYNNEX line card, so -5" in x for x in r["reasons"])
