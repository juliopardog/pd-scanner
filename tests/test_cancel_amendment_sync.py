"""SAM.gov cancellation & amendment sync, the real `cancelled` status, and stale fit notes.

The case behind it: SAM.gov cancelled 36C24727Q0150 (`cancelled: true, archived:
true`) while the scanner still showed it active under Research, because the
watcher only tracked Interested / Bid notices once a day.

Clock-safe: every time is built from utcnow() plus an offset. SAM responses are
the recorded fixtures in tests/fixtures/sam/, edited per test. No network.
"""
import copy
import json
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import DateTime, Integer, inspect, insert, select, text, update

from conftest import BOT_TOKEN, OWNER_TOKEN, TEST_PASSWORD
from scanner import api as api_mod
from scanner import cycle, deadlines, documents, ingest, notify, profile_check, samcalls, scoring, watcher
from scanner.config import load_profiles, settings
from scanner.db import (
    annotations, bot_events, decisions, engine, ensure_schema, feedback, metadata, notice_watch, opportunities,
    rejections, runs, scores, utcnow, watch_events,
)

FIX = Path(__file__).parent / "fixtures" / "sam"
PID = "pardo-digital"
R0131 = "3cbcf97bcbf74bfa85c85a1bdd4893e0"      # current posting of 36C24726R0131 (index 4)
ORIGIN = "https://testserver"
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}       # grok-test: a status setter in conftest
OWNER = {"Authorization": f"Bearer {OWNER_TOKEN}"}   # acts as Julio


def load(name):
    return json.loads((FIX / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    yield


@pytest.fixture
def channels(monkeypatch):
    sent = {"webhook": [], "email": []}
    monkeypatch.setattr(settings, "webhook_url", "https://bots.example.test/hook")
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.test")
    monkeypatch.setattr(notify, "send_webhook", lambda body: sent["webhook"].append(body) or (True, "HTTP 204"))
    monkeypatch.setattr(notify, "send_email", lambda to, subject, rows, intro="": sent["email"].append(
        {"subject": subject, "intro": intro}) or (True, "sent"))
    monkeypatch.setattr(documents, "run", lambda profiles, notice_ids=None, client=None, sam_ids=None, **k:
                        {"checked": 0, "files_read": 0, "errors": 0})
    return sent


class Resp:
    def __init__(self, status, body=None):
        self.status_code, self._body = status, body

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FakeSam:
    def __init__(self, routes):
        self.routes, self.calls = dict(routes), []

    def get(self, url, headers=None):
        self.calls.append(url)
        return self.routes.get(url) or Resp(404, load("history_404"))

    def close(self):
        pass


def routes(*, detail=None, history=None, resources=None):
    return {
        watcher.HISTORY_URL.format(id=R0131): Resp(200, history or load("r0131_history")),
        watcher.DETAIL_URL.format(id=R0131): Resp(200, detail or load("r0131_detail")),
        watcher.RESOURCES_URL.format(id=R0131): Resp(200, resources or load("r0131_resources")),
    }


def cancelled_detail(archived=True):
    """SAM.gov's detail for a cancelled solicitation (as on 36C24727Q0150)."""
    d = load("r0131_detail")
    d["cancelled"] = True
    d["archived"] = archived
    return d


def changed_resources():
    res = load("r0131_resources")
    res["_embedded"]["opportunityAttachmentList"][0]["attachments"].append(
        {"resourceId": "amd1", "type": "file", "name": "Amendment 0001.pdf", "size": 5000,
         "postedDate": utcnow().isoformat(), "deletedFlag": "0", "accessLevel": "public"})
    return res


def add_notice(nid="n1", sam_id=R0131, label=None, bucket="interested", score=60, deadline_days=13,
               author="julio"):
    now = utcnow()
    # each test notice is its own solicitation (the app merges duplicates on startup)
    sol = "36C24726R0131" if nid == "n1" else f"TEST-{nid.upper()}"
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(
            notice_id=nid, sam_notice_id=sam_id, solicitation_number=sol,
            title="Augusta 5 Year Wheelchair Service", department="VETERANS AFFAIRS", type="Solicitation",
            base_type="Solicitation", set_aside_code="SDVOSBC", naics="238330", psc="Z2AA", pop_state="GA",
            link=f"https://sam.gov/opp/{sam_id}/view", response_deadline=now + timedelta(days=deadline_days),
            version=1, alert_version=1, content_hash="h", first_seen_at=now, updated_at=now))
        conn.execute(insert(scores).values(
            notice_id=nid, profile_id=PID, score=score, bucket=bucket, track="flooring", resolved_state="GA",
            location_basis="pop", reasons=["+30 NAICS 238330"], rejected_by=None, notice_version=1,
            profile_hash="x", scored_at=now, lane="A", pursuit="bid", flags=[]))
        if label:
            conn.execute(insert(feedback).values(notice_id=nid, profile_id=PID, label=label, author=author,
                                                 created_at=now))


def opp(nid="n1"):
    with engine.connect() as conn:
        return conn.execute(select(opportunities).where(opportunities.c.notice_id == nid)).first()


def watch(nid="n1"):
    with engine.connect() as conn:
        return conn.execute(select(notice_watch).where(notice_watch.c.notice_id == nid)).first()


def run_watch(fake, **kw):
    return watcher.run(load_profiles(), client=fake, pace=0, **kw)


def client():
    return TestClient(api_mod.app, base_url=ORIGIN)


# ------------------------------------------------- 1. detecting a cancellation ---

@pytest.mark.parametrize("detail,cur,expected", [
    ({"cancelled": True}, {}, "SAM.gov marks the notice cancelled"),
    ({"cancelled": True, "archived": True}, {}, "SAM.gov marks the notice cancelled"),
    ({"cancelled": "true"}, {}, "SAM.gov marks the notice cancelled"),
    ({}, {"cancelNotice": "1"}, "SAM.gov posted a cancellation notice"),
    ({}, {"cancelled": True}, "SAM.gov posted a cancellation notice"),
    ({"status": "Cancelled"}, {}, "SAM.gov lists the notice as cancelled"),
    ({"data2": {"type": "Cancellation"}}, {}, "SAM.gov lists the notice as cancelled"),
    ({}, {"procurementType": "Canceled"}, "SAM.gov lists the notice as cancelled"),
    ({}, {"noticeType": "Modification/Amendment/Cancel"}, None),   # SAM's catch-all type alone is not a cancel
    ({"archived": True}, {}, None),                                 # archived alone is NOT cancelled
    ({"status": "Active", "data2": {"type": "Solicitation"}}, {"procurementType": "k"}, None),
])
def test_cancel_signal_sources(detail, cur, expected):
    assert watcher.cancel_signal(detail, cur) == expected


def test_snapshot_keeps_cancelled_and_archived_apart():
    hist, res = load("r0131_history")["history"], watcher.resources_list(load("r0131_resources"))
    both = watcher.snapshot(hist, cancelled_detail(archived=True), res)
    assert both["cancelled"] is True and both["archived"] is True and both["cancel_reason"]
    archived = load("r0131_detail")
    archived["archived"] = True
    only = watcher.snapshot(hist, archived, res)
    assert only["cancelled"] is False and only["archived"] is True and only["cancel_reason"] is None
    # diff: a cancellation is reported; archiving alone is not a change to alert on
    base = watcher.snapshot(hist, load("r0131_detail"), res)
    assert [d["kind"] for d in watcher.diff(base, both)] == ["cancelled"]
    assert watcher.diff(base, only) == []
    assert [d["kind"] for d in watcher.diff(both, base)] == ["reinstated"]


@pytest.mark.parametrize("label", ["research", "bid", "interested"])
def test_cancellation_on_a_tracked_notice_flags_alerts_and_keeps_the_lead(channels, label):
    add_notice(label=label)
    run_watch(FakeSam(routes()))                                   # baseline: open on SAM.gov
    assert opp().sam_cancelled_at is None
    out = run_watch(FakeSam(routes(detail=cancelled_detail())), notice_ids=["n1"])
    assert out["cancelled"] == 1 and out["newly_cancelled"] == 1 and out["revalidation_alerts"] == 1

    o, w = opp(), watch()
    assert o is not None and o.title == "Augusta 5 Year Wheelchair Service"     # never deleted or rewritten
    assert o.sam_cancelled_at is not None and o.sam_archived_at is not None
    assert o.sam_cancel_reason == "SAM.gov marks the notice cancelled"
    assert o.amendment_status == "CANCELLED"
    assert w.status == "CANCELLED" and w.cancelled_at is not None and w.archived_at is not None
    with engine.connect() as conn:
        fb = conn.execute(select(feedback.c.label, feedback.c.author)).all()
        ev = conn.execute(select(bot_events).where(bot_events.c.event == "notice.cancelled")).all()
        logged = conn.execute(select(watch_events)).all()
    assert [(f.label, f.author) for f in fb] == [(label, "julio")]   # the label is untouched
    assert len(ev) == 1 and ev[0].notice_id == "n1" and ev[0].payload["stage"] == label
    assert [d["kind"] for d in logged[-1].diffs] == ["cancelled"]
    hook = channels["webhook"][-1]
    assert hook["event"] == "opportunity.updated" and hook["cancelled"] is True       # same event, added fields
    assert hook["alert_label"] == "Amendment to 36C24726R0131" and hook["sam_cancelled_at"]
    assert channels["email"][-1]["subject"] == "[pardo-digital] CANCELLED ON SAM.GOV: 36C24726R0131"

    with client() as c:
        d = c.get("/opportunities/n1", headers=BOT).json()
        listed = c.get("/opportunities", params={"labels": label, "sam_cancelled": "true"}, headers=BOT).json()
        hidden = c.get("/opportunities", params={"labels": label, "sam_cancelled": "false"}, headers=BOT).json()
        brief = c.get("/opportunities/n1/brief", headers=BOT).json()
        plain = c.get("/opportunities/n1/brief", params={"format": "text"}, headers=BOT).text
        item = c.get("/opportunities/n1/watch", headers=BOT).json()["item"]
    assert d["sam_cancelled"] is True and d["opportunity"]["sam_cancelled_at"]
    assert [i["notice_id"] for i in listed["items"]] == ["n1"] and listed["items"][0]["sam_cancelled"] is True
    assert hidden["items"] == []
    assert brief["sam_cancelled"] is True and brief["notice"]["sam_cancelled_at"]
    assert brief["status"]["status"] == label
    assert "\nCANCELLED ON SAM.GOV since " in plain                 # the scanner's own line, outside the fence
    assert plain.index("CANCELLED ON SAM.GOV") > plain.index("<<<END AGENCY TEXT>>>")
    assert item["cancelled"] is True and item["archived"] is True and item["cancelled_at"]


def test_first_ever_check_of_an_already_cancelled_research_notice(channels):
    """36C24727Q0150: never watched before (Research was not tracked), already cancelled."""
    add_notice(label="research")
    out = run_watch(FakeSam(routes(detail=cancelled_detail())))
    assert out["mode"] == "daily" and out["cancelled"] == 1 and out["revalidation_alerts"] == 1
    assert opp().sam_cancelled_at is not None


def test_archived_alone_is_recorded_but_not_cancelled(channels):
    add_notice(label="bid")
    run_watch(FakeSam(routes()))
    archived = load("r0131_detail")
    archived["archived"] = True
    out = run_watch(FakeSam(routes(detail=archived)), notice_ids=["n1"])
    assert out["cancelled"] == 0 and out["revalidation_alerts"] == 0
    o = opp()
    assert o.sam_archived_at is not None and o.sam_cancelled_at is None and o.amendment_status == "OK"
    assert watch().archived_at is not None and watch().cancelled_at is None


def test_cancelled_notice_is_not_rewatched_but_can_be_checked_on_request(channels):
    add_notice(label="bid")
    run_watch(FakeSam(routes(detail=cancelled_detail())))
    profiles = load_profiles()
    assert watcher.tracked(profiles) == []
    assert watcher.tracked(profiles, sync=True) == []
    assert [t["notice_id"] for t in watcher.tracked(profiles, notice_ids=["n1"])] == ["n1"]
    first = opp().sam_cancelled_at
    run_watch(FakeSam(routes(detail=cancelled_detail())), notice_ids=["n1"])
    assert opp().sam_cancelled_at == first                          # set once, when first seen
    # SAM takes the cancellation back: the flag clears, the history row stays
    out = run_watch(FakeSam(routes()), notice_ids=["n1"])
    assert out["changed"] == 1 and opp().sam_cancelled_at is None and watch().cancelled_at is None
    with engine.connect() as conn:
        kinds = [d["kind"] for r in conn.execute(select(watch_events.c.diffs)) for d in r.diffs]
    assert kinds == ["cancelled", "reinstated"]


def test_cancelled_on_sam_stops_deadline_reminders(channels):
    add_notice(label="bid", deadline_days=0)
    with engine.begin() as conn:
        conn.execute(update(opportunities).values(response_deadline=utcnow() + timedelta(hours=2)))
    profiles = load_profiles()
    deadlines.sync(profiles, ["n1"])
    assert deadlines.due_alerts(profiles, utcnow())                 # the 4-hour reminder is due
    with engine.begin() as conn:
        conn.execute(update(opportunities).values(sam_cancelled_at=utcnow()))
    assert deadlines.due_alerts(profiles, utcnow()) == []


# ------------------------------------------- 2. the cancelled status itself ---

def test_owner_sets_cancelled_it_is_not_a_rejection_and_is_filterable():
    add_notice("c1", label="bid")
    add_notice("x1", label="bid")
    with client() as c:
        r = c.post("/opportunities/c1/feedback", json={"label": "cancelled", "note": "agency cancelled"},
                   headers=OWNER)
        assert r.status_code == 201, r.text
        only = c.get("/opportunities", params={"labels": "cancelled"}, headers=BOT).json()
        no_bids = c.get("/opportunities", params={"labels": "no_bid"}, headers=BOT).json()
        rejected = c.get("/opportunities", params={"rejected": "true"}, headers=BOT).json()
        passed = c.get("/opportunities", params={"exclude_labels": ["no_bid", "not_interested", "lost",
                                                                    "not_useful", "cancelled"]},
                       headers=BOT).json()
    assert [i["notice_id"] for i in only["items"]] == ["c1"] and only["items"][0]["label"] == "cancelled"
    assert no_bids["items"] == [] and rejected["items"] == []
    assert [i["notice_id"] for i in passed["items"]] == ["x1"]
    with engine.connect() as conn:
        assert conn.execute(select(rejections)).all() == []


def test_bot_sets_cancelled_it_counts_at_once_and_is_never_held():
    add_notice(label="research")
    with client() as c:
        r = c.post("/opportunities/n1/status", json={"status": "cancelled", "note": "SAM.gov shows cancelled"},
                   headers=BOT)
        assert r.status_code == 201, r.text
        d = c.get("/opportunities/n1", headers=BOT).json()
        brief = c.get("/opportunities/n1/brief", headers=BOT).json()
        moves = c.get("/bot-moves", headers=OWNER).json()
    assert d["status_now"]["status"] == "cancelled"                  # counts now: no one-day hold
    assert brief["status"]["status"] == "cancelled"
    assert not any(f["held"] for f in d["feedback"])
    mine = [m for m in moves["items"] if m.get("status") == "cancelled"]
    assert mine and mine[0]["held"] is False and moves["counts"]["held"] == 0
    with engine.connect() as conn:
        dec = conn.execute(select(decisions.c.state, decisions.c.pick)
                           .where(decisions.c.kind == "bot_status")).all()
        assert conn.execute(select(rejections)).all() == []
    assert [(x.state, x.pick) for x in dec] == [("accepted", "cancelled")]
    # a held no-bid, by contrast, is still held (cancelled is not the old workaround)
    add_notice("nb", label="bid")
    with client() as c:
        c.post("/opportunities/nb/status", json={"status": "no_bid", "note": "x"}, headers=BOT)
        assert c.get("/opportunities/nb", headers=BOT).json()["status_now"]["status"] == "bid"


def test_bots_can_propose_cancelled_and_julio_accepts():
    add_notice(label="bid")
    with client() as c:
        r = c.post("/opportunities/n1/status-proposals",
                   json={"status": "cancelled", "reason": "SAM.gov shows the solicitation cancelled today"},
                   headers=BOT)
        assert r.status_code == 201, r.text
        pid_ = r.json()["id"]
        # Dec 24: Needs the team shows positive proposals only; a cancelled one stays pending
        # in GET /status-proposals and Julio can still decide it.
        assert c.get("/needs-julio", headers=OWNER).json()["counts"]["proposals"] == 0
        pending = c.get("/status-proposals", headers=OWNER).json()["items"]
        assert [(p["id"], p["status"]) for p in pending] == [(pid_, "cancelled")]
        r = c.patch(f"/status-proposals/{pid_}", json={"decision": "accept"}, headers=OWNER)
        assert r.status_code == 200, r.text
        assert c.get("/opportunities/n1", headers=BOT).json()["status_now"]["status"] == "cancelled"
        bad = c.post("/opportunities/n1/status", json={"status": "withdrawn"}, headers=BOT)
    assert bad.status_code == 422                                     # unknown statuses still refused


# ----------------------------------------------- 3. the every-scan sync ---

def test_tracked_covers_open_bid_research_interested_and_skips_resolved():
    for label in ("bid", "research", "interested", "cancelled", "won", "lost", "no_bid", "not_interested",
                  "not_useful"):
        add_notice(label, sam_id=f"sam-{label}", label=label, bucket="maybe", score=40)
    add_notice("unlabelled", sam_id="sam-u", score=62)                 # scores interested: daily only
    profiles = load_profiles()
    daily = {t["notice_id"]: t for t in watcher.tracked(profiles)}
    assert set(daily) == {"bid", "research", "interested", "unlabelled"}
    assert all(daily[n]["alert"] for n in ("bid", "research", "interested"))
    assert daily["unlabelled"]["alert"] is False
    assert {t["notice_id"] for t in watcher.tracked(profiles, sync=True)} == {"bid", "research", "interested"}
    # past the grace period: not watched
    add_notice("old", sam_id="sam-old", label="bid", deadline_days=-3)
    assert "old" not in {t["notice_id"] for t in watcher.tracked(profiles, sync=True)}


def test_sync_skips_notices_checked_recently(channels):
    add_notice(label="research")
    profiles = load_profiles()
    assert watcher.sync_due(profiles) == 1
    out = run_watch(FakeSam(routes()), sync=True)
    assert out["mode"] == "sync" and out["checked"] == 1
    assert watcher.sync_due(profiles) == 0                            # just checked
    hours = watcher.config(profiles[PID])["sync_interval_hours"]
    with engine.begin() as conn:
        conn.execute(update(notice_watch).values(last_checked_at=utcnow() - timedelta(hours=hours + 0.5)))
    assert watcher.sync_due(profiles) == 1
    # explicit `now`: just inside the interval after that check, it is not due yet
    assert watcher.tracked(profiles, now=utcnow() - timedelta(hours=1), sync=True) == []


def test_cycle_syncs_open_research_notice_on_every_scan(channels, monkeypatch):
    add_notice(label="research")
    calls, sam = [], {"routes": routes()}
    real = watcher.run
    monkeypatch.setattr(watcher, "run", lambda profiles, **k: calls.append(k) or real(
        profiles, client=FakeSam(sam["routes"]), pace=0, **k))
    monkeypatch.setattr(cycle.ingest, "ingest_bulk", lambda: {"skipped": True})
    cycle.run_cycle(use_api=False, trigger="test")
    assert calls == [{}]                                              # the daily check ran (baseline)
    assert watcher.due() is False
    # SAM.gov cancels it (8:23 AM ET); the next scan, hours later, must see it
    sam["routes"] = routes(detail=cancelled_detail())
    with engine.begin() as conn:
        conn.execute(update(notice_watch).values(last_checked_at=utcnow() - timedelta(hours=3)))
    out = cycle.run_cycle(use_api=False, trigger="test")
    assert calls[-1] == {"sync": True}
    assert out["watch_sync"]["mode"] == "sync" and out["watch_sync"]["newly_cancelled"] == 1
    assert opp().sam_cancelled_at is not None and channels["webhook"][-1]["cancelled"] is True
    with engine.connect() as conn:
        assert conn.execute(select(runs.c.status).where(runs.c.job == "watch")
                            .order_by(runs.c.id.desc())).scalar() == "sync"
    # third scan: resolved, so nothing more to sync
    with engine.begin() as conn:
        conn.execute(update(notice_watch).values(last_checked_at=utcnow() - timedelta(hours=3)))
    cycle.run_cycle(use_api=False, trigger="test")
    assert calls[-1] == {"sync": True} and len(calls) == 2


def test_manual_check_endpoint_is_for_people_only(channels, monkeypatch):
    add_notice(label="bid")
    real = watcher.run
    monkeypatch.setattr(watcher, "run", lambda profiles, **k: real(
        profiles, client=FakeSam(routes(detail=cancelled_detail())), pace=0, **k))
    with client() as c:
        assert c.post("/opportunities/n1/watch/check", headers=BOT).status_code == 403
        api_mod.limiter.reset("testclient")
        c.post("/auth/login", json={"password": TEST_PASSWORD}, headers={"Origin": ORIGIN})
        r = c.post("/opportunities/n1/watch/check", headers={"Origin": ORIGIN})
    assert r.status_code == 200, r.text
    assert r.json()["result"]["cancelled"] == 1 and r.json()["item"]["status"] == "CANCELLED"


# --------------------------------------------------- 4. stale fit notes ---

def post_note(c, nid="n1", body="LEAN BID: fits our flooring lane", score=70):
    r = c.post(f"/opportunities/{nid}/annotations", json={"kind": "fit_assessment", "fit_score": score,
                                                          "body": body}, headers=BOT)
    assert r.status_code == 201, r.text
    return r.json()


def test_watcher_amendment_makes_older_fit_notes_stale_and_a_new_note_fresh(channels):
    add_notice(label="bid")
    run_watch(FakeSam(routes()))                                      # baseline
    with client() as c:
        first = post_note(c)
        assert first["notice_version"] == 1
        d = c.get("/opportunities/n1", headers=BOT).json()
        assert d["fit_stale"] is False and d["annotations"][0]["stale"] is False
        out = run_watch(FakeSam(routes(resources=changed_resources())), notice_ids=["n1"])
        assert out["amended"] == 1 and opp().amended_at is not None
        d = c.get("/opportunities/n1", headers=BOT).json()
        lst = c.get("/opportunities", params={"labels": "bid"}, headers=BOT).json()["items"][0]
        brief = c.get("/opportunities/n1/brief", headers=BOT).json()
        plain = c.get("/opportunities/n1/brief", params={"format": "text"}, headers=BOT).text
        assert d["fit_stale"] is True and d["fit_stale_why"].startswith("Stale: new amendment posted")
        note = d["annotations"][0]
        assert note["stale"] is True and note["stale_since"] and note["body"] == "LEAN BID: fits our flooring lane"
        assert lst["fit_stale"] is True and lst["fit_stale_why"] and "_fit_at" not in lst
        assert brief["fit_stale"] is True and brief["bot_assessment"]["stale"] is True
        assert "NOTE: the latest fit assessment is stale" in plain
        with engine.connect() as conn:
            assert conn.execute(select(bot_events.c.event).where(bot_events.c.event == "notice.amended")).all()

        post_note(c, body="BID: re-read amendment 0001, still fits", score=75)     # fresh note after it
        d = c.get("/opportunities/n1", headers=BOT).json()
        lst = c.get("/opportunities", params={"labels": "bid"}, headers=BOT).json()["items"][0]
        brief = c.get("/opportunities/n1/brief", headers=BOT).json()
        act = c.get("/activity", params={"since": (utcnow() - timedelta(hours=1)).isoformat()},
                    headers=BOT).json()
    assert d["fit_stale"] is False and lst["fit_stale"] is False and brief["fit_stale"] is False
    assert [n["stale"] for n in d["annotations"]] == [True, False]   # the older one stays stale
    assert {n["id"]: n["stale"] for n in act["annotations"]} == {first["id"]: True, first["id"] + 1: False}


def test_ingest_amendment_makes_older_fit_notes_stale(monkeypatch):
    now = utcnow()
    row = {"notice_id": "ing1", "solicitation_number": "1305M327Q0099", "title": "Replace carpet",
           "department": "COMMERCE, DEPARTMENT OF", "subtier": "NOAA", "office": "Eastern Region",
           "posted_at": now - timedelta(days=5), "type": "Solicitation", "base_type": "Solicitation",
           "set_aside_code": "SDVOSBC", "set_aside": "SDVOSB", "response_deadline": now + timedelta(days=20),
           "naics": "238330", "psc": "Z2DA", "pop_city": "Atlanta", "pop_state": "GA", "pop_zip": None,
           "office_state": "GA", "active": "Yes", "contact_name": None, "contact_email": None,
           "contact_phone": None, "link": "https://sam.gov/opp/ing1/view",
           "description": "Remove carpet and install carpet tile.", "source": "bulk_csv"}
    ingest.upsert([row], {"SDVOSBC"})
    scoring.score_all(load_profiles())
    with engine.begin() as conn:     # a note from before annotations.notice_version existed
        conn.execute(insert(annotations).values(notice_id="ing1", profile_id=PID, author="bidsculper",
                                                kind="fit_assessment", fit_score=60, body="old note",
                                                created_at=now - timedelta(hours=1)))
    with client() as c:
        post_note(c, "ing1")
        assert c.get("/opportunities/ing1", headers=BOT).json()["fit_stale"] is False
        ingest.upsert([{**row, "notice_id": "ing1-a1", "description": "Amendment 0001: revised quantities.",
                        "response_deadline": now + timedelta(days=27)}], {"SDVOSBC"})
        o = opp("ing1")
        assert o.version == 2 and o.amended_at is not None
        d = c.get("/opportunities/ing1", headers=BOT).json()
        notes = d["annotations"]
        assert d["fit_stale"] is True
        assert notes[0]["notice_version"] is None and notes[0]["stale"] is True        # NULL version: by time
        assert notes[1]["notice_version"] == 1 and notes[1]["stale"] is True
        assert "written on notice version 1, now version 2" in notes[1]["stale_why"]
        fresh = post_note(c, "ing1", body="BID: amendment checked")
        assert fresh["notice_version"] == 2
        d = c.get("/opportunities/ing1", headers=BOT).json()
    assert d["fit_stale"] is False and [n["stale"] for n in d["annotations"]] == [True, True, False]


# ------------------------------------------------ 5. schema and profile ---

NEW_COLUMNS = {"opportunities": ("sam_cancelled_at", "sam_archived_at", "sam_cancel_reason", "amended_at"),
               "notice_watch": ("cancelled_at", "archived_at"), "annotations": ("notice_version",)}


def _columns(table):
    with engine.connect() as conn:
        return {c["name"] for c in inspect(conn).get_columns(table)}


def test_ensure_schema_adds_the_columns_and_is_safe_to_repeat():
    add_notice(label="research")
    with engine.begin() as conn:
        conn.execute(insert(annotations).values(notice_id="n1", profile_id=PID, author="bidsculper",
                                                kind="fit_assessment", body="kept"))
        for table, cols in NEW_COLUMNS.items():
            for col in cols:
                conn.execute(text(f"ALTER TABLE {table} DROP COLUMN {col}"))
    for table, cols in NEW_COLUMNS.items():
        assert not set(cols) & _columns(table)
    ensure_schema()
    ensure_schema()                                                  # idempotent
    for table, cols in NEW_COLUMNS.items():
        assert set(cols) <= _columns(table), table
    o = opp()
    assert o.title == "Augusta 5 Year Wheelchair Service" and o.sam_cancelled_at is None   # rows kept, nulls
    with engine.connect() as conn:
        assert conn.execute(select(annotations.c.body, annotations.c.notice_version)).all() == [("kept", None)]
    # the models use portable types (TIMESTAMP WITH TIME ZONE on Postgres 16), all nullable
    for table in (opportunities, notice_watch, annotations):
        for col in NEW_COLUMNS[table.name]:
            c = table.c[col]
            assert c.nullable
            assert isinstance(c.type, (DateTime, Integer)) or col == "sam_cancel_reason"
            if isinstance(c.type, DateTime):
                assert c.type.timezone is True


def test_check_profile_knows_research_cancelled_and_the_sync_keys():
    profile = {k: v for k, v in load_profiles()[PID].items() if not k.startswith("_")}
    assert profile_check.check(profile)[0] == []
    w = profile["watch"]
    assert "research" in w["track_labels"] and "research" in w["alert_labels"] and "research" in w["sync_labels"]
    assert {"research", "cancelled"} <= profile_check.WATCH_LABELS
    bad = copy.deepcopy(profile)
    bad["watch"].update(sync_labels=["resarch"], sync_interval_hours=-1)
    errors = " | ".join(profile_check.check(bad)[0])
    assert "watch.sync_labels: unknown label(s) ['resarch']" in errors
    assert "watch.sync_interval_hours must be a number of hours >= 0" in errors
    assert watcher.DEFAULTS["track_labels"] == ["interested", "research", "bid"]
    assert watcher.DEFAULTS["alert_labels"] == ["interested", "research", "bid"]
    assert samcalls.KEYLESS                                           # the sync uses the keyless endpoints
