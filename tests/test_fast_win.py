import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from conftest import BOT_TOKEN
from scanner import api
from scanner.config import load_profiles
from scanner.db import engine, metadata, opportunities, scores, utcnow
from scanner.profile_check import check
from scanner.scoring import score_notice


@pytest.mark.parametrize("extra,expected", [
    ({"estimated_value": 25000}, True),
    ({"estimated_value": 0}, False),
    ({"raw_json": '{"estimatedValue":"$12,000"}'}, True),
    ({"solicitation_number": "GPC-123"}, True),
    ({"description": "Micro-purchase"}, True),
    ({"description": "not to exceed $25,000"}, True),
    ({"description": "sub-$25k"}, True),
    ({"description": "under $250,000"}, False),
    ({"estimated_value": 250000, "description": "purchase card"}, False),
])
def test_boost(extra, expected):
    profile = load_profiles()["pardo-digital"]
    now = utcnow()
    opp = dict(title="Software Development Services", naics="541511", type="Solicitation",
               set_aside_code="SBA", active="Yes", response_deadline=now + timedelta(days=20))
    opp.update(extra)
    result = score_notice(opp, profile, now)
    profile["discovery"]["fast_win"]["enabled"] = False
    baseline = score_notice(opp, profile, now)
    assert ("FAST_WIN" in result["flags"]) == expected
    assert "FAST_WIN" not in baseline["flags"]
    assert result["score"] - baseline["score"] == (8 if expected else 0)


def test_profile():
    profile = load_profiles()["pardo-digital"]
    assert check(profile) == ([], [])
    profile["discovery"]["fast_win"]["max_value"] = -1
    assert any("max_value" in error for error in check(profile)[0])


def test_filters():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    bom = {"summary": "10x Switches"}
    with engine.begin() as conn:
        for nid, value, flags, raw in [
            ("low", 25000, [], {"erate_bom": bom}), ("high", 25001, [], {}),
            ("signal", None, ["FAST_WIN"], {}), ("zero", 0, [], {}),
            ("legacy", None, [], {"estimated_value": "$2,000"}),
        ]:
            conn.execute(opportunities.insert().values(notice_id=nid, title=nid, active="Yes",
                         estimated_value=value, raw_json=json.dumps(raw), version=1,
                         response_deadline=utcnow() + timedelta(days=5)))
            conn.execute(scores.insert().values(notice_id=nid, profile_id="pardo-digital",
                         flags=flags, score=60, bucket="interested", reasons=[]))
    api.limiter.reset("testclient")
    with TestClient(api.app, base_url="https://testserver",
                    headers={"Authorization": f"Bearer {BOT_TOKEN}"}) as client:
        def get(**params):
            data = client.get("/opportunities", params=params).json()
            return {i["notice_id"]: i for i in data["items"]}

        for yes in ("1", "true", "yes"):
            items = get(fast_win=yes)
            assert set(items) == {"low", "legacy", "signal"}
        assert set(get(max_value=25000)) == {"low", "legacy"}
        assert set(get(fast_win=1, max_value=2000)) == {"legacy"}
        assert set(get(fast_win=0)) == {"high", "zero"}
        detail = client.get("/opportunities/low").json()["opportunity"]
        assert detail["fast_win"] and items["low"]["fast_win"]
        assert detail["erate_bom"] == items["low"]["erate_bom"] == bom


def test_ingest_preserves_estimate():
    from scanner import ingest

    metadata.drop_all(engine)
    metadata.create_all(engine)
    row = ingest.normalize_api_row({"noticeId": "estimate", "title": "Switches",
                                    "estimatedValue": "$24,500", "typeOfSetAside": "SBA"})
    assert row["estimated_value"] == 24500
    for value in (24500, None, 30000):
        ingest.upsert([dict(row, estimated_value=value)], {"SBA"})
        with engine.connect() as conn:
            saved = conn.execute(opportunities.select()).one()
            assert saved.estimated_value == (value or 24500)
