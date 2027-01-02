"""The E-Rate backfill guard: catch-up Form 470s are stored but hidden until they earn a place.

Recorded USAC rows (tests/fixtures/erate) with their numbers, dates and versions changed, so
the tests pass on any day. No live network; webhooks and emails are captured.
"""
import copy
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, inspect, select, text, update

from conftest import BOT_TOKEN, OWNER_TOKEN
from scanner import api as api_mod
from scanner import (
    awards, backlog, bidrecord, calendar_feed, cycle, db, deadlines, gate, gpr_scraper, health, linecard, nmr, notify,
    portal_guard, prescreen, readiness, sourcing, submitted, summaries,
)
from scanner.config import load_profiles, settings
from scanner.erate import backfill, filters, intake, runner

FIXTURES = Path(__file__).parent / "fixtures" / "erate"
RECORDED = {kind: json.loads((FIXTURES / f"usac_{kind}.json").read_text()) for kind in ("basic", "services")}
NEVER_AMENDED, AMENDED = "270008789", "270006090"
NOW = db.utcnow()
PID = "pardo-digital"
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
JULIO = {"Authorization": f"Bearer {OWNER_TOKEN}"}
OLD, FRESH = "270100001", "270100002"           # the lead under test, and an ordinary one


def floating(days):
    """A Socrata timestamp at midnight Eastern, `days` from today."""
    return f"{(NOW.astimezone(filters.ET) + timedelta(days=days)).date().isoformat()}T00:00:00.000"


def nid(number):
    return runner.notice_id_for(number)


class Usac:
    """Stands in for UsacClient and serves copies of the recorded rows."""

    def __init__(self):
        self.basic, self.rows, self.down = [], [], False

    def add(self, number, like=NEVER_AMENDED, acd=30, certified=-20, **extra):
        dates = {"allowable_contract_date": floating(acd),
                 "certified_datetime": floating(certified) if isinstance(certified, int) else certified,
                 "last_modified_datetime": floating(-20)}
        for kind, out in (("basic", self.basic), ("services", self.rows)):
            for r in copy.deepcopy(RECORDED[kind]):
                if r["application_number"] == like:
                    out.append({**r, "application_number": number, **(dates | extra if kind == "basic" else {})})

    def services(self, year):
        if self.down:
            raise RuntimeError("down")
        return self.rows

    def basic_info(self, numbers, year=None, state=None):
        return [r for r in self.basic if r["application_number"] in set(numbers)]

    def services_for(self, numbers):
        return [r for r in self.rows if r["application_number"] in set(numbers)]


@pytest.fixture
def usac(monkeypatch):
    db.metadata.drop_all(db.engine)
    db.metadata.create_all(db.engine)
    db.ensure_schema()
    api_mod.limiter.reset("testclient")
    fake = Usac()
    monkeypatch.setattr(runner, "UsacClient", lambda: fake)
    monkeypatch.setattr(intake, "UsacClient", lambda: fake)
    # First scores are fixed at 50 (interested, under the promotion line); tests move them by hand.
    real = gpr_scraper.score_notice
    monkeypatch.setattr(gpr_scraper, "score_notice", lambda *a, **k: dict(
        real(*a, **k), score=50.0, bucket="interested", rejected_by=None, pursuit="bid"))
    return fake


@pytest.fixture
def sent(monkeypatch):
    """Captured {webhooks, emails}; both channels are on."""
    out = {"hooks": [], "emails": []}
    monkeypatch.setattr(settings, "webhook_url", "https://bots.example.test/hook")
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.test")
    monkeypatch.setattr(settings, "alert_emails", "")
    monkeypatch.setattr(notify, "webhook_wants", lambda cfg, event: True)
    monkeypatch.setattr(notify, "send_webhook", lambda body: (out["hooks"].append(body) or True, "HTTP 204"))
    monkeypatch.setattr(notify, "send_email", lambda to, subject, rows, intro="": (
        out["emails"].append((subject, [r["notice_id"] for r in rows], intro)) or True, "sent"))
    return out


@pytest.fixture
def loud(monkeypatch):
    """Quiet promotion off: the first wave alerts like any other match."""
    monkeypatch.setattr(settings, "erate_backfill_quiet_promote", False)


def sync(**kw):
    result = runner.sync(now=kw.pop("now", NOW), **kw)
    assert result["status"] == "ok", result
    return result


def lead(number=OLD):
    with db.engine.connect() as conn:
        return conn.execute(select(db.opportunities).where(
            db.opportunities.c.notice_id == nid(number))).mappings().first()


def everything(table):
    with db.engine.connect() as conn:
        return conn.execute(select(table).order_by(*table.primary_key.columns)).all()


def set_score(number, score, bucket="interested"):
    with db.engine.begin() as conn:
        conn.execute(update(db.scores).where(db.scores.c.notice_id == nid(number)).values(score=score, bucket=bucket))


def label(number, value):
    with db.engine.begin() as conn:
        conn.execute(insert(db.feedback).values(notice_id=nid(number), profile_id=PID, label=value, author="julio",
                                                created_at=NOW))


def two_leads(usac, **old):
    """OLD is a hidden catch-up lead; FRESH is an ordinary lead (its form was amended)."""
    usac.add(OLD, **old)
    usac.add(FRESH, like=AMENDED)
    sync()
    assert lead(OLD)["backfill"] is True and lead(FRESH)["backfill"] is None


def match_hooks(sent):
    return sorted(b["notice_id"] for b in sent["hooks"] if b["event"] == "opportunity.match")


def http():
    return TestClient(api_mod.app, base_url="https://testserver")


def listed(**params):
    r = http().get("/opportunities", params=params, headers=BOT)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == len(body["items"])
    return {i["notice_id"] for i in body["items"]}


# ---- tagging and the cutover -------------------------------------------------

def test_first_run_tags_only_what_the_old_sync_missed(usac):
    two_leads(usac)
    row = lead(OLD)
    assert row["backfill_promoted_at"] is None
    assert row["backfill_reason"] == ("E-Rate catch-up: never-amended Form 470 certified before "
                                      f"{NOW.astimezone(filters.ET):%Y-%m-%d %H:%M} ET")
    assert lead(FRESH)["backfill_reason"] is None
    run = [r for r in everything(db.runs) if r.job == "erate"][-1]
    assert (run.stats["inserted"], run.stats["backfill"], run.stats["backfill_promoted"]) == (2, 1, 0)


def test_a_form_without_a_certified_date_counts_as_old(usac):
    usac.add(OLD, certified=None)
    sync()
    assert lead()["backfill"] is True


def test_cutover_is_recorded_once_and_later_forms_are_normal(usac):
    usac.add(OLD)
    sync()
    stored = everything(db.app_settings)
    assert [(r.key, datetime.fromisoformat(r.value)) for r in stored] == [("erate_backfill_cutover", NOW)]
    later = NOW + timedelta(days=3)
    just_before, just_after = (
        (NOW + timedelta(minutes=m)).astimezone(filters.ET).replace(tzinfo=None).isoformat() for m in (-1, 1))
    usac.add("270100003", certified=just_before)
    usac.add("270100004", certified=just_after)
    sync(now=later)
    assert everything(db.app_settings) == stored
    assert lead("270100003")["backfill"] is True
    assert lead("270100004")["backfill"] is None and lead("270100004")["backfill_reason"] is None


def test_old_filter_port():
    def rows(number, version):
        return [r for r in RECORDED["services"]
                if r["application_number"] == number and r["form_version"] == version]
    current, original = rows(AMENDED, "Current"), rows(NEVER_AMENDED, "Original")
    assert backfill.old_filter_matched({"form_version": "Current"}, current)
    assert backfill.old_filter_matched({"form_version": None}, [dict(current[0], form_version="")])
    assert not backfill.old_filter_matched({"form_version": "Original"}, original)
    assert not backfill.old_filter_matched({"form_version": "Original"}, current)
    assert not backfill.old_filter_matched({"form_version": "Current"}, original)
    assert not backfill.old_filter_matched({"form_version": "Current"}, [dict(current[0], function="Miscellaneous")])


def test_dry_run_reports_and_writes_nothing(usac):
    usac.add(OLD)
    result = runner.sync(now=NOW, dry_run=True)
    assert (result["inserted"], result["backfill"]) == (1, 1)
    assert not everything(db.app_settings) and not everything(db.opportunities)
    sync()
    set_score(OLD, 60)
    before = everything(db.opportunities)
    assert runner.sync(now=NOW, dry_run=True)["backfill_promoted"] == 1
    assert everything(db.opportunities) == before


def test_past_due_catch_up_forms_are_never_added(usac):
    usac.add(OLD, acd=-1)
    usac.add("270100003", acd=0)
    usac.add(FRESH, like=AMENDED, acd=-1)
    result = sync(cutoff=(NOW - timedelta(days=10)).date())      # an older cutoff lets form_open pass them
    assert lead(OLD) is None and lead("270100003")["backfill"] is True
    assert lead(FRESH)["backfill"] is None                       # the old rule, unchanged
    assert (result["matched"], result["inserted"], result["skipped"], result["backfill"]) == (2, 2, 1, 1)
    assert nid(OLD) not in result["notice_ids"]


def test_past_due_checks_both_dates_in_eastern_time():
    now = datetime(2027, 1, 10, 3, 0, tzinfo=timezone.utc)       # Jan 9, 10 PM Eastern
    basic = {"allowable_contract_date": "2027-01-09T00:00:00.000"}
    assert not backfill.past_due(basic, {"response_deadline": None}, now)
    assert not backfill.past_due(basic, {"response_deadline": now}, now)
    assert backfill.past_due(basic, {"response_deadline": datetime(2027, 1, 9, 4, 59, tzinfo=timezone.utc)}, now)
    assert backfill.past_due({"allowable_contract_date": "2027-01-08T00:00:00.000"}, {"response_deadline": now}, now)


def test_intake_leads_are_never_tagged(usac):
    usac.add(OLD)
    result, = intake.intake([OLD], "bidsculper", now=NOW)
    assert result["outcome"] == "created"
    # The sync fills a blank on the same lead, long before any cutover, and still never tags it.
    with db.engine.begin() as conn:
        conn.execute(update(db.opportunities).values(contact_phone=None, pop_city=None))
    assert sync()["updated"] == 1
    row = lead()
    assert row["pop_city"] and row["backfill"] is None and row["backfill_reason"] is None
    assert listed() == {nid(OLD)}


def test_intake_says_when_a_form_is_held_back(usac):
    two_leads(usac)
    held, shown = intake.intake([OLD, FRESH], "bidsculper", now=NOW)
    assert held["outcome"] == shown["outcome"] == "exists"
    assert "backfill=only" in held["message"] and shown["message"] == "Already in the scanner. Nothing was changed."
    assert backfill.is_hidden_backfill(lead(OLD))


# ---- hidden everywhere -------------------------------------------------------

def test_lists_leave_them_out_unless_asked(usac):
    two_leads(usac)
    assert listed() == {nid(FRESH)}
    assert listed(mine=True, unanswered=True, hide_decided=True, bucket="interested", pursuit="bid") == {nid(FRESH)}
    assert listed(q=OLD) == set()
    assert listed(include_backfill=1) == {nid(OLD), nid(FRESH)}
    assert listed(backfill="only") == {nid(OLD)}
    assert listed(notice_id=nid(OLD)) == {nid(OLD)}              # asked for by id
    item, = http().get("/opportunities", params={"backfill": "only"}, headers=BOT).json()["items"]
    assert item["backfill"] is True and item["backfill_reason"] and item["backfill_promoted_at"] is None
    assert http().get("/opportunities", params={"backfill": "nope"}, headers=BOT).status_code == 422
    assert http().get(f"/opportunities/{nid(OLD)}", headers=BOT).json()["opportunity"]["backfill"] is True


def test_pursuing_and_the_status_lists_leave_them_out(usac):
    two_leads(usac)
    for number in (OLD, FRESH):
        label(number, "bid")
    assert listed(labels="bid", mine=True, open_only=False, keep_pinned=True) == {nid(FRESH)}
    bids = http().get("/command-center", headers=BOT).json()["active_bids"]
    assert bids["total"] == 1 and [i["notice_id"] for i in bids["items"]] == [nid(FRESH)]
    board = readiness.board(now=NOW)
    assert board["summary"]["active_count"] == 1 and [i["notice_id"] for i in board["items"]] == [nid(FRESH)]
    with db.engine.connect() as conn:
        assert portal_guard._pursued(conn, load_profiles(), NOW) == [nid(FRESH)]


def test_counts_leave_them_out(usac):
    two_leads(usac)
    system = api_mod._system()
    assert system["total_notices"] == 1 and system["buckets"]["interested"] == 1
    assert system["best_this_week"]["notice_id"] == nid(FRESH)
    assert system["erate_backfill"] == {"waiting": 1, "promoted": 0}
    act = http().get("/activity", params={"since": (NOW - timedelta(hours=1)).isoformat()}, headers=BOT).json()
    assert [r["notice_id"] for r in act["new_matches"]] == [nid(FRESH)]
    assert act["summary"]["new_interested"] == 1
    stats = http().get("/stats", headers=BOT).json()
    assert stats["by_bucket"] == {"interested": 1} and stats["linecard"]["tagged"] == 1
    assert health.tallies(PID)["kept"] == 1
    assert linecard.stats()["tagged"] == 1 and nmr.count_for_profile(PID) <= 1


def test_due_soon_count_leaves_them_out(usac):
    two_leads(usac, acd=3)
    label(OLD, "bid")
    act = http().get("/activity", headers=BOT).json()
    assert act["summary"]["due_7_days"] == 0


def test_no_webhook_email_or_digest(usac, sent):
    two_leads(usac, acd=3)                                       # due too soon to be promoted
    for number in (OLD, FRESH):
        set_score(number, 80)
    label(OLD, "bid")                                            # marked leads go out at any score, but not these
    assert backfill.promote(NOW) == []
    notify.run(load_profiles(), digest=True)
    assert match_hooks(sent) == [nid(FRESH)]
    assert [ids for _, ids, _ in sent["emails"]] == [[nid(FRESH)], [nid(FRESH)]]     # instant, then digest
    assert {r.notice_id for r in everything(db.notifications)} == {nid(FRESH)}


def test_no_deadline_alerts_or_calendar_events(usac, sent):
    usac.add(OLD, acd=1)
    usac.add(FRESH, like=AMENDED, acd=1)
    sync()
    for number in (OLD, FRESH):
        label(number, "bid")
    profiles = load_profiles()
    assert deadlines.candidates(profiles, NOW) == [nid(FRESH)]
    deadlines.sync(profiles, [nid(OLD), nid(FRESH)], now=NOW)    # both have rows, as after opening the lead page
    early = NOW - timedelta(hours=12)
    assert {a["deadline"]["notice_id"] for a in deadlines.due_alerts(profiles, early)} == {nid(FRESH)}
    deadlines.run_alerts(profiles, now=early)
    assert {b["notice_id"] for b in sent["hooks"]} == {nid(FRESH)}
    uids = [e["uid"] for e in calendar_feed.events(NOW)]
    assert uids and all(nid(FRESH) in u for u in uids)


def test_no_bot_or_model_runs(usac, monkeypatch):
    two_leads(usac)
    profiles = load_profiles()
    assert [r["notice_id"] for r in backlog.unscoped(PID, NOW)] == [nid(FRESH)]
    assert gate.candidates(profiles, NOW) == [(nid(FRESH), PID)]
    assert gate.candidates(profiles, NOW, [nid(OLD)]) == [(nid(OLD), PID)]     # asked for by id
    assert summaries.candidates(profiles, NOW) == [nid(FRESH)]
    assert nid(OLD) not in prescreen.candidates(profiles, NOW)
    assert nid(OLD) not in awards.candidates(profiles, NOW)
    tomorrow = (NOW.astimezone(filters.ET) + timedelta(days=1)).date().isoformat()
    with db.engine.begin() as conn:
        for number in (OLD, FRESH):
            conn.execute(insert(db.document_gates).values(
                notice_id=nid(number), profile_id=PID, site_visit_status="mandatory",
                site_visit={"dates": [tomorrow], "date": tomorrow}))
            conn.execute(insert(db.notice_summaries).values(
                notice_id=nid(number), notice_version=1,
                summary={"line_items": [{"item": "Cisco switch", "qty": "2"}]}))
        conn.execute(update(db.scores).values(track=sourcing.QUOTE_TRACKS[0]))
    visits = gate.upcoming_site_visits(profiles, NOW.astimezone(filters.ET).date())
    assert [v["notice_id"] for v in visits] == [nid(FRESH)]
    sourcing.stage_quote_requests(profiles, NOW)
    assert nid(OLD) not in {r.notice_id for r in everything(db.action_items)}


# ---- promotion ---------------------------------------------------------------

@pytest.mark.parametrize("score,days,shown", [(54, 7, False), (54.9, 30, False), (55, 7, True), (55, 6, False),
                                              (90, 6, False), (90, 0, False)])
def test_promotion_thresholds(usac, score, days, shown):
    usac.add(OLD, acd=days)
    sync()
    set_score(OLD, score)
    assert sync()["backfill_promoted"] == int(shown)
    row = lead()
    assert row["backfill"] is True and (row["backfill_promoted_at"] is not None) == shown
    assert listed() == ({nid(OLD)} if shown else set())


def test_promotion_counts_days_in_eastern_time(usac):
    usac.add(OLD)
    sync()
    set_score(OLD, 70)
    with db.engine.begin() as conn:                              # due Jan 20, 11 PM Eastern
        conn.execute(update(db.opportunities).values(
            posted_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
            response_deadline=datetime(2027, 1, 21, 4, 0, tzinfo=timezone.utc)))
    assert backfill.promote(datetime(2027, 1, 14, 5, 30, tzinfo=timezone.utc)) == []     # Jan 14 Eastern: 6 days
    assert backfill.promote(datetime(2027, 1, 14, 4, 30, tzinfo=timezone.utc)) == [nid(OLD)]    # still Jan 13


def test_promotion_falls_back_to_the_contract_date(usac):
    usac.add(OLD, acd=7)
    sync()
    set_score(OLD, 70)
    with db.engine.begin() as conn:
        conn.execute(update(db.opportunities).values(response_deadline=None))
    assert backfill.promote(NOW + timedelta(days=1)) == []
    assert backfill.promote(NOW) == [nid(OLD)]


def test_a_good_lead_is_promoted_in_the_run_that_adds_it(usac, monkeypatch):
    usac.add(OLD)
    first = gpr_scraper.score_notice
    monkeypatch.setattr(gpr_scraper, "score_notice", lambda *a, **k: dict(first(*a, **k), score=61.0))
    result = sync()
    assert (result["backfill"], result["backfill_promoted"]) == (1, 1)
    assert listed() == {nid(OLD)} and listed(backfill="only") == set()


def test_promotions_still_run_when_usac_is_down(usac):
    usac.add(OLD)
    sync()
    set_score(OLD, 60)
    usac.down = True
    assert runner.sync(now=NOW)["status"] == "failed"
    assert lead()["backfill_promoted_at"] is not None


def test_promoted_leads_send_one_webhook_each_and_one_email_once(usac, sent, loud):
    numbers = ["270100011", "270100012", "270100013"]
    for n in numbers:
        usac.add(n)
    usac.add(OLD)                                                # stays hidden
    sync()
    profiles = load_profiles()
    notify.run(profiles, digest=True)
    assert match_hooks(sent) == [] and not [1 for _, ids, _ in sent["emails"] if ids]
    sent["emails"].clear()
    for n in numbers:
        set_score(n, 60)
    assert sync()["backfill_promoted"] == 3
    ids = [nid(n) for n in numbers]
    notify.run(profiles)
    assert match_hooks(sent) == ids
    (subject, emailed, _), = sent["emails"]
    assert sorted(emailed) == ids and "3 strong opportunity matches" in subject
    # Nothing is promoted or sent again.
    before = everything(db.opportunities)
    assert sync()["backfill_promoted"] == 0
    notify.run(profiles)
    assert match_hooks(sent) == ids and len(sent["emails"]) == 1
    assert everything(db.opportunities) == before


def test_a_promoted_lead_counts_as_new_from_its_promotion(usac):
    usac.add(OLD)
    sync()
    with db.engine.begin() as conn:
        conn.execute(update(db.opportunities).values(first_seen_at=NOW - timedelta(days=20),
                                                     updated_at=NOW - timedelta(days=20)))
    set_score(OLD, 60)
    sync()
    since = (NOW - timedelta(hours=1)).isoformat()
    act = http().get("/activity", params={"since": since}, headers=BOT).json()
    assert [r["notice_id"] for r in act["new_matches"]] == [nid(OLD)]
    assert listed(updated_since=since) == {nid(OLD)}
    system = api_mod._system()
    assert system["best_this_week"]["notice_id"] == nid(OLD)
    assert system["erate_backfill"] == {"waiting": 0, "promoted": 1}


def test_the_scan_cycle_promotes_before_it_notifies(usac, sent, loud, monkeypatch):
    usac.add(OLD)
    sync()
    monkeypatch.setattr(cycle.ingest, "ingest_bulk", lambda: {"skipped": True})
    monkeypatch.setattr(cycle.scoring, "score_all", lambda profiles: set_score(OLD, 60))
    out = cycle.run_cycle(use_api=False, read_documents=False, dry_run=True)
    assert out["erate_backfill"] == {"promoted": 1} and lead()["backfill_promoted_at"] is None
    out = cycle.run_cycle(use_api=False, read_documents=False)
    assert out["erate_backfill"] == {"promoted": 1}
    assert match_hooks(sent) == [nid(OLD)]
    assert cycle.run_cycle(use_api=False, read_documents=False)["erate_backfill"] == {"promoted": 0}
    assert match_hooks(sent) == [nid(OLD)]


def test_second_sync_with_the_same_data_changes_nothing(usac, sent):
    two_leads(usac)
    notify.run(load_profiles())
    tables = (db.opportunities, db.scores, db.app_settings, db.notifications)
    before, count = [everything(t) for t in tables], len(sent["hooks"])
    again = sync(now=NOW + timedelta(hours=1))
    notify.run(load_profiles())
    assert (again["inserted"], again["updated"], again["backfill"], again["backfill_promoted"]) == (0, 0, 0, 0)
    assert [everything(t) for t in tables] == before and len(sent["hooks"]) == count


# ---- a label shows a hidden lead ---------------------------------------------

def set_label(value, headers=JULIO, number=OLD):
    r = http().post(f"/opportunities/{nid(number)}/feedback", json={"label": value}, headers=headers)
    assert r.status_code == 201, r.text


@pytest.mark.parametrize("headers,who", [(JULIO, "julio"), (BOT, "grok-test")])
@pytest.mark.parametrize("value", ["bid", "research", "interested"])
def test_a_label_shows_the_lead_without_a_match_alert(usac, sent, value, headers, who):
    usac.add(OLD, acd=3)                                         # too soon for promote()
    sync()
    set_score(OLD, 80)                                           # would be emailed and sent on its score too
    set_label(value, headers)
    row = lead()
    assert row["backfill_promoted_at"] is not None
    assert row["backfill_promoted_reason"] == f"labeled {value} by {who}"
    assert listed(labels=value, mine=True, open_only=False, keep_pinned=True) == {nid(OLD)}
    assert listed(backfill="only") == set()
    item, = http().get("/opportunities", headers=BOT).json()["items"]
    assert item["backfill_promoted_reason"] == f"labeled {value} by {who}"
    system = api_mod._system()
    assert system["total_notices"] == 1 and system["erate_backfill"] == {"waiting": 0, "promoted": 1}
    notify.run(load_profiles())
    notify.run(load_profiles(), digest=True)
    assert sent["hooks"] == []
    assert [ids for _, ids, _ in sent["emails"]] == [[nid(OLD)]]         # the daily digest only


@pytest.mark.parametrize("headers", [JULIO, BOT])
@pytest.mark.parametrize("value", ["no_bid", "not_interested", "not_useful", "lost", "won", "cancelled"])
def test_other_labels_leave_it_hidden(usac, sent, value, headers):
    usac.add(OLD)
    sync()
    set_label(value, headers)
    assert backfill.is_hidden_backfill(lead()) and lead()["backfill_promoted_reason"] is None
    notify.run(load_profiles(), digest=True)
    assert sent["hooks"] == [] and everything(db.notifications) == []


def test_a_labeled_lead_counts_and_gets_deadline_alerts(usac, sent):
    usac.add(OLD, acd=1)
    sync()
    set_label("bid")
    profiles = load_profiles()
    assert [i["notice_id"] for i in readiness.board(now=NOW)["items"]] == [nid(OLD)]
    assert http().get("/command-center", headers=BOT).json()["active_bids"]["total"] == 1
    assert http().get("/activity", headers=BOT).json()["summary"]["due_7_days"] == 1
    assert deadlines.candidates(profiles, NOW) == [nid(OLD)]
    deadlines.sync(profiles, [nid(OLD)], now=NOW)
    deadlines.run_alerts(profiles, now=NOW - timedelta(hours=12))
    assert {(b["event"], b["notice_id"]) for b in sent["hooks"]} == {("opportunity.deadline", nid(OLD))}


def test_every_way_to_label_shows_the_lead(usac):
    numbers = ["270100021", "270100022", "270100023"]
    for n in numbers:
        usac.add(n)
    sync()
    accepted, rejected, sent_in = map(nid, numbers)
    ids = [bidrecord.propose_status(n, "bid-writer", "bid", "Fits our switch line well")["id"]
           for n in (accepted, rejected)]
    assert listed() == set()                                     # a proposal is not a label
    for decision, pid in (("accept", ids[0]), ("reject", ids[1])):
        r = http().post("/status-proposals/decide-many", json={"ids": [pid], "decision": decision}, headers=JULIO)
        assert r.status_code == 200, r.text
    submitted.mark(sent_in, "bid-writer", NOW.astimezone(filters.ET).date(), by_bot=True, profile_id=PID)
    assert listed(open_only=False) == {accepted, sent_in}
    assert lead(numbers[0])["backfill_promoted_reason"] == "labeled bid by julio"
    assert lead(numbers[2])["backfill_promoted_reason"] == "labeled bid by bid-writer"


def test_a_label_that_fails_to_save_leaves_it_hidden(usac):
    usac.add(OLD)
    sync()
    with pytest.raises(RuntimeError), db.engine.begin() as conn:
        bidrecord.set_status(nid(OLD), "bid", "julio", conn=conn)
        raise RuntimeError("rolled back")
    assert backfill.is_hidden_backfill(lead()) and everything(db.notifications) == []


def test_a_label_on_a_visible_lead_changes_nothing_else(usac, sent):
    usac.add(FRESH, like=AMENDED)
    usac.add(OLD)
    sync()
    set_score(OLD, 60)
    sync()
    before = lead()
    for number in (OLD, FRESH):
        set_label("bid", number=number)
    assert lead() == before and lead(FRESH)["backfill_promoted_at"] is None
    notify.run(load_profiles())
    assert match_hooks(sent) == [nid(FRESH)]


# ---- the quiet first wave ----------------------------------------------------

WAVE = ["270100031", "270100032", "270100033", "270100034"]


def wave_leads(usac, *numbers):
    for n in numbers:
        usac.add(n)
    sync()


def promote_at(hours, *numbers, score=60):
    for n in numbers:
        set_score(n, score)
    return backfill.promote(NOW + timedelta(hours=hours))


def test_first_wave_sends_no_webhooks_and_one_email_across_runs(usac, sent):
    wave_leads(usac, *WAVE)
    ids = [nid(n) for n in WAVE]
    profiles = load_profiles()
    assert promote_at(0, *WAVE[:2]) == ids[:2]
    notify.run(profiles)
    notify.run(profiles)
    assert promote_at(6, *WAVE[2:]) == ids[2:]
    notify.run(profiles)
    assert {lead(n)["backfill_promoted_reason"] for n in WAVE} == {"first_wave_quiet"}
    assert sent["hooks"] == []
    (subject, emailed, intro), = sent["emails"]
    assert sorted(emailed) == ids[:2] and "E-Rate catch-up: 2 older forms" in subject and "only instant email" in intro
    assert listed() == set(ids)
    assert api_mod._system()["erate_backfill"] == {"waiting": 0, "promoted": 4}
    notify.run(profiles, digest=True)                            # all four are in the daily digest
    assert len(sent["emails"]) == 2 and sorted(sent["emails"][1][1]) == ids
    notify.run(profiles, digest=True)
    assert sent["hooks"] == [] and not [1 for _, emailed, _ in sent["emails"][2:] if emailed]


def test_first_wave_starts_no_bot_run_through_the_backlog(usac, sent):
    wave_leads(usac, *WAVE)
    promote_at(0, *WAVE)
    assert backlog.unscoped(PID, NOW) == []
    assert backlog.consider(load_profiles(), NOW)[PID]["fired"] is False and sent["hooks"] == []
    set_label("bid", number=WAVE[0])                             # marked: an ordinary lead now
    assert [r["notice_id"] for r in backlog.unscoped(PID, NOW)] == [nid(WAVE[0])]
    notify.run(load_profiles())
    assert match_hooks(sent) == []


def test_a_failed_summary_email_is_tried_again_and_sent_once(usac, sent, monkeypatch):
    wave_leads(usac, *WAVE[:2])
    promote_at(0, *WAVE[:2])
    works = notify.send_email
    monkeypatch.setattr(notify, "send_email", lambda *a, **k: (False, "no route"))
    notify.run(load_profiles())
    assert len(everything(db.notification_failures)) == 2
    monkeypatch.setattr(notify, "send_email", works)
    notify.run(load_profiles())
    notify.run(load_profiles())
    assert [len(ids) for _, ids, _ in sent["emails"]] == [2]


def test_a_crash_while_sending_never_sends_twice(usac, sent, monkeypatch):
    """The claim is stored before the email goes out, so a killed run can't repeat it."""
    wave_leads(usac, OLD)
    promote_at(0, OLD)
    seen = []

    def check(*a, **k):
        with db.engine.connect() as conn:
            seen.append(backfill.wave_email_claimed(conn, PID))
        return True, "sent"
    monkeypatch.setattr(notify, "send_email", check)
    notify.run(load_profiles())
    assert seen == [True]
    with db.engine.begin() as conn:                              # as if it died before recording the send
        conn.execute(db.notifications.delete().where(db.notifications.c.channel == "email"))
    notify.run(load_profiles())
    assert seen == [True]


def test_dry_run_keeps_the_summary_email(usac, sent):
    wave_leads(usac, OLD)
    promote_at(0, OLD)
    before = everything(db.app_settings), everything(db.notifications)
    notify.run(load_profiles(), dry_run=True)
    assert (everything(db.app_settings), everything(db.notifications)) == before
    notify.run(load_profiles())
    assert len(sent["emails"]) == 1


def test_an_ordinary_match_in_the_same_run_still_alerts(usac, sent):
    usac.add(OLD)
    usac.add(FRESH, like=AMENDED)
    sync()
    promote_at(0, OLD, FRESH)
    notify.run(load_profiles())
    assert match_hooks(sent) == [nid(FRESH)]
    assert sorted(ids for _, ids, _ in sent["emails"]) == [[nid(OLD)], [nid(FRESH)]]


@pytest.mark.parametrize("hours,reason", [(23.9, "first_wave_quiet"), (24, "score")])
def test_after_the_window_promotions_alert_as_usual(usac, sent, hours, reason):
    wave_leads(usac, OLD)
    assert promote_at(hours, OLD) == [nid(OLD)]
    assert lead()["backfill_promoted_reason"] == reason
    notify.run(load_profiles())
    assert match_hooks(sent) == ([nid(OLD)] if reason == "score" else [])
    assert [ids for _, ids, _ in sent["emails"]] == [[nid(OLD)]]


def test_a_new_form_during_the_window_alerts_as_usual(usac, sent):
    wave_leads(usac, OLD)
    later = NOW + timedelta(hours=2)
    usac.add("270100004", certified=(NOW + timedelta(hours=1)).astimezone(filters.ET).replace(tzinfo=None).isoformat())
    sync(now=later)
    set_score("270100004", 60)
    notify.run(load_profiles())
    assert match_hooks(sent) == [nid("270100004")]
    assert [ids for _, ids, _ in sent["emails"]] == [[nid("270100004")]]


@pytest.mark.parametrize("quiet", [True, False])
@pytest.mark.parametrize("minimum,score,hours,shown", [
    (55, 54.9, 0, False), (55, 55, 0, True), (70, 69, 0, False), (70, 70, 0, True), (70, 69, 24, True)])
def test_first_wave_minimum_score(usac, monkeypatch, quiet, minimum, score, hours, shown):
    monkeypatch.setattr(settings, "erate_backfill_quiet_promote", quiet)
    monkeypatch.setattr(settings, "erate_backfill_first_wave_min_score", minimum)
    wave_leads(usac, OLD)
    assert promote_at(hours, OLD, score=score) == ([nid(OLD)] if shown else [])
    assert lead()["backfill_promoted_reason"] == (
        None if not shown else "first_wave_quiet" if quiet and hours < 24 else "score")


def test_the_due_date_rule_still_applies_in_the_first_wave(usac):
    usac.add(OLD, acd=6)
    sync()
    assert promote_at(0, OLD, score=90) == []


@pytest.mark.parametrize("env,expected", [
    ({}, [True, 24, 55]),
    (dict.fromkeys(("QUIET_PROMOTE", "FIRST_WAVE_HOURS", "FIRST_WAVE_MIN_SCORE"), ""), [True, 24, 55]),
    ({"QUIET_PROMOTE": "0", "FIRST_WAVE_HOURS": "48", "FIRST_WAVE_MIN_SCORE": "70"}, [False, 48, 70]),
    ({"QUIET_PROMOTE": "False"}, [False, 24, 55]), ({"QUIET_PROMOTE": "off"}, [False, 24, 55])])
def test_settings_come_from_the_environment(env, expected):
    prefix = "SCANNER_ERATE_BACKFILL_"
    clean = {k: v for k, v in os.environ.items() if not k.startswith(prefix)}
    code = ("import json; from scanner.config import settings as s; print(json.dumps([s.erate_backfill_quiet_promote, "
            "s.erate_backfill_first_wave_hours, s.erate_backfill_first_wave_min_score]))")
    out = subprocess.run([sys.executable, "-c", code], env=clean | {prefix + k: v for k, v in env.items()},
                         cwd=Path(__file__).parent.parent, capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == expected


# ---- schema ------------------------------------------------------------------

def test_ensure_schema_upgrades_an_older_database(usac):
    names = ("backfill", "backfill_reason", "backfill_promoted_at", "backfill_promoted_reason")
    with db.engine.begin() as conn:
        conn.execute(insert(db.opportunities).values(notice_id="before", title="Kept"))
        for name in names:
            conn.execute(text(f"ALTER TABLE opportunities DROP COLUMN {name}"))
        db.app_settings.drop(conn)
    db.ensure_schema()
    db.ensure_schema()
    assert set(names) <= {c["name"] for c in inspect(db.engine).get_columns("opportunities")}
    assert inspect(db.engine).has_table("app_settings")
    with db.engine.connect() as conn:
        row = conn.execute(select(db.opportunities)).mappings().one()
        assert row["title"] == "Kept" and row["backfill"] is None
        assert conn.execute(select(db.opportunities.c.notice_id).where(
            backfill.visible_clause())).scalars().all() == ["before"]
