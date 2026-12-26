"""Team profiles (Dec 26): Julio's own IAM. Julio is root and not a profile; only he
manages the team; new profiles start as viewers; every change is logged under the
person's own name; turning a profile off or giving it a new password signs it out."""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select

from conftest import BOT_TOKEN, OWNER_TOKEN, TEST_PASSWORD
from scanner import api as api_mod
from scanner import profiles
from scanner.db import audit_log, engine, metadata, opportunities, utcnow

ORIGIN = "https://testserver"
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
OWNER = {"Authorization": f"Bearer {OWNER_TOKEN}"}
SAME = {"Origin": ORIGIN}
PW = "correct horse battery"


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    api_mod.limiter.reset("testclient")
    yield


def client():
    return TestClient(api_mod.app, base_url=ORIGIN)


def person(username="sam", role="viewer"):
    profiles.create({"username": username, "display_name": "Sam Test", "email": f"{username}@pardodigital.com",
                     "role": role}, "julio")
    profiles.set_password(username, PW, "julio")
    c = client()
    r = c.post("/auth/login", json={"username": username, "password": PW}, headers=SAME)
    assert r.status_code == 200, r.text
    return c


def add_notice(nid="N1"):
    now = utcnow()
    with engine.begin() as c:
        c.execute(insert(opportunities).values(notice_id=nid, sam_notice_id=nid, title="Switches",
                                               posted_at=now, response_deadline=now + timedelta(days=9),
                                               first_seen_at=now, updated_at=now, version=1, active="Yes",
                                               source="bulk_csv"))


def test_only_root_manages_the_team():
    c = client()
    r = c.post("/team", headers=OWNER, json={"username": "sam", "display_name": "Sam"})
    assert r.status_code == 201 and r.json()["role"] == "viewer" and r.json()["password_set"] is False
    assert c.post("/team", headers=BOT, json={"username": "pat", "display_name": "Pat"}).status_code == 403
    profiles.set_password("sam", PW, "julio")
    profiles.change("sam", {"role": "admin"}, "julio")
    admin = client()
    admin.post("/auth/login", json={"username": "sam", "password": PW}, headers=SAME)
    assert admin.get("/team").status_code == 200                                     # admins can read it
    assert admin.post("/team", json={"username": "pat", "display_name": "Pat"}, headers=SAME).status_code == 403
    assert admin.patch("/team/sam", json={"role": "admin"}, headers=SAME).status_code == 403


def test_root_cannot_be_a_profile_and_personal_mail_is_refused():
    c = client()
    assert c.post("/team", headers=OWNER, json={"username": "julio", "display_name": "J"}).status_code == 409
    r = c.post("/team", headers=OWNER, json={"username": "sam", "display_name": "S", "email": "sam@gmail.com"})
    assert r.status_code == 422
    assert c.post("/team", headers=OWNER, json={"username": "grok-test", "display_name": "S"}).status_code == 409


def test_julio_still_signs_in_with_just_the_password():
    c = client()
    assert c.post("/auth/login", json={"password": TEST_PASSWORD}, headers=SAME).json()["role"] == "root"
    me = c.get("/auth/me").json()
    assert me["user"] == "julio" and me["manages_team"] is True


def test_viewer_reads_only_and_writes_are_logged_under_their_name():
    add_notice()
    v = person("sam", "viewer")
    assert v.get("/auth/me").json() == {"user": "sam", "kind": "member", "role": "viewer", "manages_team": False}
    assert v.get("/opportunities/N1/blockers").status_code == 200
    r = v.post("/opportunities/N1/blockers", json={"text": "x"}, headers=SAME)
    assert r.status_code == 403 and "read only" in r.json()["detail"]
    profiles.change("sam", {"role": "member"}, "julio")
    assert v.post("/opportunities/N1/blockers", json={"text": "No SPIN"}, headers=SAME).status_code == 200
    with engine.connect() as c:
        rows = c.execute(select(audit_log.c.actor, audit_log.c.actor_kind, audit_log.c.status)
                         .where(audit_log.c.path == "/opportunities/N1/blockers")).all()
    assert [tuple(r) for r in rows] == [("sam", "member", 403), ("sam", "member", 200)]


def test_member_cannot_approve_but_admin_can():
    add_notice()
    a = client().post("/actions", headers=BOT, json={"notice_id": "N1", "title": "Reply?", "summary": "s",
                                                      "action_type": "buyer_qa"}).json()
    m = person("sam", "member")
    r = m.patch(f"/actions/{a['id']}", json={"status": "approved", "content_version": 1}, headers=SAME)
    assert r.status_code == 403
    profiles.change("sam", {"role": "admin"}, "julio")
    r = m.patch(f"/actions/{a['id']}", json={"status": "approved", "content_version": 1}, headers=SAME)
    assert r.status_code == 200 and r.json()["decided_by"] == "sam"


def test_turning_off_removing_or_a_new_password_signs_them_out():
    s = person("sam", "member")
    assert s.get("/auth/me").status_code == 200
    profiles.change("sam", {"active": False}, "julio")
    assert s.get("/auth/me").status_code == 401
    profiles.change("sam", {"active": True}, "julio")
    assert s.get("/auth/me").status_code == 200
    profiles.set_password("sam", "another long password", "julio")
    assert s.get("/auth/me").status_code == 401
    assert s.post("/auth/login", json={"username": "sam", "password": PW}, headers=SAME).status_code == 401
    profiles.remove("sam", "julio")
    assert s.post("/auth/login", json={"username": "sam", "password": "another long password"},
                  headers=SAME).status_code == 401
    assert profiles.get("sam")["removed"] is True                                   # the row stays for the log


def test_profiles_cannot_delete_anything():
    s = person("sam", "admin")
    assert s.delete("/actions/1", headers=SAME).status_code == 403


def test_a_profile_with_a_pardo_address_can_have_drafts_routed_to_it(monkeypatch):
    from scanner import mailbox_drafts
    from scanner.config import settings
    monkeypatch.setattr(settings, "drafts_mailbox", "julio@pardodigital.com")
    monkeypatch.setattr(settings, "draft_mailboxes", "")
    profiles.create({"username": "sam", "display_name": "Sam", "email": "sam@pardodigital.com"}, "julio")
    assert mailbox_drafts.people() == {"julio": "julio@pardodigital.com", "sam": "sam@pardodigital.com"}
    profiles.change("sam", {"active": False}, "julio")
    assert "sam" not in mailbox_drafts.people()
