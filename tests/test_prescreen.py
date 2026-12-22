"""Fix 4 (Dec 22): Gemini pre-screen. No network: the Gemini client is faked."""
import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import insert, select, update

from scanner import backlog, notify, prescreen
from scanner.config import load_profiles, settings
from scanner.db import annotations, engine, feedback, metadata, notifications, prescreen_results, scores
from test_awards import notice, seed

PID = "pardo-digital"


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch):
    metadata.drop_all(engine)
    metadata.create_all(engine)
    SCORES.clear()
    monkeypatch.setattr(settings, "alert_emails", "")
    monkeypatch.setattr(settings, "smtp_host", "")
    monkeypatch.setattr(settings, "gemini_api_key", "test-key")
    monkeypatch.delenv("SCANNER_PRESCREEN_MODE", raising=False)
    yield


class Resp:
    def __init__(self, status, data):
        self.status_code, self._data, self.text = status, data, json.dumps(data)

    def json(self):
        return self._data


class FakeGemini:
    """Answers skip for titles containing 'Janitorial', review otherwise."""
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def post(self, url, json=None, headers=None):
        self.calls.append(url)
        if self.fail:
            return Resp(500, {"error": "boom"})
        text = json["contents"][0]["parts"][0]["text"]
        verdict = "skip" if "Janitorial" in text else "review"
        out = {"verdict": verdict, "reason": f"{verdict} it", "blockers": []}
        return Resp(200, {"candidates": [{"content": {"parts": [{"text": __import__("json").dumps(out)}]}}],
                          "usageMetadata": {"promptTokenCount": 15000, "candidatesTokenCount": 60}})

    def close(self):
        pass


SCORES: dict = {}     # each seed() rescores every notice, so test scores are set again after it


def lead(nid, title, score=60, bucket="interested", label=None):
    seed(notice(nid, title=title, solicitation_number=f"SOL-{nid}"))
    SCORES[nid] = (score, bucket)
    with engine.begin() as conn:
        for n, (sc, bk) in SCORES.items():
            conn.execute(update(scores).where(scores.c.notice_id == n).values(score=sc, bucket=bk))
        if label:
            conn.execute(insert(feedback).values(notice_id=nid, profile_id=PID, label=label, author="julio"))


def profiles(mode=None):
    p = load_profiles()
    if mode:
        p[PID]["prescreen"] = {"enabled": True, "mode": mode}
    return p


def test_off_without_a_key_and_shadow_by_default(monkeypatch):
    p = load_profiles()[PID]
    assert prescreen.mode(p) == "shadow"
    monkeypatch.setenv("SCANNER_PRESCREEN_MODE", "active")
    assert prescreen.mode(p) == "active"
    monkeypatch.setattr(settings, "gemini_api_key", "")
    assert prescreen.mode(p) == "off"
    assert "skipped" in prescreen.run(load_profiles())


def test_run_screens_unmarked_leads_and_prices_them():
    lead("j1", "Janitorial services Building 4")
    lead("f1", "Flooring replacement Building 10")
    lead("m1", "Janitorial and flooring", label="bid")       # marked: bypasses the screen
    fake = FakeGemini()
    stats = prescreen.run(profiles("shadow"), client=fake)
    assert stats["skip"] == 1 and stats["review"] == 1 and len(fake.calls) == 2
    assert stats["cost_usd"] == pytest.approx(2 * (15000 * 0.30 + 60 * 2.50) / 1e6, abs=1e-4)
    assert "gemini-3.5-flash-lite" in fake.calls[0]
    assert prescreen.run(profiles("shadow"), client=fake)["candidates"] == 0     # not paid for twice


def test_shadow_holds_nothing_back():
    hooks = []
    lead("j1", "Janitorial services Building 4")
    prescreen.run(profiles("shadow"), client=FakeGemini())
    p = profiles("shadow")
    with engine.connect() as conn:
        assert prescreen.held_back(conn, p[PID], ["j1"], {}) == {}
    assert [r["notice_id"] for r in backlog.unscoped(PID, datetime.now(timezone.utc), p[PID])] == ["j1"]
    del hooks


def test_active_gate_holds_back_skips_but_never_marked_leads(monkeypatch):
    sent = []
    monkeypatch.setattr(settings, "webhook_url", "https://bots.example.test/hook")
    monkeypatch.setattr(notify, "send_webhook", lambda body: (sent.append(body) or True, "HTTP 204"))
    lead("j1", "Janitorial services Building 4")
    lead("f1", "Flooring replacement Building 10")
    lead("m1", "Janitorial and flooring", label="bid")
    p = profiles("active")
    prescreen.run(p, client=FakeGemini())
    stats = notify.run(p)
    assert sorted(b["notice_id"] for b in sent) == ["f1", "m1"]
    assert stats[PID]["webhook"]["skipped_prescreen"] == 1
    with engine.connect() as conn:
        assert conn.execute(select(notifications.c.detail).where(
            notifications.c.notice_id == "j1")).scalar().startswith("pre-screen skip")
    assert [r["notice_id"] for r in backlog.unscoped(PID, datetime.now(timezone.utc), p[PID])] == ["f1", "m1"]


def test_a_failed_call_holds_nothing_back():
    lead("j1", "Janitorial services Building 4")
    p = profiles("active")
    stats = prescreen.run(p, client=FakeGemini(fail=True))
    assert stats["errors"] == 1
    with engine.connect() as conn:
        assert conn.execute(select(prescreen_results.c.error)).scalar().startswith("PrescreenError")
        assert prescreen.held_back(conn, p[PID], ["j1"], {}) == {}


def test_backtest_reports_a_kept_lead_it_would_skip():
    lead("keep", "Janitorial and floor care, Fort Gordon", score=30, label="research")   # low score, kept
    lead("drop", "Janitorial services Building 4")
    lead("good", "Flooring replacement Building 10")
    with engine.begin() as conn:
        for nid in ("drop", "good"):
            conn.execute(insert(annotations).values(notice_id=nid, profile_id=PID, author="bidsculper",
                                                    kind="fit_assessment", body="scoped", notice_version=1))
    r = prescreen.backtest(profiles("shadow"), client=FakeGemini(), echo=None)
    assert r["kept"] == 1 and not r["passed"]
    assert [m["notice_id"] for m in r["missed"]] == ["keep"]
    assert r["not_kept"] == 2 and r["would_skip"] == 1 and r["would_skip_pct"] == 50
