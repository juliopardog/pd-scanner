"""Discovery re-aim (Dec 12 audit): ranking-only boosts, watch flags and down-ranks.

Rules (config/profiles/pardo-digital.yaml `discovery:`, defaults in
scanner/scoring.py DISCOVERY_DEFAULTS):
  1a SDVOSB/VOSB set-asides boosted           1b VA NCO 7 (36C247) boosted for IT + 238330
  1c HUBZone WATCH flag + small ranking boost (certification pending: never eligible)
  2  238330 untouched; 236220 down-ranked + flagged unless SDVOSB/VOSB flooring-dominant
  3  OEM-authorization brand-name resale penalised unless SDVOSB/VOSB or partner on file

Hard invariants: nothing here rejects, hides, deletes or labels a notice, and no
lead's label or status changes.
"""
import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from sqlalchemy import insert, select

from scanner import scoring
from scanner.config import ingest_set_asides, load_profiles
from scanner.db import engine, feedback, metadata, opportunities, scores, status_proposals
from scanner.profile_check import check
from scanner.scoring import HUBZONE_WATCH_TEXT, KEEP_LABELS, rescue_worthy, score_notice

NOW = datetime(2026, 12, 12, 12, tzinfo=timezone.utc)
VET = ["SDVOSBC", "SDVOSBS", "VOSB", "VSA", "VSS"]


@pytest.fixture(scope="module")
def profile():
    return load_profiles()["pardo-digital"]


@pytest.fixture(scope="module")
def plain(profile):
    """The same profile without the discovery block: the 'before' scores."""
    p = copy.deepcopy(profile)
    p.pop("discovery")
    return p


def pts(profile, block):
    return float(profile["discovery"][block]["points"])


def notice(**kw):
    base = {
        "notice_id": "x", "solicitation_number": "W912-26-Q-0001", "title": "", "description": "",
        "type": "Solicitation", "base_type": "Solicitation", "set_aside_code": "SBA", "naics": None,
        "psc": None, "pop_state": None, "office_state": None, "office": None, "subtier": None,
        "department": None, "active": "Yes", "response_deadline": NOW + timedelta(days=20),
    }
    base.update(kw)
    return base


# Moderate notices (well under the 100 cap, so every point shows).
IT = dict(title="Software Development Services", naics="541511",
          description="Work performed remotely at the contractor's facility.")
FLOOR = dict(title="Carpet Replacement", naics="238330", pop_state="SC",
             description="Remove the existing material and install new.")
FLOOR_236 = dict(title="Replace Carpet in Clinic", naics="236220", pop_state="GA",
                 description="Remove carpet and install carpet tile flooring.")
RESELL = dict(title="Dell Laptops", naics="334111", psc="7010",
              description="Deliver 40 laptops. Offeror must be an authorized reseller.")


def s(o, p):
    return score_notice(o, p, NOW)


# ------------------------------------------------------------- 1a SDVOSB / VOSB ---

def test_vosb_is_a_targeted_set_aside(profile):
    assert "VOSB" in profile["set_asides"]
    r = s(notice(**IT, set_aside_code="VOSB"), profile)
    assert r["rejected_by"] is None and r["bucket"] != "not_useful", r["reasons"]


@pytest.mark.parametrize("code", ["SDVOSBC", "SDVOSBS", "VOSB"])
def test_sdvosb_vosb_boost_vs_identical_unrestricted(profile, plain, code):
    sdv, none = s(notice(**IT, set_aside_code=code), profile), s(notice(**IT, set_aside_code=None), profile)
    assert sdv["rejected_by"] is None and none["rejected_by"] is None
    sa = profile["set_asides"]
    assert sdv["score"] - none["score"] == pytest.approx(sa[code] - sa["NONE"] + pts(profile, "vet_set_aside"))
    assert sdv["score"] > none["score"]
    assert any(r.startswith(f"+{pts(profile, 'vet_set_aside'):g} SDVOSB/VOSB priority") for r in sdv["reasons"])
    assert not any("SDVOSB/VOSB priority" in r for r in none["reasons"])
    # the boost is exactly the discovery points on top of the old score
    assert sdv["score"] - s(notice(**IT, set_aside_code=code), plain)["score"] == pytest.approx(
        pts(profile, "vet_set_aside"))


@pytest.mark.parametrize("code", ["VSA", "VSS"])
def test_va_vets_first_codes_get_the_same_boost(profile, plain, code):
    a, b = s(notice(**IT, set_aside_code=code), profile), s(notice(**IT, set_aside_code=code), plain)
    assert a["score"] - b["score"] == pytest.approx(pts(profile, "vet_set_aside"))


@pytest.mark.parametrize("code", ["SBA", "SBP", None])
def test_no_vet_boost_for_other_set_asides(profile, plain, code):
    assert s(notice(**IT, set_aside_code=code), profile)["score"] == s(notice(**IT, set_aside_code=code), plain)["score"]


# ------------------------------------------------------------- 1b VA NCO 7 ---

@pytest.mark.parametrize("kw", [
    {"solicitation_number": "36C24726Q0123"},
    {"solicitation_number": "36c247-26-r-0001"},
    {"office": "NETWORK CONTRACT OFFICE 7 (36C247)"},
    {"office": "VA NCO 7 Augusta"},
    {"subtier": "Veterans Affairs, NCO07"},
])
def test_nco7_boost_for_it(profile, kw):
    base = s(notice(**IT), profile)
    va = s(notice(**IT, **kw), profile)
    assert va["score"] - base["score"] == pytest.approx(pts(profile, "va_nco7"))
    assert "VA_NCO7" in va["flags"] and "VA_NCO7" not in base["flags"]
    assert any("VA Network Contract Office 7" in r for r in va["reasons"])
    assert va["bucket"] in ("interested", "maybe") and va["rejected_by"] is None


@pytest.mark.parametrize("code", ["SBA", "SDVOSBC"])
def test_nco7_boost_for_238330_flooring(profile, code):
    base = s(notice(**FLOOR, set_aside_code=code), profile)
    va = s(notice(**FLOOR, set_aside_code=code, solicitation_number="36C24726Q0456"), profile)
    assert base["track"] == va["track"] == "flooring" and va["lane"] == "A"
    assert va["score"] - base["score"] == pytest.approx(pts(profile, "va_nco7"))
    assert "VA_NCO7" in va["flags"]


@pytest.mark.parametrize("kw", [{"solicitation_number": "36C24626Q0001"},     # NCO 6, not 7
                                {"office": "NETWORK CONTRACT OFFICE 17"}])
def test_other_va_offices_get_no_nco7_boost(profile, kw):
    assert s(notice(**IT, **kw), profile)["score"] == s(notice(**IT), profile)["score"]


def test_nco7_boost_not_for_other_lanes(profile):
    """Only IT/cloud, supply & resell (Dec 22) and 238330 flooring: a painting job is not boosted."""
    kw = dict(title="Painting and Flooring", naics="238320", pop_state="GA", description="paint and flooring")
    base, va = s(notice(**kw), profile), s(notice(**kw, solicitation_number="36C24726Q0999"), profile)
    assert va["score"] == base["score"] and "VA_NCO7" not in va["flags"], (kw, va["reasons"])


def test_nco7_boost_for_hardware_resale(profile):
    """Dec 22 review: VA Southeast hardware buys (barcode printers 36C24727Q0150) got no NCO 7 boost."""
    kw = dict(title="Laptops", naics="334111", psc="7010", description="Deliver laptops.")
    base, va = s(notice(**kw), profile), s(notice(**kw, solicitation_number="36C24726Q0999"), profile)
    assert va["track"] == "resell_supply" and "VA_NCO7" in va["flags"], va["reasons"]
    assert va["score"] == min(100.0, base["score"] + pts(profile, "va_nco7"))


# ------------------------------------------------------------- 1c HUBZone watch ---

def _no_certified_claim(reasons):
    text = " ".join(reasons).lower()
    assert "hubzone-certified" not in text and "hubzone certified" not in text
    assert "pardo is hubzone" not in text


def test_hubzone_codes_stay_uncertified(profile):
    """Gating unchanged: HZC/HZS are not targeted, are uncertified, never rescue-worthy."""
    for code in ("HZC", "HZS"):
        assert code not in profile["set_asides"]
        assert code in profile["intake"]["uncertified_set_asides"]
        assert not rescue_worthy(code, profile)
        assert code not in ingest_set_asides({"p": profile})
    assert profile["discovery"]["hubzone_watch"]["set_aside_codes"] == ["HZC", "HZS"]


@pytest.mark.parametrize("code", ["HZC", "HZS"])
def test_hubzone_set_aside_bid_still_rejected_but_watch_flagged(profile, plain, code):
    r, before = s(notice(**IT, set_aside_code=code), profile), s(notice(**IT, set_aside_code=code), plain)
    assert r["rejected_by"] == before["rejected_by"] == "set_aside"
    assert r["bucket"] == before["bucket"] == "not_useful" and r["score"] == before["score"] == 0
    assert "HUBZONE_WATCH" in r["flags"]
    assert any(HUBZONE_WATCH_TEXT in x for x in r["reasons"])
    _no_certified_claim(r["reasons"])


@pytest.mark.parametrize("code", ["HZC", "HZS"])
def test_hubzone_capture_lead_flagged_boosted_and_capped_at_maybe(profile, plain, code):
    kw = dict(IT, set_aside_code=code, type="Sources Sought", base_type="Sources Sought")
    r, before = s(notice(**kw), profile), s(notice(**kw), plain)
    assert r["rejected_by"] is None and r["pursuit"] == "capture"
    assert {"CERTIFICATION", "HUBZONE_WATCH"} <= set(r["flags"])
    assert r["bucket"] == before["bucket"] and r["bucket"] != "interested"   # never bid-ready
    assert r["score"] > before["score"]
    assert any(f"⚑ HUBZONE_WATCH: {HUBZONE_WATCH_TEXT}" in x for x in r["reasons"])
    assert any("ranking only" in x for x in r["reasons"])
    _no_certified_claim(r["reasons"])


@pytest.mark.parametrize("phrase", ["HUBZone price evaluation preference", "FAR 52.219-4 applies",
                                    "price evaluation preference for HUBZone small business concerns"])
def test_hubzone_price_preference_on_it_is_watch_only(profile, plain, phrase):
    # SDVOSB IT notice: already above every line, so the full watch points show
    # (near a line they are capped; see the next test)
    kw = dict(IT, description=IT["description"] + f" {phrase}.", set_aside_code="SDVOSBC")
    no_hz = copy.deepcopy(profile)
    no_hz["discovery"]["hubzone_watch"]["enabled"] = False
    r, before = s(notice(**kw), profile), s(notice(**kw), no_hz)
    assert before["bucket"] == s(notice(**kw), plain)["bucket"]
    assert "HUBZONE_WATCH" in r["flags"]
    assert r["score"] - before["score"] == pytest.approx(pts(profile, "hubzone_watch"))
    assert r["bucket"] == before["bucket"] and r["rejected_by"] == before["rejected_by"]
    _no_certified_claim(r["reasons"])


def test_hubzone_points_never_cross_a_bucket_or_alert_line(profile):
    kw = dict(IT, description=IT["description"] + " HUBZone price evaluation preference.")
    p = copy.deepcopy(profile)
    p["discovery"]["hubzone_watch"]["enabled"] = False
    base = s(notice(**kw), p)["score"]
    p = copy.deepcopy(profile)
    p["thresholds"].update(interested=base + 1, instant_alert=base + 2, maybe=base - 10)
    r = s(notice(**kw), p)
    assert r["bucket"] == "maybe" and base <= r["score"] < base + 1, r["reasons"]
    assert "HUBZONE_WATCH" in r["flags"]


def test_hubzone_watch_only_for_it_tracks(profile):
    r = s(notice(**dict(FLOOR, description=FLOOR["description"] + " HUBZone price evaluation preference.")), profile)
    assert r["track"] == "flooring" and "HUBZONE_WATCH" not in r["flags"]
    r = s(notice(**FLOOR, set_aside_code="HZC"), profile)        # flooring HZ bid: plain reject, no watch
    assert r["rejected_by"] == "set_aside" and "HUBZONE_WATCH" not in r["flags"]


# ------------------------------------------------------------- 2 238330 / 236220 ---

@pytest.mark.parametrize("code", ["SBA", "SBP", "SDVOSBC", "VSA"])
def test_238330_still_discovered_with_no_regression(profile, plain, code):
    r, before = s(notice(**FLOOR, set_aside_code=code), profile), s(notice(**FLOOR, set_aside_code=code), plain)
    assert r["rejected_by"] is None and r["track"] == "flooring" and r["lane"] == "A"
    assert r["bucket"] == before["bucket"] and r["bucket"] != "not_useful"
    assert r["score"] >= before["score"]
    assert "LOW_PRIORITY_NAICS" not in r["flags"]
    if code not in VET:
        assert r["score"] == before["score"]


def test_238330_reach_unchanged_in_profile(profile):
    assert profile["tracks"]["flooring"]["naics"]["238330"] == 30
    assert profile["intake"]["naics_lanes"]["238330"] == "A"
    assert "238330" not in profile["intake"]["excluded_naics"]
    assert "238330" not in profile["discovery"]["low_priority_naics"]["naics"]


@pytest.mark.parametrize("code", ["SBA", "SBP"])
def test_236220_flooring_without_vet_set_aside_is_down_ranked_and_flagged(profile, plain, code):
    r, before = s(notice(**FLOOR_236, set_aside_code=code), profile), s(notice(**FLOOR_236, set_aside_code=code), plain)
    assert before["rejected_by"] is None and r["rejected_by"] is None
    assert "LOW_PRIORITY_NAICS" in r["flags"]
    assert before["score"] - r["score"] == pytest.approx(pts(profile, "low_priority_naics"))


@pytest.mark.parametrize("code", ["SDVOSBC", "SDVOSBS", "VOSB"])
def test_236220_sdvosb_flooring_dominant_is_normal_flooring(profile, plain, code):
    r, before = s(notice(**FLOOR_236, set_aside_code=code), profile), s(notice(**FLOOR_236, set_aside_code=code), plain)
    assert r["rejected_by"] is None and r["track"] == "flooring"
    assert "LOW_PRIORITY_NAICS" not in r["flags"]
    assert r["score"] - before["score"] == pytest.approx(pts(profile, "vet_set_aside"))   # boost, no penalty
    assert any("scored as normal flooring" in x for x in r["reasons"])


def test_236220_sdvosb_not_flooring_focused_stays_low_priority(profile, plain):
    """SDVOSB but the work is not flooring (scored on the IT track): flagged and down-ranked."""
    kw = dict(IT, naics="236220", set_aside_code="SDVOSBC")
    r, before = s(notice(**kw), profile), s(notice(**kw), plain)
    assert r["track"] == "cloud_it" and r["rejected_by"] is None
    assert "LOW_PRIORITY_NAICS" in r["flags"]
    assert r["score"] == pytest.approx(before["score"] + pts(profile, "vet_set_aside") - pts(profile, "low_priority_naics"))


def test_236220_not_flooring_dominant_kept_by_label_is_flagged(profile):
    kw = dict(title="Building 10 Renovation", naics="236220", pop_state="GA", set_aside_code="SDVOSBC",
              description="Renovate the building including some flooring.")
    assert s(notice(**kw), profile)["rejected_by"] == "not_flooring"          # unchanged gate
    r = score_notice(notice(**kw), profile, NOW, label="interested")
    assert "LOW_PRIORITY_NAICS" in r["flags"] and "KEPT_BY_LABEL" in r["flags"]


def test_down_rank_never_hides_a_shown_notice(profile):
    p = copy.deepcopy(profile)
    p["discovery"]["low_priority_naics"]["enabled"] = False
    base = s(notice(**FLOOR_236, set_aside_code="SBA"), p)["score"]
    p = copy.deepcopy(profile)
    p["thresholds"].update(maybe=base - 3, interested=base + 20, instant_alert=base + 25)
    r = s(notice(**FLOOR_236, set_aside_code="SBA"), p)
    assert r["score"] < p["thresholds"]["maybe"]                 # ranked down ...
    assert r["bucket"] == "maybe" and r["rejected_by"] is None   # ... but still shown
    assert any("never hidden" in x for x in r["reasons"])


# ------------------------------------------------------------- 3 OEM-authorization resale ---

@pytest.mark.parametrize("phrase", [
    "Offeror must be an authorized reseller.",
    "Only an authorized distributor may quote.",
    "Provide a letter of authorization from the OEM.",
    "Include the manufacturer's authorization letter.",
    "This is a brand name only requirement.",
])
@pytest.mark.parametrize("code", [None, "SBA", "SBP"])
def test_oem_resale_penalised_for_unrestricted_and_non_vet(profile, phrase, code):
    kw = dict(RESELL, description=f"Deliver 40 laptops. {phrase}", set_aside_code=code)
    # Keep the SBA hardware boost on both sides to isolate the OEM penalty. The
    # line-card signal is off here: Dell is on the card (see the test below).
    profile = copy.deepcopy(profile)
    profile["discovery"]["linecard_sourcing"]["enabled"] = False
    plain = copy.deepcopy(profile)
    plain["discovery"]["oem_resale"]["enabled"] = False
    r, before = s(notice(**kw), profile), s(notice(**kw), plain)
    assert "OEM_AUTHORIZATION" in r["flags"], r["reasons"]
    assert before["score"] - r["score"] == pytest.approx(pts(profile, "oem_resale"))
    assert r["rejected_by"] is None and before["rejected_by"] is None      # penalty only
    assert r["bucket"] != "not_useful"


@pytest.mark.parametrize("code", VET)
def test_oem_resale_not_penalised_for_sdvosb_vosb(profile, plain, code):
    r, before = s(notice(**RESELL, set_aside_code=code), profile), s(notice(**RESELL, set_aside_code=code), plain)
    assert "OEM_AUTHORIZATION" not in r["flags"]
    assert r["score"] >= before["score"]
    assert any("no OEM-resale penalty" in x for x in r["reasons"])


def test_oem_resale_reduced_when_brand_on_linecard(profile):
    """Dec 22: being on the TD SYNNEX line card is not OEM authorization, but the
    product can be sourced, so the penalty is oem_points, not the blanket -15."""
    kw = dict(RESELL, set_aside_code=None)
    off = copy.deepcopy(profile)
    off["discovery"]["oem_resale"]["enabled"] = False
    r, before = s(notice(**kw), profile), s(notice(**kw), off)
    assert "OEM_AUTHORIZATION" in r["flags"] and "LINECARD" in r["flags"], r["reasons"]
    assert before["score"] - r["score"] == pytest.approx(profile["discovery"]["linecard_sourcing"]["oem_points"])
    assert any("is on the TD SYNNEX line card, so -5 instead of -15" in x for x in r["reasons"])


def test_oem_resale_not_penalised_when_partner_on_file(profile, plain):
    # Julio, Dec 22: partner status or a letter on file for these two only.
    assert profile["discovery"]["oem_resale"]["partners_on_file"] == ["HP", "Synology"]
    profile = copy.deepcopy(profile)
    profile["discovery"]["linecard_sourcing"]["enabled"] = False
    p = copy.deepcopy(profile)
    p["discovery"]["oem_resale"]["partners_on_file"] = ["Dell"]
    r = s(notice(**RESELL, set_aside_code=None), p)
    assert "OEM_AUTHORIZATION" not in r["flags"]
    assert r["score"] == s(notice(**RESELL, set_aside_code=None), plain)["score"]
    assert any("Dell is a partner/distributor on file" in x for x in r["reasons"])
    p["discovery"]["oem_resale"]["partners_on_file"] = ["Lenovo"]            # other brand: penalised
    assert "OEM_AUTHORIZATION" in s(notice(**RESELL, set_aside_code=None), p)["flags"]


def test_brand_name_or_equal_is_not_oem_resale(profile, plain):
    profile = copy.deepcopy(profile)
    profile["discovery"]["linecard_sourcing"]["enabled"] = False
    kw = dict(RESELL, description="Deliver 40 laptops, brand name or equal.", set_aside_code=None)
    r = s(notice(**kw), profile)
    assert "OEM_AUTHORIZATION" not in r["flags"]
    assert r["score"] == s(notice(**kw), plain)["score"]


def test_oem_penalty_never_hides(profile):
    kw = dict(RESELL, set_aside_code=None)
    p = copy.deepcopy(profile)
    p["discovery"]["oem_resale"]["enabled"] = False
    base = s(notice(**kw), p)["score"]
    p = copy.deepcopy(profile)
    p["thresholds"].update(maybe=base - 5, interested=base + 20, instant_alert=base + 25)
    r = s(notice(**kw), p)
    assert "OEM_AUTHORIZATION" in r["flags"]
    assert r["bucket"] == "maybe" and r["rejected_by"] is None


# ------------------------------------------------------------- invariants ---

BATCH = [
    ("it-none", dict(IT, set_aside_code=None)),
    ("it-sdv", dict(IT, set_aside_code="SDVOSBC")),
    ("it-vosb", dict(IT, set_aside_code="VOSB")),
    ("it-nco7", dict(IT, solicitation_number="36C24726Q0001")),
    ("it-hzc", dict(IT, set_aside_code="HZC")),
    ("it-hzs-ss", dict(IT, set_aside_code="HZS", type="Sources Sought", base_type="Sources Sought")),
    ("it-hzpref", dict(IT, description="Remote work. HUBZone price evaluation preference.")),
    ("floor-sba", dict(FLOOR)),
    ("floor-nco7", dict(FLOOR, solicitation_number="36C24726Q0002")),
    ("f236-sba", dict(FLOOR_236)),
    ("f236-sdv", dict(FLOOR_236, set_aside_code="SDVOSBC")),
    ("f236-reno", dict(title="Building Renovation", naics="236220", pop_state="GA", set_aside_code="SDVOSBC")),
    ("oem-none", dict(RESELL, set_aside_code=None)),
    ("oem-sdv", dict(RESELL, set_aside_code="SDVOSBC")),
    ("noise", dict(title="Dental X-Ray Sterilizer", naics="339114", set_aside_code=None)),
]
RANK = {"not_useful": 0, "maybe": 1, "interested": 2}


@pytest.mark.parametrize("label", [None, "interested", "bid", "not_interested", "no_bid"])
def test_discovery_never_rejects_or_hides_anything(profile, plain, label):
    for nid, kw in BATCH:
        o = notice(notice_id=nid, **kw)
        snapshot = copy.deepcopy(o)
        r = score_notice(o, profile, NOW, label=label)
        before = score_notice(copy.deepcopy(o), plain, NOW, label=label)
        assert o == snapshot, f"{nid}: scoring mutated the notice"
        assert r["rejected_by"] == before["rejected_by"], (nid, r["reasons"])
        if before["bucket"] != "not_useful":
            assert r["bucket"] != "not_useful", (nid, r["reasons"])
        if r["rejected_by"] is None and label not in KEEP_LABELS:
            assert RANK[r["bucket"]] >= min(RANK[before["bucket"]], 1), nid
        assert set(before["flags"]) <= set(r["flags"]), nid   # only adds flags


@pytest.fixture
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    yield
    metadata.drop_all(engine)
    metadata.create_all(engine)


def _db_row(nid, kw):
    o = notice(notice_id=nid, **kw)
    o.pop("subtier", None)
    o.update(solicitation_number=o["solicitation_number"] if o["solicitation_number"].startswith("36C")
             else f"SOL-{nid}", posted_at=NOW - timedelta(days=1), source="bulk_csv",
             response_deadline=datetime.now(timezone.utc) + timedelta(days=20), version=1,
             link=f"https://sam.gov/opp/{nid}/view")
    return o


def _table(conn, t):
    return sorted((tuple(r) for r in conn.execute(select(t))), key=repr)


def test_score_all_never_deletes_drops_hides_or_labels(fresh_db):
    profiles = load_profiles()
    rows = [_db_row(nid, kw) for nid, kw in BATCH]
    rows.append(_db_row("lead-1", dict(IT, set_aside_code=None)) | {"source": "manual"})   # hand-added lead
    with engine.begin() as conn:
        conn.execute(insert(opportunities), rows)
        conn.execute(insert(feedback), [
            {"notice_id": "oem-none", "profile_id": "pardo-digital", "label": "bid", "author": "julio"},
            {"notice_id": "f236-sba", "profile_id": "pardo-digital", "label": "interested", "author": "julio"},
            {"notice_id": "it-hzc", "profile_id": "pardo-digital", "label": "not_interested", "author": "julio"},
        ])
        conn.execute(insert(status_proposals), [
            {"notice_id": "it-sdv", "author": "bidsculper", "status": "bid", "reason": "fit", "state": "pending"}])
        conn.execute(insert(scores), [{
            "notice_id": "lead-1", "profile_id": "pardo-digital", "score": 42.0, "bucket": "maybe",
            "reasons": ["hand-added"], "flags": [], "notice_version": 1, "profile_hash": "manual"}])
        before = {t.name: _table(conn, t) for t in (opportunities, feedback, status_proposals)}
        lead_before = conn.execute(select(scores).where(scores.c.notice_id == "lead-1")).one()

    ids = {r["notice_id"] for r in rows}
    for rescore in (False, True, False):
        scoring.score_all(profiles, rescore=rescore)
        with engine.connect() as conn:
            for t in (opportunities, feedback, status_proposals):
                assert _table(conn, t) == before[t.name], f"{t.name} changed"
            got = {r.notice_id: r for r in conn.execute(select(scores))}
            assert conn.execute(select(scores.c.id)).all().__len__() == len(ids)
            # Dec 22: a hand-added lead is rescored now, but never dropped from the board
            lead = conn.execute(select(scores).where(scores.c.notice_id == "lead-1")).one()
            assert lead.id == lead_before.id and lead.bucket != "not_useful"
    assert set(got) == ids                                     # one score row per notice, none dropped
    with engine.connect() as conn:
        assert {r.notice_id for r in conn.execute(select(opportunities))} == ids
    # labels still drive the label rules exactly as before
    assert got["f236-sba"].bucket != "not_useful" and "LOW_PRIORITY_NAICS" in got["f236-sba"].flags
    assert "OEM_AUTHORIZATION" in got["oem-none"].flags and got["oem-none"].bucket != "not_useful"
    assert got["it-hzc"].rejected_by == "set_aside" and "HUBZONE_WATCH" in got["it-hzc"].flags
    assert "VA_NCO7" in got["it-nco7"].flags and "VA_NCO7" in got["floor-nco7"].flags
    # flags reach the bot brief
    from scanner.bidrecord import build_brief
    assert "OEM_AUTHORIZATION" in build_brief("oem-none", use_cache=False)["fit"]["flags"]


# ------------------------------------------------------------- profile check ---

@pytest.fixture
def raw_profile():
    return yaml.safe_load(Path(load_profiles()["pardo-digital"]["_path"]).read_text(encoding="utf-8"))


def test_shipped_profile_passes_check(raw_profile):
    assert check(raw_profile)[0] == []


@pytest.mark.parametrize("mutate, expected", [
    (lambda p: p.update(discovery=["x"]), "'discovery' must be a mapping"),
    (lambda p: p["discovery"].update(boosts={}), "discovery: unknown key 'boosts'"),
    (lambda p: p["discovery"].update(enabled="yes"), "discovery.enabled must be true or false"),
    (lambda p: p["discovery"]["vet_set_aside"].update(points=-5), "vet_set_aside.points must be a number from 0"),
    (lambda p: p["discovery"]["vet_set_aside"].update(points="lots"), "vet_set_aside.points must be a number"),
    (lambda p: p["discovery"]["vet_set_aside"].update(codes="SDVOSBC"), "vet_set_aside.codes must be a list"),
    (lambda p: p["discovery"]["va_nco7"].update(office_regex="(nco"), "va_nco7.office_regex is not a valid"),
    (lambda p: p["discovery"]["va_nco7"].update(tracks=["it"]), "va_nco7.tracks: unknown ['it']"),
    (lambda p: p["discovery"]["va_nco7"].update(naics=["2383"]), "'2383' is not a 6-digit NAICS"),
    (lambda p: p["discovery"]["va_nco7"].update(colour="red"), "va_nco7: unknown key 'colour'"),
    (lambda p: p["discovery"]["hubzone_watch"].update(flag="hz watch"), "must be UPPER_SNAKE_CASE"),
    (lambda p: p["discovery"]["hubzone_watch"].update(text_regex="[hub"), "text_regex is not a valid"),
    (lambda p: p["set_asides"].update(HZC=10) or p["intake"]["uncertified_set_asides"].remove("HZC"),
     "HUBZone is watch-only"),
    (lambda p: p["discovery"]["low_priority_naics"].update(flooring_track="floors"), "flooring_track must name"),
    (lambda p: p["discovery"]["oem_resale"].update(partners_on_file="Dell"), "partners_on_file must be a list"),
    (lambda p: p["discovery"]["oem_resale"].update(regex=""), "oem_resale.regex must be a regular expression"),
])
def test_check_profile_catches_discovery_mistakes(raw_profile, mutate, expected):
    p = copy.deepcopy(raw_profile)
    mutate(p)
    errors = check(p)[0]
    assert any(expected in e for e in errors), errors


def test_discovery_sub_blocks_fall_back_to_code_defaults(raw_profile):
    p = copy.deepcopy(raw_profile)
    p["discovery"] = {k: {} for k in scoring.DISCOVERY_DEFAULTS}
    assert check(p)[0] == []
    r = score_notice(notice(**IT, set_aside_code="SDVOSBC", solicitation_number="36C24726Q0001"), p, NOW)
    assert "VA_NCO7" in r["flags"] and any("SDVOSB/VOSB priority" in x for x in r["reasons"])


def test_profile_without_discovery_scores_as_before(plain):
    r = s(notice(**RESELL, set_aside_code=None, solicitation_number="36C24726Q0001"), plain)
    assert not {"VA_NCO7", "OEM_AUTHORIZATION", "HUBZONE_WATCH", "LOW_PRIORITY_NAICS"} & set(r["flags"])
