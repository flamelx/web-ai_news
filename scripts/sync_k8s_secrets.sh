#!/usr/bin/env bash
set -euo pipefail

KUBECTL="${KUBECTL:-kubectl}"
NAMESPACE="${NAMESPACE:-ai-news-dev}"
ENV_FILE="${ENV_FILE:-.env}"

if [[ ! -f "$ENV_FILE" ]]; then
    echo "Environment file not found: $ENV_FILE" >&2
    exit 1
fi

secrets="$(mktemp)"
cleanup() {
    rm -f "$secrets"
}
trap cleanup EXIT
chmod 0600 "$secrets"

# Do not evaluate .env as shell code. Only copy the explicitly approved keys.
awk -F= '
    $1 == "STEAM_API_KEY" || $1 == "PSN_NPSSO" || $1 == "ANALYTICS_SALT" {
        if (length($0) > length($1) + 1) print $0
    }
' "$ENV_FILE" > "$secrets"

if [[ ! -s "$secrets" ]]; then
    echo "No supported secret keys found in $ENV_FILE" >&2
    exit 1
fi

"$KUBECTL" --namespace "$NAMESPACE" create secret generic api-secrets \
    --from-env-file="$secrets" \
    --dry-run=client \
    --output=yaml \
    | "$KUBECTL" apply --filename=- >/dev/null

echo "Updated $NAMESPACE/api-secrets without printing secret values"
