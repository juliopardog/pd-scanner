"""Fix 4 (Dec 22): Gemini pre-screen. No network: the Gemini client is faked."""
import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import insert, select, update

from scanner import backlog, notify, prescreen
from scanner.config import load_profiles, settings
from scanner.db import (
    annotations, document_checks, engine, feedback, metadata, notifications, opportunities, prescreen_results, scores,
)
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


def lead(nid, title, score=60, bucket="interested", label=None, docs=True):
    seed(notice(nid, title=title, solicitation_number=f"SOL-{nid}"))
    SCORES[nid] = (score, bucket)
    with engine.begin() as conn:
        if docs:      # scanner.documents has read this version's attachments
            ver = conn.execute(select(opportunities.c.version).where(opportunities.c.notice_id == nid)).scalar()
            conn.execute(document_checks.delete().where(document_checks.c.notice_id == nid))
            conn.execute(insert(document_checks).values(notice_id=nid, notice_version=ver or 1, status="ok",
                                                        files=1, chars=1000))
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
    with engine.connect() as conn:        # nothing recorded, so a later mark still sends it
        assert conn.execute(select(notifications.c.id).where(notifications.c.notice_id == "j1")).first() is None
    assert [r["notice_id"] for r in backlog.unscoped(PID, datetime.now(timezone.utc), p[PID])] == ["f1", "m1"]
    with engine.begin() as conn:
        conn.execute(insert(feedback).values(notice_id="j1", profile_id=PID, label="research", author="julio"))
    sent.clear()
    notify.run(p)
    assert [b["notice_id"] for b in sent] == ["j1"]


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


def test_waits_for_the_attachments_and_rescreens_when_more_are_read():
    lead("w1", "Janitorial services Building 4", docs=False)
    fake = FakeGemini()
    assert prescreen.run(profiles("shadow"), client=fake)["candidates"] == 0     # files not read yet
    with engine.begin() as conn:
        conn.execute(insert(document_checks).values(notice_id="w1", notice_version=1, status="ok", files=1, chars=500))
    assert prescreen.run(profiles("shadow"), client=fake)["skip"] == 1
    with engine.begin() as conn:      # a later pass read more of the files: the old verdict is out of date
        conn.execute(update(document_checks).where(document_checks.c.notice_id == "w1").values(chars=9000))
    assert prescreen.run(profiles("shadow"), client=fake)["candidates"] == 1


def test_a_lead_that_keeps_failing_waits_and_does_not_block_the_rest():
    lead("bad", "Flooring replacement Building 10")
    with engine.begin() as conn:
        for _ in range(prescreen.FAIL_LIMIT):
            conn.execute(insert(prescreen_results).values(notice_id="bad", notice_version=1, error="HTTP 400"))
    lead("ok1", "Janitorial services Building 4")
    stats = prescreen.run(profiles("shadow"), client=FakeGemini())
    assert stats["candidates"] == 1 and stats["skip"] == 1


def test_backtest_does_not_pass_when_the_calls_failed():
    lead("keep", "Flooring replacement Building 10", label="research")
    r = prescreen.backtest(profiles("shadow"), client=FakeGemini(fail=True), echo=None)
    assert not r["missed"] and not r["passed"]
    assert [u["notice_id"] for u in r["unscreened"]] == ["keep"]


# ---- Dec 26 fixes after Julio's backtest ----

class AnswerGemini(FakeGemini):
    """Always gives one fixed answer (and records the request body)."""
    def __init__(self, answer, finish=None):
        super().__init__()
        self.answer, self.finish, self.bodies = answer, finish, []

    def post(self, url, json=None, headers=None):
        self.calls.append(url)
        self.bodies.append(json)
        cand = {"content": {"parts": [{"text": __import__("json").dumps(self.answer)}]}}
        if self.finish:
            cand["finishReason"] = self.finish
        return Resp(200, {"candidates": [cand], "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 9}})


SKIP = {"reasoning": "Janitorial work.", "blockers": [], "blocker_kind": "outside_lines",
        "reason": "Not Pardo's work.", "verdict": "skip"}


def test_verdict_comes_last_with_room_to_finish():
    lead("a", "Janitorial services Building 4")
    fake = AnswerGemini(SKIP)
    prescreen.run(profiles("shadow"), client=fake)
    cfg = fake.bodies[0]["generationConfig"]
    assert cfg["responseSchema"]["propertyOrdering"][-1] == "verdict"
    assert cfg["responseSchema"]["propertyOrdering"][0] == "reasoning"
    assert cfg["maxOutputTokens"] >= 8192


def test_an_answer_cut_off_mid_thought_counts_as_an_error_not_a_skip():
    lead("a", "Carpet replacement Clearwater FL")
    stats = prescreen.run(profiles("shadow"), client=AnswerGemini(SKIP, finish="MAX_TOKENS"))
    assert stats["errors"] == 1 and stats["skip"] == 0


def test_a_lead_scored_80_or_more_is_never_skipped():
    lead("hi", "Janitorial services, big one", score=91)
    stats = prescreen.run(profiles("shadow"), client=AnswerGemini(SKIP))
    assert stats["review"] == 1 and stats["skip"] == 0
    with engine.connect() as conn:
        reason = conn.execute(select(prescreen_results.c.reason)).scalar()
    assert "scored 91" in reason and "Gemini said skip" in reason


def test_a_set_aside_limit_is_flagged_for_review():
    lead("isbee", "Network switches, ISBEE set-aside")
    answer = {**SKIP, "blockers": ["ISBEE set-aside; Pardo is not an Indian Small Business Economic Enterprise"],
              "blocker_kind": "set_aside_or_eligibility", "reason": "Pardo can't bid an ISBEE set-aside."}
    stats = prescreen.run(profiles("shadow"), client=AnswerGemini(answer))
    assert stats["review"] == 1
    with engine.connect() as conn:
        assert "flagged for review" in conn.execute(select(prescreen_results.c.reason)).scalar()


def test_verdicts_from_the_old_prompt_are_asked_again():
    lead("a", "Janitorial services Building 4")
    prescreen.run(profiles("shadow"), client=AnswerGemini(SKIP))
    with engine.begin() as conn:
        conn.execute(update(prescreen_results).values(prompt_version=1))
    fake = AnswerGemini(SKIP)
    assert prescreen.run(profiles("shadow"), client=fake)["candidates"] == 1 and len(fake.calls) == 1
