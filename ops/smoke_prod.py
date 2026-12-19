#!/usr/bin/env python3
"""Read-only post-deploy checks for pd-scanner. Set SCANNER_API_TOKEN first.

    ops/smoke_prod.py --sqlite scanner.db --backup-dir backups
    ops/smoke_prod.py --base-url https://example.org/scanner --skip-backup --json

Only GET requests and a local backup plan. No redirects or response bodies in
errors. Output is a human summary or one JSON document on stdout.
Exit codes: 0 passed (skips allowed), 1 check failed, 2 usage error.
"""
import argparse
import http.client
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlsplit


HERE = Path(__file__).resolve().parent


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse can repeat arbitrary arguments, including credentials.
        self.print_usage(sys.stderr)
        self.exit(2, "Invalid arguments. See --help.\n")


def options():
    parser = Parser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                    allow_abbrev=False)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--prefix", help="Force the API path, e.g. /scanner or /")
    parser.add_argument("--token", default=os.getenv("SCANNER_API_TOKEN"))
    parser.add_argument("--timeout", type=float, default=15, help="Seconds per check")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--expect-sha", help="Expected commit prefix when stamped")
    parser.add_argument("--backup-dir", default=os.getenv("SCANNER_BACKUP_DIR") or str(HERE.parent / "backups"))
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--database-url")
    source.add_argument("--sqlite")
    parser.add_argument("--skip-backup", action="store_true")
    args = parser.parse_args()
    try:
        url = urlsplit(args.base_url)
        if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                or url.query or url.fragment or url.port == 0 or not 0 < args.timeout < math.inf):
            parser.error("Invalid URL or timeout")
    except ValueError:
        parser.error("Invalid URL")
    return args, url


def fetch(url, path, timeout, token):
    # Direct connections keep the bearer on the requested origin.
    client = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    conn = client(url.hostname, url.port, timeout=timeout)
    try:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        conn.request("GET", path, headers=headers)
        response = conn.getresponse()
        try:
            return response.status, json.loads(response.read()), True
        except ValueError:
            return response.status, None, False
    finally:
        conn.close()


def build_sha(data):
    for key in ("commit", "sha", "build_sha", "git_sha", "build"):
        value = data.get(key)
        if isinstance(value, str) and re.fullmatch("[0-9a-fA-F]+", value):
            return value
    for value in data.values():
        if isinstance(value, dict):
            sha = build_sha(value)
            if sha:
                return sha


def inspect(name, status, data, valid, expected):
    if status != 200:
        return {"error": "HTTP 401, token required" if status == 401 else f"HTTP {status}"}
    if not valid or not isinstance(data, dict):
        return {"error": "Expected a JSON object"}
    result = {}
    if name in ("health", "system"):
        result["status"] = data.get("status")
        sha = build_sha(data)
        if sha:
            result["sha"] = sha
            if expected and not sha.lower().startswith(expected.lower()):
                result["error"] = "Unexpected build SHA"
        if name == "health":
            if not (data.get("ok") is True or ("ok" not in data and data.get("status") in ("ok", "degraded"))):
                result["error"] = "Health check failed"
        elif "status" not in data or "sled" not in data:
            result["error"] = "Expected status and sled"
        else:
            sled = data["sled"]
            if isinstance(sled, dict):
                sled = {k: sled[k] for k in ("enabled", "status", "problem", "last_ok_at", "open_count", "failing_states") if k in sled}
            result["sled"] = sled
    else:
        items = data.get("items")
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            return {"error": "Expected an items list of objects"}
        if name == "fast_win":
            if "total" not in data:
                return {"error": "Missing total"}
            result["total"] = data["total"]
        else:
            result["sampled"] = len(items)
            result["erate_count"] = sum(item.get("source") == "erate" for item in items)
    return result


def snapshot(root):
    if not root.exists():
        return None
    listing = {}
    for entry in root.iterdir():
        stat = entry.lstat()
        listing[entry] = (stat.st_size, stat.st_mtime_ns)
        if not entry.is_symlink() and entry.is_dir():
            listing.update(snapshot(entry))
    return listing


def backup(args):
    root = Path(args.backup_dir)
    command = [sys.executable, str(HERE / "backup_verify.py"), "nightly", "--dry-run", "--json",
               "--backup-dir", str(root)]
    if args.sqlite:
        command.extend(["--sqlite", args.sqlite])
    if args.database_url:
        command.extend(["--database-url", args.database_url])
    before = snapshot(root)
    run = subprocess.run(command, capture_output=True, timeout=args.timeout)
    if snapshot(root) != before:
        return {"error": "Backup directory changed during dry run"}
    if run.returncode == 3:
        return {"error": "Source missing. Use --skip-backup or specify --sqlite/--database-url"}
    if run.returncode:
        return {"error": f"backup_verify exited {run.returncode}"}
    return {"directory_unchanged": True}


def main():
    args, url = options()
    prefix = url.path.rstrip("/")
    if args.prefix is not None:
        prefix = ("/" + args.prefix.strip("/")).rstrip("/")
    checks = {}
    paths = {"health": "/health", "system": "/system", "fast_win": "/opportunities?fast_win=1",
             "erate": "/opportunities?limit=200&open_only=false"}
    for name, path in paths.items():
        try:
            response = fetch(url, prefix + path, args.timeout, None if name == "health" else args.token)
            if (name == "health" and args.prefix is None and not prefix.endswith("/scanner")
                    and (response[0] == 404 or not response[2])):
                prefix += "/scanner"
                response = fetch(url, prefix + path, args.timeout, None)
            checks[name] = inspect(name, *response, args.expect_sha)
        except (OSError, http.client.HTTPException, ValueError, OverflowError, RecursionError) as exc:
            checks[name] = {"error": type(exc).__name__}
    try:
        checks["backup"] = {"result": "SKIPPED"} if args.skip_backup else backup(args)
    except (OSError, subprocess.SubprocessError, ValueError, OverflowError, RecursionError) as exc:
        checks["backup"] = {"error": type(exc).__name__}

    for check in checks.values():
        check.setdefault("result", "FAIL" if "error" in check else "PASS")
    ok = all("error" not in check for check in checks.values())
    report = {"ok": ok, "prefix": prefix, "checks": checks}
    # Redact before JSON escaping, including values echoed in successful responses.
    def clean(value):
        if isinstance(value, dict):
            return {clean(k): clean(v) for k, v in value.items()}
        if isinstance(value, list):
            return [clean(v) for v in value]
        if isinstance(value, str) and args.token:
            return value.replace("Bearer " + args.token, "[redacted]").replace(args.token, "[redacted]")
        return value

    report = clean(report)
    if args.json:
        print(json.dumps(report))
    else:
        for name, check in report["checks"].items():
            details = " ".join(f"{k}={json.dumps(v)}" for k, v in check.items() if k != "result")
            print(check["result"], name, details)
    return int(not ok)


if __name__ == "__main__":
    sys.exit(main())
