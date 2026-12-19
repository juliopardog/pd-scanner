"""Tier-2 upgrades: auto-close past-deadline bids (scanner/autoclose.py), GONE for SAM
notices that keep answering 404 (scanner/watcher.py), and debounced status.decided
webhooks (scanner/subscriptions.py).

Clock-safe: every time is built from utcnow() plus an offset, or passed as `now=`.
No network: SAM answers come from a fake client, webhook POSTs are captured.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select, update

from conftest import BOT_TOKEN, OWNER_TOKEN, TEST_PASSWORD
from scanner import autoclose, health, profile_check, subscriptions, watcher
from scanner import readiness as rd
from scanner.api import app
from scanner.cli import main as cli_main
from scanner.config import load_profiles
from scanner.db import (
    bot_deliveries, bot_events, engine, feedback, init_db, metadata, notice_watch, opportunities,
    opportunity_hygiene_audit, opportunity_readiness, scores, submitted_bids, utcnow,
)

PID = "pardo-digital"
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
OWNER = {"Authorization": f"Bearer {OWNER_TOKEN}"}


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    init_db()
    yield


def add_lead(nid, *, label=None, hours=None, deadline=None, now=None, sam_id=None):
    """A scored lead; `hours` puts the posted deadline that far from `now` (negative = past)."""
    now = now or utcnow()
    if hours is not None:
        deadline = now + timedelta(hours=hours)
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(
            notice_id=nid, sam_notice_id=sam_id or nid, solicitation_number=f"SOL-{nid.upper()}",
            title=f"Lead {nid}", department="DEPT OF DEFENSE", subtier="AIR FORCE", type="Solicitation",
            base_type="Solicitation", set_aside_code="SDVOSBC", naics="541519", pop_state="GA",
            response_deadline=deadline, version=1, alert_version=1, content_hash=f"h-{nid}",
            first_seen_at=now - timedelta(days=5), updated_at=now - timedelta(days=1)))
        conn.execute(insert(scores).values(
            notice_id=nid, profile_id=PID, score=70, bucket="interested", track="cloud_it", resolved_state="GA",
            location_basis="pop", reasons=["+30 NAICS"], rejected_by=None, notice_version=1, profile_hash="x",
            scored_at=now, lane="A", pursuit="bid", flags=[]))
        if label:
            conn.execute(insert(feedback).values(notice_id=nid, profile_id=PID, label=label, author="julio",
                                                 created_at=now - timedelta(days=4)))
    return nid


def count(table):
    with engine.connect() as conn:
        return conn.execute(select(func.count()).select_from(table)).scalar()


def state(nid):
    with engine.connect() as conn:
        return conn.execute(select(opportunity_readiness).where(opportunity_readiness.c.notice_id == nid)).first()


def audit_rows(nid=None):
    q = select(opportunity_hygiene_audit).order_by(opportunity_hygiene_audit.c.id)
    if nid:
        q = q.where(opportunity_hygiene_audit.c.notice_id == nid)
    with engine.connect() as conn:
        return conn.execute(q).all()


def latest_label(nid):
    with engine.connect() as conn:
        return conn.execute(select(feedback.c.label).where(feedback.c.notice_id == nid)
                            .order_by(feedback.c.id.desc()).limit(1)).scalar()


# =============================================================== 1. auto-close ===

def seed_board(now):
    add_lead("exp-bid", label="bid", hours=-48, now=now)
    add_lead("exp-preparing", label="preparing", hours=-30, now=now)        # alias of bid
    add_lead("exp-review", label="review", hours=-72, now=now)              # alias of research
    add_lead("exp-interested", label="interested", hours=-200, now=now)
    add_lead("in-grace", label="bid", hours=-10, now=now)
    add_lead("future", label="bid", hours=10, now=now)
    add_lead("no-deadline", label="bid", now=now)
    add_lead("submitted", label="bid", hours=-48, now=now)
    add_lead("closed-nobid", label="no_bid", hours=-48, now=now)
    add_lead("closed-lost", label="lost", hours=-48, now=now)
    add_lead("won", label="won", hours=-48, now=now)
    add_lead("unlabelled", hours=-48, now=now)
    with engine.begin() as conn:
        conn.execute(insert(submitted_bids).values(notice_id="submitted", profile_id=PID,
                                                   submitted_on=(now - timedelta(days=3)).date().isoformat(),
                                                   created_by="julio", created_at=now - timedelta(days=3)))


EXPIRED = {"exp-bid", "exp-preparing", "exp-review", "exp-interested"}


def test_auto_close_archives_only_expired_active_unsubmitted_bids():
    now = utcnow()
    seed_board(now)
    opps, fbs = count(opportunities), count(feedback)
    labels = {nid: latest_label(nid) for nid in ("exp-bid", "exp-preparing", "won", "submitted")}
    out = autoclose.run(now=now)
    assert out["closed"] == 4 and {i["notice_id"] for i in out["close"]} == EXPIRED
    for nid in EXPIRED:
        s = state(nid)
        assert s.hygiene_archived and s.archived_by == autoclose.ACTOR
        assert "passed" in s.archive_reason and "not marked submitted" in s.archive_reason
        rows = audit_rows(nid)
        assert [(r.action, r.actor, r.actor_kind) for r in rows] == [("archive", autoclose.ACTOR, "local")]
        assert rows[0].previous_status == latest_label(nid)
    for nid in ("in-grace", "future", "no-deadline", "submitted", "closed-nobid", "closed-lost", "won",
                "unlabelled"):
        s = state(nid)
        assert s is None or not s.hygiene_archived, nid
        assert audit_rows(nid) == []
    # Nothing deleted, no status changed, no bot woken.
    assert (count(opportunities), count(feedback)) == (opps, fbs)
    assert {nid: latest_label(nid) for nid in labels} == labels
    assert count(bot_events) == 0
    # Readiness moves them to the archived list; Opportunities still lists them.
    board = rd.board(now=now)
    assert EXPIRED <= {i["notice_id"] for i in board["archived_items"]}
    assert not EXPIRED & {i["notice_id"] for i in board["items"]}


def test_auto_close_reason_names_the_deadline_and_status():
    now = utcnow()
    add_lead("a", label="bid", hours=-50, now=now)
    item = autoclose.plan(now=now)["close"][0]
    assert rd.format_et(now - timedelta(hours=50)) in item["reason"]
    assert "still Bid" in item["reason"] and "Restore it from Readiness" in item["reason"]


def test_auto_close_dry_run_writes_nothing_and_run_is_idempotent():
    now = utcnow()
    seed_board(now)
    dry = autoclose.run(now=now, dry_run=True)
    assert dry["dry_run"] and dry["closed"] == 0 and {i["notice_id"] for i in dry["close"]} == EXPIRED
    assert count(opportunity_readiness) == 0 and count(opportunity_hygiene_audit) == 0
    assert autoclose.run(now=now)["closed"] == 4
    audits = count(opportunity_hygiene_audit)
    again = autoclose.run(now=now + timedelta(hours=1))
    assert again["closed"] == 0 and again["close"] == [] and again["restore"] == []
    assert count(opportunity_hygiene_audit) == audits


def test_grace_hours_by_argument_and_env(monkeypatch):
    now = utcnow()
    add_lead("a", label="bid", hours=-48, now=now)
    assert autoclose.plan(now=now, grace=72)["close"] == []
    monkeypatch.setenv("SCANNER_AUTO_CLOSE_GRACE_HOURS", "72")
    assert autoclose.grace_hours() == 72 and autoclose.plan(now=now)["close"] == []
    monkeypatch.setenv("SCANNER_AUTO_CLOSE_GRACE_HOURS", "12")
    assert [i["notice_id"] for i in autoclose.plan(now=now)["close"]] == ["a"]
    monkeypatch.delenv("SCANNER_AUTO_CLOSE_GRACE_HOURS")
    assert autoclose.grace_hours() == rd.STALE_AFTER_HOURS == 24


def test_manual_due_date_wins_over_the_posted_one():
    now = utcnow()
    add_lead("posted-past", label="bid", hours=-48, now=now)
    add_lead("posted-future", label="bid", hours=48, now=now)
    with engine.begin() as conn:
        conn.execute(insert(notice_watch).values(notice_id="posted-past", manual_deadline=now + timedelta(days=2)))
        conn.execute(insert(notice_watch).values(notice_id="posted-future", manual_deadline=now - timedelta(days=2)))
    close = autoclose.plan(now=now)["close"]
    assert [i["notice_id"] for i in close] == ["posted-future"]
    assert close[0]["deadline_source"] == "manual" and "your due date" in close[0]["reason"]


def test_a_human_restore_after_the_deadline_is_respected():
    now = utcnow()
    add_lead("a", label="bid", hours=-48, now=now)
    autoclose.run(now=now)
    rd.restore("a", "julio", "owner", reason="still waiting on the CO", now=now + timedelta(hours=1))
    for later in (2, 48, 500):
        assert autoclose.run(now=now + timedelta(hours=later))["closed"] == 0
    assert not state("a").hygiene_archived
    assert [r.action for r in audit_rows("a")] == ["archive", "restore"]


def test_a_restore_before_a_later_deadline_does_not_block_closing():
    now = utcnow()
    add_lead("a", label="bid", hours=-48, now=now)
    autoclose.run(now=now)
    rd.restore("a", "julio", "owner", now=now + timedelta(hours=1))
    # An amendment then moves the deadline past that restore, and it lapses too.
    with engine.begin() as conn:
        conn.execute(update(opportunities).where(opportunities.c.notice_id == "a")
                     .values(response_deadline=now + timedelta(days=3)))
    assert autoclose.run(now=now + timedelta(days=3, hours=12))["closed"] == 0      # inside the grace
    assert autoclose.run(now=now + timedelta(days=5))["closed"] == 1
    assert state("a").archived_by == autoclose.ACTOR


def test_extended_deadline_restores_only_bids_auto_close_archived():
    now = utcnow()
    add_lead("auto", label="bid", hours=-48, now=now)
    add_lead("human", label="bid", hours=-48, now=now)
    rd.archive("human", "julio", "owner", reason="done with it", now=now)
    autoclose.run(now=now)
    assert state("auto").archived_by == autoclose.ACTOR and state("human").archived_by == "julio"
    with engine.begin() as conn:      # an amendment extends both deadlines
        conn.execute(update(opportunities).values(response_deadline=now + timedelta(days=7)))
    out = autoclose.run(now=now + timedelta(hours=1))
    assert out["restored"] == 1 and [i["notice_id"] for i in out["restore"]] == ["auto"]
    assert not state("auto").hygiene_archived and state("auto").restored_by == autoclose.ACTOR
    assert state("human").hygiene_archived                       # a person's archive stays
    last = audit_rows("auto")[-1]
    assert (last.action, last.actor) == ("restore", autoclose.ACTOR) and "in the future again" in last.reason
    # Once the new deadline lapses too, it closes again (its restore was the job's own).
    assert autoclose.run(now=now + timedelta(days=9))["closed"] == 1


def test_status_changed_while_archived_is_not_auto_restored():
    now = utcnow()
    add_lead("a", label="bid", hours=-48, now=now)
    autoclose.run(now=now)
    with engine.begin() as conn:
        conn.execute(insert(feedback).values(notice_id="a", profile_id=PID, label="lost", author="julio",
                                             created_at=now + timedelta(minutes=5)))
        conn.execute(update(opportunities).values(response_deadline=now + timedelta(days=7)))
    assert autoclose.run(now=now + timedelta(hours=1))["restore"] == []
    assert state("a").hygiene_archived


def test_close_expired_cli(capsys):
    now = utcnow()
    add_lead("cli-old", label="bid", hours=-72, now=now)
    add_lead("cli-new", label="bid", hours=72, now=now)
    cli_main(["close-expired", "--dry-run"])
    out = capsys.readouterr().out
    assert "Would close 1" in out and "cli-old" in out and "cli-new" not in out and "nothing was written" in out
    assert count(opportunity_hygiene_audit) == 0
    cli_main(["close-expired", "--grace-hours", "100"])
    assert "Closed 0" in capsys.readouterr().out
    cli_main(["close-expired"])
    assert "Closed 1" in capsys.readouterr().out
    assert state("cli-old").hygiene_archived and count(opportunity_hygiene_audit) == 1


def test_cycle_runs_auto_close(monkeypatch):
    """The scan cycle runs it (local only) and a failure never stops the cycle."""
    from scanner import cycle
    now = utcnow()
    add_lead("a", label="bid", hours=-72, now=now)
    calls = []
    monkeypatch.setattr(autoclose, "run", lambda dry_run=False: calls.append(dry_run) or
                        {"closed": 1, "restored": 0, "grace_hours": 24.0, "close": [{"notice_id": "a"}],
                         "restore": []})
    for name in ("ingest_bulk",):
        monkeypatch.setattr(cycle.ingest, name, lambda *a, **k: {})
    monkeypatch.setattr(cycle.scoring, "score_all", lambda *a, **k: {})
    monkeypatch.setattr(cycle.gate, "run", lambda *a, **k: {})
    monkeypatch.setattr(cycle.gate, "site_visit_alerts", lambda *a, **k: {})
    monkeypatch.setattr(cycle.value, "run", lambda *a, **k: {})
    monkeypatch.setattr(cycle.linecard, "run", lambda *a, **k: {})
    monkeypatch.setattr(cycle.deadlines, "run", lambda *a, **k: {})
    monkeypatch.setattr(cycle.notify, "run", lambda *a, **k: {})
    out = cycle.run_cycle(use_api=False, read_documents=False, dry_run=True, trigger="test")
    assert calls == [True] and out["auto_close"]["closed_ids"] == ["a"]
    monkeypatch.setattr(autoclose, "run", lambda dry_run=False: 1 / 0)
    out = cycle.run_cycle(use_api=False, read_documents=False, dry_run=True, trigger="test")
    assert str(out["auto_close"]).startswith("error: ZeroDivisionError")
    monkeypatch.setenv("SCANNER_AUTO_CLOSE", "0")
    out = cycle.run_cycle(use_api=False, read_documents=False, dry_run=True, trigger="test")
    assert "auto_close" not in out


# ===================================================== 2. SAM 404 -> GONE watch ===

STUCK = "cc7069fb198a403586dab4d23cd2527b"


class Resp:
    def __init__(self, status, body=None):
        self.status_code, self._body = status, body

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FakeSam:
    """Every URL answers `status` unless a route says otherwise; `status=None` raises a timeout."""

    def __init__(self, status=404, routes=None):
        self.status, self.routes, self.calls = status, dict(routes or {}), []

    def get(self, url, headers=None):
        self.calls.append(url)
        if url in self.routes:
            return self.routes[url]
        if self.status is None:
            raise httpx.ReadTimeout("timed out")
        return Resp(self.status, {"message": "not found"} if self.status == 404 else None)

    def close(self):
        pass


def ok_routes(sam_id):
    hist = {"history": [{"opportunityId": sam_id, "index": 1, "latest": "1", "procurementType": "k",
                         "postedDate": "2026-01-05T10:00:00+00"}]}
    detail = {"data2": {"title": "Cloud licenses", "type": "Solicitation",
                        "solicitation": {"deadlines": {"response": "2099-01-01T17:00:00-05:00"}}},
              "description": [{"body": "Renew licenses."}]}
    return {watcher.HISTORY_URL.format(id=sam_id): Resp(200, hist),
            watcher.DETAIL_URL.format(id=sam_id): Resp(200, detail),
            watcher.RESOURCES_URL.format(id=sam_id): Resp(200, {"_embedded": {"opportunityAttachmentList": []}})}


@pytest.fixture
def quiet(monkeypatch):
    from scanner import documents
    monkeypatch.setattr(documents, "run", lambda *a, **k: {"checked": 0, "files_read": 0, "errors": 0})
    monkeypatch.delenv("SCANNER_WATCH_NOT_FOUND_ARCHIVE_AFTER", raising=False)


def run_watch(fake, **kw):
    return watcher.run(load_profiles(), client=fake, pace=0, **kw)


def watch(nid):
    with engine.connect() as conn:
        return conn.execute(select(notice_watch).where(notice_watch.c.notice_id == nid)).first()


def amendment_status(nid):
    with engine.connect() as conn:
        return conn.execute(select(opportunities.c.amendment_status)
                            .where(opportunities.c.notice_id == nid)).scalar()


def test_three_404s_in_a_row_set_the_watch_gone(quiet):
    add_lead("n1", label="bid", hours=24 * 10)
    fake = FakeSam(404)
    for i in (1, 2):
        stats = run_watch(fake, notice_ids=["n1"])
        w = watch("n1")
        assert (w.status, w.not_found_count, w.failures) == ("UNKNOWN", i, i)
        assert amendment_status("n1") == "UNKNOWN" and watcher.unknown_count() == 1
        assert stats["unknown"] == 1 and stats["gone"] == 0
    stats = run_watch(fake, notice_ids=["n1"])
    w = watch("n1")
    assert (w.status, w.not_found_count) == ("GONE", 3) and w.gone_at is not None
    assert "not found" in w.status_detail and "(HTTP 404)" in w.status_detail
    assert stats["gone"] == 1 and stats["archived_not_found"] == ["n1"]
    assert amendment_status("n1") == "GONE" and watcher.unknown_count() == 0
    sh = health.scan_health(PID)
    assert sh["amendment_unknown"] == 0 and not any("UNKNOWN" in x for x in sh["warnings"])
    assert "UNKNOWN" not in health.digest_line()
    ws = sh["watch"]
    assert ws["gone_count"] == 1 and ws["gone"][0]["notice_id"] == "n1" and ws["gone"][0]["not_found_checks"] == 3
    assert ws["unknown"] == [] and "stopped checking" in ws["gone_note"]


def test_gone_watch_is_not_polled_by_daily_unknown_or_sync_runs(quiet):
    add_lead("n1", label="bid", hours=24 * 10)
    fake = FakeSam(404)
    for _ in range(3):
        run_watch(fake)                     # the daily run tracks the labelled bid
    assert watch("n1").status == "GONE"
    fake.calls.clear()
    assert watcher.tracked(load_profiles()) == []
    assert watcher.tracked(load_profiles(), only_unknown=True) == []
    assert watcher.sync_due(load_profiles(), now=utcnow() + timedelta(days=1)) == 0
    run_watch(fake)
    run_watch(fake, only_unknown=True)
    run_watch(fake, sync=True)
    assert fake.calls == []


def test_timeouts_and_5xx_never_count_toward_gone(quiet):
    add_lead("n1", label="bid", hours=24 * 10)
    for fake in (FakeSam(503), FakeSam(None), FakeSam(500)):
        for _ in range(2):
            run_watch(fake, notice_ids=["n1"])
    w = watch("n1")
    assert (w.status, w.not_found_count, w.failures) == ("UNKNOWN", 0, 6)
    # A 5xx breaks a run of 404s.
    for status in (404, 404, 503, 404):
        run_watch(FakeSam(status), notice_ids=["n1"])
    w = watch("n1")
    assert (w.status, w.not_found_count) == ("UNKNOWN", 1)


def test_410_counts_like_404_and_the_threshold_is_configurable(quiet, monkeypatch):
    add_lead("n1", label="bid", hours=24 * 10)
    monkeypatch.setenv("SCANNER_WATCH_NOT_FOUND_ARCHIVE_AFTER", "2")
    run_watch(FakeSam(410), notice_ids=["n1"])
    run_watch(FakeSam(410), notice_ids=["n1"])
    assert watch("n1").status == "GONE"
    add_lead("n2", label="bid", hours=24 * 10)
    monkeypatch.setenv("SCANNER_WATCH_NOT_FOUND_ARCHIVE_AFTER", "0")     # 0 = never
    for _ in range(5):
        run_watch(FakeSam(404), notice_ids=["n2"])
    assert watch("n2").status == "UNKNOWN" and watch("n2").not_found_count == 5
    monkeypatch.delenv("SCANNER_WATCH_NOT_FOUND_ARCHIVE_AFTER")
    assert watcher.gone_after(load_profiles()) == 3
    assert watcher.gone_after({"p": {"watch": {"not_found_archive_after": 5}}}) == 5


def test_rows_stuck_unknown_from_before_are_set_gone_without_a_sam_call(quiet):
    add_lead(STUCK, label="bid", hours=24 * 10)
    add_lead("flaky", label="bid", hours=24 * 10)
    add_lead("young", label="bid", hours=24 * 10)
    now = utcnow()
    snap = {"latest_id": STUCK, "cancelled": False}
    with engine.begin() as conn:
        conn.execute(insert(notice_watch).values(
            notice_id=STUCK, status="UNKNOWN", failures=14, snapshot=snap, last_ok_at=now - timedelta(days=20),
            status_detail="SAM history unavailable, amendment state UNKNOWN, not 'no change' (HTTP 404)"))
        conn.execute(insert(notice_watch).values(
            notice_id="flaky", status="UNKNOWN", failures=14,
            status_detail="SAM history unavailable, amendment state UNKNOWN, not 'no change' (HTTP 503)"))
        conn.execute(insert(notice_watch).values(
            notice_id="young", status="UNKNOWN", failures=2,
            status_detail="SAM history unavailable, amendment state UNKNOWN, not 'no change' (HTTP 404)"))
        conn.execute(update(opportunities).values(amendment_status="UNKNOWN"))
    opps = count(opportunities)
    fake = FakeSam(404)
    stats = run_watch(fake, only_unknown=True)
    assert not any(STUCK in u for u in fake.calls)                 # no SAM call for the stuck row
    w = watch(STUCK)
    assert (w.status, w.not_found_count) == ("GONE", 14) and w.snapshot == snap and w.gone_at is not None
    assert amendment_status(STUCK) == "GONE"
    # "young" had 2 legacy 404 failures: this run's 404 makes 3. "flaky" failed with 503s before,
    # so only this 404 counts.
    assert stats["archived_not_found"] == [STUCK, "young"]
    assert (watch("young").status, watch("young").not_found_count) == ("GONE", 3)
    assert (watch("flaky").status, watch("flaky").not_found_count) == ("UNKNOWN", 1)
    assert watcher.unknown_count() == 1 and count(opportunities) == opps


def test_manual_check_revives_a_gone_watch_when_sam_answers(quiet):
    add_lead("n1", label="bid", hours=24 * 10, sam_id="samid1")
    fake = FakeSam(404, ok_routes("samid1"))
    run_watch(fake, notice_ids=["n1"])                  # a good baseline first
    base = watch("n1").snapshot
    assert watch("n1").status == "OK" and base
    gone = FakeSam(404)
    for _ in range(3):
        run_watch(gone, notice_ids=["n1"])
    w = watch("n1")
    assert w.status == "GONE" and w.snapshot == base     # the last good snapshot is kept
    gone_at = w.gone_at
    run_watch(FakeSam(None), notice_ids=["n1"])           # a timeout tells nothing new
    assert watch("n1").status == "GONE" and watch("n1").not_found_count == 3
    run_watch(gone, notice_ids=["n1"])                    # still 404: stays GONE, same gone_at
    assert watch("n1").status == "GONE" and watch("n1").gone_at == gone_at
    stats = run_watch(fake, notice_ids=["n1"])            # SAM answers again
    w = watch("n1")
    assert stats["ok"] == 1 and (w.status, w.not_found_count, w.failures, w.gone_at) == ("OK", 0, 0, None)
    assert amendment_status("n1") == "OK"
    assert watcher.tracked(load_profiles())                # back in the daily run


def test_manual_check_endpoint_still_checks_a_gone_notice(quiet, monkeypatch):
    add_lead("n1", label="bid", hours=24 * 10, sam_id="samid1")
    for _ in range(3):
        run_watch(FakeSam(404), notice_ids=["n1"])
    fake = FakeSam(404, ok_routes("samid1"))
    real = watcher.run
    monkeypatch.setattr(watcher, "run", lambda profiles, notice_ids=None, **k:
                        real(profiles, notice_ids=notice_ids, client=fake, pace=0))
    origin = "https://testserver"
    with TestClient(app, base_url=origin) as c:          # only a signed-in person may ask
        c.post("/auth/login", json={"password": TEST_PASSWORD}, headers={"Origin": origin})
        r = c.post("/opportunities/n1/watch/check", headers={"Origin": origin})
    assert r.status_code == 200 and r.json()["item"]["status"] == "OK" and fake.calls


def test_profile_check_accepts_not_found_archive_after():
    assert profile_check._check_watch({"not_found_archive_after": 3}) == []
    assert profile_check._check_watch({"not_found_archive_after": 0}) == []
    assert profile_check._check_watch({"not_found_archive_after": -1})
    assert profile_check._check_watch({"not_found_archive_after": "3"})


# ============================================ 3. debounced status.decided webhooks ===

URL_A, URL_B = "https://writer.example/hook", "https://board.example/hook"


@pytest.fixture
def hook(monkeypatch):
    sent = []
    monkeypatch.setattr(subscriptions, "_post",
                        lambda url, body, headers: (sent.append((url, body, headers)) or (True, "HTTP 204")))
    monkeypatch.delenv("SCANNER_WEBHOOK_DEBOUNCE_SECONDS", raising=False)
    monkeypatch.delenv("WEBHOOK_DEBOUNCE_SECONDS", raising=False)
    return sent


def sub(bot="bid-writer", url=URL_A, events=("status.decided", "fact.added")):
    return subscriptions.subscribe(bot, url, list(events))


def emit(event="status.decided", nid="n1", n=1, actor="julio"):
    ids = []
    with engine.begin() as conn:
        for i in range(n):
            ids.append(subscriptions.emit(conn, event, f"{nid}-{i}" if n > 1 else nid, actor,
                                          payload={"proposal": {"id": i, "status": "bid"}}))
    return ids


def verify(headers, body, secret):
    assert headers["X-Hub-Signature-256"] == "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    parts = dict(p.split("=", 1) for p in headers["X-Scanner-Signature"].split(","))
    want = hmac.new(secret.encode(), f"{parts['t']}.".encode() + body, hashlib.sha256).hexdigest()
    assert hmac.compare_digest(parts["v1"], want)


def statuses():
    with engine.connect() as conn:
        return [tuple(r) for r in conn.execute(select(bot_deliveries.c.status, bot_deliveries.c.attempts)
                                               .order_by(bot_deliveries.c.id))]


SINGLE_KEYS = {"event", "event_id", "notice_id", "kind", "actor", "at", "payload", "subscriber", "brief_url",
               "untrusted_fields", "untrusted_notice"}


def test_a_lone_decision_goes_out_at_once_with_the_usual_body(hook):
    s = sub()
    emit()
    assert subscriptions.deliver_pending(now=utcnow(), debounce=20) == {"sent": 1, "failed": 0}
    url, body, headers = hook[0]
    payload = json.loads(body)
    assert url == URL_A and set(payload) == SINGLE_KEYS and payload["event"] == "status.decided"
    assert headers["X-Scanner-Event"] == "status.decided"
    verify(headers, body, s["secret"])


def test_a_burst_is_coalesced_into_one_post_per_subscription(hook):
    a, b = sub(), sub("board-keeper", URL_B, ("status.decided",))
    now = utcnow()
    emit(nid="first")
    assert subscriptions.deliver_pending(now=now, debounce=20)["sent"] == 2      # one lone POST each
    hook.clear()
    ids = []
    for i in range(20):                       # the rest of a 21-item sweep, a request apiece
        ids += emit(nid=f"sweep{i}")
        st = subscriptions.deliver_pending(now=now + timedelta(seconds=1 + i * 0.5), debounce=20)
        assert st["sent"] == 0 and st["held"] == 2 * (i + 1)
    assert hook == []
    st = subscriptions.deliver_pending(now=now + timedelta(seconds=15), debounce=20)
    assert st["sent"] == 0 and st["next_flush_at"]
    st = subscriptions.deliver_pending(now=utcnow() + timedelta(seconds=25), debounce=20)
    assert st == {"sent": 40, "failed": 0, "batches": 2}
    assert sorted(u for u, _, _ in hook) == sorted([URL_A, URL_B])
    for url, body, headers in hook:
        payload = json.loads(body)
        assert payload["batch"] is True and payload["batch_count"] == 20 and len(payload["events"]) == 20
        assert payload["event"] == "status.decided" and headers["X-Scanner-Event"] == "status.decided"
        assert [e["event_id"] for e in payload["events"]] == ids              # oldest first, all of them
        assert payload["event_id"] == ids[-1] and payload["notice_id"] == "sweep19"   # newest on top
        assert all(set(e) == SINGLE_KEYS for e in payload["events"])
        assert "events[].payload" in payload["untrusted_fields"]
        verify(headers, body, (a if url == URL_A else b)["secret"])
    assert all(s == ("sent", 1) for s in statuses())
    assert subscriptions.deliver_pending(now=utcnow() + timedelta(seconds=60), debounce=20) == \
        {"sent": 0, "failed": 0}


def test_pending_burst_with_nothing_sent_yet_is_held_then_sent_once(hook):
    sub()
    emit(n=21)
    st = subscriptions.deliver_pending(now=utcnow(), debounce=20)
    assert st["sent"] == 0 and st["held"] == 21
    st = subscriptions.flush_held(now=utcnow() + timedelta(seconds=21), debounce=20)
    assert st["sent"] == 21 and len(hook) == 1 and json.loads(hook[0][1])["batch_count"] == 21


def test_a_steady_trickle_is_flushed_by_the_max_delay(hook):
    sub()
    now = utcnow()
    emit(n=2)
    with engine.begin() as conn:       # oldest 110 s ago, newest just now: past 5 windows of 20 s
        first = conn.execute(select(func.min(bot_events.c.id))).scalar()
        conn.execute(update(bot_events).where(bot_events.c.id == first).values(created_at=now - timedelta(seconds=110)))
        conn.execute(update(bot_events).where(bot_events.c.id != first).values(created_at=now))
    st = subscriptions.deliver_pending(now=now, debounce=20)
    assert st["sent"] == 2 and len(hook) == 1


def test_debounce_zero_is_the_old_behavior(hook, monkeypatch):
    sub()
    emit(n=5)
    assert subscriptions.deliver_pending(now=utcnow(), debounce=0) == {"sent": 5, "failed": 0}
    assert len(hook) == 5 and all("batch" not in json.loads(b) for _, b, _ in hook)
    monkeypatch.setenv("SCANNER_WEBHOOK_DEBOUNCE_SECONDS", "0")
    assert subscriptions.debounce_seconds() == 0
    hook.clear()
    emit(n=3)
    assert subscriptions.deliver_pending() == {"sent": 3, "failed": 0} and len(hook) == 3
    monkeypatch.delenv("SCANNER_WEBHOOK_DEBOUNCE_SECONDS")
    monkeypatch.setenv("WEBHOOK_DEBOUNCE_SECONDS", "7")
    assert subscriptions.debounce_seconds() == 7
    monkeypatch.delenv("WEBHOOK_DEBOUNCE_SECONDS")
    assert subscriptions.debounce_seconds() == 20


def test_other_events_are_never_held(hook):
    sub()
    emit("fact.added", n=5)
    assert subscriptions.deliver_pending(now=utcnow(), debounce=20) == {"sent": 5, "failed": 0}
    assert len(hook) == 5 and {json.loads(b)["event"] for _, b, _ in hook} == {"fact.added"}


def test_a_failed_batch_is_retried_together(hook, monkeypatch):
    sub()
    emit(n=4)
    monkeypatch.setattr(subscriptions, "_post", lambda *a: (False, "HTTP 500"))
    st = subscriptions.deliver_pending(now=utcnow() + timedelta(seconds=30), debounce=20)
    assert st["failed"] == 4 and all(s == ("failed", 1) for s in statuses())
    monkeypatch.setattr(subscriptions, "_post",
                        lambda url, body, headers: (hook.append((url, body, headers)) or (True, "HTTP 204")))
    # flush_held leaves failed deliveries to the normal retry (the scan cycle / deliver-events).
    assert subscriptions.flush_held(now=utcnow() + timedelta(seconds=40), debounce=20)["sent"] == 0
    st = subscriptions.deliver_pending(now=utcnow() + timedelta(seconds=40), debounce=20)
    assert st["sent"] == 4 and len(hook) == 1 and json.loads(hook[0][1])["batch_count"] == 4
    assert all(s == ("sent", 2) for s in statuses())
    with engine.connect() as conn:
        assert "one batch of 4" in conn.execute(select(bot_deliveries.c.detail).limit(1)).scalar()


def test_held_deliveries_schedule_a_flush_timer(hook, monkeypatch):
    sub()
    started = []

    class FakeTimer:
        def __init__(self, delay, fn):
            self.delay, self.fn, self.daemon = delay, fn, False

        def start(self):
            started.append(self)

        def is_alive(self):
            return True

        def cancel(self):
            pass

    monkeypatch.setattr(subscriptions, "FLUSH_TIMERS", True)
    monkeypatch.setattr(subscriptions, "_timer", None)
    monkeypatch.setattr(subscriptions, "_timer_due", None)
    monkeypatch.setattr(subscriptions.threading, "Timer", FakeTimer)
    now = utcnow()
    emit(n=3)
    st = subscriptions.deliver_pending(now=now, debounce=20)
    assert st["held"] == 3 and len(started) == 1 and 15 < started[0].delay <= 21 and started[0].daemon
    subscriptions.deliver_pending(now=now, debounce=20)        # the same due time: no second timer
    assert len(started) == 1
    monkeypatch.setattr(subscriptions, "utcnow", lambda: now + timedelta(seconds=30))
    started[0].fn()                                             # the timer fires
    assert len(hook) == 1 and json.loads(hook[0][1])["batch_count"] == 3


def test_julio_deciding_a_sweep_through_the_api_wakes_a_bot_twice_not_n_times(hook):
    for i in range(6):
        add_lead(f"p{i}", hours=24 * 10)
    with TestClient(app) as c:
        c.post("/subscriptions", headers={"Authorization": f"Bearer {BOT_TOKEN}"},
               json={"url": URL_A, "events": ["status.decided"]})
        pids = [c.post(f"/opportunities/p{i}/status-proposals", headers=BOT,
                       json={"status": "no_bid", "reason": "Out of area."}).json()["id"] for i in range(6)]
        # grok-test proposed; Julio decides. grok-test's own subscription is not woken by its
        # own change, so subscribe another bot.
        sub("bid-writer", "https://writer2.example/hook", ("status.decided",))
        for pid in pids:
            assert c.patch(f"/status-proposals/{pid}", headers=OWNER, json={"decision": "accept"}).status_code == 200
    mine = [json.loads(b) for u, b, _ in hook if u == "https://writer2.example/hook"]
    assert len(mine) == 1 and "batch" not in mine[0]               # the first decision, at once
    subscriptions.deliver_pending(now=utcnow() + timedelta(seconds=30))
    mine = [json.loads(b) for u, b, _ in hook if u == "https://writer2.example/hook"]
    assert len(mine) == 2 and mine[1]["batch_count"] == 5
    assert {e["notice_id"] for e in mine[1]["events"]} == {f"p{i}" for i in range(1, 6)}
