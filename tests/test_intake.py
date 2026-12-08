"""Intake widening (Gap 1): no-set-aside tracks, capture leads, lanes, geography
fallback, review flags, out-of-capability patterns, and the ingest/API side.

The per-rule notices live in tests/fixtures/intake_cases.yaml."""
import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select

from conftest import BOT_TOKEN
from scanner import api as api_mod
from scanner import geo, ingest, notify, scoring
from scanner.config import ingest_notice_types, ingest_set_asides, load_profiles
from scanner.db import engine, metadata, opportunities, scores
from scanner.profile_check import check
from scanner.scoring import flooring_dominant, lane_for, normalize_set_aside, score_notice

NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
DEADLINE = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=20)
CASES = yaml.safe_load((Path(__file__).parent / "fixtures" / "intake_cases.yaml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def profile():
    return load_profiles()["pardo-digital"]


def notice(**kw):
    days = kw.pop("deadline_days", 20)
    base = {
        "notice_id": "x", "title": "", "description": "", "type": "Solicitation",
        "base_type": "Solicitation", "set_aside_code": "SDVOSBC", "naics": None, "psc": None,
        "pop_state": None, "pop_zip": None, "pop_country": None, "office_state": None, "active": "Yes",
        "response_deadline": NOW + timedelta(days=days),
    }
    base.update(kw)
    return base


# ------------------------------------------------------ recorded cases ---

@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_intake_rule(profile, case):
    s = score_notice(notice(**case["notice"]), profile, NOW)
    exp = dict(case["expect"])
    why = s["reasons"]
    for name in exp.pop("flags", []):
        assert name in s["flags"], (name, s["flags"], why)
    for name in exp.pop("no_flags", []):
        assert name not in s["flags"], (name, s["flags"], why)
    reason = exp.pop("reason", None)
    if reason:
        assert any(reason in r for r in why), (reason, why)
    if "bucket" not in exp and exp.get("rejected_by", "missing") is None:
        assert s["bucket"] != "not_useful", why
    for key, value in exp.items():
        assert s[key] == value, (key, s[key], why)


def test_every_rejection_is_not_useful(profile):
    for case in CASES:
        s = score_notice(notice(**case["notice"]), profile, NOW)
        if s["rejected_by"]:
            assert s["bucket"] == "not_useful", case["id"]


# ------------------------------------------------------ rule units ---

@pytest.mark.parametrize("raw,expected", [
    ("SBA", "SBA"), ('["SBA"]', "SBA"), ('[""]', None), ("NONE", None), ("", None), (None, None), (" none ", None),
])
def test_normalize_set_aside(raw, expected):
    assert normalize_set_aside(raw) == expected


def test_flooring_allows_no_set_aside_when_configured(profile):
    p = copy.deepcopy(profile)
    p["tracks"]["flooring"]["no_set_aside"] = True
    s = score_notice(notice(title="Replace Carpet in Building 5", naics="238330", pop_state="GA",
                            set_aside_code=None), p, NOW)
    assert s["rejected_by"] is None and "NO_SET_ASIDE" in s["flags"], s["reasons"]


def test_no_set_aside_bonus_comes_from_yaml(profile):
    p = copy.deepcopy(profile)
    p["set_asides"]["NONE"] = 4
    kw = dict(title="AWS Cloud Migration Support", naics="541512", psc="DA01", set_aside_code=None,
              description="Remote work.")
    assert score_notice(notice(**kw), p, NOW)["score"] == score_notice(notice(**kw), profile, NOW)["score"] + 4


def test_profile_without_intake_scores_as_before(profile):
    """No intake block + no NONE set-aside = the old rules (no lanes, set-aside required)."""
    p = copy.deepcopy(profile)
    p.pop("intake")
    p["set_asides"].pop("NONE")
    s = score_notice(notice(title="Replace Carpet", naics="238330", pop_state="GA", set_aside_code=None), p, NOW)
    assert s["rejected_by"] == "set_aside" and "set-aside none not targeted" in s["reasons"][-1]
    s = score_notice(notice(title="Replace Flooring in Building 10", naics="238330", pop_state="GA"), p, NOW)
    assert s["bucket"] == "interested" and s["lane"] is None


def test_lane_for_uses_naics_plan_then_track_family(profile):
    it = notice(naics="541512")
    assert lane_for(it, "cloud_it", profile) == "B"
    assert lane_for(it, "flooring", profile) == "A"           # plan names another family
    assert lane_for(notice(naics="236220"), "flooring", profile) == "A*"
    assert lane_for(notice(naics="237310", psc="Z2AA"), "flooring", profile) == "A+"
    assert lane_for(notice(naics="238210"), "flooring", profile) == "A+"   # excluded from the plan
    assert lane_for(notice(naics="423430"), "resell_supply", profile) == "C"
    assert lane_for(notice(naics=None), "drone", profile) == "D"


def test_flooring_dominant_rule(profile):
    rule = profile["intake"]["flooring_rule"]
    assert flooring_dominant("replace carpet tile", "", rule)[0]
    assert flooring_dominant("renovate flooring in bldg 2", "", rule)[0]       # title match wins
    body = "new carpet. carpet tile. lvt flooring."
    assert flooring_dominant("building 12 interior", body, rule)[0]
    assert not flooring_dominant("building 12 renovation", body, rule)[0]     # excluded title
    assert not flooring_dominant("building 12 interior", "carpet only", rule)[0]
    assert flooring_dominant("building 12 interior", "", rule, docs=body)[0]  # attachments count too


def test_jev_low_fit_never_drops_it_lane(profile):
    p = copy.deepcopy(profile)
    it = notice(title="AWS Cloud Migration Support", naics="541512", psc="DA01", description="Remote work.")
    s = score_notice(it, p, NOW, jev={"fit": 10})
    assert s["rejected_by"] is None and s["bucket"] == "maybe" and "JEV_LOW_FIT" in s["flags"], s["reasons"]
    fl = notice(title="Replace Flooring in Building 10", naics="238330", pop_state="GA", set_aside_code="SBA")
    assert score_notice(fl, p, NOW, jev={"fit": 10})["rejected_by"] == "jev"


def test_lane_min_bucket_keeps_low_scores_as_maybe(profile):
    p = copy.deepcopy(profile)
    it = notice(title="Database Support", naics="541512", set_aside_code=None, office_state="CA")
    assert score_notice(it, p, NOW)["bucket"] == "not_useful"
    p["intake"]["lanes"]["B"]["min_bucket"] = "maybe"
    s = score_notice(it, p, NOW)
    assert s["bucket"] == "maybe" and any("never auto-no-bid" in r for r in s["reasons"])


def test_remote_it_pass_still_rescues_on_site_it(profile):
    it = notice(title="On-site Help Desk Services", naics="541513", psc="DA01", pop_state="KS",
                description="Help desk staff at the Topeka office.")
    assert score_notice(it, profile, NOW)["rejected_by"] == "geography"
    s = score_notice(it, profile, NOW, jev={"it_remote": 0.9})
    assert s["rejected_by"] is None and any("remote-capable IT (90%)" in r for r in s["reasons"])


# ------------------------------------------------------ geography ---

@pytest.mark.parametrize("zip_code,state", [
    ("30303", "GA"), ("39901", "GA"), ("29201", "SC"), ("32801", "FL"), ("37203", "TN"), ("35203", "AL"),
    ("90210", None), ("", None), ("3", None),
])
def test_state_for_zip(zip_code, state):
    assert geo.state_for_zip(zip_code) == state


@pytest.mark.parametrize("country,overseas", [
    (None, False), ("", False), ("USA", False), ("us", False), ("JPN", True), ("DEU", True),
])
def test_is_overseas(country, overseas):
    assert geo.is_overseas({"pop_country": country}) is overseas


def test_resolve_order_and_confidence():
    t = {"GA"}
    assert geo.resolve({"pop_state": "GA", "pop_zip": "29201"}, t)["basis"] == "pop"
    assert geo.resolve({"pop_zip": "29201", "description": "Atlanta"}, t)["state"] == "SC"
    r = geo.resolve({"description": "Atlanta, GA. Zip code 29201"}, t)
    assert (r["state"], r["basis"], r["confidence"]) == ("GA", "text", "MEDIUM")
    r = geo.resolve({"office_state": "TX"}, t)
    assert (r["basis"], r["confidence"], r["note"]) == ("office", "LOW", "contracting office, verify")
    assert geo.resolve({}, t)["confidence"] is None
    # profile override of the ZIP3 table
    assert geo.resolve({"pop_zip": "75001"}, t, {"TX": [[750, 799]]})["state"] == "TX"


# ------------------------------------------------------ check-profile ---

@pytest.fixture
def raw_profile():
    return yaml.safe_load((Path(load_profiles()["pardo-digital"]["_path"])).read_text(encoding="utf-8"))


@pytest.mark.parametrize("mutate, expected", [
    (lambda p: p["intake"].update(lane={}), "unknown key intake.lane"),
    (lambda p: p["intake"]["lanes"]["B"].update(track="it"), "intake.lanes.B.track must name one of the tracks"),
    (lambda p: p["intake"]["lanes"]["B"].update(geography="remote_ok"), "intake.lanes.B.geography must be one of"),
    (lambda p: p["intake"]["lanes"]["B"].update(remote_regex="(unclosed"), "remote_regex is not a valid regular"),
    (lambda p: p["intake"]["lanes"]["D"].update(states="east"), "intake.lanes.D.states must be a list"),
    (lambda p: p["intake"]["lanes"]["B"].update(never_no_bid="yes"), "never_no_bid must be true or false"),
    (lambda p: p["intake"]["lanes"]["B"].update(min_bucket="interested"), "min_bucket can only be 'maybe'"),
    (lambda p: p["intake"]["lanes"]["B"].update(colour="red"), "unknown key intake.lanes.B.colour"),
    (lambda p: p["intake"]["naics_lanes"].update({"541512": "Z"}), "lane 'Z' is not defined"),
    (lambda p: p["intake"]["naics_lanes"].update({"5415": "B"}), "is not a 6-digit NAICS code"),
    (lambda p: p["intake"]["excluded_naics"].append("541512"), "541512 is also in intake.naics_lanes"),
    (lambda p: p["intake"].update(capture_types=["Sources Sought", "RFI"]), "'RFI' is not in notice_types"),
    (lambda p: p["intake"]["uncertified_set_asides"].append("SBA"), "SBA is also in set_asides"),
    (lambda p: p["intake"]["flooring_rule"].update(title_regex="[floor"), "title_regex is not a valid regular"),
    (lambda p: p["intake"]["flooring_rule"].update(min_description_matches=0), "min_description_matches must be"),
    (lambda p: p["intake"]["review_flags"].update(big_one="idiq"), "must be UPPER_SNAKE_CASE"),
    (lambda p: p["intake"]["out_of_capability"].update(hvac="(hvac"), "out_of_capability.hvac is not a valid"),
    (lambda p: p["tracks"]["flooring"].update(no_set_aside="no"), "tracks.flooring.no_set_aside must be true or false"),
    (lambda p: p["geography"]["zip3"].update(GA=[[319, 300]]), "geography.zip3.GA must be a list"),
    (lambda p: p["geography"]["zip3"].update(Georgia=[[300, 319]]), "'Georgia' is not a 2-letter"),
    (lambda p: p.update(intake=["lanes"]), "'intake' must be a mapping"),
])
def test_check_profile_catches_intake_mistakes(raw_profile, mutate, expected):
    p = copy.deepcopy(raw_profile)
    mutate(p)
    errors = check(p)[0]
    assert any(expected in e for e in errors), errors


def test_check_profile_intake_warnings(raw_profile):
    p = copy.deepcopy(raw_profile)
    for t in p["tracks"].values():
        t["no_set_aside"] = False
    p["intake"]["naics_lanes"]["541990"] = "B"     # cloud_it gives it no points
    p["tracks"]["extra"] = {"label": "Extra", "keywords": {"widget": 10}}
    errors, warnings = check(p)
    assert errors == []
    assert any("NONE but no track has no_set_aside" in w for w in warnings), warnings
    assert any("naics_lanes.541990 is lane B but tracks.cloud_it.naics gives it no points" in w for w in warnings)
    assert any("tracks.extra has no lane" in w for w in warnings)


# ------------------------------------------------------ ingest & API ---

@pytest.fixture
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    api_mod.limiter.reset("testclient")
    yield


def row(nid, **kw):
    base = {
        "notice_id": nid, "solicitation_number": f"SOL-{nid}", "title": "AWS Cloud Migration Support",
        "department": "DEPT OF X", "subtier": None, "office": "Office", "posted_at": NOW - timedelta(days=1),
        "type": "Solicitation", "base_type": "Solicitation", "set_aside_code": None, "set_aside": None,
        "response_deadline": DEADLINE, "naics": "541512", "psc": "DA01",
        "pop_city": None, "pop_state": None, "pop_zip": None, "pop_country": None, "office_state": "VA",
        "active": "Yes", "contact_name": None, "contact_email": None, "contact_phone": None,
        "link": f"https://sam.gov/opp/{nid}/view", "description": "Remote work.", "source": "bulk_csv",
    }
    base.update(kw)
    return base


def stored_ids():
    with engine.connect() as conn:
        return {r.notice_id: r for r in conn.execute(select(opportunities))}


def test_ingest_keeps_targeted_types_at_any_set_aside(fresh_db):
    profiles = load_profiles()
    allowed, types = ingest_set_asides(profiles), ingest_notice_types(profiles)
    assert "Sources Sought" in types and "Award Notice" not in types
    stats = ingest.upsert([
        row("none-sol"),
        row("8a-ss", set_aside_code="8A", type="Sources Sought", base_type="Sources Sought"),
        row("none-award", type="Award Notice", base_type="Award Notice"),
        row("none-amend", type="Modification/Amendment/Cancel", base_type="Solicitation"),
    ], allowed, types)
    assert set(stored_ids()) == {"none-sol", "8a-ss", "none-amend"}
    assert stats["kept"] == 3
    # without the widened types, only targeted set-asides are kept (old behaviour)
    metadata.drop_all(engine); metadata.create_all(engine)
    ingest.upsert([row("none-sol"), row("sdv", set_aside_code="SDVOSBC")], allowed)
    assert set(stored_ids()) == {"sdv"}


def test_award_for_a_stored_notice_still_updates_it(fresh_db):
    profiles = load_profiles()
    allowed, types = ingest_set_asides(profiles), ingest_notice_types(profiles)
    ingest.upsert([row("n1")], allowed, types)
    ingest.upsert([row("n1", type="Award Notice", award_amount="12345.00")], allowed, types)
    assert stored_ids()["n1"].type == "Award Notice"


def test_csv_row_normalizes_set_aside_and_country():
    r = ingest.normalize_csv_row({"NoticeId": "a", "SetASideCode": '["SBA"]', "PopCountry": "JPN"})
    assert r["set_aside_code"] == "SBA" and r["pop_country"] == "JPN"
    assert ingest.normalize_csv_row({"NoticeId": "b", "SetASideCode": "NONE"})["set_aside_code"] is None
    api = ingest.normalize_api_row({"noticeId": "c", "placeOfPerformance": {"country": {"code": "DEU"}}})
    assert api["pop_country"] == "DEU"


def test_pop_country_backfilled_without_new_version(fresh_db):
    profiles = load_profiles()
    allowed, types = ingest_set_asides(profiles), ingest_notice_types(profiles)
    ingest.upsert([row("n1")], allowed, types)
    ingest.upsert([row("n1", pop_country="USA")], allowed, types)
    r = stored_ids()["n1"]
    assert r.pop_country == "USA" and r.version == 1


def test_scores_store_lane_pursuit_flags_and_api_filters(fresh_db, monkeypatch):
    profiles = load_profiles()
    allowed, types = ingest_set_asides(profiles), ingest_notice_types(profiles)
    ingest.upsert([
        row("it-bid"),
        row("it-cap", title="Cloud Hosting Services IDIQ", type="Sources Sought", base_type="Sources Sought"),
        row("floor", title="Replace Carpet Tile, Building 10", naics="238330", psc="Z2AA",
            set_aside_code="SDVOSBC", pop_state="GA", description="Remove carpet."),
    ], allowed, types)
    scoring.score_all(profiles)
    with engine.connect() as conn:
        got = {r.notice_id: r for r in conn.execute(select(scores))}
    assert (got["it-bid"].lane, got["it-bid"].pursuit) == ("B", "bid")
    assert "NO_SET_ASIDE" in got["it-bid"].flags
    assert got["it-cap"].pursuit == "capture" and {"LARGE_VEHICLE", "SIZE"} <= set(got["it-cap"].flags)
    assert got["floor"].lane == "A" and got["floor"].location_confidence == "HIGH"

    with TestClient(api_mod.app, base_url="https://testserver") as c:
        h = {"Authorization": f"Bearer {BOT_TOKEN}"}
        items = c.get("/opportunities", params={"pursuit": "capture"}, headers=h).json()["items"]
        assert [i["notice_id"] for i in items] == ["it-cap"]
        assert items[0]["flags"] and items[0]["lane"] == "B"
        items = c.get("/opportunities", params={"lane": ["A", "C"]}, headers=h).json()["items"]
        assert [i["notice_id"] for i in items] == ["floor"]
        st = c.get("/stats", headers=h).json()
        assert st["by_pursuit"].get("capture") == 1 and st["by_lane"].get("B") == 2

    with engine.connect() as conn:
        pending = notify._pending(conn, "pardo-digital", "webhook", ("interested", "maybe"))
    body = notify.payload(next(r for r in pending if r["notice_id"] == "it-cap"), "pardo-digital")
    assert body["pursuit"] == "capture" and body["lane"] == "B" and "SIZE" in body["flags"]
    assert body["notice_id"] == "it-cap"
    assert notify._line(next(r for r in pending if r["notice_id"] == "it-cap")).startswith("[")
    assert "[capture lead]" in notify._line(next(r for r in pending if r["notice_id"] == "it-cap"))


def test_unrestricted_rejects_are_not_sent_for_documents_or_jev(fresh_db):
    """Tens of thousands of unrestricted notices: only kept ones get attachments read."""
    from scanner import documents
    profiles = load_profiles()
    allowed, types = ingest_set_asides(profiles), ingest_notice_types(profiles)
    ingest.upsert([
        row("none-geo", title="On-site Help Desk", naics="541513", pop_state="KS", description="At the office."),
        row("sdv-geo", title="On-site Help Desk", naics="541513", pop_state="KS", description="At the office.",
            set_aside_code="SDVOSBC"),
    ], allowed, types)
    scoring.score_all(profiles)
    picked = {nid for nid, *_ in documents.eligible(profiles)}
    assert picked == {"sdv-geo"}


def test_schema_upgrade_adds_intake_columns(fresh_db):
    from sqlalchemy import inspect, text
    from scanner.db import ensure_schema
    new_score_cols = ("lane", "pursuit", "flags", "location_confidence", "location_note")
    with engine.begin() as conn:
        for c in ("lane", "pursuit"):
            conn.execute(text(f"DROP INDEX IF EXISTS ix_scores_{c}"))
        for c in new_score_cols:
            conn.execute(text(f"ALTER TABLE scores DROP COLUMN {c}"))
        conn.execute(text("ALTER TABLE opportunities DROP COLUMN pop_country"))
    ensure_schema()
    ensure_schema()   # safe to run on every start
    with engine.connect() as conn:
        insp = inspect(conn)
        assert set(new_score_cols) <= {c["name"] for c in insp.get_columns("scores")}
        assert "pop_country" in {c["name"] for c in insp.get_columns("opportunities")}
    scoring.score_all(load_profiles())   # the upgraded table takes the new fields


# ---- overseas inferred from the description when SAM leaves POP blank ----

MEXICO_DESC = (
    "The U.S. Department of State requires an IT solution including workstations, monitors, and "
    "geospatial analysis software licenses, along with installation services for the Government "
    "of Mexico's Secretariat of the Navy, Naval Intelligence Unit (MARINA-UIN). (iv) Delivery and "
    "Acceptance: F.O.B. Destination at MARINA-UIN, Coyoacán, Mexico City. Quotations are due "
    "no later than 5:00 p.m. CST (Mexico City) on December 11, 2026.")


@pytest.mark.parametrize("text,place", [
    (MEXICO_DESC, "Mexico"),
    ("Delivery to U.S. Embassy Tokyo, Japan within 30 days.", "Japan"),
    ("Place of performance: Camp Lemonnier, Djibouti.", "Djibouti"),
    ("Ship to: USAG Ansbach, Germany", "Germany"),
    ("Work will be performed at Kadena Air Base, Okinawa.", "Okinawa"),
])
def test_overseas_from_text_finds_foreign_site(text, place):
    hit = geo.overseas_from_text(text)
    assert hit and hit["place"] == place


@pytest.mark.parametrize("text", [
    "Delivery to Kirtland AFB, Albuquerque, New Mexico 87117.",
    "F.O.B. Destination: Naval Support Activity Panama City, FL 32407.",
    "Deliver to VA Medical Center, Lebanon, PA 17042.",
    "Place of performance: Grissom ARB, Peru, Indiana.",
    "Quotes due 5:00 PM (Mexico City time) by email.",          # a time zone, not a site
    "Delivery to Fort Moore, Georgia 31905.",
    "Vendor must be registered; equipment made in China is prohibited under Section 889.",
])
def test_overseas_from_text_ignores_us_sites_and_mentions(text):
    assert geo.overseas_from_text(text) is None


def test_blank_pop_with_mexico_delivery_is_rejected_overseas(profile):
    s = score_notice(notice(title="IT Solution for UIN", naics="334111", psc="7E20",
                            set_aside_code="SBA", office_state="DC",
                            type="Combined Synopsis/Solicitation",
                            base_type="Combined Synopsis/Solicitation",
                            description=MEXICO_DESC), profile, NOW)
    assert s["rejected_by"] == "overseas", s["reasons"]
    assert "Mexico" in s["reasons"][-1] and "inferred from description" in s["reasons"][-1]


def test_stated_us_pop_wins_over_foreign_text(profile):
    loc = geo.resolve({"pop_state": "GA", "description": MEXICO_DESC}, {"GA"})
    assert loc["overseas"] is False


# ------------------------------------------------- your labels beat the filters ---

FLOOR = dict(title="Replace Flooring in Building 10", naics="238330", pop_state="GA")


@pytest.mark.parametrize("label", ["bid", "interested"])
@pytest.mark.parametrize("kw,jev,rule", [
    (dict(FLOOR, deadline_days=2.7), None, "deadline_too_close"),          # NOAA 1305M327Q0043
    (dict(title="Grounds Maintenance", pop_state="GA"), None, "not_relevant"),
    (dict(FLOOR, pop_state="KS"), None, "geography"),
    (dict(FLOOR, set_aside_code="SBA"), {"fit": 10}, "jev"),
])
def test_label_keeps_what_the_filters_would_drop(profile, label, kw, jev, rule):
    assert score_notice(notice(**kw), profile, NOW, jev=jev)["rejected_by"] == rule
    assert score_notice(notice(**kw), profile, NOW, jev=jev, label="no_bid")["rejected_by"] == rule
    s = score_notice(notice(**kw), profile, NOW, jev=jev, label=label)
    assert s["rejected_by"] is None and s["bucket"] in ("maybe", "interested"), s["reasons"]
    assert any(f"labelled it {label}" in r for r in s["reasons"])


@pytest.mark.parametrize("kw,rule", [
    (dict(FLOOR, deadline_days=-1), "deadline_passed"), (dict(FLOOR, active="No"), "inactive"),
    (dict(FLOOR, award_date="2026-12-01"), "awarded"), (dict(FLOOR, set_aside_code="8A"), "set_aside"),
])
def test_label_does_not_beat_facts(profile, kw, rule):
    assert score_notice(notice(**kw), profile, NOW, label="bid")["rejected_by"] == rule


@pytest.mark.parametrize("code", ["SDVOSBC", "SDVOSBS"])
def test_jev_never_drops_sdvosb(profile, code):
    s = score_notice(notice(**FLOOR, set_aside_code=code), profile, NOW, jev={"fit": 10})
    assert s["rejected_by"] is None and s["bucket"] == "maybe" and "JEV_LOW_FIT" in s["flags"], s["reasons"]
