"""newtab.backlog: a read-only wake-up when open leads still have no analyst note."""
import hashlib
import hmac
from datetime import datetime, timedelta, timezone

from sqlalchemy import insert, inspect, select, text, update

from scanner import api, backlog, cycle, gpr, gpr_run, notify
from scanner.config import load_profiles, settings
from scanner.db import (
    annotations, engine, ensure_schema, feedback, metadata, opportunities, scores,
    webhook_cursors,
)

PID = "pardo-digital"
NOW = datetime(2026, 12, 11, 15, 0, tzinfo=timezone.utc)
LEAD_TABLES = (opportunities, feedback, annotations, scores)


def setup_function():
    metadata.drop_all(engine)
    metadata.create_all(engine)


def add(nid, *, deadline=None, no_deadline=False, bucket="interested", label=None,
        active="Yes", source="bulk_csv", author=None, kind=None):
    if no_deadline:
        deadline = None
    elif deadline is None:
        deadline = NOW + timedelta(days=30)
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(
            notice_id=nid, title=nid, type="Solicitation", active=active,
            response_deadline=deadline, source=source, version=1, content_hash="h"))
        conn.execute(insert(scores).values(
            notice_id=nid, profile_id=PID, score=70, bucket=bucket, pursuit="bid"))
        if label:
            conn.execute(insert(feedback).values(
                notice_id=nid, profile_id=PID, label=label, author="julio"))
        if author:
            conn.execute(insert(annotations).values(
                notice_id=nid, profile_id=PID, author=author,
                kind=kind or "fit_assessment", body="scoped"))


def snapshot():
    out = {}
    with engine.connect() as conn:
        for table in LEAD_TABLES:
            cols = list(table.c)
            rows = conn.execute(select(table).order_by(cols[0])).all()
            out[table.name] = [tuple(r._mapping[c.name] for c in cols) for r in rows]
    return out


def cursor():
    with engine.connect() as conn:
        return conn.execute(select(webhook_cursors.c.last_sent_at).where(
            webhook_cursors.c.profile_id == PID,
            webhook_cursors.c.event == backlog.EVENT)).scalar()


def sent(monkeypatch):
    monkeypatch.setattr(settings, "webhook_url", "https://bots.example.test/hook")
    monkeypatch.setattr(settings, "webhook_secret", "test-secret")
    calls = []

    def fake(body):
        calls.append(body)
        return True, "HTTP 204"
    monkeypatch.setattr(backlog, "send_webhook", fake)
    return calls


def test_fires_when_more_than_three_are_unscoped(monkeypatch):
    calls = sent(monkeypatch)
    for i in range(4):
        add(f"n{i}")
    before = snapshot()
    stats = backlog.consider(load_profiles(), now=NOW)
    assert snapshot() == before
    assert stats[PID]["fired"] is True
    body = calls[0]
    assert body["event"] == "newtab.backlog"
    assert body["profile_id"] == PID
    assert body["unscoped_count"] == 4
    assert body["soonest_due"] == (NOW + timedelta(days=30)).isoformat()
    assert body["notice_ids"] == ["n0", "n1", "n2", "n3"]
    assert set(body) == {"event", "profile_id", "unscoped_count", "soonest_due", "notice_ids"}
    assert cursor() is not None


def test_fires_when_one_lead_is_due_within_ten_days(monkeypatch):
    calls = sent(monkeypatch)
    due = NOW + timedelta(days=9)
    add("soon", deadline=due)
    add("later", deadline=NOW + timedelta(days=11))
    add("open", no_deadline=True)
    stats = backlog.consider(load_profiles(), now=NOW)
    assert stats[PID]["fired"] is True
    assert calls[0]["notice_ids"] == ["soon", "later", "open"]
    assert calls[0]["soonest_due"] == due.isoformat()
    assert calls[0]["unscoped_count"] == 3


def test_ten_day_boundary_fires_and_three_quiet_leads_do_not(monkeypatch):
    calls = sent(monkeypatch)
    add("edge", deadline=NOW + timedelta(days=10))
    assert backlog.consider(load_profiles(), now=NOW)[PID]["fired"] is True
    assert calls[-1]["notice_ids"] == ["edge"]

    metadata.drop_all(engine)
    metadata.create_all(engine)
    calls.clear()
    for i in range(3):
        add(f"q{i}", deadline=NOW + timedelta(days=11))
    stats = backlog.consider(load_profiles(), now=NOW)
    assert stats[PID]["fired"] is False
    assert calls == []
    assert cursor() is None


def test_debounce_holds_for_two_hours_then_sends_again(monkeypatch):
    calls = sent(monkeypatch)
    for i in range(4):
        add(f"n{i}")
    assert backlog.consider(load_profiles(), now=NOW)[PID]["fired"] is True
    assert backlog.consider(load_profiles(), now=NOW + timedelta(hours=2) - timedelta(seconds=1))[PID]["fired"] is False
    assert len(calls) == 1
    assert backlog.consider(load_profiles(), now=NOW + timedelta(hours=2))[PID]["fired"] is True
    assert len(calls) == 2


def test_clearing_the_backlog_resets_the_debounce(monkeypatch):
    calls = sent(monkeypatch)
    for i in range(4):
        add(f"n{i}", deadline=NOW + timedelta(days=30))
    assert backlog.consider(load_profiles(), now=NOW)[PID]["fired"] is True
    with engine.begin() as conn:
        conn.execute(update(opportunities).values(response_deadline=NOW - timedelta(days=1)))
    assert backlog.consider(load_profiles(), now=NOW + timedelta(minutes=5))[PID]["fired"] is False
    assert cursor() is None
    with engine.begin() as conn:
        conn.execute(update(opportunities).values(response_deadline=NOW + timedelta(days=30)))
    assert backlog.consider(load_profiles(), now=NOW + timedelta(minutes=10))[PID]["fired"] is True
    assert len(calls) == 2


def test_analyst_notes_rejections_and_expired_leads_are_not_unscoped(monkeypatch):
    calls = sent(monkeypatch)
    add("plain")
    add("noted", author="grok-analyst")
    add("other-note", author="julio")          # a note from anyone else still counts
    add("summary", author="grok-analyst", kind="summary")
    add("rejected", label="not_useful")
    add("passed", label="not_interested")
    add("won", label="won")
    add("old-bid", label="bid")
    with engine.begin() as conn:               # a later rejection beats an earlier bid
        conn.execute(insert(feedback).values(
            notice_id="old-bid", profile_id=PID, label="no_bid", author="julio"))
    add("kept", label="bid", bucket="not_useful")   # his label keeps a low score in the set
    add("maybe", bucket="maybe")
    add("noise", bucket="not_useful")
    add("inactive", active="No")
    add("blank-active", active=None)
    add("expired", deadline=NOW - timedelta(hours=1))
    add("georgia", source="gpr", label="bid", bucket="not_useful")
    add("hand", source="manual")
    stats = backlog.consider(load_profiles(), now=NOW)
    assert stats[PID]["fired"] is True
    assert set(calls[0]["notice_ids"]) == {
        "plain", "other-note", "summary", "kept", "maybe", "georgia", "hand", "blank-active"}
    assert "noted" not in calls[0]["notice_ids"]
    assert "expired" not in calls[0]["notice_ids"]
    assert "rejected" not in calls[0]["notice_ids"]


def test_bidsculper_and_old_grok_analyst_notes_both_count(monkeypatch):
    """bidsculper is grok-analyst's new name: notes from either take a lead off
    the backlog; other bots' notes do not. SCANNER_ANALYST_BOTS overrides."""
    add("new-name", author="bidsculper")
    add("old-name", author="grok-analyst")
    add("writer", author="bid-writer")
    add("plain")
    assert {r["notice_id"] for r in backlog.unscoped(PID, NOW)} == {"writer", "plain"}
    monkeypatch.setattr(settings, "analyst_bots", ("bidsculper",))
    assert {r["notice_id"] for r in backlog.unscoped(PID, NOW)} == {"writer", "plain", "old-name"}
    monkeypatch.setattr(settings, "analyst_bots", ())             # blank env -> the default pair
    assert {r["notice_id"] for r in backlog.unscoped(PID, NOW)} == {"writer", "plain"}


def test_a_failed_send_does_not_start_the_debounce_or_raise(monkeypatch):
    monkeypatch.setattr(settings, "webhook_url", "https://bots.example.test/hook")
    monkeypatch.setattr(backlog, "send_webhook", lambda body: (False, "HTTP 500"))
    for i in range(4):
        add(f"n{i}")
    stats = backlog.consider(load_profiles(), now=NOW)
    assert stats[PID]["fired"] is False
    assert stats[PID]["failed"] == "HTTP 500"
    assert cursor() is None

    def boom(body):
        raise RuntimeError("connection reset")
    monkeypatch.setattr(backlog, "send_webhook", boom)
    stats = backlog.consider(load_profiles(), now=NOW + timedelta(minutes=1))
    assert stats[PID]["fired"] is False
    assert "connection reset" in stats[PID]["failed"]
    assert cursor() is None

    calls = []
    monkeypatch.setattr(backlog, "send_webhook", lambda body: calls.append(body) or (True, "HTTP 204"))
    assert backlog.consider(load_profiles(), now=NOW + timedelta(minutes=2))[PID]["fired"] is True
    assert len(calls) == 1


def test_dry_run_and_a_disabled_webhook_do_not_send_or_remember(monkeypatch):
    calls = sent(monkeypatch)
    for i in range(4):
        add(f"n{i}")
    assert backlog.consider(load_profiles(), now=NOW, dry_run=True)[PID]["fired"] is False
    assert calls == []
    assert cursor() is None
    monkeypatch.setattr(settings, "webhook_url", "")
    assert backlog.consider(load_profiles(), now=NOW)[PID]["fired"] is False
    assert cursor() is None
    # A dry run also leaves a cursor that a real run already stored, even when
    # the backlog has since cleared.
    monkeypatch.setattr(settings, "webhook_url", "https://bots.example.test/hook")
    assert backlog.consider(load_profiles(), now=NOW)[PID]["fired"] is True
    remembered = cursor()
    with engine.begin() as conn:
        conn.execute(update(opportunities).values(response_deadline=NOW - timedelta(days=1)))
    assert backlog.consider(load_profiles(), now=NOW, dry_run=True)[PID]["fired"] is False
    assert cursor() == remembered


def test_an_existing_database_gains_the_cursor_table():
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE webhook_cursors"))
        assert "webhook_cursors" not in inspect(conn).get_table_names()
    ensure_schema()
    with engine.connect() as conn:
        assert "webhook_cursors" in inspect(conn).get_table_names()


def test_rejection_labels_match_the_dashboard():
    assert set(api.MANUAL_REJECTIONS).issubset(set(backlog.CLOSED_LABELS))
    assert "won" in backlog.CLOSED_LABELS


def test_backlog_is_signed_like_every_other_webhook(monkeypatch):
    monkeypatch.setattr(settings, "webhook_url", "https://bots.example.test/hook")
    monkeypatch.setattr(settings, "webhook_secret", "s3cret")
    monkeypatch.setattr(settings, "webhook_token", "bot-token")
    captured = {}

    class Response:
        is_success = True
        status_code = 204

    def fake_post(url, content, headers, timeout):
        captured["url"] = url
        captured["body"] = content
        captured["headers"] = headers
        return Response()

    monkeypatch.setattr(notify.httpx, "post", fake_post)
    for i in range(4):
        add(f"n{i}")
    assert backlog.consider(load_profiles(), now=NOW)[PID]["fired"] is True
    expected = "sha256=" + hmac.new(b"s3cret", captured["body"], hashlib.sha256).hexdigest()
    assert captured["url"] == "https://bots.example.test/hook"
    assert captured["headers"]["X-Scanner-Signature"] == expected
    assert captured["headers"]["Authorization"] == "Bearer bot-token"
    assert b'"event": "newtab.backlog"' in captured["body"]


def test_cycle_firing_the_event_does_not_change_leads(monkeypatch):
    calls = sent(monkeypatch)
    # run_cycle calls consider() with the wall clock, not the frozen NOW above.
    live = datetime.now(timezone.utc)
    for i in range(4):
        add(f"n{i}", deadline=live + timedelta(days=30),
            label="bid" if i == 0 else None, source="gpr" if i == 1 else "bulk_csv")
    add("noted", deadline=live + timedelta(days=30), author="grok-analyst")
    before = snapshot()

    def noop(*_a, **_k):
        return {}
    monkeypatch.setattr(cycle.ingest, "ingest_bulk", noop)
    monkeypatch.setattr(cycle.scoring, "score_all", noop)
    monkeypatch.setattr(cycle.gate, "run", noop)
    monkeypatch.setattr(cycle.gate, "site_visit_alerts", noop)
    monkeypatch.setattr(cycle.value, "run", noop)
    monkeypatch.setattr(cycle.deadlines, "run", noop)
    monkeypatch.setattr(cycle.notify, "run", noop)

    out = cycle.run_cycle(use_api=False, read_documents=False, trigger="test")
    assert out["backlog"][PID]["fired"] is True
    assert calls[0]["event"] == "newtab.backlog"
    assert "noted" not in calls[0]["notice_ids"]
    assert snapshot() == before


def test_a_failing_backlog_does_not_fail_the_cycle(monkeypatch):
    monkeypatch.setattr(cycle.ingest, "ingest_bulk", lambda: {})
    monkeypatch.setattr(cycle.scoring, "score_all", lambda p: {})
    monkeypatch.setattr(cycle.gate, "run", lambda p: {})
    monkeypatch.setattr(cycle.gate, "site_visit_alerts", lambda *a, **k: {})
    monkeypatch.setattr(cycle.value, "run", lambda p: {})
    monkeypatch.setattr(cycle.deadlines, "run", lambda *a, **k: {})
    monkeypatch.setattr(cycle.notify, "run", lambda *a, **k: {})

    def boom(*_a, **_k):
        raise RuntimeError("backlog down")
    monkeypatch.setattr(backlog, "consider", boom)
    out = cycle.run_cycle(use_api=False, read_documents=False, trigger="test")
    assert "backlog down" in out["backlog"]


def test_a_successful_gpr_run_fires_the_same_event(monkeypatch):
    calls = sent(monkeypatch)
    for i in range(4):
        add(f"g{i}", source="manual")
    before = snapshot()

    class GC:
        calls = {"search": 1}
        failures = {}

        def list_open(self):
            return [{"esource_number": "E1"}], {"unique": 1, "records_total": 1}

    monkeypatch.setattr(gpr_run, "save_listing", lambda rows, now: "listing.json")
    monkeypatch.setattr(gpr_run, "sync_listing", lambda conn, rows, info, now: {
        "new": [], "dropped": [], "changed": [], "drop_check": "ok"})
    monkeypatch.setattr(gpr_run, "record_closing_changes", lambda conn, before, now: [])
    monkeypatch.setattr(gpr_run, "detail_targets", lambda conn, sync, cfg, now: [])
    monkeypatch.setattr(gpr_run, "fetch_details", lambda *a, **k: {"failed": 0})
    monkeypatch.setattr(gpr_run, "apply_fit", lambda *a, **k: {})
    monkeypatch.setattr(gpr_run, "check_close_times", lambda *a, **k: {})
    monkeypatch.setattr(gpr_run, "send_report", lambda *a, **k: {})
    monkeypatch.setattr(gpr_run, "purge_html", lambda *a, **k: 0)

    stats = gpr_run.run(gc=GC(), now=NOW, trigger="test")
    assert stats["backlog"][PID]["fired"] is True
    assert calls[0]["notice_ids"] == ["g0", "g1", "g2", "g3"]
    assert snapshot() == before


def test_a_failed_gpr_run_does_not_fire(monkeypatch):
    calls = sent(monkeypatch)
    for i in range(4):
        add(f"g{i}")

    class GC:
        calls = {}
        failures = {}

        def list_open(self):
            return [], {"unique": 0, "records_total": 0}

    try:
        gpr_run.run(gc=GC(), now=NOW, trigger="test")
    except gpr.GprError:
        pass
    else:
        raise AssertionError("an empty GPR listing should fail the run")
    assert calls == []
    assert cursor() is None


def test_a_bots_rejection_on_hold_keeps_the_lead_in_the_backlog():
    """While a bot's no-bid waits its day, the lead is still open and still needs a fit note."""
    add("held")
    add("counted")
    with engine.begin() as conn:
        conn.execute(insert(feedback).values(notice_id="held", profile_id=PID, label="no_bid",
                                             author="bidsculper", created_at=NOW - timedelta(hours=2)))
        conn.execute(insert(feedback).values(notice_id="counted", profile_id=PID, label="no_bid",
                                             author="bidsculper", created_at=NOW - timedelta(hours=30)))
    ids = {r["notice_id"] for r in backlog.unscoped(PID, now=NOW)}
    assert "held" in ids and "counted" not in ids
