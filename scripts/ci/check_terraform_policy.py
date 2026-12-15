#!/usr/bin/env python3
"""Reject Terraform resources that hand out static cloud secrets.

The Azure deployment must use workload identity, not Service Bus authorization
rules, storage account keys or SAS resources. This static policy check runs in
CI without Azure credentials. The runbook plan check covers the same rule on
the actual plan.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import List, Optional

BLOCK_RE = re.compile(r'^\s*(resource|data)\s+"([^"]+)"\s+"([^"]+)"')
FORBIDDEN_PARTS = ("authorization_rule", "storage_account_key")
FORBIDDEN_SUFFIXES = ("_sas",)


def forbidden_reason(resource_type: str) -> Optional[str]:
    for part in FORBIDDEN_PARTS:
        if part in resource_type:
            return part
    for suffix in FORBIDDEN_SUFFIXES:
        if resource_type.endswith(suffix):
            return suffix
    return None


def scan_text(text: str, filename: str = "<input>") -> List[str]:
    errors = []
    for lineno, line in enumerate(text.splitlines(), 1):
        match = BLOCK_RE.match(line)
        if not match:
            continue
        block, resource_type, name = match.groups()
        reason = forbidden_reason(resource_type)
        if reason:
            errors.append(
                f"{filename}:{lineno}: forbidden {block} type "
                f"{resource_type}.{name} ({reason})"
            )
    return errors


def scan_directory(directory: Path) -> List[str]:
    errors = []
    for path in sorted(Path(directory).rglob("*.tf")):
        errors.extend(scan_text(path.read_text(), str(path)))
    return errors


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "directory",
        nargs="?",
        default="infra/terraform/azure",
        help="Terraform directory to scan",
    )
    args = parser.parse_args(argv)

    errors = scan_directory(Path(args.directory))
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print("Terraform secret policy passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
