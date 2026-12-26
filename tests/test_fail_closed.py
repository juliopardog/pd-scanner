"""Fail closed: a blank dashboard password never opens the API.

Before this, an .env with no SCANNER_DASHBOARD_PASSWORD_HASH and no
SCANNER_API_TOKENS made every request act as Julio. Now that needs an explicit
SCANNER_DEV_OPEN=1 (laptop dev copy only).
"""
import pytest
from fastapi.testclient import TestClient

from conftest import BOT_TOKEN
from scanner import api as api_mod
from scanner.config import settings

ORIGIN = "https://scanner.example.test:8443"


@pytest.fixture
def blank_env(monkeypatch):
    """Simulate an .env whose password line and tokens went missing."""
    monkeypatch.setattr(settings, "dashboard_password_hash", "")
    monkeypatch.setattr(settings, "api_tokens", {})
    monkeypatch.setattr(settings, "owner_tokens", set())
    monkeypatch.setattr(settings, "dev_open", False)


def test_blank_password_refuses_everyone(blank_env):
    with TestClient(api_mod.app, base_url=ORIGIN) as c:
        r = c.get("/opportunities")
        assert r.status_code == 401
        assert "not set up" in r.json()["detail"]
        assert c.get("/auth/me").status_code == 401
        # a write is refused too
        assert c.post("/opportunities/X/feedback", json={"label": "bid"}).status_code == 401


def test_health_stays_public(blank_env):
    with TestClient(api_mod.app, base_url=ORIGIN) as c:
        assert c.get("/health").status_code == 200


def test_dev_open_is_explicit(blank_env, monkeypatch):
    monkeypatch.setattr(settings, "dev_open", True)
    with TestClient(api_mod.app, base_url=ORIGIN) as c:
        r = c.get("/auth/me")
        assert r.status_code == 200
        assert r.json() == {"user": "local", "kind": "local", "role": "root", "manages_team": True}


def test_dev_open_ignored_once_a_password_is_set(monkeypatch):
    # the normal test setup has a password hash and tokens
    monkeypatch.setattr(settings, "dev_open", True)
    with TestClient(api_mod.app, base_url=ORIGIN) as c:
        assert c.get("/auth/me").status_code == 401
        r = c.get("/auth/me", headers={"Authorization": f"Bearer {BOT_TOKEN}"})
        assert r.status_code == 200 and r.json()["kind"] == "bot"
