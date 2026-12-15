#!/usr/bin/env python3
"""Check the rendered AKS Helm release for drift fixed in PR #16.

Reads `helm template` output and the AKS values file. It fails when the
rendered resources lose the migrate hook database URL, the numeric user IDs,
the worker scale-to-zero defaults, the seed key placeholder or the workload
identity wiring.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional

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

    return errors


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
    secret_database_url = None
    for doc in secret_docs:
        match = re.search(r'(?m)^\s+DATABASE_URL:\s*"([^"]+)"\s*$', doc)
        if match:
            secret_database_url = match.group(1)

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
        if "secretKeyRef" in migrate:
            errors.append(
                "migrate Job: DATABASE_URL must come from values, not a secretKeyRef"
            )
        match = re.search(
            r'(?ms)^[ \t]*- name: DATABASE_URL\s*\n[ \t]+value:\s*"([^"]+)"',
            migrate,
        )
        if not match:
            errors.append(
                "migrate Job: DATABASE_URL must be set from values as a direct value"
            )
        elif secret_database_url is not None and match.group(1) != secret_database_url:
            errors.append(
                "migrate Job: DATABASE_URL does not match the database.url value"
            )

    if seed is None:
        errors.append(
            "seed Job is missing (check seed.enabled and seed.apiKey in values-aks.yaml)"
        )
    else:
        command = re.search(
            r'(?m)^\s*command:\s*\["/seed".*"-key",\s*""\]\s*$', seed
        )
        if not command:
            errors.append(
                "seed Job: apiKey must stay an empty placeholder in values-aks.yaml"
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
        if "servicebus.windows.net" in scaled_object:
            errors.append("ScaledObject: namespace must not be a Service Bus FQDN")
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
