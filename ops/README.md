# Nightly backups and restore checks

Use `backup_verify.py` alongside the existing Postgres sidecar in
`ops/backup.sh`. Keep the sidecar and its off-site backup schedule running.
This separate tool creates local SQLite or Postgres archives, checks them,
and manages its own retention. Use a dedicated, private backup directory on
durable storage per source database. Copy complete sets off the machine.

Run from the repository root on Linux with Python 3.12. The script uses only
the standard library. Postgres also needs compatible client programs on PATH.
Run as an account that can read the database and write backups.

## Commands

```sh
export SCANNER_BACKUP_DIR=/srv/pd-backups
python3 ops/backup_verify.py nightly --sqlite data/scanner.db --dry-run
python3 ops/backup_verify.py backup --sqlite data/scanner.db
python3 ops/backup_verify.py list --json
python3 ops/backup_verify.py verify /srv/pd-backups/sqlite/pd-scanner-sqlite-20261218T020000Z.sqlite.gz
python3 ops/backup_verify.py prune --keep-days 30 --keep-count 14 --dry-run
python3 ops/backup_verify.py nightly --keep-days 30 --keep-count 14 --json
```

Replace the example archive path with one from `list`. Options follow the
subcommand. `--backup-dir` overrides `SCANNER_BACKUP_DIR` (default
`<repo>/backups`). Source precedence is `--sqlite PATH`, `--database-url`,
`SCANNER_DATABASE_URL`, then `<repo>/data/scanner.db`. SQLite URLs use
`sqlite:///relative.db` or `sqlite:////absolute/path.db`. Supply the same
source to standalone prune so it can protect the live SQLite file.

For Postgres, supply connection settings through a private environment file
or libpq variables and a password file. Keep passwords out of command lines.
The script does not load .env automatically.

```sh
# With PGHOST, PGUSER, PGDATABASE and authentication configured
python3 ops/backup_verify.py nightly --database-url postgresql:/// --pg-restore-test
python3 ops/backup_verify.py verify /srv/pd-backups/postgres/pd-scanner-postgres-20261218T020000Z.dump --database-url postgresql:/// --pg-restore-test
```

* `backup` writes and verifies a set. `nightly` also prunes after success.
  `--dry-run` on backup, nightly or prune only previews the operation. It
  creates no directories, locks or logs and never contacts Postgres.
* UTC names are `sqlite/pd-scanner-sqlite-YYYYmmddTHHMMSSZ.sqlite.gz` and
  `postgres/pd-scanner-postgres-YYYYmmddTHHMMSSZ.dump`. Each file is published
  by renaming a .part file. Keep the adjacent `.sha256` and `.manifest.json`
  files with the archive. Run `sha256sum -c FILE.sha256` in that directory.
  The manifest records backend, created_at, sha256, size_bytes, schema_tables
  and tables (row counts), plus SQLite schema SQL or Postgres dump details.
* `verify FILE` checks both sidecars. SQLite uses an online backup, then
  gzip. Verification decompresses to temporary storage, checks the header,
  opens the restored database and requires integrity_check to return ok,
  zero foreign key violations, matching schema and exact counts. Allow space
  for an uncompressed database in both the backup and temporary directories.
* Postgres uses psql and pg_dump -Fc with a shared exported snapshot for
  public table counts. Verification checks pg_restore --list for TABLE DATA
  entries for feedback, runs and notifications. Add `--pg-restore-test` for
  a real restore and exact public table and row-count comparison. The role
  needs permission to create databases and space for a second copy.
  The tool creates `pd_scanner_restore_verify_<pid>_<ts>` and drops it in
  cleanup only if creation succeeded. Check failed cleanup before retrying.
  Missing verification tools produce explicit skipped checks. Inspect
  `verify.restore_tested` and warnings even on exit 0. Only restore trusted
  archives. Checksums alone cannot authenticate a backup.
* `list` reports sizes, timestamps and checksum status. `prune` considers
  only exact timestamped filenames in both backend folders and their
  sidecars. It skips symlinks. Each backend keeps the newest 14 sets and
  everything from the last 14 days by default. Only sets beyond **both**
  limits expire. Even with both limits zero the newest set stays.

## Monitoring

Exit 0 means success, 1 means backup, verification or pruning failed,
2 means invalid usage or configuration, and 3 means missing or unreachable
source. Progress goes to stderr unless `--quiet`. Use `--json` for one stdout
object with command, status, exit_code, started_at, finished_at, duration_s,
backup_dir, dry_run, warnings and an error on failure. Argument parsing
errors return just status, exit_code and error.

Depending on the command, inspect `plan`, `source`, `backup` (file, backend,
sha256, size_bytes, tables), `verify` (status, checks with name/status/detail,
restore_tested, warnings and restored tables when available), `prune`
(kept, deleted, notes, errors or skip reason), or `backups` for list.
Dry-run prune reports proposed deletions under deleted. Each non-dry run
appends a compact JSON line to `<backup_dir>/backup_verify.log` when writable
unless `--no-log` is set.

## Choose one schedule

Examples use 02:15 local time. Adjust paths, account and timezone.
The cron example uses SQLite. For Postgres configure a private environment
file as in the systemd example.

```cron
15 2 * * * /usr/bin/python3 /srv/pd-scanner/ops/backup_verify.py nightly --sqlite /srv/pd-scanner/data/scanner.db --backup-dir /srv/pd-backups --json
```

Save as `/etc/systemd/system/pd-backup.service`. Set SCANNER_DATABASE_URL in
the protected environment file. Remove --pg-restore-test for SQLite.

```ini
[Unit]
Description=Back up pd-scanner and verify the restore

[Service]
Type=oneshot
User=scanner
WorkingDirectory=/srv/pd-scanner
EnvironmentFile=/etc/pd-scanner/backup.env
ExecStart=/usr/bin/python3 ops/backup_verify.py nightly --backup-dir /srv/pd-backups --pg-restore-test --json
```

Save as `/etc/systemd/system/pd-backup.timer`, then run
`systemctl daemon-reload` and `systemctl enable --now pd-backup.timer`.

```ini
[Unit]
Description=Nightly pd-scanner backup

[Timer]
OnCalendar=*-*-* 02:15:00
Persistent=true

[Install]
WantedBy=timers.target
```

Optional Compose example for a separate override file. Use a local image
containing Python and compatible Postgres clients. Configure the database
host as the Compose service name in the private environment file. Schedule
`docker compose run --rm backup-verify` from the project directory.

```yaml
# services:
#   backup-verify:
#     profiles: ["maintenance"]
#     image: local/python-with-postgresql-client
#     env_file: /etc/pd-scanner/backup.env
#     volumes:
#       - ./ops:/ops:ro
#       - /srv/pd-backups:/backups
#     entrypoint: ["python3", "/ops/backup_verify.py"]
#     command: ["nightly", "--backup-dir", "/backups", "--pg-restore-test", "--json"]
```

## Self-updating server (Dec 24)

`ops/auto-update.sh` runs every 15 minutes on the laptop and deploys the
`release` branch, never main directly. Merging a PR doesn't put it live; moving
`release` does. Each run:

1. Fetches `origin/release`. If it's the commit already running, it stops.
2. Reads `/health` (ok, degraded, ...; "down" when it doesn't answer).
3. Moves the laptop's `release` branch to the new commit, runs `ops/stamp-build.sh`
   and `docker compose -p sam-scanner up -d --build api worker`.
4. Waits up to 4 minutes for `/health`, then compares.
5. Rolls back to the commit that was running only when the deploy made it worse:
   it was `ok` and isn't now, it answered and doesn't now, or the build failed.
   Already degraded and still degraded (a state listing check failing, say) keeps
   the new code. A rolled-back commit isn't tried again; the next release is.

It never touches `.env`, the database or backups. If a tracked file was edited
on the laptop (the profile YAML, say), git refuses to move and the script stops
without changing anything. Every deploy, rollback or stop is one line in
`logs/auto-update.log`, and **Settings → Running commit** shows what is live.

**Move release (each time you want new code live):** GitHub → Actions → Release →
Run workflow. Leave the box empty for the newest main, or paste an older main
commit to go back to it. It refuses a commit whose required checks didn't pass.
From a terminal instead: `git push origin origin/main:refs/heads/release`.

**One-time setup on the laptop** (after the Release workflow has run once, so the
branch exists):

```bash
cd ~/sam-scanner
git status --short                 # tracked files must be unchanged; commit or undo edits first
git fetch origin
git checkout -B release origin/release
ops/stamp-build.sh && docker compose -p sam-scanner up -d --build api worker
ops/auto-update.sh && tail -3 logs/auto-update.log     # nothing to do yet: prints nothing
crontab -e
```

Add this line in the editor (the PATH line lets cron find docker; on macOS with
Docker Desktop keep `/usr/local/bin`):

```cron
PATH=/usr/local/bin:/usr/bin:/bin
*/15 * * * * cd "$HOME/sam-scanner" && ops/auto-update.sh >/dev/null 2>&1
```

On Windows with WSL, use Task Scheduler instead: a task every 15 minutes running
`wsl.exe -e sh -lc "cd ~/sam-scanner && ops/auto-update.sh"`.

To stop it: remove the cron line (`crontab -e`). Settings it reads, all optional:
`DEPLOY_BRANCH` (release), `HEALTH_URL` (http://127.0.0.1:8000/health),
`HEALTH_WAIT` (240 seconds), `COMPOSE_PROJECT` (sam-scanner).
