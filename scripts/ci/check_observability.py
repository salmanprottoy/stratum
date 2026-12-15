#!/usr/bin/env python3
"""Static guardrails for the AKS observability stack.

Checks that the observability chart renders the collector Service that
`values-aks.yaml` points at, the Prometheus SLO rules and scrape targets, the
Grafana provisioning and dashboard, and that the app chart exposes metrics and
allows Prometheus to scrape them.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from check_aks_render import doc_name, field, parse_sections, split_documents

REPO = Path(__file__).resolve().parents[2]
DEFAULT_VALUES = REPO / "infra/helm/stratum/values-aks.yaml"
EXPECTED_ENDPOINT = "http://otel-collector.observability.svc.cluster.local:4317"

REQUIRED_DEPLOYMENTS = (
    "otel-collector",
    "jaeger",
    "prometheus",
    "alertmanager",
    "grafana",
)
REQUIRED_SERVICES = {
    "otel-collector": (4317,),
    "jaeger": (16686,),
    "prometheus": (9090,),
    "alertmanager": (9093,),
    "grafana": (3000,),
}
SLO_ALERTS = (
    "IngestAvailabilityBurnRate",
    "SearchLatencyHigh",
    "DlqPoisonRateHigh",
    "OutboxBacklogStuck",
)
DASHBOARD_PANELS = (
    "Ingest requests by status",
    "Outbox backlog",
    "Worker processing p95",
    "Indexed vs failed documents",
    "Search p95 (API side)",
    "DLQ messages",
)
PROMETHEUS_TARGETS = (
    "otel-collector.observability.svc.cluster.local:8889",
)
PROMETHEUS_DNS_TARGETS = (
    "stratum-stratum-api-metrics.stratum.svc.cluster.local",
    "stratum-stratum-relay-metrics.stratum.svc.cluster.local",
    "stratum-stratum-worker-metrics.stratum.svc.cluster.local",
)
APP_SERVICES = (
    "stratum-stratum-api-metrics",
    "stratum-stratum-relay-metrics",
    "stratum-stratum-worker-metrics",
)
APP_NETWORK_POLICIES = (
    "stratum-stratum-api",
    "stratum-stratum-relay",
    "stratum-stratum-worker",
)

POLICY_REQUIRED = {
    "otel-collector": (
        "kubernetes.io/metadata.name: observability",
        "kubernetes.io/metadata.name: stratum",
        "app.kubernetes.io/name: stratum",
        "app.kubernetes.io/component: prometheus",
        "port: 4317",
        "port: 4318",
        "port: 8889",
        "app.kubernetes.io/component: jaeger",
        "egress:",
    ),
    "jaeger": (
        "kubernetes.io/metadata.name: observability",
        "app.kubernetes.io/component: grafana",
        "port: 16686",
        "app.kubernetes.io/component: otel-collector",
        "port: 4317",
        "egress:",
    ),
    "prometheus": (
        "kubernetes.io/metadata.name: observability",
        "app.kubernetes.io/component: grafana",
        "port: 9090",
        "kubernetes.io/metadata.name: stratum",
        "app.kubernetes.io/name: stratum",
        "app.kubernetes.io/component: otel-collector",
        "port: 8889",
        "app.kubernetes.io/component: alertmanager",
        "port: 9093",
        "egress:",
    ),
    "alertmanager": (
        "kubernetes.io/metadata.name: observability",
        "app.kubernetes.io/component: prometheus",
        "port: 9093",
        "egress:",
    ),
    "grafana": (
        "ingress: []",
        "kubernetes.io/metadata.name: observability",
        "app.kubernetes.io/component: prometheus",
        "port: 9090",
        "app.kubernetes.io/component: jaeger",
        "port: 16686",
        "egress:",
    ),
}

CHART_FILES = (
    "infra/observability/Chart.yaml",
    "infra/observability/values.yaml",
    "infra/observability/templates/_helpers.tpl",
    "infra/observability/templates/configmaps.yaml",
    "infra/observability/templates/otel-collector.yaml",
    "infra/observability/templates/jaeger.yaml",
    "infra/observability/templates/prometheus.yaml",
    "infra/observability/templates/alertmanager.yaml",
    "infra/observability/templates/grafana.yaml",
    "infra/observability/templates/grafana-admin-secret.yaml",
    "infra/observability/templates/networkpolicy.yaml",
    "infra/observability/alerts.yaml",
    "infra/observability/grafana-dashboard.json",
    "infra/observability/grafana-datasources.yaml",
    "infra/observability/grafana-dashboards.yaml",
    "infra/observability/otel-collector.yaml",
)


def index_documents(rendered: str) -> Tuple[List[str], Dict[Tuple[str, str], str]]:
    docs = split_documents(rendered)
    index: Dict[Tuple[str, str], str] = {}
    for doc in docs:
        kind = field(doc, "kind") or ""
        name = doc_name(doc)
        index[(kind, name)] = doc
    return docs, index


def check_values_aks(values_text: str) -> List[str]:
    errors: List[str] = []
    otel = parse_sections(values_text).get("otel")
    if otel is None:
        return ["values-aks.yaml: missing otel block"]
    match = re.search(r'(?m)^\s+endpoint:\s*"([^"]*)"\s*$', otel)
    if not match:
        errors.append("values-aks.yaml: otel.endpoint must be a quoted string")
    elif match.group(1) != EXPECTED_ENDPOINT:
        errors.append(
            f"values-aks.yaml: otel.endpoint must be {EXPECTED_ENDPOINT}"
        )
    return errors


def check_images(docs: List[str]) -> List[str]:
    errors: List[str] = []
    for doc in docs:
        if field(doc, "kind") != "Deployment":
            continue
        name = doc_name(doc)
        images = re.findall(
            r'(?m)^\s+image:\s*["\']?([^\s"\']+)["\']?\s*$', doc
        )
        if not images:
            errors.append(f"Deployment {name}: image is missing")
        for image in images:
            base = image.rsplit("/", 1)[-1]
            if ":" not in base:
                errors.append(
                    f"Deployment {name}: image {image} must use a pinned tag, not latest"
                )
                continue
            tag = base.rsplit(":", 1)[1]
            if tag == "latest":
                errors.append(
                    f"Deployment {name}: image {image} must not use the mutable latest tag"
                )
    return errors


def check_observability_render(
    rendered: str, values_text: Optional[str] = None
) -> List[str]:
    errors: List[str] = []
    docs, index = index_documents(rendered)

    if any(field(doc, "kind") == "Ingress" for doc in docs):
        errors.append(
            "Ingress: the observability stack must not render an Ingress"
        )

    for name in REQUIRED_DEPLOYMENTS:
        if ("Deployment", name) not in index:
            errors.append(f"Deployment {name} is missing from the observability render")

    for name in REQUIRED_DEPLOYMENTS:
        policy = index.get(("NetworkPolicy", name))
        if policy is None:
            errors.append(
                f"NetworkPolicy {name} is missing from the observability render"
            )
            continue
        if re.search(r"(?m)^\s+-?\s*from:\s*\[\]\s*$", policy):
            errors.append(
                f"NetworkPolicy {name}: from must not allow every source"
            )
        for fragment in POLICY_REQUIRED.get(name, ()):
            if fragment not in policy:
                errors.append(f"NetworkPolicy {name}: missing {fragment}")

    for name, ports in REQUIRED_SERVICES.items():
        doc = index.get(("Service", name))
        if doc is None:
            errors.append(f"Service {name} is missing from the observability render")
            continue
        for port in ports:
            if not re.search(rf"(?m)^\s+port:\s*{port}\s*$", doc):
                errors.append(f"Service {name}: port {port} is missing")

    secret = index.get(("Secret", "grafana-admin"), "")
    if not secret:
        errors.append("Secret grafana-admin is missing")
    else:
        for key in ("admin-user:", "admin-password:"):
            if key not in secret:
                errors.append(f"Secret grafana-admin: missing {key.rstrip(':')}")

    grafana = index.get(("Deployment", "grafana"), "")
    if grafana:
        if "checksum/admin-password" in grafana:
            errors.append(
                "Deployment grafana: must not expose a password hash in pod annotations"
            )
        if "name: GF_SECURITY_ADMIN_PASSWORD" not in grafana:
            errors.append(
                "Deployment grafana: GF_SECURITY_ADMIN_PASSWORD environment variable is missing"
            )
        elif re.search(
            r"(?m)^\s+- name: GF_SECURITY_ADMIN_PASSWORD\s*\n\s+value:", grafana
        ):
            errors.append(
                "Deployment grafana: GF_SECURITY_ADMIN_PASSWORD must use secretKeyRef, not a plaintext value"
            )
        elif (
            "secretKeyRef" not in grafana
            or "name: grafana-admin" not in grafana
            or "key: admin-password" not in grafana
        ):
            errors.append(
                "Deployment grafana: GF_SECURITY_ADMIN_PASSWORD must reference the grafana-admin Secret key admin-password"
            )

    otel_config = index.get(("ConfigMap", "otel-collector-config"), "")
    if not otel_config:
        errors.append("ConfigMap otel-collector-config is missing")
    else:
        for fragment in ("0.0.0.0:4317", "jaeger:4317", "8889"):
            if fragment not in otel_config:
                errors.append(
                    f"ConfigMap otel-collector-config: missing {fragment}"
                )

    prometheus_config = index.get(("ConfigMap", "prometheus-config"), "")
    if not prometheus_config:
        errors.append("ConfigMap prometheus-config is missing")
    else:
        if "/etc/prometheus/alerts.yaml" not in prometheus_config:
            errors.append(
                "ConfigMap prometheus-config: rule file /etc/prometheus/alerts.yaml is missing"
            )
        for alert in SLO_ALERTS:
            if alert not in prometheus_config:
                errors.append(
                    f"ConfigMap prometheus-config: SLO alert {alert} is missing"
                )
        for target in PROMETHEUS_TARGETS:
            if target not in prometheus_config:
                errors.append(
                    f"ConfigMap prometheus-config: scrape target {target} is missing"
                )
        if "dns_sd_configs:" not in prometheus_config:
            errors.append(
                "ConfigMap prometheus-config: app metrics must use DNS service discovery"
            )
        for target in PROMETHEUS_DNS_TARGETS:
            if target not in prometheus_config:
                errors.append(
                    f"ConfigMap prometheus-config: DNS scrape target {target} is missing"
                )
        if not re.search(r"(?m)^\s+type:\s*A\s*$", prometheus_config):
            errors.append(
                "ConfigMap prometheus-config: DNS service discovery must use A records"
            )
        if not re.search(r"(?m)^\s+port:\s*9090\s*$", prometheus_config):
            errors.append(
                "ConfigMap prometheus-config: app metrics DNS target port 9090 is missing"
            )
        if "alertmanager.observability.svc.cluster.local:9093" not in prometheus_config:
            errors.append(
                "ConfigMap prometheus-config: alertmanager target is missing"
            )

    alertmanager_config = index.get(("ConfigMap", "alertmanager-config"), "")
    if not alertmanager_config:
        errors.append("ConfigMap alertmanager-config is missing")
    elif "receiver: default" not in alertmanager_config:
        errors.append(
            "ConfigMap alertmanager-config: default receiver is missing"
        )

    datasources = index.get(("ConfigMap", "grafana-datasources"), "")
    if not datasources:
        errors.append("ConfigMap grafana-datasources is missing")
    else:
        for url in ("http://prometheus:9090", "http://jaeger:16686"):
            if url not in datasources:
                errors.append(
                    f"ConfigMap grafana-datasources: missing datasource URL {url}"
                )

    dashboards = index.get(("ConfigMap", "grafana-dashboards"), "")
    if not dashboards:
        errors.append("ConfigMap grafana-dashboards is missing")
    elif "/var/lib/grafana/dashboards" not in dashboards:
        errors.append(
            "ConfigMap grafana-dashboards: missing /var/lib/grafana/dashboards path"
        )

    dashboard = index.get(("ConfigMap", "grafana-dashboard"), "")
    if not dashboard:
        errors.append("ConfigMap grafana-dashboard is missing")
    else:
        if "stratum-pipeline" not in dashboard:
            errors.append(
                "ConfigMap grafana-dashboard: dashboard uid stratum-pipeline is missing"
            )
        for panel in DASHBOARD_PANELS:
            if panel not in dashboard:
                errors.append(
                    f"ConfigMap grafana-dashboard: panel {panel} is missing"
                )

    errors.extend(check_images(docs))

    if values_text is not None:
        errors.extend(check_values_aks(values_text))

    return errors


def check_app_render(rendered: str, values_text: Optional[str] = None) -> List[str]:
    errors: List[str] = []
    docs, index = index_documents(rendered)

    for name in APP_SERVICES:
        doc = index.get(("Service", name))
        if doc is None:
            errors.append(f"Service {name} is missing from the app render")
            continue
        if not re.search(r"(?m)^\s+clusterIP:\s*None\s*$", doc):
            errors.append(
                f"Service {name}: must be headless so Prometheus scrapes every pod"
            )
        if not re.search(r"(?m)^\s+publishNotReadyAddresses:\s*true\s*$", doc):
            errors.append(
                f"Service {name}: must publish not-ready Pod addresses"
            )
        if not re.search(r"(?m)^\s+port:\s*9090\s*$", doc):
            errors.append(
                f"Service {name}: metrics port 9090 is missing from the app render"
            )

    for name in APP_NETWORK_POLICIES:
        doc = index.get(("NetworkPolicy", name))
        if doc is None:
            errors.append(f"NetworkPolicy {name} is missing from the app render")
            continue
        if re.search(r"(?m)^\s+ingress:\s*\[\]\s*$", doc):
            errors.append(
                f"NetworkPolicy {name}: ingress must allow Prometheus on port 9090"
            )
        if (
            "namespaceSelector" not in doc
            or "kubernetes.io/metadata.name: observability" not in doc
            or not re.search(r"(?m)^\s+port:\s*9090\s*$", doc)
        ):
            errors.append(
                f"NetworkPolicy {name}: ingress from namespace observability on port 9090 is required"
            )
        if "egress:" not in doc or not re.search(
            r"(?m)^\s+port:\s*4317\s*$", doc
        ):
            errors.append(
                f"NetworkPolicy {name}: egress to OTLP port 4317 is required"
            )

    if values_text is not None:
        errors.extend(check_values_aks(values_text))

    return errors


def check_chart_sources(repo: Path = REPO) -> List[str]:
    errors: List[str] = []
    for relative in CHART_FILES:
        path = repo / relative
        if not path.is_file() or not path.read_text().strip():
            errors.append(f"observability chart: missing {relative}")

    chart = repo / "infra/observability/Chart.yaml"
    if chart.is_file() and "name: stratum-observability" not in chart.read_text():
        errors.append(
            "observability chart: Chart.yaml name must be stratum-observability"
        )

    dashboard = repo / "infra/observability/grafana-dashboard.json"
    if dashboard.is_file():
        try:
            json.loads(dashboard.read_text())
        except json.JSONDecodeError as exc:
            errors.append(
                f"observability chart: grafana-dashboard.json is not valid JSON: {exc}"
            )

    values = repo / "infra/helm/stratum/values-aks.yaml"
    if not values.is_file():
        errors.append("values-aks.yaml is missing")
    else:
        errors.extend(check_values_aks(values.read_text()))

    return errors


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--observability-render",
        help="path to `helm template` output for infra/observability",
    )
    parser.add_argument(
        "--app-render",
        help="path to `helm template` output for infra/helm/stratum",
    )
    parser.add_argument(
        "--values",
        default=str(DEFAULT_VALUES),
        help="path to the AKS values file",
    )
    parser.add_argument(
        "--repo",
        default=str(REPO),
        help="repository root for source-only checks",
    )
    args = parser.parse_args(argv)

    values_text = Path(args.values).read_text() if Path(args.values).is_file() else None
    errors: List[str] = []
    if args.observability_render or args.app_render:
        if args.observability_render:
            errors.extend(
                check_observability_render(
                    Path(args.observability_render).read_text(), values_text
                )
            )
        if args.app_render:
            errors.extend(
                check_app_render(Path(args.app_render).read_text(), values_text)
            )
        if values_text is None:
            errors.append(f"values file is missing: {args.values}")
    else:
        errors.extend(check_chart_sources(Path(args.repo)))

    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print("Observability checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
