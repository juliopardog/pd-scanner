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

os.environ.update({
    "SCANNER_DATABASE_URL": f"sqlite:///{_tmp / 'test.db'}",
    "SCANNER_DATA_DIR": str(_tmp),
    "SCANNER_API_TOKENS": f"grok-test:{BOT_TOKEN}",
    "SCANNER_PUBLIC_URL": "https://scanner.example.test:8443",
    "SCANNER_WEBHOOK_URL": "", "SCANNER_WEBHOOK_TOKEN": "", "SCANNER_WEBHOOK_SECRET": "",
    "SMTP_HOST": "", "SMTP_USER": "", "SMTP_PASSWORD": "", "SAM_API_KEY": "",
    "SCANNER_SESSION_SECRET": "test-session-secret",
    "SCANNER_PUBLIC_DOCS": "",
    "SCANNER_INTERVAL_HOURS": "3", "SCANNER_DIGEST_HOUR": "7", "SCANNER_TZ": "America/New_York",
})

from scanner.auth import hash_password  # noqa: E402  (stdlib only, safe to import now)

os.environ["SCANNER_DASHBOARD_PASSWORD_HASH"] = hash_password(TEST_PASSWORD, iterations=100_000)
