"""Dashboard login: password hashing, signed session cookies, login rate limit.

Standard library only (hashlib / hmac / secrets), so this file also runs on a
machine without the scanner's dependencies:

    python3 -m scanner.auth --write-env .env     # set/replace the password in .env

Bots keep using bearer tokens; this is only for the one human user.
"""
from __future__ import annotations

import base64
import getpass
import hashlib
import hmac
import json
import secrets
import sys
import threading
import time
from collections import deque
from pathlib import Path

ALGO = "pbkdf2_sha256"
ITERATIONS = 600_000
ENV_KEY = "SCANNER_DASHBOARD_PASSWORD_HASH"
COOKIE_NAME = "pd_session"
SESSION_DAYS = 30


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# ------------------------------------------------------------ passwords ---

def hash_password(password: str, iterations: int = ITERATIONS) -> str:
    """-> 'pbkdf2_sha256$<iterations>$<salt>$<hash>' (salt/hash urlsafe base64)."""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"{ALGO}${iterations}${_b64(salt)}${_b64(dk)}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algo, iters, salt, want = encoded.strip().split("$")
        if algo != ALGO or int(iters) < 100_000:
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), _unb64(salt), int(iters))
        return hmac.compare_digest(dk, _unb64(want))
    except (ValueError, TypeError):
        return False


# ------------------------------------------------------------- sessions ---

def _fingerprint(secret: str, password_hash: str) -> str:
    """Ties a session to the current password: changing it signs everyone out."""
    return _b64(hmac.new(secret.encode(), password_hash.encode(), hashlib.sha256).digest()[:9])


def make_session(user: str, secret: str, password_hash: str, days: int = SESSION_DAYS,
                 now: float | None = None) -> str:
    now = time.time() if now is None else now
    body = _b64(json.dumps({"u": user, "iat": int(now), "exp": int(now + days * 86400),
                            "pw": _fingerprint(secret, password_hash)},
                           separators=(",", ":")).encode())
    sig = _b64(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}"


def session_claimed_user(token: str | None) -> str | None:
    """The user a cookie says it is for, before any check, to pick which password it
    must match. Never trust it on its own: read_session() verifies it."""
    if not token or "." not in token:
        return None
    try:
        data = json.loads(_unb64(token.partition(".")[0]))
    except (ValueError, TypeError):
        return None
    u = data.get("u") if isinstance(data, dict) else None
    return u if isinstance(u, str) and u else None


def read_session(token: str | None, secret: str, password_hash: str,
                 now: float | None = None) -> str | None:
    """-> user name if the cookie is genuine, unexpired and for the current password."""
    if not token or "." not in token or not secret or not password_hash:
        return None
    body, _, sig = token.partition(".")
    want = _b64(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, want):
        return None
    try:
        data = json.loads(_unb64(body))
    except ValueError:
        return None
    now = time.time() if now is None else now
    if data.get("exp", 0) < now or data.get("pw") != _fingerprint(secret, password_hash):
        return None
    return data.get("u")


# ----------------------------------------------------------- rate limit ---

class LoginLimiter:
    """At most `max_failures` failed logins per key (client IP) per window."""

    def __init__(self, max_failures: int = 5, window_s: int = 15 * 60):
        self.max, self.window = max_failures, window_s
        self._fails: dict[str, deque] = {}
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> deque:
        q = self._fails.setdefault(key, deque())
        while q and q[0] <= now - self.window:
            q.popleft()
        return q

    def blocked(self, key: str, now: float | None = None) -> int:
        """Seconds until the key may try again (0 = allowed)."""
        now = time.time() if now is None else now
        with self._lock:
            q = self._prune(key, now)
            return int(q[0] + self.window - now) + 1 if len(q) >= self.max else 0

    def fail(self, key: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._lock:
            self._prune(key, now).append(now)

    def reset(self, key: str) -> None:
        with self._lock:
            self._fails.pop(key, None)


# ------------------------------------------------------------------ CLI ---

def _ask() -> str:
    while True:
        pw = getpass.getpass("New dashboard password: ")
        if len(pw) < 10:
            print("Use at least 10 characters.", file=sys.stderr)
            continue
        if pw != getpass.getpass("Type it again: "):
            print("They don't match. Try again.", file=sys.stderr)
            continue
        return pw


def env_line(encoded: str) -> str:
    # Single quotes: docker compose must not treat the '$' separators as variables.
    return f"{ENV_KEY}='{encoded}'"


def write_env(path: Path, encoded: str) -> None:
    """Replace (or add) the hash line in an .env file, keeping everything else."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    lines = [ln for ln in lines if not ln.strip().startswith(ENV_KEY + "=")]
    lines.append(env_line(encoded))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def password_cli(write_to: Path | None = None) -> None:
    encoded = hash_password(_ask())
    if write_to:
        write_env(Path(write_to), encoded)
        print(f"Saved. Now restart the api so it reads {write_to}.", file=sys.stderr)
    else:
        print(env_line(encoded))


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(prog="python -m scanner.auth")
    ap.add_argument("--write-env", type=Path, metavar="FILE")
    password_cli(ap.parse_args().write_env)
