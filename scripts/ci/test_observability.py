import re
import unittest
from pathlib import Path

import check_observability

REPO = Path(__file__).resolve().parents[2]

BASE_VALUES = """\
otel:
  endpoint: "http://otel-collector.observability.svc.cluster.local:4317"
"""

BASE_OBS_RENDER = """\
apiVersion: v1
kind: Secret
metadata:
  name: grafana-admin
data:
  admin-user: YWRtaW4=
  admin-password: c2VjcmV0
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: otel-collector-config
data:
  config.yaml: |
    receivers:
      otlp:
        protocols:
          grpc:
            endpoint: 0.0.0.0:4317
    exporters:
      otlp/jaeger:
        endpoint: jaeger:4317
        tls:
          insecure: true
      prometheus:
        endpoint: 0.0.0.0:8889
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: prometheus-config
data:
  prometheus.yml: |
    rule_files:
      - /etc/prometheus/alerts.yaml
    scrape_configs:
      - job_name: ingest-api
        dns_sd_configs:
          - names: ["stratum-stratum-api-metrics.stratum.svc.cluster.local"]
            type: A
            port: 9090
        relabel_configs:
          - source_labels: [__meta_dns_name]
            regex: '([^.]+)(?:\..*)?'
            replacement: '$1'
            target_label: service
      - job_name: outbox-relay
        dns_sd_configs:
          - names: ["stratum-stratum-relay-metrics.stratum.svc.cluster.local"]
            type: A
            port: 9090
        relabel_configs:
          - source_labels: [__meta_dns_name]
            regex: '([^.]+)(?:\..*)?'
            replacement: '$1'
            target_label: service
      - job_name: ai-worker
        dns_sd_configs:
          - names: ["stratum-stratum-worker-metrics.stratum.svc.cluster.local"]
            type: A
            port: 9090
        relabel_configs:
          - source_labels: [__meta_dns_name]
            regex: '([^.]+)(?:\..*)?'
            replacement: '$1'
            target_label: service
      - job_name: otel-collector
        static_configs:
          - targets: ["otel-collector.observability.svc.cluster.local:8889"]
      - job_name: cert-manager
        metrics_path: /metrics
        static_configs:
          - targets: ["cert-manager.cert-manager.svc.cluster.local:9402"]
    alerting:
      alertmanagers:
        - static_configs:
            - targets: ["alertmanager.observability.svc.cluster.local:9093"]
  alerts.yaml: |
    groups:
      - name: stratum-slo
        rules:
          - alert: IngestAvailabilityBurnRate
            expr: sum(rate(ingest_requests_total{status="5xx"}[5m])) > 0.001
          - alert: SearchLatencyHigh
            expr: search_request_duration_seconds_bucket
          - alert: DlqPoisonRateHigh
            expr: dlq_messages_total
          - alert: OutboxBacklogStuck
            expr: outbox_unpublished_count > 100
          - alert: Ingest5xxResponsesHigh
            expr: sum(rate(ingest_requests_total{status="5xx"}[5m])) > 0.05
          - alert: AuthOverloadedHigh
            expr: sum(rate(auth_overloaded_total[5m])) > 0.05
          - alert: PublicCertificateExpirySoon
            expr: (certmanager_certificate_expiration_timestamp_seconds - time()) < 14 * 86400
---
apiVersion: v1
kind: Secret
metadata:
  name: alertmanager-config
type: Opaque
stringData:
  alertmanager.yml: |
    route:
      receiver: default
    receivers:
      - name: default
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: grafana-datasources
data:
  default.yaml: |
    apiVersion: 1
    datasources:
      - name: Prometheus
        url: http://prometheus:9090
      - name: Jaeger
        url: http://jaeger:16686
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: grafana-dashboards
data:
  default.yaml: |
    apiVersion: 1
    providers:
      - name: stratum
        folder: Stratum
        options:
          path: /var/lib/grafana/dashboards
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: grafana-dashboard
data:
  stratum.json: |
    {
      "title": "Stratum pipeline",
      "uid": "stratum-pipeline",
      "panels": [
        {"title": "Ingest requests by status"},
        {"title": "Outbox backlog"},
        {"title": "Worker processing p95"},
        {"title": "Indexed vs failed documents"},
        {"title": "Search p95 (API side)"},
        {"title": "DLQ messages"}
      ]
    }
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: otel-collector
spec:
  template:
    spec:
      containers:
        - name: otel-collector
          image: "otel/opentelemetry-collector-contrib:0.130.0"
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: jaeger
spec:
  template:
    spec:
      containers:
        - name: jaeger
          image: "jaegertracing/all-in-one:1.62.0"
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: prometheus
spec:
  template:
    spec:
      containers:
        - name: prometheus
          image: "prom/prometheus:v3.1.0"
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: alertmanager
spec:
  template:
    spec:
      containers:
        - name: alertmanager
          image: "prom/alertmanager:v0.28.1"
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: grafana
spec:
  template:
    spec:
      containers:
        - name: grafana
          image: "grafana/grafana:11.4.0"
          env:
            - name: GF_SECURITY_ADMIN_PASSWORD
              valueFrom:
                secretKeyRef:
                  name: grafana-admin
                  key: admin-password
---
apiVersion: v1
kind: Service
metadata:
  name: otel-collector
spec:
  ports:
    - name: otlp-grpc
      port: 4317
---
apiVersion: v1
kind: Service
metadata:
  name: jaeger
spec:
  ports:
    - name: query-http
      port: 16686
---
apiVersion: v1
kind: Service
metadata:
  name: prometheus
spec:
  ports:
    - name: http
      port: 9090
---
apiVersion: v1
kind: Service
metadata:
  name: alertmanager
spec:
  ports:
    - name: http
      port: 9093
---
apiVersion: v1
kind: Service
metadata:
  name: grafana
spec:
  ports:
    - name: http
      port: 3000
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: otel-collector
spec:
  policyTypes: ["Ingress", "Egress"]
  ingress:
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: stratum
          podSelector:
            matchLabels:
              app.kubernetes.io/name: stratum
      ports:
        - protocol: TCP
          port: 4317
        - protocol: TCP
          port: 4318
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
          podSelector:
            matchLabels:
              app.kubernetes.io/component: prometheus
      ports:
        - protocol: TCP
          port: 8889
  egress:
    - ports:
        - protocol: UDP
          port: 53
        - protocol: TCP
          port: 53
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
          podSelector:
            matchLabels:
              app.kubernetes.io/component: jaeger
      ports:
        - protocol: TCP
          port: 4317
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: jaeger
spec:
  policyTypes: ["Ingress", "Egress"]
  ingress:
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
          podSelector:
            matchLabels:
              app.kubernetes.io/component: grafana
      ports:
        - protocol: TCP
          port: 16686
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
          podSelector:
            matchLabels:
              app.kubernetes.io/component: otel-collector
      ports:
        - protocol: TCP
          port: 4317
  egress:
    - ports:
        - protocol: UDP
          port: 53
        - protocol: TCP
          port: 53
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: prometheus
spec:
  policyTypes: ["Ingress", "Egress"]
  ingress:
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
          podSelector:
            matchLabels:
              app.kubernetes.io/component: grafana
      ports:
        - protocol: TCP
          port: 9090
  egress:
    - ports:
        - protocol: UDP
          port: 53
        - protocol: TCP
          port: 53
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: stratum
          podSelector:
            matchLabels:
              app.kubernetes.io/name: stratum
      ports:
        - protocol: TCP
          port: 9090
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
          podSelector:
            matchLabels:
              app.kubernetes.io/component: otel-collector
      ports:
        - protocol: TCP
          port: 8889
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
          podSelector:
            matchLabels:
              app.kubernetes.io/component: alertmanager
      ports:
        - protocol: TCP
          port: 9093
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: cert-manager
      ports:
        - protocol: TCP
          port: 9402
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: alertmanager
spec:
  policyTypes: ["Ingress", "Egress"]
  ingress:
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
          podSelector:
            matchLabels:
              app.kubernetes.io/component: prometheus
      ports:
        - protocol: TCP
          port: 9093
  egress:
    - ports:
        - protocol: UDP
          port: 53
        - protocol: TCP
          port: 53
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: grafana
spec:
  policyTypes: ["Ingress", "Egress"]
  ingress: []
  egress:
    - ports:
        - protocol: UDP
          port: 53
        - protocol: TCP
          port: 53
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
          podSelector:
            matchLabels:
              app.kubernetes.io/component: prometheus
      ports:
        - protocol: TCP
          port: 9090
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
          podSelector:
            matchLabels:
              app.kubernetes.io/component: jaeger
      ports:
        - protocol: TCP
          port: 16686
"""

BASE_APP_RENDER = """\
apiVersion: v1
kind: Service
metadata:
  name: stratum-stratum-api-metrics
spec:
  clusterIP: None
  publishNotReadyAddresses: true
  ports:
    - name: metrics
      port: 9090
      targetPort: metrics
---
apiVersion: v1
kind: Service
metadata:
  name: stratum-stratum-relay-metrics
spec:
  clusterIP: None
  publishNotReadyAddresses: true
  ports:
    - name: metrics
      port: 9090
      targetPort: metrics
---
apiVersion: v1
kind: Service
metadata:
  name: stratum-stratum-worker-metrics
spec:
  clusterIP: None
  publishNotReadyAddresses: true
  ports:
    - name: metrics
      port: 9090
      targetPort: metrics
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: stratum-stratum-api
spec:
  policyTypes: ["Ingress", "Egress"]
  ingress:
    - ports:
        - protocol: TCP
          port: 8080
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
      ports:
        - protocol: TCP
          port: 9090
  egress:
    - ports:
        - protocol: UDP
          port: 53
        - protocol: TCP
          port: 53
    - ports:
        - protocol: TCP
          port: 4317
        - protocol: TCP
          port: 4318
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: stratum-stratum-relay
spec:
  policyTypes: ["Ingress", "Egress"]
  ingress:
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
      ports:
        - protocol: TCP
          port: 9090
  egress:
    - ports:
        - protocol: UDP
          port: 53
        - protocol: TCP
          port: 53
    - ports:
        - protocol: TCP
          port: 4317
        - protocol: TCP
          port: 4318
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: stratum-stratum-worker
spec:
  policyTypes: ["Ingress", "Egress"]
  ingress:
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
      ports:
        - protocol: TCP
          port: 9090
  egress:
    - ports:
        - protocol: UDP
          port: 53
        - protocol: TCP
          port: 53
    - ports:
        - protocol: TCP
          port: 4317
        - protocol: TCP
          port: 4318
"""


def policy_block(render, name):
    marker = "kind: NetworkPolicy\nmetadata:\n  name: " + name + "\n"
    start = render.index(marker)
    end = render.find("\n---\n", start)
    if end == -1:
        end = len(render)
    else:
        end += 1
    return render[start:end]


def mutate_policy(render, name, old, new):
    marker = "kind: NetworkPolicy\nmetadata:\n  name: " + name + "\n"
    start = render.index(marker)
    end = render.find("\n---\n", start)
    if end == -1:
        end = len(render)
    else:
        end += 1
    block = render[start:end]
    changed = block.replace(old, new, 1)
    if changed == block:
        raise AssertionError(f"policy fixture text not found in {name}: {old!r}")
    return render[:start] + changed + render[end:]


def scrape_job_block(render, job):
    marker = "      - job_name: " + job + "\n"
    start = render.index(marker)
    end = len(render)
    for other in ("ingest-api", "outbox-relay", "ai-worker", "otel-collector", "cert-manager"):
        if other == job:
            continue
        position = render.find("      - job_name: " + other + "\n", start + 1)
        if position != -1:
            end = min(end, position)
    alerting = render.find("\n    alerting:", start)
    if alerting != -1:
        end = min(end, alerting)
    return render[start:end]


def mutate_job(render, job, old, new):
    block = scrape_job_block(render, job)
    changed = block.replace(old, new, 1)
    if changed == block:
        raise AssertionError(f"job fixture text not found in {job}: {old!r}")
    return render.replace(block, changed, 1)


def webhook_render():
    render = BASE_OBS_RENDER.replace(
        "      receiver: default\n", "      receiver: webhook\n", 1
    )
    render = render.replace(
        "    receivers:\n      - name: default\n",
        "    receivers:\n"
        "      - name: default\n"
        "      - name: webhook\n"
        "        webhook_configs:\n"
        '          - url: "https://alerts.example.test/stratum"\n'
        "            send_resolved: true\n",
        1,
    )
    dns = """\
  egress:
    - ports:
        - protocol: UDP
          port: 53
        - protocol: TCP
          port: 53
"""
    public = dns + """\
    - to:
        - ipBlock:
            cidr: 0.0.0.0/0
            except:
              - 10.0.0.0/8
              - 172.16.0.0/12
              - 192.168.0.0/16
              - 169.254.0.0/16
      ports:
        - protocol: TCP
          port: 443
"""
    return mutate_policy(render, "alertmanager", dns, public)


class ObservabilityChartTest(unittest.TestCase):
    def test_chart_sources_and_values_pass(self):
        self.assertEqual([], check_observability.check_chart_sources(REPO))

    def test_rendered_stack_passes(self):
        self.assertEqual(
            [],
            check_observability.check_observability_render(
                BASE_OBS_RENDER, BASE_VALUES
            ),
        )

    def test_missing_collector_service_is_rejected(self):
        render = BASE_OBS_RENDER.replace(
            """\
apiVersion: v1
kind: Service
metadata:
  name: otel-collector
""",
            """\
apiVersion: v1
kind: Service
metadata:
  name: otel-collector-old
""",
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("otel-collector" in error and "Service" in error for error in errors),
            errors,
        )

    def test_missing_slo_rule_is_rejected(self):
        render = BASE_OBS_RENDER.replace("SearchLatencyHigh", "SearchLatencyLow")
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("SearchLatencyHigh" in error for error in errors), errors
        )

    def test_public_edge_alert_rules_are_required(self):
        for alert in (
            "Ingest5xxResponsesHigh",
            "AuthOverloadedHigh",
            "PublicCertificateExpirySoon",
        ):
            with self.subTest(alert=alert):
                errors = check_observability.check_observability_render(
                    BASE_OBS_RENDER.replace(alert, "RemovedAlert"), BASE_VALUES
                )
                self.assertTrue(
                    any(alert in error and "missing" in error for error in errors),
                    errors,
                )

    def test_edge_alert_rules_use_the_edge_metrics(self):
        cases = (
            (
                "AuthOverloadedHigh",
                "auth_overloaded_total",
                "other_total",
            ),
            (
                "Ingest5xxResponsesHigh",
                'expr: sum(rate(ingest_requests_total{status="5xx"}[5m])) > 0.05',
                'expr: sum(rate(ingest_requests_total{status="4xx"}[5m])) > 0.05',
            ),
            (
                "PublicCertificateExpirySoon",
                "certmanager_certificate_expiration_timestamp_seconds",
                "certificate_expired_metric",
            ),
        )
        for alert, old, new in cases:
            with self.subTest(alert=alert):
                render = BASE_OBS_RENDER.replace(old, new, 1)
                self.assertNotEqual(BASE_OBS_RENDER, render)
                errors = check_observability.check_observability_render(
                    render, BASE_VALUES
                )
                self.assertTrue(
                    any(alert in error for error in errors), errors
                )

    def test_cert_manager_scrape_job_is_required(self):
        render = BASE_OBS_RENDER.replace(
            "      - job_name: cert-manager\n", "      - job_name: other\n"
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("cert-manager" in error and "job" in error for error in errors),
            errors,
        )

    def test_cert_manager_scrape_target_is_required(self):
        render = BASE_OBS_RENDER.replace(
            "cert-manager.cert-manager.svc.cluster.local:9402",
            "cert-manager.other.svc.cluster.local:9402",
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("cert-manager" in error and "9402" in error for error in errors),
            errors,
        )

    def test_cert_manager_egress_flow_is_required(self):
        render = BASE_OBS_RENDER.replace("port: 9402", "port: 9403")
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any(
                "prometheus -> cert-manager" in error and "9402" in error
                for error in errors
            ),
            errors,
        )

    def test_alertmanager_webhook_render_passes(self):
        self.assertEqual(
            [],
            check_observability.check_observability_render(
                webhook_render(), BASE_VALUES, webhook_enabled=True
            ),
        )

    def test_default_render_rejects_webhook_receiver(self):
        errors = check_observability.check_observability_render(
            webhook_render(), BASE_VALUES
        )
        self.assertTrue(
            any("webhook" in error and "alertmanager-config" in error for error in errors),
            errors,
        )

    def test_default_render_rejects_public_alertmanager_egress(self):
        render = webhook_render().replace(
            "      receiver: webhook\n", "      receiver: default\n", 1
        )
        render = render.replace(
            "      - name: webhook\n"
            "        webhook_configs:\n"
            '          - url: "https://alerts.example.test/stratum"\n'
            "            send_resolved: true\n",
            "",
            1,
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("public" in error and "alertmanager" in error for error in errors),
            errors,
        )

    def test_webhook_render_requires_https_url(self):
        render = webhook_render().replace(
            "https://alerts.example.test/stratum",
            "http://alerts.example.test/stratum",
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES, webhook_enabled=True
        )
        self.assertTrue(
            any("https" in error and "webhook" in error for error in errors),
            errors,
        )

    def test_webhook_render_requires_resolved_notifications(self):
        render = webhook_render().replace("send_resolved: true", "send_resolved: false")
        errors = check_observability.check_observability_render(
            render, BASE_VALUES, webhook_enabled=True
        )
        self.assertTrue(
            any("send_resolved" in error for error in errors), errors
        )

    def test_webhook_render_requires_public_egress_exclusions(self):
        render = webhook_render().replace("              - 169.254.0.0/16\n", "", 1)
        errors = check_observability.check_observability_render(
            render, BASE_VALUES, webhook_enabled=True
        )
        self.assertTrue(
            any("169.254.0.0/16" in error for error in errors), errors
        )

    def test_webhook_render_allows_only_https_port(self):
        render = webhook_render().replace("          port: 443", "          port: 80")
        errors = check_observability.check_observability_render(
            render, BASE_VALUES, webhook_enabled=True
        )
        self.assertTrue(
            any("443" in error and "alertmanager" in error for error in errors),
            errors,
        )

    def test_missing_dashboard_panel_is_rejected(self):
        render = BASE_OBS_RENDER.replace(
            "Ingest requests by status", "Other panel"
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("Ingest requests by status" in error for error in errors), errors
        )

    def test_missing_prometheus_target_is_rejected(self):
        render = BASE_OBS_RENDER.replace(
            "stratum-stratum-relay-metrics.stratum.svc.cluster.local",
            "relay:9090",
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("stratum-stratum-relay-metrics" in error for error in errors), errors
        )

    def test_missing_dns_discovery_is_rejected(self):
        render = BASE_OBS_RENDER.replace("dns_sd_configs:", "static_configs:")
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(any("DNS" in error for error in errors), errors)

    def test_missing_network_policy_is_rejected(self):
        render = BASE_OBS_RENDER.replace(
            "kind: NetworkPolicy\nmetadata:\n  name: jaeger",
            "kind: NetworkPolicy\nmetadata:\n  name: jaeger-old",
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("NetworkPolicy jaeger" in error for error in errors), errors
        )

    def test_unrestricted_network_policy_is_rejected(self):
        render = BASE_OBS_RENDER.replace(
            "  ingress: []\n",
            "  ingress:\n    - from: []\n",
            1,
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("from must not allow every source" in error for error in errors),
            errors,
        )

    def test_network_policy_missing_egress_is_rejected(self):
        render = BASE_OBS_RENDER.replace("  egress:\n", "  egress-old:\n")
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("NetworkPolicy" in error and "egress" in error for error in errors),
            errors,
        )

    def test_network_policy_missing_flow_port_is_rejected(self):
        render = BASE_OBS_RENDER.replace("port: 9093", "port: 9999")
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("NetworkPolicy alertmanager" in error and "9093" in error for error in errors),
            errors,
        )

    def test_app_to_collector_ingress_flows_are_required(self):
        app_ingress = """\
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: stratum
          podSelector:
            matchLabels:
              app.kubernetes.io/name: stratum
      ports:
        - protocol: TCP
          port: 4317
        - protocol: TCP
          port: 4318
"""
        render = mutate_policy(
            BASE_OBS_RENDER, "otel-collector", app_ingress, ""
        )
        render = mutate_policy(
            render,
            "otel-collector",
            """\
  egress:
""",
            """\
  egress:
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: stratum
          podSelector:
            matchLabels:
              app.kubernetes.io/name: stratum
      ports:
        - protocol: TCP
          port: 4317
        - protocol: TCP
          port: 4318
""",
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("ingress flow app -> collector (TCP 4317)" in error for error in errors),
            errors,
        )
        self.assertTrue(
            any("ingress flow app -> collector (TCP 4318)" in error for error in errors),
            errors,
        )

    def test_prometheus_to_app_egress_flow_is_required(self):
        old = """\
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: stratum
          podSelector:
            matchLabels:
              app.kubernetes.io/name: stratum
      ports:
        - protocol: TCP
          port: 9090
"""
        render = mutate_policy(
            BASE_OBS_RENDER, "prometheus", old, old.replace("port: 9090", "port: 8080")
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("egress flow prometheus -> app (TCP 9090)" in error for error in errors),
            errors,
        )

    def test_prometheus_egress_flow_ports_are_bound_to_peers(self):
        collector = """\
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
          podSelector:
            matchLabels:
              app.kubernetes.io/component: otel-collector
      ports:
        - protocol: TCP
          port: 8889
"""
        alertmanager = """\
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
          podSelector:
            matchLabels:
              app.kubernetes.io/component: alertmanager
      ports:
        - protocol: TCP
          port: 9093
"""
        render = mutate_policy(BASE_OBS_RENDER, "prometheus", collector, collector.replace("8889", "9093"))
        render = mutate_policy(render, "prometheus", alertmanager, alertmanager.replace("9093", "8889"))
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("egress flow prometheus -> collector (TCP 8889)" in error for error in errors),
            errors,
        )
        self.assertTrue(
            any("egress flow prometheus -> alertmanager (TCP 9093)" in error for error in errors),
            errors,
        )

    def test_grafana_egress_flow_ports_are_bound_to_peers(self):
        prometheus = """\
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
          podSelector:
            matchLabels:
              app.kubernetes.io/component: prometheus
      ports:
        - protocol: TCP
          port: 9090
"""
        jaeger = """\
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
          podSelector:
            matchLabels:
              app.kubernetes.io/component: jaeger
      ports:
        - protocol: TCP
          port: 16686
"""
        render = mutate_policy(BASE_OBS_RENDER, "grafana", prometheus, prometheus.replace("9090", "16686"))
        render = mutate_policy(render, "grafana", jaeger, jaeger.replace("16686", "9090"))
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("egress flow grafana -> prometheus (TCP 9090)" in error for error in errors),
            errors,
        )
        self.assertTrue(
            any("egress flow grafana -> jaeger (TCP 16686)" in error for error in errors),
            errors,
        )

    def test_jaeger_ingress_flow_ports_are_bound_to_peers(self):
        grafana = """\
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
          podSelector:
            matchLabels:
              app.kubernetes.io/component: grafana
      ports:
        - protocol: TCP
          port: 16686
"""
        collector = """\
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
          podSelector:
            matchLabels:
              app.kubernetes.io/component: otel-collector
      ports:
        - protocol: TCP
          port: 4317
"""
        render = mutate_policy(BASE_OBS_RENDER, "jaeger", grafana, grafana.replace("16686", "4317"))
        render = mutate_policy(render, "jaeger", collector, collector.replace("4317", "16686"))
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("ingress flow grafana -> jaeger (TCP 16686)" in error for error in errors),
            errors,
        )
        self.assertTrue(
            any("ingress flow collector -> jaeger (TCP 4317)" in error for error in errors),
            errors,
        )

    def test_collector_egress_to_jaeger_flow_is_required(self):
        old = """\
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
          podSelector:
            matchLabels:
              app.kubernetes.io/component: jaeger
      ports:
        - protocol: TCP
          port: 4317
"""
        render = mutate_policy(
            BASE_OBS_RENDER,
            "otel-collector",
            old,
            old.replace("port: 4317", "port: 4318"),
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("egress flow collector -> jaeger (TCP 4317)" in error for error in errors),
            errors,
        )

    def test_internal_destination_ingress_flows_are_required(self):
        collector = """\
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
          podSelector:
            matchLabels:
              app.kubernetes.io/component: prometheus
      ports:
        - protocol: TCP
          port: 8889
"""
        alertmanager = """\
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
          podSelector:
            matchLabels:
              app.kubernetes.io/component: prometheus
      ports:
        - protocol: TCP
          port: 9093
"""
        prometheus = """\
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
          podSelector:
            matchLabels:
              app.kubernetes.io/component: grafana
      ports:
        - protocol: TCP
          port: 9090
"""
        render = mutate_policy(
            BASE_OBS_RENDER, "otel-collector", collector, collector.replace("8889", "8890")
        )
        render = mutate_policy(
            render, "alertmanager", alertmanager, alertmanager.replace("9093", "9094")
        )
        render = mutate_policy(
            render, "prometheus", prometheus, prometheus.replace("9090", "9091")
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        for message in (
            "ingress flow prometheus -> collector (TCP 8889)",
            "ingress flow prometheus -> alertmanager (TCP 9093)",
            "ingress flow grafana -> prometheus (TCP 9090)",
        ):
            self.assertTrue(
                any(message in error for error in errors), (message, errors)
            )

    def test_dns_egress_flow_is_required_for_every_policy(self):
        dns_rule = """\
    - ports:
        - protocol: UDP
          port: 53
        - protocol: TCP
          port: 53
"""
        for name in check_observability.REQUIRED_DEPLOYMENTS:
            with self.subTest(policy=name):
                render = mutate_policy(BASE_OBS_RENDER, name, dns_rule, "")
                errors = check_observability.check_observability_render(
                    render, BASE_VALUES
                )
                self.assertTrue(
                    any(f"NetworkPolicy {name}" in error and "DNS (UDP 53)" in error for error in errors),
                    errors,
                )
                self.assertTrue(
                    any(f"NetworkPolicy {name}" in error and "DNS (TCP 53)" in error for error in errors),
                    errors,
                )

    def test_empty_ingress_is_deny_all_not_allow_all(self):
        block = policy_block(BASE_OBS_RENDER, "jaeger")
        changed = re.sub(
            r"(?ms)(^  ingress:\n).*?(^  egress:)",
            r"\1  ingress: []\n\2",
            block,
        )
        self.assertNotEqual(block, changed)
        render = BASE_OBS_RENDER.replace(block, changed, 1)
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("ingress flow grafana -> jaeger (TCP 16686)" in error for error in errors),
            errors,
        )
        self.assertFalse(any("allow every source" in error for error in errors), errors)

    def test_grafana_pod_ingress_is_denied(self):
        render = mutate_policy(
            BASE_OBS_RENDER,
            "grafana",
            "  ingress: []\n",
            """\
  ingress:
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
""",
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("NetworkPolicy grafana: pod ingress must be denied" in error for error in errors),
            errors,
        )

    def test_policy_types_isolation_is_required(self):
        render = mutate_policy(
            BASE_OBS_RENDER,
            "grafana",
            'policyTypes: ["Ingress", "Egress"]',
            'policyTypes: ["Egress"]',
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("policyTypes must include Ingress" in error for error in errors),
            errors,
        )

    def test_missing_peer_on_collector_ingress_is_rejected(self):
        render = mutate_policy(
            BASE_OBS_RENDER,
            "otel-collector",
            """\
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: stratum
          podSelector:
            matchLabels:
              app.kubernetes.io/name: stratum
      ports:
        - protocol: TCP
          port: 4317
        - protocol: TCP
          port: 4318
""",
            """\
    - ports:
        - protocol: TCP
          port: 4317
        - protocol: TCP
          port: 4318
""",
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("ingress flow app -> collector (TCP 4317)" in error for error in errors),
            errors,
        )

    def test_ingest_api_job_requires_service_relabel(self):
        render = mutate_job(
            BASE_OBS_RENDER, "ingest-api", "relabel_configs:", "relabel_disabled:"
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("job ingest-api" in error and "service" in error for error in errors),
            errors,
        )

    def test_relabel_must_strip_dns_suffix_from_service(self):
        render = mutate_job(
            BASE_OBS_RENDER,
            "ingest-api",
            "            regex: '([^.]+)(?:\\..*)?'\n            replacement: '$1'\n",
            "",
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("job ingest-api" in error and "service" in error for error in errors),
            errors,
        )

    def test_outbox_relay_job_requires_dns_sd_configs(self):
        render = mutate_job(
            BASE_OBS_RENDER, "outbox-relay", "dns_sd_configs:", "static_configs:"
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("job outbox-relay" in error and "DNS" in error for error in errors),
            errors,
        )

    def test_ai_worker_job_requires_type_a_and_port_9090(self):
        render = mutate_job(BASE_OBS_RENDER, "ai-worker", "type: A", "type: SRV")
        render = mutate_job(render, "ai-worker", "port: 9090", "port: 9091")
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("job ai-worker" in error and "A" in error for error in errors),
            errors,
        )
        self.assertTrue(
            any("job ai-worker" in error and "9090" in error for error in errors),
            errors,
        )

    def test_each_app_job_names_its_own_metrics_service(self):
        targets = {
            "ingest-api": "stratum-stratum-api-metrics.stratum.svc.cluster.local",
            "outbox-relay": "stratum-stratum-relay-metrics.stratum.svc.cluster.local",
            "ai-worker": "stratum-stratum-worker-metrics.stratum.svc.cluster.local",
        }
        for job, target in targets.items():
            with self.subTest(job=job):
                render = mutate_job(BASE_OBS_RENDER, job, target, "wrong-metrics.stratum.svc.cluster.local")
                errors = check_observability.check_observability_render(
                    render, BASE_VALUES
                )
                self.assertTrue(
                    any(f"job {job}" in error and target in error for error in errors),
                    errors,
                )

    def test_grafana_password_hash_annotation_is_rejected(self):
        render = BASE_OBS_RENDER.replace(
            """\
metadata:
  name: grafana
spec:
  template:
    spec:
""",
            """\
metadata:
  name: grafana
spec:
  template:
    metadata:
      annotations:
        checksum/admin-password: abc
    spec:
""",
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("password hash" in error for error in errors), errors
        )

    def test_missing_alertmanager_service_is_rejected(self):
        render = BASE_OBS_RENDER.replace(
            """\
apiVersion: v1
kind: Service
metadata:
  name: alertmanager
""",
            """\
apiVersion: v1
kind: Service
metadata:
  name: alertmanager-old
""",
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("alertmanager" in error and "Service" in error for error in errors),
            errors,
        )

    def test_missing_alertmanager_receiver_is_rejected(self):
        render = BASE_OBS_RENDER.replace("receiver: default", "receiver: other")
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("alertmanager-config" in error for error in errors), errors
        )

    def test_alertmanager_config_must_be_a_secret(self):
        render = BASE_OBS_RENDER.replace(
            "kind: Secret\nmetadata:\n  name: alertmanager-config",
            "kind: ConfigMap\nmetadata:\n  name: alertmanager-config",
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("alertmanager-config" in error and "Secret" in error for error in errors),
            errors,
        )

    def test_default_render_rejects_peerless_alertmanager_egress(self):
        dns = """\
  egress:
    - ports:
        - protocol: UDP
          port: 53
        - protocol: TCP
          port: 53
"""
        peerless = """\
  egress:
    - ports:
        - protocol: TCP
          port: 443
"""
        render = mutate_policy(BASE_OBS_RENDER, "alertmanager", dns, peerless)
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("public" in error and "alertmanager" in error for error in errors),
            errors,
        )

    def test_webhook_render_rejects_peerless_alertmanager_egress(self):
        dns = """\
  egress:
    - ports:
        - protocol: UDP
          port: 53
        - protocol: TCP
          port: 53
"""
        peerless = dns + """\
    - ports:
        - protocol: TCP
          port: 443
"""
        render = mutate_policy(webhook_render(), "alertmanager", dns, peerless)
        errors = check_observability.check_observability_render(
            render, BASE_VALUES, webhook_enabled=True
        )
        self.assertTrue(
            any("public" in error and "alertmanager" in error and "ipBlock" in error for error in errors),
            errors,
        )

    def test_missing_prometheus_alertmanager_target_is_rejected(self):
        render = BASE_OBS_RENDER.replace(
            "alertmanager.observability.svc.cluster.local:9093",
            "alertmanager:9093",
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("alertmanager" in error and "target" in error for error in errors),
            errors,
        )

    def test_plaintext_grafana_password_is_rejected(self):
        render = BASE_OBS_RENDER.replace(
            """\
            - name: GF_SECURITY_ADMIN_PASSWORD
              valueFrom:
                secretKeyRef:
                  name: grafana-admin
                  key: admin-password
""",
            """\
            - name: GF_SECURITY_ADMIN_PASSWORD
              value: admin
""",
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(
            any("GF_SECURITY_ADMIN_PASSWORD" in error for error in errors), errors
        )

    def test_ingress_is_rejected(self):
        render = BASE_OBS_RENDER + """\
---
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: grafana
"""
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(any("Ingress" in error for error in errors), errors)

    def test_latest_image_tag_is_rejected(self):
        render = BASE_OBS_RENDER.replace(
            "prom/prometheus:v3.1.0", "prom/prometheus:latest"
        )
        errors = check_observability.check_observability_render(
            render, BASE_VALUES
        )
        self.assertTrue(any("latest" in error for error in errors), errors)

    def test_values_endpoint_must_match_collector_service(self):
        values = BASE_VALUES.replace(
            "otel-collector.observability.svc.cluster.local:4317",
            "collector.other.svc.cluster.local:4317",
        )
        errors = check_observability.check_values_aks(values)
        self.assertTrue(any("otel.endpoint" in error for error in errors), errors)


class AppMetricsRenderTest(unittest.TestCase):
    def test_current_app_render_passes(self):
        self.assertEqual(
            [], check_observability.check_app_render(BASE_APP_RENDER, BASE_VALUES)
        )

    def test_missing_worker_metrics_service_is_rejected(self):
        render = BASE_APP_RENDER.replace(
            """\
apiVersion: v1
kind: Service
metadata:
  name: stratum-stratum-worker-metrics
""",
            """\
apiVersion: v1
kind: Service
metadata:
  name: stratum-stratum-worker-disabled
""",
        )
        errors = check_observability.check_app_render(render, BASE_VALUES)
        self.assertTrue(
            any("stratum-stratum-worker" in error for error in errors), errors
        )

    def test_non_headless_metrics_service_is_rejected(self):
        render = BASE_APP_RENDER.replace(
            "clusterIP: None", "clusterIP: 10.0.0.10", 1
        )
        errors = check_observability.check_app_render(render, BASE_VALUES)
        self.assertTrue(any("headless" in error for error in errors), errors)

    def test_not_ready_metrics_service_addresses_are_rejected(self):
        render = BASE_APP_RENDER.replace(
            "publishNotReadyAddresses: true",
            "publishNotReadyAddresses: false",
        )
        errors = check_observability.check_app_render(render, BASE_VALUES)
        self.assertTrue(any("not-ready" in error for error in errors), errors)

    def test_missing_observability_ingress_is_rejected(self):
        render = BASE_APP_RENDER.replace(
            "kubernetes.io/metadata.name: observability",
            "kubernetes.io/metadata.name: other",
        )
        errors = check_observability.check_app_render(render, BASE_VALUES)
        self.assertTrue(
            any("observability" in error and "9090" in error for error in errors),
            errors,
        )

    def test_missing_collector_egress_is_rejected(self):
        render = BASE_APP_RENDER.replace(
            "port: 4317", "port: 4318"
        )
        errors = check_observability.check_app_render(render, BASE_VALUES)
        self.assertTrue(any("4317" in error for error in errors), errors)

    def test_missing_collector_egress_4318_is_rejected(self):
        render = BASE_APP_RENDER.replace("        - protocol: TCP\n          port: 4318\n", "")
        errors = check_observability.check_app_render(render, BASE_VALUES)
        self.assertTrue(any("4318" in error for error in errors), errors)

    def test_missing_app_dns_egress_is_rejected(self):
        render = BASE_APP_RENDER.replace("port: 53", "port: 54")
        errors = check_observability.check_app_render(render, BASE_VALUES)
        self.assertTrue(
            any("DNS (UDP 53)" in error for error in errors), errors
        )

    def test_app_policy_types_isolation_is_required(self):
        render = BASE_APP_RENDER.replace(
            '  policyTypes: ["Ingress", "Egress"]',
            '  policyTypes: ["Ingress"]',
            1,
        )
        errors = check_observability.check_app_render(render, BASE_VALUES)
        self.assertTrue(
            any("policyTypes must include Egress" in error for error in errors),
            errors,
        )

    def test_app_prometheus_ingress_flow_direction_is_enforced(self):
        render = BASE_APP_RENDER.replace(
            """\
  ingress:
    - ports:
        - protocol: TCP
          port: 8080
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
      ports:
        - protocol: TCP
          port: 9090
""",
            """\
  ingress:
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
      ports:
        - protocol: TCP
          port: 8080
    - ports:
        - protocol: TCP
          port: 9090
""",
            1,
        )
        errors = check_observability.check_app_render(render, BASE_VALUES)
        self.assertTrue(
            any(
                "ingress flow prometheus -> app (TCP 9090)" in error
                and "observability" in error
                for error in errors
            ),
            errors,
        )

    def test_missing_otel_endpoint_is_rejected(self):
        values = BASE_VALUES.replace(
            "http://otel-collector.observability.svc.cluster.local:4317",
            '""',
        )
        errors = check_observability.check_app_render(BASE_APP_RENDER, values)
        self.assertTrue(any("otel.endpoint" in error for error in errors), errors)


if __name__ == "__main__":
    unittest.main()
