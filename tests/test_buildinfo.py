"""Which commit is running: env, then scanner/BUILD_INFO.json, else unknown."""
import json

import pytest

from scanner import buildinfo

SHA = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch, tmp_path):
    monkeypatch.delenv("SCANNER_GIT_SHA", raising=False)
    monkeypatch.setattr(buildinfo, "FILE", tmp_path / "BUILD_INFO.json")
    buildinfo.get.cache_clear()
    yield
    buildinfo.get.cache_clear()


def test_unknown_without_stamp():
    b = buildinfo.get()
    assert b["short"] == "unknown" and b["url"] is None and b["source"] == "unknown"


def test_reads_the_stamp_file():
    buildinfo.FILE.write_text(json.dumps({"commit": SHA, "branch": "main", "dirty": True,
                                          "committed_at": "2026-12-13T03:18:08-05:00"}))
    b = buildinfo.get()
    assert b["short"] == SHA[:7] and b["dirty"] is True and b["url"].endswith(f"/commit/{SHA}")


def test_env_wins(monkeypatch):
    monkeypatch.setenv("SCANNER_GIT_SHA", SHA)
    assert buildinfo.get()["source"] == "env"


def test_only_hex_is_linked(monkeypatch):
    monkeypatch.setenv("SCANNER_GIT_SHA", "abc/../../evil")
    b = buildinfo.get()
    assert b["url"] is None and b["short"] == "unknown"


def test_system_and_settings_show_it():
    from fastapi.testclient import TestClient
    from conftest import OWNER_TOKEN
    from scanner import api
    buildinfo.FILE.write_text(json.dumps({"commit": SHA, "branch": "main", "dirty": False}))
    h = {"Authorization": f"Bearer {OWNER_TOKEN}"}
    with TestClient(api.app, base_url="https://testserver") as c:
        assert c.get("/system", headers=h).json()["build"]["short"] == SHA[:7]
        assert c.get("/settings", headers=h).json()["system"]["build"]["short"] == SHA[:7]
