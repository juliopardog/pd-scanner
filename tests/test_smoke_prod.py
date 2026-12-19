import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Thread

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "ops/smoke_prod.py"
TOKEN = "private-test-credential"
FAST = "/opportunities?fast_win=1"
ERATE = "/opportunities?limit=200&open_only=false"


@pytest.fixture
def server():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def parse_request(self):
            parsed = super().parse_request()
            self.server.calls.append((self.command, self.path))
            return parsed

        def do_GET(self):
            path = self.path.removeprefix(mock.prefix)
            if not self.path.startswith(mock.prefix):
                status, data = mock.bare
            elif path != "/health" and self.headers.get("Authorization") != "Bearer " + TOKEN:
                status, data = 401, {}
            else:
                status, data = mock.routes.get(path, (404, {}))
            self.send_response(status)
            self.end_headers()
            self.wfile.write(data if isinstance(data, bytes) else json.dumps(data).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as mock:
        mock.prefix = ""
        mock.bare = (404, {})
        mock.calls = []
        mock.routes = {
            "/health": (200, {"ok": True}),
            "/system": (200, {"status": "ok", "sled": {"enabled": True}, "build": {"commit": "abcdef1"}}),
            FAST: (200, {"items": [], "total": 0}),
            ERATE: (200, {"items": [{"source": "erate"}, {"source": "api"}]}),
        }
        thread = Thread(target=mock.serve_forever, args=(0.02,))
        thread.start()
        try:
            yield mock
        finally:
            mock.shutdown()
            thread.join()
            assert mock.calls and all(method == "GET" for method, _ in mock.calls)


def run(server, *args, token=TOKEN, code=0, suffix=""):
    url = f"http://127.0.0.1:{server.server_port}{suffix}"
    result = subprocess.run([sys.executable, str(SCRIPT), "--base-url", url, *args],
                            env=dict(os.environ, SCANNER_API_TOKEN=token), text=True, capture_output=True)
    assert TOKEN not in result.stdout + result.stderr
    assert result.returncode == code, result
    return result.stdout


def test_real_backup(server, tmp_path):
    db = tmp_path / "source.db"
    conn = sqlite3.connect(db)
    conn.execute("create table sample (id integer)")
    conn.close()
    dest = tmp_path / "backups"
    dest.mkdir()
    report = json.loads(run(server, "--sqlite", str(db), "--backup-dir", str(dest),
                            "--json", "--expect-sha", "abc"))
    assert report["ok"]
    checks = report["checks"]
    assert len(checks) == 5 and all(c["result"] == "PASS" for c in checks.values())
    assert checks["backup"]["directory_unchanged"] and not list(dest.iterdir())
    assert checks["erate"]["erate_count"] == 1


@pytest.mark.parametrize("suffix,args", [("", []), ("/scanner", []), ("", ["--prefix", "/scanner"])])
def test_prefix(server, suffix, args):
    server.prefix = "/scanner"
    server.routes[ERATE] = (200, {"items": []})
    report = json.loads(run(server, "--json", "--skip-backup", *args, suffix=suffix))
    assert report["prefix"] == "/scanner"
    assert report["checks"]["backup"]["result"] == "SKIPPED"
    assert report["checks"]["erate"]["erate_count"] == 0
    assert len(server.calls) == (4 if suffix or args else 5)


@pytest.mark.parametrize("path,response", [
    ("/health", (200, {"ok": False})), (FAST, (200, {"items": {}})),
    ("/system", (500, {"error": "Bearer " + TOKEN})), (ERATE, (200, b"html")),
])
def test_failure(server, path, response):
    server.routes[path] = response
    assert "FAIL" in run(server, "--skip-backup", code=1)
    assert len(server.calls) == 4


def test_auth_and_sha(server):
    assert "token required" in run(server, "--skip-backup", token="", code=1)
    server.routes["/system"][1]["sled"]["problem"] = "Bearer " + TOKEN
    assert "Unexpected build SHA" in run(server, "--skip-backup", "--token", TOKEN,
                                         "--expect-sha", "fff", token="", code=1)


def test_missing_source(server, tmp_path):
    assert "--skip-backup" in run(server, "--sqlite", str(tmp_path / "missing.db"),
                                  "--backup-dir", str(tmp_path / "dest"), code=1)


def test_usage():
    result = subprocess.run([sys.executable, str(SCRIPT), "--timeout", "bad"], capture_output=True)
    assert result.returncode == 2


def test_non_json_fallback(server):
    server.bare = (200, b"<html>home</html>")
    server.prefix = "/scanner"
    server.routes["/health"] = (200, {"status": "degraded"})
    report = json.loads(run(server, "--skip-backup", "--json"))
    assert report["checks"]["health"]["status"] == "degraded"


def test_changed_backup_fails(tmp_path, monkeypatch):
    from argparse import Namespace
    from ops import smoke_prod

    folder = tmp_path / "sqlite"
    folder.mkdir()
    file = folder / "existing"
    file.write_text("before")

    def simulate_change(command, **kwargs):
        file.write_text("after")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(smoke_prod.subprocess, "run", simulate_change)
    args = Namespace(backup_dir=tmp_path, sqlite=None, database_url=None, timeout=15)
    assert "changed" in smoke_prod.backup(args)["error"]
