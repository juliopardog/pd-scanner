"""Worker schedule for the public NC / FL / PA / VA listings, and their /system status.

Offline: the portals are served by the `offline` fixture from test_sled_scrapers.
Every time comes from a fake clock passed in or patched, never the real date.
"""
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from conftest import BOT_TOKEN
from scanner import db, scheduler
from scanner.config import settings
from scanner.sled import runner, schedule
from test_sled_scrapers import offline  # noqa: F401  (fixture)

ET = ZoneInfo("America/New_York")
MONDAY = date(2026, 9, 28)


def at(day: int, hour: int, minute: int = 0) -> datetime:
    """UTC time for MONDAY + `day` days at hour:minute Eastern (day 5 = Saturday)."""
    d = MONDAY + timedelta(days=day)
    return datetime(d.year, d.month, d.day, hour, minute, tzinfo=ET).astimezone(timezone.utc)


@pytest.fixture
def clock(monkeypatch, offline):  # noqa: F811
    """A settable fake clock for the schedule and the runner; defaults to Wednesday 9 AM ET."""
    monkeypatch.setattr(settings, "sled_enabled", True)
    monkeypatch.setattr(settings, "sled_hour", 8)
    state = {"now": at(2, 9)}
    monkeypatch.setattr(schedule, "utcnow", lambda: state["now"])
    monkeypatch.setattr(runner, "utcnow", lambda: state["now"])
    return state


def batches():
    with db.engine.connect() as conn:
        return conn.execute(select(func.count(func.distinct(db.sled_sync_runs.c.started_at)))).scalar()


def lead_count():
    with db.engine.connect() as conn:
        return conn.execute(select(func.count()).select_from(db.opportunities)).scalar()


def test_monday_is_a_monday():
    assert MONDAY.weekday() == 0 and at(5, 9).astimezone(ET).weekday() == 5


# ------------------------------------------------------------------ due() ---

def test_due_after_hour_on_weekdays_only(clock):
    assert schedule.due(at(2, 9)) is True
    assert schedule.due(at(2, 8, 0)) is True
    assert schedule.due(at(2, 7, 59)) is False
    assert schedule.due(at(0, 8)) is True and schedule.due(at(4, 23)) is True
    assert schedule.due(at(5, 9)) is False          # Saturday
    assert schedule.due(at(6, 9)) is False          # Sunday


def test_due_respects_hour_setting_and_disabled(clock, monkeypatch):
    monkeypatch.setattr(settings, "sled_hour", 11)
    assert schedule.due(at(2, 10)) is False and schedule.due(at(2, 11)) is True
    monkeypatch.setattr(settings, "sled_enabled", False)
    assert schedule.due(at(2, 12)) is False


def test_due_uses_eastern_midnight_not_utc(clock):
    # 9 PM Eastern on Wednesday is already Thursday in UTC; a run then still counts for Wednesday.
    runner.sync(trigger="worker", now=at(2, 21))
    assert schedule.due(at(2, 23)) is False
    assert schedule.due(at(3, 9)) is True


# -------------------------------------------------------------- sled_tick ---

def test_tick_runs_once_per_day_even_across_restarts(clock, monkeypatch):
    calls = []
    real = runner.sync
    monkeypatch.setattr(runner, "sync", lambda **kw: calls.append(kw) or real(**kw))
    scheduler.sled_tick()
    assert len(calls) == 1 and calls[0]["trigger"] == "worker"
    assert batches() == 1 and lead_count() == 4
    # A later check the same day, or a restarted worker (no in-memory state), does nothing.
    clock["now"] = at(2, 15)
    scheduler.sled_tick()
    scheduler.sled_tick()
    assert len(calls) == 1 and batches() == 1
    # Next weekday it runs again; no lead is removed, unchanged leads stay.
    clock["now"] = at(3, 9)
    scheduler.sled_tick()
    assert len(calls) == 2 and batches() == 2 and lead_count() == 4


def test_tick_skips_before_hour_weekend_and_when_disabled(clock, monkeypatch):
    calls = []
    monkeypatch.setattr(runner, "sync", lambda **kw: calls.append(kw) or {})
    for now in (at(2, 7, 30), at(5, 9), at(6, 12)):
        clock["now"] = now
        scheduler.sled_tick()
    monkeypatch.setattr(settings, "sled_enabled", False)
    clock["now"] = at(2, 9)
    scheduler.sled_tick()
    assert calls == []


def test_tick_retries_failures_three_times_a_day(clock, offline):  # noqa: F811
    for s in offline:
        offline[s] = 503
    for minute in range(0, 50, 5):           # the worker checks every 5 minutes
        clock["now"] = at(2, 9, minute)
        scheduler.sled_tick()
    assert batches() == schedule.MAX_FAILED_RUNS_PER_DAY
    assert lead_count() == 0
    clock["now"] = at(3, 9)
    assert schedule.due() is True            # tomorrow it tries again


def test_one_state_succeeding_counts_as_todays_run(clock, offline):  # noqa: F811
    for s in ("NC", "FL", "PA"):
        offline[s] = 500
    scheduler.sled_tick()
    clock["now"] = at(2, 9, 5)
    assert schedule.due() is False
    scheduler.sled_tick()
    assert batches() == 1


def test_manual_cli_run_does_not_replace_the_worker_run(clock):
    runner.sync("NC", trigger="cli", now=at(2, 8, 30))
    assert schedule.due() is True


def test_tick_never_raises(clock, monkeypatch, capsys):
    def boom(*_a, **_k):
        raise RuntimeError("database gone")
    monkeypatch.setattr(schedule, "due", boom)
    scheduler.sled_tick()
    assert "database gone" in capsys.readouterr().err
    monkeypatch.setattr(schedule, "due", lambda *a, **k: True)
    monkeypatch.setattr(runner, "sync", boom)
    scheduler.sled_tick()
    assert "database gone" in capsys.readouterr().err


def test_main_loop_calls_sled_tick_after_gpr_tick(monkeypatch):
    order = []

    class Stop(BaseException):
        pass

    def sleep(_s):
        raise Stop
    monkeypatch.setattr(scheduler, "init_db", lambda: None)
    monkeypatch.setattr(scheduler, "digest_sent_today", lambda now: True)
    monkeypatch.setattr(scheduler, "cycle", lambda digest: order.append("cycle"))
    monkeypatch.setattr(scheduler, "check_health", lambda: None)
    monkeypatch.setattr(scheduler, "gpr_tick", lambda: order.append("gpr"))
    monkeypatch.setattr(scheduler, "sled_tick", lambda: order.append("sled"))
    monkeypatch.setattr(scheduler, "erate_tick", lambda: order.append("erate"))
    monkeypatch.setattr(scheduler.time, "sleep", sleep)
    with pytest.raises(Stop):
        scheduler.main()
    assert order == ["cycle", "gpr", "sled", "erate"]


# ------------------------------------------------------------ next_run_at ---

def test_next_run_at(clock):
    eight = lambda day: at(day, 8)  # noqa: E731
    assert schedule.next_run_at(at(2, 6)) == eight(2)
    assert schedule.next_run_at(at(2, 9)) == at(2, 9)               # due now
    assert schedule.next_run_at(at(2, 9), ran_today=True) == eight(3)
    assert schedule.next_run_at(at(4, 9), ran_today=True) == eight(7)  # Friday -> Monday
    assert schedule.next_run_at(at(5, 9)) == eight(7)               # Saturday -> Monday
    assert schedule.next_run_at(at(6, 6)) == eight(7)               # Sunday -> Monday


# ---------------------------------------------------------- /system sled ---

def test_status_before_any_run(clock):
    st = schedule.system_status(at(2, 6))
    assert st["enabled"] is True and st["problem"] is None and st["last_run"] is None
    assert st["schedule"] == {"hour": 8, "weekdays_only": True, "timezone": "America/New_York"}
    assert set(st["states"]) == {"NC", "FL", "PA", "VA"} and not any(st["states"].values())
    assert st["next_run_at"] == at(2, 8).isoformat() and st["open_count"] == 0


def test_status_after_ok_run(clock):
    scheduler.sled_tick()
    now = at(2, 10)
    st = schedule.system_status(now)
    assert st["problem"] is None and st["failing_states"] == []
    assert {s: r["status"] for s, r in st["states"].items()} == dict.fromkeys(("NC", "FL", "PA", "VA"), "ok")
    assert st["states"]["NC"]["new"] == 1 and st["states"]["NC"]["trigger"] == "worker"
    last = st["last_run"]
    assert last["status"] == "ok" and last["states"] == 4 and last["new"] == 4 and last["errors"] == 0
    assert last["started_at"] == at(2, 9).isoformat() == st["last_ok_at"]
    assert st["next_run_at"] == at(3, 8).isoformat()
    assert st["open_count"] == 4                                     # fixture deadlines are after `now`
    assert schedule.system_status(at(2, 10) + timedelta(days=120))["open_count"] == 0


def test_status_reports_failing_states(clock, offline):  # noqa: F811
    offline["PA"] = 503
    scheduler.sled_tick()
    st = schedule.system_status(at(2, 10))
    assert st["failing_states"] == ["PA"] and st["last_run"]["status"] == "partial"
    assert st["last_run"]["errors"] == 1
    assert "PA" in st["problem"] and "HTTP 503" in st["problem"]


def test_status_reports_every_state_failing(clock, offline):  # noqa: F811
    for s in offline:
        offline[s] = 503
    scheduler.sled_tick()
    st = schedule.system_status(at(2, 10))
    assert st["last_run"]["status"] == "failed" and st["last_ok_at"] is None
    assert "every state" in st["problem"]
    assert st["next_run_at"] == at(2, 10).isoformat()               # retries at the next check


def test_status_reports_stale_and_disabled(clock, monkeypatch):
    scheduler.sled_tick()
    st = schedule.system_status(at(2, 9) + timedelta(days=5))
    assert "No successful public state listing check since" in st["problem"]
    monkeypatch.setattr(settings, "sled_enabled", False)
    st = schedule.system_status(at(2, 9) + timedelta(days=5))
    assert st["enabled"] is False and st["problem"] is None and st["next_run_at"] is None


def test_system_endpoint_includes_sled(clock, offline, monkeypatch):  # noqa: F811
    from scanner import api as api_mod
    offline["VA"] = 503
    scheduler.sled_tick()
    h = {"Authorization": f"Bearer {BOT_TOKEN}"}
    with TestClient(api_mod.app, base_url="https://testserver") as c:
        body = c.get("/system", headers=h).json()
        sled = body["sled"]
        assert sled["enabled"] is True and sled["states"]["VA"]["status"] == "failed"
        assert sled["problem"] in body["problems"] and body["status"] != "ok"

        def boom(_now=None):
            raise RuntimeError("bad")
        monkeypatch.setattr(schedule, "system_status", boom)
        r = c.get("/system", headers=h)
        assert r.status_code == 200
        assert r.json()["sled"]["problem"] == "Public state listing status unavailable (RuntimeError)"
