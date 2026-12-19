#!/usr/bin/env python3
"""Parse Helm release state, history and migrate-job logs for the deploy workflow."""

from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any, List, Optional


POD_LOG_SEPARATOR = "---stratum-migrate-pod---"


def _valid_revision(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _validated_history(history: Any) -> List[tuple[int, dict[str, Any]]]:
    if not isinstance(history, list):
        raise ValueError("Helm history is not a JSON array")
    entries: List[tuple[int, dict[str, Any]]] = []
    for entry in history:
        if not isinstance(entry, dict):
            raise ValueError("Helm history entry is not a JSON object")
        revision = entry.get("revision")
        if not _valid_revision(revision):
            raise ValueError("Helm history entry has an invalid revision")
        entries.append((revision, entry))
    return entries


def release_state(releases: Any, release: str) -> str:
    if not isinstance(releases, list):
        raise ValueError("release list is not a JSON array")
    present = False
    for entry in releases:
        if isinstance(entry, dict) and entry.get("name") == release:
            if entry.get("status") == "deployed":
                return "live"
            present = True
    return "present" if present else "absent"


def release_live(releases: Any, release: str) -> bool:
    return release_state(releases, release) == "live"


def deployed_revision(history: Any) -> int:
    entries = _validated_history(history)
    deployed = [
        revision
        for revision, entry in entries
        if entry.get("status") == "deployed"
    ]
    if len(deployed) != 1:
        raise ValueError(
            f"expected exactly one deployed revision, found {len(deployed)}"
        )
    return deployed[0]


def latest_revision(history: Any) -> int:
    entries = _validated_history(history)
    if not entries:
        raise ValueError("Helm history has no revisions")
    return max(revision for revision, _ in entries)


def owned_revision(history: Any, expected_revision: int, marker: str) -> int:
    if not _valid_revision(expected_revision):
        raise ValueError("expected Helm revision is not a positive integer")
    if not isinstance(marker, str) or not marker:
        raise ValueError("deployment marker is empty")
    entries = _validated_history(history)
    if not entries:
        raise ValueError("Helm history has no revisions")
    revision, entry = max(entries, key=lambda item: item[0])
    if revision != expected_revision:
        raise ValueError(
            f"current Helm revision {revision} does not match deployed revision "
            f"{expected_revision}"
        )
    if entry.get("status") != "deployed":
        raise ValueError(
            f"current Helm revision {revision} is not deployed"
        )
    description = entry.get("description")
    if not isinstance(description, str) or description != marker:
        raise ValueError(
            "current Helm release deployment marker does not match this run"
        )
    return revision


def upgrade_revision(output: str) -> int:
    stripped = output.strip()
    if not stripped:
        raise ValueError("Helm upgrade output is empty")
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict):
        revision = parsed.get("revision")
        if _valid_revision(revision):
            return revision
        raise ValueError("Helm upgrade JSON has no valid revision")
    matches = re.findall(r"(?m)^\s*REVISION:\s*(\d+)\s*$", output)
    if not matches:
        raise ValueError("Helm upgrade output has no REVISION line")
    revision = int(matches[-1])
    if not _valid_revision(revision):
        raise ValueError("Helm upgrade REVISION is not a positive integer")
    return revision


def _migration_record_state(record: Any) -> Optional[str]:
    if not isinstance(record, dict) or record.get("msg") != "migrations applied":
        return None
    if "versions" not in record:
        return "unknown"
    versions = record["versions"]
    if versions is None or versions == []:
        return "false"
    if isinstance(versions, list) and all(
        isinstance(item, str) for item in versions
    ):
        return "true"
    return "unknown"


def migration_state(lines: List[str]) -> str:
    states: List[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        state = _migration_record_state(record)
        if state is not None:
            states.append(state)
    if not states or any(state == "unknown" for state in states):
        return "unknown"
    if len(set(states)) != 1:
        return "unknown"
    return states[0]


def migration_record(lines: List[str], logs_status: int) -> str:
    if logs_status != 0:
        return "unknown"
    if any(line.strip() == POD_LOG_SEPARATOR for line in lines):
        sections: List[List[str]] = []
        current: Optional[List[str]] = None
        for line in lines:
            if line.strip() == POD_LOG_SEPARATOR:
                if current is not None:
                    sections.append(current)
                current = []
            elif current is not None:
                if line.strip():
                    current.append(line)
        if current is not None:
            sections.append(current)
        if not sections:
            return "unknown"
        states = [migration_state(section) for section in sections]
        if any(state == "unknown" for state in states):
            return "unknown"
        if len(set(states)) != 1:
            return "unknown"
        return states[0]
    return migration_state(lines)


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
    state = sub.add_parser("release-state")
    state.add_argument("--release", required=True)
    sub.add_parser("deployed-revision")
    sub.add_parser("latest-revision")
    owned = sub.add_parser("owned-revision")
    owned.add_argument("--revision", type=int, required=True)
    owned.add_argument("--marker", required=True)
    sub.add_parser("upgrade-revision")
    sub.add_parser("migration-state")
    record = sub.add_parser("migration-record")
    record.add_argument("--status", type=int, required=True)
    args = parser.parse_args(argv)

    try:
        if args.command == "release-live":
            print("true" if release_live(_load(sys.stdin), args.release) else "false")
        elif args.command == "release-state":
            print(release_state(_load(sys.stdin), args.release))
        elif args.command == "deployed-revision":
            print(deployed_revision(_load(sys.stdin)))
        elif args.command == "latest-revision":
            print(latest_revision(_load(sys.stdin)))
        elif args.command == "owned-revision":
            print(
                owned_revision(
                    _load(sys.stdin), args.revision, args.marker
                )
            )
        elif args.command == "upgrade-revision":
            print(upgrade_revision(sys.stdin.read()))
        elif args.command == "migration-state":
            print(migration_state(sys.stdin.read().splitlines()))
        elif args.command == "migration-record":
            print(
                migration_record(
                    sys.stdin.read().splitlines(), args.status
                )
            )
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
