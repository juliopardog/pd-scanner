# Design: reliability — CI, dead-man's switch, backups

Status: **implemented** (see README → "Monitoring & backups") · Scope: small · Order: ship before anything else

## Why

The scanner runs on one laptop (`pardo-cloud-lab`) and is most valuable when nobody
is looking at it: it is supposed to tell *you* when something good shows up. Three
failure modes today are silent:

| Failure | What happens now | Fix |
|---|---|---|
| A change merges that breaks scoring or the API | Found when the next alert doesn't arrive (or a bad one does) | **CI** runs the 168 tests + a Postgres run + profile validation on every PR |
| The laptop sleeps, Docker dies, or the worker crash-loops | The dashboard turns red, but only if you open it | **External heartbeat**: something *off the laptop* emails you when pings stop |
| The disk dies or the DB is corrupted | Every label, note, Jev answer, summary, amendment history and alert record is gone | **Nightly `pg_dump` + off-site copy + a restore drill** |

---

## 1. CI (GitHub Actions)

`.github/workflows/ci.yml`, triggered on `pull_request` and `push` to `main`.

| Job | What it does | Why |
|---|---|---|
| `test-sqlite` | Python 3.12 (same as `Dockerfile`), `pip install -r requirements.txt`, `pytest -q` | The existing suite, as-is (`tests/conftest.py` already isolates SQLite + fake creds, and blocks sam.gov) |
| `test-postgres` | Same, with a `postgres:16-alpine` service container and `SCANNER_DATABASE_URL=postgresql+psycopg://…`, `requirements-postgres.txt` | Production is Postgres; tests are SQLite only. JSON columns, timezone handling and `func.max` over strings behave differently. Needs a one-line conftest change: only set the SQLite URL if `SCANNER_DATABASE_URL` isn't already set |
| `profile-check` | `python -m scanner check-profile` (new, below) on every file in `config/profiles/` | A typo in the YAML (string instead of number, wrong key) today only shows up as a crash in the worker |
| `docker-build` | `docker build .` (no push) | Catches a missing file in `COPY` / a dependency that won't install on slim |

**`scanner check-profile` (new CLI command, ~60 lines).** Loads each profile and checks it:
required keys (`id`, `tracks`, `thresholds`), numeric types for every points value,
`thresholds.maybe < interested <= instant_alert`, NAICS keys are 6-digit strings, `jev.mode ∈ {shadow, active}`,
no unknown top-level keys (catches `treshold:`). Then scores a handful of fixture notices
(the ones in `tests/`) and fails if any raises. **This same validator is reused by design #3**
before any profile change is written.

Not now: lint/format (`ruff`) — nice, but it would create a big noisy first diff; add later as a
non-blocking job. Branch protection ("CI must pass to merge") is a one-click GitHub setting once the
workflow is green.

Cost: free (public minutes / private repo's free tier is far above this: ~2 min per run).

---

## 2. Dead-man's switch (two layers)

### Layer A — external heartbeat (catches "laptop is off")

The key constraint: **an alert that the laptop is down cannot be sent by the laptop.**
So the worker *pings out* after every cycle, and an outside service alerts when pings stop.

- New optional env vars: `SCANNER_HEARTBEAT_URL` (cycle) and `SCANNER_BACKUP_HEARTBEAT_URL` (backup, §3).
- In `cycle.run_cycle`'s `finally:` → `GET <url>` on success, `GET <url>/fail` with the error
  text as body on failure (2 s timeout, errors swallowed and logged — a heartbeat must never break a scan).
- Provider: **healthchecks.io** (free: 20 checks, email/SMS/Slack/push). The URL format above is
  theirs; Better Stack, Cronitor and a self-hosted Uptime Kuma accept the same "ping a URL" model,
  so nothing is provider-specific in code.
- Check config: period = `SCANNER_INTERVAL_HOURS` (3 h), grace = 2 h → you get an email ≈5 h after
  the last good scan, and an immediate one on an explicit `/fail`.
- Privacy: the ping carries no data except, on failure, the exception message (no notice text, no secrets).

Why push instead of an outside poller hitting `/health`: it works even if the API is up but the
worker is dead (the most likely split — they're separate containers), and it needs no public URL.

### Layer B — in-app health alerts (catches "running but sick")

Things the heartbeat can't see because the cycle still "succeeds". `_system()` in `api.py` already
computes most of these; move that logic to `scanner/health.py` so the worker can use it too, and add:

| Check | Threshold | Message |
|---|---|---|
| Alerts failing | ≥3 failures in 24 h on a channel | "Webhook to the bots has failed 5× since 9:12" |
| SAM extract stale | bulk CSV ETag unchanged > 36 h | "SAM.gov hasn't published a new file since Tue" (their side, but you should know) |
| Attachments / Jev / summaries erroring | same step errored in 3 consecutive cycles | "Jev step failing: 401 Unauthorized — key expired?" |
| Zero new notices | 0 new rows in 48 h on a weekday | likely a parsing break after a SAM format change |
| Disk | data volume > 85 % | before Postgres falls over |

Delivery: email (existing SMTP) to the profile's `notify.email.to`, **on state change only**
(ok→problem, and problem→resolved), stored in a new `health_events` table
(`check`, `status`, `detail`, `opened_at`, `resolved_at`) so restarts don't re-send and the
Activity screen can show them. Also: one line at the top of the daily digest
("System: healthy" / "2 problems — see app").

---

## 3. Backups

### What actually matters
Re-ingestable from SAM: `opportunities` (current versions). **Not** re-creatable:
`feedback` (your labels — the training data for #3), `annotations`, `proposals` + reviews,
`notifications` (prevents duplicate alerts after a restore), `opportunity_versions`,
`score_history`, `jev_assessments` and `notice_summaries` (cost money), `notice_documents`
(SAM deletes attachments after close), and after design #3, `profile_revisions`.
→ Back up the whole DB; it's simpler than picking tables and still small.

### How
New `backup` service in `docker-compose.yml`, reusing the `postgres:16-alpine` image (so `pg_dump`
matches the server version exactly):

```yaml
backup:
  image: postgres:16-alpine
  environment: { PGHOST: db, PGUSER: scanner, PGPASSWORD: ${POSTGRES_PASSWORD}, PGDATABASE: scanner }
  env_file: .env            # BACKUP_* settings + heartbeat URL
  volumes: ["./backups:/backups", "./ops/backup.sh:/backup.sh:ro"]
  entrypoint: ["/bin/sh", "-c", "while true; do /backup.sh; sleep 86400; done"]
  depends_on: { db: { condition: service_healthy } }
  restart: unless-stopped
```

`ops/backup.sh` (≈40 lines, POSIX sh):
1. `pg_dump -Fc -Z6 > /backups/daily/scanner-YYYYmmdd-HHMM.dump` (custom format: compressed, selective restore possible).
2. `pg_restore --list` on the file — a cheap integrity check that it's a readable dump.
3. Rotation: keep 7 daily, 4 weekly (Sunday copy), 6 monthly (1st-of-month copy).
4. Off-site copy (below).
5. Write a row to `runs` (`job='backup'`, size, duration, status) via `psql`, so **Settings and the
   Brief show "Last backup: 3 h ago, 142 MB"**, and the health check in §2B alerts if it's > 36 h old.
6. Ping `SCANNER_BACKUP_HEARTBEAT_URL` (separate healthchecks.io check, period 1 day).

### Off-site
A backup on the same laptop survives a bad migration but not a dead SSD or theft.

**Recommended: S3**, one bucket in `us-east-1`:
- SSE-S3 encryption, Block Public Access on, **versioning + a 30-day Object Lock (governance)**
  so ransomware or a fat-fingered script on the laptop can't delete history.
- Lifecycle: move to Glacier Instant Retrieval after 30 days, expire after 400 days.
- A dedicated IAM user whose policy allows **only `s3:PutObject` on `arn:aws:s3:::<bucket>/scanner/*`** —
  no list/get/delete. The laptop can add backups, never read or remove them.
- Upload with the `amazon/aws-cli` image in the same script (or `rclone`), daily dumps only
  (S3 handles retention).
- Cost: a few hundred MB/day compressed → well under $1/month.

Alternative if you'd rather not use AWS: `rclone` to Google Drive into a dedicated folder. Cheaper to set up,
but no write-only credentials or object lock.

`.env` is **not** backed up with the DB (secrets next to data). Keep a copy in your password manager;
the restore runbook lists every variable that must exist.

### Restore — and proving it works
- `ops/restore.sh <dump>`: stops `api`+`worker`, `pg_restore --clean --if-exists`, starts them, prints
  row counts for the key tables. Documented in README under "Disaster recovery".
- **Monthly restore drill**, automated: on the 1st, `backup.sh` restores the fresh dump into a scratch
  database (`scanner_restore_test`), compares row counts of `feedback`, `opportunities`, `notifications`
  against live (must be within the last day's growth), drops it, and records `job='restore_test'` in
  `runs`. A backup that has never been restored is a hope, not a backup.

---

## Build order & effort

| Step | Effort | Depends on |
|---|---|---|
| 1. CI workflow (sqlite + docker build) | 30 min | — |
| 2. conftest tweak + Postgres CI job | 1 h | 1 |
| 3. `check-profile` command + CI job | 2 h | 1 |
| 4. Heartbeat pings + healthchecks.io setup | 1 h | — |
| 5. Backup service, rotation, `runs` row, S3 bucket + IAM | 3–4 h | — |
| 6. `health.py` + `health_events` + state-change emails + digest line | 4 h | 4 |
| 7. Restore script, monthly drill, README runbook | 2 h | 5 |

Steps 1, 4 and 5 give ~80% of the protection in about half a day.

## Decisions
1. Off-site backups go to **S3**. Expected cost: well under $1/month (see the cost table below).
2. Health alerts go to the **same email** as opportunity alerts (`notify.email.to`).

### S3 cost estimate (us-east-1 list prices)
| Item | Price | At ~100 MB/day dump | At ~300 MB/day |
|---|---|---|---|
| Last 30 days in S3 Standard | $0.023 / GB-month | 3 GB → $0.07 | 9 GB → $0.21 |
| Days 31–400 in Glacier Instant Retrieval | $0.004 / GB-month | 37 GB → $0.15 | 111 GB → $0.44 |
| Uploads (PUT, ~30/month) | $0.005 / 1,000 | ~$0.00 | ~$0.00 |
| Data in | free | $0 | $0 |
| **Monthly total (steady state)** | | **≈ $0.22** | **≈ $0.65** |

The only time it costs more is a restore: downloading a 300 MB dump costs about 3¢. To cut cost further,
keep only the last 30 daily dumps plus one per month off-site (≈ $0.10/month).
