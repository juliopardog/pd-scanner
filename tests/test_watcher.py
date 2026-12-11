"""Keyless SAM amendment / cancellation watcher (Gap 2), on recorded SAM responses.

Fixtures in tests/fixtures/sam/ were recorded once from SAM.gov's public
endpoints (see the README there). Nothing here reaches the network.
"""
import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select, update

from conftest import BOT_TOKEN, TEST_PASSWORD
from scanner import api as api_mod
from scanner import cycle, documents, health, notify, profile_check, samcalls, watcher
from scanner.config import load_profiles, settings
from scanner.db import (
    engine, feedback, metadata, notice_aliases, notice_watch, opportunities, runs, scores, watch_events,
)

FIX = Path(__file__).parent / "fixtures" / "sam"
NOW = datetime.now(timezone.utc)
ORIGIN = "https://testserver"
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
R0131 = "3cbcf97bcbf74bfa85c85a1bdd4893e0"      # current posting (index 4)
R0131_PRESOL = "4717bddf82034895b20f8a6b55d3068e"   # index 1, also flagged latest
B0031 = "8317360d52d343c2b0d31f66967ebbf0"


def load(name):
    return json.loads((FIX / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    yield


class Resp:
    def __init__(self, status, body=None):
        self.status_code, self._body = status, body

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FakeSam:
    """URL -> response (or a list of responses, used in order). Records each call."""

    def __init__(self, routes):
        self.routes, self.calls = dict(routes), []

    def get(self, url, headers=None):
        self.calls.append((url, dict(headers or {})))
        r = self.routes.get(url)
        if isinstance(r, list):
            r = r.pop(0) if len(r) > 1 else r[0]
        if r is None:
            return Resp(404, load("history_404"))
        return r

    def close(self):
        pass


def routes(sam_id, tag, *, detail=None, history=None, resources=None, latest=None):
    latest = latest or sam_id
    return {
        watcher.HISTORY_URL.format(id=sam_id): Resp(200, history or load(f"{tag}_history")),
        watcher.DETAIL_URL.format(id=latest): Resp(200, detail or load(f"{tag}_detail")),
        watcher.RESOURCES_URL.format(id=latest): Resp(200, resources or load(f"{tag}_resources")),
    }


def sam_client(fake, sleeps=None):
    return watcher.SamClient(fake, samcalls.CallCounter(samcalls.KEYLESS),
                             sleep=(sleeps.append if sleeps is not None else (lambda s: None)), pace=0)


def add_notice(nid="n1", sam_id=R0131, sol="36C24726R0131", label=None, bucket="interested", score=60,
               deadline_days=13, author="julio"):
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(
            notice_id=nid, sam_notice_id=sam_id, solicitation_number=sol, title="Augusta 5 Year Wheelchair Service",
            department="VETERANS AFFAIRS", type="Solicitation", base_type="Solicitation", set_aside_code="SDVOSBC",
            naics="238330", psc="Z2AA", pop_state="GA", link=f"https://sam.gov/opp/{sam_id}/view",
            response_deadline=NOW + timedelta(days=deadline_days), version=1, alert_version=1,
            content_hash="h", first_seen_at=NOW))
        conn.execute(insert(scores).values(
            notice_id=nid, profile_id="pardo-digital", score=score, bucket=bucket, track="flooring",
            resolved_state="GA", location_basis="pop", reasons=["+30 NAICS 238330"], rejected_by=None,
            notice_version=1, profile_hash="x", scored_at=NOW, lane="A", pursuit="bid", flags=[]))
        if label:
            conn.execute(insert(feedback).values(notice_id=nid, profile_id="pardo-digital", label=label,
                                                 author=author, created_at=NOW))


def watch_row(nid="n1"):
    with engine.connect() as conn:
        return conn.execute(select(notice_watch).where(notice_watch.c.notice_id == nid)).first()


# --------------------------------------------------------------- parsing ---

def test_sam_timestamps_with_bare_plus00_are_normalized():
    assert watcher.parse_sam_dt("2026-12-01T17:10:12.107+00") == \
        datetime(2026, 12, 1, 17, 10, 12, 107000, tzinfo=timezone.utc)
    assert watcher.parse_sam_dt("2026-12-01T17:10:12Z").hour == 17
    assert watcher.parse_sam_dt("2026-12-15T08:00:00-05:00") == datetime(2026, 12, 15, 13, tzinfo=timezone.utc)
    assert watcher.parse_sam_dt("not a date") is None


def test_two_chains_both_latest_pick_highest_index():
    hist = load("r0131_history")["history"]
    assert sum(1 for h in hist if h["latest"] == "1") == 2        # the recorded gotcha
    cur = watcher.current_version(hist)
    assert cur["opportunityId"] == R0131 and cur["index"] == "4"
    # order in the response must not matter
    assert watcher.current_version(list(reversed(hist)))["opportunityId"] == R0131


def test_versions_are_not_amendments():
    snap = watcher.snapshot(load("b0031_history")["history"], load("b0031_detail"),
                            watcher.resources_list(load("b0031_resources")), "36C24626B0031")
    assert len(snap["version_ids"]) == 21 and snap["modify_count"] == 19
    assert snap["amendment_number"] == 9 and snap["amendment_basis"] == "attachment"
    assert snap["amendment_verify"] is False
    # the attachment flagged deleted is not part of the snapshot
    assert not any("Bid Abstract" in a["name"] for a in snap["attachments"].values())
    # R0131 names no amendment: count the solicitation chain's modify versions and say "verify"
    snap = watcher.snapshot(load("r0131_history")["history"], load("r0131_detail"),
                            watcher.resources_list(load("r0131_resources")), "36C24726R0131")
    assert snap["amendment_number"] == 2 and snap["amendment_basis"] == "versions"
    assert snap["amendment_verify"] is True


@pytest.mark.parametrize("names,title,expected", [
    (["Amendment 0001.docx"], "", (1, "attachment")),
    (["Amendment _7.pdf", "Amendment P0002.pdf"], "", (7, "attachment")),
    (["36C24626B0031 0005.pdf"], "", (5, "attachment")),
    (["SF30 0003.pdf"], "", (3, "attachment")),
    (["Drawings Rev 06.pdf", "VAAR 852.219-75.pdf"], "Flooring Amendment 0002", (2, "title")),
    (["Solicitation.pdf"], "Flooring Replacement", (None, None)),
])
def test_amendment_number_sources(names, title, expected):
    assert watcher.amendment_number(names, title, "36C24626B0031") == expected


def test_deadline_date_only_is_1159_pm_et_low_confidence():
    due, conf, note = watcher.parse_deadline("2026-12-15", "America/New_York")
    assert due == datetime(2026, 12, 16, 4, 59, tzinfo=timezone.utc)      # 11:59 PM EST
    assert conf == "LOW" and "11:59 PM ET" in note
    due, conf, note = watcher.parse_deadline("2026-12-15T08:00:00-05:00", "America/New_York")
    assert due == datetime(2026, 12, 15, 13, tzinfo=timezone.utc) and conf == "HIGH" and note is None


def test_deadline_compared_as_instants_not_strings():
    base = watcher.snapshot(load("r0131_history")["history"], load("r0131_detail"),
                            watcher.resources_list(load("r0131_resources")))
    same = copy.deepcopy(base)
    same["response_deadline"] = "2026-12-15T08:00:00-05:00"      # = 13:00 UTC, different text
    assert base["response_deadline"] != same["response_deadline"]       # different strings...
    assert watcher.diff(base, same) == []
    moved = copy.deepcopy(base)
    moved["response_deadline"] = "2026-12-16T13:00:00+00:00"
    d = watcher.diff(base, moved)
    assert [x["kind"] for x in d] == ["deadline_changed"]
    assert "2026-12-15 8:00 AM ET -> 2026-12-16 8:00 AM ET" in d[0]["text"]


# ----------------------------------------------------------------- calls ---

def test_calls_use_accept_header_pacing_and_are_counted():
    add_notice()
    fake = FakeSam(routes(R0131, "r0131"))
    sleeps = []
    sam = watcher.SamClient(fake, samcalls.CallCounter(samcalls.KEYLESS), sleep=sleeps.append, pace=1.0)
    out = watcher.check_notice(sam, "n1")
    assert out["status"] == "OK"
    assert [u.rsplit("/", 1)[-1] for u, _ in fake.calls] == ["history", R0131, "resources"]
    assert all(h["Accept"] == "application/hal+json, application/json" for _, h in fake.calls)
    assert len(sleeps) == 2 and all(0 < s <= 1.0 for s in sleeps)       # >= 1 s apart
    assert sam.counter.stats()["calls"] == {"history": 1, "detail": 1, "resources": 1}
    assert samcalls.usage()[samcalls.KEYLESS]["history"]["calls"] == 1


def test_server_errors_are_retried_three_times():
    add_notice()
    r = routes(R0131, "r0131")
    hist_url = watcher.HISTORY_URL.format(id=R0131)
    r[hist_url] = [Resp(503), Resp(502), Resp(500), Resp(200, load("r0131_history"))]
    fake = FakeSam(r)
    sam = sam_client(fake)
    assert watcher.check_notice(sam, "n1")["status"] == "OK"
    assert sum(1 for u, _ in fake.calls if u == hist_url) == 4
    assert sam.counter.stats()["failures"] == {"history": 3}


# -------------------------------------------------------- baseline + 404 ---

def test_first_check_is_a_baseline_and_remembers_the_current_posting():
    add_notice(sam_id=R0131_PRESOL)          # we only knew the presolicitation id
    r = routes(R0131_PRESOL, "r0131", latest=R0131)
    out = watcher.check_notice(sam_client(FakeSam(r)), "n1")
    assert out["status"] == "OK" and out["diffs"] == [] and out["detail"] == "first check (baseline)"
    w = watch_row()
    assert w.sam_latest_id == R0131 and w.snapshot["set_aside"] == "SDVOSBC"
    assert w.deadline_confidence == "HIGH" and w.amendment_verify is True
    with engine.connect() as conn:
        assert conn.execute(select(opportunities.c.amendment_status)).scalar() == "OK"
        assert conn.execute(select(notice_aliases.c.notice_id)
                            .where(notice_aliases.c.sam_notice_id == R0131)).scalar() == "n1"


def test_history_404_is_unknown_never_no_change_and_is_retried():
    add_notice(sam_id="24f063dead374eec8fdaa4556a802e63", sol="20150PR270000020")
    fake = FakeSam({})                       # every URL -> the recorded 404
    sam = sam_client(fake)
    out = watcher.check_notice(sam, "n1")
    assert out["status"] == "UNKNOWN" and out["diffs"] == []
    assert "SAM history unavailable, amendment state UNKNOWN, not 'no change'" in out["detail"]
    assert "HTTP 404" in out["detail"]
    assert len(fake.calls) == 1              # a 404 is not retried; detail/resources not called
    w = watch_row()
    assert w.status == "UNKNOWN" and w.failures == 1 and w.snapshot is None
    with engine.connect() as conn:
        assert conn.execute(select(opportunities.c.amendment_status)).scalar() == "UNKNOWN"
    assert watcher.unknown_count() == 1
    # the next scan re-tries just the UNKNOWN ones
    assert [t["notice_id"] for t in watcher.tracked(load_profiles(), only_unknown=True)] == ["n1"]
    watcher.check_notice(sam, "n1")
    assert watch_row().failures == 2


def test_failed_resources_call_keeps_the_last_good_snapshot():
    add_notice()
    watcher.check_notice(sam_client(FakeSam(routes(R0131, "r0131"))), "n1")
    good = watch_row().snapshot
    r = routes(R0131, "r0131")
    r[watcher.RESOURCES_URL.format(id=R0131)] = Resp(500)
    out = watcher.check_notice(sam_client(FakeSam(r)), "n1")
    assert out["status"] == "UNKNOWN"
    assert "SAM attachment list unavailable" in out["detail"] and "not 'no change'" in out["detail"]
    assert watch_row().snapshot == good
    # SAM answers again: back to OK, compared with the last good snapshot
    assert watcher.check_notice(sam_client(FakeSam(routes(R0131, "r0131"))), "n1")["status"] == "OK"


# ------------------------------------------------------------------ diffs ---

def test_resources_diff_new_size_changed_and_removed():
    add_notice(sam_id=B0031, sol="36C24626B0031")
    watcher.check_notice(sam_client(FakeSam(routes(B0031, "b0031"))), "n1")
    res = load("b0031_resources")
    files = res["_embedded"]["opportunityAttachmentList"][0]["attachments"]
    by_name = {a["name"]: a for a in files}
    by_name["Amendment 9.pdf"]["size"] = 99999                         # same resourceId, new file
    files.remove(by_name["VAAR 852.219-75.pdf"])                       # removed
    files.append({**by_name["Amendment 8.pdf"], "resourceId": "new-rid-10", "name": "Amendment 10.pdf",
                  "size": 1234})                                       # new
    out = watcher.check_notice(sam_client(FakeSam(routes(B0031, "b0031", resources=res))), "n1")
    kinds = sorted(d["kind"] for d in out["diffs"])
    assert kinds == ["attachment_added", "attachment_removed", "attachment_size_changed"]
    texts = " | ".join(d["text"] for d in out["diffs"])
    assert "New attachment: Amendment 10.pdf" in texts
    assert "Attachment changed: Amendment 9.pdf (82503 -> 99999 bytes)" in texts
    assert "Attachment removed: VAAR 852.219-75.pdf" in texts
    assert out["status"] == "CHANGED" and watch_row().amendment_number == 10


def test_attachments_are_keyed_by_resource_id_not_position():
    add_notice(sam_id=B0031, sol="36C24626B0031")
    watcher.check_notice(sam_client(FakeSam(routes(B0031, "b0031"))), "n1")
    res = load("b0031_resources")
    res["_embedded"]["opportunityAttachmentList"][0]["attachments"].reverse()
    out = watcher.check_notice(sam_client(FakeSam(routes(B0031, "b0031", resources=res))), "n1")
    assert out["diffs"] == [] and out["status"] == "OK"


def test_version_setaside_title_description_link_and_cancel_diffs():
    add_notice()
    watcher.check_notice(sam_client(FakeSam(routes(R0131, "r0131"))), "n1")
    hist = load("r0131_history")
    hist["history"].insert(0, {**hist["history"][0], "opportunityId": "v5", "index": "5", "cancelNotice": "1"})
    hist["history"][1]["latest"] = "0"
    det = load("r0131_detail")
    det["data2"]["solicitation"]["setAside"] = "SBA"
    det["data2"]["title"] = "Augusta Wheelchair Service IDIQ (revised)"
    det["description"][0]["body"] = "<p>Please see attached amended Solicitation.</p>"
    res = load("r0131_resources")
    res["_embedded"]["opportunityAttachmentList"][0]["attachments"].append(
        {"resourceId": "link-1", "type": "link", "name": "PIEE bid portal", "uri": "https://piee.eb.mil/x"})
    r = routes(R0131, "r0131", history=hist, detail=det, resources=res, latest="v5")
    out = watcher.check_notice(sam_client(FakeSam(r)), "n1")
    kinds = [d["kind"] for d in out["diffs"]]
    assert kinds == ["new_version", "set_aside_changed", "title_changed", "description_changed",
                     "link_added", "cancelled"]
    assert out["status"] == "CANCELLED" and watch_row().sam_latest_id == "v5"


# ------------------------------------------------------- manual values ---

def test_manual_values_and_julio_labels_are_never_overwritten():
    add_notice(label="interested", author="julio")
    watcher.check_notice(sam_client(FakeSam(routes(R0131, "r0131"))), "n1")
    mine = datetime(2026, 12, 20, 17, tzinfo=timezone.utc)
    with engine.begin() as conn:
        conn.execute(update(notice_watch).values(manual_deadline=mine, manual_amendment_number=1,
                                                 manual_by="julio"))
        opp_deadline = conn.execute(select(opportunities.c.response_deadline)).scalar()
    det = load("r0131_detail")
    det["data2"]["solicitation"]["deadlines"]["response"] = "2026-12-22T08:00:00-05:00"
    out = watcher.check_notice(sam_client(FakeSam(routes(R0131, "r0131", detail=det))), "n1")
    d = out["diffs"][0]
    assert d["kind"] == "deadline_changed" and "your hand-entered date" in d["text"] and "was kept" in d["text"]
    w = watch_row()
    assert w.manual_deadline.replace(tzinfo=timezone.utc) == mine and w.manual_amendment_number == 1
    assert w.snapshot["response_deadline"].startswith("2026-12-22")          # SAM's value is reported
    with engine.connect() as conn:
        assert conn.execute(select(opportunities.c.response_deadline)).scalar() == opp_deadline
        fb = conn.execute(select(feedback.c.label, feedback.c.author)).all()
    assert [(f.label, f.author) for f in fb] == [("interested", "julio")]
    item = api_mod._watch_item("n1")
    assert item["amendment"] == {"number": 1, "source": "manual", "verify": False, "sam_number": 2}


def test_manual_values_api_is_for_people_only():
    add_notice()
    with TestClient(api_mod.app, base_url=ORIGIN) as c:
        r = c.put("/opportunities/n1/manual", json={"amendment_number": 3}, headers=BOT)
        assert r.status_code == 403
        api_mod.limiter.reset("testclient")
        c.post("/auth/login", json={"password": TEST_PASSWORD}, headers={"Origin": ORIGIN})
        r = c.put("/opportunities/n1/manual", headers={"Origin": ORIGIN},
                  json={"response_deadline": "2026-12-20T12:00:00-05:00", "amendment_number": 3})
        assert r.status_code == 200, r.text
        item = r.json()["item"]
        assert item["manual_amendment_number"] == 3 and item["manual_deadline"].startswith("2026-12-20T17:00")
        r = c.put("/opportunities/n1/manual", headers={"Origin": ORIGIN}, json={"clear": ["amendment_number"]})
        assert r.json()["item"]["manual_amendment_number"] is None
        assert r.json()["item"]["manual_deadline"] is not None
        assert c.get("/opportunities/n1", headers=BOT).json()["watch"]["manual_by"]


# ------------------------------------------------------------ full run ---

@pytest.fixture
def channels(monkeypatch):
    sent = {"webhook": [], "email": []}
    monkeypatch.setattr(settings, "webhook_url", "https://bots.example.test/hook")
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.test")
    monkeypatch.setattr(notify, "send_webhook", lambda body: sent["webhook"].append(body) or (True, "HTTP 204"))
    monkeypatch.setattr(notify, "send_email", lambda to, subject, rows, intro="": sent["email"].append(
        (to, subject, rows, intro)) or (True, "sent"))
    reread = []
    monkeypatch.setattr(documents, "run", lambda profiles, notice_ids=None, client=None, sam_ids=None, **k:
                        reread.append((notice_ids, sam_ids)) or {"checked": 1, "files_read": 1, "errors": 0})
    sent["reread"] = reread
    return sent


def _changed_resources():
    res = load("r0131_resources")
    res["_embedded"]["opportunityAttachmentList"][0]["attachments"].append(
        {"resourceId": "amd1", "type": "file", "name": "Amendment 0001.pdf", "size": 5000,
         "postedDate": "2026-12-02T15:00:00.000+00:00", "deletedFlag": "0", "accessLevel": "public"})
    return res


def test_run_alerts_labelled_notices_and_only_logs_the_rest(channels):
    add_notice("lab", label="bid", score=40, bucket="maybe")               # label-tracked -> alert
    add_notice("auto", score=62)                                           # score-tracked -> log only
    add_notice("passed", label="not_interested", score=70)                 # not tracked
    add_notice("old", deadline_days=-3)                                    # > 1 day past deadline
    fake = FakeSam(routes(R0131, "r0131"))
    first = watcher.run(load_profiles(), client=fake, sleep=lambda s: None, pace=0)
    assert first["tracked"] == 2 and first["baseline"] == 2 and first["revalidation_alerts"] == 0
    assert channels["webhook"] == []
    fake = FakeSam(routes(R0131, "r0131", resources=_changed_resources()))
    out = watcher.run(load_profiles(), client=fake, sleep=lambda s: None, pace=0)
    assert out["changed"] == 2 and out["revalidation_alerts"] == 1 and out["logged_only"] == 1
    assert out["keyless"]["calls"] == {"history": 2, "detail": 2, "resources": 2}
    (hook,) = channels["webhook"]
    assert hook["event"] == "opportunity.updated" and hook["alert_label"] == "Amendment to 36C24726R0131"
    assert hook["notice_id"] == "lab" and hook["revalidation_required"] is True
    assert hook["diffs"] == [{"kind": "attachment_added", "text": "New attachment: Amendment 0001.pdf"}]
    assert hook["amendment"]["number"] == 1 and hook["amendment"]["source"] == "attachment"
    ((to, subject, rows, intro),) = channels["email"]
    assert subject == "[pardo-digital] RE-VALIDATION REQUIRED: Amendment to 36C24726R0131"
    assert "New attachment: Amendment 0001.pdf" in intro and to == ["julio@pardodigital.com"]
    # new attachments are read again for both, from the current SAM posting
    (ids, sam_ids), = channels["reread"]
    assert sorted(ids) == ["auto", "lab"] and sam_ids["lab"] == R0131
    assert out["rescore"] is True
    with engine.connect() as conn:
        ev = {r.notice_id: r for r in conn.execute(select(watch_events))}
    assert ev["lab"].revalidate is True and ev["lab"].webhook_status == "sent"
    assert ev["auto"].revalidate is False and ev["auto"].email_status == "skipped"
    assert "logged only" in ev["auto"].detail


def test_failed_alert_is_sent_again_next_run(channels, monkeypatch):
    add_notice("lab", label="interested")
    watcher.run(load_profiles(), client=FakeSam(routes(R0131, "r0131")), pace=0)
    monkeypatch.setattr(notify, "send_webhook", lambda body: (False, "HTTP 502"))
    out = watcher.run(load_profiles(), client=FakeSam(routes(R0131, "r0131", resources=_changed_resources())),
                      pace=0)
    assert out["alerts_failed"] == 1
    monkeypatch.setattr(notify, "send_webhook", lambda body: channels["webhook"].append(body) or (True, "ok"))
    out = watcher.run(load_profiles(), client=FakeSam(routes(R0131, "r0131", resources=_changed_resources())),
                      pace=0)
    assert out["resent"] == 1 and len(channels["webhook"]) == 1
    assert len(channels["email"]) == 1                   # only the failed webhook was sent again
    with engine.connect() as conn:
        assert conn.execute(select(watch_events.c.webhook_status)).scalar() == "sent"


def test_cycle_runs_the_watcher_daily_then_only_unknowns(channels, monkeypatch):
    add_notice("lab", label="interested", sam_id="24f063dead374eec8fdaa4556a802e63")
    calls = []
    real = watcher.run
    monkeypatch.setattr(watcher, "run", lambda profiles, **k: calls.append(k) or real(
        profiles, client=FakeSam({}), pace=0, **k))
    monkeypatch.setattr(cycle.ingest, "ingest_bulk", lambda: {"skipped": True})
    cycle.run_cycle(use_api=False, trigger="test")
    assert calls == [{}]
    assert watcher.due() is False
    cycle.run_cycle(use_api=False, trigger="test")
    assert calls[-1] == {"only_unknown": True}            # the 404 notice is re-tried every scan
    with engine.connect() as conn:
        stats = conn.execute(select(runs.c.stats).where(runs.c.job == "cycle").order_by(runs.c.id.desc())).scalar()
    assert stats["watch"]["unknown"] == 1


def test_system_and_digest_show_unknown_state(channels):
    add_notice("lab", label="interested", sam_id="24f063dead374eec8fdaa4556a802e63")
    watcher.run(load_profiles(), client=FakeSam({}), pace=0)
    with TestClient(api_mod.app, base_url=ORIGIN) as c:
        s = c.get("/system", headers=BOT).json()
        w = c.get("/opportunities/lab/watch", headers=BOT).json()["item"]
    assert s["amendment_unknown"] == 1
    assert s["watch"]["by_status"] == {"UNKNOWN": 1}
    assert s["watch"]["last_daily"]["unknown"] == 1
    assert any("amendment state UNKNOWN, not 'no change'" in x for x in s["scan_warnings"])
    assert w["status"] == "UNKNOWN" and "not 'no change'" in w["status_detail"]
    assert "1 tracked notice UNKNOWN on SAM.gov" in health.digest_line()


# ------------------------------------------------------------- profile ---

def test_check_profile_validates_the_watch_block():
    profile = load_profiles()["pardo-digital"]
    assert profile_check.check({k: v for k, v in profile.items() if not k.startswith("_")})[0] == []
    bad = {**profile, "watch": {"enabled": "yes", "track_labels": ["intrested"], "grace_days": -1, "colour": 1}}
    errors = profile_check.check({k: v for k, v in bad.items() if not k.startswith("_")})[0]
    text = " | ".join(errors)
    assert "watch.enabled" in text and "intrested" in text and "watch.grace_days" in text and "colour" in text


def test_failed_webhook_retry_does_not_re_send_the_email(channels, monkeypatch):
    """RE-VALIDATION: a failing bot webhook used to re-send the email on every watcher run."""
    add_notice("lab", label="interested")
    watcher.run(load_profiles(), client=FakeSam(routes(R0131, "r0131")), pace=0)
    monkeypatch.setattr(notify, "send_webhook", lambda body: (False, "HTTP 401 bad signature"))
    changed = lambda: FakeSam(routes(R0131, "r0131", resources=_changed_resources()))  # noqa: E731
    watcher.run(load_profiles(), client=changed(), pace=0)
    for _ in range(3):
        watcher.run(load_profiles(), client=changed(), pace=0)
    assert len(channels["email"]) == 1
    with engine.connect() as conn:
        ev = conn.execute(select(watch_events)).one()
    assert (ev.email_status, ev.email_attempts, ev.webhook_status, ev.webhook_attempts) == ("sent", 1, "failed", 4)


def test_failed_email_retry_does_not_re_send_the_webhook(channels, monkeypatch):
    add_notice("lab", label="interested")
    watcher.run(load_profiles(), client=FakeSam(routes(R0131, "r0131")), pace=0)
    monkeypatch.setattr(notify, "send_email", lambda *a, **k: (False, "SMTP down"))
    changed = lambda: FakeSam(routes(R0131, "r0131", resources=_changed_resources()))  # noqa: E731
    watcher.run(load_profiles(), client=changed(), pace=0)
    monkeypatch.setattr(notify, "send_email", lambda to, subject, rows, intro="": channels["email"].append(
        (to, subject, rows, intro)) or (True, "sent"))
    out = watcher.run(load_profiles(), client=changed(), pace=0)
    assert out["resent"] == 1 and len(channels["email"]) == 1 and len(channels["webhook"]) == 1
    watcher.run(load_profiles(), client=changed(), pace=0)
    assert len(channels["email"]) == 1 and len(channels["webhook"]) == 1


def test_revalidation_email_digest_mode(channels, monkeypatch):
    monkeypatch.setattr(settings, "alert_emails", "revalidation:digest")
    add_notice("lab", label="interested")
    watcher.run(load_profiles(), client=FakeSam(routes(R0131, "r0131")), pace=0)
    watcher.run(load_profiles(), client=FakeSam(routes(R0131, "r0131", resources=_changed_resources())), pace=0)
    assert channels["email"] == [] and len(channels["webhook"]) == 1
    text, mark = watcher.digest_pending("pardo-digital")
    assert "Amendment to 36C24726R0131" in text and "Amendment 0001.pdf" in text
    mark()
    assert watcher.digest_pending("pardo-digital")[0] == ""
