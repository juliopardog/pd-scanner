"""March 2026 line-card tiers, the SBA NMR sweet spot, and auto-trap badges.

Clock-safe: pre-bid dates are passed in, or built from utcnow() plus an offset.
Leads are never deleted or rewritten.
"""
from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select, update
from sqlalchemy.dialects import postgresql, sqlite

from scanner import linecard, nmr, traps
from scanner.api import app
from scanner.db import engine, init_db, metadata, notice_documents, notice_linecard_tags, opportunities, scores, utcnow, value_estimates
from tests.conftest import BOT_TOKEN

HDR = {"Authorization": f"Bearer {BOT_TOKEN}"}


@pytest.fixture
def fresh_db():
    metadata.drop_all(engine)
    init_db()
    yield


def _when(days: int) -> str:
    d = (utcnow() + timedelta(days=days)).date()
    return f"{d.strftime('%B')} {d.day}, {d.year}"


def _seed(notice_id, title, description="", *, set_aside="SDVOSBC", naics="541519",
          award_amount=None, est_low=None, est_high=None, est_rung="stated",
          doc_name=None, doc_text=None, score=80):
    now = utcnow()
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(
            notice_id=notice_id, title=title, description=description,
            solicitation_number=f"SOL-{notice_id}", type="Solicitation", base_type="Solicitation",
            naics=naics, set_aside_code=set_aside, set_aside=set_aside,
            response_deadline=now + timedelta(days=21), posted_at=now - timedelta(days=2),
            updated_at=now, award_amount=award_amount, content_hash=f"hash-{notice_id}", version=1,
        ))
        conn.execute(insert(scores).values(
            notice_id=notice_id, profile_id="pardo-digital", score=score, bucket="interested",
            track="cloud_it", lane="B", pursuit="bid", reasons=["+30 IT"], flags=[], scored_at=now,
        ))
        if est_low is not None or est_rung == "unknown":
            conn.execute(insert(value_estimates).values(
                notice_id=notice_id, est_value_low=est_low,
                est_value_high=est_high if est_high is not None else est_low,
                est_value_basis="stated in solicitation", est_value_confidence="HIGH",
                rung=est_rung, input_hash=f"v-{notice_id}",
            ))
        if doc_name or doc_text:
            conn.execute(insert(notice_documents).values(
                notice_id=notice_id, name=doc_name or "attachment.txt", status="ok",
                text=doc_text or "", resource_id=f"res-{notice_id}",
            ))


def _names(res):
    return {v["name"] for v in res["vendors"]}


def _gap_keys(res):
    return {g["key"] for g in res["gaps"]}


# ---------------------------------------------------------------- line card ---

def test_direct_shared_and_none_tiers_follow_the_march_2026_card():
    m = linecard.matcher()
    dell = linecard.tag_text({"title": "Dell PowerEdge R760 servers"}, m)
    assert _names(dell) == {"DELL"}
    assert dell["line_card_tier"] == "direct"
    assert [v["name"] for v in dell["matched_direct"]] == ["DELL"]
    assert dell["matched_shared"] == []
    assert dell["vendors"][0]["channel"] == "td_synnex"
    assert dell["vendors"][0]["channel_label"] == "TD SYNNEX"

    cisco = linecard.tag_text({"title": "Cisco Catalyst 9300 switches"}, m)
    assert cisco["line_card_tier"] == "shared"
    assert [v["name"] for v in cisco["matched_shared"]] == ["CISCO"]
    assert cisco["matched_direct"] == []

    # PDF colour, not the illustrative "direct" examples: these three are shared.
    for title, name in (
        ("CrowdStrike Falcon licenses", "CROWDSTRIKE"),
        ("Splunk Enterprise SIEM", "SPLUNK"),
        ("Red Hat Enterprise Linux subscriptions", "RED HAT"),
    ):
        got = linecard.tag_text({"title": title}, m)
        assert name in _names(got), title
        assert got["line_card_tier"] == "shared", title

    both = linecard.tag_text({"title": "Dell laptops and Cisco Catalyst switches"}, m)
    assert _names(both) == {"DELL", "CISCO"}
    assert both["line_card_tier"] == "direct"
    assert {v["name"] for v in both["matched_direct"]} == {"DELL"}
    assert {v["name"] for v in both["matched_shared"]} == {"CISCO"}

    blank = linecard.tag_text({"title": "Commercial carpet tile replacement"}, m)
    assert blank["vendors"] == [] and blank["line_card_tier"] == "none"


def test_hp_inc_is_direct_and_hpe_is_shared():
    m = linecard.matcher()
    hp = linecard.tag_text({"title": "HP EliteBook 840 Laptops"}, m)
    assert _names(hp) == {"HP INC"}
    assert hp["line_card_tier"] == "direct"

    laser = linecard.tag_text({"title": "Hewlett-Packard LaserJet printers"}, m)
    assert _names(laser) == {"HP INC"}

    hpe = linecard.tag_text({"title": "HP Enterprise ProLiant DL380 servers"}, m)
    assert _names(hpe) == {"HP ENTERPRISE"}
    assert hpe["line_card_tier"] == "shared"
    assert "HP INC" not in _names(hpe)

    acronym = linecard.tag_text({"title": "HPE ProLiant DL380 servers"}, m)
    assert _names(acronym) == {"HP ENTERPRISE"}
    assert acronym["line_card_tier"] == "shared"

    spelled = linecard.tag_text({"title": "Hewlett Packard Enterprise servers and support"}, m)
    assert "HP ENTERPRISE" in _names(spelled)
    assert "HP INC" not in _names(spelled)


def test_off_card_brands_are_gaps_not_vendors():
    m = linecard.matcher()
    cases = {
        "APC Smart-UPS 1500 rack mount": "apc",
        "Zebra ZT411 thermal label printers": "zebra",
        "Polycom headsets for the conference room": "poly",
        "Bogen Communications paging amplifier": "bogen",
        "Aruba wireless access points": "aruba",
        "Ubiquiti UniFi access points": "ubiquiti",
        "Verkada security cameras": "verkada",
        "Jabra Evolve headsets": "jabra",
    }
    for title, key in cases.items():
        got = linecard.tag_text({"title": title}, m)
        assert got["vendors"] == [], title
        assert key in _gap_keys(got), title
        assert got["line_card_tier"] == "none"

    schneider = linecard.tag_text({"title": "Schneider Electric Galaxy UPS"}, m)
    assert "SCHNEIDER" in _names(schneider)
    assert schneider["line_card_tier"] == "direct"
    assert "apc" not in _gap_keys(schneider)

    # Aruba next to HPE is still a gap, and the tier follows HPE (shared), not HP.
    mixed = linecard.tag_text({"title": "HPE Aruba wireless access points"}, m)
    assert "HP ENTERPRISE" in _names(mixed)
    assert "HP INC" not in _names(mixed)
    assert "aruba" in _gap_keys(mixed)
    assert mixed["line_card_tier"] == "shared"


def test_ringcentral_and_peerless_aliases_stay_direct():
    m = linecard.matcher()
    ring = linecard.tag_text({"title": "RingCentral phone licenses"}, m)
    assert "RING CENTRAL" in _names(ring) and ring["line_card_tier"] == "direct"
    peerless = linecard.tag_text({"title": "Peerless-AV ceiling mounts"}, m)
    assert "PEERLESS INDUSTRIES" in _names(peerless) and peerless["line_card_tier"] == "direct"


def test_tier_filter_sql_compiles_for_sqlite_and_postgres():
    stmt = select(notice_linecard_tags.c.notice_id).where(
        notice_linecard_tags.c.line_card_tier == "direct")
    for dialect in (sqlite.dialect(), postgresql.dialect()):
        sql = str(stmt.compile(dialect=dialect, compile_kwargs={"literal_binds": True}))
        assert "line_card_tier" in sql
        assert "direct" in sql
        assert "JSONB" not in sql


# ---------------------------------------------------------------- NMR ---

def test_nmr_sweet_spot_rules():
    yes = nmr.assess("SBA", "334111", title="Laptops")
    assert yes["nmr_exempt_sweet_spot"] is True
    assert "13 CFR 121.406(d)" in yes["nmr_exempt_reason"]
    assert "$350,000" in yes["nmr_exempt_reason"]

    unknown = nmr.assess("SBA", "541519", title="Laptop delivery", award_amount=None,
                         est={"rung": "unknown", "est_value_low": None, "est_value_high": None})
    assert unknown["nmr_exempt_sweet_spot"] is True

    under = nmr.assess("SBA", "423430", title="Computer equipment", award_amount="$120,000")
    assert under["nmr_exempt_sweet_spot"] is True
    # Dec 22: an IT NAICS alone, or an IT word without an IT PSC/NAICS, is not enough.
    assert nmr.assess("SBA", "423430", award_amount="$120,000")["nmr_exempt_sweet_spot"] is False

    keyword = nmr.assess("sba", "999999", title="Laptop computers for the clinic")
    assert keyword["nmr_exempt_sweet_spot"] is False
    coded = nmr.assess("sba", "999999", title="Laptop computers for the clinic", psc="7021")
    assert coded["nmr_exempt_sweet_spot"] is True

    written = nmr.assess(None, "334118", set_aside="Total Small Business Set-Aside", title="Monitors")
    assert written["nmr_exempt_sweet_spot"] is True

    assert nmr.assess("SDVOSBC", "334111", award_amount="$10,000")["nmr_exempt_sweet_spot"] is False
    assert nmr.assess("SDVOSBS", "334111")["nmr_exempt_sweet_spot"] is False
    assert nmr.assess("VOSBC", "334111", award_amount="$50,000")["nmr_exempt_sweet_spot"] is False
    assert nmr.assess("VSA", "541519")["nmr_exempt_sweet_spot"] is False
    assert nmr.assess(None, "334111", title="Dell laptops")["nmr_exempt_sweet_spot"] is False
    assert nmr.assess("SBP", "334111")["nmr_exempt_sweet_spot"] is False
    assert nmr.assess("SBA", "238330", title="Commercial carpet tile")["nmr_exempt_sweet_spot"] is False
    assert nmr.assess("SBA", "334111", award_amount="$350,000")["nmr_exempt_sweet_spot"] is False
    assert nmr.assess("SBA", "334111", award_amount="$400,000")["nmr_exempt_sweet_spot"] is False
    over_range = nmr.assess("SBA", "334111", est={
        "rung": "stated", "est_value_low": 100000, "est_value_high": 400000})
    assert over_range["nmr_exempt_sweet_spot"] is False
    assert nmr.assess("SBA", "334111", award_amount="$400,000")["nmr_exempt_reason"] is None


# ---------------------------------------------------------------- traps ---

def test_trap_detector_is_conservative_about_future_prebids():
    today = (utcnow() + timedelta(days=0)).date()
    past = _when(-40)
    future = _when(40)

    erate = traps.detect("Offerors must have a valid E-Rate SPIN and a Form 470.")
    assert [t["code"] for t in erate] == ["erate_spin"]
    assert erate[0]["label"] == "E-Rate SPIN Required"
    assert "SPIN" in erate[0]["evidence"] or "E-Rate" in erate[0]["evidence"]

    assert traps.detect("Please spin up a server for the demo.") == []
    assert traps.detect("Schools and Libraries E-Rate filing")[0]["code"] == "erate_spin"

    missed = traps.detect(f"Attendance at the mandatory pre-bid conference on {past} is required.")
    assert [t["code"] for t in missed] == ["prebid_passed"]
    assert missed[0]["label"] == "Mandatory Pre-Bid Passed"

    upcoming = traps.detect(f"A mandatory site visit is scheduled for {future}.")
    assert upcoming == []
    assert traps.detect("A mandatory pre-bid conference will be held. Date to follow.") == []

    said = traps.detect("The mandatory walk-through was held last month.")
    assert [t["code"] for t in said] == ["prebid_passed"]

    # A future date on the same mention beats past-tense wording.
    mixed = traps.detect(f"The mandatory pre-bid was held on {future}.")
    assert mixed == []

    bond = traps.detect("A bid bond and a performance bond are required under the Miller Act.")
    assert [t["code"] for t in bond] == ["performance_bond"]
    assert bond[0]["label"] == "Performance Bond Required"

    optional = traps.detect(f"Optional site visit on {past}.")
    assert optional == []

    # today itself is not "passed"
    assert traps.detect(f"Mandatory site visit on {today.strftime('%B')} {today.day}, {today.year}.") == []


def test_prebid_date_stays_with_the_visit_not_an_earlier_issue_date():
    issued = _when(-40)
    future = _when(30)
    past_visit = _when(-12)
    # The issue date is in the past. The visit itself is still ahead.
    ahead = traps.detect(f"Issued {issued}. Mandatory site visit on {future}.")
    assert ahead == [], ahead
    missed = traps.detect(f"Issued {issued}. Mandatory site visit on {past_visit}.")
    assert [t["code"] for t in missed] == ["prebid_passed"]
    # Same clause, comma only: the date after the visit phrase is the one that counts.
    same = traps.detect(f"Issued {issued}, mandatory site visit on {future}.")
    assert same == []


def test_optional_and_negated_visits_are_not_mandatory_passed():
    past = _when(-20)
    for text in (
        f"A non-mandatory site visit was held on {past}.",
        f"A site visit is not mandatory and was held on {past}.",
        f"Optional pre-bid conference on {past}.",
        f"The pre-bid is not required. It was held on {past}.",
        f"Site visit is not mandatory.",
    ):
        assert traps.detect(text) == [], text
    still = traps.detect(f"Attendance at the mandatory pre-bid conference on {past} is required.")
    assert [t["code"] for t in still] == ["prebid_passed"]


def test_explicit_bond_waivers_are_not_a_required_bond():
    for text in (
        "No performance bond is required.",
        "Performance bond is not required.",
        "The performance bond is waived.",
        "Performance bond: N/A.",
        "Bonding requirement waived.",
        "Miller Act: N/A.",
    ):
        assert traps.detect(text) == [], text
    required = traps.detect("No performance bond is required. A bid bond is required.")
    assert [t["code"] for t in required] == ["performance_bond"]
    both = traps.detect("A bid bond and a performance bond are required under the Miller Act.")
    assert [t["code"] for t in both] == ["performance_bond"]


def test_traps_read_attachment_names_and_text_without_changing_the_lead(fresh_db):
    _seed("T-FILE", "Network switches", doc_name="Miller_Act_Bond.pdf", doc_text="")
    _seed("T-TEXT", "Office supplies", doc_name="specs.pdf", doc_text="See Form 470 for the E-Rate SPIN.")
    _seed("T-CLEAN", "Carpet tile")
    got = traps.for_ids(["T-FILE", "T-TEXT", "T-CLEAN"])
    assert [t["code"] for t in got["T-FILE"]] == ["performance_bond"]
    assert [t["code"] for t in got["T-TEXT"]] == ["erate_spin"]
    assert got["T-CLEAN"] == []
    with engine.connect() as conn:
        row = conn.execute(select(opportunities).where(opportunities.c.notice_id == "T-FILE")).one()
        assert row.title == "Network switches" and row.content_hash == "hash-T-FILE"


# ---------------------------------------------------------------- API ---

def test_api_filters_badges_and_untrusted_evidence(fresh_db):
    past = _when(-30)
    future = _when(45)
    _seed("D-BOTH", "Dell laptops and Cisco Catalyst switches", set_aside="SBA", naics="334111",
          est_low=80000, est_high=120000)
    _seed("D-HPE", "HP Enterprise ProLiant servers", set_aside="SDVOSBC", naics="334111")
    _seed("D-APC", "APC Smart-UPS 1500", set_aside="SBA", naics="334111", award_amount="$20,000")
    _seed("D-SWEET", "Computer monitors", set_aside="SBA", naics="541519")
    _seed("D-BIG", "Server hardware", set_aside="SBA", naics="334111", award_amount="$500,000")
    _seed("D-VET", "Laptop refresh", set_aside="VOSBC", naics="334111", award_amount="$40,000")
    _seed("D-ERATE", "Cabling", description=f"Mandatory site visit on {future}. Vendors need an E-Rate SPIN.",
          set_aside="SDVOSBC", naics="238210")
    _seed("D-PASSED", "Install", description=f"Mandatory pre-bid conference on {past} is required.",
          set_aside="SDVOSBC", naics="238210")
    _seed("D-BOND", "Build", doc_name="bond.pdf", doc_text="Payment bond required.",
          set_aside="SDVOSBC", naics="238210")
    _seed("D-OPEN", "Flooring install", set_aside="SDVOSBC", naics="238330")

    before = _snapshot()
    client = TestClient(app)

    listed = client.get("/opportunities", headers=HDR)
    assert listed.status_code == 200
    body = listed.json()
    assert "items[].traps[].evidence" in body["untrusted_fields"]
    ids = {i["notice_id"] for i in body["items"]}
    assert {"D-BOTH", "D-ERATE", "D-OPEN", "D-SWEET"} <= ids  # filters are off; nothing is hidden

    both = next(i for i in body["items"] if i["notice_id"] == "D-BOTH")
    assert both["linecard"]["line_card_tier"] == "direct"
    assert {v["name"] for v in both["linecard"]["matched_direct"]} == {"DELL"}
    assert {v["name"] for v in both["linecard"]["matched_shared"]} == {"CISCO"}
    assert both["nmr_exempt_sweet_spot"] is True
    assert both["traps"] == []

    direct = client.get("/opportunities", headers=HDR, params={"line_card_tier": "direct"})
    assert direct.status_code == 200
    assert "D-BOTH" in {i["notice_id"] for i in direct.json()["items"]}
    assert "D-HPE" not in {i["notice_id"] for i in direct.json()["items"]}

    shared = client.get("/opportunities", headers=HDR, params={"line_card_tier": "shared"})
    shared_ids = {i["notice_id"] for i in shared.json()["items"]}
    assert "D-HPE" in shared_ids
    assert "D-BOTH" not in shared_ids  # direct wins when both tiers match

    none = client.get("/opportunities", headers=HDR, params={"line_card_tier": "none"})
    none_ids = {i["notice_id"] for i in none.json()["items"]}
    assert "D-APC" in none_ids and "D-BOTH" not in none_ids

    sweet = client.get("/opportunities", headers=HDR, params={"nmr_sweet_spot": "1"})
    sweet_ids = {i["notice_id"] for i in sweet.json()["items"]}
    assert sweet_ids == {"D-BOTH", "D-SWEET", "D-APC"}

    has = client.get("/opportunities", headers=HDR, params={"has_traps": "1"})
    has_ids = {i["notice_id"] for i in has.json()["items"]}
    assert has_ids == {"D-ERATE", "D-PASSED", "D-BOND"}
    erate = next(i for i in has.json()["items"] if i["notice_id"] == "D-ERATE")
    assert erate["traps"][0]["code"] == "erate_spin"
    assert "prebid_passed" not in {t["code"] for t in erate["traps"]}  # the visit is in the future
    assert erate["traps"][0]["evidence"]

    hidden = client.get("/opportunities", headers=HDR, params={"exclude_traps": "1"})
    hidden_ids = {i["notice_id"] for i in hidden.json()["items"]}
    assert "D-ERATE" not in hidden_ids and "D-PASSED" not in hidden_ids and "D-BOND" not in hidden_ids
    assert "D-OPEN" in hidden_ids and "D-SWEET" in hidden_ids

    detail = client.get("/opportunities/D-PASSED", headers=HDR)
    assert detail.status_code == 200
    det = detail.json()
    assert "traps[].evidence" in det["untrusted_fields"]
    assert det["traps"][0]["label"] == "Mandatory Pre-Bid Passed"
    assert det["nmr_exempt_sweet_spot"] is False
    assert det["opportunity"]["title"] == "Install"
    assert det["opportunity"]["content_hash"] == "hash-D-PASSED"

    st = client.get("/stats", headers=HDR)
    assert st.status_code == 200
    stats = st.json()
    assert stats["nmr_exempt_sweet_spot"] == 3
    assert stats["linecard"]["by_tier"]["direct"] >= 1
    assert stats["linecard"]["by_tier"]["shared"] >= 1

    bogus = client.get("/opportunities", headers=HDR, params={"line_card_tier": "purple"})
    assert bogus.status_code == 422

    assert _snapshot() == before


def _null_tier(notice_id: str):
    """A tag row from before line_card_tier existed: the column is null."""
    with engine.begin() as conn:
        conn.execute(insert(notice_linecard_tags).values(
            notice_id=notice_id, linecard_match=False, has_gap=False,
            matched_vendors=[], non_linecard_gaps=[], credit_fit_status="unknown",
            credit_fit={}, input_hash="stale-before-tier", computed_at=utcnow(),
            line_card_tier=None,
        ))


def test_tier_filter_backfills_every_null_row_past_one_batch(fresh_db, monkeypatch):
    """A tier filter must classify every candidate, not the first batch only."""
    monkeypatch.setattr(linecard, "TIER_BACKFILL_BATCH", 2)
    for i in range(5):
        _seed(f"N-{i}", "Commercial carpet tile replacement")
        _null_tier(f"N-{i}")
    _seed("N-DELL", "Dell PowerEdge servers")
    _null_tier("N-DELL")

    client = TestClient(app)
    none = client.get("/opportunities", headers=HDR, params={"line_card_tier": "none"})
    direct = client.get("/opportunities", headers=HDR, params={"line_card_tier": "direct"})
    assert none.status_code == 200 and direct.status_code == 200
    assert none.json()["total"] == 5
    assert direct.json()["total"] == 1
    assert {i["notice_id"] for i in none.json()["items"]} == {f"N-{i}" for i in range(5)}
    with engine.connect() as conn:
        left = conn.execute(select(func.count()).select_from(notice_linecard_tags)
                            .where(notice_linecard_tags.c.line_card_tier.is_(None))).scalar()
    assert left == 0


def test_tier_backfill_is_not_capped_at_2000(fresh_db, monkeypatch):
    """More than 2,000 null-tier rows are all refreshed before a tier filter."""
    n = 2001
    now = utcnow()
    opp_rows, score_rows, tag_rows = [], [], []
    for i in range(n):
        nid = f"C-{i:04d}"
        opp_rows.append({
            "notice_id": nid, "title": "Commercial carpet tile", "description": "",
            "solicitation_number": f"SOL-{nid}", "type": "Solicitation", "base_type": "Solicitation",
            "naics": "238330", "set_aside_code": "SDVOSBC", "set_aside": "SDVOSBC",
            "response_deadline": now + timedelta(days=21), "posted_at": now, "updated_at": now,
            "content_hash": f"h-{nid}", "version": 1,
        })
        score_rows.append({
            "notice_id": nid, "profile_id": "pardo-digital", "score": 40, "bucket": "maybe",
            "track": "flooring", "lane": "A", "pursuit": "bid", "reasons": [], "flags": [],
            "scored_at": now,
        })
        tag_rows.append({
            "notice_id": nid, "linecard_match": False, "has_gap": False,
            "matched_vendors": [], "non_linecard_gaps": [], "credit_fit_status": "unknown",
            "credit_fit": {}, "input_hash": "stale", "computed_at": now, "line_card_tier": None,
        })
    with engine.begin() as conn:
        conn.execute(insert(opportunities), opp_rows)
        conn.execute(insert(scores), score_rows)
        conn.execute(insert(notice_linecard_tags), tag_rows)

    refreshed = []
    real_begin = engine.begin

    def mark(notice_id, cfg=None, force=False, vcfg="load"):
        refreshed.append(notice_id)
        with real_begin() as conn:
            conn.execute(update(notice_linecard_tags)
                         .where(notice_linecard_tags.c.notice_id == notice_id)
                         .values(line_card_tier="none"))
        return {"line_card_tier": "none"}

    monkeypatch.setattr(linecard, "refresh", mark)
    assert linecard.ensure_tagged([r["notice_id"] for r in opp_rows]) == n
    assert len(refreshed) == n
    with engine.connect() as conn:
        left = conn.execute(select(func.count()).select_from(notice_linecard_tags)
                            .where(notice_linecard_tags.c.line_card_tier.is_(None))).scalar()
    assert left == 0


def _snapshot():
    with engine.connect() as conn:
        return [(r.notice_id, r.title, r.content_hash, r.set_aside_code, r.naics, r.award_amount)
                for r in conn.execute(select(opportunities).order_by(opportunities.c.notice_id))]
