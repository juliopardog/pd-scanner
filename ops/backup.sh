#!/bin/sh
# One database backup. Runs inside the `backup` container (see docker-compose.yml);
# backup-loop.sh calls it once a day. By hand:
#   docker compose -p sam-scanner exec backup backup.sh
#
#  1. pg_dump (custom format, compressed) to /backups/daily/
#  2. check the file is a readable dump that contains your labels table
#  3. keep 7 daily, 4 weekly (Sunday) and 6 monthly (1st) copies on the laptop
#  4. copy it to S3 when BACKUP_S3_BUCKET is set (write-only credentials)
#  5. on the 1st of the month: restore it into a scratch database and compare
#     row counts with the live one (a backup nobody restored is a hope)
#  6. record the result in the scanner's `runs` table (shown in Settings and
#     checked every scan) and ping BACKUP_HEARTBEAT_URL
#
# Connection comes from PGHOST / PGUSER / PGPASSWORD / PGDATABASE.
set -eu

BACKUP_DIR=${BACKUP_DIR:-/backups}
KEEP_DAILY=${BACKUP_KEEP_DAILY:-7}
KEEP_WEEKLY=${BACKUP_KEEP_WEEKLY:-4}
KEEP_MONTHLY=${BACKUP_KEEP_MONTHLY:-6}
S3_PREFIX=${BACKUP_S3_PREFIX:-scanner}
DB=${PGDATABASE:-scanner}
SCRATCH_DB=${DB}_restore_test

STAMP=$(date +%Y%m%d-%H%M)
STARTED=$(date -u +%Y-%m-%dT%H:%M:%SZ)
T0=$(date +%s)
NAME="scanner-$STAMP.dump"
FILE="$BACKUP_DIR/daily/$NAME"
TMP="$FILE.part"
ERR=$(mktemp)
trap 'rm -f "$TMP" "$ERR"' EXIT

mkdir -p "$BACKUP_DIR/daily" "$BACKUP_DIR/weekly" "$BACKUP_DIR/monthly"

# JSON string: escape backslashes and quotes, flatten whitespace.
json_str() {
    printf '%s' "$1" | tr '\n\r\t' '   ' | sed 's/\\/\\\\/g; s/"/\\"/g'
}

# record JOB STATUS STATS_JSON -> one row in the scanner's runs table
record() {
    psql -X -q -v ON_ERROR_STOP=1 -v job="$1" -v status="$2" -v started="$STARTED" -v stats="$3" <<'SQL'
INSERT INTO runs (job, started_at, finished_at, status, stats)
VALUES (:'job', :'started'::timestamptz, now(), :'status', :'stats'::json);
SQL
}

# ping ok|fail [message] -> outside monitor (healthchecks.io), never fails the backup
ping_monitor() {
    url=${BACKUP_HEARTBEAT_URL:-}
    [ -n "$url" ] || return 0
    url=${url%/}
    if [ "$1" = ok ]; then
        curl -fsS -m 10 --retry 3 -o /dev/null "$url" || true
    else
        curl -fsS -m 10 --retry 3 -o /dev/null --data-raw "${2:-failed}" "$url/fail" || true
    fi
}

fail() {
    msg=$1
    echo "backup: FAILED: $msg" >&2
    record backup failed "{\"error\": \"$(json_str "$msg")\", \"file\": \"$NAME\"}" || \
        echo "backup: could not record the failure in the database either" >&2
    ping_monitor fail "$msg"
    exit 1
}

# keep the newest N files matching a glob in a directory
prune() {
    dir=$1 keep=$2
    # shellcheck disable=SC2012  # our own file names: no spaces or newlines
    ls -1t "$dir"/scanner-*.dump 2>/dev/null | tail -n +"$((keep + 1))" | while read -r old; do
        rm -f "$old"
    done
}

echo "backup: dumping $DB to $FILE"
pg_dump -Fc -Z6 -f "$TMP" "$DB" 2>"$ERR" || fail "pg_dump: $(tail -c 400 "$ERR")"

# A readable dump that has the tables we can't get back from SAM.gov.
pg_restore --list "$TMP" >"$ERR.list" 2>"$ERR" || { rm -f "$ERR.list"; fail "dump is not readable: $(tail -c 400 "$ERR")"; }
for t in feedback runs notifications; do
    grep -q "TABLE DATA public $t " "$ERR.list" || { rm -f "$ERR.list"; fail "dump has no data section for table '$t'"; }
done
rm -f "$ERR.list"
mv "$TMP" "$FILE"
SIZE=$(wc -c <"$FILE" | tr -d ' ')

# Rotation on the laptop: daily copies, plus a weekly (Sunday) and monthly (1st) one.
[ "$(date +%u)" = 7 ] && cp "$FILE" "$BACKUP_DIR/weekly/$NAME"
[ "$(date +%d)" = 01 ] && cp "$FILE" "$BACKUP_DIR/monthly/$NAME"
prune "$BACKUP_DIR/daily" "$KEEP_DAILY"
prune "$BACKUP_DIR/weekly" "$KEEP_WEEKLY"
prune "$BACKUP_DIR/monthly" "$KEEP_MONTHLY"

# Off-site. The uploader may only add objects (no list/read/delete), and the
# bucket keeps each one locked for 30 days, so nothing on this laptop can
# remove them. S3's lifecycle rule handles retention there.
OFFSITE=none
OFFSITE_ERROR=""
if [ -n "${BACKUP_S3_BUCKET:-}" ]; then
    DEST="s3://$BACKUP_S3_BUCKET/$S3_PREFIX/daily/$NAME"
    if aws s3 cp "$FILE" "$DEST" --only-show-errors --checksum-algorithm CRC32 2>"$ERR"; then
        OFFSITE=s3
        echo "backup: copied to $DEST"
    else
        OFFSITE=failed
        OFFSITE_ERROR=$(tail -c 400 "$ERR")
        echo "backup: S3 copy FAILED: $OFFSITE_ERROR" >&2
    fi
fi

SECS=$(($(date +%s) - T0))
record backup ok "{\"file\": \"$NAME\", \"size_bytes\": $SIZE, \"duration_s\": $SECS, \"offsite\": \"$OFFSITE\", \"offsite_error\": \"$(json_str "$OFFSITE_ERROR")\"}" \
    || fail "backup saved as $NAME but could not be recorded in the database"
echo "backup: ok ($SIZE bytes in ${SECS}s, off-site: $OFFSITE)"

if [ "$OFFSITE" = failed ]; then
    ping_monitor fail "saved on the laptop, but the S3 copy failed: $OFFSITE_ERROR"
else
    ping_monitor ok
fi

# Monthly restore drill (or every run with BACKUP_RESTORE_TEST=always; 0 = never).
DRILL=${BACKUP_RESTORE_TEST:-monthly}
if [ "$DRILL" = always ] || { [ "$DRILL" = monthly ] && [ "$(date +%d)" = 01 ]; }; then
    STARTED=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    echo "backup: restore test into $SCRATCH_DB"
    drill_fail() {
        echo "backup: restore test FAILED: $1" >&2
        dropdb --if-exists "$SCRATCH_DB" 2>/dev/null || true
        record restore_test failed "{\"error\": \"$(json_str "$1")\", \"file\": \"$NAME\"}" || true
        exit 1
    }
    dropdb --if-exists "$SCRATCH_DB" 2>"$ERR" || drill_fail "dropdb: $(tail -c 300 "$ERR")"
    createdb "$SCRATCH_DB" 2>"$ERR" || drill_fail "createdb: $(tail -c 300 "$ERR")"
    pg_restore --no-owner -d "$SCRATCH_DB" "$FILE" 2>"$ERR" || drill_fail "pg_restore: $(tail -c 300 "$ERR")"
    COUNTS=""
    for t in feedback annotations notifications opportunities runs; do
        live=$(psql -X -tAc "SELECT count(*) FROM $t" "$DB") || drill_fail "counting $t in the live database"
        restored=$(psql -X -tAc "SELECT count(*) FROM $t" "$SCRATCH_DB") || drill_fail "table $t missing after restore"
        COUNTS="$COUNTS\"$t\": [$live, $restored], "
        # The live database may have grown since the dump; it must never be
        # (much) bigger in the restore, and nothing that existed may be missing.
        if [ "$restored" -gt "$live" ] || [ "$restored" -lt $((live - live / 50 - 5)) ]; then
            drill_fail "row counts differ for $t: live $live, restored $restored"
        fi
    done
    dropdb --if-exists "$SCRATCH_DB" || true
    record restore_test ok "{\"file\": \"$NAME\", \"counts\": {${COUNTS%, }}}" || true
    echo "backup: restore test ok"
fi
