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


def target_counts(targets: List[Dict[str, Any]]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for target in targets:
        if target.get("health") != "up":
            continue
        service = target.get("labels", {}).get("service", "")
        if service:
            counts[service] = counts.get(service, 0) + 1
    return counts


def check_targets(
    targets: List[Dict[str, Any]],
    release: str,
    api_replicas: int,
    relay_replicas: int,
) -> List[str]:
    counts = target_counts(targets)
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
    return errors


def fetch_targets(url: str, timeout: float) -> List[Dict[str, Any]]:
    deadline = time.time() + timeout
    last_error = "no response"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                data = json.load(response)
            return data["data"]["activeTargets"]
        except (OSError, ValueError, KeyError) as exc:
            last_error = str(exc)
            time.sleep(2)
    raise RuntimeError(f"could not read Prometheus targets: {last_error}")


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
    args = parser.parse_args(argv)
    if not args.url and not args.targets:
        parser.error("provide --url or --targets")

    try:
        if args.url:
            targets = fetch_targets(args.url, args.timeout)
        else:
            targets = load_targets(args.targets)
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        print(f"could not read Prometheus targets: {exc}", file=sys.stderr)
        return 1

    errors = check_targets(
        targets, args.release, args.api_replicas, args.relay_replicas
    )
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print("API and relay metrics targets are healthy")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
