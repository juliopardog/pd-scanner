# Backup sidecar: same Postgres major version as the `db` service, so pg_dump
# and pg_restore always match the server. Adds the AWS CLI for the S3 copy.
FROM postgres:16-alpine
RUN apk add --no-cache aws-cli curl tzdata
COPY backup.sh backup-loop.sh /usr/local/bin/
RUN chmod +x /usr/local/bin/backup.sh /usr/local/bin/backup-loop.sh
ENTRYPOINT ["/usr/local/bin/backup-loop.sh"]
