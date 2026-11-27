#!/bin/sh
# Restore the scanner database from a backup. Run on the laptop, in ~/sam-scanner:
#
#   ops/restore.sh backups/daily/scanner-20261127-0300.dump
#
# From S3 (with your own AWS login; the laptop's backup key can't read):
#   aws s3 ls s3://<bucket>/scanner/daily/
#   aws s3 cp s3://<bucket>/scanner/daily/<file>.dump backups/
#   ops/restore.sh backups/<file>.dump
#
# What it does: stops the app and worker, saves a copy of the CURRENT database
# first (backups/pre-restore-*.dump, in case you picked the wrong file), replaces
# the database with the backup, starts everything again, and prints row counts.
set -eu

DUMP=${1:-}
PROJECT=${COMPOSE_PROJECT:-sam-scanner}
DC="docker compose -p $PROJECT"

if [ -z "$DUMP" ] || [ ! -f "$DUMP" ]; then
    echo "usage: ops/restore.sh <backup .dump file>" >&2
    echo "backups on this laptop:" >&2
    # shellcheck disable=SC2012
    ls -1t backups/daily/*.dump backups/weekly/*.dump backups/monthly/*.dump 2>/dev/null | head -20 >&2
    exit 1
fi

echo "This REPLACES the scanner database with: $DUMP"
echo "(The current database is saved first to backups/pre-restore-*.dump.)"
printf "Type RESTORE to continue: "
read -r answer
[ "$answer" = RESTORE ] || { echo "Cancelled."; exit 1; }

STAMP=$(date +%Y%m%d-%H%M%S)
mkdir -p backups
echo "1/5 stopping api and worker"
$DC stop api worker

echo "2/5 saving the current database to backups/pre-restore-$STAMP.dump"
$DC exec -T db pg_dump -U scanner -Fc scanner >"backups/pre-restore-$STAMP.dump"

echo "3/5 restoring $DUMP"
$DC exec -T db pg_restore -U scanner -d scanner --clean --if-exists --no-owner <"$DUMP"

echo "4/5 starting api and worker"
$DC up -d api worker

echo "5/5 row counts after restore:"
for t in opportunities feedback annotations proposals notifications runs; do
    printf "  %-15s %s\n" "$t" "$($DC exec -T db psql -U scanner -d scanner -tAc "SELECT count(*) FROM $t")"
done
echo "Done. If this was the wrong file: ops/restore.sh backups/pre-restore-$STAMP.dump"
