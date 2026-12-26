"""Dec 26 speed fix 1: the scoring profiles are parsed once and reused until a file
changes, and every request is timed (Server-Timing header, GET /timings)."""
import os
import time

from fastapi.testclient import TestClient

from conftest import BOT_TOKEN, OWNER_TOKEN
from scanner import api as api_mod
from scanner import config, timing

OWNER = {"Authorization": f"Bearer {OWNER_TOKEN}"}
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}


def test_profiles_are_parsed_once_and_each_caller_gets_its_own_copy(monkeypatch):
    config.clear_profile_cache()
    calls = []
    real = config.yaml.load
    monkeypatch.setattr(config.yaml, "load", lambda *a, **k: calls.append(1) or real(*a, **k))
    first = config.load_profiles()
    parsed = len(calls)
    assert parsed >= 1
    second = config.load_profiles()
    assert len(calls) == parsed                       # no second parse
    assert first == second and first is not second
    pid = next(iter(first))
    first[pid]["scribbled"] = True                    # a caller changing its copy...
    assert "scribbled" not in config.load_profiles()[pid]   # ...never reaches the next caller


def test_a_changed_profile_file_is_read_again(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PROFILE_DIR", tmp_path)
    path = tmp_path / "p.yaml"
    path.write_text("id: p\nname: first\n", encoding="utf-8")
    assert config.load_profiles()["p"]["name"] == "first"
    path.write_text("id: p\nname: second one\n", encoding="utf-8")
    os.utime(path, ns=(time.time_ns() + 5_000_000_000,) * 2)
    assert config.load_profiles()["p"]["name"] == "second one"


def test_every_api_request_is_timed_and_owner_can_read_the_times():
    timing.clear()
    c = TestClient(api_mod.app, base_url="https://testserver")
    r = c.get("/health")
    assert r.headers.get("server-timing", "").startswith("app;dur=")
    assert c.get("/timings", headers=BOT).status_code == 403
    body = c.get("/timings", headers=OWNER).json()
    names = [x["route"] for x in body["routes"]]
    assert "GET /health" in names
    row = next(x for x in body["routes"] if x["route"] == "GET /health")
    assert row["count"] >= 1 and row["median_ms"] >= 0 and row["max_ms"] >= row["median_ms"]
    assert c.post("/timings/reset", headers=OWNER).status_code == 200
    assert all(x["route"] != "GET /health" for x in c.get("/timings", headers=OWNER).json()["routes"])


def test_a_lead_id_never_becomes_a_route_name():
    assert timing.route_name("GET", {}, "/opportunities/abc123def456/drafts") == "GET /opportunities/{id}/drafts"
    assert timing.route_name("GET", {}, "/opportunities") == "GET /opportunities"
