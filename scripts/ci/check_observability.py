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
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple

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
EDGE_ALERTS = (
    "Ingest5xxResponsesHigh",
    "AuthOverloadedHigh",
    "PublicCertificateExpirySoon",
)
REQUIRED_ALERTS = SLO_ALERTS + EDGE_ALERTS
REQUIRED_ALERT_FRAGMENTS = {
    "IngestAvailabilityBurnRate": ("ingest_requests_total",),
    "SearchLatencyHigh": ("search_request_duration_seconds_bucket",),
    "DlqPoisonRateHigh": ("dlq_messages_total",),
    "OutboxBacklogStuck": ("outbox_unpublished_count",),
    "Ingest5xxResponsesHigh": ('ingest_requests_total{status="5xx"}',),
    "AuthOverloadedHigh": ("auth_overloaded_total",),
    "PublicCertificateExpirySoon": (
        "certmanager_certificate_expiration_timestamp_seconds",
    ),
}
CERT_MANAGER_TARGET = "cert-manager.cert-manager.svc.cluster.local:9402"
WEBHOOK_EXCEPTED_CIDRS = (
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "169.254.0.0/16",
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
    CERT_MANAGER_TARGET,
)
EXPECTED_APP_JOBS = {
    "ingest-api": "stratum-stratum-api-metrics.stratum.svc.cluster.local",
    "outbox-relay": "stratum-stratum-relay-metrics.stratum.svc.cluster.local",
    "ai-worker": "stratum-stratum-worker-metrics.stratum.svc.cluster.local",
}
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


class RequiredFlow(NamedTuple):
    target: str
    direction: str
    description: str
    namespace: str
    pod_name: Optional[str]
    component: Optional[str]
    protocol: str
    port: int


REQUIRED_FLOWS = (
    RequiredFlow("otel-collector", "ingress", "app -> collector", "stratum", "stratum", None, "TCP", 4317),
    RequiredFlow("otel-collector", "ingress", "app -> collector", "stratum", "stratum", None, "TCP", 4318),
    RequiredFlow("otel-collector", "ingress", "prometheus -> collector", "observability", None, "prometheus", "TCP", 8889),
    RequiredFlow("otel-collector", "egress", "collector -> jaeger", "observability", None, "jaeger", "TCP", 4317),
    RequiredFlow("jaeger", "ingress", "grafana -> jaeger", "observability", None, "grafana", "TCP", 16686),
    RequiredFlow("jaeger", "ingress", "collector -> jaeger", "observability", None, "otel-collector", "TCP", 4317),
    RequiredFlow("prometheus", "ingress", "grafana -> prometheus", "observability", None, "grafana", "TCP", 9090),
    RequiredFlow("prometheus", "egress", "prometheus -> app", "stratum", "stratum", None, "TCP", 9090),
    RequiredFlow("prometheus", "egress", "prometheus -> collector", "observability", None, "otel-collector", "TCP", 8889),
    RequiredFlow("prometheus", "egress", "prometheus -> alertmanager", "observability", None, "alertmanager", "TCP", 9093),
    RequiredFlow("prometheus", "egress", "prometheus -> cert-manager", "cert-manager", None, None, "TCP", 9402),
    RequiredFlow("alertmanager", "ingress", "prometheus -> alertmanager", "observability", None, "prometheus", "TCP", 9093),
    RequiredFlow("grafana", "egress", "grafana -> prometheus", "observability", None, "prometheus", "TCP", 9090),
    RequiredFlow("grafana", "egress", "grafana -> jaeger", "observability", None, "jaeger", "TCP", 16686),
)
DNS_PORTS = ("UDP", "TCP")
DNS_PORT = 53
DNS_EGRESS_PORTS = {("UDP", DNS_PORT), ("TCP", DNS_PORT)}

CHART_FILES = (
    "infra/observability/Chart.yaml",
    "infra/observability/values.yaml",
    "infra/observability/templates/_helpers.tpl",
    "infra/observability/templates/configmaps.yaml",
    "infra/observability/templates/otel-collector.yaml",
    "infra/observability/templates/jaeger.yaml",
    "infra/observability/templates/prometheus.yaml",
    "infra/observability/templates/alertmanager.yaml",
    "infra/observability/templates/alertmanager-secret.yaml",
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


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _child_lines(lines: List[str], start: int, parent_indent: int) -> List[str]:
    result: List[str] = []
    for line in lines[start:]:
        if not line.strip():
            result.append(line)
            continue
        if _indent(line) <= parent_indent:
            break
        result.append(line)
    return result


def _direct_key(lines: List[str], key: str) -> Optional[Tuple[int, int, str]]:
    candidates = []
    for index, line in enumerate(lines):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        stripped = line.lstrip(" ")
        if stripped.startswith(key + ":"):
            candidates.append(
                (index, _indent(line), stripped[len(key) + 1 :].strip())
            )
    if not candidates:
        return None
    minimum = min(indent for _, indent, _ in candidates)
    for index, indent, rest in candidates:
        if indent == minimum:
            return index, indent, rest
    return None


def _list_items(lines: List[str]) -> List[str]:
    items: List[str] = []
    current: Optional[List[str]] = None
    item_indent: Optional[int] = None
    for line in lines:
        if not line.strip():
            if current is not None:
                current.append(line)
            continue
        indent = _indent(line)
        stripped = line.lstrip(" ")
        if stripped.startswith("- "):
            if item_indent is None:
                item_indent = indent
            if indent == item_indent:
                if current is not None:
                    items.append("\n".join(current))
                current = [" " * (indent + 2) + stripped[2:]]
                continue
        if current is not None:
            current.append(line)
    if current is not None:
        items.append("\n".join(current))
    return items


def _parse_peer(peer_text: str) -> Dict[str, Any]:
    namespace = re.search(
        r"(?m)^\s*kubernetes\.io/metadata\.name:\s*(\S+)\s*$", peer_text
    )
    pod_name = re.search(
        r"(?m)^\s*app\.kubernetes\.io/name:\s*(\S+)\s*$", peer_text
    )
    component = re.search(
        r"(?m)^\s*app\.kubernetes\.io/component:\s*(\S+)\s*$", peer_text
    )
    cidr = re.search(r"(?m)^\s*cidr:\s*(\S+)\s*$", peer_text)
    except_cidrs = re.findall(
        r"(?m)^\s*-\s*([0-9a-fA-F:.]+/[0-9]+)\s*$", peer_text
    )
    return {
        "namespace": namespace.group(1).strip('"') if namespace else None,
        "pod_name": pod_name.group(1).strip('"') if pod_name else None,
        "component": component.group(1).strip('"') if component else None,
        "cidr": cidr.group(1).strip('"') if cidr else None,
        "except": except_cidrs,
    }


def _parse_rule(rule_text: str, direction: str) -> Dict[str, Any]:
    lines = rule_text.splitlines()
    peer_key = "from" if direction == "ingress" else "to"
    peers: List[Dict[str, Any]] = []
    all_peers = True
    empty_peer_list = False
    found = _direct_key(lines, peer_key)
    if found is not None:
        index, indent, rest = found
        if rest == "[]":
            empty_peer_list = True
        elif rest:
            all_peers = True
        else:
            block = _child_lines(lines, index + 1, indent)
            peers = [_parse_peer(item) for item in _list_items(block)]
            all_peers = not peers
    ports: Set[Tuple[str, int]] = set()
    for index, line in enumerate(lines):
        match = re.match(r"^\s*(?:-\s*)?port:\s*(\d+)\s*$", line)
        if not match:
            continue
        protocol = "TCP"
        for previous in reversed(lines[max(0, index - 3) : index]):
            protocol_match = re.search(r"protocol:\s*([A-Za-z]+)", previous)
            if protocol_match:
                protocol = protocol_match.group(1).upper()
                break
        ports.add((protocol, int(match.group(1))))
    return {
        "peers": peers,
        "all_peers": all_peers,
        "empty_peer_list": empty_peer_list,
        "ports": ports,
    }


def parse_network_policy(doc: str) -> Dict[str, Any]:
    lines = doc.splitlines()
    spec_index = None
    for index, line in enumerate(lines):
        if line.strip() == "spec:" and _indent(line) == 0:
            spec_index = index
            break
    result: Dict[str, Any] = {"ingress": [], "egress": [], "policy_types": set()}
    if spec_index is None:
        return result
    spec_lines = _child_lines(lines, spec_index + 1, 0)
    policy_types = _direct_key(spec_lines, "policyTypes")
    if policy_types is not None:
        index, indent, rest = policy_types
        if rest.startswith("["):
            result["policy_types"] = {
                part.strip().strip('"\'')
                for part in rest.strip("[]").split(",")
                if part.strip()
            }
        elif rest:
            result["policy_types"] = {rest.strip().strip('"\'')}
        else:
            block = _child_lines(spec_lines, index + 1, indent)
            result["policy_types"] = {
                item.strip().strip('"\'') for item in _list_items(block)
            }
    for direction in ("ingress", "egress"):
        found = _direct_key(spec_lines, direction)
        if found is None:
            continue
        index, indent, rest = found
        if rest:
            continue
        block = _child_lines(spec_lines, index + 1, indent)
        for item in _list_items(block):
            result[direction].append(_parse_rule(item, direction))
    return result


def _peer_matches(peer: Dict[str, Any], flow: RequiredFlow) -> bool:
    if peer.get("namespace") != flow.namespace:
        return False
    if flow.pod_name is not None and peer.get("pod_name") != flow.pod_name:
        return False
    if flow.component is not None and peer.get("component") != flow.component:
        return False
    return True


def _flow_present(policy: Dict[str, Any], flow: RequiredFlow) -> bool:
    for rule in policy.get(flow.direction, []):
        if (flow.protocol, flow.port) not in rule["ports"]:
            continue
        if any(_peer_matches(peer, flow) for peer in rule["peers"]):
            return True
    return False


def _port_present(
    policy: Dict[str, Any], direction: str, protocol: str, port: int
) -> bool:
    for rule in policy.get(direction, []):
        if (protocol, port) in rule["ports"]:
            return True
    return False


def _dns_present(policy: Dict[str, Any], protocol: str) -> bool:
    return _port_present(policy, "egress", protocol, DNS_PORT)


def _flow_error(
    target: str,
    direction: str,
    description: str,
    protocol: str,
    port: int,
    namespace: Optional[str] = None,
) -> str:
    location = f" in namespace {namespace}" if namespace else ""
    return (
        f"NetworkPolicy {target}: missing {direction} flow "
        f"{description} ({protocol} {port}){location}"
    )


def _block_after_key(block: str, key: str) -> Optional[str]:
    lines = block.splitlines()
    found = _direct_key(lines, key)
    if found is None:
        return None
    index, indent, rest = found
    if rest:
        return "" if rest == "[]" else rest
    return "\n".join(_child_lines(lines, index + 1, indent))


def _relabel_maps_service(job_block: str) -> bool:
    block = _block_after_key(job_block, "relabel_configs")
    if not block:
        return False
    for item in _list_items(block.splitlines()):
        if (
            re.search(
                r"source_labels:\s*\[[^\]]*__meta_dns_name[^\]]*\]", item
            )
            and re.search(r"target_label:\s*service\b", item)
            and re.search(r"regex:\s*[\"']?[^\n]*\[\^\.\]\+", item)
            and re.search(r"replacement:\s*[\"']?\$1\b", item)
        ):
            return True
    return False


def parse_scrape_jobs(prometheus_config: str) -> Dict[str, str]:
    lines = prometheus_config.splitlines()
    for index, line in enumerate(lines):
        if line.strip() != "scrape_configs:":
            continue
        base_indent = _indent(line)
        block = _child_lines(lines, index + 1, base_indent)
        jobs: Dict[str, str] = {}
        for item in _list_items(block):
            match = re.search(
                r"(?m)^\s*job_name:\s*(\S+)\s*$", item
            )
            if match:
                jobs[match.group(1).strip('"')] = item
        return jobs
    return {}


def parse_alert_rules(prometheus_config: str) -> Dict[str, str]:
    lines = prometheus_config.splitlines()
    in_alerts = False
    parent_indent = 0
    content: List[str] = []
    for line in lines:
        if not in_alerts:
            if re.match(r"^\s*alerts\.yaml:\s*\|\s*$", line):
                in_alerts = True
                parent_indent = _indent(line)
            continue
        if line.strip() and _indent(line) <= parent_indent:
            break
        content.append(line)
    rules: Dict[str, str] = {}
    current: Optional[str] = None
    current_lines: List[str] = []
    for line in content:
        match = re.match(r"^\s*-\s*alert:\s*([A-Za-z0-9_]+)\s*$", line)
        if match:
            if current is not None:
                rules[current] = "\n".join(current_lines)
            current = match.group(1)
            current_lines = [line]
        elif current is not None:
            current_lines.append(line)
    if current is not None:
        rules[current] = "\n".join(current_lines)
    return rules


def check_cert_manager_scrape_job(prometheus_config: str) -> List[str]:
    errors: List[str] = []
    jobs = parse_scrape_jobs(prometheus_config)
    block = jobs.get("cert-manager")
    if block is None:
        errors.append(
            "ConfigMap prometheus-config: job cert-manager is missing"
        )
    elif CERT_MANAGER_TARGET not in block:
        errors.append(
            "ConfigMap prometheus-config: job cert-manager must scrape "
            f"{CERT_MANAGER_TARGET} (port 9402)"
        )
    return errors


def _public_egress_peers(policy: Dict[str, Any]) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    found: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    for rule in policy.get("egress", []):
        for peer in rule["peers"]:
            if peer.get("cidr") == "0.0.0.0/0":
                found.append((rule, peer))
    return found


def check_app_scrape_jobs(prometheus_config: str) -> List[str]:
    errors: List[str] = []
    jobs = parse_scrape_jobs(prometheus_config)
    for job, target in EXPECTED_APP_JOBS.items():
        block = jobs.get(job)
        if block is None:
            errors.append(
                f"ConfigMap prometheus-config: job {job} is missing"
            )
            continue
        if re.search(r"(?m)^\s*static_configs:\s*$", block):
            errors.append(
                f"ConfigMap prometheus-config: job {job} must not use static_configs"
            )
        dns_block = _block_after_key(block, "dns_sd_configs")
        if dns_block is None:
            errors.append(
                f"ConfigMap prometheus-config: job {job}: DNS service discovery dns_sd_configs is required"
            )
        else:
            if not re.search(
                rf"(?m)^\s*(?:-\s*)?names:\s*\[[^\]]*[\"']?{re.escape(target)}[\"']?[^\]]*\]\s*$",
                dns_block,
            ):
                errors.append(
                    f"ConfigMap prometheus-config: job {job}: DNS names must include {target}"
                )
            if not re.search(r"(?m)^\s+type:\s*A\s*$", dns_block):
                errors.append(
                    f"ConfigMap prometheus-config: job {job}: DNS discovery type must be A"
                )
            if not re.search(r"(?m)^\s+port:\s*9090\s*$", dns_block):
                errors.append(
                    f"ConfigMap prometheus-config: job {job}: DNS discovery port must be 9090"
                )
        if not _relabel_maps_service(block):
            errors.append(
                f"ConfigMap prometheus-config: job {job}: relabel_configs must map __meta_dns_name to the short service name"
            )
    return errors


def check_observability_render(
    rendered: str,
    values_text: Optional[str] = None,
    *,
    webhook_enabled: bool = False,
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

    parsed_policies: Dict[str, Dict[str, Any]] = {}
    for name in REQUIRED_DEPLOYMENTS:
        policy = index.get(("NetworkPolicy", name))
        if policy is None:
            errors.append(
                f"NetworkPolicy {name} is missing from the observability render"
            )
            continue
        parsed = parse_network_policy(policy)
        parsed_policies[name] = parsed
        for policy_type in ("Ingress", "Egress"):
            if policy_type not in parsed["policy_types"]:
                errors.append(
                    f"NetworkPolicy {name}: policyTypes must include {policy_type}"
                )
        for rule in parsed["ingress"]:
            if rule["empty_peer_list"]:
                errors.append(
                    f"NetworkPolicy {name}: from must not allow every source"
                )
        for rule in parsed["egress"]:
            if rule["empty_peer_list"]:
                errors.append(
                    f"NetworkPolicy {name}: to must not allow every destination"
                )
        if name == "grafana" and parsed["ingress"]:
            errors.append(
                "NetworkPolicy grafana: pod ingress must be denied"
            )

    for flow in REQUIRED_FLOWS:
        policy = parsed_policies.get(flow.target)
        if policy is None:
            continue
        if not _flow_present(policy, flow):
            errors.append(
                _flow_error(
                    flow.target,
                    flow.direction,
                    flow.description,
                    flow.protocol,
                    flow.port,
                    flow.namespace,
                )
            )

    for name in REQUIRED_DEPLOYMENTS:
        policy = parsed_policies.get(name)
        if policy is None:
            continue
        for protocol in DNS_PORTS:
            if not _dns_present(policy, protocol):
                errors.append(
                    _flow_error(name, "egress", "DNS", protocol, DNS_PORT)
                )

    alertmanager_policy = parsed_policies.get("alertmanager")
    if alertmanager_policy is not None:
        public_peers = _public_egress_peers(alertmanager_policy)
        unrestricted = [
            rule
            for rule in alertmanager_policy.get("egress", [])
            if rule["all_peers"]
            and (
                not rule["ports"]
                or not set(rule["ports"]).issubset(DNS_EGRESS_PORTS)
            )
        ]
        if not webhook_enabled:
            if public_peers or unrestricted:
                errors.append(
                    "NetworkPolicy alertmanager: public egress must stay disabled unless the webhook receiver is configured"
                )
        else:
            for _rule in unrestricted:
                errors.append(
                    "NetworkPolicy alertmanager: public webhook egress must use an explicit ipBlock 0.0.0.0/0 peer with private and link-local exclusions"
                )
            valid_public = False
            for rule, peer in public_peers:
                if rule["ports"] != {("TCP", 443)}:
                    errors.append(
                        "NetworkPolicy alertmanager: public webhook egress must allow only TCP 443"
                    )
                    continue
                missing = [
                    cidr
                    for cidr in WEBHOOK_EXCEPTED_CIDRS
                    if cidr not in (peer.get("except") or [])
                ]
                if missing:
                    errors.append(
                        "NetworkPolicy alertmanager: public webhook egress must exclude non-public ranges: "
                        + ", ".join(missing)
                    )
                    continue
                valid_public = True
            if not valid_public:
                errors.append(
                    "NetworkPolicy alertmanager: missing public webhook egress (TCP 443) with private and link-local exclusions"
                )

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
        alert_rules = parse_alert_rules(prometheus_config)
        for alert in REQUIRED_ALERTS:
            block = alert_rules.get(alert)
            if block is None:
                errors.append(
                    f"ConfigMap prometheus-config: alert {alert} is missing"
                )
                continue
            for fragment in REQUIRED_ALERT_FRAGMENTS.get(alert, ()):
                if fragment not in block:
                    errors.append(
                        f"ConfigMap prometheus-config: alert {alert} must use {fragment}"
                    )
        for target in PROMETHEUS_TARGETS:
            if target not in prometheus_config:
                errors.append(
                    f"ConfigMap prometheus-config: scrape target {target} is missing"
                )
        errors.extend(check_app_scrape_jobs(prometheus_config))
        errors.extend(check_cert_manager_scrape_job(prometheus_config))
        if "alertmanager.observability.svc.cluster.local:9093" not in prometheus_config:
            errors.append(
                "ConfigMap prometheus-config: alertmanager target is missing"
            )

    if index.get(("ConfigMap", "alertmanager-config")):
        errors.append(
            "Secret alertmanager-config: Alertmanager config must be stored in a Secret, not a ConfigMap"
        )
    alertmanager_config = index.get(("Secret", "alertmanager-config"), "")
    if not alertmanager_config:
        errors.append("Secret alertmanager-config is missing")
    elif webhook_enabled:
        if not re.search(r"(?m)^\s*receiver:\s*webhook\s*$", alertmanager_config):
            errors.append(
                "Secret alertmanager-config: route receiver must be webhook when alertmanager.webhook.url is set"
            )
        if not re.search(r"(?m)^\s*-\s*name:\s*webhook\s*$", alertmanager_config):
            errors.append(
                "Secret alertmanager-config: webhook receiver is missing"
            )
        if "webhook_configs:" not in alertmanager_config:
            errors.append(
                "Secret alertmanager-config: webhook_configs is missing"
            )
        if not re.search(
            r'(?m)^\s*(?:-\s*)?url:\s*["\']?https://[^\s"\']+["\']?\s*$',
            alertmanager_config,
        ):
            errors.append(
                "Secret alertmanager-config: webhook receiver url must be an https URL"
            )
        if not re.search(r"(?m)^\s*send_resolved:\s*true\s*$", alertmanager_config):
            errors.append(
                "Secret alertmanager-config: webhook receiver must set send_resolved: true"
            )
    else:
        if not re.search(r"(?m)^\s*receiver:\s*default\s*$", alertmanager_config):
            errors.append(
                "Secret alertmanager-config: default receiver is missing"
            )
        if "webhook_configs:" in alertmanager_config:
            errors.append(
                "Secret alertmanager-config: webhook receiver must stay disabled unless alertmanager.webhook.url is set"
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
        parsed = parse_network_policy(doc)
        for policy_type in ("Ingress", "Egress"):
            if policy_type not in parsed["policy_types"]:
                errors.append(
                    f"NetworkPolicy {name}: policyTypes must include {policy_type}"
                )
        for rule in parsed["ingress"]:
            if rule["empty_peer_list"]:
                errors.append(
                    f"NetworkPolicy {name}: from must not allow every source"
                )
        for rule in parsed["egress"]:
            if rule["empty_peer_list"]:
                errors.append(
                    f"NetworkPolicy {name}: to must not allow every destination"
                )
        ingress_flow = RequiredFlow(
            name,
            "ingress",
            "prometheus -> app",
            "observability",
            None,
            None,
            "TCP",
            9090,
        )
        if not _flow_present(parsed, ingress_flow):
            errors.append(
                _flow_error(
                    name,
                    ingress_flow.direction,
                    ingress_flow.description,
                    ingress_flow.protocol,
                    ingress_flow.port,
                    ingress_flow.namespace,
                )
            )
        for port in (4317, 4318):
            if not _port_present(parsed, "egress", "TCP", port):
                errors.append(
                    _flow_error(name, "egress", "app -> collector", "TCP", port)
                )
        for protocol in DNS_PORTS:
            if not _dns_present(parsed, protocol):
                errors.append(
                    _flow_error(name, "egress", "DNS", protocol, DNS_PORT)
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
        "--webhook-render",
        help="path to `helm template` output for infra/observability with a webhook receiver configured",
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
    if args.observability_render or args.app_render or args.webhook_render:
        if args.observability_render:
            errors.extend(
                check_observability_render(
                    Path(args.observability_render).read_text(), values_text
                )
            )
        if args.webhook_render:
            errors.extend(
                check_observability_render(
                    Path(args.webhook_render).read_text(),
                    values_text,
                    webhook_enabled=True,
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
