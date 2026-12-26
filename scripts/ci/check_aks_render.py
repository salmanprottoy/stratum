#!/usr/bin/env python3
"""Check the rendered AKS Helm release for drift fixed in PR #16 and ticket 41.

Reads `helm template` output and the AKS values file. It fails when the
rendered resources lose the migrate hook database URL, the numeric user IDs,
the worker scale-to-zero defaults, the seed key placeholder, the workload
identity wiring, the Gateway API TLS ingress with WAF, or the AGC-restricted
API NetworkPolicy.
"""

from __future__ import annotations

import argparse
import ipaddress
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_VALUES = (
    Path(__file__).resolve().parents[2] / "infra/helm/stratum/values-aks.yaml"
)

CONTAINER_UIDS = {
    "api": 65532,
    "relay": 65532,
    "migrate": 65532,
    "seed": 65532,
    "worker": 10001,
    "sweeper": 10001,
}

HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$"
)
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
AGC_ID_RE = re.compile(
    r"^/subscriptions/[^/]+/resourceGroups/[^/]+/providers/"
    r"Microsoft\.ServiceNetworking/trafficControllers/[^/]+$"
)
WAF_ID_RE = re.compile(
    r"^/subscriptions/[^/]+/resourceGroups/[^/]+/providers/"
    r"Microsoft\.Network/applicationGatewayWebApplicationFirewallPolicies/[^/]+$"
)
ACME_PRODUCTION_SERVER = "https://acme-v02.api.letsencrypt.org/directory"


def split_documents(text: str) -> List[str]:
    docs = re.split(r"(?m)^---\s*$", text)
    return [doc.strip("\n") for doc in docs if doc.strip()]


def top_block(doc: str, key: str) -> str:
    lines = doc.splitlines()
    for index, line in enumerate(lines):
        if line.startswith(key + ":"):
            block = []
            for extra in lines[index + 1 :]:
                if extra.strip() and not extra.startswith((" ", "\t")):
                    break
                block.append(extra)
            return "\n".join(block)
    return ""


def field(doc: str, key: str) -> Optional[str]:
    match = re.search(r"(?m)^" + re.escape(key) + r":\s*(.+?)\s*$", doc)
    if not match:
        return None
    return match.group(1).strip().strip('"')


def doc_name(doc: str) -> str:
    metadata = top_block(doc, "metadata")
    match = re.search(r"(?m)^  name:\s*(.+?)\s*$", metadata)
    if not match:
        return ""
    return match.group(1).strip().strip('"')


def containers(doc: str) -> List[str]:
    lines = doc.splitlines()
    for index, line in enumerate(lines):
        match = re.match(r"^(\s*)containers:\s*$", line)
        if not match:
            continue
        outer_indent = len(match.group(1))
        item_indent = outer_indent + 2
        items = []
        current = None
        for extra in lines[index + 1 :]:
            if not extra.strip():
                if current is not None:
                    current.append(extra)
                continue
            indent = len(extra) - len(extra.lstrip(" "))
            if indent <= outer_indent:
                break
            if indent == item_indent and extra.lstrip().startswith("- "):
                if current is not None:
                    items.append("\n".join(current))
                current = [extra]
            elif current is not None:
                current.append(extra)
        if current is not None:
            items.append("\n".join(current))
        return items
    return []


def container_name(item: str) -> str:
    match = re.search(r"(?m)^\s*-\s+name:\s*(\S+)\s*$", item)
    if not match:
        return ""
    return match.group(1).strip().strip('"')


def container_uid(item: str) -> Optional[int]:
    match = re.search(r"(?m)^\s+runAsUser:\s*(\d+)\s*$", item)
    if not match:
        return None
    return int(match.group(1))


def parse_sections(text: str) -> Dict[str, str]:
    sections: Dict[str, List[str]] = {}
    current = None
    for line in text.splitlines():
        match = re.match(r"^([A-Za-z0-9_]+):", line)
        if match:
            current = match.group(1)
            sections[current] = []
            continue
        if current is not None:
            sections[current].append(line)
    return {key: "\n".join(lines) for key, lines in sections.items()}


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _kv(text: str, key: str) -> Optional[str]:
    match = re.search(
        r"(?m)^\s*" + re.escape(key) + r":\s*(.+?)\s*$", text
    )
    if not match:
        return None
    return _unquote(match.group(1))


def _block_after(text: str, key: str) -> str:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        match = re.match(r"^(\s*)" + re.escape(key) + r":\s*$", line)
        if not match:
            continue
        base = len(match.group(1))
        body = []
        for extra in lines[index + 1 :]:
            if extra.strip() and len(extra) - len(extra.lstrip(" ")) <= base:
                break
            body.append(extra)
        return "\n".join(body)
    return ""


def _list_items(block: str, key: str) -> List[str]:
    lines = block.splitlines()
    for index, line in enumerate(lines):
        match = re.match(r"^(\s*)" + re.escape(key) + r":\s*$", line)
        if not match:
            continue
        base = len(match.group(1))
        items: List[str] = []
        current: Optional[List[str]] = None
        item_indent: Optional[int] = None
        for extra in lines[index + 1 :]:
            if not extra.strip():
                if current is not None:
                    current.append(extra)
                continue
            indent = len(extra) - len(extra.lstrip(" "))
            if indent <= base:
                break
            stripped = extra.lstrip(" ")
            if stripped.startswith("- "):
                if item_indent is None:
                    item_indent = indent
                if indent == item_indent:
                    if current is not None:
                        items.append("\n".join(current))
                    current = [" " * (indent + 2) + stripped[2:]]
                    continue
            if current is not None:
                current.append(extra)
        if current is not None:
            items.append("\n".join(current))
        return items
    return []


def _scalar_list(block: str, key: str) -> Optional[List[str]]:
    lines = block.splitlines()
    for index, line in enumerate(lines):
        match = re.match(r"^(\s*)" + re.escape(key) + r":\s*(.*)$", line)
        if not match:
            continue
        base = len(match.group(1))
        rest = match.group(2).strip()
        if rest == "[]":
            return []
        if rest:
            if rest.startswith("[") and rest.endswith("]"):
                return [
                    _unquote(part)
                    for part in rest[1:-1].split(",")
                    if part.strip()
                ]
            return [_unquote(rest)]
        items = []
        for extra in lines[index + 1 :]:
            if not extra.strip():
                continue
            indent = len(extra) - len(extra.lstrip(" "))
            if indent <= base:
                break
            item = re.match(r"^\s*-\s*(.+?)\s*$", extra)
            if item:
                items.append(_unquote(item.group(1)))
        return items
    return None


def _parse_ingress_values(
    values_text: str,
) -> Tuple[List[str], Dict[str, Any]]:
    errors: List[str] = []
    info: Dict[str, Any] = {}
    sections = parse_sections(values_text)

    ingress = sections.get("ingress")
    if ingress is None:
        errors.append("values-aks.yaml: ingress block is required")
    else:
        enabled = _kv(ingress, "enabled")
        if enabled != "true":
            errors.append("values-aks.yaml: ingress.enabled must be true")
        hostname = _kv(ingress, "hostname")
        if not hostname or not HOSTNAME_RE.fullmatch(hostname):
            errors.append(
                "values-aks.yaml: ingress.hostname must be a lowercase DNS hostname"
            )
        else:
            info["hostname"] = hostname

        alb = _block_after(ingress, "alb")
        alb_id = _kv(alb, "id")
        if not alb_id or not AGC_ID_RE.fullmatch(alb_id):
            errors.append(
                "values-aks.yaml: ingress.alb.id must be an AGC resource ID"
            )
        else:
            info["alb_id"] = alb_id
        frontend = _kv(alb, "frontendName")
        if not frontend:
            errors.append("values-aks.yaml: ingress.alb.frontendName must be non-empty")
        else:
            info["frontend"] = frontend

        tls = _block_after(ingress, "tls")
        email = _kv(tls, "acmeEmail")
        if not email or not EMAIL_RE.fullmatch(email):
            errors.append(
                "values-aks.yaml: ingress.tls.acmeEmail must be a non-empty email address"
            )
        else:
            info["acme_email"] = email
        server = _kv(tls, "acmeServer")
        if server != ACME_PRODUCTION_SERVER:
            errors.append(
                "values-aks.yaml: ingress.tls.acmeServer must be "
                + ACME_PRODUCTION_SERVER
            )
        else:
            info["acme_server"] = server

        waf = _block_after(ingress, "waf")
        waf_id = _kv(waf, "policyId")
        if not waf_id or not WAF_ID_RE.fullmatch(waf_id):
            errors.append(
                "values-aks.yaml: ingress.waf.policyId must be a WAF policy resource ID"
            )
        else:
            info["waf_id"] = waf_id

    network_policy = sections.get("networkPolicy")
    if network_policy is None:
        errors.append(
            "values-aks.yaml: networkPolicy.apiIngressCidrs must list at least one CIDR"
        )
    else:
        cidrs = _scalar_list(network_policy, "apiIngressCidrs")
        if not cidrs:
            errors.append(
                "values-aks.yaml: networkPolicy.apiIngressCidrs must list at least one CIDR"
            )
        else:
            valid_cidrs = []
            for cidr in cidrs:
                try:
                    network = ipaddress.ip_network(cidr, strict=False)
                except ValueError:
                    errors.append(
                        f"values-aks.yaml: networkPolicy.apiIngressCidrs contains invalid CIDR {cidr!r}"
                    )
                    continue
                if network.prefixlen == 0:
                    errors.append(
                        f"values-aks.yaml: networkPolicy.apiIngressCidrs must not include {cidr}"
                    )
                    continue
                valid_cidrs.append(str(network))
            if valid_cidrs:
                info["cidrs"] = valid_cidrs
    return errors, info


def check_aks_values(values_text: str) -> List[str]:
    errors = []
    sections = parse_sections(values_text)

    seed = sections.get("seed")
    if seed is None:
        errors.append("values-aks.yaml: missing seed block (seed.enabled must be true)")
    else:
        if not re.search(r"(?m)^\s+enabled:\s*true\s*$", seed):
            errors.append("values-aks.yaml: seed.enabled must be true")
        if not re.search(r'(?m)^\s+apiKey:\s*""\s*$', seed):
            errors.append(
                "values-aks.yaml: seed.apiKey must be an empty placeholder"
            )

    for section in ("embedding", "llm"):
        block = sections.get(section)
        if block is None or not re.search(r'(?m)^\s+apiKey:\s*""\s*$', block):
            errors.append(
                f"values-aks.yaml: {section}.apiKey must be an empty placeholder"
            )

    ingress_errors, _ = _parse_ingress_values(values_text)
    errors.extend(ingress_errors)
    return errors


def _check_gateway(
    gateway: str,
    values: Dict[str, Any],
    errors: List[str],
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    if field(gateway, "apiVersion") != "gateway.networking.k8s.io/v1":
        errors.append("Gateway: apiVersion must be gateway.networking.k8s.io/v1")
    name = doc_name(gateway)
    if not name:
        errors.append("Gateway: metadata.name is required")
    gateway_class = _kv(gateway, "gatewayClassName")
    if gateway_class != "azure-alb-external":
        errors.append("Gateway: gatewayClassName must be azure-alb-external")

    alb_id = _kv(gateway, "alb.networking.azure.io/alb-id")
    if not alb_id or not AGC_ID_RE.fullmatch(alb_id):
        errors.append(
            "Gateway: missing or invalid ALB annotation alb.networking.azure.io/alb-id"
        )
    elif "alb_id" in values and alb_id != values["alb_id"]:
        errors.append("Gateway: ALB annotation must match ingress.alb.id")

    addresses = _list_items(gateway, "addresses")
    address_ok = False
    for address in addresses:
        if (
            _kv(address, "type") == "alb.networking.azure.io/alb-frontend"
            and _kv(address, "value")
        ):
            address_ok = True
            frontend = _kv(address, "value")
            if frontend != values.get("frontend"):
                errors.append(
                    "Gateway: ALB frontend address must match ingress.alb.frontendName"
                )
    if not address_ok:
        errors.append("Gateway: ALB frontend address is missing")

    listeners = _list_items(gateway, "listeners")
    by_name: Dict[str, str] = {}
    for listener in listeners:
        listener_name = _kv(listener, "name")
        if listener_name:
            by_name[listener_name] = listener

    http = by_name.get("http")
    https = by_name.get("https")
    http_host = None
    https_host = None
    if http is None:
        errors.append("Gateway: HTTP listener is missing")
    else:
        if _kv(http, "protocol") != "HTTP":
            errors.append("Gateway: HTTP listener must use protocol HTTP")
        if _kv(http, "port") != "80":
            errors.append("Gateway: HTTP listener must use port 80")
        http_host = _kv(http, "hostname")
        if not http_host:
            errors.append("Gateway: HTTP listener hostname is required")
        if _kv(http, "from") != "Same":
            errors.append(
                "Gateway: HTTP listener allowedRoutes.namespaces.from must be Same"
            )
    if https is None:
        errors.append("Gateway: HTTPS listener is missing")
    else:
        if _kv(https, "protocol") != "HTTPS":
            errors.append("Gateway: HTTPS listener must use protocol HTTPS")
        if _kv(https, "port") != "443":
            errors.append("Gateway: HTTPS listener must use port 443")
        https_host = _kv(https, "hostname")
        if not https_host:
            errors.append("Gateway: HTTPS listener hostname is required")
        tls = _block_after(https, "tls")
        if _kv(tls, "mode") != "Terminate":
            errors.append("Gateway: HTTPS listener TLS mode must be Terminate")
        if _kv(https, "from") != "Same":
            errors.append(
                "Gateway: HTTPS listener allowedRoutes.namespaces.from must be Same"
            )
    if http_host and https_host and http_host != https_host:
        errors.append("Gateway: HTTP and HTTPS listeners must use the same hostname")
    hostname = https_host or http_host
    if hostname and "hostname" in values and hostname != values["hostname"]:
        errors.append("Gateway: listener hostname must match ingress.hostname")

    cert_ref = None
    if https is not None:
        cert_refs = _list_items(https, "certificateRefs")
        if not cert_refs:
            errors.append("Gateway: HTTPS listener certificateRef is required")
        else:
            kind = _kv(cert_refs[0], "kind")
            cert_ref = _kv(cert_refs[0], "name")
            if kind != "Secret" or not cert_ref:
                errors.append(
                    "Gateway: HTTPS listener certificateRef must reference a Secret"
                )
    return name or None, hostname, cert_ref, None


HTTPS_ROUTE_PATHS = (("PathPrefix", "/v1"), ("Exact", "/healthz"))


def _check_routes(
    routes: List[str],
    gateway_name: Optional[str],
    hostname: Optional[str],
    errors: List[str],
) -> None:
    if len(routes) != 2:
        errors.append(
            f"HTTPRoute: expected 2 HTTPRoutes (HTTPS backend and HTTP redirect), found {len(routes)}"
        )
    by_section: Dict[str, str] = {}
    for route in routes:
        if field(route, "apiVersion") != "gateway.networking.k8s.io/v1":
            errors.append(
                f"HTTPRoute {doc_name(route)}: apiVersion must be gateway.networking.k8s.io/v1"
            )
        parents = _list_items(route, "parentRefs")
        if not parents:
            errors.append(f"HTTPRoute {doc_name(route)}: parentRefs are required")
            continue
        parent_name = _kv(parents[0], "name")
        section = _kv(parents[0], "sectionName")
        if gateway_name and parent_name != gateway_name:
            errors.append(
                f"HTTPRoute {doc_name(route)}: parentRef must reference the Gateway"
            )
        if section:
            by_section[section] = route
        route_hosts = _scalar_list(route, "hostnames") or []
        if hostname and hostname not in route_hosts:
            errors.append(
                f"HTTPRoute {doc_name(route)}: hostnames must include the Gateway hostname"
            )

    https_route = by_section.get("https")
    if https_route is None:
        errors.append("HTTPRoute: HTTPS route is missing")
    else:
        backends = _list_items(https_route, "backendRefs")
        backend_ok = any(
            (_kv(backend, "name") == gateway_name if gateway_name else bool(_kv(backend, "name")))
            and _kv(backend, "port") == "8080"
            for backend in backends
        )
        if not backend_ok:
            errors.append(
                "HTTPRoute: HTTPS route backend must target the API Service on port 8080"
            )
        rules = _list_items(https_route, "rules")
        if len(rules) != 1:
            errors.append(
                "HTTPRoute: HTTPS route must have exactly one rule, "
                f"found {len(rules)}"
            )
        else:
            found_paths = set()
            for match in _list_items(rules[0], "matches"):
                path = _block_after(match, "path")
                match_type = _kv(path, "type") if path else None
                match_value = _kv(path, "value") if path else None
                if not match_type or not match_value:
                    errors.append(
                        "HTTPRoute: HTTPS route matches must use explicit path rules"
                    )
                    continue
                found_paths.add((match_type, match_value))
                if (match_type, match_value) not in HTTPS_ROUTE_PATHS:
                    errors.append(
                        "HTTPRoute: HTTPS route must expose only PathPrefix /v1 "
                        "and Exact /healthz, not "
                        f"{match_type} {match_value}"
                    )
            for match_type, match_value in HTTPS_ROUTE_PATHS:
                if (match_type, match_value) not in found_paths:
                    errors.append(
                        "HTTPRoute: HTTPS route must expose "
                        f"{match_type} {match_value}"
                    )

    redirect_route = by_section.get("http")
    if redirect_route is None:
        errors.append("HTTPRoute: HTTP redirect route is missing")
    else:
        if "type: RequestRedirect" not in redirect_route:
            errors.append(
                "HTTPRoute: HTTP redirect must use a RequestRedirect filter"
            )
        if "scheme: https" not in redirect_route or "statusCode: 301" not in redirect_route:
            errors.append(
                "HTTPRoute: HTTP redirect must use scheme https and statusCode 301"
            )
        if "backendRefs:" in redirect_route:
            errors.append("HTTPRoute: HTTP redirect must not have backendRefs")
        if "value: /" not in redirect_route:
            errors.append("HTTPRoute: HTTP redirect must match path prefix /")


def _check_tls(
    certs: List[str],
    issuers: List[str],
    gateway_name: Optional[str],
    hostname: Optional[str],
    cert_ref: Optional[str],
    values: Dict[str, Any],
    errors: List[str],
) -> None:
    if len(issuers) != 1:
        errors.append(f"Issuer: expected 1 Issuer, found {len(issuers)}")
    issuer = issuers[0] if len(issuers) == 1 else None
    issuer_name = doc_name(issuer) if issuer else ""

    if len(certs) != 1:
        errors.append(f"Certificate: expected 1 Certificate, found {len(certs)}")
    cert = certs[0] if len(certs) == 1 else None

    if issuer is not None:
        if field(issuer, "apiVersion") != "cert-manager.io/v1":
            errors.append("Issuer: apiVersion must be cert-manager.io/v1")
        acme = _block_after(issuer, "acme")
        server = _kv(acme, "server") if acme else _kv(issuer, "server")
        if not server or not server.startswith("https://"):
            errors.append("Issuer: ACME server must be an HTTPS URL")
        elif "acme_server" in values and server != values["acme_server"]:
            errors.append("Issuer: ACME server must match ingress.tls.acmeServer")
        email = _kv(acme, "email") if acme else _kv(issuer, "email")
        if not email or not EMAIL_RE.fullmatch(email):
            errors.append("Issuer: ACME email is required")
        elif "acme_email" in values and email != values["acme_email"]:
            errors.append("Issuer: ACME email must match ingress.tls.acmeEmail")
        if "gatewayHTTPRoute" not in issuer:
            errors.append(
                "Issuer: HTTP-01 Gateway solver with gatewayHTTPRoute is required"
            )
        parents = _list_items(issuer, "parentRefs")
        solver_ok = any(
            (gateway_name is None or _kv(parent, "name") == gateway_name)
            and _kv(parent, "kind") == "Gateway"
            and _kv(parent, "sectionName") == "http"
            and bool(_kv(parent, "namespace"))
            for parent in parents
        )
        if not solver_ok:
            errors.append(
                "Issuer: HTTP-01 Gateway solver must reference the Gateway http listener in the release namespace"
            )

    if cert is not None:
        if field(cert, "apiVersion") != "cert-manager.io/v1":
            errors.append("Certificate: apiVersion must be cert-manager.io/v1")
        secret_name = _kv(cert, "secretName")
        if not cert_ref or secret_name != cert_ref:
            errors.append(
                "Certificate: TLS secret name must match the Gateway certificateRef"
            )
        issuer_ref = _block_after(cert, "issuerRef")
        if (
            _kv(issuer_ref, "kind") != "Issuer"
            or not issuer_name
            or _kv(issuer_ref, "name") != issuer_name
        ):
            errors.append("Certificate: issuerRef must reference the Issuer")
        dns_names = _scalar_list(cert, "dnsNames") or []
        if not hostname or hostname not in dns_names:
            errors.append("Certificate: dnsNames must include the Gateway hostname")


def _check_waf(
    waf_docs: List[str],
    gateway_name: Optional[str],
    values: Dict[str, Any],
    errors: List[str],
) -> None:
    if len(waf_docs) != 1:
        errors.append(
            "WebApplicationFirewallPolicy: expected 1 WebApplicationFirewallPolicy, "
            f"found {len(waf_docs)}"
        )
        return
    waf = waf_docs[0]
    if field(waf, "apiVersion") != "alb.networking.azure.io/v1":
        errors.append(
            "WebApplicationFirewallPolicy: apiVersion must be alb.networking.azure.io/v1"
        )
    target = _block_after(waf, "targetRef")
    if (
        _kv(target, "group") != "gateway.networking.k8s.io"
        or _kv(target, "kind") != "Gateway"
        or not gateway_name
        or _kv(target, "name") != gateway_name
        or not _kv(target, "namespace")
    ):
        errors.append(
            "WebApplicationFirewallPolicy: WAF policy targetRef must reference the Gateway in the release namespace"
        )
    waf_block = _block_after(waf, "webApplicationFirewall")
    waf_id = _kv(waf_block, "id")
    if not waf_id or not WAF_ID_RE.fullmatch(waf_id):
        errors.append(
            "WAF policy id must be an Azure WAF policy resource ID"
        )
    elif "waf_id" in values and waf_id != values["waf_id"]:
        errors.append("WAF policy id must match ingress.waf.policyId")


def _rule_ports_include(rule: str, target_port: int) -> bool:
    port_items = _list_items(rule, "ports")
    if not port_items:
        return True
    for item in port_items:
        port = _kv(item, "port")
        if port is None:
            return True
        try:
            start = int(port)
        except ValueError:
            return True
        end_text = _kv(item, "endPort")
        if end_text is None:
            if start == target_port:
                return True
            continue
        try:
            end = int(end_text)
        except ValueError:
            return True
        if start <= target_port <= end:
            return True
    return False


def _check_api_network_policy(
    policies: List[str],
    target_name: Optional[str],
    values: Dict[str, Any],
    errors: List[str],
) -> None:
    if not target_name:
        return
    policy = next(
        (doc for doc in policies if doc_name(doc) == target_name), None
    )
    if policy is None:
        errors.append(f"API NetworkPolicy: NetworkPolicy {target_name} is missing")
        return
    allowed = values.get("cidrs")
    found_valid = False
    saw_8080_rule = False
    for rule in _list_items(policy, "ingress"):
        if not _rule_ports_include(rule, 8080):
            continue
        saw_8080_rule = True
        from_block = _block_after(rule, "from")
        peers = _list_items(rule, "from")
        if not from_block.strip() or not peers:
            errors.append(
                "API NetworkPolicy: ingress on port 8080 must not allow every source; use ipBlock CIDRs"
            )
            continue
        for peer in peers:
            if re.search(
                r"(?m)^\s*(?:namespaceSelector|podSelector)\s*:", peer
            ):
                errors.append(
                    "API NetworkPolicy: ingress on port 8080 must use only configured ipBlock CIDRs, not selector peers"
                )
                continue
            ip_block = _block_after(peer, "ipBlock")
            if not ip_block.strip():
                errors.append(
                    "API NetworkPolicy: ingress on port 8080 must come from configured ipBlock CIDRs"
                )
                continue
            cidrs = re.findall(
                r'(?m)^\s*cidr:\s*["\']?([^"\'\s]+)["\']?\s*$', ip_block
            )
            if len(cidrs) != 1:
                errors.append(
                    "API NetworkPolicy: ingress on port 8080 must come from configured ipBlock CIDRs"
                )
                continue
            cidr = cidrs[0]
            try:
                network = ipaddress.ip_network(cidr, strict=False)
            except ValueError:
                errors.append(
                    f"API NetworkPolicy: ingress on port 8080 has invalid CIDR {cidr!r}"
                )
                continue
            if network.prefixlen == 0:
                errors.append(
                    f"API NetworkPolicy: ingress on port 8080 must not allow {cidr}"
                )
                continue
            canonical = str(network)
            if allowed is not None and canonical not in allowed:
                errors.append(
                    "API NetworkPolicy: ingress on port 8080 must use only the configured apiIngressCidrs"
                )
                continue
            found_valid = True
    if not found_valid and not saw_8080_rule:
        errors.append(
            "API NetworkPolicy: ingress on port 8080 must come from configured ipBlock CIDRs"
        )
    egress_rules = _list_items(policy, "egress")
    if not any(_rule_ports_include(rule, 6432) for rule in egress_rules):
        errors.append(
            "API NetworkPolicy: egress must allow PgBouncer port 6432"
        )
    if not any(_rule_ports_include(rule, 5432) for rule in egress_rules):
        errors.append(
            "API NetworkPolicy: egress must allow PostgreSQL port 5432"
        )


def check_aks_render(rendered: str, values_text: Optional[str] = None) -> List[str]:
    errors = []
    docs = split_documents(rendered)
    by_kind: Dict[str, List[str]] = {}
    for doc in docs:
        kind = field(doc, "kind") or ""
        by_kind.setdefault(kind, []).append(doc)

    if by_kind.get("Ingress"):
        errors.append("Ingress: AKS values must not render an Ingress")

    if "SERVICEBUS_CONNECTION_STRING" in rendered:
        errors.append(
            "SERVICEBUS_CONNECTION_STRING must not be present in the AKS render"
        )

    for key in ("STORAGE_CONNECTION_STRING", "EMBEDDING_API_KEY", "LLM_API_KEY"):
        if not re.search(r'(?m)^\s*' + key + r':\s*""\s*$', rendered):
            errors.append(f"{key} must stay empty in the AKS render")

    if "dev-key-stratum" in rendered:
        errors.append("dev-key-stratum must not be present in the AKS render")

    secret_docs = by_kind.get("Secret", [])
    shared_env_secret = next(
        (doc for doc in secret_docs if doc_name(doc).endswith("-env") and not doc_name(doc).endswith(("-migrate-env", "-seed-env"))),
        None,
    )
    if shared_env_secret is not None and "SEED_API_KEY" in shared_env_secret:
        errors.append(
            "shared env Secret must not include SEED_API_KEY; use the dedicated seed hook Secret"
        )
    migrate_secret = next(
        (doc for doc in secret_docs if doc_name(doc).endswith("-migrate-env")),
        None,
    )
    if migrate_secret is None:
        errors.append("migrate hook Secret (*-migrate-env) is missing")
    else:
        if "helm.sh/hook: pre-install,pre-upgrade" not in migrate_secret:
            errors.append(
                "migrate hook Secret must use helm.sh/hook: pre-install,pre-upgrade"
            )
        weight_match = re.search(
            r'helm\.sh/hook-weight:\s*"?(-?\d+)"?', migrate_secret
        )
        if not weight_match or int(weight_match.group(1)) >= -5:
            errors.append(
                "migrate hook Secret must run before the migrate Job (hook-weight < -5)"
            )
        if not re.search(r'(?m)^\s+DATABASE_URL:\s*"[^"]*"\s*$', migrate_secret):
            errors.append("migrate hook Secret must define DATABASE_URL")

    seed_secret = next(
        (doc for doc in secret_docs if doc_name(doc).endswith("-seed-env")),
        None,
    )
    if seed_secret is None:
        errors.append("seed hook Secret (*-seed-env) is missing")
    else:
        if "helm.sh/hook: post-install,post-upgrade" not in seed_secret:
            errors.append(
                "seed hook Secret must use helm.sh/hook: post-install,post-upgrade"
            )
        weight_match = re.search(
            r'helm\.sh/hook-weight:\s*"?(-?\d+)"?', seed_secret
        )
        if not weight_match or int(weight_match.group(1)) >= 5:
            errors.append(
                "seed hook Secret must run before the seed Job (hook-weight < 5)"
            )
        if not re.search(r'(?m)^\s+SEED_API_KEY:\s*""\s*$', seed_secret):
            errors.append(
                "SEED_API_KEY must stay empty in the AKS render seed hook Secret"
            )

    jobs = by_kind.get("Job", [])
    if len(jobs) != 2:
        errors.append(f"Job: expected 2 Jobs (migrate and seed), found {len(jobs)}")
    migrate = next(
        (doc for doc in jobs if doc_name(doc).endswith("-migrate")), None
    )
    seed = next((doc for doc in jobs if doc_name(doc).endswith("-seed")), None)

    if migrate is None:
        errors.append("migrate Job is missing")
    else:
        if re.search(
            r'(?ms)^[ \t]*- name: DATABASE_URL\s*\n[ \t]+value:', migrate
        ):
            errors.append(
                "migrate Job: DATABASE_URL must use secretKeyRef, not a plaintext value"
            )
        if not re.search(
            r'(?ms)^[ \t]*- name: DATABASE_URL\s*\n[ \t]+valueFrom:\s*\n[ \t]+secretKeyRef:\s*\n[ \t]+name:\s*\S+-migrate-env\s*\n[ \t]+key:\s*DATABASE_URL\b',
            migrate,
        ):
            errors.append(
                "migrate Job: DATABASE_URL must use secretKeyRef referencing the migrate hook Secret"
            )
        if not re.search(r"(?m)^\s+resources:\s*$", migrate):
            errors.append("migrate Job: resources requests/limits are required")

    if seed is None:
        errors.append(
            "seed Job is missing (check seed.enabled and seed.apiKey in values-aks.yaml)"
        )
    else:
        if re.search(r'(?m)^\s*command:.*"-key"', seed):
            errors.append(
                "seed Job: must pass SEED_API_KEY via secretKeyRef, not -key CLI argument"
            )
        if not re.search(
            r'(?ms)^[ \t]*- name: SEED_API_KEY\s*\n[ \t]+valueFrom:\s*\n[ \t]+secretKeyRef:\s*\n[ \t]+name:\s*\S+-seed-env\s*\n[ \t]+key:\s*SEED_API_KEY\b',
            seed,
        ):
            errors.append(
                "seed Job: SEED_API_KEY must be loaded via secretKeyRef referencing the seed hook Secret"
            )
        if not re.search(r"(?m)^\s+resources:\s*$", seed):
            errors.append("seed Job: resources requests/limits are required")

    policies = by_kind.get("NetworkPolicy", [])
    for job_kind in ("migrate", "seed"):
        job_policy = next(
            (doc for doc in policies if doc_name(doc).endswith(f"-{job_kind}")),
            None,
        )
        if job_policy is None:
            errors.append(f"NetworkPolicy: {job_kind} Job NetworkPolicy is missing")
        else:
            if not re.search(r"(?m)^\s+port:\s*5432\s*$", job_policy) or not re.search(
                r"(?m)^\s+port:\s*6432\s*$", job_policy
            ):
                errors.append(
                    f"NetworkPolicy {job_kind}: egress must allow PostgreSQL ports 5432 and 6432"
                )

    found_uids = {}
    for doc in docs:
        if field(doc, "kind") not in ("Deployment", "Job"):
            continue
        for item in containers(doc):
            name = container_name(item)
            uid = container_uid(item)
            if name in CONTAINER_UIDS:
                found_uids[name] = uid
                expected = CONTAINER_UIDS[name]
                if uid != expected:
                    errors.append(
                        f"container {name}: runAsUser {uid}, want {expected}"
                    )
            elif name:
                errors.append(f"unexpected container {name} in AKS render")

    for name, expected in CONTAINER_UIDS.items():
        if name not in found_uids:
            errors.append(f"container {name} is missing from the AKS render")

    worker_docs = [
        doc
        for doc in by_kind.get("Deployment", [])
        if any(container_name(item) == "worker" for item in containers(doc))
    ]
    if len(worker_docs) != 1:
        errors.append(
            f"worker Deployment: expected 1 worker Deployment, found {len(worker_docs)}"
        )
    elif not re.search(r"(?m)^  replicas:\s*0\s*$", worker_docs[0]):
        errors.append("worker Deployment: replicas must be 0 in values-aks.yaml")

    for doc in by_kind.get("Deployment", []):
        if not re.search(r'azure\.workload\.identity/use:\s*"?true"?', doc):
            errors.append(
                f"Deployment {doc_name(doc)}: missing workload identity pod label"
            )
        if not re.search(r"(?m)^\s+checksum/secret:\s*\S+", doc):
            errors.append(
                f"Deployment {doc_name(doc)}: missing checksum/secret pod annotation"
            )
        if not re.search(r"(?m)^\s+emptyDir:\s*\{\s*\}\s*$", doc):
            errors.append(
                f"Deployment {doc_name(doc)}: missing writable /tmp emptyDir volume"
            )
        for item in containers(doc):
            if not re.search(r"(?m)^\s+mountPath:\s*/tmp\s*$", item):
                errors.append(
                    f"Deployment {doc_name(doc)} container {container_name(item)}: missing /tmp volumeMount"
                )

    service_accounts = by_kind.get("ServiceAccount", [])
    if len(service_accounts) != 2:
        errors.append(
            "ServiceAccount: expected 2 ServiceAccounts, found "
            f"{len(service_accounts)}"
        )
    for doc in service_accounts:
        if not re.search(r"azure\.workload\.identity/client-id:\s*\S+", doc):
            errors.append(
                f"ServiceAccount {doc_name(doc)}: missing workload identity client-id annotation"
            )

    scaled_objects = by_kind.get("ScaledObject", [])
    if len(scaled_objects) != 1:
        errors.append(
            f"ScaledObject: expected 1 ScaledObject, found {len(scaled_objects)}"
        )
    else:
        scaled_object = scaled_objects[0]
        if not re.search(r"(?m)^\s*-\s+type:\s*azure-servicebus\s*$", scaled_object):
            errors.append("ScaledObject: trigger type must be azure-servicebus")
        if not re.search(r'(?m)^\s*queueName:\s*"?documents"?\s*$', scaled_object):
            errors.append("ScaledObject: queueName must be documents")
        if not re.search(r'(?m)^\s*namespace:\s*"?stratum-sb"?\s*$', scaled_object):
            errors.append("ScaledObject: namespace must be the short name stratum-sb")
        if not re.search(r"(?m)^\s*minReplicaCount:\s*0\s*$", scaled_object):
            errors.append("ScaledObject: minReplicaCount must be 0 in values-aks.yaml")

    trigger_auths = by_kind.get("TriggerAuthentication", [])
    if len(trigger_auths) != 1:
        errors.append(
            "TriggerAuthentication: expected 1 TriggerAuthentication, found "
            f"{len(trigger_auths)}"
        )
    else:
        trigger_auth = trigger_auths[0]
        if not re.search(r"(?m)^\s*provider:\s*azure-workload\s*$", trigger_auth):
            errors.append(
                "TriggerAuthentication: provider must be azure-workload"
            )
        if not re.search(r"(?m)^\s*identityId:\s*\S+", trigger_auth):
            errors.append("TriggerAuthentication: identityId must be set")

    values: Dict[str, Any] = {}
    if values_text is not None:
        _, values = _parse_ingress_values(values_text)

    gateways = by_kind.get("Gateway", [])
    gateway_name = None
    hostname = None
    cert_ref = None
    if len(gateways) != 1:
        errors.append(f"Gateway: expected 1 Gateway, found {len(gateways)}")
    else:
        gateway_name, hostname, cert_ref, _ = _check_gateway(
            gateways[0], values, errors
        )

    _check_routes(by_kind.get("HTTPRoute", []), gateway_name, hostname, errors)
    _check_tls(
        by_kind.get("Certificate", []),
        by_kind.get("Issuer", []),
        gateway_name,
        hostname,
        cert_ref,
        values,
        errors,
    )
    _check_waf(
        by_kind.get("WebApplicationFirewallPolicy", []),
        gateway_name,
        values,
        errors,
    )
    _check_api_network_policy(
        by_kind.get("NetworkPolicy", []), gateway_name, values, errors
    )

    if values_text is not None:
        errors.extend(check_aks_values(values_text))

    return errors


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "render",
        nargs="?",
        help="path to helm template output; read standard input when omitted",
    )
    parser.add_argument(
        "--values",
        default=str(DEFAULT_VALUES),
        help="path to the AKS values file",
    )
    args = parser.parse_args(argv)

    if args.render:
        rendered = Path(args.render).read_text()
    else:
        rendered = sys.stdin.read()
    values_text = Path(args.values).read_text()

    errors = check_aks_render(rendered, values_text)
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print("AKS render checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
