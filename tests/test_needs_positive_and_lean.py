"""Dec 24 rule: Needs the team holds the bots' positive proposals only (bid, lean bid,
research, interested) plus open questions, and a bot's LEAN BID fit assessment waits on
Julio as a bid proposal marked LEAN BID. Display filtering only: nothing stored changes."""
from unittest import mock

from sqlalchemy import select

from test_shared_record import BOT, OWNER, bot, client, fresh_db, notice, seed  # noqa: F401  (fixtures too)

from scanner import bidrecord
from scanner.db import action_items, annotations, engine, feedback, status_proposals

LEAN_NOTE = ("Fit: core IT hardware on the line card, SDVOSB set-aside.\n"
             "Recommendation: LEAN BID (conditional) - needs a distributor quote first.")
NO_BID_NOTE = "Fit: janitorial services.\nRecommendation: NO-BID - not our trade."
PLAIN_NOTE = "Scope is twelve network switches delivered to Atlanta."


def propose(client, nid, status, reason, headers=BOT):
    r = client.post(f"/opportunities/{nid}/status-proposals", headers=headers, json={"status": status, "reason": reason})
    assert r.status_code == 201, r.text
    return r.json()


def note(client, nid, body, kind="fit_assessment", headers=BOT):
    r = client.post(f"/opportunities/{nid}/annotations", headers=headers, json={"kind": kind, "body": body})
    assert r.status_code == 201, r.text
    return r.json()


def proposals(nid):
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(
            select(status_proposals).where(status_proposals.c.notice_id == nid).order_by(status_proposals.c.id))]


def labels(nid):
    with engine.connect() as conn:
        return conn.execute(select(feedback.c.label).where(feedback.c.notice_id == nid)).scalars().all()


def shown_ids(out):
    return {p["id"] for i in out["items"] for p in i["proposals"]}


# ------------------------------------------------- 1. positive proposals only ---

def test_no_bid_and_cancelled_are_left_off_needs_julio_but_stay_pending(client):
    seed(notice("nb"), notice("cx"), notice("bd"), notice("rs"), notice("iq"))
    nb = propose(client, "nb", "no_bid", "Needs an active USAC SPIN we don't hold.")
    cx = propose(client, "cx", "cancelled", "SAM.gov shows the solicitation cancelled today.")
    bd = propose(client, "bd", "bid", "Core IT hardware, SDVOSB set-aside, distributor has stock.")
    rs = propose(client, "rs", "research", "Need the brand list from the attachment first.")
    r = client.post("/opportunities/iq/facts", headers=BOT, json={"kind": "question_for_julio", "summary": "Bond?"})
    assert r.status_code == 201

    plain = client.get("/needs-julio", headers=OWNER).json()
    rundown = client.get("/needs-julio", headers=OWNER, params={"rundown": "true"}).json()
    center = client.get("/command-center", headers=OWNER).json()["needs_julio"]
    for out in (plain, rundown, center):
        assert shown_ids(out) == {bd["id"], rs["id"]}
        assert {i["notice_id"] for i in out["items"]} == {"bd", "rs", "iq"}          # the question stays
        assert out["counts"] == {"proposals": 2, "questions": 1, "bids": 3}         # counts match what is shown
    r = rundown["rundown"]
    assert r["kinds"]["proposals"] == 2 and r["kinds"]["proposal_bids"] == 2
    assert {g["status"] for g in r["by_status"]} == {"bid", "research"}
    assert sorted(i for g in r["by_status"] for i in g["ids"]) == sorted([bd["id"], rs["id"]])

    # Nothing stored changed: the no-bid and cancelled proposals are still pending.
    pending = client.get("/status-proposals", headers=OWNER).json()["items"]
    assert {(p["id"], p["state"]) for p in pending} == {(x["id"], "pending") for x in (nb, cx, bd, rs)}
    assert [p["state"] for p in client.get("/opportunities/nb/status-proposals", headers=BOT).json()["items"]] \
        == ["pending"]
    # and Julio can still decide one directly
    assert client.patch(f"/status-proposals/{nb['id']}", headers=OWNER,
                        json={"decision": "reject"}).status_code == 200


# --------------------------------------------- 2. lean-bid notes become proposals ---

def test_lean_fit_assessment_files_one_lean_bid_proposal(client):
    seed(notice("n1"))
    out = note(client, "n1", LEAN_NOTE)
    rows = proposals("n1")
    assert len(rows) == 1
    p = rows[0]
    assert out["lean_bid_proposal_id"] == p["id"]
    assert p["status"] == "bid" and p["state"] == "pending" and p["author"] == "grok-test"
    assert p["reason"].startswith("LEAN BID") and "distributor quote" in p["reason"]
    assert labels("n1") == []                                       # the lead's status is untouched
    # it waits on Julio like any bid proposal: Needs the team and Approvals
    assert shown_ids(client.get("/needs-julio", headers=OWNER).json()) == {p["id"]}
    with engine.connect() as conn:
        assert conn.execute(select(action_items.c.external_key)).scalars().all() == [f"status-proposal:{p['id']}"]

    again = note(client, "n1", LEAN_NOTE)                          # same note again: no duplicate
    assert "lean_bid_proposal_id" not in again
    assert len(proposals("n1")) == 1
    with engine.connect() as conn:
        assert len(conn.execute(select(annotations).where(annotations.c.notice_id == "n1")).all()) == 2

    # After Julio turns it down, the same note does not ask him again.
    assert client.patch(f"/status-proposals/{p['id']}", headers=OWNER, json={"decision": "reject"}).status_code == 200
    note(client, "n1", LEAN_NOTE)
    assert [r["state"] for r in proposals("n1")] == ["rejected"]
    assert labels("n1") == []


def test_no_bid_plain_and_non_fit_notes_file_nothing(client):
    seed(notice("n1"))
    note(client, "n1", NO_BID_NOTE)
    note(client, "n1", PLAIN_NOTE)
    note(client, "n1", LEAN_NOTE, kind="summary")                  # only fit assessments count
    note(client, "n1", "Recommendation: BID - straight fit.")
    assert proposals("n1") == [] and labels("n1") == []


def test_julio_own_lean_note_files_nothing(client):
    seed(notice("n1"))
    note(client, "n1", LEAN_NOTE, headers=OWNER)
    assert proposals("n1") == []


def test_lean_note_skips_leads_already_proposed_or_decided(client):
    seed(notice("pb"), notice("pr"), notice("pi"), notice("lb"), notice("lw"), notice("ln"))
    other = bot("partner-finder")
    propose(client, "pb", "bid", "Core IT hardware, SDVOSB set-aside.", headers=other)
    propose(client, "pr", "research", "Need the brand list first.", headers=other)
    propose(client, "pi", "interested", "Worth watching before a bid decision.", headers=other)
    for nid, label in (("lb", "bid"), ("lw", "won"), ("ln", "not_interested")):
        assert client.post(f"/opportunities/{nid}/status", headers=OWNER, json={"status": label}).status_code == 201
    before = {n: (proposals(n), labels(n)) for n in ("pb", "pr", "pi", "lb", "lw", "ln")}
    for nid in before:
        out = note(client, nid, LEAN_NOTE)
        assert "lean_bid_proposal_id" not in out
    assert {n: (proposals(n), labels(n)) for n in before} == before


def test_lean_note_never_touches_a_pending_no_bid_or_cancelled(client):
    """Any pending proposal, even the same bot's no-bid, blocks the lean bid: nothing stored changes."""
    seed(notice("n1"), notice("n2"), notice("n3"))
    propose(client, "n1", "no_bid", "Needs an active USAC SPIN we don't hold.")             # same bot
    propose(client, "n2", "cancelled", "SAM.gov shows the solicitation cancelled today.")   # same bot
    propose(client, "n3", "no_bid", "Needs an active USAC SPIN we don't hold.", headers=bot("partner-finder"))
    before = {n: proposals(n) for n in ("n1", "n2", "n3")}
    for nid in before:
        out = note(client, nid, LEAN_NOTE)
        assert "lean_bid_proposal_id" not in out
    assert {n: proposals(n) for n in before} == before
    assert all(r["state"] == "pending" for rows in before.values() for r in rows)
    assert all(labels(n) == [] for n in before)


def test_review_and_conditional_notes_file_nothing(client):
    """bidcall reads REVIEW and conditional as lean, but only a note that says lean bid files one."""
    seed(notice("n1"))
    note(client, "n1", "🟡 REVIEW Z2DA--FY27 NRM roof repairs. Fit unclear until the SOW is read.")
    note(client, "n1", "Fit: possible.\nRecommendation: review")
    note(client, "n1", "Fit: possible.\nRecommendation: conditional - depends on the bond.")
    assert proposals("n1") == [] and labels("n1") == []
    assert bidrecord.propose_lean_from_note("n1", "grok-test", "fit_assessment", "Fit: possible.",
                                            {"bid_call": "review"}) is None
    assert proposals("n1") == []
    # the structured call field alone is enough when it says lean bid
    out = bidrecord.propose_lean_from_note("n1", "grok-test", "fit_assessment", "Fit: possible.",
                                           {"bid_call": "lean_bid"})
    assert out and out["status"] == "bid" and [r["state"] for r in proposals("n1")] == ["pending"]


def test_a_failure_filing_the_proposal_never_fails_the_note(client):
    seed(notice("n1"))
    with mock.patch.object(bidrecord, "propose_status", side_effect=RuntimeError("boom")):
        out = note(client, "n1", LEAN_NOTE)
    assert out["ok"] and "lean_bid_proposal_id" not in out
    with engine.connect() as conn:
        assert len(conn.execute(select(annotations).where(annotations.c.notice_id == "n1")).all()) == 1
    assert proposals("n1") == []


# ------------------------------------------------- 3. proposing lean_bid directly ---

def test_lean_bid_status_is_stored_as_a_bid_marked_lean(client):
    seed(notice("n1"), notice("n2"), notice("n3"))
    a = propose(client, "n1", "lean_bid", "Core IT hardware, needs a distributor quote.")
    assert a["status"] == "bid" and a["reason"] == "LEAN BID: Core IT hardware, needs a distributor quote."
    b = propose(client, "n2", "lean bid", "🟡 LEAN BID (proposed as bid for Julio's approval per Dec 24 rule)")
    assert b["status"] == "bid" and b["reason"].startswith("🟡 LEAN BID (proposed")   # not marked twice
    c = propose(client, "n3", "bid", "Core IT hardware, SDVOSB set-aside.")
    assert c["status"] == "bid" and not bidrecord.is_lean_reason(c["reason"])          # plain bid unchanged
    assert bidrecord.is_lean_reason(a["reason"]) and bidrecord.is_lean_reason(b["reason"])
    r = client.post("/opportunities/n1/status-proposals", headers=BOT, json={"status": "lean_bid", "reason": "short"})
    assert r.status_code == 422                                      # a reason is still required
    r = client.post("/opportunities/n1/status-proposals", headers=BOT, json={"status": "maybe", "reason": "x" * 20})
    assert r.status_code == 422
    assert labels("n1") == []
