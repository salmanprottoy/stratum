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
            target_label: service
      - job_name: outbox-relay
        dns_sd_configs:
          - names: ["stratum-stratum-relay-metrics.stratum.svc.cluster.local"]
            type: A
            port: 9090
        relabel_configs:
          - source_labels: [__meta_dns_name]
            target_label: service
      - job_name: ai-worker
        dns_sd_configs:
          - names: ["stratum-stratum-worker-metrics.stratum.svc.cluster.local"]
            type: A
            port: 9090
        relabel_configs:
          - source_labels: [__meta_dns_name]
            target_label: service
      - job_name: otel-collector
        static_configs:
          - targets: ["otel-collector.observability.svc.cluster.local:8889"]
    alerting:
      alertmanagers:
        - static_configs:
            - targets: ["alertmanager.observability.svc.cluster.local:9093"]
  alerts.yaml: |
    groups:
      - name: stratum-slo
        rules:
          - alert: IngestAvailabilityBurnRate
          - alert: SearchLatencyHigh
          - alert: DlqPoisonRateHigh
          - alert: OutboxBacklogStuck
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: alertmanager-config
data:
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
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: prometheus
spec:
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
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: alertmanager
spec:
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
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: grafana
spec:
  ingress: []
  egress:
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
        - protocol: TCP
          port: 4317
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: stratum-stratum-relay
spec:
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
        - protocol: TCP
          port: 4317
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: stratum-stratum-worker
spec:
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
        - protocol: TCP
          port: 4317
"""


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
            any("missing egress:" in error for error in errors), errors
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

    def test_missing_otel_endpoint_is_rejected(self):
        values = BASE_VALUES.replace(
            "http://otel-collector.observability.svc.cluster.local:4317",
            '""',
        )
        errors = check_observability.check_app_render(BASE_APP_RENDER, values)
        self.assertTrue(any("otel.endpoint" in error for error in errors), errors)


if __name__ == "__main__":
    unittest.main()
