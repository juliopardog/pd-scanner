"""SAM local classification and hardware-only intake."""
from copy import deepcopy

import httpx
import pytest
import yaml
from sqlalchemy import select

from scanner import ingest, nmr, scoring
from scanner.config import PROFILE_DIR, load_profiles
from scanner.db import engine, metadata, opportunities, scores, value_estimates
from scanner.profile_check import check


@pytest.fixture(scope="module")
def profile():
    return load_profiles()["pardo-digital"]


@pytest.fixture
def database():
    metadata.drop_all(engine)
    metadata.create_all(engine)


def notice(title, **fields):
    return {"notice_id": "sample", "type": "Solicitation", "source": "api",
            "active": "Yes", "title": title, "naics": "541519", "set_aside_code": "SBA", **fields}


@pytest.mark.parametrize("raw,code,family", [
    (None, None, "NONE"), ("", None, "NONE"), ("  ", None, "NONE"),
    ("NONE", None, "NONE"), ("No Set aside used", None, "NONE"),
    ("Total Small Business Set-Aside (FAR 19.5)", "SBA", "SBA"),
    ('["SBA"]', "SBA", "SBA"), ("sdvosbs", "SDVOSBS", "SDVOSBC"),
    ("SDVOSBC", "SDVOSBC", "SDVOSBC"), ("vosbc", "VOSBC", "VOSBC"),
    ("VOSB", "VOSB", "VOSBC"), ("VSA", "VSA", "VOSBC"), ("VSS", "VSS", "VOSBC"),
    ("HZC", "HZC", "HZC"), ("BICiv", "BICiv", "BICiv"), ("8AN", "8AN", "8AN"),
])
def test_local_codes(raw, code, family):
    assert ingest.normalize_csv_row({"SetASideCode": raw})["set_aside_code"] == code
    assert ingest.normalize_api_row({"typeOfSetAside": raw})["set_aside_code"] == code
    assert scoring.set_aside_family(code) == family


def test_description_fallback():
    desc = "Total Small Business Set-Aside (FAR 19.5)"
    assert ingest.normalize_api_row({"typeOfSetAsideDescription": desc})["set_aside_code"] == "SBA"
    assert ingest.normalize_csv_row({"SetASide": desc})["set_aside_code"] == "SBA"
    assert ingest.normalize_csv_row({"SetASide": desc, "SetASideCode": "SBP"})["set_aside_code"] == "SBP"


@pytest.mark.parametrize("limit,status", [(3, 200), (1, 200), (3, 429)])
def test_broad_pages(database, monkeypatch, limit, status):
    offsets = []
    monkeypatch.setattr(ingest.samcalls, "key_block", lambda **kw: None)
    monkeypatch.setattr(ingest.samcalls, "record_key_response", lambda *args: None)
    monkeypatch.setattr(ingest, "api_budget", lambda: dict(limit=10, left=10, last_call=None))
    monkeypatch.setattr(ingest.settings, "sam_api_max_per_run", limit)

    def get(self, url, params):
        assert "typeOfSetAside" not in params and params["limit"] == 1000
        offsets.append(params["offset"])
        if params["offset"] and status == 429:
            return httpx.Response(429)
        codes = ["VSA", "HZC"] if params["offset"] else [None, "", "NONE", "SDVOSBS", "SBA"] * 200
        rows = [dict(noticeId=f"{len(offsets)}-{i}", typeOfSetAside=c, type="Sources Sought",
                     title=f"Buy laptops {i}") for i, c in enumerate(codes)]
        return httpx.Response(200, json=dict(totalRecords=1002, opportunitiesData=rows))

    monkeypatch.setattr(httpx.Client, "get", get)
    stats = ingest.ingest_api()
    assert offsets == ([0] if limit == 1 else [0, 1])
    assert stats["requests"] == len(offsets)
    assert stats["outcome"] == ("rate_limited" if status == 429 else "ok")
    expected = dict(NONE=600, SDVOSBC=200, SBA=200)
    if limit > 1 and status == 200:
        expected.update(VOSBC=1, HZC=1)
    assert stats["set_aside_counts"] == expected
    assert stats["kept"] == sum(expected.values())


@pytest.mark.parametrize("word", "printer printers UPS KVM monitor monitors workstation workstations laptop laptops server servers switch switches scanner scanners barcode projector projectors display displays docking toner".split())
def test_product(profile, word):
    result = scoring.score_notice(notice(word, pop_state="CA"), profile)
    assert result["lane"] == "C" and result["rejected_by"] is None
    assert "SBA_NMR_SWEET_SPOT" in result["flags"]
    assert nmr.is_hardware("541519", word)


@pytest.mark.parametrize("text", [
    "groups cups backups", "IT support", "staff augmentation", "helpdesk labor for laptops",
    "consulting", "software development", "managed services for servers", "IT support services",
    "labor-hour FTE staffing", "cybersecurity support labor", "monitor existing servers",
    "monitor network traffic", "provide server administration", "cloud licenses", "printer maintenance",
])
def test_reject_services(profile, text):
    assert scoring.score_notice(notice(text), profile)["rejected_by"] == "hardware_only"
    assert not nmr.assess("SBA", "541519", title=text)["nmr_exempt_sweet_spot"]


@pytest.mark.parametrize("amount,eligible", [(None, True), (349999, True), (350000, False), (400000, False)])
def test_boost(profile, amount, eligible):
    opp = notice("IT support services", description="Deliver 25 new laptops", award_amount=amount)
    before = deepcopy(profile)
    before["intake"]["sba_hardware_points"] = 0
    result = scoring.score_notice(opp, profile)
    assert result["lane"] == "C"
    assert result["score"] - scoring.score_notice(opp, before)["score"] == (
        profile["intake"]["sba_hardware_points"] if eligible else 0)
    assert ("SBA_NMR_SWEET_SPOT" in result["flags"]) == eligible
    if eligible:
        assert "350,000" in str(result["reasons"])


@pytest.mark.parametrize("code", ["SDVOSBC", "VOSBC", "VOSB", "VSA", "VSS"])
def test_veteran(profile, code):
    result = scoring.score_notice(notice("Laptops", set_aside_code=code), profile)
    assert result["rejected_by"] is None
    assert "SDVOSB/VOSB priority" in str(result["reasons"])
    assert "SBA_NMR_SWEET_SPOT" not in result["flags"]


def test_preserve_existing_match(database, profile):
    ingest.upsert([notice("Managed cloud services")], {"SBA"})
    old = deepcopy(profile)
    old["intake"]["hardware_only_541519"] = False
    scoring.score_all({"pardo-digital": old})
    with engine.connect() as conn:
        previous = conn.execute(select(scores)).one()
        assert previous.bucket != "not_useful"
        original = conn.execute(select(opportunities)).one()
    scoring.score_all({"pardo-digital": profile}, rescore=True)
    with engine.connect() as conn:
        assert conn.execute(select(scores)).one() == previous
        assert conn.execute(select(opportunities)).one() == original


def test_validation():
    raw = yaml.safe_load((PROFILE_DIR / "pardo-digital.yaml").read_text())
    assert check(raw) == ([], [])
    raw["intake"].update(hardware_only_541519="yes", sba_hardware_points=-1)
    errors, _ = check(raw)
    for key in ("hardware_only_541519", "sba_hardware_points"):
        assert any(key in error for error in errors)


def test_rescore_observes_value_ladder(database, profile):
    ingest.upsert([notice("Dell laptops", naics="334111", award_amount=100000)], {"SBA"})
    scoring.score_all({"pardo-digital": profile})
    with engine.begin() as conn:
        assert "SBA_NMR_SWEET_SPOT" in conn.scalar(select(scores.c.flags))
        conn.execute(value_estimates.insert().values(
            notice_id="sample", rung="stated", est_value_low=200000, est_value_high=350000))
    scoring.score_all({"pardo-digital": profile})
    with engine.connect() as conn:
        assert "SBA_NMR_SWEET_SPOT" not in conn.scalar(select(scores.c.flags))
        assert conn.scalar(select(scores.c.lane)) == "C"
