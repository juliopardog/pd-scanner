"""Partner Finder owns outside logins: a bot can't ask Julio for a login or a download
until Partner Finder has tried."""
import pytest
from sqlalchemy import func, inspect, select, text

from scanner.db import bid_facts, bot_events, engine, ensure_schema
from scanner.needs_login_gate import is_login_question
from test_shared_record import BOT, OWNER, bot, client, fresh_db, notice, seed  # noqa: F401  (fixtures too)

MESSAGE = ("Ask Partner Finder first: Partner Finder owns outside logins. "
           "Re-submit noting what Partner Finder tried.")
LOGIN_Q = "Can you log in to the NYS Contract Reporter and download the bid package?"


def _post(client, summary=LOGIN_Q, headers=BOT, kind="question_for_julio", **extra):
    return client.post("/opportunities/n1/facts", headers=headers, json={"kind": kind, "summary": summary, **extra})


def _count(table):
    with engine.connect() as c:
        return c.execute(select(func.count()).select_from(table)).scalar()


def _questions(client):
    items = client.get("/needs-julio", headers=OWNER).json()["items"]
    return [q for i in items for q in i["questions"]]


def _refused(client, r):
    assert r.status_code == 422 and r.json()["detail"] == MESSAGE
    assert _count(bid_facts) == 0 and _count(bot_events) == 0
    assert _questions(client) == []


@pytest.mark.parametrize("extra", [{}, {"partner_finder_tried": None}, {"partner_finder_tried": " \n "}])
def test_login_question_without_a_note_is_refused(client, extra):
    seed(notice("n1"))
    _refused(client, _post(client, **extra))


def test_refused_correction_leaves_the_old_question_open(client):
    seed(notice("n1"))
    old = _post(client, "Bond needed?").json()["id"]
    assert _post(client, supersedes=old).status_code == 422
    assert [q["id"] for q in _questions(client)] == [old]


def test_note_field_lets_it_through_and_julio_sees_it(client):
    seed(notice("n1"))
    r = _post(client, partner_finder_tried="  Reset the NYSCR password;\n the site wants your phone code. ")
    note = "Reset the NYSCR password; the site wants your phone code."
    assert r.status_code == 201 and r.json()["partner_finder_tried"] == note
    with engine.connect() as c:
        assert c.execute(select(bid_facts.c.partner_finder_tried)).scalar_one() == note
    assert [q["partner_finder_tried"] for q in _questions(client)] == [note]


def test_note_field_has_a_length_cap(client):
    seed(notice("n1"))
    assert _post(client, partner_finder_tried="x" * 1001).status_code == 422
    assert _count(bid_facts) == 0


@pytest.mark.parametrize("phrase", ["Partner Finder tried", "partner-finder TRIED"])
def test_note_in_the_text_counts(client, phrase):
    seed(notice("n1"))
    r = _post(client, f"Need the portal login. {phrase} nyscr.gov twice and was locked out. Can you call them?")
    assert r.status_code == 201
    assert _questions(client)[0]["partner_finder_tried"] == f"{phrase} nyscr.gov twice and was locked out."


@pytest.mark.parametrize("name", ["partner-finder", "gw-partner-finder"])
def test_partner_finder_can_ask(client, name):
    seed(notice("n1"))
    r = _post(client, headers=bot(name))
    assert r.status_code == 201 and r.json()["partner_finder_tried"] is None


def test_julio_is_not_gated(client):
    seed(notice("n1"))
    assert _post(client, headers=OWNER).status_code == 201


@pytest.mark.parametrize("topic", ["login", "Log-in", "credentials", "portal_access", "portal-access",
                                   "Portal Access", "download"])
def test_topic_marks_a_login_question(client, topic):
    seed(notice("n1"))
    _refused(client, _post(client, "Can you help with this one?", question_topic=topic))


def test_other_questions_and_topics_are_unaffected(client):
    seed(notice("n1"))
    r = _post(client, "Bond needed?")
    assert r.status_code == 201 and r.json()["partner_finder_tried"] is None
    assert _post(client, "Is the bond rate fine?", question_topic="bonding").status_code == 201


def test_other_fact_kinds_are_never_gated(client):
    seed(notice("n1"))
    r = _post(client, "Drawings are a download behind the portal login.", kind="requirement", question_topic="login")
    assert r.status_code == 201 and r.json()["partner_finder_tried"] is None


@pytest.mark.parametrize("q", [
    "What is the login?", "Please log in", "LOG-IN needed", "Are you logged in?", "Can you log into SAM?",
    "Please sign in", "sign-in page", "signin", "Were you signed in?", "Send credentials", "What's the password?",
    "Need account access", "Need portal access", "Portal login?", "Can you get access to the NYSCR portal?",
    "Download the specs", "Can the plans be downloaded?", "It's on the NYS Contract Reporter", "contract reporter ad"])
def test_login_words(q):
    assert is_login_question(q)


@pytest.mark.parametrize("q", [
    "Can we handle the logistics?", "Is the blog post fine?", "Is Loginov Flooring a rival?",
    "Bond needed?", "Should the design include signage?", "Does the form have to be signed in blue ink?",
    "Is the catalog in scope?", "Do we need site access on weekends?", "", None])
def test_words_that_only_look_like_it(q):
    assert not is_login_question(q)


def test_older_database_gains_the_column():
    def cols():
        return {c["name"] for c in inspect(engine).get_columns("bid_facts")}
    with engine.begin() as c:
        c.execute(text("ALTER TABLE bid_facts DROP COLUMN partner_finder_tried"))
    assert "partner_finder_tried" not in cols()
    ensure_schema()
    ensure_schema()                  # safe to run again
    assert "partner_finder_tried" in cols()
