#!/bin/sh
# Entry point of the `backup` container: run backup.sh once a day.
#
# At or after BACKUP_HOUR (local time in TZ, default 3 AM), if there is no backup
# from today yet, take one. Checked every 10 minutes, so a laptop that was asleep
# at 3 AM backs up as soon as it wakes. A failed attempt is retried the next hour.
set -u

HOUR=${BACKUP_HOUR:-3}
BACKUP_DIR=${BACKUP_DIR:-/backups}
last_try=""

echo "backup: daily at ${HOUR}:00 $(date +%Z) into $BACKUP_DIR; S3 bucket: ${BACKUP_S3_BUCKET:-not set (laptop only)}"
while :; do
    today=$(date +%Y%m%d)
    this_hour=$(date +%Y%m%d%H)
    if [ "$(date +%H)" -ge "$HOUR" ] && [ "$last_try" != "$this_hour" ] \
        && ! ls "$BACKUP_DIR/daily/scanner-$today-"*.dump >/dev/null 2>&1; then
        # On a fresh install the scanner creates its tables a moment after the
        # database starts; there is nothing to back up until then.
        if [ -z "$(psql -X -tAc "SELECT to_regclass('public.runs')" 2>/dev/null)" ]; then
            echo "backup: waiting for the scanner to create its tables"
        else
            last_try=$this_hour
            "$(dirname "$0")"/backup.sh || echo "backup: will try again next hour"
        fi
    fi
    sleep 600
done
