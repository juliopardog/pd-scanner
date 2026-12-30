"""Geoffrey, and no other bot, may log Julio's answer to a "Needs the team" question."""
import os
import re
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import inspect, select, text

from conftest import TEST_PASSWORD
from scanner import api as api_mod
from scanner import credentials
from scanner.config import settings
from scanner.db import bid_facts, bot_events, engine, ensure_schema, utcnow
from test_shared_record import BOT, ORIGIN, OWNER, client, fresh_db, notice, seed  # noqa: F401  (fixtures too)

OTHER_BOTS = ("bid-writer", "bidsculper", "board-keeper", "grok-analyst", "grok-scout", "partner-finder",
              "gw-bid-writer", "gw-bidsculper", "gw-board-keeper", "gw-engineering-lead", "gw-partner-finder",
              "geoffrey-2")


@pytest.fixture(autouse=True)
def default_answerers(monkeypatch):
    monkeypatch.setattr(settings, "bot_answerers", ("geoffrey",))
    monkeypatch.setattr(settings, "bot_display_names", (("geoffrey", "Geoffrey"), ("partner-finder", "Geoffrey")))


def _bot(name):
    return {"Authorization": f"Bearer {credentials.create(name)}"}


def _ask(client, text_="Bond needed?"):
    r = client.post("/opportunities/n1/facts", headers=BOT, json={"kind": "question_for_julio", "summary": text_})
    assert r.status_code == 201
    return r.json()["id"]


def _event():
    with engine.connect() as c:
        return c.execute(select(bot_events).where(bot_events.c.event == "question.answered")).one()


def test_geoffrey_answers_for_julio_and_it_is_recorded(client):
    seed(notice("n1"))
    fid = _ask(client)
    geo = _bot("geoffrey")
    r = client.post(f"/facts/{fid}/answer", headers=geo, json={"answer": "No bond."})
    assert r.status_code == 200
    row = r.json()
    assert row["state"] == "answered" and row["resolution"] == "No bond." and row["resolved_at"]
    assert (row["resolved_by"], row["resolved_on_behalf_of"]) == ("geoffrey", "julio")
    assert row["answered_by"] == "Geoffrey for Julio"
    with engine.connect() as c:
        saved = c.execute(select(bid_facts).where(bid_facts.c.id == fid)).one()
    assert (saved.resolved_by, saved.resolved_on_behalf_of) == ("geoffrey", "julio")

    e = _event()
    assert e.actor == "geoffrey"
    assert (e.payload["logged_by"], e.payload["on_behalf_of"]) == ("geoffrey", "julio")

    log = client.get("/audit-log", headers=OWNER, params={"actor": "geoffrey"}).json()["items"]
    assert len(log) == 1
    a = log[0]
    assert a["event"] == "POST /facts/{fact_id}/answer" and a["status"] == 200 and a["at"]
    assert (a["actor"], a["actor_kind"], a["actor_name"]) == ("geoffrey", "bot", "Geoffrey")
    assert a["request"] == {"answer": "No bond."}
    assert a["response"]["resolved_on_behalf_of"] == "julio"

    # It counts as answered everywhere, and can't be answered twice.
    needs = client.get("/needs-julio?rundown=true", headers=OWNER).json()
    assert needs["counts"]["questions"] == 0 and needs["rundown"]["kinds"]["questions"] == 0
    b = client.get("/opportunities/n1/brief", headers=BOT).json()
    assert b["open_questions"] == []
    assert b["answered_questions"][0]["answer"] == "No bond."
    assert b["answered_questions"][0]["answered_by"] == "Geoffrey for Julio"
    assert client.post(f"/facts/{fid}/answer", headers=geo, json={"answer": "Again"}).status_code == 409


def test_geoffrey_answers_questions_only(client):
    seed(notice("n1"))
    geo = _bot("geoffrey")
    f = client.post("/opportunities/n1/facts", headers=BOT, json={"kind": "scope", "summary": "LVP."}).json()
    assert client.post(f"/facts/{f['id']}/answer", headers=geo, json={"answer": "x"}).status_code == 422
    assert client.post("/facts/999999/answer", headers=geo, json={"answer": "x"}).status_code == 404


@pytest.mark.parametrize("name", OTHER_BOTS)
def test_no_other_bot_can_answer(client, name):
    seed(notice("n1"))
    fid = _ask(client)
    h = _bot(name)
    for i in (fid, 999999):          # refused before the lookup, so ids aren't revealed
        r = client.post(f"/facts/{i}/answer", headers=h, json={"answer": "x"})
        assert r.status_code == 403 and "only Julio can do this" in r.json()["detail"]
    assert client.get("/needs-julio", headers=OWNER).json()["counts"]["questions"] == 1


def test_no_token_cannot_answer(client):
    assert client.post("/facts/999999/answer", json={"answer": "x"}).status_code == 401


def test_geoffrey_still_cannot_decide_label_or_edit_deadlines(client):
    seed(notice("n1"))
    geo = _bot("geoffrey")
    pid = client.post("/opportunities/n1/status-proposals", headers=BOT,
                      json={"status": "bid", "reason": "Core flooring, 12 days to bid, our crew is free."}).json()["id"]
    at = (utcnow() + timedelta(days=3)).isoformat()
    for method, path, body in (
            ("POST", "/opportunities/n1/feedback", {"label": "bid"}),
            ("POST", "/opportunities/n1/status", {"status": "bid"}),
            ("PATCH", f"/status-proposals/{pid}", {"decision": "accept"}),
            ("PATCH", f"/status-proposals/{pid}", {"decision": "reject"}),
            ("POST", "/status-proposals/decide-many", {"decision": "accept", "ids": [pid]}),
            ("POST", "/status-proposals/decide-many", {"decision": "reject", "ids": [pid]}),
            ("POST", "/opportunities/n1/deadlines", {"kind": "questions", "at": at}),
            ("DELETE", "/opportunities/n1/deadlines/questions", None),
            ("PUT", "/opportunities/n1/manual", {"response_deadline": at}),
            ("POST", "/actions/approve-many", {"ids": [1]}),
            ("GET", "/audit-log", None)):
        r = client.request(method, path, headers=geo, json=body)
        assert r.status_code == 403, (method, path, r.status_code, r.text)
    left = client.get("/status-proposals", headers=OWNER).json()["items"]
    assert [p["id"] for p in left] == [pid]
    assert client.get("/opportunities/n1/brief", headers=OWNER).json()["status"] is None


def _all_routes(routes):
    for r in routes:
        inner = getattr(r, "original_router", None)      # newer FastAPI keeps included routers nested
        if inner is not None:
            yield from _all_routes(inner.routes)
        elif hasattr(r, "dependant"):
            yield r


def _routes_guarded_by(*guards):
    return [r for r in _all_routes(api_mod.app.routes) if any(d.call in guards for d in r.dependant.dependencies)]


def test_every_other_owner_or_human_route_refuses_geoffrey(client):
    opened = _routes_guarded_by(api_mod.owner_or_answerer)
    assert [r.path for r in opened] == ["/facts/{fact_id}/answer"]
    guarded = _routes_guarded_by(api_mod.owner, api_mod.human, api_mod.root)
    assert len(guarded) > 20
    geo = _bot("geoffrey")
    for r in guarded:
        path = re.sub(r"\{[^}]+\}", "1", r.path)
        for method in r.methods - {"HEAD"}:
            got = client.request(method, path, headers=geo, json={} if method != "GET" else None)
            assert got.status_code == 403, (method, r.path, got.status_code)


def test_julios_own_answer_has_no_on_behalf_of(client):
    seed(notice("n1"))
    fid = _ask(client)
    assert client.post("/auth/login", json={"password": TEST_PASSWORD}).status_code == 200
    r = client.post(f"/facts/{fid}/answer", headers={"Origin": ORIGIN}, json={"answer": "Yes."})
    assert r.status_code == 200
    row = r.json()
    assert row["resolved_by"] == "julio" and row["resolved_on_behalf_of"] is None and "answered_by" not in row
    assert _event().payload["on_behalf_of"] is None
    b = client.get("/opportunities/n1/brief", headers=BOT).json()
    assert "answered_by" not in b["answered_questions"][0]


def test_older_database_gains_the_column():
    def cols():
        return {c["name"] for c in inspect(engine).get_columns("bid_facts")}
    with engine.begin() as c:
        c.execute(text("ALTER TABLE bid_facts DROP COLUMN resolved_on_behalf_of"))
    assert "resolved_on_behalf_of" not in cols()
    ensure_schema()
    ensure_schema()                  # safe to run again
    assert "resolved_on_behalf_of" in cols()


@pytest.mark.parametrize("env,want", [
    (None, "('geoffrey',)"), (" Geoffrey , Other-Bot,, ", "('geoffrey', 'other-bot')"), ("", "()")])
def test_answerers_env(env, want):
    # Settings reads the environment at import, so ask a fresh interpreter.
    e = {k: v for k, v in os.environ.items() if k not in ("SCANNER_BOT_ANSWERERS", "SCANNER_BOT_DISPLAY_NAMES")}
    if env is not None:
        e["SCANNER_BOT_ANSWERERS"] = env
    out = subprocess.run(
        [sys.executable, "-c", "from scanner.config import settings as s; "
         "print(s.bot_answerers); print(s.display_name('geoffrey'), s.display_name('partner-finder'))"],
        env=e, cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, check=True).stdout
    assert out.splitlines() == [want, "Geoffrey Geoffrey"]
