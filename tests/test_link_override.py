"""A lead's corrected link: PATCH work-record `link`, who may send it, which link wins and where it shows."""
import os
import subprocess
import sys
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, inspect, select, text

from conftest import TEST_PASSWORD
from scanner import api as api_mod
from scanner import credentials, ingest, merge, profiles
from scanner.config import settings
from scanner.db import (
    bid_briefs, contract_work_record_history, contract_work_records, engine, ensure_schema, opportunities, scores,
    utcnow,
)
from test_contract_work_record import ORIGIN, OWNER, add_notice, client, fresh_db  # noqa: F401

RAW = "https://vendors.example.gov/process_manage/97631"
ROUND2 = "https://vendors.example.gov/process_manage/97635"
JULIO = "https://vendors.example.gov/process_manage/99999"
URL = "/opportunities/N1/work-record"


@pytest.fixture(autouse=True)
def _editors(monkeypatch):
    monkeypatch.setattr(settings, "link_editors", ("bidsculper", "partner-finder", "bid-writer"))


def bot(name="bidsculper"):
    return {"Authorization": f"Bearer {credentials.create(name, rotate=True)}"}


def lead(nid="N1", **kw):
    add_notice(nid, **{"link": RAW, **kw})
    with engine.begin() as c:
        c.execute(insert(scores).values(notice_id=nid, profile_id="pardo-digital", score=80, bucket="interested",
                                        track="it", reasons=[], scored_at=utcnow()))


def send(client, who, **body):  # noqa: F811
    return client.patch(URL, headers=who, json=body)


def trail():
    h = contract_work_record_history
    with engine.connect() as c:
        return [(r.field, r.old_value, r.new_value, r.changed_by) for r in c.execute(select(h).order_by(h.c.id))]


def stored(table=opportunities):
    with engine.connect() as c:
        return [tuple(r) for r in c.execute(select(table))]


def test_bot_edit_is_kept_apart_from_the_lead(client):  # noqa: F811
    lead()
    before, start = stored(), utcnow()
    r = send(client, bot(), link=ROUND2, link_note="  Round 2  ", done="read it")
    assert r.status_code == 200, r.text
    g = r.json()
    assert g["changed"] == ["done", "link", "link_note"]
    assert (g["link"], g["link_raw"], g["link_source"]) == (ROUND2, RAW, "override")
    assert (g["link_override"], g["link_override_by"], g["link_override_note"]) == (ROUND2, "bidsculper", "Round 2")
    assert start.isoformat() <= g["link_override_at"] <= utcnow().isoformat()
    assert g["link_manual"] is g["link_manual_by"] is g["link_manual_at"] is g["link_manual_note"] is None
    assert stored() == before
    assert trail() == [("done", None, "read it", "bidsculper"), ("link_override", None, ROUND2, "bidsculper"),
                       ("link_override_note", None, "Round 2", "bidsculper")]
    assert send(client, bot("partner-finder"), link=ROUND2).json()["changed"] == []      # same link: nothing to save
    assert len(trail()) == 3


@pytest.mark.parametrize("name", ["partner-finder", "bid-writer"])
def test_other_listed_bots_may(client, name):  # noqa: F811
    lead()
    assert send(client, bot(name), link=ROUND2).json()["link_override_by"] == name


@pytest.mark.parametrize("name", ["geoffrey", "board-keeper"])
@pytest.mark.parametrize("body", [{"link": ROUND2}, {"link": None}, {"link_note": "x"}])
def test_unlisted_bot_is_refused_and_nothing_is_written(client, name, body):  # noqa: F811
    lead()
    r = send(client, bot(name), done="y", **body)
    assert r.status_code == 403
    assert "Julio" in r.json()["detail"] and "bidsculper, partner-finder, bid-writer" in r.json()["detail"]
    assert stored(contract_work_records) == [] and trail() == []
    assert send(client, bot(name), done="y").status_code == 200        # its other fields still work


def test_no_token_is_refused(client):  # noqa: F811
    lead()
    assert client.patch(URL, json={"link": ROUND2}).status_code == 401


def test_julio_wins_and_null_clears_only_your_own_layer(client):  # noqa: F811
    lead()
    bs = bot()
    assert send(client, OWNER, link=JULIO, link_note="mine").json()["link_source"] == "manual"
    g = send(client, bs, link=ROUND2, link_note="Round 2").json()
    assert (g["link"], g["link_source"], g["link_override"]) == (JULIO, "manual", ROUND2)
    g = send(client, bs, link=None).json()
    assert (g["link"], g["link_source"], g["link_manual_by"], g["link_override"]) == (JULIO, "manual", "julio", None)
    send(client, bs, link=ROUND2)
    g = send(client, OWNER, link=None).json()
    assert (g["link"], g["link_source"]) == (ROUND2, "override")
    assert g["link_manual"] is g["link_manual_by"] is g["link_manual_at"] is g["link_manual_note"] is None
    g = send(client, bs, link=None).json()
    assert (g["link"], g["link_source"], g["link_override_at"]) == (RAW, "raw", None)
    assert [t for t in trail() if t[0] in ("link_manual", "link_override")] == [
        ("link_manual", None, JULIO, "julio"), ("link_override", None, ROUND2, "bidsculper"),
        ("link_override", ROUND2, None, "bidsculper"), ("link_override", None, ROUND2, "bidsculper"),
        ("link_manual", JULIO, None, "julio"), ("link_override", ROUND2, None, "bidsculper")]


def test_note_rules(client):  # noqa: F811
    lead()
    bs = bot()
    for body in ({"link_note": "why"}, {"link": None, "link_note": "why"}):
        r = send(client, bs, done="y", **body)
        assert r.status_code == 422 and "together with link" in r.text
    assert stored(contract_work_records) == []
    first = send(client, bs, link=ROUND2, link_note="a").json()
    g = send(client, bot("bid-writer"), link_note="b").json()
    assert g["changed"] == ["link_note"] and g["link_override_note"] == "b"
    assert (g["link_override_by"], g["link_override_at"]) == ("bidsculper", first["link_override_at"])
    g = send(client, bs, link=JULIO).json()                 # the old note explained the old link
    assert g["link_override_note"] is None and ("link_override_note", "b", None, "bidsculper") in trail()
    assert send(client, bs, link_note="x" * 501).status_code == 422


@pytest.mark.parametrize("bad", [
    "javascript:alert(1)", "ftp://example.gov/x", "https://", "https:///path", "example.gov/x", "//example.gov/x",
    "https://user:pw@example.gov/x", "https://user@example.gov/", "https://@example.gov/", "https://example.gov/a b",
    "https://example.gov/\nx", " https://example.gov/", "https://example.gov:port/", "https://[::1/", "",
    "https://good.example\\@evil.example/", 'https://example.gov/"x', "https://example.gov/" + "x" * 2000, 7, [RAW]])
def test_bad_links_are_422(client, bad):  # noqa: F811
    lead()
    r = send(client, OWNER, link=bad, done="y")
    assert r.status_code == 422, bad
    assert stored(contract_work_records) == []


def test_longest_link_is_accepted(client):  # noqa: F811
    lead()
    v = "HTTPS://example.gov:8443/" + "x" * 1975
    assert len(v) == 2000 and send(client, bot(), link=v).json()["link"] == v


def test_dashboard_session_and_team_profiles(client):  # noqa: F811
    lead()
    same = {"Origin": ORIGIN}

    def signed_in(name, password):
        c = TestClient(api_mod.app, base_url=ORIGIN)
        assert c.post("/auth/login", headers=same, json={"username": name, "password": password}).status_code == 200
        return c
    g = signed_in("julio", TEST_PASSWORD).patch(URL, headers=same, json={"link": JULIO}).json()
    assert (g["link_source"], g["link_manual_by"]) == ("manual", "julio")
    for role, status, column in (("viewer", 403, None), ("member", 200, "link_override_by"),
                                 ("admin", 200, "link_manual_by")):
        profiles.create({"username": role, "display_name": role, "email": f"{role}@pardodigital.com", "role": role}, "julio")
        profiles.set_password(role, "a long enough password", "julio")
        r = signed_in(role, "a long enough password").patch(URL, headers=same, json={"link": ROUND2 + role})
        assert r.status_code == status
        assert column is None or r.json()[column] == role


def brief(client, who):  # noqa: F811
    return client.get("/opportunities/N1/brief", headers=who)


def test_link_in_force_shows_in_detail_lists_and_brief(client):  # noqa: F811
    lead()
    lead("N2")
    assert client.post("/opportunities/N1/status", headers=OWNER, json={"status": "bid"}).status_code == 201
    bs = bot()
    plain = client.get("/opportunities/N1", headers=bs).json()["opportunity"]
    assert plain["link"] == RAW and "link_source" not in plain
    send(client, bs, link=ROUND2, link_note="Round 2")

    def shown():
        since = (utcnow() - timedelta(days=3)).isoformat()
        listed = {i["notice_id"]: i for i in client.get("/opportunities", headers=bs).json()["items"]}
        new = {i["notice_id"]: i for i in client.get("/activity", params={"since": since},
                                                     headers=bs).json()["new_matches"]}
        assert listed["N2"]["link"] == new["N2"]["link"] == RAW and "link_raw" not in listed["N2"]
        return [client.get("/opportunities/N1", headers=bs).json()["opportunity"], listed["N1"], new["N1"],
                client.get("/command-center", headers=bs).json()["active_bids"]["items"][0],
                client.get("/work-records", headers=bs).json()["items"][0], brief(client, bs).json()["notice"]]
    for d in shown():
        assert (d["link"], d["link_raw"], d["link_source"]) == (ROUND2, RAW, "override")
        assert (d["link_override_by"], d["link_override_note"]) == ("bidsculper", "Round 2")
    send(client, OWNER, link=JULIO)
    for d in shown():
        assert (d["link"], d["link_raw"], d["link_source"], d["link_override"]) == (JULIO, RAW, "manual", ROUND2)


def test_brief_cache_follows_the_link(client):  # noqa: F811
    lead()
    bs = bot()
    first = brief(client, bs)
    etag = first.headers["etag"]
    assert first.json()["notice"]["link"] == RAW and "link_source" not in first.json()["notice"]
    send(client, bs, done="not a link")
    assert brief(client, bs).headers["etag"] == etag            # leads with no link edit keep their fingerprint
    send(client, bs, link=ROUND2, link_note="Round 2")
    r = client.get("/opportunities/N1/brief", headers={**bs, "If-None-Match": etag})
    assert r.status_code == 200 and r.json()["notice"]["link"] == ROUND2 and r.headers["etag"] != etag
    assert brief(client, bs).json() == r.json()                 # and the new one is cached
    words = client.get("/opportunities/N1/brief?format=text", headers=bs).text
    assert f"{ROUND2}\n(link set by bidsculper)" in words
    assert f"link from the source: {RAW}; why it changed: Round 2" in words
    edited = r.headers["etag"]
    send(client, bs, link_note="Round two")
    assert brief(client, bs).headers["etag"] != edited
    send(client, bs, link=None)
    back = brief(client, bs)
    assert back.headers["etag"] == etag and back.json()["notice"]["link"] == RAW
    assert len(stored(bid_briefs)) == 1


def test_ingest_refresh_keeps_the_override(client):  # noqa: F811
    lead()
    send(client, bot(), link=ROUND2)
    with engine.connect() as c:
        row = dict(c.execute(select(opportunities)).one()._mapping)
    newer = "https://sam.gov/opp/N1/view"
    stats = ingest.upsert([{**row, "title": "Laptops, amended", "link": newer}], {"SDVOSBC"})
    assert stats["updated"] == 1
    with engine.connect() as c:
        assert c.execute(select(opportunities.c.link)).scalar() == newer
    g = client.get(URL, headers=OWNER).json()
    assert (g["link"], g["link_raw"], g["link_source"]) == (ROUND2, newer, "override")


def test_merge_carries_links(client):  # noqa: F811
    lead()
    lead("N2")
    send(client, bot(), link=ROUND2)
    other = "/opportunities/N2/work-record"
    client.patch(other, headers=bot("bid-writer"), json={"link": RAW + "0"})
    client.patch(other, headers=OWNER, json={"link": JULIO, "link_note": "mine"})
    with engine.begin() as c:
        merge._repoint(c, "N2", "N1")
    g = client.get(URL, headers=OWNER).json()
    assert (g["link_override"], g["link_override_by"]) == (ROUND2, "bidsculper")
    assert (g["link_manual"], g["link_manual_by"], g["link_manual_note"]) == (JULIO, "julio", "mine")
    assert g["link_manual_at"] and g["link"] == JULIO
    assert [t for t in trail() if t[3] == "merge"] == [("link_manual", JULIO, JULIO, "merge"),
                                                       ("link_override", RAW + "0", ROUND2, "merge")]


def test_columns_are_added_to_an_existing_table():
    cols = [f"link_{c}{s}" for c in ("override", "manual") for s in ("", "_by", "_at", "_note")]
    add_notice()
    with engine.begin() as c:
        c.execute(insert(contract_work_records).values(notice_id="N1", done="kept"))
        for name in cols:
            c.execute(text(f"ALTER TABLE contract_work_records DROP COLUMN {name}"))
    ensure_schema()
    ensure_schema()                                 # safe to run again
    have = {c["name"]: c for c in inspect(engine).get_columns("contract_work_records")}
    assert all(have[name]["nullable"] for name in cols)
    with engine.connect() as c:
        row = c.execute(select(contract_work_records)).one()
    assert row.done == "kept" and row.link_override is None and row.link_manual is None


@pytest.mark.parametrize("env, expected", [
    (None, ("bidsculper", "partner-finder", "bid-writer")), ("", ()), ("BidSculper, x", ("bidsculper", "x"))])
def test_allowlist_setting(env, expected):
    e = {k: v for k, v in os.environ.items() if k != "SCANNER_LINK_EDITORS"}
    if env is not None:
        e["SCANNER_LINK_EDITORS"] = env
    out = subprocess.run([sys.executable, "-c", "from scanner.config import settings; print(settings.link_editors)"],
                         env=e, capture_output=True, text=True, check=True).stdout
    assert out.strip() == str(expected)
