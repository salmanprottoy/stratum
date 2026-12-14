# 22: Observability stack

**What to build:** Compose runs the collector, Jaeger, Prometheus and Grafana with a starter dashboard.

**Blocked by:** 21

**Status:** done

**Verification:** Ran on 2026-12-14 from `main` at `12926e3`. `make up` started the
collector, Jaeger, Prometheus and Grafana, and every Prometheus target reported
`up`: `ingest-api`, `outbox-relay`, `ai-worker` and `otel-collector`. `make smoke`
passed: upload to `INDEXED`, replay, hybrid search, and one trace with the
`POST /v1/documents`, `document.process` and `outbox.publish` spans. Jaeger lists
two traces for `stratum-ingest-api` in the same hour. The `Stratum pipeline`
dashboard was opened in Grafana and shows data: `Ingest requests by status`
(2xx), `Outbox backlog` (published/s), `Worker processing p95`,
`Indexed vs failed documents` and `Search p95 (API side)`. `DLQ messages` shows
"No data", as expected: no dead letter occurred in this run.

- [x] One trace is visible and the dashboard shows request rate and outbox backlog.
- [x] `make check` is green.
