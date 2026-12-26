#!/usr/bin/env python3
"""Check that Prometheus has healthy targets for every API and relay replica."""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

REQUEST_TIMEOUT_SECONDS = 5.0
POLL_INTERVAL_SECONDS = 2.0
STATIC_TARGETS = (
    ("cert-manager", "9402"),
    ("otel-collector", "8889"),
)


def _target_port(target: Dict[str, Any]) -> str:
    labels = target.get("labels") or {}
    instance = str(labels.get("instance", ""))
    if instance:
        if "://" in instance:
            parsed = urlsplit(instance)
            return str(parsed.port or "")
        if ":" in instance:
            return instance.rsplit(":", 1)[1]
    scrape_url = str(target.get("scrapeUrl", ""))
    if scrape_url:
        parsed = urlsplit(scrape_url)
        return str(parsed.port or "")
    return ""


def target_counts(targets: List[Dict[str, Any]]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for target in targets:
        if target.get("health") != "up":
            continue
        labels = target.get("labels") or {}
        service = labels.get("service", "")
        if service:
            counts[service] = counts.get(service, 0) + 1
    return counts


def static_target_counts(targets: List[Dict[str, Any]]) -> Dict[tuple[str, str], int]:
    counts: Dict[tuple[str, str], int] = {}
    for target in targets:
        if target.get("health") != "up":
            continue
        labels = target.get("labels") or {}
        job = labels.get("job", "")
        port = _target_port(target)
        if job and port:
            key = (job, port)
            counts[key] = counts.get(key, 0) + 1
    return counts


def check_targets(
    targets: List[Dict[str, Any]],
    release: str,
    api_replicas: int,
    relay_replicas: int,
) -> List[str]:
    counts = target_counts(targets)
    static_counts = static_target_counts(targets)
    errors: List[str] = []
    checks = (
        (f"{release}-stratum-api-metrics", max(1, api_replicas)),
        (f"{release}-stratum-relay-metrics", max(1, relay_replicas)),
    )
    for name, expected in checks:
        healthy = counts.get(name, 0)
        if healthy < expected:
            errors.append(
                f"{name}: expected at least {expected} healthy targets, found {healthy}"
            )
    for job, port in STATIC_TARGETS:
        healthy = static_counts.get((job, port), 0)
        if healthy < 1:
            errors.append(
                f"{job} (port {port}): expected at least 1 healthy target, found {healthy}"
            )
    return errors


def fetch_targets(url: str, request_timeout: float) -> List[Dict[str, Any]]:
    with urllib.request.urlopen(url, timeout=request_timeout) as response:
        data = json.load(response)
    return data["data"]["activeTargets"]


def wait_for_targets(
    url: str,
    release: str,
    api_replicas: int,
    relay_replicas: int,
    timeout: float = 60.0,
    request_timeout: float = REQUEST_TIMEOUT_SECONDS,
    poll_interval: float = POLL_INTERVAL_SECONDS,
) -> List[str]:
    deadline = time.monotonic() + max(0.0, timeout)
    last_errors = ["no Prometheus targets response"]
    while True:
        try:
            targets = fetch_targets(url, request_timeout)
            errors = check_targets(
                targets, release, api_replicas, relay_replicas
            )
            if not errors:
                return []
            last_errors = errors
        except (OSError, ValueError, KeyError, TypeError) as exc:
            last_errors = [f"could not read Prometheus targets: {exc}"]
        if time.monotonic() >= deadline:
            return last_errors
        time.sleep(poll_interval)


def load_targets(path: str) -> List[Dict[str, Any]]:
    data = json.loads(Path(path).read_text())
    if isinstance(data, dict) and "data" in data:
        return data["data"]["activeTargets"]
    if isinstance(data, list):
        return data
    raise ValueError("targets JSON must be a list or a Prometheus API response")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", help="Prometheus targets API URL")
    parser.add_argument("--targets", help="path to a saved targets JSON file")
    parser.add_argument("--release", required=True, help="Helm release name")
    parser.add_argument("--api-replicas", type=int, required=True)
    parser.add_argument("--relay-replicas", type=int, required=True)
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument(
        "--request-timeout",
        type=float,
        default=REQUEST_TIMEOUT_SECONDS,
        help="timeout in seconds for each Prometheus targets request",
    )
    args = parser.parse_args(argv)
    if not args.url and not args.targets:
        parser.error("provide --url or --targets")
    if args.request_timeout <= 0:
        parser.error("--request-timeout must be positive")
    if args.timeout < 0:
        parser.error("--timeout must be non-negative")

    if args.url:
        errors = wait_for_targets(
            args.url,
            args.release,
            args.api_replicas,
            args.relay_replicas,
            timeout=args.timeout,
            request_timeout=args.request_timeout,
        )
    else:
        try:
            targets = load_targets(args.targets)
        except (OSError, ValueError, KeyError) as exc:
            print(f"could not read Prometheus targets: {exc}", file=sys.stderr)
            return 1
        errors = check_targets(
            targets, args.release, args.api_replicas, args.relay_replicas
        )

    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print("API, relay, cert-manager and otel-collector metrics targets are healthy")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
