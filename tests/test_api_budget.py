"""The scanner must never spend more SAM.gov API calls than its daily allowance."""
from datetime import datetime, timedelta, timezone

from scanner import ingest


def _budget(monkeypatch, **b):
    monkeypatch.setattr(ingest.settings, "sam_api_key", "test-key")
    monkeypatch.setattr(ingest, "api_budget", lambda: {"limit": 4, "used": 0, "left": 4, "last_call": None, **b})
    # Any real HTTP call would fail the test.
    monkeypatch.setattr(ingest.httpx, "Client", lambda *a, **k: (_ for _ in ()).throw(AssertionError("called API")))


def test_skips_when_allowance_used(monkeypatch):
    _budget(monkeypatch, used=4, left=0)
    assert "allowance used" in ingest.ingest_api()["skipped"]


def test_skips_when_last_call_too_recent(monkeypatch):
    _budget(monkeypatch, used=1, left=3, last_call=datetime.now(timezone.utc) - timedelta(hours=2))
    assert "ago" in ingest.ingest_api()["skipped"]


def test_skips_without_key(monkeypatch):
    monkeypatch.setattr(ingest.settings, "sam_api_key", "")
    assert ingest.ingest_api() == {"skipped": "SAM_API_KEY not set"}
