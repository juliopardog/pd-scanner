"""Expiring-contract radar: USAspending ingest, filters, and the API.

No test calls USAspending. Dates are fixed (2026-06-01) or passed as now=.
Queries go through SQLAlchemy so the same file runs on SQLite and Postgres 16.
Syncing never deletes or rewrites a lead.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, inspect, select, text

from conftest import BOT_TOKEN, OWNER_TOKEN
from scanner import recompetes as radar
from scanner.api import app
from scanner.cli import main as cli_main
from scanner.db import engine, ensure_schema, init_db, metadata, opportunities, recompete_sync_runs, recompetes

BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
OWNER = {"Authorization": f"Bearer {OWNER_TOKEN}"}
NOW = datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc)   # still June 1 in Atlanta
TODAY = date(2026, 6, 1)
LATE_UTC = datetime(2026, 6, 2, 2, 0, tzinfo=timezone.utc)  # 10pm Eastern on June 1


@pytest.fixture
def fresh_db():
    metadata.drop_all(engine)
    init_db()
    yield


@pytest.fixture
def client(fresh_db):
    with TestClient(app) as c:
        yield c


def _end(days: int) -> str:
    return (TODAY + timedelta(days=days)).isoformat()


def _end_from_now(days: int) -> str:
    return (radar.business_today() + timedelta(days=days)).isoformat()


def _search(pid, *, who="ACME LLC", amount=45_000.0, end=None, desc="Laptop refresh",
            agency="Department of Veterans Affairs", sub="Veterans Health Administration",
            naics="541512", state="GA", uei="ACMEUEI00001"):
    end = end or _end(40)
    return {
        "Award ID": pid, "Recipient Name": who, "Award Amount": amount,
        "Start Date": "2024-01-15", "End Date": end, "Awarding Agency": agency,
        "Awarding Sub Agency": sub, "Description": desc,
        "NAICS": {"code": naics}, "PSC": {"code": "7A21"},
        "Place of Performance State Code": state, "Recipient UEI": uei,
        "generated_internal_id": f"CONT_AWD_{pid}_3600",
    }


def _detail(row, *, city="DECATUR", state=None, office="NETWORK CONTRACT OFFICE 7 (36C247)",
            agency="Department of Veterans Affairs", sub="Veterans Health Administration",
            desc=None, amount=None, end=None, set_aside="SDVOSBC", set_aside_desc=None, naics=None):
    return {
        "generated_unique_award_id": row["generated_internal_id"],
        "piid": row["Award ID"],
        "description": desc if desc is not None else row["Description"],
        "total_obligation": row["Award Amount"] if amount is None else amount,
        "period_of_performance": {
            "start_date": row["Start Date"],
            "end_date": end or row["End Date"],
        },
        "recipient": {"recipient_name": row["Recipient Name"], "recipient_uei": row["Recipient UEI"]},
        "awarding_agency": {
            "toptier_agency": {"name": agency},
            "subtier_agency": {"name": sub},
            "office_agency_name": office,
        },
        "place_of_performance": {"city_name": city, "state_code": state or row["Place of Performance State Code"]},
        "latest_transaction_contract_data": {
            "naics": naics or row["NAICS"]["code"],
            "product_or_service_code": "7A21",
            "type_set_aside": set_aside,
            "type_set_aside_description": set_aside_desc,
        },
    }


class FakeUSA:
    """In-memory USAspending. `fail` raises from post (search) or get (detail)."""

    def __init__(self, rows, details=None, *, fail_post=None, fail_get=None):
        self.rows = rows
        self.details = details or {}
        self.fail_post = fail_post
        self.fail_get = fail_get
        self.posts = []
        self.gets = []

    def post(self, path, body):
        self.posts.append((path, body))
        if self.fail_post:
            raise self.fail_post
        if body.get("page", 1) > 1:
            return {"results": [], "page_metadata": {"hasNext": False}}
        return {"results": self.rows, "page_metadata": {"hasNext": False}}

    def get(self, path):
        self.gets.append(path)
        if self.fail_get:
            raise self.fail_get
        gid = path.rstrip("/").split("/")[-1]
        return self.details[gid]


def _lead(notice_id="keep-me"):
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    with engine.begin() as conn:
        conn.execute(opportunities.insert().values(
            notice_id=notice_id, title="Do not touch this lead",
            description="Stay exactly as stored.", solicitation_number="SOL-KEEP",
            source="bulk_csv", content_hash="hash-keep", version=3, updated_at=now,
            first_seen_at=now,
        ))


def _snap():
    with engine.connect() as conn:
        return [tuple(r) for r in conn.execute(select(
            opportunities.c.notice_id, opportunities.c.title, opportunities.c.description,
            opportunities.c.version, opportunities.c.solicitation_number,
        ).order_by(opportunities.c.notice_id))]


def _count(table):
    with engine.connect() as conn:
        return conn.execute(select(func.count()).select_from(table)).scalar()


# ---------------------------------------------------------------- pure ---

def test_dollar_bands_and_lanes_and_windows():
    assert radar.dollar_band(0) == "under_25k"
    assert radar.dollar_band(24999.99) == "under_25k"
    assert radar.dollar_band(25000) == "25k_to_75k"
    assert radar.dollar_band(74999.99) == "25k_to_75k"
    assert radar.dollar_band(75000) == "75k_to_150k"
    assert radar.dollar_band(150000) == "75k_to_150k"
    assert radar.dollar_band(150000.01) == "over_150k"
    assert radar.dollar_band(None) is None
    assert radar.lane_for("541512") == "it_hw_av"
    assert radar.lane_for("334111") == "it_hw_av"
    assert radar.lane_for("238330") == "flooring_facilities"
    assert radar.lane_for("236220") == "flooring_facilities"
    assert radar.lane_for("999999") == "other"
    assert [radar.outreach_window(n) for n in (0, 30, 31, 60, 61, 90, 91, 180, 181, -1)] == [
        "30d", "30d", "60d", "60d", "90d", "90d", "180d", "180d", "later", "expired"]


def test_office_buckets_cover_the_target_codes():
    cases = {
        "36C24726D0042": "VA_NCO7",
        "FA850126P0001": "ROBINS_AFB",
        "FA857926P0001": "ROBINS_AFB",
        "FA857826C0001": "ROBINS_AFB",
        "FA664326C0001": "ROBINS_AFB",
        "75D30126P0001": "CDC_ATLANTA",
        "70LGLY26F0001": "FLETC_GLYNCO",
        "N6470926C0001": "KINGS_BAY_NAVY",
        "N4446626C0001": "KINGS_BAY_NAVY",
        "N6883626C0001": "KINGS_BAY_NAVY",
        "W911SF26C0001": "FORT_MOORE",
        "W9124926C0001": "FORT_EISENHOWER",
        "W9124M26C0001": "FORT_STEWART",
        "FA483026C0001": "MOODY_AFB",
        "12345626C0001": "OTHER_GA_FED",
    }
    for pid, group in cases.items():
        _code, got = radar.office_group_for(pid)
        assert got == group, pid
    # No usable PIID: the office name still maps.
    code, group = radar.office_group_for("NOT-A-PIID", "ROBINS AIR FORCE BASE")
    assert group == "ROBINS_AFB"
    assert radar.office_group_for("NOT-A-PIID", "NETWORK CONTRACT OFFICE 7 (36C247)")[1] == "VA_NCO7"
    assert radar.office_group_for("NOT-A-PIID", "FORT BENNING MICC")[1] == "FORT_MOORE"
    assert radar.office_group_for("NOT-A-PIID", "FORT GORDON")[1] == "FORT_EISENHOWER"


def test_geography_keeps_georgia_and_visn7_neighbors_only():
    assert radar.in_geography("GA", "FA850126P0001")
    assert radar.in_geography("ga", "12345626C0001")
    assert radar.in_geography("AL", "36C24726D0001")
    assert radar.in_geography("SC", "36C24726D0002", "NETWORK CONTRACT OFFICE 7")
    assert not radar.in_geography("AL", "FA850126P0001")
    assert not radar.in_geography("SC", "W9124M26C0001")
    assert not radar.in_geography("TN", "36C24726D0001")
    assert not radar.in_geography("", "36C24726D0001")


def test_dla_noise_is_the_named_subs_and_national_parts_only():
    assert radar.is_dla_noise("DoD", "DLA Aviation", None, "Janitorial services")
    assert radar.is_dla_noise("DoD", "DLA Weapons Support", None, "Local buy")
    assert radar.is_dla_noise("DoD", "DLA Troop Support", "Philadelphia", "Food")
    assert radar.is_dla_noise("Defense Logistics Agency", "Defense Logistics Agency", None,
                              "NSN 5998-01-234-5678 OEM resistor")
    assert radar.is_dla_noise("DoD", "Defense Logistics Agency", None, "OEM part number 12345")
    assert not radar.is_dla_noise("DoD", "Defense Logistics Agency", None, "Janitorial services at Dobbins")
    assert not radar.is_dla_noise("Department of Veterans Affairs", "VHA", "NCO 7", "NSN 5998-01-234-5678")


def test_set_aside_and_direct_brand_tag():
    assert radar.set_aside_code("sdvosbc", None) == "SDVOSBC"
    assert radar.set_aside_code(None, "NO SET ASIDE USED") == "NONE"
    assert radar.set_aside_code(None, "SERVICE DISABLED VETERAN OWNED SMALL BUSINESS SET-ASIDE") == "SDVOSBC"
    assert radar.set_aside_code("", "") == "NONE"
    direct = radar.tag_synnex("FORTINET FIREWALL APPLIANCES FOR THE CLINIC")
    assert direct["tier"] == "direct" and direct["match"] is True
    assert any(b["channel"] == "td_synnex" for b in direct["brands"])
    shared = radar.tag_synnex("Cisco network switches for the clinic")
    assert shared["tier"] == "shared" and shared["match"] is True
    both = radar.tag_synnex("Fortinet and Cisco network gear")
    assert both["tier"] == "direct"
    assert {b["channel"] for b in both["brands"]} == {"td_synnex", "shared"}
    assert radar.tag_synnex("Install commercial carpet tile")["tier"] == "none"
    assert radar.tag_synnex("")["match"] is False


def test_eastern_today_when_utc_has_rolled(fresh_db):
    assert radar.business_today(NOW) == TODAY
    assert radar.business_today(LATE_UTC) == TODAY
    start, end = radar.resolve_window(TODAY, days=180)
    assert (start, end) == (TODAY, TODAY + timedelta(days=180))
    start, end = radar.resolve_window(TODAY, days=240, start=date(2026, 7, 1), end=date(2026, 8, 1))
    assert (start, end) == (date(2026, 7, 1), date(2026, 8, 1))
    with pytest.raises(radar.RecompeteError):
        radar.resolve_window(TODAY, start=date(2026, 8, 1), end=date(2026, 7, 1))


# ---------------------------------------------------------------- ingest ---

def _bundle():
    """One page that exercises DLA, geography, the window, and a real keeper."""
    keep = _search(
        "36C24726D0042", who="PEACH TECH LLC", amount=45_000, desc="FORTINET FIREWALL APPLIANCES FOR THE CLINIC",
        naics="541512", end=_end(40),
    )
    shared = _search(
        "FA850126P0099", who="ROBINS RESELLER", amount=80_000, desc="Cisco network switches for the clinic",
        agency="Department of the Air Force", sub="Air Force", naics="334111", state="GA", end=_end(20),
    )
    flooring = _search(
        "W911SF26C0010", who="PEACH FLOORS LLC", amount=20_000, desc="Install commercial carpet tile",
        agency="Department of the Army", sub="MICC", naics="238330", state="GA", end=_end(100),
    )
    visn_al = _search(
        "36C24726D0088", who="ALABAMA VISN LLC", amount=30_000, desc="Monitor refresh",
        naics="334118", state="AL", end=_end(55),
    )
    visn_sc = _search(
        "36C24726D0077", who="CAROLINA VISN LLC", amount=12_000, desc="Headset refresh",
        naics="334310", state="SC", end=_end(15),
    )
    al_other = _search(
        "FA850126P0011", who="SHOULD DROP", amount=40_000, desc="Servers",
        agency="Department of the Air Force", sub="Air Force", naics="334111", state="AL", end=_end(30),
    )
    late = _search("75D30126P0008", who="CDC LATE", amount=50_000, naics="541519", end=_end(200))
    dla_av = _search("SPE4A126C0001", who="DLA PARTS", amount=15_000, sub="DLA Aviation",
                     agency="Defense Logistics Agency", desc="Widget", naics="334111")
    dla_w = _search("SPE4A226C0001", who="DLA W", amount=15_000, sub="DLA Weapons Support",
                    agency="Defense Logistics Agency", desc="Bolt", naics="334111")
    dla_t = _search("SPE4A326C0001", who="DLA T", amount=15_000, sub="DLA Troop Support",
                    agency="Defense Logistics Agency", desc="Ration", naics="334111")
    dla_nsn = _search("SPE8E326C0001", who="DLA NSN", amount=18_000, sub="Defense Logistics Agency",
                      agency="Defense Logistics Agency",
                      desc="NSN 5998-01-234-5678 OEM resistor", naics="334111")
    verified_out = _search("70LGLY26F0004", who="TOO BIG AFTER VERIFY", amount=40_000, naics="541511",
                           end=_end(25))
    rows = [keep, shared, flooring, visn_al, visn_sc, al_other, late, dla_av, dla_w, dla_t, dla_nsn, verified_out]
    details = {r["generated_internal_id"]: _detail(r) for r in rows}
    details[shared["generated_internal_id"]] = _detail(
        shared, office="ROBINS AFB CONTRACTING", agency="Department of the Air Force", sub="Air Force", city="WARNER ROBINS")
    details[flooring["generated_internal_id"]] = _detail(
        flooring, office="MICC FORT MOORE", agency="Department of the Army", sub="MICC", city="COLUMBUS",
        set_aside="NONE")
    details[visn_al["generated_internal_id"]] = _detail(
        visn_al, state="AL", city="MONTGOMERY", office="NETWORK CONTRACT OFFICE 7 (36C247)")
    details[visn_sc["generated_internal_id"]] = _detail(
        visn_sc, state="SC", city="CHARLESTON", office="NETWORK CONTRACT OFFICE 7 (36C247)")
    details[verified_out["generated_internal_id"]] = _detail(
        verified_out, amount=200_000, office="FLETC GLYNCO", agency="Department of Homeland Security",
        sub="FLETC", city="BRUNSWICK")
    return rows, details


def test_sync_filters_dla_and_geography_and_does_not_touch_leads(fresh_db, monkeypatch):
    _lead()
    before = _snap()
    rows, details = _bundle()
    fake = FakeUSA(rows, details)
    monkeypatch.setattr(radar, "client", lambda: fake)
    result = radar.sync(days=180, now=NOW, usa=fake)
    assert result["status"] == "ok"
    assert fake.posts[0][0] == "/search/spending_by_award/"
    filters = fake.posts[0][1]["filters"]
    assert filters["award_type_codes"] == ["A", "B", "C", "D"]
    assert filters["naics_codes"] == radar.DEFAULT_NAICS
    assert {loc["state"] for loc in filters["place_of_performance_locations"]} == {"GA", "AL", "SC"}
    assert filters["award_amounts"] == [{"lower_bound": 10000.0, "upper_bound": 150000.0}]
    assert result["fetched_count"] == len(rows)
    assert result["filtered_dla_count"] == 4
    assert result["upserted_count"] == 5   # VA, Robins, Moore, AL VISN, SC VISN
    assert result["window_start"] == TODAY.isoformat()
    assert _snap() == before
    with engine.connect() as conn:
        stored = {r.award_id: r for r in conn.execute(select(recompetes))}
    assert set(stored) == {"36C24726D0042", "FA850126P0099", "W911SF26C0010", "36C24726D0088", "36C24726D0077"}
    va = stored["36C24726D0042"]
    assert va.office_group == "VA_NCO7" and va.lane == "it_hw_av"
    assert va.td_synnex_tier == "direct" and va.td_synnex_match in (True, 1)
    assert "Fortinet" in va.td_synnex_brands or "FORTINET" in va.td_synnex_brands
    assert va.dollar_band == "25k_to_75k" and va.pop_city == "DECATUR" and va.set_aside == "SDVOSBC"
    assert stored["FA850126P0099"].office_group == "ROBINS_AFB"
    assert stored["FA850126P0099"].td_synnex_tier == "shared"
    assert stored["W911SF26C0010"].lane == "flooring_facilities"
    assert stored["W911SF26C0010"].dollar_band == "under_25k"
    assert stored["36C24726D0088"].pop_state == "AL" and stored["36C24726D0088"].office_group == "VA_NCO7"
    # The too-big-after-verify award was fetched (detail) and then dropped.
    assert any(p.endswith("70LGLY26F0004_3600/") or "70LGLY26F0004" in p for p in fake.gets)
    assert not any("SPE4A1" in p for p in fake.gets)
    # A second sync updates in place and does not delete a row the new pull omitted.
    again = FakeUSA([rows[0]], {rows[0]["generated_internal_id"]: details[rows[0]["generated_internal_id"]]})
    second = radar.sync(days=180, now=NOW + timedelta(hours=3), usa=again)
    assert second["status"] == "ok" and second["upserted_count"] == 1
    assert _count(recompetes) == 5
    with engine.connect() as conn:
        va2 = conn.execute(select(recompetes).where(recompetes.c.award_id == "36C24726D0042")).one()
    assert va2.first_seen_at == va.first_seen_at
    assert va2.last_seen_at > va.last_seen_at
    # An empty pull leaves every stored contract in place.
    empty = radar.sync(days=180, now=NOW, usa=FakeUSA([]))
    assert empty["upserted_count"] == 0 and _count(recompetes) == 5
    assert _snap() == before


def test_dry_run_writes_nothing_and_outage_is_recorded(fresh_db):
    rows, details = _bundle()
    dry = radar.sync(days=240, now=NOW, usa=FakeUSA(rows, details), dry_run=True)
    # 240 days also keeps the CDC contract that ends on day 200. 180 does not.
    assert dry["status"] == "dry_run" and dry["upserted_count"] == 6
    assert _count(recompetes) == 0 and _count(recompete_sync_runs) == 0
    failed = radar.sync(days=180, now=NOW, usa=FakeUSA([], fail_post=RuntimeError("USAspending unreachable")))
    assert failed["status"] == "failed" and "USAspending unreachable" in failed["error"]
    assert failed["upserted_count"] == 0 and _count(recompetes) == 0
    assert _count(recompete_sync_runs) == 1
    with engine.connect() as conn:
        run = conn.execute(select(recompete_sync_runs)).one()
    assert run.status == "failed" and run.fetched_count == 0


def test_cli_exit_codes(fresh_db, monkeypatch, capsys):
    rows, details = _bundle()
    monkeypatch.setattr(radar, "client", lambda: FakeUSA(rows, details))
    cli_main(["scan-recompetes", "--start-date", "2026-06-01", "--end-date", "2026-11-28",
              "--min-amount", "10000", "--max-amount", "150000"])
    out = capsys.readouterr().out
    assert '"status": "ok"' in out
    monkeypatch.setattr(radar, "client", lambda: FakeUSA([], fail_post=RuntimeError("down")))
    with pytest.raises(SystemExit) as exc:
        cli_main(["scan-recompetes"])
    assert exc.value.code == 1
    with pytest.raises(SystemExit) as bad:
        cli_main(["scan-recompetes", "--start-date", "2026-08-01", "--end-date", "2026-07-01"])
    assert bad.value.code == 1


def test_ensure_schema_is_additive(fresh_db):
    _lead()
    before = _snap()
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE recompetes"))
        conn.execute(text("DROP TABLE recompete_sync_runs"))
    ensure_schema()
    ensure_schema()
    names = set(inspect(engine).get_table_names())
    assert "recompetes" in names and "recompete_sync_runs" in names
    assert _snap() == before


# ---------------------------------------------------------------- API ---

def _remember(pid, **kw):
    row = _search(pid, **{k: v for k, v in kw.items() if k in {
        "who", "amount", "end", "desc", "agency", "sub", "naics", "state", "uei"}})
    detail_kw = {k: kw[k] for k in ("city", "office", "set_aside") if k in kw}
    rec = radar.normalize(row, _detail(row, **detail_kw))
    if "tier" in kw:
        rec["td_synnex_tier"] = kw["tier"]
        rec["td_synnex_match"] = kw["tier"] in ("direct", "shared")
        rec["td_synnex_brands"] = [{"name": "FORTINET", "display": "Fortinet", "channel": "td_synnex"}] if kw["tier"] == "direct" else []
    radar.remember(rec, now=NOW)


def test_api_filters_summary_and_untrusted_labels(client):
    assert client.get("/api/recompetes").status_code == 401
    assert client.post("/api/recompetes/sync", json={}).status_code == 401
    # Ends are offsets from Atlanta's today so the test does not care what day it runs.
    _remember("36C24726D0042", who="PEACH TECH LLC", amount=45_000, naics="541512", end=_end_from_now(20),
              desc="Fortinet firewall", tier="direct", set_aside="SDVOSBC")
    _remember("FA850126P0099", who="ROBINS RESELLER", amount=80_000, naics="334111", end=_end_from_now(70),
              agency="Department of the Air Force", sub="Air Force", desc="Cisco switches", tier="shared",
              office="ROBINS AFB", set_aside="SBA")
    _remember("W911SF26C0010", who="PEACH FLOORS LLC", amount=20_000, naics="238330", end=_end_from_now(120),
              desc="Carpet tile", tier="none", office="MICC FORT MOORE", set_aside="NONE")
    _remember("FA483026C0003", who="MOODY AV LLC", amount=160_000, naics="334310", end=_end_from_now(200),
              desc="Display wall", tier="none", office="MOODY AFB", set_aside="NONE")

    listed = client.get("/api/recompetes", headers=BOT, params={"window": "180"}).json()
    assert listed["summary"]["total"] == 3   # the 200-day Moody row is outside 180
    assert listed["summary"]["by_window"]["30"] == 1
    assert listed["summary"]["by_window"]["90"] == 2
    assert listed["summary"]["by_window"]["180"] == 3
    assert listed["summary"]["td_synnex_direct_count"] == 1
    assert listed["summary"]["total_obligation"] == 145_000
    assert "items[].description" in listed["untrusted_fields"]
    assert "items[].incumbent_name" in listed["untrusted_fields"]
    assert listed["untrusted_notice"]
    assert listed["items"][0]["award_id"] == "36C24726D0042"
    assert listed["items"][0]["days_to_expiry"] == 20
    assert listed["items"][0]["outreach_window"] == "30d"

    direct = client.get("/api/recompetes", headers=OWNER, params={"td_synnex_direct": "true"}).json()
    assert [i["award_id"] for i in direct["items"]] == ["36C24726D0042"]
    floors = client.get("/api/recompetes", headers=BOT, params={"lane": "flooring_facilities"}).json()
    assert [i["award_id"] for i in floors["items"]] == ["W911SF26C0010"]
    band = client.get("/api/recompetes", headers=BOT, params={"dollar_band": "75k_to_150k"}).json()
    assert [i["award_id"] for i in band["items"]] == ["FA850126P0099"]
    over = client.get("/api/recompetes", headers=BOT, params={"min_amount": 150000}).json()
    assert [i["award_id"] for i in over["items"]] == ["FA483026C0003"]
    office = client.get("/api/recompetes", headers=BOT, params={"office": "36C247"}).json()
    assert [i["award_id"] for i in office["items"]] == ["36C24726D0042"]
    inc = client.get("/api/recompetes", headers=BOT, params={"incumbent": "peach floors"}).json()
    assert [i["award_id"] for i in inc["items"]] == ["W911SF26C0010"]
    found = client.get("/api/recompetes", headers=BOT, params={"q": "541512"}).json()
    assert [i["award_id"] for i in found["items"]] == ["36C24726D0042"]
    sa = client.get("/api/recompetes", headers=BOT, params={"set_aside": "sba"}).json()
    assert [i["award_id"] for i in sa["items"]] == ["FA850126P0099"]
    none_sa = client.get("/api/recompetes", headers=BOT, params={"set_aside": "NONE", "window": "90"}).json()
    assert none_sa["summary"]["total"] == 0 or all(i["set_aside"] == "NONE" for i in none_sa["items"])

    one = client.get("/api/recompetes/36C24726D0042", headers=BOT).json()
    assert one["office_group"] == "VA_NCO7" and one["description"]
    assert "description" in one["untrusted_fields"]
    gid = one["generated_internal_id"]
    assert client.get(f"/api/recompetes/{gid}", headers=OWNER).json()["award_id"] == "36C24726D0042"
    assert client.get("/api/recompetes/DOES-NOT-EXIST", headers=BOT).status_code == 404
    assert client.get("/api/recompetes", headers=BOT, params={"window": "45"}).status_code == 422
    assert client.get("/api/recompetes", headers=BOT, params={"lane": "nope"}).status_code == 422

    # Days-left uses Atlanta's date even after UTC has rolled to the next day.
    late = client.get("/api/recompetes/36C24726D0042", headers=BOT).json()
    assert late["end_date"] == _end_from_now(20)
    assert late["days_to_expiry"] == 20
    # 02:00 UTC the next calendar day is still the evening before in Atlanta.
    from datetime import time
    rolled = datetime.combine(radar.business_today() + timedelta(days=1), time(2, 0), tzinfo=timezone.utc)
    assert radar.business_today(rolled) == radar.business_today()
    shifted = radar.get_recompete("36C24726D0042", now=rolled)
    assert shifted["days_to_expiry"] == 20


def test_sync_endpoint_502_and_status(client, monkeypatch):
    monkeypatch.setattr(radar, "client", lambda: FakeUSA([], fail_post=RuntimeError("USAspending unreachable")))
    resp = client.post("/api/recompetes/sync", headers=OWNER, json={"days": 180})
    assert resp.status_code == 502
    body = resp.json()
    assert body["status"] == "failed" and "USAspending unreachable" in body["error"]
    status = client.get("/api/recompetes/status", headers=BOT).json()
    assert status["latest"]["status"] == "failed"
    assert status["counts"]["stored"] == 0
    rows, details = _bundle()
    monkeypatch.setattr(radar, "client", lambda: FakeUSA(rows, details))
    ok = client.post("/api/recompetes/sync", headers=OWNER, json={
        "start_date": "2026-06-01", "end_date": "2026-11-28",
        "min_amount": 10000, "max_amount": 150000,
    })
    assert ok.status_code == 200 and ok.json()["status"] == "ok"
    assert client.get("/api/recompetes/status", headers=BOT).json()["counts"]["stored"] == 5
    # The lead table is still empty: sync did not invent or remove a notice.
    assert _count(opportunities) == 0


def _open(pid, days, **kw):
    """A search row ending `days` after Atlanta's today, inside the default window."""
    end = (radar.business_today() + timedelta(days=days)).isoformat()
    return _search(pid, end=end, amount=kw.pop("amount", 40_000), **kw)


def test_detail_cap_keeps_the_soonest_contracts(fresh_db, monkeypatch):
    """The search comes back furthest-end first. The cap must not keep those."""
    monkeypatch.setattr(radar, "MAX_DETAILS", 2)
    far_170 = _open("36C24726D0170", 170, who="FAR 170", desc="Monitors")
    far_100 = _open("36C24726D0100", 100, who="FAR 100", desc="Monitors")
    soon_20 = _open("36C24726D0020", 20, who="SOON 20", desc="Monitors")
    soon_10 = _open("36C24726D0010", 10, who="SOON 10", desc="Monitors")
    rows = [far_170, far_100, soon_20, soon_10]   # descending end date, as the API sends them
    details = {r["generated_internal_id"]: _detail(r, office="NETWORK CONTRACT OFFICE 7 (36C247)") for r in rows}
    fake = FakeUSA(rows, details)
    result = radar.sync(days=180, usa=fake)
    assert result["status"] == "ok" and result["upserted_count"] == 2
    assert result["detail"]["truncated_details"] is True
    with engine.connect() as conn:
        stored = {r.award_id for r in conn.execute(select(recompetes.c.award_id))}
    assert stored == {"36C24726D0010", "36C24726D0020"}
    assert "36C24726D0010" in fake.gets[0]
    assert not any("36C24726D0170" in p for p in fake.gets)


def test_va_neighbor_without_piid_prefix_is_checked_after_detail(fresh_db):
    """AL/SC VA awards with a nonstandard PIID still reach the award page."""
    legacy = _open(
        "36C10A26D0009", 40, who="LEGACY VISN LLC", state="AL",
        agency="Department of Veterans Affairs", sub="Veterans Health Administration",
        desc="Clinic laptops",
    )
    other_va = _open(
        "36C10A26D0008", 50, who="BIRMINGHAM VA LLC", state="SC",
        agency="Department of Veterans Affairs", sub="Veterans Health Administration",
        desc="Clinic laptops",
    )
    air = _open(
        "FA850126P0011", 30, who="NOT VISN", state="AL",
        agency="Department of the Air Force", sub="Air Force", desc="Servers",
    )
    rows = [legacy, other_va, air]
    details = {
        legacy["generated_internal_id"]: _detail(
            legacy, state="AL", city="MONTGOMERY", office="NETWORK CONTRACT OFFICE 7 (36C247)",
            agency="Department of Veterans Affairs", sub="Veterans Health Administration"),
        other_va["generated_internal_id"]: _detail(
            other_va, state="SC", city="CHARLESTON", office="BIRMINGHAM VA MEDICAL CENTER",
            agency="Department of Veterans Affairs", sub="Veterans Health Administration"),
        air["generated_internal_id"]: _detail(
            air, state="AL", city="MONTGOMERY", office="ROBINS AFB CONTRACTING",
            agency="Department of the Air Force", sub="Air Force"),
    }
    fake = FakeUSA(rows, details)
    result = radar.sync(days=180, usa=fake)
    assert result["status"] == "ok"
    with engine.connect() as conn:
        stored = {r.award_id: r.office_group for r in conn.execute(select(recompetes))}
    assert stored == {"36C10A26D0009": "VA_NCO7"}
    assert any("36C10A26D0009" in p for p in fake.gets)
    assert any("36C10A26D0008" in p for p in fake.gets)
    assert not any("FA850126P0011" in p for p in fake.gets)


def test_every_detail_failure_is_an_error(client, monkeypatch):
    good = _open("36C24726D0030", 30, who="KEPT LLC", desc="Laptops")
    bad = _open("36C24726D0099", 25, who="DROPPED LLC", desc="Laptops")
    details = {
        good["generated_internal_id"]: _detail(good, office="NETWORK CONTRACT OFFICE 7 (36C247)"),
        bad["generated_internal_id"]: _detail(bad, office="NETWORK CONTRACT OFFICE 7 (36C247)"),
    }

    class Partial(FakeUSA):
        def get(self, path):
            self.gets.append(path)
            if "36C24726D0099" in path:
                raise RuntimeError("award page timed out")
            return self.details[path.rstrip("/").split("/")[-1]]

    partial = radar.sync(days=180, usa=Partial([good, bad], details))
    assert partial["status"] == "ok" and partial["upserted_count"] == 1

    down = FakeUSA([good, bad], details, fail_get=RuntimeError("award page timed out"))
    failed = radar.sync(days=180, usa=down)
    assert failed["status"] == "error"
    assert failed["upserted_count"] == 0
    assert "award page timed out" in failed["error"]
    assert len(down.gets) == 2
    # The contract saved by the partial sync is still there.
    assert _count(recompetes) == 1

    monkeypatch.setattr(radar, "client", lambda: FakeUSA(
        [good], {good["generated_internal_id"]: details[good["generated_internal_id"]]},
        fail_get=RuntimeError("award page timed out")))
    with pytest.raises(SystemExit) as exc:
        cli_main(["scan-recompetes", "--days", "180"])
    assert exc.value.code == 1
    resp = client.post("/api/recompetes/sync", headers=OWNER, json={"days": 180})
    assert resp.status_code == 502
    assert resp.json()["status"] == "error"
