"""Contract work record: GET/PATCH /opportunities/{id}/work-record and GET /work-records.

Clock-safe: every time is utcnow() plus an offset, and the expected Eastern-time
values are computed with zoneinfo from the same instant.
"""
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, inspect, select

from conftest import BOT_TOKEN, OWNER_TOKEN, TEST_PASSWORD
from scanner import api as api_mod
from scanner import merge
from scanner.db import (
    api_credentials, bid_briefs, contract_work_record_history, contract_work_records, document_gates, engine,
    ensure_schema, feedback, metadata, notice_aliases, notice_deadlines, notice_watch, opportunities, utcnow,
)

ORIGIN = "https://testserver"
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
OWNER = {"Authorization": f"Bearer {OWNER_TOKEN}"}
ET = ZoneInfo("America/New_York")


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    api_mod.limiter.reset("testclient")
    yield


@pytest.fixture
def client():
    with TestClient(api_mod.app, base_url=ORIGIN) as c:
        yield c


def at_hour(days: int, hour_utc: int = 19):
    """A whole-minute instant `days` from now (UTC), clock-safe."""
    return (utcnow() + timedelta(days=days)).replace(hour=hour_utc, minute=0, second=0, microsecond=0)


def add_notice(nid="N1", **kw):
    now = utcnow()
    row = {"notice_id": nid, "sam_notice_id": nid, "solicitation_number": f"SOL-{nid}",
           "title": "Laptops for the VA", "department": "VETERANS AFFAIRS, DEPARTMENT OF",
           "subtier": "VETERANS AFFAIRS, DEPARTMENT OF", "office": "NETWORK CONTRACT OFFICE 7",
           "posted_at": now - timedelta(days=1), "type": "Solicitation", "base_type": "Solicitation",
           "set_aside_code": "SDVOSBC", "set_aside": "Service-Disabled Veteran-Owned Small Business (SDVOSB) Set-Aside",
           "response_deadline": at_hour(20), "naics": "334111", "active": "Yes", "source": "bulk_csv",
           "first_seen_at": now - timedelta(days=1), "updated_at": now - timedelta(hours=2), "version": 1}
    row.update(kw)
    with engine.begin() as c:
        c.execute(insert(opportunities).values(**row))
    return row


def counts():
    with engine.connect() as c:
        return {t.name: c.execute(select(func.count()).select_from(t)).scalar()
                for t in (notice_deadlines, bid_briefs, contract_work_records, contract_work_record_history,
                          feedback, notice_watch, api_credentials)}


def test_tables_created_on_fresh_db():
    for t in (contract_work_records, contract_work_record_history):
        with engine.begin() as c:
            t.drop(c)
    ensure_schema()
    have = set(inspect(engine).get_table_names())
    assert {"contract_work_records", "contract_work_record_history"} <= have
    cols = {c["name"] for c in inspect(engine).get_columns("contract_work_records")}
    assert {"notice_id", "submission_method", "submission_detail", "team_owner", "drafted", "done", "blocking",
            "next_step", "requirements", "updated_by", "created_at", "updated_at"} <= cols
    ensure_schema()                     # safe to run again


def test_auth_required(client):
    add_notice()
    assert client.get("/opportunities/N1/work-record").status_code == 401
    assert client.patch("/opportunities/N1/work-record", json={"done": "x"}).status_code == 401
    assert client.get("/work-records").status_code == 401
    assert client.get("/opportunities/N1/work-record",
                      headers={"Authorization": "Bearer nope"}).status_code == 401


def test_patch_then_get_round_trip_and_signed(client):
    add_notice()
    r = client.patch("/opportunities/N1/work-record", headers=BOT, json={
        "submission_method": "portal", "submission_detail": "PIEE Solicitation Module",
        "requirements": "1. 40 laptops\n2. TAA compliant\n" + "x" * 15000,
        "team_owner": "bid-writer", "drafted": "Tech volume v1", "done": "Quote from TD SYNNEX",
        "blocking": "Need OEM letter", "next_step": "Ask Dell for authorization letter"})
    assert r.status_code == 200, r.text
    assert sorted(r.json()["changed"]) == sorted(["submission_method", "submission_detail", "requirements",
                                                  "team_owner", "drafted", "done", "blocking", "next_step"])
    g = client.get("/opportunities/N1/work-record", headers=OWNER).json()
    assert g["solicitation_number"] == "SOL-N1"
    assert g["agency"] == ("VETERANS AFFAIRS, DEPARTMENT OF / VETERANS AFFAIRS, DEPARTMENT OF / "
                           "NETWORK CONTRACT OFFICE 7")
    assert g["set_aside"].startswith("Service-Disabled")
    assert g["submission_method"] == "portal"
    assert g["submission_detail"] == "PIEE Solicitation Module"
    assert g["requirements"].startswith("1. 40 laptops") and len(g["requirements"]) > 15000
    assert g["team_owner"] == "bid-writer" and g["next_step"].startswith("Ask Dell")
    assert g["updated_by"] == "grok-test" and g["updated_at"]
    assert g["missing"] == ["qa_deadline"]


def test_dashboard_session_can_read_and_write(client):
    add_notice()
    assert client.post("/auth/login", json={"password": TEST_PASSWORD}, headers={"Origin": ORIGIN}).status_code == 200
    r = client.patch("/opportunities/N1/work-record", json={"team_owner": "Julio"}, headers={"Origin": ORIGIN})
    assert r.status_code == 200, r.text
    assert client.get("/opportunities/N1/work-record").json()["team_owner"] == "Julio"


def test_set_aside_falls_back_to_code(client):
    add_notice(set_aside=None)
    assert client.get("/opportunities/N1/work-record", headers=BOT).json()["set_aside"] == "SDVOSBC"


def test_partial_update_keeps_other_fields_and_history(client):
    add_notice()
    client.patch("/opportunities/N1/work-record", headers=BOT,
                 json={"drafted": "Cover letter", "blocking": "Waiting on quote"})
    r = client.patch("/opportunities/N1/work-record", headers=OWNER, json={"blocking": "Nothing now"})
    assert r.json()["changed"] == ["blocking"]
    g = client.get("/opportunities/N1/work-record", headers=BOT).json()
    assert g["drafted"] == "Cover letter" and g["blocking"] == "Nothing now" and g["updated_by"] == "julio"
    # explicit null clears; history keeps the old text
    client.patch("/opportunities/N1/work-record", headers=BOT, json={"drafted": None})
    g = client.get("/opportunities/N1/work-record?history_limit=50", headers=BOT).json()
    assert g["drafted"] is None and "drafted" in g["missing"] and g["blocking"] == "Nothing now"
    with engine.connect() as c:
        rows = [dict(r._mapping) for r in c.execute(select(contract_work_record_history)
                                                     .order_by(contract_work_record_history.c.id))]
    trail = [(r["field"], r["old_value"], r["new_value"], r["changed_by"]) for r in rows]
    assert trail == [("drafted", None, "Cover letter", "grok-test"),
                     ("blocking", None, "Waiting on quote", "grok-test"),
                     ("blocking", "Waiting on quote", "Nothing now", "julio"),
                     ("drafted", "Cover letter", None, "grok-test")]
    assert [h["field"] for h in g["history"]][:1] == ["drafted"]
    # same value again: nothing changes, no new history
    before = counts()["contract_work_record_history"]
    assert client.patch("/opportunities/N1/work-record", headers=BOT,
                        json={"blocking": "Nothing now"}).json()["changed"] == []
    assert counts()["contract_work_record_history"] == before


@pytest.mark.parametrize("field", ["solicitation_number", "agency", "set_aside", "due_at", "status",
                                   "label", "due_override", "qa_deadline_at", "updated_by", "whatever"])
def test_unknown_and_lead_fields_rejected(client, field):
    add_notice()
    r = client.patch("/opportunities/N1/work-record", headers=BOT, json={field: "x", "done": "y"})
    assert r.status_code == 422
    assert "not editable here" in r.text and field in r.text
    assert counts()["contract_work_records"] == 0


def test_length_limits(client):
    add_notice()
    assert client.patch("/opportunities/N1/work-record", headers=BOT,
                        json={"team_owner": "x" * 121}).status_code == 422
    assert client.patch("/opportunities/N1/work-record", headers=BOT,
                        json={"submission_detail": "x" * 1001}).status_code == 422
    assert client.patch("/opportunities/N1/work-record", headers=BOT,
                        json={"next_step": "x" * 4001}).status_code == 422
    assert client.patch("/opportunities/N1/work-record", headers=BOT,
                        json={"requirements": "x" * 20001}).status_code == 422
    assert client.patch("/opportunities/N1/work-record", headers=BOT,
                        json={"requirements": "x" * 20000}).status_code == 200


def test_long_team_owner_says_what_to_send(client):
    add_notice()
    r = client.patch("/opportunities/N1/work-record", headers=BOT, json={"team_owner": "x" * 121})
    assert r.status_code == 422 and "one owner name" in r.text and "next_step" in r.text
    assert counts()["contract_work_records"] == 0
    assert client.patch("/opportunities/N1/work-record", headers=BOT,
                        json={"team_owner": "x" * 120}).status_code == 200


@pytest.mark.parametrize("owner", ["Bid Writer (drafts); Partner Finder (quotes)", "bid-writer, partner-finder",
                                   "bid-writer/partner-finder", "bid-writer + partner-finder",
                                   "Bid Writer AND BidSculper", "Bid Writer & BidSculper"])
def test_compound_team_owner_warns(client, owner):
    add_notice()
    r = client.patch("/opportunities/N1/work-record", headers=BOT, json={"team_owner": owner})
    assert r.status_code == 200, r.text
    assert r.json()["team_owner"] == owner and "more than one owner" in r.json()["team_owner_warning"]
    g = client.get("/opportunities/N1/work-record", headers=BOT).json()
    assert g["team_owner_warning"] == r.json()["team_owner_warning"]
    assert "team_owner" not in g["missing"]


@pytest.mark.parametrize("owner", ["bid-writer", "Bid Writer", "Sandy", None])
def test_single_team_owner_has_no_warning(client, owner):
    add_notice()
    r = client.patch("/opportunities/N1/work-record", headers=BOT, json={"team_owner": owner})
    assert r.status_code == 200 and r.json()["team_owner_warning"] is None
    g = client.get("/opportunities/N1/work-record", headers=BOT).json()
    assert g["team_owner_warning"] is None and "team_owner_warning" not in g["missing"]


def test_list_items_carry_team_owner_warning(client):
    for nid, owner in (("N1", "bid-writer"), ("N2", "bid-writer; partner-finder")):
        add_notice(nid)
        assert client.post(f"/opportunities/{nid}/status", headers=OWNER, json={"status": "bid"}).status_code == 201
        client.patch(f"/opportunities/{nid}/work-record", headers=BOT, json={"team_owner": owner})
    items = {i["notice_id"]: i for i in client.get("/work-records", headers=BOT).json()["items"]}
    assert items["N1"]["team_owner_warning"] is None and items["N2"]["team_owner_warning"]


@pytest.mark.parametrize("sent,stored", [("portal", "portal"), ("Email", "email"), ("hard copy", "hard_copy"),
                                         ("Hard-Copy", "hard_copy"), ("hard_copy", "hard_copy"),
                                         ("hardcopy", "hard_copy")])
def test_submission_method_normalized(client, sent, stored):
    add_notice()
    r = client.patch("/opportunities/N1/work-record", headers=BOT, json={"submission_method": sent})
    assert r.status_code == 200, r.text
    assert r.json()["submission_method"] == stored


def test_submission_method_bad_value(client):
    add_notice()
    r = client.patch("/opportunities/N1/work-record", headers=BOT, json={"submission_method": "fax"})
    assert r.status_code == 422 and "portal, email or hard_copy" in r.text


def test_get_writes_nothing(client):
    due = at_hour(10)
    add_notice(response_deadline=due)
    with engine.begin() as c:
        c.execute(insert(notice_watch).values(notice_id="N1", snapshot={"response_deadline": at_hour(12).isoformat()},
                                              last_ok_at=utcnow(), amendment_number=2))
        c.execute(insert(document_gates).values(notice_id="N1", questions_deadline=at_hour(3)))
    client.get("/whoami", headers=BOT)          # let the token's first-use bookkeeping happen first
    with engine.connect() as c:
        touched = c.execute(select(api_credentials.c.last_used_at)).all()
    before = counts()
    for _ in range(2):
        assert client.get("/opportunities/N1/work-record", headers=BOT).status_code == 200
        assert client.get("/work-records", headers=OWNER).status_code == 200
    assert counts() == before
    assert before["notice_deadlines"] == 0 and before["bid_briefs"] == 0
    with engine.connect() as c:
        assert c.execute(select(api_credentials.c.last_used_at)).all() == touched


def test_due_et_from_stored_deadline(client):
    due = at_hour(15, 19)
    add_notice(response_deadline=due)
    g = client.get("/opportunities/N1/work-record", headers=BOT).json()
    e = due.astimezone(ET)
    assert g["due_et"] == e.isoformat()
    assert g["due_et"].endswith(("-05:00", "-04:00"))
    assert g["due_source"] == "sam"
    hour = e.strftime("%I").lstrip("0")
    assert g["due_et_display"] == f"{e:%a %b} {e.day}, {e.year} {hour}:00 {e:%p} ET"
    assert g["due_at"].startswith(due.strftime("%Y-%m-%dT%H:%M"))


def test_due_prefers_watcher_snapshot(client):
    stored, amended = at_hour(10), at_hour(14, 18)
    add_notice(response_deadline=stored, updated_at=utcnow() - timedelta(hours=5))
    with engine.begin() as c:
        c.execute(insert(notice_watch).values(notice_id="N1", snapshot={"response_deadline": amended.isoformat()},
                                              last_ok_at=utcnow() - timedelta(hours=1), amendment_number=3))
    g = client.get("/opportunities/N1/work-record", headers=BOT).json()
    assert g["due_source"] == "watch" and g["amendment_number"] == 3
    assert g["due_et"] == amended.astimezone(ET).isoformat()


def test_due_ignores_snapshot_older_than_lead_update(client):
    stored, old = at_hour(10), at_hour(14)
    add_notice(response_deadline=stored, updated_at=utcnow())
    with engine.begin() as c:
        c.execute(insert(notice_watch).values(notice_id="N1", snapshot={"response_deadline": old.isoformat()},
                                              last_ok_at=utcnow() - timedelta(days=1)))
    g = client.get("/opportunities/N1/work-record", headers=BOT).json()
    assert g["due_source"] == "sam" and g["due_et"] == stored.astimezone(ET).isoformat()


def test_manual_deadline_wins(client):
    stored, amended, manual = at_hour(10), at_hour(14), at_hour(16, 17)
    add_notice(response_deadline=stored, updated_at=utcnow() - timedelta(hours=5))
    with engine.begin() as c:
        c.execute(insert(notice_watch).values(notice_id="N1", snapshot={"response_deadline": amended.isoformat()},
                                              last_ok_at=utcnow(), manual_deadline=manual, manual_by="julio",
                                              manual_amendment_number=4))
    g = client.get("/opportunities/N1/work-record", headers=BOT).json()
    assert g["due_source"] == "manual" and g["amendment_number"] == 4
    assert g["due_et"] == manual.astimezone(ET).isoformat()


def test_active_manual_due_row_wins(client):
    stored, manual = at_hour(10), at_hour(11, 20)
    add_notice(response_deadline=stored)
    with engine.begin() as c:
        c.execute(insert(notice_deadlines).values(notice_id="N1", kind="DUE", slot="", at=manual, source="manual",
                                                  active=True, status="active", version=1))
    g = client.get("/opportunities/N1/work-record", headers=BOT).json()
    assert g["due_source"] == "manual" and g["due_et"] == manual.astimezone(ET).isoformat()


def test_qa_deadline_from_ladder_then_gate(client):
    add_notice()
    gate_q, ladder_q = at_hour(4, 21), at_hour(5, 16)
    with engine.begin() as c:
        c.execute(insert(document_gates).values(notice_id="N1", questions_deadline=gate_q))
    g = client.get("/opportunities/N1/work-record", headers=BOT).json()
    assert g["qa_deadline_et"] == gate_q.astimezone(ET).isoformat() and g["qa_deadline_et_display"].endswith(" ET")
    assert "qa_deadline" not in g["missing"]
    with engine.begin() as c:
        c.execute(insert(notice_deadlines).values(notice_id="N1", kind="QUESTIONS", slot="", at=ladder_q,
                                                  source="manual", active=True, status="active", version=1))
    g = client.get("/opportunities/N1/work-record", headers=BOT).json()
    assert g["qa_deadline_et"] == ladder_q.astimezone(ET).isoformat()


def test_missing_lists_empty_fields(client):
    add_notice(solicitation_number=None, response_deadline=None, set_aside=None, set_aside_code=None)
    g = client.get("/opportunities/N1/work-record", headers=BOT).json()
    assert g["missing"] == ["solicitation_number", "due", "submission_method", "set_aside", "qa_deadline",
                            "requirements", "team_owner", "drafted", "done", "blocking", "next_step"]
    assert g["due_at"] is None and g["due_et"] is None and g["qa_deadline_at"] is None
    assert g["updated_by"] is None


def test_unknown_notice_404(client):
    assert client.get("/opportunities/NOPE/work-record", headers=BOT).status_code == 404
    assert client.patch("/opportunities/NOPE/work-record", headers=BOT, json={"done": "x"}).status_code == 404


def test_alias_resolves_to_canonical(client):
    add_notice("N1")
    with engine.begin() as c:
        c.execute(insert(notice_aliases).values(sam_notice_id="AMEND-2", notice_id="N1"))
    r = client.patch("/opportunities/AMEND-2/work-record", headers=BOT, json={"next_step": "Read amendment 2"})
    assert r.status_code == 200 and r.json()["notice_id"] == "N1"
    assert client.get("/opportunities/N1/work-record", headers=BOT).json()["next_step"] == "Read amendment 2"


def test_patch_touches_nothing_else(client):
    add_notice()
    before = counts()
    client.patch("/opportunities/N1/work-record", headers=BOT, json={"done": "Registered in portal"})
    after = counts()
    for t in ("notice_deadlines", "bid_briefs", "feedback", "notice_watch"):
        assert after[t] == before[t]


def test_list_bid_and_research_leads(client):
    add_notice("N1", response_deadline=at_hour(9))
    add_notice("N2", response_deadline=at_hour(3))
    add_notice("N3")
    add_notice("N4")
    for nid, label in (("N1", "bid"), ("N2", "research"), ("N3", "no_bid")):
        assert client.post(f"/opportunities/{nid}/status", headers=OWNER,
                           json={"status": label}).status_code == 201
    client.patch("/opportunities/N1/work-record", headers=BOT, json={"team_owner": "bid-writer"})
    client.patch("/opportunities/N4/work-record", headers=BOT, json={"team_owner": "nobody"})
    r = client.get("/work-records", headers=BOT).json()
    assert [(i["notice_id"], i["label"]) for i in r["items"]] == [("N2", "research"), ("N1", "bid")]
    assert r["items"][1]["team_owner"] == "bid-writer" and "team_owner" in r["items"][0]["missing"]
    assert len(r["fields"]) == 12


def test_merge_keeps_duplicate_work(client):
    add_notice("N1")
    add_notice("N2")
    client.patch("/opportunities/N1/work-record", headers=BOT, json={"team_owner": "bid-writer", "done": "A"})
    client.patch("/opportunities/N2/work-record", headers=BOT, json={"done": "B", "blocking": "OEM letter"})
    with engine.begin() as c:
        merge._repoint(c, "N2", "N1")
    with engine.connect() as c:
        rows = {r.notice_id: dict(r._mapping) for r in c.execute(select(contract_work_records))}
        hist = [dict(r._mapping) for r in c.execute(select(contract_work_record_history)
                                                    .where(contract_work_record_history.c.changed_by == "merge"))]
        left = c.execute(select(func.count()).select_from(contract_work_record_history)
                         .where(contract_work_record_history.c.notice_id == "N2")).scalar()
    assert set(rows) == {"N1"}
    assert rows["N1"]["done"] == "A" and rows["N1"]["blocking"] == "OEM letter"
    assert {(h["field"], h["old_value"]) for h in hist} == {("done", "B"), ("blocking", "OEM letter")}
    assert left == 0


def test_two_bots_starting_one_record_at_once(client, monkeypatch):
    """Dec 26: the other bot's first write lands between this one's read and its insert.
    The insert hits the primary key, and the write is retried as an update, not a 500."""
    from scanner import work_record
    add_notice()
    with engine.begin() as c:                      # the other bot's record, already committed
        c.execute(insert(contract_work_records).values(notice_id="N1", team_owner="partner-finder",
                                                       updated_by="partner-finder"))
    real, calls = work_record._row, {"n": 0}

    def stale_first_read(conn, notice_id, lock=False):
        if lock and calls["n"] == 0:
            calls["n"] += 1
            return {}                              # this bot read before the other committed
        return real(conn, notice_id, lock)

    monkeypatch.setattr(work_record, "_row", stale_first_read)
    r = client.patch("/opportunities/N1/work-record", headers=BOT, json={"next_step": "Ask Dell for a letter"})
    assert r.status_code == 200, r.text
    g = r.json()
    assert g["team_owner"] == "partner-finder" and g["next_step"] == "Ask Dell for a letter"
    with engine.connect() as c:
        assert c.execute(select(func.count()).select_from(contract_work_records)).scalar() == 1
        hist = c.execute(select(contract_work_record_history.c.field)).scalars().all()
    assert hist == ["next_step"]
