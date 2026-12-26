# 44: Public edge diagnostics and alerts

**What to build:** Add opt-in diagnostics and alerts for the public edge: AGC
access and WAF firewall logs in Log Analytics, an `auth_overloaded` counter
and metric, Prometheus alerts for 5xx responses, authentication overload and
certificate expiry, and an optional Alertmanager webhook receiver.

**Blocked by:** 39, 41

**Status:** done-unverified

**Acceptance criteria:**

- [x] The ingest API exports `auth_overloaded_total`, increments it only when a
      request is rejected with `429 auth_overloaded`, and does not increment it
      for normal requests or other authentication errors.
- [x] Terraform adds `enable_edge_diagnostics` (default `false`), optional
      retention and daily ingestion quota variables, an opt-in Log Analytics
      workspace and one AGC diagnostic setting that enables
      `TrafficControllerAccessLog` and `TrafficControllerFirewallLog`; it does
      not target the WAF policy resource with a diagnostic setting. Outputs
      expose the workspace ID and name when enabled.
- [x] The deploy workflow passes opt-in edge diagnostics settings from
      repository variables and keeps diagnostics off unless enabled.
- [x] `infra/observability/alerts.yaml` adds alert rules for 5xx responses,
      authentication overload (`auth_overloaded_total`) and public certificate
      expiry (`certmanager_certificate_expiration_timestamp_seconds`).
- [x] Prometheus scrapes cert-manager metrics on
      `cert-manager.cert-manager.svc.cluster.local:9402`, and the observability
      NetworkPolicy allows that egress.
- [x] Alertmanager keeps the no-op `default` receiver by default. When an
      HTTPS webhook URL is configured, it routes to a `webhook` receiver with
      resolved notifications and allows only TCP 443 public egress with private
      and link-local ranges excluded; non-HTTPS URLs are rejected. The config,
      including the webhook URL, is stored in a Kubernetes Secret.
- [x] Guardrail scripts and tests cover the new alerts, scrape job, network
      flows, receiver modes, Terraform diagnostics resources and workflow
      wiring. Documentation explains how to opt in, query logs, route alerts and
      what remains unverified against Azure.
- [x] `make check`, guardrail scripts, `helm lint`, rendered chart checks,
      `promtool check rules` and Terraform format/validate checks pass. Live
      Azure log ingestion, alert delivery and webhook delivery are not tested.

**Verification:** 2026-12-22 on `feat/44-public-edge-diagnostics`:

- `make check` passed: Go vet and `go test -race ./...`, AI worker 172 passed
  and 27 skipped, retrieval 18 tests, guardrail 459 tests.
- `check_deploy_workflow.py`, `check_deploy_safety.py`,
  `check_private_access.py`, `check_backup_restore.py`,
  `check_terraform_policy.py`, `terraform fmt -check -recursive`,
  `helm lint infra/observability --namespace observability` and
  `check_observability.py` with default, HTTPS webhook and app renders passed.
- An `http://` Alertmanager webhook URL failed Helm render. `promtool check
  rules` found 7 rules. Terraform 1.15.8 in Docker (`init -backend=false` and
  `validate`) passed; the local Terraform CLI 1.5.7 is below the required
  version.
- Not verified live: Azure AGC diagnostic setting and Log Analytics ingestion
  and table names, in-cluster cert-manager scrape, alert firing and delivery,
  and Alertmanager webhook delivery.

**Merged:** PR #30 (`990883c`) on 2026-12-26; all CI jobs (incl. `terraform`,
`helm`, `drill`, `integration`, `smoke`) and `CodeQL` passed. In-cluster
`cert-manager` (`9402`) scraping is included in ticket 34's Prometheus-targets
check (via PR #33). Live Azure AGC diagnostics ingestion/table names (when
`ENABLE_EDGE_DIAGNOSTICS=true`) and optional Alertmanager HTTPS webhook
delivery (when `ALERT_WEBHOOK_URL` is configured) are optional live checks
when those features are enabled; neither is required for ticket 34's default
deployment path.
