"""Menu with abstain, shadow mode: Jev also picks a lane (Bid, Watch, Research,
No-bid). Stored and reported next to the score; nothing moves. No abstain until
the cutoffs are set."""
import copy

from sqlalchemy import select

from scanner import jev, scoring
from scanner.config import load_profiles, settings
from scanner.db import decisions, engine, jev_assessments, scores
from scanner.profile_check import check
from test_jev import JEV_ANSWER, SOW, fake_jev, notice, read_docs, seed  # noqa: F401
from test_jev import fresh_db  # noqa: F401  (autouse fixture)

LANE = {"type": "choice", "choice": "bid", "confidence": 0.55,
        "probabilities": {"bid": 0.55, "research": 0.40, "watch": 0.04, "no_bid": 0.01}}
ANSWER = {**JEV_ANSWER, "answers": {**JEV_ANSWER["answers"], "lane": LANE}}


def test_lane_question_comes_from_the_profile():
    p = load_profiles()["pardo-digital"]
    q = jev.questions(p)["lane"]
    assert q["type"] == "choice" and set(q["criteria"]) == {"bid", "watch", "research", "no_bid"}
    off = copy.deepcopy(p)
    off["jev"].pop("menu")
    assert "lane" not in jev.questions(off)


def test_parse_keeps_lane_confidence_and_gap():
    out = jev.parse(ANSWER["answers"])
    assert out["lane"] == "bid" and out["lane_confidence"] == 0.55 and out["lane_margin"] == 0.15
    assert jev.parse(JEV_ANSWER["answers"])["lane"] is None


def test_no_abstain_until_a_cutoff_is_set():
    m = jev.menu(load_profiles()["pardo-digital"])
    assert m["abstain_below"] is None and jev.abstains(0.3, 0.01, m) is None
    assert jev.abstains(0.55, 0.15, {**m, "abstain_below": 0.6}) is True
    assert jev.abstains(0.7, 0.15, {**m, "abstain_margin": 0.2}) is True
    assert jev.abstains(0.7, 0.3, {**m, "abstain_below": 0.6, "abstain_margin": 0.2}) is False


def test_shadow_run_stores_lane_and_changes_no_score(monkeypatch):
    seed(notice("f1"))
    read_docs(monkeypatch, {"f1": SOW})
    jev.run(load_profiles(), client=fake_jev([]))           # today's answers, no lane
    scoring.score_all(load_profiles(), rescore=True)
    with engine.connect() as c:
        before = c.execute(select(scores.c.score, scores.c.bucket)).one()
    jev.run(load_profiles(), client=fake_jev([], answer=ANSWER), notice_ids=["f1"])
    scoring.score_all(load_profiles(), rescore=True)
    with engine.connect() as c:
        r = c.execute(select(jev_assessments.c.lane, jev_assessments.c.lane_margin)).one()
        assert c.execute(select(scores.c.score, scores.c.bucket)).one() == before
        d = c.execute(select(decisions.c.detail, decisions.c.options).order_by(decisions.c.id.desc())).first()
    assert (r.lane, r.lane_margin) == ("bid", 0.15)
    assert d.detail["lane"] == "bid" and d.detail["would_abstain"] is None and "no_bid" in d.options["lane"]


def test_report_shows_spread_and_needs_you_once_cutoffs_exist(monkeypatch):
    seed(notice("f1"))
    read_docs(monkeypatch, {"f1": SOW})
    jev.run(load_profiles(), client=fake_jev([], answer=ANSWER))
    rep = jev.report("pardo-digital")["menu"]
    assert rep["enabled"] and rep["mode"] == "shadow" and rep["picked"] == 1 and rep["lanes"] == {"bid": 1}
    assert rep["confidence"] == {"0.5-0.6": 1} and rep["margin"] == {"0.1-0.2": 1} and rep["needs_you"] == []
    profiles = copy.deepcopy(load_profiles())
    profiles["pardo-digital"]["jev"]["menu"]["abstain_below"] = 0.6
    monkeypatch.setattr("scanner.config.load_profiles", lambda *a, **k: profiles)
    rep = jev.report("pardo-digital")["menu"]
    assert [i["notice_id"] for i in rep["needs_you"]] == ["f1"]


def test_profile_check_guards_the_menu():
    p = copy.deepcopy(load_profiles()["pardo-digital"])
    assert check(p)[0] == []
    p["jev"]["menu"]["mode"] = "active"
    p["jev"]["menu"]["abstain_below"] = 60
    errors = check(p)[0]
    assert any("menu.mode" in e for e in errors) and any("abstain_below" in e for e in errors)


def test_api_key_needed(monkeypatch):
    monkeypatch.setattr(settings, "jev_api_key", "")
    assert jev.run(load_profiles()) == {"skipped": "no JEV_API_KEY"}
