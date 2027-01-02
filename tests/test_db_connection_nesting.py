"""A request never holds one pooled connection while waiting for a second.

Jan 2, 2027: owner_names() opened its own connection while the lead page and the
brief already held one. About 40 at once emptied the pool: each waited 30 s for a
second connection, then failed with a 500.
"""
import threading
from collections import defaultdict

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from conftest import BOT_TOKEN
from scanner import api as api_mod
from scanner import credentials
from scanner.db import engine, metadata
from test_notice_id_lookup import ERATE, seed_erate

BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    api_mod.limiter.reset("testclient")
    yield


@pytest.fixture
def client():
    with TestClient(api_mod.app, base_url="https://testserver") as c:
        yield c


class Pool:
    """Connections held per thread, the most any thread held, and total checkouts."""

    def __init__(self):
        self.held, self.most, self.checkouts = defaultdict(int), defaultdict(int), 0

    def out(self, _dbapi, record, _proxy):
        t = threading.get_ident()
        record.info["test_thread"] = t      # a connection may be returned from another thread
        self.checkouts += 1
        self.held[t] += 1
        self.most[t] = max(self.most[t], self.held[t])

    def back(self, _dbapi, record):
        t = record.info.pop("test_thread", None)
        if t is not None:
            self.held[t] -= 1


@pytest.fixture
def pool():
    p = Pool()
    event.listen(engine, "checkout", p.out)
    event.listen(engine, "checkin", p.back)
    yield p
    event.remove(engine, "checkout", p.out)
    event.remove(engine, "checkin", p.back)


def _expire(monkeypatch):
    """The cached names are now older than the limit."""
    monkeypatch.setattr(credentials, "CACHE_SECONDS", -1.0)


@pytest.mark.parametrize("path", ["", "/brief"])
def test_a_request_holds_one_connection_at_a_time(client, pool, path):
    seed_erate()
    credentials.owner_names()
    for nid in ERATE:
        pool.most.clear()
        r = client.get(f"/opportunities/{nid}{path}", headers=BOT)
        assert r.status_code == 200, r.text
        assert pool.most, "the listener saw no connections"
        assert max(pool.most.values()) == 1, dict(pool.most)


def test_startup_loads_the_names(client, pool):
    credentials.owner_names()
    credentials.bot_names()
    assert pool.checkouts == 0


def test_startup_survives_a_failed_load(monkeypatch):
    def broken(conn=None):
        raise RuntimeError("database away")
    monkeypatch.setattr(api_mod, "init_db", lambda: None)      # it reads the names too; only the warm-up is tested
    monkeypatch.setattr(credentials, "owner_names", broken)
    with TestClient(api_mod.app, base_url="https://testserver") as c:
        assert c.get("/health").status_code == 200


def test_a_new_or_changed_credential_counts_at_once():
    assert "julio-phone" not in credentials.owner_names()
    credentials.create("julio-phone", "owner")
    assert "julio-phone" in credentials.owner_names()
    assert "julio-phone" not in credentials.bot_names()
    credentials.create("julio-phone", "bot", rotate=True)
    assert "julio-phone" not in credentials.owner_names()
    assert "julio-phone" in credentials.bot_names()


def test_revoke_reloads_and_past_answers_still_count(pool):
    """Revoking stops the token. The name stays an owner's, as before the cache,
    so the answers Julio already gave with it don't turn into bot moves."""
    token = credentials.create("julio-phone", "owner")
    credentials.owner_names()
    assert credentials.revoke("julio-phone")
    before = pool.checkouts
    assert "julio-phone" in credentials.owner_names()
    assert pool.checkouts == before + 1         # read again, not from the cache
    assert credentials.lookup(token) is None


def test_env_names_are_never_cached(monkeypatch):
    credentials.owner_names()
    monkeypatch.setattr(credentials.settings, "dashboard_user", "someone-else")
    assert "someone-else" in credentials.owner_names()


def test_old_names_are_served_while_another_thread_reloads(monkeypatch, pool):
    credentials.create("julio-phone", "owner")
    credentials.owner_names()
    _expire(monkeypatch)
    before = pool.checkouts
    got = []
    with credentials._refresh_lock:             # another thread is loading
        t = threading.Thread(target=lambda: got.append(credentials.owner_names()), daemon=True)
        t.start()
        t.join(5)
        assert got and "julio-phone" in got[0]
        assert pool.checkouts == before
    credentials.owner_names()                   # nobody loading: this call does
    assert pool.checkouts == before + 1


@pytest.mark.parametrize("cold", [True, False])
def test_a_reload_uses_the_callers_connection(monkeypatch, pool, cold):
    credentials.create("julio-phone", "owner")
    if not cold:
        credentials.owner_names()
        _expire(monkeypatch)
    with engine.connect() as conn:
        before = pool.checkouts
        assert "julio-phone" in credentials.owner_names(conn)
        assert pool.checkouts == before


def test_a_load_that_started_before_a_change_is_not_kept():
    class Slow:
        """A connection whose read finishes just as another thread adds an owner."""
        def execute(self, q):
            with engine.connect() as c:
                rows = c.execute(q)
                data = rows.all()
            credentials.create("julio-phone", "owner")
            return type("R", (), {"all": lambda self: data})()
    assert "julio-phone" not in credentials.owner_names(Slow())
    assert "julio-phone" in credentials.owner_names()
