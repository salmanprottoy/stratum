#!/usr/bin/env python3
"""Parse Helm release state, history and migrate-job logs for the deploy workflow."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, List, Optional


def _valid_revision(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def release_live(releases: Any, release: str) -> bool:
    if not isinstance(releases, list):
        raise ValueError("release list is not a JSON array")
    for entry in releases:
        if (
            isinstance(entry, dict)
            and entry.get("name") == release
            and entry.get("status") == "deployed"
        ):
            return True
    return False


def deployed_revision(history: Any) -> int:
    if not isinstance(history, list):
        raise ValueError("Helm history is not a JSON array")
    deployed = [
        entry["revision"]
        for entry in history
        if isinstance(entry, dict)
        and entry.get("status") == "deployed"
        and _valid_revision(entry.get("revision"))
    ]
    if len(deployed) != 1:
        raise ValueError(
            f"expected exactly one deployed revision, found {len(deployed)}"
        )
    return deployed[0]


def latest_revision(history: Any) -> int:
    if not isinstance(history, list):
        raise ValueError("Helm history is not a JSON array")
    revisions = [
        entry["revision"]
        for entry in history
        if isinstance(entry, dict) and _valid_revision(entry.get("revision"))
    ]
    if not revisions:
        raise ValueError("Helm history has no valid revisions")
    return max(revisions)


def migration_state(lines: List[str]) -> str:
    applied = "unknown"
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict) or record.get("msg") != "migrations applied":
            continue
        versions = record.get("versions")
        if versions is None or versions == []:
            applied = "false"
        elif isinstance(versions, list) and all(
            isinstance(item, str) for item in versions
        ):
            applied = "true"
        else:
            applied = "unknown"
    return applied


def _load(stream: Any) -> Any:
    try:
        return json.load(stream)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"invalid JSON: {exc}") from exc


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    release = sub.add_parser("release-live")
    release.add_argument("--release", required=True)
    sub.add_parser("deployed-revision")
    sub.add_parser("latest-revision")
    sub.add_parser("migration-state")
    args = parser.parse_args(argv)

    try:
        if args.command == "release-live":
            print("true" if release_live(_load(sys.stdin), args.release) else "false")
        elif args.command == "deployed-revision":
            print(deployed_revision(_load(sys.stdin)))
        elif args.command == "latest-revision":
            print(latest_revision(_load(sys.stdin)))
        elif args.command == "migration-state":
            print(migration_state(sys.stdin.read().splitlines()))
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
