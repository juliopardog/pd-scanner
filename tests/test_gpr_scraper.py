"""GPR bids on the main board: filter, dedupe, score, line card, and no deletions.

Fixtures are the recorded GPR pages in tests/fixtures/gpr. Nothing here calls
the live registry. Deadlines are `now` plus an offset, or a fixed November 2026
clock, so the suite does not depend on today's date.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, insert, select, update

from conftest import BOT_TOKEN
from scanner import gpr, gpr_scraper, notify, scoring
from scanner.config import load_profiles
from scanner.db import (
    engine, feedback, gpr_events, gpr_sync_runs, metadata, notice_linecard_tags, opportunities, scores,
)
from scanner.db import ensure_schema

FIX = Path(__file__).parent / "fixtures" / "gpr"
# Fixed clock, before every fixture's December 2026 due date.
NOW = datetime(2026, 11, 20, 16, 0, tzinfo=timezone.utc)
# One fixed due date so two builds of the same event hash the same.
CLOSING = datetime(2027, 6, 1, 15, 0, tzinfo=timezone.utc)
BITWARDEN = "PE-77023-NONST-2027-000000843"
FIELD_HOUSE = "PE-64452-NONST-2027-000000038"
HYDROVAC = "PE-64452-NONST-2027-000000039"
MILK = "PE-63110-NONST-2027-000000089"
CASHIER = "84300-eRFQ-002123-2027"


@pytest.fixture
def fresh():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    yield


def event(esource, title, *, government="K-12", agency="DeKalb County School District",
          description="", nigp=None, category=None, closing=None):
    return {
        "esource_number": esource,
        "source_id": "gpr20",
        "title": title,
        "agency_name": agency,
        "government_type": government,
        "category_type": category,
        "status": "Open",
        "posting_at": NOW,
        "closing_at": closing if closing is not None else CLOSING,
        "url": gpr.display_url(esource, "gpr20"),
        "description": description,
        "nigp": nigp or [],
        "buyer": {"name": "Pat Buyer", "email": "buyer@agency.example.gov", "phone": "404-555-0100"},
    }


def laptop(esource="PE-100-LAPTOPS"):
    return event(
        esource, "Dell laptops for the media center", government="K-12",
        agency="Fulton County Schools",
        description="Quote 200 Dell laptops and docks for classroom carts.",
        nigp=[{"code": "20453", "description": "Microcomputers, Desktop or Tower"}],
        category="Information Technology")


def carpet(esource="PE-200-CARPET"):
    return event(
        esource, "Carpet and LVT replacement", government="city",
        agency="City of Roswell",
        description="Remove carpet and install luxury vinyl tile in the lobby.",
        nigp=[{"code": "36010", "description": "Carpet"}],
        category="Construction / Public Works")


def av(esource="PE-300-AV"):
    return event(
        esource, "Classroom audio visual system", government="other",
        agency="Board of Regents of the University System of Georgia",
        description="Install projectors and a Crestron audio visual system in three lecture halls.",
        nigp=[{"code": "84020", "description": "Televisions"}],
        category="Goods")


def fixture_events():
    import json
    rows = []
    for name in ("listing_page1.json", "listing_page2.json"):
        rows += json.loads((FIX / name).read_text(encoding="utf-8"))["data"]
    out = []
    for row in rows:
        parsed = gpr.parse_listing_row(row)
        html = (FIX / f"detail_{parsed['esource_number']}.html").read_text(encoding="utf-8")
        out.append(gpr_scraper.merge_event(parsed, gpr.parse_detail(html)))
    return out


def _opp(notice_id=None, sol=None):
    with engine.connect() as conn:
        q = select(opportunities)
        if notice_id:
            q = q.where(opportunities.c.notice_id == notice_id)
        elif sol:
            q = q.where(opportunities.c.solicitation_number == sol)
        row = conn.execute(q).first()
    return None if row is None else dict(row._mapping)


def _gpr_rows():
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(
            select(opportunities).where(opportunities.c.source == "gpr"))]


# ---------------------------------------------------------------- filters ---

def test_notice_id_is_stable_and_prefixed():
    a = gpr_scraper.notice_id_for("pe-77023-nonst-2027-000000843")
    b = gpr_scraper.notice_id_for("PE-77023-NONST-2027-000000843")
    assert a == b
    assert a.startswith("gpr-")
    assert " " not in a and len(a) <= 64
    assert gpr_scraper.normalize_solicitation("  pe-1  ") == "PE-1"


def test_lanes_keep_it_av_and_flooring_and_drop_the_rest():
    profile = load_profiles()["pardo-digital"]
    by_id = {e["esource_number"]: gpr_scraper.lanes_for(e, profile) for e in fixture_events()}
    assert "it_services" in by_id[BITWARDEN]
    assert "flooring" in by_id[FIELD_HOUSE]
    assert by_id[HYDROVAC] == []          # title is on the exclusion list
    assert by_id[MILK] == []
    assert by_id[CASHIER] == []           # building renovation, NIGP 90927, no flooring words
    assert gpr_scraper.naics_for(
        {"nigp": [{"code": "20811"}]}, ["it_services"]) == "541511"
    assert gpr_scraper.naics_for(
        {"nigp": [{"code": "20453"}]}, ["it_hardware"]) == "423430"
    assert gpr_scraper.naics_for(
        {"nigp": [{"code": "20600"}]}, ["it_hardware"]) == "334111"
    assert gpr_scraper.naics_for(
        {"nigp": [{"code": "36010"}]}, ["flooring"]) == "238330"
    assert gpr_scraper.naics_for(
        {"nigp": [{"code": "84020"}]}, ["av"]) == "423430"


def test_federal_flooring_without_a_set_aside_is_rejected_gpr_is_not():
    profile = load_profiles()["pardo-digital"]
    base = {
        "title": "Carpet and LVT replacement", "description": "Install carpet tile.",
        "naics": "238330", "type": "Solicitation", "base_type": "Solicitation",
        "set_aside_code": None, "pop_state": "GA", "pop_country": "USA", "active": "Yes",
        "response_deadline": NOW + timedelta(days=20),
    }
    federal = scoring.score_notice({**base, "source": "bulk_csv"}, profile, NOW)
    state = scoring.score_notice({**base, "source": "gpr"}, profile, NOW)
    assert federal["rejected_by"] == "set_aside"
    assert state["bucket"] == "interested", state["reasons"]
    assert state["track"] == "flooring"
    assert state["resolved_state"] == "GA"
    assert any("Georgia GPR / SLED" in r for r in state["reasons"])


# ------------------------------------------------------------------- ingest ---

def test_sync_scores_tags_and_attributes_georgia(fresh):
    result = gpr_scraper.sync(trigger="cli", events=[laptop(), carpet(), av()], now=NOW)
    assert result["ok"] is True and result["status"] == "ok"
    assert result["created"] == 3 and result["in_scope"] == 3
    assert result["scored"] == 3 and result["tagged"] == 3
    rows = _gpr_rows()
    assert len(rows) == 3
    by_sol = {r["solicitation_number"]: r for r in rows}
    school = by_sol["PE-100-LAPTOPS"]
    assert school["notice_id"].startswith("gpr-")
    assert school["source"] == "gpr" and school["pop_state"] == "GA" and school["pop_country"] == "USA"
    assert school["department"] == "Fulton County Schools"
    assert school["subtier"] == "K-12"
    assert "Georgia Procurement Registry" in school["description"]
    assert school["naics"] == "423430"
    assert school["link"].startswith("https://ssl.doas.state.ga.us/gpr/eventDetails")
    uni = by_sol["PE-300-AV"]
    assert uni["subtier"] == "other"
    assert uni["naics"] == "423430"
    with engine.connect() as conn:
        score = conn.execute(select(scores).where(scores.c.notice_id == school["notice_id"])).one()
        tags = conn.execute(select(notice_linecard_tags).where(
            notice_linecard_tags.c.notice_id == school["notice_id"])).one()
    assert score.bucket == "interested", score.reasons
    assert score.track == "resell_supply"
    assert tags.linecard_match is True
    assert any(v.get("name") == "DELL" for v in tags.matched_vendors)
    city = by_sol["PE-200-CARPET"]
    with engine.connect() as conn:
        carpet_score = conn.execute(select(scores).where(
            scores.c.notice_id == city["notice_id"])).one()
    assert carpet_score.bucket == "interested" and carpet_score.track == "flooring"


def test_second_sync_does_not_duplicate_and_case_does_not_matter(fresh):
    first = gpr_scraper.sync(trigger="cli", events=[laptop("PE-100-LAPTOPS")], now=NOW)
    again = gpr_scraper.sync(trigger="cli", events=[laptop("PE-100-LAPTOPS")], now=NOW)
    other_case = gpr_scraper.sync(trigger="cli", events=[laptop("pe-100-laptops")], now=NOW)
    assert first["created"] == 1
    assert again["created"] == 0 and again["unchanged"] == 1
    # The portal URL keeps the registry's own letter case, so a case change
    # refreshes that link. It still must not create a second lead.
    assert other_case["created"] == 0
    assert len(_gpr_rows()) == 1


def test_same_batch_collapses_on_solicitation_number(fresh):
    result = gpr_scraper.sync(
        trigger="cli", events=[laptop("PE-100-LAPTOPS"), laptop("pe-100-laptops")], now=NOW)
    assert result["created"] == 1
    assert result["updated"] + result["unchanged"] == 1
    assert len(_gpr_rows()) == 1


def test_existing_sam_solicitation_is_left_alone(fresh):
    sol = "PE-100-LAPTOPS"
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(
            notice_id="sam-notice-1", sam_notice_id="sam-notice-1", solicitation_number=sol,
            title="Do not touch", source="bulk_csv", active="Yes", version=1, alert_version=1,
            first_seen_at=NOW, updated_at=NOW))
    result = gpr_scraper.sync(trigger="cli", events=[laptop(sol)], now=NOW)
    assert result["created"] == 0 and result["skipped_existing"] == 1
    assert _gpr_rows() == []
    assert _opp("sam-notice-1")["title"] == "Do not touch"
    assert _opp("sam-notice-1")["source"] == "bulk_csv"


def test_promoted_lead_keeps_its_id_decision_and_score(fresh):
    raw_id = "PE-100-LAPTOPS"
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(
            notice_id=raw_id, sam_notice_id=raw_id, solicitation_number=raw_id,
            title="Old title", source="gpr", active="Yes", version=3, alert_version=2,
            pop_state="GA", first_seen_at=NOW, updated_at=NOW))
        conn.execute(insert(scores).values(
            notice_id=raw_id, profile_id="pardo-digital", score=12.3, bucket="maybe",
            notice_version=3, profile_hash="locked", scored_at=NOW, reasons=["kept"], flags=[]))
        conn.execute(insert(feedback).values(
            notice_id=raw_id, profile_id="pardo-digital", label="no_bid", author="julio",
            note="pass this one", created_at=NOW))
    changed = laptop(raw_id)
    changed["title"] = "Dell laptops refreshed from the registry"
    result = gpr_scraper.sync(trigger="cli", events=[changed], now=NOW)
    assert result["created"] == 0 and result["updated"] == 1
    rows = _gpr_rows()
    assert len(rows) == 1 and rows[0]["notice_id"] == raw_id
    assert rows[0]["title"] == "Dell laptops refreshed from the registry"
    assert rows[0]["version"] == 3 and rows[0]["alert_version"] == 2
    assert rows[0]["active"] == "Yes"
    with engine.connect() as conn:
        score = conn.execute(select(scores).where(scores.c.notice_id == raw_id)).one()
        note = conn.execute(select(feedback).where(feedback.c.notice_id == raw_id)).one()
    assert score.score == 12.3 and score.bucket == "maybe"
    assert note.label == "no_bid" and note.note == "pass this one"


def test_a_later_sync_does_not_remove_a_lead_that_dropped_off_the_list(fresh):
    gpr_scraper.sync(trigger="cli", events=[laptop(), carpet()], now=NOW)
    gpr_scraper.sync(trigger="cli", events=[laptop()], now=NOW)
    sols = {r["solicitation_number"] for r in _gpr_rows()}
    assert sols == {"PE-100-LAPTOPS", "PE-200-CARPET"}


def test_full_rescore_refreshes_gpr_leads_and_keeps_them(fresh):
    """Dec 22: a rescore now refreshes a GPR lead's score (it used to be scored
    once, ever), and still keeps the lead, its text and its label."""
    gpr_scraper.sync(trigger="cli", events=[laptop()], now=NOW)
    row = _gpr_rows()[0]
    with engine.begin() as conn:
        conn.execute(update(scores).where(scores.c.notice_id == row["notice_id"]).values(
            score=12.3, bucket="maybe"))
        conn.execute(insert(feedback).values(
            notice_id=row["notice_id"], profile_id="pardo-digital", label="bid",
            author="julio", created_at=NOW))
    scoring.score_all(load_profiles(), rescore=True)
    kept = _opp(row["notice_id"])
    assert kept["source"] == "gpr" and kept["title"] == row["title"]
    with engine.connect() as conn:
        score = conn.execute(select(scores).where(scores.c.notice_id == row["notice_id"])).one()
        label = conn.execute(select(feedback.c.label).where(
            feedback.c.notice_id == row["notice_id"])).scalar()
    assert score.score != 12.3 and score.bucket != "not_useful"
    assert label == "bid"


def test_fixture_it_bid_is_on_the_board_with_a_line_card_badge(fresh):
    events = fixture_events()
    result = gpr_scraper.sync(trigger="cli", events=events, now=NOW)
    sols = {r["solicitation_number"] for r in _gpr_rows()}
    assert BITWARDEN in sols and FIELD_HOUSE in sols
    assert HYDROVAC not in sols and MILK not in sols and CASHIER not in sols
    assert result["created"] == 2
    bit = next(r for r in _gpr_rows() if r["solicitation_number"] == BITWARDEN)
    assert bit["source"] == "gpr" and bit["pop_state"] == "GA"
    assert bit["naics"] == "541511"
    assert "gwinnett" in bit["department"].casefold()
    with engine.connect() as conn:
        score = conn.execute(select(scores).where(scores.c.notice_id == bit["notice_id"])).one()
        tags = conn.execute(select(notice_linecard_tags).where(
            notice_linecard_tags.c.notice_id == bit["notice_id"])).one()
    assert score.bucket in ("interested", "maybe"), score.reasons
    assert tags.linecard_match is True
    assert any(v.get("name") == "BITWARDEN" for v in tags.matched_vendors)


def test_portal_outage_records_failure_and_keeps_leads(fresh, monkeypatch):
    gpr_scraper.sync(trigger="cli", events=[laptop()], now=NOW)
    before = len(_gpr_rows())

    def down(*_a, **_k):
        raise gpr.GprError("portal down")

    monkeypatch.setattr(gpr_scraper, "fetch_open", down)
    result = gpr_scraper.sync(trigger="cli", now=NOW)
    assert result["ok"] is False and result["status"] == "failed"
    assert "portal down" in result["error"]
    assert len(_gpr_rows()) == before
    with engine.connect() as conn:
        run = conn.execute(select(gpr_sync_runs).order_by(gpr_sync_runs.c.id.desc())).first()
    assert run.status == "failed"


def test_fetch_open_keeps_a_bad_detail_and_refuses_an_empty_search():
    good = {"esourceNumber": "PE-1-OK", "title": "Dell laptops", "sourceId": "gpr20",
            "agencyName": "City of Roswell", "governmentType": "city", "status": "Open"}
    bad = {"esourceNumber": "PE-2-BAD", "title": "More laptops", "sourceId": "gpr20",
           "agencyName": "City of Roswell", "governmentType": "city", "status": "Open"}
    html = (FIX / f"detail_{BITWARDEN}.html").read_text(encoding="utf-8")

    class Client:
        def list_open(self):
            return [good, bad], {"records_total": 2, "unique": 2, "pages": 1}

        def detail(self, esource, _source):
            if esource == "PE-2-BAD":
                raise gpr.GprError("empty page")
            return html

    events, info = gpr_scraper.fetch_open(client=Client())
    assert info["detail_error_count"] == 1
    assert {e["esource_number"] for e in events} == {"PE-1-OK", "PE-2-BAD"}
    assert any(e["nigp"] for e in events if e["esource_number"] == "PE-1-OK")

    class Empty:
        def list_open(self):
            return [], {"records_total": 0, "unique": 0, "pages": 1}

    with pytest.raises(gpr.GprError):
        gpr_scraper.fetch_open(client=Empty())


def test_stored_events_ingest_without_the_network(fresh):
    row = carpet()
    with engine.begin() as conn:
        conn.execute(insert(gpr_events).values(
            esource_number=row["esource_number"], title=row["title"], agency_name=row["agency_name"],
            government_type=row["government_type"], category_type=row["category_type"],
            status="Open", closing_at=row["closing_at"], url=row["url"],
            description=row["description"], nigp=row["nigp"]))
    result = gpr_scraper.sync(trigger="worker", fetch=False, now=NOW)
    assert result["ok"] is True and result["created"] == 1
    assert result["listing"]["source"] == "database"
    assert len(_gpr_rows()) == 1


def test_sync_run_table_is_added_without_rewriting_leads(fresh):
    gpr_scraper.sync(trigger="cli", events=[laptop()], now=NOW)
    gpr_sync_runs.drop(engine)
    ensure_schema()
    assert "gpr_sync_runs" in inspect(engine).get_table_names()
    assert len(_gpr_rows()) == 1
    assert _gpr_rows()[0]["title"].startswith("Dell laptops")


def test_gpr_leads_are_not_announced_as_sam_matches(fresh):
    gpr_scraper.sync(trigger="cli", events=[laptop()], now=NOW)
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(
            notice_id="sam-1", sam_notice_id="sam-1", title="SAM laptops", source="api",
            active="Yes", version=1, alert_version=1, solicitation_number="SAM-1",
            first_seen_at=NOW, updated_at=NOW))
        conn.execute(insert(scores).values(
            notice_id="sam-1", profile_id="pardo-digital", score=80, bucket="interested",
            notice_version=1, profile_hash="x", scored_at=NOW, reasons=[], flags=[]))
        pending = notify._pending(conn, "pardo-digital", "email", ("interested",), 0)
    assert [r["notice_id"] for r in pending] == ["sam-1"]


def test_dry_run_writes_nothing(fresh):
    result = gpr_scraper.sync(trigger="cli", events=[laptop(), carpet()], now=NOW, dry_run=True)
    assert result["created"] == 2 and result["ok"] is True
    assert _gpr_rows() == []
    with engine.connect() as conn:
        assert conn.execute(select(gpr_sync_runs)).first() is None


# --------------------------------------------------------------------- CLI / API

def test_cli_scan_gpr(fresh, monkeypatch, capsys):
    monkeypatch.setattr(gpr_scraper, "fetch_open", lambda *a, **k: ([laptop()], {"records_total": 1, "unique": 1, "pages": 1}))
    from scanner.cli import main
    main(["scan-gpr"])
    out = capsys.readouterr().out
    assert '"status": "ok"' in out
    assert len(_gpr_rows()) == 1

    def down(*_a, **_k):
        raise gpr.GprError("timeout")

    monkeypatch.setattr(gpr_scraper, "fetch_open", down)
    with pytest.raises(SystemExit) as raised:
        main(["scan-gpr"])
    assert raised.value.code == 1
    assert len(_gpr_rows()) == 1


def test_api_sync_requires_auth_and_reports_status(fresh, monkeypatch):
    monkeypatch.setattr(
        gpr_scraper, "fetch_open",
        lambda *a, **k: ([av()], {"records_total": 1, "unique": 1, "pages": 1}))
    from scanner import api as api_mod
    headers = {"Authorization": f"Bearer {BOT_TOKEN}"}
    with TestClient(api_mod.app, base_url="https://testserver") as client:
        assert client.post("/api/gpr/sync").status_code == 401
        assert client.get("/api/gpr/status").status_code == 401
        ok = client.post("/api/gpr/sync", headers=headers)
        assert ok.status_code == 200, ok.text
        body = ok.json()
        assert body["created"] == 1 and body["status"] == "ok"
        status = client.get("/api/gpr/status", headers=headers)
        assert status.status_code == 200
        last = status.json()["last_run"]
        assert last["status"] == "ok" and last["created"] == 1 and last["trigger"] == "api"
    assert len(_gpr_rows()) == 1
    assert _gpr_rows()[0]["pop_state"] == "GA"


def test_api_portal_outage_is_a_502_and_keeps_the_lead(fresh, monkeypatch):
    gpr_scraper.sync(trigger="cli", events=[laptop()], now=NOW)

    def down(*_a, **_k):
        raise gpr.GprError("down")

    monkeypatch.setattr(gpr_scraper, "fetch_open", down)
    from scanner import api as api_mod
    with TestClient(api_mod.app, base_url="https://testserver") as client:
        res = client.post("/api/gpr/sync", headers={"Authorization": f"Bearer {BOT_TOKEN}"})
    assert res.status_code == 502
    assert res.json()["status"] == "failed"
    assert len(_gpr_rows()) == 1


def test_worker_ingests_after_a_successful_check_and_survives_an_outage(monkeypatch):
    from scanner import gpr_run, scheduler
    calls = []
    monkeypatch.setattr(gpr_run, "due", lambda *a, **k: True)
    monkeypatch.setattr(gpr_run, "run", lambda **k: {
        "open_events": 2, "new": 1, "dropped": 0, "open_fit": 1, "report": {}})
    monkeypatch.setattr(gpr_scraper, "sync", lambda **k: calls.append(k) or {"status": "ok", "in_scope": 1,
                         "created": 1, "updated": 0, "scored": 1, "tagged": 1})
    scheduler.gpr_tick()
    assert calls and calls[0]["trigger"] == "worker" and calls[0]["fetch"] is False

    calls.clear()

    def down(**_k):
        raise gpr.GprError("down")

    monkeypatch.setattr(gpr_run, "run", down)
    scheduler.gpr_tick()  # must not raise, and must not ingest on a failed check
    assert calls == []

    monkeypatch.setattr(gpr_run, "due", lambda *a, **k: False)
    monkeypatch.setattr(gpr_run, "run", lambda **k: {"open_events": 0})
    scheduler.gpr_tick()
    assert calls == []


def test_promote_and_board_ingest_are_one_lead(fresh):
    from scanner.leads import promote_gpr
    es = "PE-100-LAPTOPS"
    gpr_scraper.sync(trigger="cli", events=[laptop(es)], now=NOW)
    board_id = _gpr_rows()[0]["notice_id"]
    with engine.begin() as conn:
        conn.execute(insert(gpr_events).values(
            esource_number=es, title="Dell laptops for the media center",
            agency_name="Fulton County Schools", fit_points=40))
        conn.execute(insert(feedback).values(
            notice_id=board_id, profile_id="pardo-digital", label="bid",
            author="julio", created_at=NOW))
    promoted = promote_gpr(es)
    assert board_id.startswith("gpr-") and board_id != es
    assert promoted["created"] is False and promoted["notice_id"] == board_id
    assert len(_gpr_rows()) == 1
    with engine.connect() as conn:
        assert conn.execute(select(feedback.c.notice_id).where(feedback.c.label == "bid")).scalar() == board_id


def test_failed_detail_does_not_wipe_a_saved_lead(fresh):
    full = laptop()
    gpr_scraper.sync(trigger="cli", events=[full], now=NOW)
    saved = _gpr_rows()[0]
    with engine.begin() as conn:
        conn.execute(update(scores).where(scores.c.notice_id == saved["notice_id"]).values(
            score=12.3, bucket="maybe"))
    thin = dict(full)
    thin.update(description="", nigp=[], buyer={}, detail_incomplete=True)
    result = gpr_scraper.sync(trigger="cli", events=[thin], now=NOW)
    kept = _opp(saved["notice_id"])
    assert result["updated"] == 0 and result["detail_kept"] == 1 and result["scored"] == 0
    assert kept["description"] == saved["description"]
    assert kept["naics"] == saved["naics"]
    assert kept["contact_email"] == saved["contact_email"]
    with engine.connect() as conn:
        score = conn.execute(select(scores.c.score, scores.c.bucket).where(
            scores.c.notice_id == saved["notice_id"])).one()
    assert score.score == 12.3 and score.bucket == "maybe"
