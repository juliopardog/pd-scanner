"""Dashboard backend: cycle log, history, login, auth on every endpoint, /system,
/activity, proposal review, public-surface hardening."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select

from conftest import BOT_TOKEN, OWNER_TOKEN, TEST_PASSWORD
from scanner import api as api_mod
from scanner import auth, cycle, ingest, notify, scoring
from scanner.config import load_profiles
from scanner.db import (
    engine, feedback, metadata, notification_failures, notifications, opportunity_versions,
    proposals, runs, score_history, scores,
)

ORIGIN = "https://testserver"
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
OWNER = {"Authorization": f"Bearer {OWNER_TOKEN}"}   # Julio's own token
NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    api_mod.limiter.reset("testclient")
    yield


@pytest.fixture
def client():
    with TestClient(api_mod.app, base_url=ORIGIN) as c:
        yield c


def login(c, password=TEST_PASSWORD):
    return c.post("/auth/login", json={"password": password}, headers={"Origin": ORIGIN})


def notice(nid="n1", **kw):
    row = {
        "notice_id": nid, "solicitation_number": f"SOL-{nid}", "title": "Replace Flooring in Building 10",
        "department": "VA", "subtier": None, "office": "Atlanta VAMC",
        "posted_at": NOW - timedelta(days=1), "type": "Solicitation", "base_type": "Solicitation",
        "set_aside_code": "SDVOSBC", "set_aside": "SDVOSB", "response_deadline": NOW + timedelta(days=20),
        "naics": "238330", "psc": "Z2DA", "pop_city": "Atlanta", "pop_state": "GA", "pop_zip": None,
        "office_state": "GA", "active": "Yes", "contact_name": None, "contact_email": None,
        "contact_phone": None, "link": f"https://sam.gov/opp/{nid}/view",
        "description": "Remove VCT and install luxury vinyl tile.", "source": "bulk_csv",
    }
    row.update(kw)
    return row


def seed(*rows):
    ingest.upsert([dict(r) for r in rows], {"SDVOSBC", "SBA"})
    return scoring.score_all(load_profiles())


# --------------------------------------------------------- cycle logging ---

def test_cycle_logged_ok(monkeypatch):
    monkeypatch.setattr(ingest, "ingest_bulk", lambda: {"skipped": "extract unchanged since last run"})
    monkeypatch.setattr(ingest, "ingest_api", lambda **kw: {"requests": 1, "new": 3})
    monkeypatch.setattr(scoring, "score_all", lambda p: {"pardo-digital": {"interested": 1}})
    monkeypatch.setattr(notify, "run", lambda p, digest, dry_run: {"pardo-digital": {"webhook": {"sent": 1, "failed": 0}}})
    out = cycle.run_cycle(digest=False, trigger="test")
    assert out["ingest_api"]["requests"] == 1
    with engine.connect() as conn:
        r = conn.execute(select(runs).where(runs.c.job == "cycle")).one()
    assert r.status == "ok" and r.finished_at is not None
    assert set(r.stats) >= {"ingest_bulk", "ingest_api", "score", "notify", "digest", "trigger"}
    assert r.stats["notify"]["pardo-digital"]["webhook"]["sent"] == 1


def test_cycle_logged_failed_with_error(monkeypatch):
    def boom():
        raise ConnectionError("S3 unreachable")
    monkeypatch.setattr(ingest, "ingest_bulk", boom)
    with pytest.raises(ConnectionError):
        cycle.run_cycle()
    with engine.connect() as conn:
        r = conn.execute(select(runs).where(runs.c.job == "cycle")).one()
    assert r.status == "failed"
    assert "S3 unreachable" in r.stats["error"] and "Traceback" in r.stats["traceback"]


def test_cli_run_logs_a_cycle(monkeypatch):
    from scanner import cli
    monkeypatch.setattr(ingest, "ingest_bulk", lambda: {"skipped": "x"})
    monkeypatch.setattr(scoring, "score_all", lambda p: {})
    monkeypatch.setattr(notify, "run", lambda p, digest, dry_run: {})
    cli.main(["run", "--dry-run"])
    with engine.connect() as conn:
        r = conn.execute(select(runs).where(runs.c.job == "cycle")).one()
    assert r.stats["trigger"] == "cli" and r.stats["dry_run"] is True


# --------------------------------------------- version + score history ---

def test_amendment_keeps_previous_version_and_diff(client):
    seed(notice())
    ingest.upsert([notice(response_deadline=NOW + timedelta(days=27), description="New scope text.")],
                  {"SDVOSBC"})
    with engine.connect() as conn:
        v = conn.execute(select(opportunity_versions)).one()
    assert v.version == 1 and v.snapshot["description"].startswith("Remove VCT")
    login(client)
    d = client.get("/opportunities/n1").json()
    assert d["opportunity"]["version"] == 2
    latest = d["versions"][0]
    assert latest["version"] == 2
    assert {c["field"] for c in latest["changes"]} == {"response_deadline", "description"}
    assert "deadline moved" in latest["summary"]


def test_score_history_appended_on_change_and_drop():
    seed(notice())
    with engine.connect() as conn:
        first = conn.execute(select(score_history)).all()
    assert len(first) == 1 and first[0].bucket == "interested" and first[0].prev_bucket is None
    scoring.score_all(load_profiles())          # nothing changed -> nothing appended
    with engine.connect() as conn:
        assert len(conn.execute(select(score_history)).all()) == 1
    ingest.upsert([notice(pop_state="TX", pop_city="Austin", office_state="TX",
                          description="Install vinyl tile in Austin, Texas.")], {"SDVOSBC"})
    scoring.score_all(load_profiles())
    with engine.connect() as conn:
        rows = conn.execute(select(score_history).order_by(score_history.c.id)).all()
    assert rows[-1].bucket == "not_useful" and rows[-1].prev_bucket == "interested"
    assert rows[-1].rejected_by == "geography"


# ------------------------------------------------------------------ login ---

def test_login_good_password_sets_secure_cookie(client):
    r = login(client)
    assert r.status_code == 200
    cookie = r.headers["set-cookie"].lower()
    for flag in ("httponly", "secure", "samesite=strict", "max-age=2592000", "path=/"):
        assert flag in cookie
    assert client.get("/auth/me").json() == {"user": "julio", "kind": "human", "role": "root", "manages_team": True}


def test_login_bad_password_and_rate_limit(client):
    for _ in range(5):
        assert login(client, "wrong").status_code == 401
    r = login(client)               # even the right password is refused while locked
    assert r.status_code == 429 and "Retry-After" in r.headers


def test_logout_clears_cookie(client):
    login(client)
    client.post("/auth/logout", headers={"Origin": ORIGIN})
    assert client.get("/auth/me").status_code == 401


def test_session_tamper_and_expiry_rejected():
    tok = auth.make_session("julio", "s", "hash")
    assert auth.read_session(tok, "s", "hash") == "julio"
    assert auth.read_session(tok, "other-secret", "hash") is None
    assert auth.read_session(tok, "s", "new-password-hash") is None     # password changed
    assert auth.read_session(tok[:-2] + "xx", "s", "hash") is None
    old = auth.make_session("julio", "s", "hash", now=0)
    assert auth.read_session(old, "s", "hash") is None


def test_password_hash_format():
    h = auth.hash_password("hunter2hunter2")
    algo, iters, salt, dk = h.split("$")
    assert algo == "pbkdf2_sha256" and int(iters) >= 600_000
    assert auth.verify_password("hunter2hunter2", h) and not auth.verify_password("nope", h)
    assert auth.env_line(h).startswith("SCANNER_DASHBOARD_PASSWORD_HASH='pbkdf2_sha256$")


# --------------------------------------------- cookie-or-bearer everywhere ---

GETS = ["/opportunities", "/opportunities/n1", "/profiles", "/profiles/pardo-digital",
        "/profiles/pardo-digital/proposals", "/stats", "/tuning/pardo-digital", "/system",
        "/activity", "/runs", "/notifications", "/proposals", "/bots", "/settings", "/auth/me"]


@pytest.mark.parametrize("path", GETS)
def test_every_endpoint_accepts_bearer_or_cookie(client, path):
    seed(notice())
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get(path, headers=BOT).status_code == 200
    login(client)
    assert client.get(path).status_code == 200


def test_writes_accept_bearer_or_cookie_with_same_origin(client):
    seed(notice())
    body = {"label": "interested", "note": "looks good"}
    assert client.post("/opportunities/n1/feedback", json=body).status_code == 401
    # Bots and Julio's owner token may both set a lead's status.
    assert client.post("/opportunities/n1/feedback", json=body, headers=BOT).status_code == 201
    assert client.post("/opportunities/n1/feedback", json=body, headers=OWNER).status_code == 201
    login(client)
    assert client.post("/opportunities/n1/feedback", json=body).status_code == 403      # no Origin
    assert client.post("/opportunities/n1/feedback", json=body,
                       headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/opportunities/n1/feedback", json=body, headers={"Origin": ORIGIN}).status_code == 201
    with engine.connect() as conn:
        authors = [r.author for r in conn.execute(select(feedback).order_by(feedback.c.id))]
    assert authors == ["grok-test", "julio", "julio"]


def test_bots_unaffected(client):
    seed(notice())
    r = client.get("/opportunities", headers=BOT)
    assert r.status_code == 200 and r.json()["items"][0]["notice_id"] == "n1"
    assert client.get("/opportunities").status_code == 401


# --------------------------------------------------------------- /system ---

def _run(job, status, ago_h, **stats):
    started = NOW - timedelta(hours=ago_h)
    with engine.begin() as conn:
        conn.execute(insert(runs).values(job=job, status=status, started_at=started,
                                         finished_at=started + timedelta(minutes=1), stats=stats))


def test_system_ok(client):
    _run("cycle", "ok", 1)
    s = client.get("/system", headers=BOT).json()
    assert s["status"] == "ok" and s["problems"] == []
    assert s["next_cycle_at"] > s["last_cycle_at"]


def test_system_degraded_when_last_cycle_failed(client):
    _run("cycle", "ok", 4)
    _run("cycle", "failed", 1, error="ConnectionError: S3 unreachable")
    s = client.get("/system", headers=BOT).json()
    assert s["status"] == "degraded" and "S3 unreachable" in s["problems"][0]


def test_system_degraded_when_alert_failed(client):
    _run("cycle", "ok", 1)
    with engine.begin() as conn:
        conn.execute(insert(notification_failures).values(notice_id="n1", profile_id="pardo-digital",
                                                          channel="email", notice_version=1, detail="SMTP down",
                                                          failed_at=NOW - timedelta(hours=2)))
    s = client.get("/system", headers=BOT).json()
    assert s["status"] == "degraded" and s["alerts_24h"]["failed"] == 1


def test_system_down_when_no_recent_success(client):
    _run("cycle", "ok", 7)          # > 2 x 3h
    s = client.get("/system", headers=BOT).json()
    assert s["status"] == "down" and "laptop" in s["problems"][0]


@pytest.mark.parametrize("status", ["ok", "skipped"])
def test_system_shows_recent_import_without_clearing_outage(status):
    _run("cycle", "ok", 23)
    _run("ingest_bulk", status, 0.25)
    s = api_mod._system(NOW)
    assert s["status"] == "down"
    assert "file check finished 14 min ago" in s["problems"][0]
    assert "laptop" in api_mod._system(NOW + timedelta(hours=1))["problems"][0]
    _run("cycle", "ok", 0.1)
    assert api_mod._system(NOW)["status"] == "ok"


def test_failed_cycle_after_import_does_not_suggest_recovery():
    _run("cycle", "ok", 23)
    _run("ingest_bulk", "ok", 0.25)
    _run("cycle", "failed", 0.1, error="failed step")
    s = api_mod._system(NOW)
    assert s["status"] == "down"
    assert "file check finished" not in s["problems"][0]
    assert any("failed step" in msg for msg in s["problems"])


def test_health_is_public_and_minimal(client):
    _run("cycle", "ok", 1)
    r = client.get("/health")
    assert r.status_code == 200
    assert set(r.json()) == {"ok", "status", "last_cycle_at"}


def test_docs_not_public(client):
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404


def test_dashboard_served_with_security_headers(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "/app/"
    r = client.get("/app/")
    assert r.status_code == 200 and "<title>" in r.text
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert r.headers["x-content-type-options"] == "nosniff"
    assert client.get("/app/js/app.js").headers["content-type"].startswith("text/javascript")


# ------------------------------------------------------------- /activity ---

def test_activity_lists_everything_since(client, monkeypatch):
    since = (NOW - timedelta(minutes=5)).isoformat()
    _run("cycle", "ok", 0)
    seed(notice("new1"), notice("amend1"), notice("drop1", title="Carpet Replacement Clinic"))
    # make amend1 and drop1 "old", then amend / drop them
    from sqlalchemy import update
    from scanner.db import opportunities
    with engine.begin() as conn:
        conn.execute(update(opportunities).where(opportunities.c.notice_id.in_(["amend1", "drop1"]))
                     .values(first_seen_at=NOW - timedelta(days=3)))
    ingest.upsert([notice("amend1", response_deadline=NOW + timedelta(days=30)),
                   notice("drop1", title="Carpet Replacement Clinic", pop_state="TX", pop_city="Austin",
                          office_state="TX", description="Austin, Texas")], {"SDVOSBC"})
    scoring.score_all(load_profiles())
    with engine.begin() as conn:
        conn.execute(insert(notifications).values(notice_id="new1", profile_id="pardo-digital", channel="webhook",
                                                  kind="new", notice_version=1, status="sent", detail="HTTP 204"))
        conn.execute(insert(notification_failures).values(notice_id="new1", profile_id="pardo-digital",
                                                          channel="email", notice_version=1, detail="SMTP down"))
    client.post("/opportunities/new1/feedback", json={"label": "bid"}, headers=OWNER)
    client.post("/opportunities/new1/annotations", json={"kind": "fit_assessment", "fit_score": 80,
                                                         "body": "Strong fit"}, headers=BOT)
    client.post("/profiles/pardo-digital/proposals", json={"summary": "x", "change": {"a.b": 1}}, headers=BOT)

    a = client.get("/activity", params={"since": since}, headers=BOT).json()
    assert a["since_source"] == "param"
    assert [m["notice_id"] for m in a["new_matches"]] == ["new1"]
    assert [m["notice_id"] for m in a["amended_matches"]] == ["amend1"]
    assert "deadline moved" in a["amended_matches"][0]["change_summary"]
    assert [m["notice_id"] for m in a["dropped_matches"]] == ["drop1"]
    s = a["summary"]
    assert (s["cycles"], s["webhooks_sent"], s["alerts_failed"], s["feedback"], s["annotations"],
            s["proposals"]) == (1, 1, 1, 1, 1, 1)
    n = client.get("/notifications", params={"status": "failed"}, headers=BOT).json()
    assert len(n) == 1 and n[0]["status"] == "failed" and n[0]["detail"] == "SMTP down"


def test_rejected_notice_with_no_pursuit_stays_on_the_bid_list(client):
    """Early hard-filter rejects never get a pursuit. Include-not-useful and a
    solicitation search still have to show them, with the reason."""
    sol = "W912HQ27R9999"
    profiles = load_profiles()
    from scanner.config import ingest_notice_types, ingest_set_asides
    ingest.upsert(
        [notice("rej", solicitation_number=sol, set_aside_code="LAS", title="Flooring under an untargeted set-aside")],
        ingest_set_asides(profiles), ingest_notice_types(profiles))
    scoring.score_all(profiles)
    with engine.connect() as conn:
        row = conn.execute(select(scores).where(scores.c.notice_id == "rej")).one()
    assert row.pursuit is None and row.rejected_by == "set_aside" and row.bucket == "not_useful"
    found = client.get("/opportunities", params={
        "bucket": ["interested", "maybe", "not_useful"], "pursuit": "bid", "q": sol,
    }, headers=BOT).json()
    assert [i["notice_id"] for i in found["items"]] == ["rej"]
    assert found["items"][0]["rejected_by"] == "set_aside"
    assert any("REJECTED" in r for r in found["items"][0]["reasons"])
    hidden = client.get("/opportunities", params={"pursuit": "capture", "bucket": "not_useful", "q": sol},
                        headers=BOT).json()
    assert hidden["items"] == []


def test_manual_rejection_is_stored_and_survives_rescore(client):
    """Julio's rejection, including Not useful and his note, stays put when the scorer runs again."""
    seed(notice("keep", solicitation_number="36C24726Q0999"))
    note = "Too much concrete for a flooring crew."
    assert client.post("/opportunities/keep/feedback", headers=OWNER,
                       json={"label": "not_useful", "note": note}).status_code == 201
    params = {"rejected": "true", "bucket": ["interested", "maybe", "not_useful"], "open_only": "false"}
    item = client.get("/opportunities", params=params, headers=BOT).json()["items"][0]
    assert item["notice_id"] == "keep"
    assert item["rejection_reason"] == "not_useful"
    assert item["rejection_note"] == note
    assert item["rejection_author"]
    assert item["rejection_notice_type"] == "Solicitation"
    assert item["rejection_score"] is not None
    assert item["rejection_profile_hash"]
    before = {k: item[k] for k in (
        "rejection_reason", "rejection_note", "rejection_author", "rejection_notice_type",
        "rejection_score", "rejection_profile_hash", "rejection_at")}
    scoring.score_all(load_profiles(), rescore=True)
    item2 = client.get("/opportunities", params=params, headers=BOT).json()["items"][0]
    assert {k: item2[k] for k in before} == before
    detail = client.get("/opportunities/keep", headers=BOT).json()
    assert detail["feedback"][-1]["label"] == "not_useful"
    assert detail["feedback"][-1]["note"] == note
    bids = client.get("/opportunities", params={
        "pursuit": "bid", "bucket": "interested",
        "exclude_labels": ["no_bid", "not_interested", "lost", "not_useful"],
    }, headers=BOT).json()
    assert "keep" not in {i["notice_id"] for i in bids["items"]}


@pytest.mark.parametrize("reason", ["not_interested", "no_bid", "lost", "not_useful"])
def test_rejection_reasons_include_not_useful(client, reason):
    seed(notice(reason))
    assert client.post(f"/opportunities/{reason}/feedback", headers=OWNER,
                       json={"label": reason, "note": f"because {reason}"}).status_code == 201
    items = client.get("/opportunities", params={
        "rejected": "true", "bucket": ["interested", "maybe", "not_useful"], "open_only": "false",
    }, headers=BOT).json()["items"]
    assert items[0]["rejection_reason"] == reason
    assert items[0]["rejection_note"] == f"because {reason}"


def test_morning_counts_leave_out_market_research(client):
    """Top-of-page counts are bids only. The activity log still lists both."""
    soon = NOW + timedelta(days=4)
    seed(
        notice("bid1", title="Replace Flooring in Building 10", response_deadline=soon),
        notice("cap1", title="Replace Flooring in Building 10", type="Sources Sought",
               base_type="Sources Sought", response_deadline=soon),
    )
    a = client.get("/activity", params={"since": (NOW - timedelta(hours=1)).isoformat()}, headers=BOT).json()
    assert {m["notice_id"] for m in a["new_matches"]} == {"bid1", "cap1"}
    assert a["summary"]["new_interested"] == 1
    assert a["summary"]["due_7_days"] == 0          # Dec 24: only leads he chose count
    client.post("/opportunities/bid1/feedback", json={"label": "interested"}, headers=OWNER)
    a = client.get("/activity", params={"since": (NOW - timedelta(hours=1)).isoformat()}, headers=BOT).json()
    assert a["summary"]["due_7_days"] == 1
    # A research item he already marked Bid stays on the labeled list (Due soon, Pipeline).
    client.post("/opportunities/cap1/feedback", json={"label": "bid"}, headers=OWNER)
    labeled = client.get("/opportunities", params={
        "bucket": ["interested", "maybe", "not_useful"], "labels": "bid", "sort": "deadline",
    }, headers=BOT).json()
    assert "cap1" in {i["notice_id"] for i in labeled["items"]}
    bids = client.get("/opportunities", params={"pursuit": "bid", "bucket": "interested"}, headers=BOT).json()
    assert "cap1" not in {i["notice_id"] for i in bids["items"]}
    assert "bid1" in {i["notice_id"] for i in bids["items"]}


def test_top_picks_keep_a_bid_the_scorer_rated_lower(client):
    """A notice marked Bid shows on Top picks even when its bucket is maybe or not useful."""
    from scanner.db import scores
    from sqlalchemy import update
    seed(notice("hot"), notice("low"), notice("skip"))
    with engine.begin() as conn:
        conn.execute(update(scores).where(scores.c.notice_id.in_(["low", "skip"])).values(bucket="maybe"))
    client.post("/opportunities/low/feedback", json={"label": "bid"}, headers=OWNER)
    params = {"bucket": "interested", "pursuit": "bid",
              "exclude_labels": ["no_bid", "not_interested", "lost", "not_useful"]}
    plain = client.get("/opportunities", params=params, headers=BOT).json()
    assert {i["notice_id"] for i in plain["items"]} == {"hot"}
    picks = client.get("/opportunities", params={**params, "also_labels": "bid"}, headers=BOT).json()
    assert {i["notice_id"] for i in picks["items"]} == {"hot", "low"}
    assert picks["total"] == 2


def test_briefing_counts_only_julios_answers(client):
    """New = nothing Julio answered (a bot's Bid is only a suggestion); his Bid goes to Pursuing."""
    seed(notice("botbid"), notice("mybid"), notice("mine_no"), notice("fresh"))
    # An old Bid label from before the status lock: a bot wrote it straight in.
    with engine.begin() as conn:
        conn.execute(feedback.insert().values(notice_id="botbid", profile_id="pardo-digital", label="bid",
                                              author="grok-test"))
    login(client)
    me = {"Origin": ORIGIN}
    client.post("/opportunities/mybid/feedback", json={"label": "bid"}, headers=me)
    client.post("/opportunities/mine_no/feedback", json={"label": "no_bid", "note": "too far"}, headers=me)
    ids = lambda r: {i["notice_id"] for i in r.json()["items"]}
    new = client.get("/opportunities", params={"mine": "true", "unanswered": "true", "bucket": "interested",
                                               "pursuit": "bid"}, headers=me)
    assert ids(new) == {"botbid", "fresh"}
    pursuing = client.get("/opportunities", params={"mine": "true", "labels": ["bid", "won"], "open_only": "false",
                                                    "bucket": ["interested", "maybe", "not_useful"]}, headers=me)
    assert ids(pursuing) == {"mybid"}
    rejected = client.get("/opportunities", params={"mine": "true", "rejected": "true"}, headers=me)
    assert ids(rejected) == {"mine_no"}
    # Without mine, the bot's label still counts (Opportunities page, bots).
    anyone = client.get("/opportunities", params={"labels": "bid"}, headers=me)
    assert ids(anyone) == {"botbid", "mybid"}


def test_activity_since_last_visit(client):
    login(client)
    assert client.get("/activity").json()["since_source"] == "default"
    assert client.post("/auth/seen", headers={"Origin": ORIGIN}).status_code == 200
    # within the same visit the window still starts at the previous visit (none yet)
    assert client.get("/activity").json()["since_source"] == "default"
    from scanner.db import user_visits
    from sqlalchemy import update
    with engine.begin() as conn:
        conn.execute(update(user_visits).values(last_seen_at=NOW - timedelta(hours=10)))
    a = client.get("/activity").json()
    assert a["since_source"] == "last_visit"
    assert abs(datetime.fromisoformat(a["since"]) - (NOW - timedelta(hours=10))) < timedelta(seconds=5)


# ------------------------------------------------------------- proposals ---

def test_proposal_patch_is_human_only(client):
    r = client.post("/profiles/pardo-digital/proposals", headers=BOT,
                    json={"summary": "Penalize dental", "change": {"tracks.cloud_it.negative_keywords.dental": 30}})
    pid = r.json()["id"]
    body = {"status": "accepted", "note": "ok"}
    assert client.patch(f"/proposals/{pid}", json=body, headers=BOT).status_code == 403
    login(client)
    r = client.patch(f"/proposals/{pid}", json=body, headers={"Origin": ORIGIN})
    assert r.status_code == 200
    d = r.json()
    assert d["status"] == "accepted" and d["review"]["reviewer"] == "julio"
    assert "dental: 30" in d["yaml"] and d["current_values"]["tracks.cloud_it.negative_keywords.dental"] == 25
    assert "config/profiles/pardo-digital.yaml" in d["next_step"]
    with engine.connect() as conn:
        assert conn.execute(select(proposals.c.status)).scalar() == "accepted"


# -------------------------------------------------------- opportunities ---

def test_opportunities_new_filters_and_label(client):
    seed(notice("a"), notice("b", response_deadline=NOW + timedelta(days=5), title="Carpet tile Clinic"),
         notice("c", set_aside_code="SBA"))
    client.post("/opportunities/b/feedback", json={"label": "bid"}, headers=OWNER)
    client.post("/opportunities/b/annotations", json={"kind": "fit_assessment", "fit_score": 70, "body": "ok"},
                headers=BOT)
    r = client.get("/opportunities", params={"labels": "bid", "bucket": ["interested", "maybe"]}, headers=BOT).json()
    assert [i["notice_id"] for i in r["items"]] == ["b"]
    item = r["items"][0]
    assert item["label"] == "bid" and item["annotation_count"] == 1 and item["fit_score"] == 70
    r = client.get("/opportunities", params={"due_within_days": 7}, headers=BOT).json()
    assert [i["notice_id"] for i in r["items"]] == ["b"]
    r = client.get("/opportunities", params={"set_aside": "SBA"}, headers=BOT).json()
    assert [i["notice_id"] for i in r["items"]] == ["c"]
    r = client.get("/opportunities", params={"sort": "deadline"}, headers=BOT).json()
    assert r["items"][0]["notice_id"] == "b"


# ---------------------------------------------------------- notify fails ---

def test_failed_webhook_recorded_but_still_retried(monkeypatch):
    seed(notice())
    monkeypatch.setattr(notify.settings, "webhook_url", "https://bots.example.test/hook")
    monkeypatch.setattr(notify, "send_webhook", lambda body: (False, "HTTP 500"))
    profiles = load_profiles()
    profiles["pardo-digital"]["notify"]["email"]["enabled"] = False
    notify.run(profiles)
    with engine.connect() as conn:
        assert conn.execute(select(notifications)).all() == []        # not marked as done
        f = conn.execute(select(notification_failures)).one()
    assert f.channel == "webhook" and f.detail == "HTTP 500"
    monkeypatch.setattr(notify, "send_webhook", lambda body: (True, "HTTP 204"))
    notify.run(profiles)
    with engine.connect() as conn:
        assert conn.execute(select(notifications.c.status)).scalar() == "sent"


# --------------------------------------------------------- fit bid call ---

def test_fit_assessment_carries_the_bid_call(client):
    seed(notice("fit1"), notice("fit2"))
    lean = (
        "Carpet tile replacement. Suggested bid ~$46K. Past performance is the risk.\n"
        "Recommendation: LEAN BID (conditional) - core flooring, no bond."
    )
    assert client.post("/opportunities/fit1/annotations", headers=BOT, json={
        "kind": "fit_assessment", "fit_score": 80, "body": lean,
    }).status_code == 201
    # The recommendation is past the 400-character list preview, so the call has
    # to be read from the full note, not the snippet.
    long_no = ("Scope of the flooring work. " * 30) + "Recommendation: NO-BID. Walk away."
    assert len(long_no) > 400
    client.post("/opportunities/fit2/annotations", headers=BOT, json={
        "kind": "fit_assessment", "fit_score": 40, "body": long_no,
        "data": {"notes": "not a call"},
    })

    note = client.get("/opportunities/fit1", headers=BOT).json()["annotations"][-1]
    assert note["bid_call"] == "lean" and note["bid_emoji"] == "🟡" and note["bid_label"] == "LEAN BID"
    assert "🟡" not in note["body"]
    assert "Recommendation: 🟡 LEAN BID (conditional)" in note["display_body"]

    hidden = client.get("/opportunities/fit2", headers=BOT).json()["annotations"][-1]
    assert hidden["bid_call"] == "no_bid" and hidden["bid_emoji"] == "🔴"
    assert "🔴" not in hidden["body"]
    assert "Recommendation: 🔴 NO-BID" in hidden["display_body"]

    items = {i["notice_id"]: i for i in client.get("/opportunities", headers=BOT).json()["items"]}
    assert items["fit1"]["fit_bid_emoji"] == "🟡" and items["fit1"]["fit_bid_label"] == "LEAN BID"
    assert "Recommendation: 🟡" in items["fit1"]["fit_body"]
    assert "_fit_body_full" not in items["fit1"] and "_fit_data" not in items["fit1"]
    assert items["fit2"]["fit_bid_call"] == "no_bid" and items["fit2"]["fit_bid_emoji"] == "🔴"
    assert "🔴" not in (items["fit2"]["fit_body"] or "")

    unknown = client.post("/opportunities/fit2/annotations", headers=BOT, json={
        "kind": "fit_assessment", "fit_score": 55, "body": "Strong fit",
    })
    assert unknown.status_code == 201
    latest = client.get("/opportunities/fit2", headers=BOT).json()["annotations"][-1]
    assert latest["body"] == "Strong fit"
    assert latest["bid_call"] is None and latest["bid_emoji"] is None and latest["bid_label"] is None
    assert latest["display_body"] == "Strong fit"

    activity = client.get("/activity", headers=BOT).json()["annotations"]
    by_body = {a["body"]: a for a in activity}
    assert by_body[lean]["bid_emoji"] == "🟡" and "🟡" in by_body[lean]["display_body"]
    assert by_body["Strong fit"]["bid_emoji"] is None


def test_due_in_7_days_counts_only_leads_he_chose(client):
    """Dec 24: the tile showed 68 (every scored match due this week) when Julio had
    27 chosen leads. It counts live labels bid, interested and research, due in the
    next 7 days, not market research, not cancelled, not decided against."""
    soon, later = NOW + timedelta(days=3), NOW + timedelta(days=20)
    seed(*[notice(n, title="Replace Flooring in Building 10", response_deadline=soon)
           for n in ("b", "i", "r", "nolabel", "nobid", "undone")],
         notice("late", title="Replace Flooring in Building 10", response_deadline=later))
    for nid, label in (("b", "bid"), ("i", "interested"), ("r", "research"), ("late", "bid"),
                       ("nobid", "interested"), ("undone", "bid")):
        client.post(f"/opportunities/{nid}/feedback", json={"label": label}, headers=OWNER)
    client.post("/opportunities/nobid/feedback", json={"label": "no_bid"}, headers=OWNER)
    from scanner.db import feedback
    from sqlalchemy import update
    with engine.begin() as c:
        c.execute(update(feedback).where(feedback.c.notice_id == "undone").values(undone_at=NOW))
    a = client.get("/activity", params={"since": (NOW - timedelta(hours=1)).isoformat()}, headers=BOT).json()
    assert a["summary"]["due_7_days"] == 3


def test_amended_counts_only_leads_he_chose(client):
    """Dec 24: Amended counts changes on pursuing or interested leads, not every match."""
    from sqlalchemy import update
    from scanner.db import opportunities
    since = (NOW - timedelta(hours=1)).isoformat()
    seed(notice("mine", title="Replace Flooring in Building 10"),
         notice("other", title="Replace Flooring in Building 10"))
    with engine.begin() as conn:
        conn.execute(update(opportunities).where(opportunities.c.notice_id.in_(["mine", "other"]))
                     .values(first_seen_at=NOW - timedelta(days=3)))
    client.post("/opportunities/mine/feedback", json={"label": "interested"}, headers=OWNER)
    ingest.upsert([notice("mine", title="Replace Flooring in Building 10", response_deadline=NOW + timedelta(days=30)),
                   notice("other", title="Replace Flooring in Building 10", response_deadline=NOW + timedelta(days=30))],
                  {"SDVOSBC"})
    scoring.score_all(load_profiles())
    a = client.get("/activity", params={"since": since}, headers=BOT).json()
    assert {m["notice_id"] for m in a["amended_matches"]} == {"mine", "other"}   # the log still lists both
    assert a["summary"]["amended"] == 1
