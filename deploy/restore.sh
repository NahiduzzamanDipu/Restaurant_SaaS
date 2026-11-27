#!/usr/bin/env sh
# Restore a database dump (and optionally media). DESTRUCTIVE: replaces current data.
# Usage: sh deploy/restore.sh backups/db-20261127-020000.sql.gz [backups/media-20261127-020000.tgz]
set -eu
DUMP=$1
MEDIA=${2:-}
. ./.env
printf "This will overwrite database %s. Type 'restore' to continue: " "${DB_NAME:-restaurant_saas}"
read -r ok
[ "$ok" = "restore" ] || { echo "Aborted"; exit 1; }
docker compose stop web celery celery-beat
gunzip -c "$DUMP" | docker compose exec -T mysql sh -c "exec mysql -u root -p\"\$MYSQL_ROOT_PASSWORD\" ${DB_NAME:-restaurant_saas}"
if [ -n "$MEDIA" ]; then
  docker compose run --rm -T --no-deps -v "$(pwd)/$(dirname "$MEDIA"):/backup" web sh -c "tar xzf /backup/$(basename "$MEDIA") -C /app"
fi
docker compose run --rm migrate
docker compose start web celery celery-beat
echo "Restore complete."
