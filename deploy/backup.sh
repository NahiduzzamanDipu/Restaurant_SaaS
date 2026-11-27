#!/usr/bin/env sh
# Nightly backup: MySQL dump (consistent, no table locks) + media archive. Keep 14 days.
# Usage (host, from project root):  sh deploy/backup.sh
set -eu
STAMP=$(date +%Y%m%d-%H%M%S)
DEST=${BACKUP_DIR:-./backups}
mkdir -p "$DEST"
. ./.env
docker compose exec -T mysql sh -c "exec mysqldump --single-transaction --routines --triggers --set-gtid-purged=OFF \
  -u root -p\"\$MYSQL_ROOT_PASSWORD\" ${DB_NAME:-restaurant_saas}" | gzip > "$DEST/db-$STAMP.sql.gz"
docker compose run --rm -T --no-deps -v "$(pwd)/$DEST:/backup" web sh -c "tar czf /backup/media-$STAMP.tgz -C /app media"
find "$DEST" -type f -mtime +14 -delete
echo "Backup written to $DEST (db-$STAMP.sql.gz, media-$STAMP.tgz)"
