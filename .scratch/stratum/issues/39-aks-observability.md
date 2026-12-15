# 39: AKS observability stack

**What to build:** A Helm chart for the AKS observability stack (OpenTelemetry collector, Jaeger, Prometheus with SLO alert rules and Grafana with the pipeline dashboard), app metrics Services and scrape access, and deploy workflow wiring so the `otel.endpoint` in `values-aks.yaml` exists in the `observability` namespace. Add guardrail tests and docs.

**Blocked by:** 38

**Status:** ready-for-human

**Verification:** The guardrail, render and workflow tests were written first and failed with `ModuleNotFoundError: No module named 'check_observability'`, the old empty `otel.endpoint` overlay and the missing observability deploy step (4 failures and 1 error). A second failing pass covered Alertmanager and the post-deploy verification; a later pass covered the review fixes for per-Pod metrics, NetworkPolicies, release-aware target checks and not-ready Pod discovery. The implementation adds the `infra/observability` chart with the OpenTelemetry collector Service `otel-collector` on port 4317 in the `observability` namespace, Jaeger, Prometheus with `alerts.yaml`, scrape targets and an Alertmanager target, Alertmanager with a default receiver, and Grafana with the existing datasource and dashboard provisioning. The app chart exposes port 9090 through headless `*-metrics` Services with `publishNotReadyAddresses: true`, so Prometheus discovers every API, relay and worker Pod, including Pods that are not ready. The observability NetworkPolicies limit Pod-to-Pod access to the collector, Prometheus, Alertmanager, Grafana and Jaeger. The deploy workflow installs the observability chart with `--atomic` before the app chart, keeps the `values-aks.yaml` collector URL when `OTEL_ENDPOINT` is unset, and verifies the collector Service, `promtool` config and rules, Prometheus rules, Alertmanager and the healthy API and relay target counts against their Deployment replicas. `make check` passes; 111 guardrail tests pass; `helm lint` and `helm template` pass for kind, AKS and observability; the rendered observability manifests contain 22 documents and pass `scripts/ci/check_observability.py`; the AKS overlay keeps the in-cluster endpoint and accepts an explicit override. No Azure credentials were available, so the chart and workflow were not run against AKS. Ticket 34 keeps the live evidence.

- [x] The chart deploy creates `otel-collector.observability.svc.cluster.local:4317`, Jaeger, Prometheus with the SLO alerts, Alertmanager and Grafana with the pipeline dashboard.
- [x] The app chart exposes metrics on port 9090 and allows Prometheus to scrape the API, relay and worker.
- [x] The deploy workflow installs the observability stack before the app chart and keeps the in-cluster OTEL endpoint when `OTEL_ENDPOINT` is unset.
- [x] Guardrail tests pass, and `make check` is green.
- [ ] Run the workflow against Azure and record observability evidence in ticket 34.
