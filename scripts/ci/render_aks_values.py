#!/usr/bin/env python3
"""Render the private AKS Helm values overlay from Terraform outputs.

The committed `values-aks.yaml` keeps placeholders. This script builds a JSON
overlay (JSON is valid YAML for Helm) with the real resource names, image tag
and secrets. It never prints secret values.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import sys
from pathlib import Path
from typing import Dict, List, Mapping, Optional
from urllib.parse import quote

PROVIDERS = ("fake", "openai")
TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
SEED_KEY_RE = re.compile(r"^sk_stratum_[A-Za-z0-9_-]{32,}$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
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
FRONTEND_NAME_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._-]{0,78}[A-Za-z0-9])?$")

REQUIRED_OUTPUTS = (
    "acr_login_server",
    "servicebus_namespace",
    "storage_account",
    "postgres_fqdn",
    "postgres_admin_login",
    "api_identity_client_id",
    "worker_identity_client_id",
    "keda_identity_client_id",
    "agc_id",
    "agc_frontend_name",
    "waf_policy_id",
    "agc_subnet_prefix",
)


def _output_value(outputs: Mapping[str, object], key: str) -> str:
    item = outputs.get(key)
    if isinstance(item, dict) and "value" in item:
        item = item["value"]
    if not isinstance(item, str) or not item.strip():
        raise ValueError(f"Terraform output {key!r} is missing or empty")
    return item.strip()


def _env(
    environ: Mapping[str, str],
    name: str,
    default: Optional[str] = None,
    required: bool = False,
) -> str:
    value = environ.get(name)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ValueError(f"{name} is required")
        return default if default is not None else ""
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value.strip()


def _secret(
    environ: Mapping[str, str],
    name: str,
    required: bool = False,
) -> str:
    """Read a secret without trimming it; Terraform receives the same value."""
    value = environ.get(name)
    if value is None or value == "":
        if required:
            raise ValueError(f"{name} is required")
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value


def _provider(
    environ: Mapping[str, str],
    name: str,
    default_base_url: str,
    default_model: str,
    openai_key: str,
) -> Dict[str, str]:
    provider = _env(environ, f"{name.upper()}_PROVIDER", "fake").lower()
    if provider not in PROVIDERS:
        raise ValueError(
            f"{name.upper()}_PROVIDER must be one of {', '.join(PROVIDERS)}"
        )
    if provider == "openai" and not openai_key.strip():
        raise ValueError(
            f"OPENAI_API_KEY is required when {name.upper()}_PROVIDER is openai"
        )
    return {
        "provider": provider,
        "baseUrl": _env(environ, f"{name.upper()}_BASE_URL", default_base_url),
        "model": _env(environ, f"{name.upper()}_MODEL", default_model),
        "apiKey": openai_key if provider == "openai" else "",
    }


def build_overlay(
    outputs: Mapping[str, object], environ: Mapping[str, str]
) -> Dict[str, object]:
    """Build the Helm values overlay. Raises ValueError on bad input."""
    values = {key: _output_value(outputs, key) for key in REQUIRED_OUTPUTS}

    password = _secret(environ, "POSTGRES_ADMIN_PASSWORD", required=True)
    seed_key = _secret(environ, "SEED_API_KEY", required=True)
    if not SEED_KEY_RE.fullmatch(seed_key):
        raise ValueError(
            "SEED_API_KEY must start with sk_stratum_ and have at least 32 characters after the prefix"
        )

    image_tag = _env(environ, "IMAGE_TAG", required=True)
    if not TAG_RE.fullmatch(image_tag) or image_tag == "latest":
        raise ValueError("IMAGE_TAG must be a safe Docker tag")

    tenant_slug = _env(environ, "SEED_TENANT_SLUG", "demo")
    if not SLUG_RE.fullmatch(tenant_slug):
        raise ValueError("SEED_TENANT_SLUG must be a lowercase slug")

    openai_key = _secret(environ, "OPENAI_API_KEY")
    embedding = _provider(
        environ,
        "embedding",
        "https://api.openai.com/v1",
        "text-embedding-3-small",
        openai_key,
    )
    llm = _provider(
        environ,
        "llm",
        "https://api.openai.com/v1",
        "gpt-4o-mini",
        openai_key,
    )

    api_hostname = _env(environ, "API_HOSTNAME", required=True)
    if not HOSTNAME_RE.fullmatch(api_hostname):
        raise ValueError(
            "API_HOSTNAME must be a lowercase DNS hostname with at least one dot and no scheme, port or path"
        )
    acme_email = _env(environ, "ACME_EMAIL", required=True)
    if not EMAIL_RE.fullmatch(acme_email):
        raise ValueError("ACME_EMAIL must be a valid email address")
    if not AGC_ID_RE.fullmatch(values["agc_id"]):
        raise ValueError("agc_id output must be an AGC resource ID")
    if not FRONTEND_NAME_RE.fullmatch(values["agc_frontend_name"]):
        raise ValueError("agc_frontend_name output must be a valid AGC frontend name")
    if not WAF_ID_RE.fullmatch(values["waf_policy_id"]):
        raise ValueError("waf_policy_id output must be a WAF policy resource ID")
    try:
        agc_subnet = ipaddress.ip_network(values["agc_subnet_prefix"], strict=False)
    except ValueError as exc:
        raise ValueError("agc_subnet_prefix output must be a valid CIDR") from exc
    if agc_subnet.version != 4 or agc_subnet.prefixlen < 16:
        raise ValueError(
            "agc_subnet_prefix output must be a specific IPv4 CIDR, not a world-open range"
        )

    acr = values["acr_login_server"]
    servicebus = values["servicebus_namespace"]
    storage = values["storage_account"]
    database_credentials = (
        f"{quote(values['postgres_admin_login'], safe='')}:"
        f"{quote(password, safe='')}"
    )
    database_url = (
        f"postgres://{database_credentials}@"
        f"{values['postgres_fqdn']}:6432/stratum?sslmode=require"
    )
    direct_database_url = (
        f"postgres://{database_credentials}@"
        f"{values['postgres_fqdn']}:5432/stratum?sslmode=require"
    )

    overlay: Dict[str, object] = {
        "images": {
            "api": {
                "repository": f"{acr}/stratum/ingest-api",
                "tag": image_tag,
            },
            "worker": {
                "repository": f"{acr}/stratum/ai-worker",
                "tag": image_tag,
            },
        },
        "database": {
            "url": database_url,
            "directUrl": direct_database_url,
        },
        "broker": {
            "backend": "servicebus",
            "servicebus": {
                "fqdn": f"{servicebus}.servicebus.windows.net",
                "namespace": servicebus,
                "queue": "documents",
            },
        },
        "storage": {
            "backend": "azure",
            "accountUrl": f"https://{storage}.blob.core.windows.net",
            "container": "documents",
        },
        "embedding": embedding,
        "llm": llm,
        "workloadIdentity": {
            "enabled": True,
            "apiClientId": values["api_identity_client_id"],
            "workerClientId": values["worker_identity_client_id"],
            "kedaClientId": values["keda_identity_client_id"],
        },
        "seed": {
            "enabled": True,
            "tenantSlug": tenant_slug,
            "apiKey": seed_key,
        },
        "ingress": {
            "enabled": True,
            "hostname": api_hostname,
            "alb": {
                "id": values["agc_id"],
                "frontendName": values["agc_frontend_name"],
            },
            "tls": {"acmeEmail": acme_email},
            "waf": {"policyId": values["waf_policy_id"]},
        },
        "networkPolicy": {
            "apiIngressCidrs": [values["agc_subnet_prefix"]],
        },
    }
    # Keep the in-cluster collector URL from values-aks.yaml unless an operator
    # sets OTEL_ENDPOINT explicitly.
    otel_endpoint = _env(environ, "OTEL_ENDPOINT", "")
    if otel_endpoint:
        overlay["otel"] = {"endpoint": otel_endpoint}
    return overlay


def main(
    argv: Optional[List[str]] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--terraform-output",
        required=True,
        help="path to `terraform output -json`",
    )
    parser.add_argument(
        "--output",
        required=True,
        help="path for the private JSON values overlay",
    )
    args = parser.parse_args(argv)
    env = os.environ if environ is None else environ

    try:
        outputs = json.loads(Path(args.terraform_output).read_text())
        overlay = build_overlay(outputs, env)
        destination = Path(args.output)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(destination.name + ".tmp")
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            0o600,
        )
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            json.dump(overlay, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(temporary, destination)
        os.chmod(destination, 0o600)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        if "temporary" in locals():
            try:
                temporary.unlink()
            except OSError:
                pass
        print(f"render_aks_values: {exc}", file=sys.stderr)
        return 2

    print(f"wrote {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
