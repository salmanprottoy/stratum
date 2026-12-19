#!/usr/bin/env python3
"""Validate Helm release histories and print rollback commands.

The deploy workflow pipes `helm history -o json` for the application and
observability releases into this script after deployment. The check does not
contact the cluster. It fails when the latest revision is not deployed or when
an upgrade has no previous superseded revision to roll back to. For a first
install it prints the uninstall path instead.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

Entry = Dict[str, Any]


def _is_revision(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def check_history(
    history: Any, release: str, kind: str, require_previous: bool = True
) -> Tuple[Optional[int], List[str]]:
    """Return the rollback target revision and a list of history errors."""
    if not isinstance(history, list) or not history:
        return None, [f"{kind} {release}: Helm history is empty or invalid"]

    errors: List[str] = []
    entries: List[Entry] = []
    revisions: List[int] = []
    for entry in history:
        if not isinstance(entry, dict):
            errors.append(f"{kind} {release}: invalid history entry {entry!r}")
            continue
        revision = entry.get("revision")
        status = entry.get("status")
        if not _is_revision(revision) or not isinstance(status, str) or not status:
            errors.append(
                f"{kind} {release}: invalid history entry with "
                f"revision={revision!r} status={status!r}"
            )
            continue
        entries.append(entry)
        revisions.append(revision)

    if len(revisions) != len(set(revisions)):
        errors.append(f"{kind} {release}: duplicate revisions in Helm history")
    if errors:
        return None, errors

    latest = max(entries, key=lambda entry: entry["revision"])
    latest_revision = latest["revision"]
    latest_status = latest["status"]
    if latest_status != "deployed":
        return None, [
            f"{kind} {release}: latest revision {latest_revision} has status "
            f"{latest_status!r}; expected 'deployed'"
        ]

    deployed = [entry["revision"] for entry in entries if entry["status"] == "deployed"]
    if len(deployed) != 1:
        errors.append(
            f"{kind} {release}: expected exactly one deployed revision, "
            f"found {len(deployed)}"
        )

    if latest_revision == 1:
        return None, errors

    candidates = [
        entry["revision"]
        for entry in entries
        if entry["revision"] < latest_revision and entry["status"] == "superseded"
    ]
    if not candidates:
        if require_previous:
            errors.append(
                f"{kind} {release}: latest revision {latest_revision} has no "
                "superseded rollback target"
            )
        return None, errors
    return max(candidates), errors


def _latest_revision(history: Any) -> Optional[int]:
    revisions = [
        entry["revision"]
        for entry in history
        if isinstance(entry, dict) and _is_revision(entry.get("revision"))
    ]
    return max(revisions) if revisions else None


def rollback_command(
    release: str, namespace: str, target: Optional[int]
) -> str:
    if target is None:
        return f"helm uninstall {release} -n {namespace}"
    return (
        f"helm rollback {release} {target} -n {namespace} "
        "--wait --timeout 10m"
    )


def format_summary(
    kind: str,
    release: str,
    namespace: str,
    target: Optional[int],
    deployed_revision: Optional[int],
) -> List[str]:
    revision = "uninstall" if target is None else str(target)
    deployed = "" if deployed_revision is None else str(deployed_revision)
    return [
        f"{kind}_release={release}",
        f"{kind}_namespace={namespace}",
        f"{kind}_deployed_revision={deployed}",
        f"{kind}_rollback_revision={revision}",
        f"{kind}_rollback_command={rollback_command(release, namespace, target)}",
    ]


def load_history(path: Path, kind: str, release: str) -> Tuple[Any, Optional[str]]:
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except OSError as exc:
        return None, f"{kind} {release}: cannot read Helm history: {exc}"
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"{kind} {release}: invalid JSON in Helm history: {exc}"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-history", required=True, type=Path)
    parser.add_argument("--observability-history", required=True, type=Path)
    parser.add_argument("--release", required=True)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--observability-release", required=True)
    parser.add_argument("--observability-namespace", required=True)
    parser.add_argument(
        "--app-was-live",
        choices=("true", "false"),
        default="true",
        help="whether the application release was deployed before this deploy",
    )
    args = parser.parse_args(argv)

    app_history, app_error = load_history(args.app_history, "app", args.release)
    obs_history, obs_error = load_history(
        args.observability_history,
        "observability",
        args.observability_release,
    )
    errors: List[str] = []
    if app_error:
        errors.append(app_error)
    if obs_error:
        errors.append(obs_error)

    app_target: Optional[int] = None
    obs_target: Optional[int] = None
    app_live = args.app_was_live == "true"
    if app_error is None:
        app_target, app_history_errors = check_history(
            app_history, args.release, "app", require_previous=app_live
        )
        errors.extend(app_history_errors)
        if app_live and app_target is None and not app_history_errors:
            errors.append(
                f"app {args.release}: release was live before deploy but has only "
                "deployed revision 1; refusing uninstall"
            )
        if not app_live:
            app_target = None
    if obs_error is None:
        obs_target, obs_history_errors = check_history(
            obs_history, args.observability_release, "observability"
        )
        errors.extend(obs_history_errors)

    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1

    for line in format_summary(
        "app",
        args.release,
        args.namespace,
        app_target,
        _latest_revision(app_history),
    ):
        print(line)
    for line in format_summary(
        "observability",
        args.observability_release,
        args.observability_namespace,
        obs_target,
        _latest_revision(obs_history),
    ):
        print(line)
    print(
        "note=A Helm rollback does not run the migration hook; "
        "verify schema compatibility before rolling back."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
