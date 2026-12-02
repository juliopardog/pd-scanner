"""Reliability: outside heartbeat, in-app health checks (open/resolve, email once),
digest status line, and what /system shows."""
from collections import namedtuple
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select

from conftest import BOT_TOKEN
from scanner import api as api_mod
from scanner import cycle, health, heartbeat
from scanner.db import engine, health_events, metadata, notification_failures, opportunities, runs

NOW = datetime(2026, 11, 27, 15, 0, tzinfo=timezone.utc)
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
Usage = namedtuple("Usage", "total used free")


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch):
    metadata.drop_all(engine)
    metadata.create_all(engine)
    # the test machine's real disk must not decide the result
    monkeypatch.setattr(health.shutil, "disk_usage", lambda _p: Usage(100, 10, 90))
    yield


@pytest.fixture
def mails(monkeypatch):
    sent = []
    monkeypatch.setattr(health, "_send", lambda subject, body: sent.append((subject, body)) or True)
    return sent


def run(job, status="ok", hours_ago=1.0, **stats):
    started = NOW - timedelta(hours=hours_ago)
    with engine.begin() as conn:
        conn.execute(insert(runs).values(job=job, started_at=started, finished_at=started, status=status,
                                         stats=stats))


def notice_seen(hours_ago):
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(notice_id=f"n{hours_ago}", title="t",
                                                  first_seen_at=NOW - timedelta(hours=hours_ago)))


# ------------------------------------------------------------- heartbeat ---

class FakeResp:
    def __init__(self, code):
        self.status_code = code


def test_heartbeat_off_without_url(monkeypatch):
    called = []
    monkeypatch.setattr(heartbeat.httpx, "post", lambda *a, **k: called.append(a))
    assert heartbeat.ping(True, url="") is False
    assert called == []


def test_heartbeat_success_and_fail_urls(monkeypatch):
    calls = []
    monkeypatch.setattr(heartbeat.httpx, "post",
                        lambda url, content, timeout: calls.append((url, content)) or FakeResp(200))
    assert heartbeat.ping(True, url="https://hc-ping.com/abc/") is True
    assert heartbeat.ping(False, "boom", url="https://hc-ping.com/abc") is True
    assert calls == [("https://hc-ping.com/abc", b""), ("https://hc-ping.com/abc/fail", b"boom")]


def test_heartbeat_never_raises(monkeypatch):
    def down(*a, **k):
        raise OSError("network unreachable")
    monkeypatch.setattr(heartbeat.httpx, "post", down)
    assert heartbeat.ping(True, url="https://hc-ping.com/abc") is False


def _stub_cycle(monkeypatch, fail=False):
    monkeypatch.setattr(cycle.ingest, "ingest_bulk", lambda: (_ for _ in ()).throw(RuntimeError("SAM down"))
                        if fail else {"skipped": "unchanged"})
    monkeypatch.setattr(cycle, "load_profiles", lambda: {})
    monkeypatch.setattr(cycle.scoring, "score_all", lambda p: {})
    monkeypatch.setattr(cycle.notify, "run", lambda *a, **k: {})


def test_cycle_pings_ok_and_fail(monkeypatch):
    pings = []
    monkeypatch.setattr(cycle.heartbeat, "ping", lambda ok, detail="": pings.append((ok, detail)))
    _stub_cycle(monkeypatch)
    cycle.run_cycle(use_api=False, read_documents=False)
    _stub_cycle(monkeypatch, fail=True)
    with pytest.raises(RuntimeError):
        cycle.run_cycle(use_api=False, read_documents=False)
    assert pings == [(True, ""), (False, "RuntimeError: SAM down")]


def test_dry_run_does_not_ping(monkeypatch):
    pings = []
    monkeypatch.setattr(cycle.heartbeat, "ping", lambda ok, detail="": pings.append(ok))
    _stub_cycle(monkeypatch)
    cycle.run_cycle(use_api=False, read_documents=False, dry_run=True)
    assert pings == []


# --------------------------------------------------------------- checks ---

def test_fresh_install_is_healthy():
    assert health.evaluate(NOW) == {}


def test_three_failed_scans():
    run("cycle", "failed", 7, error="KeyError: 'x'")
    run("cycle", "failed", 4, error="KeyError: 'x'")
    assert "cycle_failing" not in health.evaluate(NOW)   # two isn't a streak
    run("cycle", "failed", 1, error="KeyError: 'y'")
    assert "KeyError: 'y'" in health.evaluate(NOW)["cycle_failing"]


def test_step_failing_three_times_in_a_row():
    run("cycle", hours_ago=7, jev="error: HTTPStatusError: 401", documents={"files_read": 2})
    run("cycle", hours_ago=4, jev="error: HTTPStatusError: 401", documents="error: Timeout")
    run("cycle", hours_ago=1, jev="error: HTTPStatusError: 401", documents={"files_read": 0})
    got = health.evaluate(NOW)
    assert "401" in got["step:jev"]
    assert "step:documents" not in got
    assert health.title("step:jev") == "Jev second opinion keeps failing"


def test_alerts_failing_needs_three():
    with engine.begin() as conn:
        for i in range(3):
            conn.execute(insert(notification_failures).values(
                notice_id=f"n{i}", profile_id="p", channel="webhook", detail=f"HTTP 50{i}",
                failed_at=NOW - timedelta(hours=i)))
        conn.execute(insert(notification_failures).values(
            notice_id="old", profile_id="p", channel="email", detail="x", failed_at=NOW - timedelta(days=2)))
    got = health.evaluate(NOW)
    assert "Webhook alerts failed 3 times" in got["alerts_failing"]
    assert "Email" not in got["alerts_failing"]


def test_sam_file_stale_after_36_hours():
    run("ingest_bulk", "ok", 30)
    run("ingest_bulk", "skipped", 1, reason="etag unchanged")
    assert "sam_stale" not in health.evaluate(NOW)
    run("ingest_bulk", "ok", 40)
    with engine.begin() as conn:
        conn.execute(runs.delete().where(runs.c.started_at > NOW - timedelta(hours=35)))
    assert "40 hours" in health.evaluate(NOW)["sam_stale"]


def test_no_new_notices_for_three_days():
    notice_seen(80)
    assert "no_new_notices" in health.evaluate(NOW)
    notice_seen(2)
    assert "no_new_notices" not in health.evaluate(NOW)


def test_disk_nearly_full(monkeypatch):
    monkeypatch.setattr(health.shutil, "disk_usage", lambda _p: Usage(100e9, 90e9, 10e9))
    assert "90% full (10.0 GB free)" in health.evaluate(NOW)["disk"]


def test_backups_checked_only_once_they_exist():
    assert "backup_stale" not in health.evaluate(NOW)            # not set up yet: not a problem
    run("backup", "ok", 30, size_bytes=1)
    assert "backup_stale" not in health.evaluate(NOW)
    run("backup", "failed", 2, error="pg_dump: connection refused")
    with engine.begin() as conn:
        conn.execute(runs.update().where(runs.c.job == "backup", runs.c.status == "ok")
                     .values(started_at=NOW - timedelta(hours=50)))
    msg = health.evaluate(NOW)["backup_stale"]
    assert "50 hours" in msg and "connection refused" in msg


def test_offsite_copy_failing():
    run("backup", "ok", 2, offsite="s3")
    assert "backup_offsite" not in health.evaluate(NOW)
    run("backup", "ok", 1, offsite="failed", offsite_error="AccessDenied")
    assert "AccessDenied" in health.evaluate(NOW)["backup_offsite"]
    run("backup", "ok", 0.5, offsite="none")      # S3 not set up is shown in Settings, not alarmed
    assert "backup_offsite" not in health.evaluate(NOW)


def test_failed_restore_test():
    run("restore_test", "failed", 5, error="row counts differ: feedback 0 vs 41")
    assert "feedback 0 vs 41" in health.evaluate(NOW)["restore_test"]
    run("restore_test", "ok", 1)
    assert "restore_test" not in health.evaluate(NOW)


# ----------------------------------------------------- open / resolve ---

def fail_three():
    for h in (7, 4, 1):
        run("cycle", "failed", h, error="boom")


def test_problem_emails_once_then_resolves_once(mails):
    fail_three()
    out = health.sync(NOW)
    assert out["opened"] == ["cycle_failing"] and out["emailed"] == 1
    assert mails[0][0] == "[scanner] Problem: Scans are failing"
    assert health.sync(NOW + timedelta(hours=3))["emailed"] == 0   # still failing: no repeat
    run("cycle", "ok", 0)
    out = health.sync(NOW + timedelta(hours=6))
    assert out["resolved"] == ["cycle_failing"] and out["emailed"] == 1
    assert mails[1][0] == "[scanner] Resolved: Scans are failing"
    assert health.sync(NOW + timedelta(hours=9))["emailed"] == 0
    assert len(mails) == 2
    assert health.open_problems() == []


def test_failed_email_is_retried(monkeypatch):
    fail_three()
    monkeypatch.setattr(health, "_send", lambda s, b: False)
    assert health.sync(NOW)["emailed"] == 0
    sent = []
    monkeypatch.setattr(health, "_send", lambda s, b: sent.append(s) or True)
    assert health.sync(NOW)["emailed"] == 1
    assert sent == ["[scanner] Problem: Scans are failing"]


def test_resolved_before_ever_announced_sends_nothing(monkeypatch):
    fail_three()
    monkeypatch.setattr(health, "_send", lambda s, b: False)
    health.sync(NOW)
    run("cycle", "ok", 0)
    sent = []
    monkeypatch.setattr(health, "_send", lambda s, b: sent.append(s) or True)
    health.sync(NOW)
    assert sent == []
    with engine.connect() as conn:
        assert conn.execute(select(health_events.c.notified_resolved_at)).scalar() is not None


def test_detail_updates_without_new_event(mails):
    fail_three()
    health.sync(NOW)
    run("cycle", "failed", 0, error="new error")
    health.sync(NOW)
    with engine.connect() as conn:
        rows = conn.execute(select(health_events)).all()
    assert len(rows) == 1 and "new error" in rows[0].detail
    assert len(mails) == 1


def test_recipients_are_the_alert_recipients():
    assert health.recipients() == ["julio@pardodigital.com"]


# -------------------------------------------------- digest and /system ---

NO_KEY = (" SCAN INCOMPLETE: same-day keyed search skipped — key not set; "
          "postings arrive with next CSV.")


def test_digest_line(mails):
    # tests run without a SAM key, so the digest says the same-day search is off
    assert health.digest_line() == "System: healthy." + NO_KEY
    run("backup", "ok", 0.2)
    assert health.digest_line(NOW) == "System: healthy. Last backup under an hour ago." + NO_KEY
    assert health.digest_line(NOW + timedelta(days=4)) == "System: healthy. Last backup 4 days ago." + NO_KEY
    fail_three()
    health.sync(NOW)
    assert health.digest_line().startswith("System: 1 problem: Scans are failing.")


def test_digest_line_shows_key_usage(mails, monkeypatch):
    from scanner import samcalls
    from scanner.config import settings
    monkeypatch.setattr(settings, "sam_api_key", "test-not-a-real-key")
    monkeypatch.setattr(settings, "sam_api_daily_calls", 8)
    now = datetime.now(timezone.utc)
    samcalls.CallCounter(samcalls.KEYED).record("search", now=now)
    samcalls.record_key_response(200, now=now)
    line = health.digest_line(now)
    assert line.endswith("SAM key: ok, 1/8 calls today.")
    assert "test-not-a-real-key" not in line
    samcalls.record_key_response(401, now=now)
    line = health.digest_line(now)
    assert "SAM key: invalid" in line
    assert "SCAN INCOMPLETE: same-day keyed search skipped — key invalid (HTTP 401)" in line


def test_system_shows_health_and_backup(mails):
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        conn.execute(insert(runs).values(job="cycle", started_at=now, finished_at=now, status="ok", stats={}))
        conn.execute(insert(runs).values(job="backup", started_at=now, finished_at=now, status="ok",
                                         stats={"size_bytes": 123, "offsite": "s3"}))
        conn.execute(insert(health_events).values(check="sam_stale", detail="SAM quiet", opened_at=now))
        conn.execute(insert(health_events).values(check="cycle_failing", detail="dup", opened_at=now))
    with TestClient(api_mod.app, base_url="https://testserver") as c:
        s = c.get("/system", headers=BOT).json()
    assert s["status"] == "degraded"
    assert "SAM.gov file is stale: SAM quiet" in s["problems"]
    assert not any("dup" in p for p in s["problems"])     # scan failures are described elsewhere
    assert s["backup"]["last_ok"]["stats"]["offsite"] == "s3"
    assert s["heartbeat_configured"] is False
    assert {e["check"] for e in s["health_events"]} == {"sam_stale", "cycle_failing"}


def test_digest_email_starts_with_system_line(monkeypatch):
    from scanner import notify
    sent = []

    class FakeSMTP:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self): pass
        def login(self, *a): pass
        def send_message(self, msg): sent.append(msg)

    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)
    ok, _ = notify.send_email(["a@x.com"], "digest", [], intro="System: healthy.")
    assert ok
    body = sent[0].get_body(("plain",)).get_content()
    assert body.startswith("System: healthy.")
    assert "<p>System: healthy.</p>" in sent[0].get_body(("html",)).get_content()
    assert notify._health_line().startswith("System:")
