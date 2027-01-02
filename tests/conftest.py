"""Test isolation: a throwaway SQLite database and fake credentials.

Set before any scanner module is imported, so the real .env (bot tokens, SMTP,
webhook URL) is never used by the tests and nothing is ever sent.
"""
import os
import tempfile
from pathlib import Path

_tmp = Path(tempfile.mkdtemp(prefix="scanner-tests-"))
TEST_PASSWORD = "correct horse battery staple"
BOT_TOKEN = "test-bot-token-123"
OWNER_TOKEN = "test-owner-token-456"   # acts as Julio (name "julio", role owner)

# CI also runs the suite on Postgres (production's database) by setting
# SCANNER_TEST_DATABASE_URL to an empty, throwaway database.


def _worker_database(url: str) -> str:
    """Under pytest-xdist each worker gets its own fresh Postgres database
    (<name>_gw0, <name>_gw1 ...), so parallel workers never share rows.
    SQLite already gets one temp file per worker process."""
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if not url or not worker or not url.startswith("postgresql"):
        return url
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    base = make_url(url)
    name = f"{base.database}_{worker}"
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    admin.dispose()
    return base.set(database=name).render_as_string(hide_password=False)


os.environ.update({
    "SCANNER_DATABASE_URL": _worker_database(os.environ.get("SCANNER_TEST_DATABASE_URL", ""))
    or f"sqlite:///{_tmp / 'test.db'}",
    "SCANNER_DATA_DIR": str(_tmp),
    "SCANNER_API_TOKENS": f"grok-test:{BOT_TOKEN},julio:{OWNER_TOKEN}:owner",
    "SCANNER_BOT_STATUS_SETTERS": "grok-test,bidsculper,board-keeper",
    "SCANNER_BOT_SUBMIT_MARKERS": "grok-test,bidsculper,board-keeper,bid-writer,partner-finder",
    "SCANNER_PUBLIC_URL": "https://scanner.example.test:8443",
    "SCANNER_WEBHOOK_URL": "", "SCANNER_WEBHOOK_TOKEN": "", "SCANNER_WEBHOOK_SECRET": "",
    "SMTP_HOST": "", "SMTP_USER": "", "SMTP_PASSWORD": "", "SAM_API_KEY": "",
    "SCANNER_SESSION_SECRET": "test-session-secret",
    "SCANNER_PUBLIC_DOCS": "", "JEV_API_KEY": "", "ANTHROPIC_API_KEY": "", "GEMINI_API_KEY": "", "SCANNER_HEARTBEAT_URL": "",
    "SCANNER_INTERVAL_HOURS": "3", "SCANNER_DIGEST_HOUR": "7", "SCANNER_TZ": "America/New_York",
})

from scanner.auth import hash_password  # noqa: E402  (stdlib only, safe to import now)

os.environ["SCANNER_DASHBOARD_PASSWORD_HASH"] = hash_password(TEST_PASSWORD, iterations=100_000)

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_result_caches():
    """Dec 26: trap and line card results are reused while a lead is unchanged.
    Tests rebuild the database with the same lead ids, so each starts empty."""
    from scanner import credentials, linecard, traps
    credentials.clear_cache()       # owner and bot names, reused for 30 s
    traps.clear_cache()
    linecard.clear_cache()
    yield


@pytest.fixture(autouse=True)
def _no_sam_downloads(monkeypatch):
    """Tests never reach sam.gov; tests that need attachments patch these."""
    from scanner import documents

    def blocked(*_a, **_k):
        raise RuntimeError("network disabled in tests")
    monkeypatch.setattr(documents, "list_resources", blocked)
    monkeypatch.setattr(documents, "_download", blocked)
    monkeypatch.setattr(documents, "PAUSE_SECONDS", 0)
    from scanner import awards     # nor USAspending.gov
    monkeypatch.setattr(awards.Usa, "post", blocked)
    monkeypatch.setattr(awards.Usa, "get", blocked)
    from scanner import gpr        # nor the Georgia Procurement Registry
    monkeypatch.setattr(gpr, "_default_client", blocked)
    # Nothing in the tests may reach a real server: any real httpx request
    # fails at once (FastAPI's TestClient uses its own transport, unaffected).
    import httpx

    def no_network(self, request):
        raise httpx.ConnectError("network disabled in tests", request=request)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    from scanner import watcher    # the amendment watcher: no 1 s pauses in tests
    monkeypatch.setattr(watcher, "PACE_SECONDS", 0)
    from scanner import subscriptions   # held bot webhooks: tests flush by hand, no background timers
    monkeypatch.setattr(subscriptions, "FLUSH_TIMERS", False)
