#!/usr/bin/env python3
"""Nightly database backup with a real restore test, for pd-scanner.

Complements ops/backup.sh (the Postgres sidecar); it does not replace it. This
tool adds SQLite support (local dev / single-box installs), a sha256 checksum
and a manifest next to every backup, a restore test on every run, and
day/count retention. Standard library only. Full docs: ops/README.md.

    ops/backup_verify.py nightly                  # backup + verify + prune
    ops/backup_verify.py backup --dry-run         # show the plan, change nothing
    ops/backup_verify.py verify FILE              # check an existing backup
    ops/backup_verify.py prune --dry-run          # what retention would delete
    ops/backup_verify.py list

Output: progress lines go to stderr; the final result goes to stdout (a short
human summary, or one JSON document with --json). Each run that touches the
backup directory also appends one JSON line to <backup_dir>/backup_verify.log.

Exit codes: 0 ok, 1 backup or verification failed, 2 usage/config error,
3 source database missing or unreachable.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import gzip
import hashlib
import json
import os
import re
import select
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
import zlib
from pathlib import Path

TOOL = "pd-scanner-backup-verify"
FORMAT_VERSION = 1
REPO = Path(__file__).resolve().parent.parent

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_SOURCE = 3

# Tables we can't get back from SAM.gov (same list as ops/backup.sh).
PG_REQUIRED_TABLES = ("feedback", "runs", "notifications")

SQLITE_MAGIC = b"SQLite format 3\x00"
PGDUMP_MAGIC = b"PGDMP"
GZIP_MAGIC = b"\x1f\x8b"

STAMP_FMT = "%Y%m%dT%H%M%SZ"
# Strict own-file patterns. Retention only ever touches names that match these.
DATA_PATTERNS = {
    "sqlite": re.compile(r"^pd-scanner-sqlite-([0-9]{8}T[0-9]{6}Z)\.sqlite\.gz$"),
    "postgres": re.compile(r"^pd-scanner-postgres-([0-9]{8}T[0-9]{6}Z)\.dump$"),
}
DATA_SUFFIX = {"sqlite": ".sqlite.gz", "postgres": ".dump"}
SIDECAR_SUFFIXES = (".sha256", ".manifest.json")
RESTORE_DB_PREFIX = "pd_scanner_restore_verify_"
PG_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
PG_RESERVED_DBS = {"postgres", "template0", "template1"}


class UsageError(Exception):
    """Bad arguments or configuration (exit 2)."""


class SourceError(Exception):
    """Source database missing or unreachable (exit 3)."""


class BackupFailed(Exception):
    """The backup itself could not be made (exit 1)."""


# --------------------------------------------------------------------------
# small helpers

def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Log:
    def __init__(self, quiet: bool = False):
        self.quiet = quiet
        self.secrets = [os.environ.get("PGPASSWORD", "")]

    def scrub(self, text: str) -> str:
        for s in self.secrets:
            if s:
                text = text.replace(s, "***")
        return text

    def __call__(self, msg: str) -> None:
        if not self.quiet:
            print(f"backup_verify: {self.scrub(msg)}", file=sys.stderr, flush=True)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def atomic_write_text(path: Path, text: str) -> None:
    part = path.with_name(path.name + ".part")
    with open(part, "x", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(part, path)


def fsync_dir(path: Path) -> None:
    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


def human_age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d {seconds % 86400 // 3600}h"


def tail(text: str | bytes, n: int = 400) -> str:
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    return text.strip()[-n:]


# --------------------------------------------------------------------------
# source database

class Source:
    """Where the live database is. `kind` is 'sqlite' or 'postgres'."""

    def __init__(self, kind: str, *, path: Path | None = None, pg: dict | None = None):
        self.kind = kind
        self.path = path
        self.pg = pg or {}

    def describe(self) -> dict:
        if self.kind == "sqlite":
            return {"backend": "sqlite", "path": str(self.path)}
        return {"backend": "postgres", "target": pg_display(self.pg)}


def default_database_url() -> str:
    return os.environ.get("SCANNER_DATABASE_URL") or f"sqlite:///{REPO / 'data' / 'scanner.db'}"


def parse_database_url(url: str) -> Source:
    """sqlite:///path or postgresql[+driver]://user:pass@host:port/db?sslmode=..."""
    if not url:
        raise UsageError("empty database URL")
    scheme, sep, rest = url.partition("://")
    if not sep:
        raise UsageError("database URL must look like sqlite:///path or postgresql://...")
    base = scheme.split("+", 1)[0].lower()
    if base == "sqlite":
        # sqlite:///relative.db, sqlite:////absolute.db (SQLAlchemy style)
        if not rest.startswith("/"):
            raise UsageError("expected sqlite:///path")
        path = rest[1:]
        path = path.split("?", 1)[0]
        if not path or path == ":memory:":
            raise UsageError("an in-memory SQLite database can't be backed up")
        return Source("sqlite", path=Path(urllib.parse.unquote(path)).expanduser())
    if base in ("postgresql", "postgres"):
        return Source("postgres", pg=parse_pg_url(url))
    raise UsageError("unsupported database type (use sqlite or postgresql)")


def parse_pg_url(url: str) -> dict:
    """URL parts -> libpq environment values. Missing parts fall back to the
    PGHOST / PGPORT / PGUSER / PGPASSWORD / PGDATABASE already in the environment."""
    try:
        u = urllib.parse.urlsplit(url)
        port = u.port
    except ValueError as e:
        raise UsageError("invalid PostgreSQL URL") from e
    conn: dict[str, str] = {}
    if u.hostname:
        conn["PGHOST"] = urllib.parse.unquote(u.hostname)
    if port is not None:
        conn["PGPORT"] = str(port)
    if u.username:
        conn["PGUSER"] = urllib.parse.unquote(u.username)
    if u.password:
        conn["PGPASSWORD"] = urllib.parse.unquote(u.password)
    db = urllib.parse.unquote(u.path.lstrip("/"))
    if db:
        conn["PGDATABASE"] = db
    query = urllib.parse.parse_qs(u.query)
    for key, env in (("password", "PGPASSWORD"), ("user", "PGUSER"), ("sslmode", "PGSSLMODE"), ("host", "PGHOST"), ("port", "PGPORT")):
        if query.get(key):
            conn[env] = query[key][0]
    if any("\x00" in v for v in conn.values()):
        raise UsageError("invalid PostgreSQL connection parameter")
    return conn


def pg_env(conn: dict, base: dict | None = None) -> dict:
    env = dict(os.environ if base is None else base)
    env.update(conn)
    return env


def pg_effective(conn: dict) -> dict:
    """Connection values after libpq env fallback (for display and safety checks)."""
    env = pg_env(conn)
    user = env.get("PGUSER") or os.environ.get("USER") or ""
    return {
        "host": env.get("PGHOST") or "localhost",
        "port": env.get("PGPORT") or "5432",
        "user": user,
        "database": env.get("PGDATABASE") or user,
    }


def pg_display(conn: dict) -> str:
    """postgresql://user@host:port/db with no password, ever."""
    e = pg_effective(conn)
    return f"postgresql://{e['user']}@{e['host']}:{e['port']}/{e['database']}"


def resolve_source(args) -> Source:
    if getattr(args, "sqlite", None):
        return Source("sqlite", path=Path(args.sqlite).expanduser())
    url = getattr(args, "database_url", None)
    return parse_database_url(default_database_url() if url is None else url)


def pg_tool(name: str) -> str | None:
    return shutil.which(name)


def pg_dump_cmd(target: Path) -> list[str]:
    # -w: never prompt for a password (cron has no terminal); the database
    # name and credentials come from the libpq environment, not argv.
    return ["pg_dump", "-w", "-Fc", "-Z6", "-f", str(target)]


def pg_restore_list_cmd(dump: Path) -> list[str]:
    return ["pg_restore", "--list", str(dump)]


def pg_restore_into_cmd(dbname: str, dump: Path) -> list[str]:
    return ["pg_restore", "-w", "--no-owner", "--no-privileges", "-d", dbname, str(dump)]


def psql_cmd(sql: str, dbname: str | None = None) -> list[str]:
    cmd = ["psql", "-X", "-w", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-c", sql]
    if dbname:
        cmd += ["-d", dbname]
    return cmd


def restore_db_name(now: dt.datetime | None = None, pid: int | None = None) -> str:
    now = now or utcnow()
    pid = os.getpid() if pid is None else pid
    return f"{RESTORE_DB_PREFIX}{pid}_{now.strftime('%Y%m%d%H%M%S')}"


def check_restore_db_name(name: str, source_db: str) -> None:
    if not PG_IDENT.fullmatch(name):
        raise UsageError(f"restore test database name '{name}' must be letters, digits and _ (max 63)")
    if name == source_db:
        raise UsageError(f"refusing to restore into '{name}': that is the source database")
    if name in PG_RESERVED_DBS:
        raise UsageError(f"refusing to restore into the system database '{name}'")


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def quote_literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


PG_TABLES_SQL = (
    "SELECT table_name FROM information_schema.tables "
    "WHERE table_schema = 'public' AND table_type = 'BASE TABLE' ORDER BY 1"
)


def pg_counts_sql(tables: list[str]) -> str:
    parts = [f"SELECT {quote_literal(t)}, count(*) FROM public.{quote_ident(t)}" for t in tables]
    return " UNION ALL ".join(parts)


def run(cmd: list[str], env: dict | None = None, timeout: int = 6 * 3600) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, env=env, capture_output=True, timeout=timeout, check=False)


@contextlib.contextmanager
def pg_snapshot(env: dict):
    """Keep the exporting transaction open until pg_dump and both count queries finish."""
    cmd = ["psql", "-XwqAt", "-v", "ON_ERROR_STOP=1"]
    with subprocess.Popen(cmd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True) as proc:
        try:
            proc.stdin.write("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SELECT pg_export_snapshot();\n")
            proc.stdin.flush()
            if not select.select([proc.stdout], [], [], 60)[0]:
                raise SourceError("timed out exporting Postgres snapshot")
            snapshot = proc.stdout.readline().strip()
            if not re.fullmatch("[0-9A-Fa-f-]+", snapshot):
                raise BackupFailed("could not export Postgres snapshot")
            yield snapshot
        finally:
            proc.terminate()


def pg_table_counts(conn: dict, dbname: str | None = None, snapshot: str | None = None) -> dict[str, int]:
    env = pg_env(conn)
    prefix = ("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; "
              f"SET TRANSACTION SNAPSHOT {quote_literal(snapshot)}; ") if snapshot else ""
    r = run(psql_cmd(prefix + PG_TABLES_SQL, dbname), env)
    if r.returncode != 0:
        raise SourceError(f"could not list tables: {tail(r.stderr)}")
    tables = [ln.strip() for ln in r.stdout.decode().splitlines() if ln.strip()]
    if not tables:
        return {}
    r = run(psql_cmd(prefix + pg_counts_sql(tables), dbname), env)
    if r.returncode != 0:
        raise SourceError(f"could not count rows: {tail(r.stderr)}")
    counts: dict[str, int] = {}
    for ln in r.stdout.decode().splitlines():
        if "|" in ln:
            name, _, n = ln.rpartition("|")
            counts[name] = int(n)
    return counts


def pg_check_reachable(src: Source) -> None:
    if not pg_tool("psql"):
        raise UsageError("psql is not on PATH (install the PostgreSQL client tools)")
    try:
        r = run(psql_cmd("SELECT 1"), pg_env(src.pg), timeout=60)
    except subprocess.TimeoutExpired as e:
        raise SourceError("Postgres connection timed out") from e
    if r.returncode != 0:
        raise SourceError(f"can't reach Postgres at {pg_display(src.pg)}: {tail(r.stderr)}")


# --------------------------------------------------------------------------
# SQLite helpers

def sqlite_open_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def sqlite_tables(con: sqlite3.Connection) -> list[str]:
    rows = con.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT GLOB 'sqlite_*' ORDER BY name"
    ).fetchall()
    return [r[0] for r in rows]


def sqlite_counts(con: sqlite3.Connection) -> dict[str, int]:
    return {t: con.execute(f"SELECT count(*) FROM {quote_ident(t)}").fetchone()[0] for t in sqlite_tables(con)}


def sqlite_schema(con: sqlite3.Connection) -> list[str]:
    return [row[0] for row in con.execute(
        "SELECT sql FROM sqlite_master WHERE name NOT GLOB 'sqlite_*' AND sql IS NOT NULL ORDER BY type, name"
    )]


def sqlite_health(con: sqlite3.Connection) -> tuple[list[str], int]:
    integrity = [r[0] for r in con.execute("PRAGMA integrity_check").fetchall()]
    fk = len(con.execute("PRAGMA foreign_key_check").fetchall())
    return integrity, fk


# --------------------------------------------------------------------------
# backup files

def backend_dir(backup_dir: Path, backend: str) -> Path:
    return backup_dir / backend


def new_backup_path(backup_dir: Path, backend: str, now: dt.datetime | None = None) -> Path:
    now = now or utcnow()
    return backend_dir(backup_dir, backend) / f"pd-scanner-{backend}-{now.strftime(STAMP_FMT)}{DATA_SUFFIX[backend]}"


def parse_backup_name(name: str) -> tuple[str, dt.datetime] | None:
    for backend, pat in DATA_PATTERNS.items():
        m = pat.fullmatch(name)
        if m:
            try:
                t = dt.datetime.strptime(m.group(1), STAMP_FMT).replace(tzinfo=dt.timezone.utc)
            except ValueError:
                return None
            return backend, t
    return None


def detect_backend(path: Path) -> str:
    parsed = parse_backup_name(path.name)
    if parsed:
        return parsed[0]
    if path.name.endswith(".sqlite.gz"):
        return "sqlite"
    if path.name.endswith(".dump"):
        return "postgres"
    try:
        with open(path, "rb") as f:
            head = f.read(5)
    except OSError as e:
        raise UsageError(f"can't read {path}: {e}") from e
    if head.startswith(GZIP_MAGIC):
        return "sqlite"
    if head.startswith(PGDUMP_MAGIC):
        return "postgres"
    raise UsageError(f"can't tell what kind of backup {path.name} is (expected .sqlite.gz or .dump)")


def write_sidecars(data: Path, backend: str, manifest: dict) -> str:
    digest = sha256_file(data)
    manifest = dict(manifest, sha256=digest, size_bytes=data.stat().st_size, file=data.name)
    atomic_write_text(data.with_name(data.name + ".sha256"), f"{digest}  {data.name}\n")
    atomic_write_text(data.with_name(data.name + ".manifest.json"), json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return digest


def read_sidecar_sha(data: Path) -> str | None:
    side = data.with_name(data.name + ".sha256")
    if side.is_symlink() or not side.is_file():
        return None
    first = side.read_text(encoding="utf-8", errors="replace").split()
    return first[0].lower() if first else ""


def read_manifest(data: Path) -> dict | None:
    side = data.with_name(data.name + ".manifest.json")
    if side.is_symlink() or not side.is_file():
        return None
    try:
        m = json.loads(side.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"_unreadable": True}
    return m if isinstance(m, dict) else {"_unreadable": True}


def unique_target(backup_dir: Path, backend: str) -> Path:
    """Timestamped name; wait for the next second rather than overwrite."""
    for _ in range(30):
        target = new_backup_path(backup_dir, backend)
        if not any(os.path.lexists(str(target) + suffix) for suffix in ("", ".part", *SIDECAR_SUFFIXES)):
            return target
        time.sleep(0.25)
    raise BackupFailed(f"backup name {target.name} is still taken")


@contextlib.contextmanager
def run_lock(backup_dir: Path):
    """One run at a time per backup directory (cron + a manual run)."""
    import fcntl

    lock_path = backup_dir / ".backup_verify.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise BackupFailed(f"another backup_verify run holds {lock_path}") from e
        yield
    finally:
        os.close(fd)


# --------------------------------------------------------------------------
# backup

def backup_sqlite(src: Source, backup_dir: Path, log: Log) -> dict:
    path = src.path
    assert path is not None
    if not path.is_file():
        raise SourceError(f"SQLite database not found: {path}")
    target = unique_target(backup_dir, "sqlite")
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    log(f"backing up SQLite {path} -> {target}")
    with tempfile.TemporaryDirectory(prefix="pd-backup-", dir=target.parent) as tmp:
        part = Path(tmp) / part.name
        snap = Path(tmp) / "snapshot.sqlite"
        try:
            con = sqlite_open_ro(path)
            con.execute("SELECT count(*) FROM sqlite_master").fetchone()
        except sqlite3.Error as e:
            raise SourceError(f"can't open SQLite database {path}: {e}") from e
        try:
            dst = sqlite3.connect(snap)
            try:
                # Online, consistent copy; safe while the app writes (WAL or not).
                con.backup(dst)
                dst.execute("PRAGMA journal_mode=DELETE")  # self-contained file, no -wal
                integrity, fk = sqlite_health(dst)
                counts = sqlite_counts(dst)
                schema = sqlite_schema(dst)
                user_version = dst.execute("PRAGMA user_version").fetchone()[0]
                page_size = dst.execute("PRAGMA page_size").fetchone()[0]
            finally:
                dst.close()
        except sqlite3.Error as e:
            raise BackupFailed(f"SQLite backup failed: {e}") from e
        finally:
            con.close()
        if integrity != ["ok"]:
            raise BackupFailed(f"the live database fails integrity_check: {'; '.join(integrity[:5])}")
        with open(snap, "rb") as fin, open(part, "xb") as fout:
            with gzip.GzipFile(filename="", mode="wb", fileobj=fout, compresslevel=6, mtime=0) as gz:
                shutil.copyfileobj(fin, gz, 1024 * 1024)
            fout.flush()
            os.fsync(fout.fileno())
        raw_size = snap.stat().st_size
        os.replace(part, target)
    manifest = {
        "tool": TOOL,
        "format_version": FORMAT_VERSION,
        "backend": "sqlite",
        "created_at": iso(utcnow()),
        "source": src.describe(),
        "tables": counts,
        "schema_tables": sorted(counts),
        "schema": schema,
        "sqlite": {
            "integrity_check": "ok",
            "foreign_key_violations": fk,
            "user_version": user_version,
            "page_size": page_size,
            "uncompressed_bytes": raw_size,
        },
    }
    digest = write_sidecars(target, "sqlite", manifest)
    fsync_dir(target.parent)
    size = target.stat().st_size
    log(f"wrote {target.name} ({human_size(size)}, {len(counts)} tables, sha256 {digest[:12]}...)")
    return {"file": str(target), "backend": "sqlite", "sha256": digest, "size_bytes": size,
            "tables": counts, "foreign_key_violations": fk}


def backup_postgres(src: Source, backup_dir: Path, log: Log) -> dict:
    for tool in ("pg_dump", "psql"):
        if not pg_tool(tool):
            raise UsageError(f"{tool} is not on PATH (install the PostgreSQL client tools)")
    pg_check_reachable(src)
    target = unique_target(backup_dir, "postgres")
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    log(f"dumping {pg_display(src.pg)} -> {target}")
    with tempfile.TemporaryDirectory(prefix="pd-dump-", dir=target.parent) as tmp:
        part = Path(tmp) / part.name
        env = pg_env(src.pg)
        with pg_snapshot(env) as snapshot:
            counts = pg_table_counts(src.pg, snapshot=snapshot)
            r = run(pg_dump_cmd(part) + ["--snapshot", snapshot], env)
        if r.returncode != 0:
            raise BackupFailed(f"pg_dump failed: {log.scrub(tail(r.stderr))}")
        with open(part, "rb") as f:
            if f.read(5) != PGDUMP_MAGIC:
                raise BackupFailed("pg_dump did not write a custom-format dump")
            os.fsync(f.fileno())
        os.replace(part, target)
    version = run(["pg_dump", "--version"]).stdout.decode().strip()
    manifest = {
        "tool": TOOL,
        "format_version": FORMAT_VERSION,
        "backend": "postgres",
        "created_at": iso(utcnow()),
        "source": src.describe(),
        "tables": counts,
        "schema_tables": sorted(counts),
        "postgres": {"pg_dump_version": version, "counts_taken": "same snapshot as pg_dump"},
    }
    digest = write_sidecars(target, "postgres", manifest)
    fsync_dir(target.parent)
    size = target.stat().st_size
    log(f"wrote {target.name} ({human_size(size)}, {len(counts)} tables, sha256 {digest[:12]}...)")
    return {"file": str(target), "backend": "postgres", "sha256": digest, "size_bytes": size, "tables": counts}


# --------------------------------------------------------------------------
# verify

class Checks:
    def __init__(self):
        self.items: list[dict] = []

    def add(self, name: str, status: str, detail: str = "", **extra) -> None:
        self.items.append({"name": name, "status": status, "detail": detail, **extra})

    @property
    def failed(self) -> bool:
        return any(c["status"] == "failed" for c in self.items)

    def warnings(self) -> list[str]:
        return [f"{c['name']}: {c['detail']}" for c in self.items if c["status"] in ("warning", "skipped")]


def check_checksum(path: Path, manifest: dict | None, checks: Checks) -> None:
    actual = sha256_file(path)
    expected = read_sidecar_sha(path)
    if expected is None:
        checks.add("checksum", "failed", "no .sha256 file next to the backup", sha256=actual)
    elif expected != actual:
        checks.add("checksum", "failed", f"sha256 is {actual}, the .sha256 file says {expected}", sha256=actual)
    else:
        checks.add("checksum", "ok", "matches the .sha256 file", sha256=actual)
    if manifest and not manifest.get("_unreadable") and manifest.get("sha256") and manifest["sha256"] != actual:
        checks.add("manifest_checksum", "failed", "sha256 differs from the manifest")


def compare_counts(expected: dict, actual: dict, checks: Checks) -> list[dict]:
    mismatches = []
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    if missing:
        checks.add("schema", "failed", f"tables missing after restore: {', '.join(missing)}")
    elif extra:
        checks.add("schema", "failed", f"tables not in the manifest: {', '.join(extra)}")
    else:
        checks.add("schema", "ok", f"{len(actual)} tables, same as the manifest")
    for t in sorted(set(expected) & set(actual)):
        want, got = int(expected[t]), int(actual[t])
        if want == got:
            continue
        mismatches.append({"table": t, "manifest": want, "restored": got})
    if mismatches:
        detail = ", ".join(f"{m['table']} {m['manifest']}->{m['restored']}" for m in mismatches[:10])
        checks.add("row_counts", "failed", f"row counts differ: {detail}")
    else:
        checks.add("row_counts", "ok", f"all {len(set(expected) & set(actual))} tables match the manifest")
    return mismatches


def verify_sqlite(path: Path, manifest: dict | None, args, checks: Checks, log: Log) -> dict:
    result: dict = {"restore_tested": False}
    with tempfile.TemporaryDirectory(prefix="pd-restore-verify-") as tmp:
        restored = Path(tmp) / "restored.sqlite"
        try:
            with gzip.open(path, "rb") as gz, open(restored, "wb") as out:
                shutil.copyfileobj(gz, out, 1024 * 1024)
        except (OSError, EOFError, zlib.error) as e:
            checks.add("readable", "failed", f"gzip archive is damaged: {e}")
            return result
        with open(restored, "rb") as f:
            header = f.read(16)
        if header != SQLITE_MAGIC:
            checks.add("readable", "failed", "decompressed file is not an SQLite database")
            return result
        checks.add("readable", "ok", f"gzip ok, SQLite header ok ({human_size(restored.stat().st_size)})")
        if args.no_restore_test:
            checks.add("restore_test", "skipped", "--no-restore-test given")
            return result
        log(f"restore test: opening a copy in {tmp}")
        try:
            con = sqlite3.connect(restored)
            try:
                integrity, fk = sqlite_health(con)
                counts = sqlite_counts(con)
                if manifest and manifest.get("schema") != sqlite_schema(con):
                    checks.add("schema_sql", "failed", "schema definitions differ from manifest")
            finally:
                con.close()
        except sqlite3.Error as e:
            checks.add("restore_test", "failed", f"restored database can't be read: {log.scrub(str(e))}")
            return result
    result["restore_tested"] = True
    result["tables"] = counts
    if integrity == ["ok"]:
        checks.add("integrity_check", "ok", "PRAGMA integrity_check: ok")
    else:
        checks.add("integrity_check", "failed", "; ".join(integrity[:5]))
    checks.add("foreign_key_check", "failed" if fk else "ok",
               f"{fk} foreign key violation(s)" if fk else "no foreign key violations")
    require_tables(counts, args.require_tables or [], checks)
    if manifest and not manifest.get("_unreadable") and isinstance(manifest.get("tables"), dict):
        result["mismatches"] = compare_counts(manifest["tables"], counts, checks)
    else:
        checks.add("row_counts", "warning", "no manifest; row counts not compared")
    return result


def require_tables(tables, required: list[str], checks: Checks) -> None:
    if not required:
        return
    missing = [t for t in required if t not in tables]
    if missing:
        checks.add("required_tables", "failed", f"missing: {', '.join(missing)}")
    else:
        checks.add("required_tables", "ok", ", ".join(required))


def ignored_restore_settings(stderr: bytes) -> int:
    """Accept only complete PG17 timeout diagnostics and their matching total."""
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    count = len(lines) // 2
    if not count or lines[-1] != f"pg_restore: warning: errors ignored on restore: {count}".encode():
        return 0
    pair = [
        b'pg_restore: error: could not execute query: ERROR:  '
        b'unrecognized configuration parameter "transaction_timeout"',
        b"Command was: SET transaction_timeout = 0;",
    ]
    return count if lines[:-1] == pair * count else 0


def verify_postgres(path: Path, manifest: dict | None, args, checks: Checks, log: Log, src: Source | None) -> dict:
    result: dict = {"restore_tested": False}
    with open(path, "rb") as f:
        if f.read(5) != PGDUMP_MAGIC:
            checks.add("readable", "failed", "not a pg_dump custom-format file")
            return result
    required = list(PG_REQUIRED_TABLES) + (args.require_tables or [])
    if not pg_tool("pg_restore"):
        checks.add("readable", "skipped", "pg_restore is not on PATH; dump contents not checked")
        checks.add("restore_test", "skipped", "PostgreSQL client tools not installed")
        return result
    r = run(pg_restore_list_cmd(path))
    if r.returncode != 0:
        checks.add("readable", "failed", f"pg_restore --list failed: {log.scrub(tail(r.stderr))}")
        return result
    listing = r.stdout.decode("utf-8", "replace")
    data_tables = set(re.findall(r"TABLE DATA public (\S+) ", listing))
    checks.add("readable", "ok", f"pg_restore --list ok ({len(data_tables)} tables with data)")
    missing = [t for t in required if t not in data_tables]
    if missing:
        checks.add("required_tables", "failed", f"no TABLE DATA for: {', '.join(missing)}")
    elif required:
        checks.add("required_tables", "ok", ", ".join(required))

    if checks.failed:
        return result
    wanted = bool(args.restore_test_db or args.pg_restore_test)
    if args.no_restore_test or not wanted:
        why = "--no-restore-test given" if args.no_restore_test else \
            "not requested (add --pg-restore-test or --restore-test-db NAME)"
        checks.add("restore_test", "skipped", why)
        return result
    absent = [t for t in ("createdb", "dropdb", "psql") if not pg_tool(t)]
    if absent:
        checks.add("restore_test", "skipped", f"not installed: {', '.join(absent)}")
        return result
    conn = src.pg if src and src.kind == "postgres" else {}
    source_db = pg_effective(conn)["database"]
    name = args.restore_test_db or restore_db_name()
    check_restore_db_name(name, source_db)
    env = pg_env(conn)
    created = False
    log(f"restore test: into throwaway database {name}")
    try:
        r = run(["createdb", "-w", name], env, timeout=600)
        if r.returncode != 0:
            checks.add("restore_test", "failed", f"createdb {name}: {log.scrub(tail(r.stderr))}")
            return result
        created = True
        r = run(pg_restore_into_cmd(name, path), env)
        ignored = ignored_restore_settings(r.stderr) if r.returncode == 1 else 0
        if r.returncode != 0 and not ignored:
            checks.add("restore_test", "failed", f"pg_restore: {log.scrub(tail(r.stderr))}")
            return result
        try:
            counts = pg_table_counts(conn, name)
        except SourceError as e:
            checks.add("restore_test", "failed", f"restored database can't be read: {log.scrub(str(e))}")
            return result
        result["restore_tested"] = True
        result["restore_db"] = name
        result["tables"] = counts
        if ignored:
            checks.add("restore_test", "warning", f"restored with {ignored} ignored version-skew "
                       "setting(s) (pg_restore newer than server)")
        else:
            checks.add("restore_test", "ok", f"restored into {name}, {len(counts)} tables")
        if manifest and not manifest.get("_unreadable") and isinstance(manifest.get("tables"), dict):
            result["mismatches"] = compare_counts(manifest["tables"], counts, checks)
        else:
            checks.add("row_counts", "warning", "no manifest; row counts not compared")
    finally:
        if created:
            d = run(["dropdb", "-w", "--if-exists", name], env, timeout=600)
            if d.returncode != 0:
                checks.add("cleanup", "failed", f"could not drop {name}: {log.scrub(tail(d.stderr))}")
    return result


def verify_file(path: Path, args, log: Log, src: Source | None = None) -> dict:
    if path.is_symlink() or not path.is_file():
        raise UsageError(f"backup file not found (or not a regular file): {path}")
    backend = detect_backend(path)
    log(f"verifying {path}")
    checks = Checks()
    manifest = read_manifest(path)
    tables = (manifest or {}).get("tables")
    if (not manifest or manifest.get("backend") != backend
            or not manifest.get("created_at") or not manifest.get("sha256")
            or manifest.get("size_bytes") != path.stat().st_size
            or not isinstance(tables, dict) or manifest.get("schema_tables") != sorted(tables)
            or any(type(n) is not int or n < 0 for n in tables.values())):
        checks.add("manifest", "failed", "missing, invalid or inconsistent manifest")
        manifest = None
    else:
        checks.add("manifest", "ok", f"created {manifest['created_at']}")
    check_checksum(path, manifest, checks)
    if backend == "sqlite":
        extra = verify_sqlite(path, manifest, args, checks, log)
    else:
        extra = verify_postgres(path, manifest, args, checks, log, src)
    status = "failed" if checks.failed else "ok"
    for c in checks.items:
        if c["status"] != "ok":
            log(f"  {c['name']}: {c['status'].upper()} {c['detail']}")
    log(f"verify {status}: {path.name}")
    return {"file": str(path), "backend": backend, "status": status, "checks": checks.items,
            "warnings": checks.warnings(), **extra}


# --------------------------------------------------------------------------
# retention

def scan_sets(backup_dir: Path, backend: str) -> tuple[list[dict], list[str]]:
    """Own backup sets in <backup_dir>/<backend>, newest first. Never follows symlinks."""
    d = backend_dir(backup_dir, backend)
    notes: list[str] = []
    if d.is_symlink():
        notes.append(f"{d} is a symlink; not touched")
        return [], notes
    if not d.is_dir():
        return [], notes
    sets = []
    with os.scandir(d) as it:
        for entry in it:
            parsed = parse_backup_name(entry.name)
            if not parsed or parsed[0] != backend:
                continue
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                notes.append(f"{entry.name} is not a regular file; not touched")
                continue
            files = [entry.name]
            for suf in SIDECAR_SUFFIXES:
                side = d / (entry.name + suf)
                if not side.is_symlink() and side.is_file():
                    files.append(side.name)
            st = entry.stat(follow_symlinks=False)
            sets.append({"backend": backend, "dir": d, "name": entry.name, "created": parsed[1],
                         "files": files, "size_bytes": st.st_size})
    sets.sort(key=lambda s: (s["created"], s["name"]), reverse=True)
    return sets, notes


def plan_retention(sets: list[dict], keep_days: int, keep_count: int, now: dt.datetime,
                   pending_newest: bool = False) -> tuple[list[dict], list[dict]]:
    """(keep, delete). A set is deleted only when it is beyond the newest
    keep_count AND older than keep_days. The newest backup is always kept."""
    slots = max(keep_count, 1) - (1 if pending_newest else 0)
    cutoff = now - dt.timedelta(days=keep_days)
    keep, delete = [], []
    for i, s in enumerate(sets):
        newest = i == 0 and not pending_newest
        if newest or i < slots or s["created"] >= cutoff:
            keep.append(s)
        else:
            delete.append(s)
    return keep, delete


def protected_paths(src: Source | None) -> set[str]:
    out = set()
    if src and src.kind == "sqlite" and src.path:
        for suffix in ("", "-wal", "-shm", "-journal"):
            with contextlib.suppress(OSError):
                out.add(os.path.realpath(str(src.path) + suffix))
    return out


def prune(backup_dir: Path, args, log: Log, src: Source | None, dry_run: bool,
          pending_newest: bool = False, now: dt.datetime | None = None) -> dict:
    now = now or utcnow()
    root = os.path.realpath(backup_dir)
    protect = protected_paths(src)
    result: dict = {"keep_days": args.keep_days, "keep_count": args.keep_count, "dry_run": dry_run,
                    "deleted": [], "kept": [], "notes": [], "errors": []}
    for backend in DATA_PATTERNS:
        sets, notes = scan_sets(backup_dir, backend)
        result["notes"] += notes
        keep, delete = plan_retention(sets, args.keep_days, args.keep_count, now, pending_newest)
        result["kept"] += [s["name"] for s in keep]
        for s in delete:
            for name in s["files"]:
                p = s["dir"] / name
                real = os.path.realpath(p)
                # Belt and braces: inside the backup dir, a regular file, not the live DB.
                if (os.path.dirname(real) != os.path.join(root, backend) or real in protect
                        or p.is_symlink() or not p.is_file()):
                    result["notes"].append(f"{name}: skipped (outside backup dir, symlink or live DB)")
                    continue
                if dry_run:
                    result["deleted"].append(str(p))
                    continue
                try:
                    p.unlink()
                    result["deleted"].append(str(p))
                except OSError as e:
                    result["errors"].append(f"{name}: {e}")
            log(f"{'would prune' if dry_run else 'pruned'} {s['name']} ({human_age((now - s['created']).total_seconds())} old)")
    if not result["deleted"]:
        log("retention: nothing to prune")
    return result


# --------------------------------------------------------------------------
# commands

def check_retention_args(args) -> None:
    if args.keep_days > (utcnow().date() - dt.date.min).days:
        raise UsageError("--keep-days exceeds the calendar range")
    if args.keep_days < 0 or args.keep_count < 0:
        raise UsageError("--keep-days and --keep-count must be 0 or more")


def cmd_backup(args, log: Log, summary: dict, do_prune: bool = False) -> int:
    src = resolve_source(args)
    summary["source"] = src.describe()
    if src.kind == "postgres" and src.pg.get("PGPASSWORD"):
        log.secrets.append(src.pg["PGPASSWORD"])
    backup_dir = Path(args.backup_dir)
    check_retention_args(args)

    if args.dry_run:
        return dry_run_backup(src, backup_dir, args, log, summary, do_prune)

    if src.kind == "sqlite" and not (src.path and src.path.is_file()):
        raise SourceError(f"SQLite database not found: {src.path}")
    if (backup_dir / src.kind).is_symlink():
        raise UsageError("backend directory must not be a symlink")
    backup_dir.mkdir(parents=True, exist_ok=True)
    with run_lock(backup_dir):
        if src.kind == "sqlite":
            info = backup_sqlite(src, backup_dir, log)
        else:
            info = backup_postgres(src, backup_dir, log)
        summary["backup"] = info
        if args.no_verify:
            summary["verify"] = {"status": "skipped", "detail": "--no-verify given"}
            ok = True
        else:
            v = verify_file(Path(info["file"]), args, log, src)
            summary["verify"] = v
            ok = v["status"] == "ok"
        if do_prune:
            if ok:
                summary["prune"] = prune(backup_dir, args, log, src, dry_run=False)
                if summary["prune"]["errors"]:
                    ok = False
                    summary["warnings"].append("some old backups could not be deleted")
            else:
                summary["prune"] = {"skipped": True, "reason": "verification failed; old backups kept"}
                log("retention skipped: the new backup failed verification, old backups kept")
    return EXIT_OK if ok else EXIT_FAILED


def dry_run_backup(src: Source, backup_dir: Path, args, log: Log, summary: dict, do_prune: bool) -> int:
    target = new_backup_path(backup_dir, src.kind)
    plan: dict = {"target": str(target), "sidecars": [str(target) + s for s in SIDECAR_SUFFIXES]}
    if src.kind == "sqlite":
        exists = bool(src.path and src.path.is_file())
        plan["source_exists"] = exists
        plan["method"] = "sqlite3 online backup (Connection.backup), then gzip"
        verify_plan = ["sha256 vs .sha256", "gzip + SQLite header", "restore copy into a temp dir",
                       "PRAGMA integrity_check", "PRAGMA foreign_key_check", "tables and row counts vs manifest"]
    else:
        tools = {t: bool(pg_tool(t)) for t in ("pg_dump", "pg_restore", "psql", "createdb", "dropdb")}
        plan["tools"] = tools
        plan["method"] = "pg_dump -Fc (connection from the libpq environment; not contacted in dry-run)"
        verify_plan = ["sha256 vs .sha256", "pg_restore --list", f"TABLE DATA for {', '.join(PG_REQUIRED_TABLES)}"]
        if args.pg_restore_test or args.restore_test_db:
            verify_plan.append(f"restore into {args.restore_test_db or RESTORE_DB_PREFIX + '<pid>_<ts>'}, "
                               "compare row counts, drop it")
        exists = True
    if args.no_verify:
        verify_plan = []
    elif args.no_restore_test:
        verify_plan = [v for v in verify_plan if "restore" not in v or "--list" in v]
    plan["verify"] = verify_plan
    keep_days, keep_count = args.keep_days, args.keep_count
    sets, notes = scan_sets(backup_dir, src.kind)
    keep, delete = plan_retention(sets, keep_days, keep_count, utcnow(), pending_newest=True)
    plan["retention"] = {
        "applied_by": "nightly" if do_prune else "prune / nightly (not by backup)",
        "keep_days": keep_days, "keep_count": keep_count,
        "existing_backups": len(sets), "would_keep": [s["name"] for s in keep],
        "would_delete": [s["name"] for s in delete], "notes": notes,
    }
    summary["plan"] = plan
    log(f"DRY RUN: nothing will be written")
    log(f"source: {json.dumps(src.describe())}" + ("" if exists else " (NOT FOUND)"))
    log(f"would write: {target} (+ .sha256, .manifest.json)")
    log(f"would verify: {'; '.join(verify_plan) or 'nothing (--no-verify)'}")
    log(f"retention ({plan['retention']['applied_by']}): keep {keep_count} newest / {keep_days} days; "
        f"{len(sets)} existing, would delete {len(delete)}")
    for s in delete:
        log(f"  would prune {s['name']}")
    if not exists:
        raise SourceError(f"SQLite database not found: {src.path}")
    return EXIT_OK


def cmd_verify(args, log: Log, summary: dict) -> int:
    src = resolve_source(args)
    if src and src.kind == "postgres" and src.pg.get("PGPASSWORD"):
        log.secrets.append(src.pg["PGPASSWORD"])
    v = verify_file(Path(args.file), args, log, src)
    summary["verify"] = v
    return EXIT_OK if v["status"] == "ok" else EXIT_FAILED


def cmd_prune(args, log: Log, summary: dict) -> int:
    check_retention_args(args)
    backup_dir = Path(args.backup_dir)
    src = resolve_source(args)
    if not backup_dir.is_dir():
        summary["prune"] = {"deleted": [], "kept": [], "notes": [f"{backup_dir} does not exist"], "errors": []}
        log(f"{backup_dir} does not exist; nothing to prune")
        return EXIT_OK
    if args.dry_run:
        summary["prune"] = prune(backup_dir, args, log, src, dry_run=True)
    else:
        with run_lock(backup_dir):
            summary["prune"] = prune(backup_dir, args, log, src, dry_run=False)
    return EXIT_FAILED if summary["prune"]["errors"] else EXIT_OK


def cmd_list(args, log: Log, summary: dict) -> int:
    backup_dir = Path(args.backup_dir)
    now = utcnow()
    rows = []
    for backend in DATA_PATTERNS:
        sets, _ = scan_sets(backup_dir, backend)
        for s in sets:
            p = s["dir"] / s["name"]
            expected = read_sidecar_sha(p)
            if expected is None:
                status = "missing"
            else:
                status = "ok" if sha256_file(p) == expected else "MISMATCH"
            rows.append({"file": str(p), "backend": backend, "created_at": iso(s["created"]),
                         "age_s": int((now - s["created"]).total_seconds()), "size_bytes": s["size_bytes"],
                         "checksum": status, "manifest": (s["name"] + ".manifest.json") in s["files"]})
    summary["backups"] = rows
    return EXIT_OK


def human_summary(summary: dict) -> str:
    cmd = summary["command"]
    lines = []
    if summary.get("error"):
        lines.append(f"ERROR: {summary['error']}")
    if "plan" in summary:
        p = summary["plan"]
        lines.append(f"dry run: would write {p['target']}")
        r = p["retention"]
        lines.append(f"retention: {len(r['would_delete'])} of {r['existing_backups']} existing backup(s) would be pruned")
    if "backup" in summary:
        b = summary["backup"]
        lines.append(f"backup: {b['file']} ({human_size(b['size_bytes'])}, sha256 {b['sha256']})")
    if "verify" in summary and summary["verify"].get("checks"):
        v = summary["verify"]
        lines.append(f"verify: {v['status'].upper()} ({'restore tested' if v.get('restore_tested') else 'no restore test'})")
        for c in v["checks"]:
            lines.append(f"  {c['status']:<8} {c['name']}: {c['detail']}")
    if "prune" in summary:
        pr = summary["prune"]
        if pr.get("skipped"):
            lines.append(f"prune: skipped ({pr['reason']})")
        else:
            verb = "would delete" if pr.get("dry_run") else "deleted"
            lines.append(f"prune: {verb} {len(pr['deleted'])} file(s), kept {len(pr['kept'])} backup(s)")
            lines += [f"  {verb} {d}" for d in pr["deleted"]]
    if cmd == "list":
        rows = summary.get("backups", [])
        if not rows:
            lines.append(f"no backups in {summary['backup_dir']}")
        for r in rows:
            lines.append(f"{r['created_at']}  {human_age(r['age_s']):>7}  {human_size(r['size_bytes']):>9}  "
                         f"checksum {r['checksum']:<8} {r['file']}")
    lines.append(f"status: {summary['status']} (exit {summary['exit_code']})")
    return "\n".join(lines)


def append_log(backup_dir: Path, summary: dict) -> None:
    line = {k: summary.get(k) for k in ("started_at", "finished_at", "command", "status", "exit_code",
                                        "duration_s", "source", "error")}
    if "backup" in summary:
        b = summary["backup"]
        line["backup"] = {k: b.get(k) for k in ("file", "sha256", "size_bytes")}
    if "verify" in summary:
        v = summary["verify"]
        line["verify"] = {"file": v.get("file"), "status": v.get("status"), "restore_tested": v.get("restore_tested"),
                          "failed_checks": [c["name"] for c in v.get("checks", []) if c["status"] == "failed"]}
    if "prune" in summary:
        line["prune"] = {"deleted": len(summary["prune"].get("deleted", [])),
                         "skipped": summary["prune"].get("skipped", False)}
    fd = os.open(backup_dir / "backup_verify.log", os.O_APPEND | os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(line, sort_keys=True) + "\n")


# --------------------------------------------------------------------------
# CLI

class Parser(argparse.ArgumentParser):
    def error(self, message):  # argparse's own exit code is already 2; keep the JSON contract
        self.print_usage(sys.stderr)
        raise UsageError("invalid arguments, see --help")


def table_list(text: str) -> list[str]:
    return [t.strip() for t in text.split(",") if t.strip()]


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    g = common.add_argument_group("common options")
    g.add_argument("--backup-dir", default=os.environ.get("SCANNER_BACKUP_DIR") or str(REPO / "backups"),
                   help="where backups live (env SCANNER_BACKUP_DIR; default <repo>/backups). "
                        "Files go in <dir>/sqlite and <dir>/postgres")
    g.add_argument("--database-url", help="source database (default: env SCANNER_DATABASE_URL, "
                                          "else sqlite:///<repo>/data/scanner.db). postgresql:/// = libpq env")
    g.add_argument("--sqlite", metavar="PATH", help="source SQLite file (overrides --database-url)")
    g.add_argument("--json", action="store_true", help="print one JSON summary on stdout")
    g.add_argument("--no-log", action="store_true", help="don't append to <backup_dir>/backup_verify.log")
    g.add_argument("--quiet", "-q", action="store_true", help="no progress lines on stderr")

    ret = argparse.ArgumentParser(add_help=False)
    r = ret.add_argument_group("retention")
    r.add_argument("--keep-days", type=int, default=14, help="keep every backup younger than this (default 14)")
    r.add_argument("--keep-count", type=int, default=14, help="always keep at least the newest N (default 14)")

    ver = argparse.ArgumentParser(add_help=False)
    v = ver.add_argument_group("verification")
    v.add_argument("--no-restore-test", action="store_true", help="skip the restore test (checksum and readability only)")
    v.add_argument("--pg-restore-test", action="store_true",
                   help="Postgres: restore into a throwaway database and compare row counts")
    v.add_argument("--restore-test-db", metavar="NAME",
                   help=f"Postgres: name of the throwaway database (default {RESTORE_DB_PREFIX}<pid>_<ts>); "
                        "implies --pg-restore-test; never the source database")
    v.add_argument("--require-tables", type=table_list, default=None, metavar="T1,T2",
                   help=f"tables that must be in the backup (default for Postgres: {','.join(PG_REQUIRED_TABLES)}; "
                        "SQLite: none)")

    p = Parser(prog="backup_verify.py", description=__doc__.split("\n\n")[0],
               epilog="Exit codes: 0 ok, 1 backup/verification failed, 2 usage/config error, "
                      "3 source database missing or unreachable. See ops/README.md.")
    sub = p.add_subparsers(dest="command", required=True, parser_class=Parser)
    b = sub.add_parser("backup", parents=[common, ret, ver], help="take a backup, then verify it")
    b.add_argument("--dry-run", action="store_true", help="show the plan; create nothing")
    b.add_argument("--no-verify", action="store_true", help="skip verification")
    n = sub.add_parser("nightly", parents=[common, ret, ver], help="backup + verify + prune (for cron/systemd)")
    n.add_argument("--dry-run", action="store_true", help="show the plan; create or delete nothing")
    n.set_defaults(no_verify=False)
    vf = sub.add_parser("verify", parents=[common, ver], help="verify an existing backup file")
    vf.add_argument("file", help="a .sqlite.gz or .dump backup")
    pr = sub.add_parser("prune", parents=[common, ret], help="apply retention only")
    pr.add_argument("--dry-run", action="store_true", help="list what would be deleted; delete nothing")
    sub.add_parser("list", parents=[common], help="list backups with size, age and checksum status")
    return p


def main(argv: list[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except UsageError as e:
        error = {"status": "error", "exit_code": EXIT_USAGE, "error": str(e)}
        print(json.dumps(error) if "--json" in (sys.argv if argv is None else argv) else str(e))
        return EXIT_USAGE
    log = Log(quiet=args.quiet)
    started = utcnow()
    summary: dict = {"tool": TOOL, "version": FORMAT_VERSION, "command": args.command,
                     "started_at": iso(started), "dry_run": bool(getattr(args, "dry_run", False)),
                     "backup_dir": str(Path(args.backup_dir)), "warnings": []}
    root = Path(args.backup_dir)
    unsafe_root = any(p.is_symlink() for p in (*reversed(root.parents), root))
    try:
        if getattr(args, "no_restore_test", False) and (
                args.command == "nightly" or args.pg_restore_test or args.restore_test_db):
            raise UsageError("--no-restore-test conflicts with nightly or a requested restore")
        if unsafe_root:
            raise UsageError("backup directory must not traverse symlinks")
        if args.command == "backup":
            code = cmd_backup(args, log, summary)
        elif args.command == "nightly":
            code = cmd_backup(args, log, summary, do_prune=True)
        elif args.command == "verify":
            code = cmd_verify(args, log, summary)
        elif args.command == "prune":
            code = cmd_prune(args, log, summary)
        else:
            code = cmd_list(args, log, summary)
    except UsageError as e:
        code, summary["error"] = EXIT_USAGE, log.scrub(str(e))
    except SourceError as e:
        code, summary["error"] = EXIT_SOURCE, log.scrub(str(e))
    except BackupFailed as e:
        code, summary["error"] = EXIT_FAILED, log.scrub(str(e))
    except (OSError, sqlite3.Error, subprocess.SubprocessError) as e:
        code, summary["error"] = EXIT_FAILED, log.scrub(f"{type(e).__name__}: {e}")
    if summary.get("error"):
        log(f"ERROR: {summary['error']}")
    finished = utcnow()
    summary.update(finished_at=iso(finished), duration_s=round((finished - started).total_seconds(), 3),
                   exit_code=code, status="ok" if code == EXIT_OK else ("error" if code in (EXIT_USAGE, EXIT_SOURCE) else "failed"))
    if "verify" in summary and summary["verify"].get("warnings"):
        summary["warnings"] += summary["verify"]["warnings"]

    backup_dir = Path(args.backup_dir)
    if (not args.no_log and not summary["dry_run"] and not unsafe_root):
        with contextlib.suppress(OSError):
            backup_dir.mkdir(parents=True, exist_ok=True)
            append_log(backup_dir, summary)

    out = json.dumps(summary, indent=2, sort_keys=True, default=str) if args.json else human_summary(summary)
    print(out, flush=True)
    return code


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
