"""Summary bake-off: Gemini 4 Neon next to Claude on the same notices.
Both models are faked; nothing leaves the machine and nothing is stored."""
import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select

from scanner import cli, summaries, summary_bakeoff
from scanner.bakeoff import BakeoffError
from scanner.config import settings
from scanner.db import engine, metadata, notice_summaries
from test_summaries import GOOD, NOW, FakeClaude, notice, seed_and_read

GKEY = "test-gemini-key-do-not-print"
AKEY = "test-anthropic-key"


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    metadata.drop_all(engine)
    metadata.create_all(engine)
    monkeypatch.setattr(settings, "gemini_api_key", GKEY)
    monkeypatch.setattr(settings, "anthropic_api_key", AKEY)
    monkeypatch.setattr(settings, "summary_model", "claude-haiku-5-5")


def gemini(seen: list, reply=None, reject_thinking=False):
    answer = json.dumps(reply if reply is not None else GOOD.model_dump())

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append((request, body))
        if reject_thinking and "thinkingConfig" in body["generationConfig"]:
            return httpx.Response(400, json={"error": {"message": "thinking level not supported"}})
        return httpx.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": "hmm", "thought": True}, {"text": answer}]},
                            "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 20_000, "candidatesTokenCount": 1_500,
                              "thoughtsTokenCount": 500}})
    return httpx.Client(transport=httpx.MockTransport(handler))


def stored_count():
    with engine.connect() as conn:
        return conn.execute(select(func.count()).select_from(notice_summaries)).scalar()


def test_side_by_side_uses_the_scanners_prompt_and_stores_nothing(monkeypatch, tmp_path):
    seed_and_read(monkeypatch, notice("f1"), notice("f2", posted_at=NOW - timedelta(days=3)))
    before = stored_count()
    seen, claude = [], FakeClaude()
    res = summary_bakeoff.run(refs=["SOL-f1", "f2"], out_dir=tmp_path, gemini_client=gemini(seen),
                              claude_client=claude, echo=lambda _s: None)

    assert [n["notice_id"] for n in res["notices"]] == ["f1", "f2"]
    assert stored_count() == before                   # the stored summaries are untouched
    # Claude got the scanner's own call; Gemini got the same system prompt and user text
    with engine.connect() as conn:
        from scanner.db import opportunities
        opp = dict(conn.execute(select(opportunities).where(opportunities.c.notice_id == "f1")).first()._mapping)
        state, _ = summaries.state_for(conn, opp)
    assert claude.calls[0]["system"] == summaries.SYSTEM
    assert claude.calls[0]["output_format"] is summaries.Summary
    req, body = seen[0]
    assert body["systemInstruction"]["parts"][0]["text"] == summaries.SYSTEM
    assert body["contents"][0]["parts"][0]["text"] == claude.calls[0]["messages"][0]["content"]
    assert body["contents"][0]["parts"][0]["text"].endswith(state)
    assert body["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}
    assert "$ref" not in json.dumps(body["generationConfig"]["responseJsonSchema"])
    assert req.headers["x-goog-api-key"] == GKEY and GKEY not in str(req.url)

    neon, haiku = res["notices"][0]["runs"]
    assert neon["summary"] == GOOD.model_dump() and neon["output_tokens"] == 2_000
    assert neon["cost_usd"] == round(20_000 * 3 / 1e6 + 2_000 * 15 / 1e6, 4)
    assert haiku["model"] == "claude-haiku-5-5" and haiku["cost_usd"] == round((12000 * 0.10 + 600 * 0.50) / 1e6, 5)
    totals = {t["model"]: t for t in res["totals"]}
    assert totals["gemini-4-neon"]["ok"] == 2 and totals["claude-haiku-5-5"]["input_tokens"] == 24_000

    folder = next(tmp_path.glob("summaries-*"))
    files = {p.name for p in folder.iterdir()}
    assert {"index.md", "results.json", "SOL-f1.md", "SOL-f2.md"} <= files
    page = (folder / "SOL-f1.md").read_text()
    assert "## Who can bid" in page and "**gemini-4-neon**" in page and "**claude-haiku-5-5**" in page
    assert "Service-disabled veteran-owned" in page
    for p in folder.iterdir():
        text = p.read_text()
        assert GKEY not in text and AKEY not in text


def test_one_model_failing_does_not_stop_the_other(monkeypatch, tmp_path):
    seed_and_read(monkeypatch, notice("f1"))
    res = summary_bakeoff.run(refs=["f1"], out_dir=tmp_path, gemini_client=gemini([], reply={"nope": 1}),
                              claude_client=FakeClaude(fail=True), echo=lambda _s: None)
    neon, haiku = res["notices"][0]["runs"]
    assert "no usable summary" in neon["error"] and neon["input_tokens"] == 20_000   # paid for, still counted
    assert haiku["error"] == "RuntimeError"
    totals = {t["model"]: t for t in res["totals"]}
    assert totals["gemini-4-neon"]["failed"] == 1 and totals["gemini-4-neon"]["cost_usd"] > 0
    assert totals["claude-haiku-5-5"]["failed"] == 1


def test_falls_back_to_default_thinking_when_the_level_is_refused(monkeypatch, tmp_path):
    seed_and_read(monkeypatch, notice("f1"))
    seen = []
    res = summary_bakeoff.run(refs=["f1"], out_dir=tmp_path, gemini_client=gemini(seen, reject_thinking=True),
                              claude_client=FakeClaude(), echo=lambda _s: None)
    assert len(seen) == 2 and "thinkingConfig" not in seen[1][1]["generationConfig"]
    assert res["notices"][0]["runs"][0]["thinking_level"] == "default"


def test_recent_picks_the_newest_matches_with_documents_read(monkeypatch, tmp_path):
    seed_and_read(monkeypatch, notice("old", posted_at=NOW - timedelta(days=9)),
                  notice("new", posted_at=NOW - timedelta(hours=2)),
                  notice("mid", posted_at=NOW - timedelta(days=4)))
    assert summary_bakeoff.recent_matches(2) == ["new", "mid"]
    res = summary_bakeoff.run(recent=1, out_dir=tmp_path, gemini_client=gemini([]),
                              claude_client=FakeClaude(), echo=lambda _s: None)
    assert [n["notice_id"] for n in res["notices"]] == ["new"]


def test_needs_both_keys_and_one_way_to_pick(monkeypatch, tmp_path):
    with pytest.raises(BakeoffError, match="notice"):
        summary_bakeoff.run(out_dir=tmp_path, claude_client=FakeClaude(), gemini_client=gemini([]))
    with pytest.raises(BakeoffError, match="not found"):
        summary_bakeoff.run(refs=["nothing-here"], out_dir=tmp_path, claude_client=FakeClaude(),
                            gemini_client=gemini([]))
    monkeypatch.setattr(settings, "anthropic_api_key", "")
    with pytest.raises(BakeoffError, match="ANTHROPIC_API_KEY"):
        summary_bakeoff.run(refs=["f1"], out_dir=tmp_path)
    monkeypatch.setattr(settings, "gemini_api_key", "")
    with pytest.raises(BakeoffError, match="GEMINI_API_KEY"):
        summary_bakeoff.run(refs=["f1"], out_dir=tmp_path)


def test_cli_routes_summaries_and_keeps_one_notice_for_requirements(monkeypatch, tmp_path):
    calls = {}
    monkeypatch.setattr(summary_bakeoff, "run", lambda **kw: calls.update(kw))
    cli.main(["bakeoff", "--summaries", "--recent", "5", "--out", str(tmp_path)])
    assert calls["recent"] == 5 and calls["refs"] == [] and calls["gemini_model"] == "gemini-4-neon"
    assert calls["thinking"] == "low"
    cli.main(["bakeoff", "--summaries", "--notice", "a", "--notice", "b", "--thinking", "default",
              "--out", str(tmp_path)])
    assert calls["refs"] == ["a", "b"] and calls["thinking"] is None
    with pytest.raises(SystemExit, match="one --notice"):
        cli.main(["bakeoff", "--notice", "a", "--notice", "b", "--out", str(tmp_path)])
    with pytest.raises(SystemExit, match="--summaries"):
        cli.main(["bakeoff", "--recent", "3", "--out", str(tmp_path)])
