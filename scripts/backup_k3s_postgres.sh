#!/usr/bin/env bash
set -euo pipefail

KUBECTL="${KUBECTL:-kubectl}"
NAMESPACE="${NAMESPACE:-ai-news-prod}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/ai-news-hub}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
remote_backup="/tmp/ai-news-pg-backup-$$.dump"
timestamp="$(date +%Y%m%d-%H%M%S)"

install -d -m 0700 "$BACKUP_DIR"
local_tmp="$(mktemp "$BACKUP_DIR/.ai-news-pg-$timestamp.XXXXXX.dump")"
local_backup="$BACKUP_DIR/ai-news-pg-$timestamp.dump"

cleanup() {
    "$KUBECTL" --namespace "$NAMESPACE" exec postgres-0 -- rm -f "$remote_backup" >/dev/null 2>&1 || true
    rm -f "$local_tmp"
}
trap cleanup EXIT

"$KUBECTL" --namespace "$NAMESPACE" exec postgres-0 -- sh -c \
    'PGPASSWORD="$POSTGRES_PASSWORD" pg_dump --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" --format=custom --no-owner --no-acl --file "$1" && pg_restore --list "$1" >/dev/null' \
    sh "$remote_backup"
"$KUBECTL" --namespace "$NAMESPACE" exec postgres-0 -- cat "$remote_backup" > "$local_tmp"

[[ -s "$local_tmp" ]] || { echo "PostgreSQL backup is empty" >&2; exit 1; }
chmod 0600 "$local_tmp"
mv "$local_tmp" "$local_backup"
find "$BACKUP_DIR" -maxdepth 1 -type f -name 'ai-news-pg-*.dump' -mtime "+$RETENTION_DAYS" -delete
echo "Created $local_backup"
