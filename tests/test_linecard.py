"""Tests for TD SYNNEX March 2026 line-card auto-tagging and $25K Credit Fit."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select

from scanner import bidrecord, linecard, profile_check
from scanner.api import app
from scanner.config import load_profiles
from scanner.db import (
    api_call_counts, award_lookups, engine, feedback, init_db, notice_documents,
    notice_linecard_tags, opportunities, scores, utcnow, value_estimates,
)


@pytest.fixture
def fresh_db():
    from scanner.db import metadata
    metadata.drop_all(engine)
    init_db()
    yield


def _seed_notice(
    notice_id: str,
    title: str,
    description: str = "",
    *,
    award_amount=None,
    score: float = 75.0,
    bucket: str = "interested",
    track: str = "cloud_it",
    lane: str = "B",
    est_low=None,
    est_high=None,
    est_rung: str = "stated",
    est_conf: str = "HIGH",
    est_basis: str = "stated in solicitation",
    doc_names: list[str] | None = None,
    label: str | None = None,
):
    now = utcnow()
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(
            notice_id=notice_id,
            title=title,
            description=description,
            solicitation_number=f"SOL-{notice_id}",
            type="Solicitation",
            base_type="Solicitation",
            naics="541519",
            set_aside_code="SDVOSBC",
            response_deadline=now + timedelta(days=14),
            posted_at=now - timedelta(days=1),
            updated_at=now,
            award_amount=award_amount,
            content_hash=f"hash-{notice_id}",
            version=1,
        ))
        conn.execute(insert(scores).values(
            notice_id=notice_id,
            profile_id="pardo-digital",
            score=score,
            bucket=bucket,
            track=track,
            lane=lane,
            pursuit="bid",
            reasons=["+30 IT"],
            flags=[],
            scored_at=now,
        ))
        if est_low is not None or est_rung == "unknown":
            conn.execute(insert(value_estimates).values(
                notice_id=notice_id,
                est_value_low=est_low,
                est_value_high=est_high if est_high is not None else est_low,
                est_value_basis=est_basis,
                est_value_confidence=est_conf,
                rung=est_rung,
                input_hash=f"vhash-{notice_id}",
            ))
        for dn in (doc_names or []):
            conn.execute(insert(notice_documents).values(
                notice_id=notice_id,
                url=f"https://example.test/{dn}",
                name=dn,
                status="ok",
                text="",
            ))
        if label:
            conn.execute(insert(feedback).values(
                notice_id=notice_id,
                profile_id="pardo-digital",
                label=label,
                author="julio",
                created_at=now,
            ))


# ------------------------------------------------------------------ 1. JSON data quality

def test_linecard_json_clean_and_complete():
    data = linecard.load()
    meta = data["metadata"]
    vendors = data["vendors"]
    gaps = data["non_linecard_gaps"]

    assert meta["effective_date"] == "2026-03"
    assert meta["vendor_count"] == len(vendors) == 1200

    valid_channels = {"td_synnex", "dlt", "shared"}
    names = []
    for v in vendors:
        name = v["name"]
        assert name == name.strip() and "  " not in name, f"dirty whitespace: {name!r}"
        assert v["channel"] in valid_channels
        assert "©" not in name
        assert "Technology Vendor Linecard" not in name
        assert "TD SYNNEX Corporation" not in name
        assert name not in {"INC", "W-9", "GMBH", "CORPORATION", "SOLUTIONS, INC.", "SALES COMPANY)", "07/2025", "03/26"}
        names.append(name)

    # Confirm wrapped multi-line vendors were merged cleanly
    assert "INTELLIGENT COMPUTER SOLUTIONS, INC" in names
    assert "SOFTWARE AG GOVERNMENT SOLUTIONS, INC." in names
    assert "MANHATTAN TELECOMMUNICATION CORPORATION" in names

    # Confirm Zebra and Bogen are NOT on the line card and ARE in non_linecard_gaps
    assert not any("ZEBRA" in n.upper() for n in names)
    assert not any("BOGEN" in n.upper() for n in names)
    gap_keys = {g["key"] for g in gaps}
    assert {"zebra", "bogen"}.issubset(gap_keys)


# ------------------------------------------------------------------ 2. OEM matching & false positives

@pytest.mark.parametrize("text,expected_vendor", [
    ("Brand Name: Cisco Catalyst 9300 Network Switches", "CISCO"),
    ("Dell PowerEdge R760 Servers and Support", "DELL"),
    ("Synology RackStation RS1221+ NAS Storage Units", "SYNOLOGY"),
    ("Honeywell Barcode Scanners and Accessories", "HONEYWELL"),
    ("Valcom IP Paging Speakers and Horns", "VALCOM"),
    ("Fortinet FortiGate 100F Firewall Renewal", "FORTINET"),
    ("Palo Alto Networks PA-440 Next-Gen Firewall", "PALO ALTO"),
    ("Lenovo ThinkPad T14 Gen 5 Laptops", "LENOVO"),
    ("Microsoft 365 G3 GCC High Licenses", "MICROSOFT"),
    ("AWS GovCloud Migration Support Services", "AWS"),
    ("HP Enterprise ProLiant DL380 Gen11", "HP ENTERPRISE"),
    ("Logitech Rally Bar Video Conferencing", "LOGITECH"),
])
def test_positive_oem_matches(text, expected_vendor):
    m = linecard.matcher()
    res = linecard.tag_text({"title": text}, m)
    matched_names = {v["name"] for v in res["vendors"]}
    assert expected_vendor in matched_names, f"Expected {expected_vendor} in {matched_names} for {text!r}"
    assert res["gaps"] == []


@pytest.mark.parametrize("text", [
    "Commercial flooring installation and vinyl plank tile replacement in San Diego, CA 92101",
    "Chief Technology Officer (CTO) advisory support for St. Louis (STL) VA Medical Center",
    "Bridge repair and structural concrete rehabilitation along Highway 12",
    "Absolute compliance with target date, vision care, and key personnel requirements",
    "Crown molding, baseboard trim, and smart building janitorial services",
    "Eagle scout facility maintenance, ginger ale catering, and New Year's Eve security",
    "Zebra mussel abatement and watershed restoration along the river",
    "Deluxe flooring carpet tile and apex concrete grinding with fortified wall panels",
    "Furnish 5 lb adhesive and 12 mg laboratory reagents for routine calibration",
])
def test_false_positive_prevention(text):
    m = linecard.matcher()
    res = linecard.tag_text({"title": text, "description": text}, m)
    assert res["vendors"] == [], f"Unexpected vendor false positive on {text!r}: {res['vendors']}"
    assert res["gaps"] == [], f"Unexpected gap false positive on {text!r}: {res['gaps']}"


def test_non_linecard_gaps_zebra_bogen_and_custom():
    m = linecard.matcher()

    z = linecard.tag_text({"title": "Zebra ZT411 Thermal Barcode Label Printers"}, m)
    assert [g["key"] for g in z["gaps"]] == ["zebra"]
    assert z["vendors"] == []

    b = linecard.tag_text({"title": "Bogen Communications Paging Amplifier and Speakers"}, m)
    assert [g["key"] for g in b["gaps"]] == ["bogen"]
    assert b["vendors"] == []

    mixed = linecard.tag_text({
        "title": "Cisco Catalyst Switches and Zebra ZD621 Printers",
        "documents": "RFQ_Bogen_Intercom_Spec.pdf",
    }, m)
    assert any(v["name"] == "CISCO" for v in mixed["vendors"])
    assert {g["key"] for g in mixed["gaps"]} == {"zebra", "bogen"}
    assert mixed["vendors"][0]["sources"] == ["title"]

    # Custom configurable gap via extra_gaps
    custom_m = linecard.build_matcher(
        linecard.load(),
        extra_gaps=[{"key": "acme_oem", "name": "Acme OEM", "aliases": ["Acme OEM"], "note": "Direct only"}],
    )
    c = linecard.tag_text({"title": "Acme OEM Widget Renewal"}, custom_m)
    assert [g["key"] for g in c["gaps"]] == ["acme_oem"]


# ------------------------------------------------------------------ 3. $25K Credit Fit

def test_credit_fit_boundaries_and_sources():
    # Fits (<= $25K)
    f1 = linecard.credit_fit({"rung": "stated", "est_value_low": 12000, "est_value_high": 18000,
                              "est_value_basis": "stated in RFQ", "est_value_confidence": "HIGH"}, None, None)
    assert f1["status"] == "fits"
    assert f1["label"] == "$25K Credit Fit"
    assert f1["source"] == "value_estimate"

    # Exact $25,000 boundary -> fits
    f_eq = linecard.credit_fit({"rung": "stated", "est_value_low": 25000, "est_value_high": 25000,
                                "est_value_basis": "stated", "est_value_confidence": "HIGH"}, None, None)
    assert f_eq["status"] == "fits"

    # Borderline (low <= 25K < high)
    f_mid = linecard.credit_fit({"rung": "office_psc", "est_value_low": 15000, "est_value_high": 40000,
                                 "est_value_basis": "office history", "est_value_confidence": "MEDIUM"}, None, None)
    assert f_mid["status"] == "borderline"
    assert "Near" in f_mid["label"]

    # Over (> $25K)
    f_over = linecard.credit_fit({"rung": "stated", "est_value_low": 45000, "est_value_high": 90000,
                                  "est_value_basis": "IGCE", "est_value_confidence": "HIGH"}, None, None)
    assert f_over["status"] == "over"
    assert f_over["label"] == "Over $25K Credit"

    # Unknown — never fabricates a number
    f_unk = linecard.credit_fit({"rung": "unknown", "est_value_low": None, "est_value_high": None,
                                 "est_value_basis": "unknown", "est_value_confidence": "UNKNOWN"}, None, None)
    assert f_unk["status"] == "unknown"
    assert f_unk["value_low"] is None and f_unk["value_high"] is None
    assert f_unk["display"] == "unknown"

    # Fallback to SAM award_amount when value_estimates is unknown/absent
    f_aw = linecard.credit_fit(None, "$19,500.00", None)
    assert f_aw["status"] == "fits"
    assert f_aw["source"] == "award_amount"
    assert f_aw["value_low"] == 19500.0

    # value_estimates takes priority over award_amount
    f_pri = linecard.credit_fit({"rung": "stated", "est_value_low": 60000, "est_value_high": 60000,
                                 "est_value_basis": "IGCE", "est_value_confidence": "HIGH"}, "$10,000", None)
    assert f_pri["status"] == "over"
    assert f_pri["source"] == "value_estimate"


# ------------------------------------------------------------------ 4. DB persistence, idempotency, non-destructive

def test_db_run_idempotent_and_non_destructive(fresh_db):
    _seed_notice("LC-1", "Cisco Catalyst 9200 Switches", est_low=18000, est_high=22000, label="bid")
    _seed_notice("LC-2", "Zebra ZT411 Label Printers", est_low=40000, est_high=60000, label="research")
    _seed_notice("LC-3", "Commercial Carpet Tile Installation", est_rung="unknown")

    profiles = load_profiles()
    st1 = linecard.run(profiles)
    assert st1["updated"] == 3
    assert st1["linecard_match"] == 1
    assert st1["has_gap"] == 1
    assert st1["fits"] == 1
    assert st1["over"] == 1
    assert st1["unknown"] == 1

    # Idempotent second run: zero updates
    st2 = linecard.run(profiles)
    assert st2["updated"] == 0
    assert st2["unchanged"] == 3

    # Non-destructive guarantee: leads, scores, feedback, and SAM API call counts untouched
    with engine.connect() as conn:
        assert conn.execute(select(opportunities.c.notice_id)).scalars().all() == ["LC-1", "LC-2", "LC-3"]
        sc_rows = {r.notice_id: (r.score, r.bucket) for r in conn.execute(select(scores))}
        assert sc_rows == {"LC-1": (75.0, "interested"), "LC-2": (75.0, "interested"), "LC-3": (75.0, "interested")}
        fb_rows = {r.notice_id: r.label for r in conn.execute(select(feedback))}
        assert fb_rows == {"LC-1": "bid", "LC-2": "research"}
        assert conn.execute(select(api_call_counts)).all() == []


# ------------------------------------------------------------------ 5. API, filters, bot brief, profile check

def test_api_endpoints_filters_and_brief(fresh_db):
    from tests.conftest import BOT_TOKEN

    _seed_notice("API-1", "Synology RackStation NAS", est_low=14000, est_high=16000)
    _seed_notice("API-2", "Bogen Communications Paging System", est_low=55000, est_high=70000)
    _seed_notice("API-3", "Commercial VCT Flooring Replacement", est_rung="unknown")

    client = TestClient(app)
    hdr = {"Authorization": f"Bearer {BOT_TOKEN}"}

    # Fail closed without auth
    assert client.get("/linecard").status_code == 401
    assert client.post("/linecard/backfill").status_code == 401

    # Filtered list works immediately even before explicit backfill
    r_match = client.get("/opportunities", params={"linecard_match": "true"}, headers=hdr)
    assert r_match.status_code == 200
    assert [i["notice_id"] for i in r_match.json()["items"]] == ["API-1"]
    assert r_match.json()["items"][0]["linecard"]["credit_fit"]["status"] == "fits"

    r_gap = client.get("/opportunities", params={"has_gap": "true"}, headers=hdr)
    assert r_gap.status_code == 200
    assert [i["notice_id"] for i in r_gap.json()["items"]] == ["API-2"]
    assert r_gap.json()["items"][0]["linecard"]["gaps"][0]["key"] == "bogen"

    r_fit = client.get("/opportunities", params={"credit_fit": "fits"}, headers=hdr)
    assert r_fit.status_code == 200
    assert [i["notice_id"] for i in r_fit.json()["items"]] == ["API-1"]

    # Detail endpoint & refresh endpoint & info endpoint
    det = client.get("/opportunities/API-1", headers=hdr)
    assert det.status_code == 200
    assert det.json()["linecard"]["linecard_match"] is True
    assert det.json()["linecard"]["vendors"][0]["name"] == "SYNOLOGY"

    ref = client.post("/opportunities/API-1/linecard/refresh", headers=hdr)
    assert ref.status_code == 200
    assert ref.json()["item"]["linecard_match"] is True

    info = client.get("/linecard", headers=hdr)
    assert info.status_code == 200
    assert info.json()["metadata"]["vendor_count"] == 1200

    bf = client.post("/linecard/backfill", params={"force": "true"}, headers=hdr)
    assert bf.status_code == 200
    assert bf.json()["updated"] == 3

    # Bot brief JSON and plain text include linecard & credit fit
    b1 = bidrecord.build_brief("API-1", use_cache=False)
    assert b1["linecard"]["linecard_match"] is True
    txt1 = bidrecord.brief_text(b1)
    assert "LINE CARD (TD SYNNEX 2026-03):" in txt1
    assert "Synology" in txt1
    assert "$25K Credit Fit" in txt1

    b2 = bidrecord.build_brief("API-2", use_cache=False)
    txt2 = bidrecord.brief_text(b2)
    assert "NOT ON LINE CARD: Bogen Communications" in txt2
    assert "Over $25K Credit" in txt2


def test_profile_check_validates_linecard():
    p = load_profiles()["pardo-digital"]
    errs, _ = profile_check.check(p)
    assert errs == []

    bad = {**p, "linecard": {"enabled": True, "credit_threshold": -5, "bogus": 1}}
    errs, _ = profile_check.check(bad)
    assert any("unknown key 'bogus'" in e for e in errs)
    assert any("credit_threshold" in e for e in errs)


def test_static_ui_includes_linecard_badges_and_filters():
    root = Path(__file__).resolve().parents[1] / "scanner" / "static" / "js"
    ui = (root / "ui.js").read_text(encoding="utf-8")
    opp = (root / "views" / "opportunities.js").read_text(encoding="utf-8")
    det = (root / "views" / "detail.js").read_text(encoding="utf-8")
    assert "export function linecardBadges" in ui
    assert "export function creditFitBadge" in ui
    assert "Not on TD SYNNEX:" in ui
    assert "linecard_match" in opp and "credit_fit" in opp
    assert "function linecardCard" in det
    assert "/linecard/refresh" in det
