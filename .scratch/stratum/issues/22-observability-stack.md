# 22: Observability stack

**What to build:** Compose runs the collector, Jaeger, Prometheus and Grafana with a starter dashboard.

**Blocked by:** 21

**Status:** done-unverified

**Verification:** The collector, Jaeger, Prometheus and Grafana run; the trace is visible; all Prometheus targets are up. Grafana has the `Stratum pipeline` dashboard with request-rate and outbox-backlog panels, but I did not open the dashboard.

- [ ] One trace is visible and the dashboard shows request rate and outbox backlog. — not met: the dashboard was not viewed.
- [x] `make check` is green.
