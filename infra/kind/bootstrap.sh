#!/usr/bin/env bash
# Build the images, load them into kind, install KEDA and the local stack.
# Requires: docker, kind, kubectl, helm. Tested path: macOS arm64.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

CLUSTER="${CLUSTER:-stratum}"
RELEASE="${RELEASE:-stratum}"

if ! kind get clusters | grep -qx "$CLUSTER"; then
  kind create cluster --name "$CLUSTER"
fi

docker build -f services/ingest-api/Dockerfile -t stratum/ingest-api:dev .
docker build -f services/ai-worker/Dockerfile -t stratum/ai-worker:dev .

kind load docker-image --name "$CLUSTER" stratum/ingest-api:dev stratum/ai-worker:dev

helm repo add kedacore https://kedacore.github.io/charts >/dev/null 2>&1 || true
helm repo update >/dev/null
helm upgrade --install keda kedacore/keda --namespace keda --create-namespace \
  --set podIdentity.azureWorkload.enabled=true

kubectl apply -f infra/kind/dependencies.yaml

kubectl -n stratum rollout status deployment/postgres --timeout=180s
kubectl -n stratum rollout status deployment/pgbouncer --timeout=120s
kubectl -n stratum rollout status deployment/redpanda --timeout=180s
kubectl -n stratum rollout status deployment/azurite --timeout=120s
kubectl -n stratum wait --for=condition=complete job/redpanda-init --timeout=180s

helm upgrade --install "$RELEASE" infra/helm/stratum \
  --namespace stratum --create-namespace \
  -f infra/helm/stratum/values-kind.yaml

kubectl -n stratum get pods
echo
echo "Upload:  kubectl -n stratum port-forward svc/$RELEASE-stratum-api 8080:8080"
echo "API key: dev-key-stratum"
