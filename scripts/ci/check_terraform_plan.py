#!/usr/bin/env python3
"""Reject destructive Terraform plans in the ordinary deploy workflow.

Reads `terraform show -json` output from a saved plan. Any resource change with
a delete or replacement action stops the workflow before apply. Approved
migrations and replacements use the reviewed manual runbook path.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional


def check_plan(plan: Dict[str, Any]) -> List[str]:
    errors: List[str] = []
    changes = plan.get("resource_changes")
    if not isinstance(changes, list):
        return ["terraform plan: resource_changes must be a list"]

    for change in changes:
        if not isinstance(change, dict):
            errors.append("terraform plan: resource_changes entry must be an object")
            continue
        actions = (change.get("change") or {}).get("actions")
        if not isinstance(actions, list):
            errors.append(
                f"terraform plan: {change.get('address', '<unknown>')}: actions must be a list"
            )
            continue
        if "delete" not in actions:
            continue
        address = change.get("address", "<unknown>")
        resource_type = change.get("type", "<unknown>")
        action_text = ",".join(str(action) for action in actions)
        message = (
            f"terraform plan: destructive change {address} ({resource_type}) "
            f"actions={action_text}"
        )
        reason = change.get("action_reason")
        if reason:
            message += f" reason={reason}"
        errors.append(message)
    return errors


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "plan",
        nargs="?",
        help="path to terraform show -json output; read standard input when omitted",
    )
    args = parser.parse_args(argv)

    if args.plan:
        raw = Path(args.plan).read_text()
    else:
        raw = sys.stdin.read()
    try:
        plan = json.loads(raw)
    except json.JSONDecodeError as exc:
        print(f"terraform plan: invalid JSON: {exc}", file=sys.stderr)
        return 1
    if not isinstance(plan, dict):
        print("terraform plan: top-level JSON must be an object", file=sys.stderr)
        return 1

    errors = check_plan(plan)
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        print(
            "Terraform plan contains destructive changes; stop and use the reviewed manual migration path.",
            file=sys.stderr,
        )
        return 1
    print("Terraform plan has no destructive changes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
