SHELL := /bin/bash

CLUSTER_NAME ?= ai-news
IMAGE ?= ai-news-api:dev
DOCKER_BUILD_FLAGS ?=
KUBECONFIG ?= $(CURDIR)/.kube/kind-config
KIND ?= kind
KUBECTL ?= kubectl
NAMESPACE ?= ai-news-dev
K3S_KUBECONFIG ?= /etc/rancher/k3s/k3s.yaml
K3S_NAMESPACE ?= ai-news-prod
K3S_IMAGE ?= ai-news-api:k3s-ha
SOURCE_DB ?= data/ai_news.db

export KUBECONFIG

.PHONY: image cluster-up cluster-down image-load render seed-local-db sync-local-secrets deploy-local rollout-status smoke-k8s check-frontend render-k3s import-k3s-image seed-k3s-db sync-k3s-secrets migrate-k3s-db deploy-k3s rollout-k3s smoke-k3s backup-k3s-db

image:
	docker build $(DOCKER_BUILD_FLAGS) --file containers/api.Dockerfile --tag $(IMAGE) .

cluster-up:
	mkdir -p $(dir $(KUBECONFIG))
	$(KIND) create cluster --name $(CLUSTER_NAME) --config deploy/kind-config.yaml --kubeconfig $(KUBECONFIG)

cluster-down:
	$(KIND) delete cluster --name $(CLUSTER_NAME)

image-load:
	$(KIND) load docker-image $(IMAGE) --name $(CLUSTER_NAME)

render:
	$(KUBECTL) kustomize deploy/overlays/local

seed-local-db:
	KUBECTL=$(KUBECTL) NAMESPACE=$(NAMESPACE) IMAGE=$(IMAGE) scripts/seed_k8s_sqlite.sh

sync-local-secrets:
	KUBECTL=$(KUBECTL) NAMESPACE=$(NAMESPACE) scripts/sync_k8s_secrets.sh

deploy-local:
	$(KUBECTL) apply -k deploy/overlays/local

rollout-status:
	$(KUBECTL) --namespace $(NAMESPACE) rollout status deployment/api --timeout=5m

smoke-k8s:
	@set -euo pipefail; \
	  $(KUBECTL) --namespace $(NAMESPACE) port-forward service/api 18080:8000 >/tmp/ai-news-port-forward.log 2>&1 & \
	  pid=$$!; \
	  trap 'kill $$pid 2>/dev/null || true' EXIT; \
	  for _ in $$(seq 1 30); do curl -fsS http://127.0.0.1:18080/health/ready >/dev/null && break; sleep 1; done; \
	  python3 scripts/smoke_test.py --base-url http://127.0.0.1:18080

check-frontend:
	python3 scripts/check_frontend_static.py

render-k3s:
	$(KUBECTL) kustomize deploy/overlays/k3s-prod

import-k3s-image:
	docker save $(K3S_IMAGE) | sudo k3s ctr images import -

seed-k3s-db:
	KUBECONFIG=$(K3S_KUBECONFIG) KUBECTL=$(KUBECTL) NAMESPACE=$(K3S_NAMESPACE) IMAGE=$(K3S_IMAGE) SOURCE_DB=$(SOURCE_DB) IMAGE_PULL_POLICY=Never OVERLAY=deploy/overlays/k3s-prod scripts/seed_k8s_sqlite.sh

sync-k3s-secrets:
	KUBECONFIG=$(K3S_KUBECONFIG) KUBECTL=$(KUBECTL) NAMESPACE=$(K3S_NAMESPACE) scripts/sync_k8s_secrets.sh

migrate-k3s-db:
	-KUBECONFIG=$(K3S_KUBECONFIG) $(KUBECTL) --namespace $(K3S_NAMESPACE) delete job db-migrate --ignore-not-found --wait=true
	KUBECONFIG=$(K3S_KUBECONFIG) $(KUBECTL) apply --filename deploy/jobs/migrate-schema.yaml
	KUBECONFIG=$(K3S_KUBECONFIG) $(KUBECTL) --namespace $(K3S_NAMESPACE) wait --for=condition=complete job/db-migrate --timeout=5m

deploy-k3s:
	KUBECONFIG=$(K3S_KUBECONFIG) $(KUBECTL) apply -k deploy/overlays/k3s-prod

rollout-k3s:
	KUBECONFIG=$(K3S_KUBECONFIG) $(KUBECTL) --namespace $(K3S_NAMESPACE) rollout status deployment/api --timeout=5m
	KUBECONFIG=$(K3S_KUBECONFIG) $(KUBECTL) --namespace $(K3S_NAMESPACE) rollout status deployment/worker --timeout=5m
	KUBECONFIG=$(K3S_KUBECONFIG) $(KUBECTL) --namespace $(K3S_NAMESPACE) rollout status deployment/nintendo --timeout=5m

smoke-k3s:
	python3 scripts/smoke_test.py --base-url http://127.0.0.1:30080

backup-k3s-db:
	KUBECONFIG=$(K3S_KUBECONFIG) KUBECTL=$(KUBECTL) NAMESPACE=$(K3S_NAMESPACE) scripts/backup_k3s_postgres.sh
