#!/usr/bin/env bash
set -euo pipefail

KUBECTL="${KUBECTL:-kubectl}"
NAMESPACE="${NAMESPACE:-ai-news-prod}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/ai-news-hub}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
remote_backup="/tmp/ai-news-backup-$$.db"
timestamp="$(date +%Y%m%d-%H%M%S)"

install -d -m 0700 "$BACKUP_DIR"
local_tmp="$(mktemp "$BACKUP_DIR/.ai-news-$timestamp.XXXXXX.db")"
local_backup="$BACKUP_DIR/ai-news-$timestamp.db"

cleanup() {
    "$KUBECTL" --namespace "$NAMESPACE" exec deployment/api -- rm -f "$remote_backup" >/dev/null 2>&1 || true
    rm -f "$local_tmp"
}
trap cleanup EXIT

"$KUBECTL" --namespace "$NAMESPACE" exec deployment/api -- python -c \
    'import sqlite3,sys; source=sqlite3.connect("/app/state/ai_news.db"); target=sqlite3.connect(sys.argv[1]); source.backup(target); target.close(); source.close()' \
    "$remote_backup"
"$KUBECTL" --namespace "$NAMESPACE" exec deployment/api -- cat "$remote_backup" > "$local_tmp"

if [[ "$(sqlite3 "$local_tmp" 'PRAGMA integrity_check;')" != "ok" ]]; then
    echo "SQLite integrity check failed" >&2
    exit 1
fi

chmod 0600 "$local_tmp"
mv "$local_tmp" "$local_backup"
find "$BACKUP_DIR" -maxdepth 1 -type f -name 'ai-news-*.db' -mtime "+$RETENTION_DAYS" -delete
echo "Created $local_backup"
