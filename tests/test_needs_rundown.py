"""Needs Julio rundown (Dec 22): what is waiting, grouped by kind, status, bot and
reason, bids that need a real decision first, and Accept all / Reject all for a group
with every item decided and audited as a single Accept would be."""
from datetime import timedelta

from sqlalchemy import select

from test_shared_record import BOT, NOW, OWNER, bot, client, fresh_db, notice, seed  # noqa: F401  (fixtures too)

from scanner import needs_rundown
from scanner.db import audit_log, decisions, engine, feedback, status_proposals

SPIN_A = ("Blocked on mandatory active USAC Form 498 SPIN gate before Jan 01, 2027 12:00 AM ET deadline "
          "(Pardo does not yet hold an active SPIN).")
SPIN_B = SPIN_A + " Also includes on-site installation/cabling/configuration outside Georgia."


def propose(client, nid, status, reason, headers=BOT):
    r = client.post(f"/opportunities/{nid}/status-proposals", headers=headers, json={"status": status, "reason": reason})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def ask(client, nid, q="Do we have a SPIN yet?"):
    r = client.post(f"/opportunities/{nid}/facts", headers=BOT,
                    json={"kind": "question_for_julio", "summary": q})
    assert r.status_code == 201, r.text


def rundown(client):
    r = client.get("/needs-julio", headers=OWNER, params={"rundown": "true"})
    assert r.status_code == 200
    return r.json()


def test_reason_group_puts_reworded_spin_reasons_together():
    assert needs_rundown.reason_group(SPIN_A) == needs_rundown.reason_group(SPIN_B)
    assert needs_rundown.reason_group(SPIN_A)[0] == "spin"
    k1, label = needs_rundown.reason_group("Scope is janitorial services in 3 buildings. Not our trade.")
    k2, _ = needs_rundown.reason_group("Scope is janitorial services in 12 buildings. Out of lane.")
    assert k1 == k2 and label == "Scope is janitorial services in 3 buildings."
    assert needs_rundown.reason_group("x" * 300)[1].endswith("…")


def test_rundown_groups_counts_and_soonest_deadline(client):
    seed(notice("n1", response_deadline=NOW + timedelta(days=10)),
         notice("n2", response_deadline=NOW + timedelta(days=4)),
         notice("n3", response_deadline=NOW + timedelta(days=30)),
         notice("n4", response_deadline=NOW + timedelta(days=20)),
         notice("n5", response_deadline=NOW + timedelta(days=2)))
    a = propose(client, "n1", "research", SPIN_A)
    b = propose(client, "n2", "research", SPIN_B)
    c = propose(client, "n3", "bid", "Core IT hardware, SDVOSB set-aside, distributor has stock.")
    d = propose(client, "n4", "research", "Need the brand list from the attachment first.",
                headers=bot("partner-finder"))
    propose(client, "n5", "no_bid", SPIN_A)            # Dec 24: no-bids are left off this list
    ask(client, "n3")
    out = rundown(client)
    r = out["rundown"]
    assert r["kinds"]["proposals"] == 4 and r["kinds"]["questions"] == 1 and r["kinds"]["staged"] == 0
    assert r["kinds"]["proposal_bids"] == 4
    assert out["counts"] == {"proposals": 4, "questions": 1, "bids": 4}
    assert r["kinds"]["questions_next_due"][:10] == (NOW + timedelta(days=30)).date().isoformat()
    by_status = {g["status"]: g for g in r["by_status"]}
    assert [g["status"] for g in r["by_status"]] == ["bid", "research"]
    assert by_status["research"]["count"] == 3 and sorted(by_status["research"]["ids"]) == sorted([a, b, d])
    assert by_status["research"]["next_due"][:10] == (NOW + timedelta(days=4)).date().isoformat()
    bots = {g["bot"]: g["count"] for g in r["by_bot"]}
    assert bots == {"grok-test": 3, "partner-finder": 1}
    spin = r["by_reason"][0]
    assert spin["key"] == "spin" and spin["count"] == 2 and spin["statuses"] == ["research"]
    assert spin["label"] == "USAC SPIN (E-Rate Form 498)"
    # The bids that need a real decision come first (a question, then bid, then research).
    assert [i["notice_id"] for i in out["items"]] == ["n3", "n2", "n1", "n4"]
    assert out["items"][1]["proposals"][0]["reason_key"] == "spin"
    assert {p["id"] for i in out["items"] for p in i["proposals"]} == {a, b, c, d}


def test_plain_needs_julio_is_unchanged_for_bots(client):
    seed(notice("n1", response_deadline=NOW + timedelta(days=3)), notice("n2", response_deadline=NOW + timedelta(days=9)))
    propose(client, "n1", "research", SPIN_A)
    propose(client, "n2", "bid", "Core IT hardware, SDVOSB set-aside, distributor has stock.")
    out = client.get("/needs-julio", headers=BOT).json()
    assert "rundown" not in out
    assert [i["notice_id"] for i in out["items"]] == ["n1", "n2"]             # soonest deadline first, as documented
    assert "reason_key" not in out["items"][0]["proposals"][0]


def test_staged_items_are_counted_in_the_rundown(client):
    seed(notice("n1"))
    r = client.post("/actions", headers=BOT, json={
        "notice_id": "n1", "action_type": "supplier_rfq", "title": "Quote request to the distributor",
        "summary": "Ask for pricing on 12 switches.", "deadline_at": (NOW + timedelta(days=2)).isoformat()})
    assert r.status_code == 201, r.text
    k = rundown(client)["rundown"]["kinds"]
    assert k["staged"] == 1 and k["staged_next_due"][:10] == (NOW + timedelta(days=2)).date().isoformat()


def test_accept_all_decides_each_one_like_a_single_accept(client):
    seed(notice("n1"), notice("n2"), notice("n3"))
    ids = [propose(client, n, "no_bid", SPIN_A) for n in ("n1", "n2", "n3")]
    assert client.post("/status-proposals/decide-many", headers=BOT,
                       json={"decision": "accept", "ids": ids}).status_code == 403        # Julio only
    r = client.post("/status-proposals/decide-many", headers=OWNER,
                    json={"decision": "accept", "ids": ids, "note": "No SPIN yet"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["counts"] == {"decided": 3, "skipped": 0} and "rows" not in body
    assert [d["state"] for d in body["decided"]] == ["accepted"] * 3
    with engine.connect() as conn:
        rows = conn.execute(select(feedback.c.notice_id, feedback.c.label, feedback.c.author, feedback.c.note)).all()
        settled = conn.execute(select(decisions.c.state).where(decisions.c.kind == "proposal")).scalars().all()
        audit = conn.execute(select(audit_log).order_by(audit_log.c.id)).all()
    assert sorted((n, label, a) for n, label, a, _ in rows) == [("n1", "no_bid", "julio"), ("n2", "no_bid", "julio"),
                                                                ("n3", "no_bid", "julio")]
    assert all("Accepted grok-test's proposal" in note and "No SPIN yet" in note for *_, note in rows)
    assert settled == ["accepted"] * 3
    items = [a for a in audit if a.event == "PATCH /status-proposals/{proposal_id}"]
    assert [a.path for a in items] == [f"/status-proposals/{i}" for i in ids]
    assert {a.notice_id for a in items} == {"n1", "n2", "n3"}
    assert all(a.actor == "julio" and a.status == 200 and a.request["decision"] == "accept"
               and a.request["via"] == "POST /status-proposals/decide-many" and a.response["state"] == "accepted"
               for a in items)
    assert any(a.event == "POST /status-proposals/decide-many" for a in audit)   # the group request too
    assert rundown(client)["rundown"]["kinds"]["proposals"] == 0


def test_reject_all_and_skips_what_cannot_be_decided(client):
    seed(notice("n1"), notice("n2"))
    a = propose(client, "n1", "no_bid", SPIN_A)
    b = propose(client, "n2", "no_bid", SPIN_A)
    assert client.patch(f"/status-proposals/{a}", headers=OWNER, json={"decision": "accept"}).status_code == 200
    r = client.post("/status-proposals/decide-many", headers=OWNER, json={"decision": "reject", "ids": [a, b, 99999]})
    assert r.status_code == 200
    body = r.json()
    assert [d["id"] for d in body["decided"]] == [b] and body["decided"][0]["state"] == "rejected"
    skipped = {k["id"]: k for k in body["skipped"]}
    assert "already accepted" in skipped[a]["reason"] and skipped[a]["code"] == 409 and skipped[a]["notice_id"] == "n1"
    assert skipped[99999]["code"] == 404
    with engine.connect() as conn:
        states = dict(conn.execute(select(status_proposals.c.id, status_proposals.c.state)).all())
        labels = conn.execute(select(feedback.c.notice_id)).scalars().all()
        refused = conn.execute(select(audit_log.c.status).where(audit_log.c.path == f"/status-proposals/{a}",
                                                                audit_log.c.status == 409)).all()
    assert states[b] == "rejected" and labels == ["n1"]         # a reject sets nothing
    assert len(refused) == 1


def test_decide_many_validates_its_input(client):
    assert client.post("/status-proposals/decide-many", headers=OWNER,
                       json={"decision": "accept", "ids": []}).status_code == 422
    assert client.post("/status-proposals/decide-many", headers=OWNER,
                       json={"decision": "maybe", "ids": [1]}).status_code == 422
    assert client.post("/status-proposals/decide-many", headers=OWNER,
                       json={"decision": "accept", "ids": list(range(1, 502))}).status_code == 422


def test_one_failing_row_does_not_stop_the_group(client, monkeypatch):
    seed(notice("n1"), notice("n2"))
    a = propose(client, "n1", "no_bid", SPIN_A)
    b = propose(client, "n2", "no_bid", SPIN_A)
    from scanner import bidrecord
    real = bidrecord.decide_proposal

    def flaky(pid_, *args, **kw):
        if pid_ == a:
            raise RuntimeError("database hiccup")
        return real(pid_, *args, **kw)

    monkeypatch.setattr(bidrecord, "decide_proposal", flaky)
    body = client.post("/status-proposals/decide-many", headers=OWNER, json={"decision": "accept", "ids": [a, b]}).json()
    assert [d["id"] for d in body["decided"]] == [b]
    assert body["skipped"][0]["id"] == a and body["skipped"][0]["code"] == 500
    with engine.connect() as conn:
        logged = conn.execute(select(audit_log.c.path, audit_log.c.status)
                              .where(audit_log.c.event == "PATCH /status-proposals/{proposal_id}")).all()
    assert sorted(logged) == sorted([(f"/status-proposals/{a}", 500), (f"/status-proposals/{b}", 200)])
