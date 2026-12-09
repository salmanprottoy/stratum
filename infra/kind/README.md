# Local kind stack

This directory makes ticket 25 reproducible: KEDA scales the worker on Redpanda
lag inside a local kind cluster.

## Prerequisites

- Docker
- `kind`
- `kubectl`
- `helm` 3.16+

## Run

```bash
bash infra/kind/bootstrap.sh
```

The script:

1. creates the `stratum` kind cluster when missing;
2. builds the Go and Python images and loads them into kind;
3. installs KEDA with the workload identity webhook enabled;
4. applies Postgres, PgBouncer, Redpanda with its topics, and Azurite;
5. installs the chart with `values-kind.yaml` (one API, one worker, KEDA
   min 1 / max 5, fake embeddings).

The chart runs migrations as a pre-install hook and seeds the `demo` tenant with
the key `dev-key-stratum`.

```bash
kubectl -n stratum port-forward svc/stratum-stratum-api 8080:8080
kubectl -n stratum get pods -w
```

## Watch scaling

In one shell, watch the worker replicas. In another, run the k6 spike against
the forwarded service (or a local port-forward):

```bash
kubectl -n stratum get pods -l app.kubernetes.io/component=worker -w
```

The `ScaledObject` uses the Kafka scaler with `lagThreshold: "5"`. The worker
scales up while lag exists and back to one replica after the queue drains.

## Clean up

```bash
kind delete cluster --name stratum
```
