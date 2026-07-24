#!/usr/bin/env bash
set -euo pipefail

KUBECTL="${KUBECTL:-kubectl}"
NAMESPACE="${NAMESPACE:-ai-news-dev}"
IMAGE="${IMAGE:-ai-news-api:dev}"
SOURCE_DB="${SOURCE_DB:-data/ai_news.db}"
OVERLAY="${OVERLAY:-deploy/overlays/local}"
SEED_POD="ai-news-sqlite-seed"

if [[ ! -f "$SOURCE_DB" ]]; then
    echo "SQLite source not found: $SOURCE_DB" >&2
    exit 1
fi

backup="$(mktemp --suffix=.db)"
cleanup() {
    "$KUBECTL" --namespace "$NAMESPACE" delete pod "$SEED_POD" --ignore-not-found --wait=false >/dev/null 2>&1 || true
    rm -f "$backup"
}
trap cleanup EXIT

# SQLite's backup command produces a consistent snapshot while systemd keeps serving.
sqlite3 "$SOURCE_DB" ".backup '$backup'"

"$KUBECTL" apply --filename "$OVERLAY/namespace.yaml" >/dev/null
"$KUBECTL" apply -k "$OVERLAY" >/dev/null

if "$KUBECTL" --namespace "$NAMESPACE" get deployment api >/dev/null 2>&1; then
    "$KUBECTL" --namespace "$NAMESPACE" scale deployment api --replicas=0 >/dev/null
    "$KUBECTL" --namespace "$NAMESPACE" wait --for=delete pod \
        --selector=app.kubernetes.io/name=ai-news-hub,app.kubernetes.io/component=api \
        --timeout=120s >/dev/null 2>&1 || true
fi

"$KUBECTL" --namespace "$NAMESPACE" delete pod "$SEED_POD" --ignore-not-found --wait=true >/dev/null
"$KUBECTL" --namespace "$NAMESPACE" run "$SEED_POD" \
    --image="$IMAGE" \
    --image-pull-policy="${IMAGE_PULL_POLICY:-IfNotPresent}" \
    --restart=Never \
    --overrides='{
      "spec": {
        "securityContext": {"fsGroup": 10001},
        "containers": [{
          "name": "seed",
          "image": "'"$IMAGE"'",
          "command": ["sleep", "300"],
          "securityContext": {"runAsNonRoot": true, "runAsUser": 10001, "runAsGroup": 10001, "allowPrivilegeEscalation": false, "capabilities": {"drop": ["ALL"]}, "seccompProfile": {"type": "RuntimeDefault"}},
          "volumeMounts": [{"name": "state", "mountPath": "/app/state"}]
        }],
        "volumes": [{"name": "state", "persistentVolumeClaim": {"claimName": "api-state"}}]
      }
    }' >/dev/null

"$KUBECTL" --namespace "$NAMESPACE" wait --for=condition=Ready "pod/$SEED_POD" --timeout=120s >/dev/null
"$KUBECTL" --namespace "$NAMESPACE" exec --stdin "$SEED_POD" -- \
    sh -c 'umask 077; cat > /app/state/ai_news.db' < "$backup"

echo "Seeded a consistent SQLite snapshot into $NAMESPACE/api-state"
