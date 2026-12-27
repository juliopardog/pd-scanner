"""Status box on Pursuing and Interested (Dec 27): last action, waiting on, next step
and its due day, who updated it and when, and the yellow flag when it goes stale.

Clock-safe: times are utcnow() plus an offset; due days come from the Eastern date.
"""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, inspect, select, text, update

from conftest import BOT_TOKEN, OWNER_TOKEN
from scanner import api as api_mod
from scanner import ingest, scoring
from scanner.config import load_profiles
from scanner.db import (
    audit_log, contract_work_record_history, contract_work_records, engine, ensure_schema, metadata, utcnow,
)
from scanner.deadlines import ET

ORIGIN = "https://testserver"
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}          # bot "grok-test"
OWNER = {"Authorization": f"Bearer {OWNER_TOKEN}"}      # Julio
BOX = {"last_action": "Asked TD SYNNEX for a quote on the 40 laptops",
       "waiting_on": "TD SYNNEX quote",
       "next_step": "Send the priced quote to the CO"}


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


def seed(nid="n1"):
    now = utcnow()
    row = {"notice_id": nid, "solicitation_number": f"SOL-{nid}", "title": "Laptops for the VA",
           "department": "VA", "subtier": None, "office": "Atlanta VAMC",
           "posted_at": now - timedelta(days=1), "type": "Solicitation", "base_type": "Solicitation",
           "set_aside_code": "SDVOSBC", "set_aside": "SDVOSB", "response_deadline": now + timedelta(days=20),
           "naics": "334111", "psc": "7021", "pop_city": "Atlanta", "pop_state": "GA", "pop_zip": None,
           "office_state": "GA", "active": "Yes", "contact_name": None, "contact_email": None,
           "contact_phone": None, "link": f"https://sam.gov/opp/{nid}/view",
           "description": "40 laptops.", "source": "bulk_csv"}
    ingest.upsert([row], {"SDVOSBC", "SBA"})
    scoring.score_all(load_profiles())


def day(offset: int) -> str:
    return (utcnow().astimezone(ET).date() + timedelta(days=offset)).isoformat()


def put(client, nid="n1", headers=BOT, **body):
    return client.put(f"/opportunities/{nid}/status-box", headers=headers, json=body or BOX)


def box_age(nid, days):
    with engine.begin() as c:
        c.execute(update(contract_work_records).where(contract_work_records.c.notice_id == nid)
                  .values(status_box_at=utcnow() - timedelta(days=days)))


def history_count():
    with engine.connect() as c:
        return c.execute(select(func.count()).select_from(contract_work_record_history)).scalar()


def test_columns_added_to_an_existing_table():
    ts = "TIMESTAMP WITH TIME ZONE" if engine.dialect.name == "postgresql" else "DATETIME"
    with engine.begin() as c:
        contract_work_records.drop(c)
        c.execute(text("CREATE TABLE contract_work_records (notice_id VARCHAR(64) PRIMARY KEY, "
                       f"next_step TEXT, updated_by VARCHAR(64), created_at {ts}, updated_at {ts})"))
    ensure_schema()
    cols = {c["name"] for c in inspect(engine).get_columns("contract_work_records")}
    assert {"last_action", "waiting_on", "next_step_due", "status_box_by", "status_box_at"} <= cols
    ensure_schema()                    # safe to run again


def test_bot_writes_box_signed_logged_and_kept_in_history(client):
    seed()
    r = put(client, **BOX, next_step_due=day(2))
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["last_action"] == BOX["last_action"] and b["waiting_on"] == "TD SYNNEX quote"
    assert b["next_step"] == BOX["next_step"] and b["next_step_due"] == day(2)
    assert b["updated_by"] == "grok-test" and b["updated_at"] and not b["stale"] and not b["empty"]
    assert b["changed"] == ["last_action", "next_step", "next_step_due", "waiting_on"]
    assert history_count() == 4
    with engine.connect() as c:
        rows = c.execute(select(audit_log).where(audit_log.c.event == "PUT /opportunities/{notice_id}/status-box")).all()
    assert len(rows) == 1 and rows[0].notice_id == "n1" and rows[0].actor == "grok-test" and rows[0].status == 200
    # The same box comes back on GET, in the work record, and on the Brief's lists.
    assert client.get("/opportunities/n1/status-box", headers=BOT).json()["waiting_on"] == "TD SYNNEX quote"
    wr = client.get("/opportunities/n1/work-record", headers=BOT).json()
    assert wr["status_box"]["last_action"] == BOX["last_action"] and wr["next_step"] == BOX["next_step"]
    items = client.get("/opportunities", headers=OWNER).json()["items"]
    assert items[0]["status_box"]["waiting_on"] == "TD SYNNEX quote"


def test_empty_box_on_the_list(client):
    seed()
    sb = client.get("/opportunities", headers=OWNER).json()["items"][0]["status_box"]
    assert sb["empty"] and not sb["stale"] and sb["last_action"] is None


def test_last_action_and_waiting_on_are_required(client):
    seed()
    assert put(client, last_action="Called the CO").status_code == 422
    assert put(client, last_action="  ", waiting_on="CO").status_code == 422
    assert put(client, **BOX, next_step_due="Dec 29").status_code == 422
    assert put(client, **BOX, next_step_due="2026-02-30").status_code == 422
    assert put(client, **BOX, status="bid").status_code == 422
    assert put(client, last_action="x" * 281, waiting_on="CO").status_code == 422
    assert put(client, nid="nope").status_code == 404
    assert client.put("/opportunities/n1/status-box", json=BOX).status_code == 401


def test_no_secrets_in_the_box(client):
    seed()
    r = put(client, last_action="Logged in with password=hunter2hunter2", waiting_on="CO")
    assert r.status_code == 422


def test_same_text_again_refreshes_who_and_when_only(client):
    seed()
    put(client)
    box_age("n1", 5)
    n = history_count()
    b = put(client, last_action=BOX["last_action"], waiting_on=BOX["waiting_on"]).json()
    assert b["changed"] == [] and history_count() == n and not b["stale"]
    assert b["next_step"] == BOX["next_step"]       # left out: kept


def test_null_clears_next_step(client):
    seed()
    put(client, **BOX, next_step_due=day(1))
    b = put(client, last_action="Sent the quote", waiting_on="Award", next_step=None, next_step_due=None).json()
    assert b["next_step"] is None and b["next_step_due"] is None


def test_yellow_after_three_days(client, monkeypatch):
    seed()
    put(client)
    box_age("n1", 3)
    b = client.get("/opportunities/n1/status-box", headers=BOT).json()
    assert b["stale"] and b["stale_why"] == "Not updated in 3 days"
    box_age("n1", 2)
    assert not client.get("/opportunities/n1/status-box", headers=BOT).json()["stale"]
    monkeypatch.setenv("SCANNER_STATUS_BOX_STALE_DAYS", "1")
    assert client.get("/opportunities/n1/status-box", headers=BOT).json()["stale"]


def test_yellow_when_a_bot_works_on_the_contract_without_updating_it(client):
    seed()
    put(client)
    box_age("n1", 1)
    r = client.post("/opportunities/n1/facts", headers=BOT, json={"kind": "scope", "summary": "40 laptops, 3-yr warranty"})
    assert r.status_code in (200, 201), r.text
    b = client.get("/opportunities/n1/status-box", headers=BOT).json()
    assert b["stale"] and "grok-test" in b["stale_why"]
    put(client, last_action="Added the scope", waiting_on="TD SYNNEX quote")
    assert not client.get("/opportunities/n1/status-box", headers=BOT).json()["stale"]


def test_julio_can_update_it_and_his_clicks_never_flag_it(client):
    seed()
    b = put(client, headers=OWNER).json()
    assert b["updated_by"] == "julio"
    client.post("/opportunities/n1/facts", headers=OWNER, json={"kind": "scope", "summary": "Checked the specs"})
    assert not client.get("/opportunities/n1/status-box", headers=OWNER).json()["stale"]


def test_overdue_next_step(client):
    seed()
    assert put(client, **BOX, next_step_due=day(-1)).json()["next_step_overdue"]
    assert not put(client, **BOX, next_step_due=day(0)).json()["next_step_overdue"]


def test_work_record_patch_points_to_the_status_box(client):
    seed()
    r = client.patch("/opportunities/n1/work-record", headers=BOT, json={"last_action": "x"})
    assert r.status_code == 422 and "status-box" in r.text
    # next_step still works through the work record (backward compatible) and shows in the box.
    put(client)
    assert client.patch("/opportunities/n1/work-record", headers=BOT,
                        json={"next_step": "Call the CO"}).status_code == 200
    assert client.get("/opportunities/n1/status-box", headers=BOT).json()["next_step"] == "Call the CO"


def test_dashboard_swaps_the_box_on_pursuing_and_interested():
    from pathlib import Path
    js = Path(__file__).resolve().parent.parent / "scanner" / "static" / "js" / "views"
    brief = (js / "brief.js").read_text(encoding="utf-8")
    common = (js / "common.js").read_text(encoding="utf-8")
    assert "pickCard(o, { pursuing: true })" in brief            # Pursuing: status box (pursuing implies it)
    assert "interested.items.map((o) => pickCard(o, { status: true }))" in brief
    assert "picks.items.map((o) => pickCard(o))" in brief         # New keeps BidSculper's fit box
    assert "status = pursuing" in common and "${status ? statusBox(o) : fit}" in common
