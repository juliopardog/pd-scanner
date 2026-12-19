"""Offline CLI tests. The optional PostgreSQL drill uses isolated databases."""
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import uuid

import pytest

from ops import backup_verify as bv


def offline_env():
    return {k: v for k, v in os.environ.items()
            if not k.startswith("PG") and k not in {"SCANNER_DATABASE_URL", "SCANNER_TEST_DATABASE_URL"}}


def cli(tmp, *args, code=0, env=None):
    if env is None:
        env = offline_env()
    result = subprocess.run(
        [sys.executable, bv.__file__, *args, "--backup-dir", tmp / "copies", "--json"],
        cwd=tmp, capture_output=True, text=True, timeout=60, env=env,
    )
    assert result.returncode == code, (result.stdout, result.stderr)
    data = json.loads(result.stdout)
    assert data["exit_code"] == code
    return data


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "live.db"
    con = sqlite3.connect(path)
    try:
        con.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE parent(id INTEGER PRIMARY KEY);
            CREATE TABLE child(id INTEGER REFERENCES parent);
            INSERT INTO parent VALUES (1), (2);
            INSERT INTO child VALUES (1);
        """)
        yield path
    finally:
        con.close()


def test_roundtrip(tmp_path, db):
    data = cli(tmp_path, "nightly", "--sqlite", db)
    file = Path(data["backup"]["file"])
    assert file.parent == tmp_path / "copies/sqlite"
    assert bv.parse_backup_name(file.name)[0] == "sqlite"
    manifest = json.loads(Path(str(file) + ".manifest.json").read_text())
    assert manifest["size_bytes"] == file.stat().st_size
    digest = hashlib.sha256(file.read_bytes()).hexdigest()
    assert digest == manifest["sha256"]
    side = Path(str(file) + ".sha256")
    assert side.read_text() == f"{digest}  {file.name}\n"
    if shutil.which("sha256sum"):
        subprocess.run(["sha256sum", "-c", side.name], cwd=file.parent, check=True)
    v = cli(tmp_path, "verify", file)["verify"]
    assert v["restore_tested"] and v["tables"] == manifest["tables"] == {"parent": 2, "child": 1}
    passed = {c["name"] for c in v["checks"] if c["status"] == "ok"}
    assert {"integrity_check", "foreign_key_check", "schema", "row_counts", "readable"} <= passed
    assert cli(tmp_path, "list", "--no-log")["backups"][0]["checksum"] == "ok"
    rows = (file.parent.parent / "backup_verify.log").read_text().splitlines()
    assert [json.loads(row)["command"] for row in rows] == ["nightly", "verify"]
    assert not list(file.parent.glob("*.part"))


def test_plan_and_errors(tmp_path, db):
    env = dict(offline_env(), SCANNER_DATABASE_URL=f"sqlite:///{db}")
    before = set(tmp_path.rglob("*"))
    assert cli(tmp_path, "nightly", "--dry-run", env=env)["plan"]["source_exists"]
    assert before == set(tmp_path.rglob("*"))
    cli(tmp_path, "backup", "--sqlite", tmp_path / "missing", code=3)
    cli(tmp_path, "prune", "--keep-days", "bad", code=2)
    cli(tmp_path, "prune", "--keep-count", "-1", code=2)
    assert not (tmp_path / "missing").exists()


def test_damage(tmp_path, db):
    p = Path(cli(tmp_path, "backup", "--sqlite", db)["backup"]["file"])
    m = Path(str(p) + ".manifest.json")
    original = json.loads(m.read_text())
    for changes in ({"tables": {"parent": 1, "child": 1}}, {"schema": []}, {"tables": None}):
        m.write_text(json.dumps(original | changes))
        cli(tmp_path, "verify", p, code=1)
    m.write_text(json.dumps(original))
    Path(str(p) + ".sha256").unlink()
    cli(tmp_path, "verify", p, code=1)
    p.write_bytes(p.read_bytes()[:-6])
    checks = cli(tmp_path, "verify", p, code=1)["verify"]["checks"]
    assert {"checksum", "readable"} <= {c["name"] for c in checks if c["status"] == "failed"}


def test_failed_nightly_keeps_previous(tmp_path, db):
    with sqlite3.connect(db) as con:
        con.execute("INSERT INTO child VALUES (99)")
    result = cli(tmp_path, "nightly", "--sqlite", db, code=1)
    assert result["prune"]["skipped"]
    assert any(c["name"] == "foreign_key_check" and c["status"] == "failed"
               for c in result["verify"]["checks"])


def test_retention(tmp_path):
    root = tmp_path / "copies"
    now = bv.utcnow()
    def archive(days):
        return bv.new_backup_path(root, "sqlite", now - dt.timedelta(days=days))

    recent, second, old, live, expired, link = map(archive, [1, 2, 20, 30, 40, 50])
    recent.parent.mkdir(parents=True)
    unrelated = recent.parent / (expired.name + ".other")
    side = Path(str(expired) + ".sha256")
    for p in [recent, second, old, live, expired, unrelated, side]:
        p.write_text("preserve")
    link.symlink_to(unrelated)
    linked_side = Path(str(expired) + ".manifest.json")
    linked_side.symlink_to(unrelated)
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "postgres").symlink_to(outside)
    for age in (100, 200):
        (outside / bv.new_backup_path(root, "postgres", now - dt.timedelta(days=age)).name).touch()
    args = ["prune", "--sqlite", live, "--keep-days", "5", "--keep-count", "3"]
    before = set(tmp_path.rglob("*"))
    plan = cli(tmp_path, *args, "--dry-run")["prune"]
    assert before == set(tmp_path.rglob("*"))
    assert set(plan["deleted"]) == {str(expired), str(side)}
    assert cli(tmp_path, *args)["prune"]["deleted"] == plan["deleted"]
    assert old.exists() and not expired.exists() and not side.exists()
    cli(tmp_path, *args, "--keep-count", "0")
    assert second.exists() and not old.exists()
    cli(tmp_path, *args, "--keep-days", "0", "--keep-count", "0")
    assert recent.exists() and not second.exists()
    assert live.exists() and unrelated.exists() and link.is_symlink() and linked_side.is_symlink()
    assert len(list(outside.iterdir())) == 2


TIMEOUT_ERROR = (
    b'pg_restore: error: could not execute query: ERROR:  unrecognized configuration parameter "transaction_timeout"\n'
    b'Command was: SET transaction_timeout = 0;\n'
)
REAL_ERROR = b'pg_restore: error: could not execute query: ERROR:  permission denied\n'
SUMMARY = b'pg_restore: warning: errors ignored on restore: '


@pytest.mark.parametrize("stderr, expected", [
    (TIMEOUT_ERROR + SUMMARY + b"1\n", 1),
    (TIMEOUT_ERROR * 2 + SUMMARY + b"2", 2),
    (REAL_ERROR + SUMMARY + b"1", 0),
    (TIMEOUT_ERROR + REAL_ERROR + SUMMARY + b"2", 0),
    (TIMEOUT_ERROR + REAL_ERROR + SUMMARY + b"1", 0),
    (TIMEOUT_ERROR, 0),
    (TIMEOUT_ERROR + SUMMARY + b"2", 0),
    (TIMEOUT_ERROR.replace(b"transaction_timeout", b"other") + SUMMARY + b"1", 0),
    (TIMEOUT_ERROR.replace(b"SET", b"RESET") + SUMMARY + b"1", 0),
])
def test_ignored_restore_settings(stderr, expected):
    assert bv.ignored_restore_settings(stderr) == expected


def test_pg_commands(tmp_path):
    url = "postgresql+psycopg://owner:a%40b@host:5433/scanner?sslmode=require"
    conn = bv.parse_database_url(url).pg
    assert conn == dict(PGUSER="owner", PGPASSWORD="a@b", PGHOST="host", PGPORT="5433",
                        PGDATABASE="scanner", PGSSLMODE="require")
    path = tmp_path / "a.dump"
    assert "-Fc" in bv.pg_dump_cmd(path)
    assert bv.pg_restore_list_cmd(path) == ["pg_restore", "--list", str(path)]
    name = bv.restore_db_name()
    assert bv.pg_restore_into_cmd(name, path)[-3:] == ["-d", name, str(path)]
    with pytest.raises(bv.UsageError):
        bv.check_restore_db_name(name, name)
    plan = cli(tmp_path, "backup", "--dry-run", "--database-url", url)
    assert "a@b" not in str(plan) and "a%40b" not in str(plan)
    assert not (tmp_path / "copies").exists()


def test_pg_roundtrip(tmp_path):
    if not all(shutil.which(t) for t in ("psql", "createdb", "dropdb", "pg_dump", "pg_restore")):
        pytest.skip("PostgreSQL clients unavailable")
    url = os.getenv("SCANNER_TEST_DATABASE_URL")
    conn = bv.parse_pg_url(url) if url else {"PGHOST": "/var/run/postgresql", "PGDATABASE": "postgres"}
    env = dict(bv.pg_env(conn), PGCONNECT_TIMEOUT="3")
    if subprocess.run(bv.psql_cmd("SELECT 1"), env=env, capture_output=True).returncode:
        pytest.skip("PostgreSQL unavailable")
    name = "pd_backup_test_" + uuid.uuid4().hex
    subprocess.run(["createdb", "-w", name], env=env, check=True)
    try:
        sql = " ".join(f"CREATE TABLE {t}(id int); INSERT INTO {t} VALUES(1);" for t in bv.PG_REQUIRED_TABLES)
        subprocess.run(bv.psql_cmd(sql, name), env=env, check=True)
        test_env = dict(env, PGDATABASE=name, SCANNER_DATABASE_URL="postgresql:///")
        v = cli(tmp_path, "nightly", "--pg-restore-test", env=test_env)["verify"]
        assert v["restore_tested"] and v["tables"] == dict.fromkeys(bv.PG_REQUIRED_TABLES, 1)
        assert v["restore_db"].startswith(bv.RESTORE_DB_PREFIX)
        query = "SELECT 1 FROM pg_database WHERE datname=" + bv.quote_literal(v["restore_db"])
        assert not subprocess.check_output(bv.psql_cmd(query), env=env).strip()
    finally:
        subprocess.run(["dropdb", "-w", name], env=env, check=True)


@pytest.mark.parametrize("failure", ["missing_table", "missing_tools", "createdb", "pg_restore", "dropdb", "skew_missing"])
def test_pg_restore_guards(tmp_path, monkeypatch, failure):
    dump = tmp_path / "example.dump"
    dump.write_bytes(b"PGDMP")
    args = bv.build_parser().parse_args(["verify", str(dump), "--pg-restore-test"])
    calls = []
    tables = bv.PG_REQUIRED_TABLES
    if failure == "missing_table":
        tables = tables[:-1]

    def fake_run(cmd, env=None, timeout=None):
        calls.append(cmd)
        if "--list" in cmd:
            listing = "".join(f"1; 0 1 TABLE DATA public {t} owner\n" for t in tables)
            return subprocess.CompletedProcess(cmd, 0, listing.encode(), b"")
        if failure == "skew_missing" and cmd[0] == "pg_restore":
            return subprocess.CompletedProcess(cmd, 1, b"", TIMEOUT_ERROR + SUMMARY + b"1")
        return subprocess.CompletedProcess(cmd, int(cmd[0] == failure), b"", b"failed")

    monkeypatch.setattr(bv, "pg_tool", lambda tool: not (failure == "missing_tools" and tool == "dropdb"))
    monkeypatch.setattr(bv, "run", fake_run)
    monkeypatch.setattr(bv, "pg_table_counts", lambda *a: {})
    checks = bv.Checks()
    src = bv.parse_database_url("postgresql:///live")
    bv.verify_postgres(dump, {"tables": dict.fromkeys(tables, 1)}, args, checks, bv.Log(quiet=True), src)
    if failure == "skew_missing":
        assert "version-skew" in checks.warnings()[0]
        assert any(c["name"] == "schema" and c["status"] == "failed" for c in checks.items)
    assert calls[0] == bv.pg_restore_list_cmd(dump)
    assert checks.failed == (failure != "missing_tools")
    if failure.startswith("missing"):
        assert len(calls) == 1
        if failure == "missing_tools":
            assert "dropdb" in checks.warnings()[0]
    elif failure == "createdb":
        assert [c[0] for c in calls] == ["pg_restore", "createdb"]
    else:
        name = calls[1][-1]
        assert name.startswith(bv.RESTORE_DB_PREFIX)
        assert calls[2] == bv.pg_restore_into_cmd(name, dump)
        assert calls[3][0] == "dropdb" and calls[3][-1] == name
