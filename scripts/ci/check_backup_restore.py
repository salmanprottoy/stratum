#!/usr/bin/env python3
"""Guardrails for the automated backup and restore drill wiring and docs."""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path
from typing import List, Optional, Sequence

REPO = Path(__file__).resolve().parents[2]
MAKEFILE = REPO / "Makefile"
CI = REPO / ".github" / "workflows" / "ci.yml"
SCRIPT = REPO / "scripts" / "drill" / "backup_restore_drill.py"
DOCS = REPO / "docs" / "deploy" / "backup-restore-drill.md"
README = REPO / "README.md"
RUNBOOK = REPO / "docs" / "deploy" / "aks-servicebus-runbook.md"


def _missing(text: str, fragments: Sequence[str], label: str) -> List[str]:
    return [
        f"{label} is missing {fragment!r}"
        for fragment in fragments
        if fragment not in text
    ]


def _make_recipe(makefile: str, target: str) -> List[str]:
    lines = makefile.splitlines()
    try:
        start = lines.index(f"{target}:")
    except ValueError:
        return []
    recipe: List[str] = []
    for line in lines[start + 1 :]:
        if line.startswith("\t"):
            recipe.append(line[1:])
        elif not line.strip() or line.lstrip().startswith("#"):
            continue
        else:
            break
    return recipe


def _ci_job_block(ci: str, name: str) -> Optional[str]:
    lines = ci.splitlines()
    try:
        start = lines.index(f"  {name}:")
    except ValueError:
        return None
    block: List[str] = []
    for line in lines[start + 1 :]:
        if re.match(r"^  [A-Za-z0-9_-]+:\s*$", line):
            break
        block.append(line)
    return "\n".join(block)


def _ci_uses(job: str) -> List[str]:
    uses: List[str] = []
    for line in job.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        match = re.match(r"^\s*(?:-\s+)?uses:\s*(\S+)", line)
        if match:
            uses.append(match.group(1))
    return uses


def _ci_run_commands(job: str) -> List[str]:
    lines = job.splitlines()
    commands: List[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.strip().startswith("#"):
            index += 1
            continue
        match = re.match(r"^\s*(?:-\s+)?run:\s*(.*)$", line)
        if not match:
            index += 1
            continue
        value = match.group(1).strip()
        if value in ("|", "|-", ">", ">-", "|+", ">+"):
            base_indent = len(line) - len(line.lstrip())
            index += 1
            while index < len(lines):
                next_line = lines[index]
                if not next_line.strip():
                    index += 1
                    continue
                indent = len(next_line) - len(next_line.lstrip())
                if indent <= base_indent:
                    break
                command = next_line.strip()
                if not command.startswith("#"):
                    commands.append(command)
                index += 1
        else:
            if value and not value.startswith("#"):
                commands.append(value)
            index += 1
    return commands


def check_makefile_text(makefile: str) -> List[str]:
    errors: List[str] = []
    recipe = _make_recipe(makefile, "test-drill")
    prefix = (
        "uv run --project services/ai-worker python "
        "scripts/drill/backup_restore_drill.py"
    )
    executable = False
    for line in recipe:
        command = line.strip()
        while command[:1] in ("@", "-", "+"):
            command = command[1:].lstrip()
        if command.startswith(prefix):
            executable = True
            break
    if not executable:
        errors.append(
            "Makefile test-drill target has no executable command starting with "
            f"{prefix!r}"
        )
    if "make test-drill" not in makefile:
        errors.append("Makefile help must list make test-drill")
    return errors


def check_ci_text(ci: str) -> List[str]:
    job = _ci_job_block(ci, "drill")
    if job is None:
        return ["ci workflow is missing the drill job"]
    errors: List[str] = []
    uses = _ci_uses(job)
    required_uses = (
        ("actions/checkout", "checkout"),
        ("actions/setup-go", "Go setup"),
        ("astral-sh/setup-uv", "uv setup"),
        ("hashicorp/setup-terraform", "Terraform setup"),
    )
    for prefix, label in required_uses:
        if not any(use.startswith(prefix) for use in uses):
            errors.append(
                f"ci workflow drill job is missing executable {label} action ({prefix})"
            )
    commands = _ci_run_commands(job)
    if not any(re.match(r"^make test-drill(?:\s|$)", cmd) for cmd in commands):
        errors.append(
            "ci workflow drill job has no executable 'make test-drill' run command"
        )
    if not any(
        re.match(r"^uv sync --project services/ai-worker(?:\s|$)", cmd)
        for cmd in commands
    ):
        errors.append(
            "ci workflow drill job has no executable worker dependency install"
        )
    if not any(".terraform-version" in cmd for cmd in commands):
        errors.append(
            "ci workflow drill job does not read .terraform-version in a run command"
        )
    if not any(line.strip() == "runs-on: ubuntu-latest" for line in job.splitlines()):
        errors.append("ci workflow drill job must run on ubuntu-latest")
    return errors


def check_drill_script_text(script: str) -> List[str]:
    try:
        tree = ast.parse(script)
    except SyntaxError as exc:
        return [f"scripts/drill/backup_restore_drill.py has a syntax error: {exc}"]
    errors: List[str] = []
    constants = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            try:
                constants[node.targets[0].id] = ast.literal_eval(node.value)
            except (ValueError, TypeError, SyntaxError):
                pass
    expected_constants = {
        "PG_IMAGE": "pgvector/pgvector:pg17",
        "AZURITE_IMAGE": "mcr.microsoft.com/azure-storage/azurite:3.38.0",
        "PG_DUMP_ARGS": ["pg_dump", "--format=custom", "--no-owner", "--no-acl"],
        "PG_RESTORE_ARGS": ["pg_restore", "--no-owner", "--no-acl"],
    }
    for name, expected in expected_constants.items():
        if constants.get(name) != expected:
            errors.append(
                f"scripts/drill/backup_restore_drill.py {name} must be {expected!r}"
            )
    versioning = constants.get("AZURITE_VERSIONING_CONFIG")
    versioning_enabled = False
    if isinstance(versioning, str):
        try:
            versioning_enabled = (
                json.loads(versioning).get("isBlobVersioningEnabled") is True
            )
        except (json.JSONDecodeError, AttributeError):
            versioning_enabled = False
    if not versioning_enabled:
        errors.append(
            "drill script must enable Azurite blob versioning "
            "('\"isBlobVersioningEnabled\": true')"
        )

    strings = set()
    attributes = set()
    terraform_calls = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            strings.add(node.value)
        elif isinstance(node, ast.Attribute):
            attributes.add(node.attr)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "terraform_command"
            and len(node.args) >= 3
        ):
            command = node.args[2]
            if isinstance(command, ast.List) and all(
                isinstance(element, ast.Constant)
                and isinstance(element.value, str)
                for element in command.elts
            ):
                terraform_calls.add(
                    tuple(element.value for element in command.elts)
                )
    for fragment in (
        "--accountConfigAsJson",
        "schema_migrations",
        "content_sha256",
    ):
        if not any(fragment in literal for literal in strings):
            errors.append(
                f"scripts/drill/backup_restore_drill.py is missing {fragment!r}"
            )
    for attribute in ("is_current_version", "version_id"):
        if attribute not in attributes:
            errors.append(
                f"scripts/drill/backup_restore_drill.py is missing {attribute!r}"
            )
    if ("state", "list") not in terraform_calls:
        errors.append(
            "scripts/drill/backup_restore_drill.py must invoke terraform state list"
        )
    if not any(
        command[:1] == ("plan",)
        and "-detailed-exitcode" in command
        and "-refresh=false" in command
        for command in terraform_calls
    ):
        errors.append(
            "scripts/drill/backup_restore_drill.py must invoke "
            "terraform plan -detailed-exitcode -refresh=false"
        )
    return errors


def check_docs_text(docs: str, readme: str, runbook: str) -> List[str]:
    errors = _missing(
        docs,
        [
            "make test-drill",
            "PostgreSQL",
            "Blob",
            "Terraform state",
            "pg_dump --format=custom --no-owner --no-acl",
            "pg_restore --no-owner --no-acl",
            "aks-servicebus-runbook.md",
            "section 4.1",
            "isBlobVersioningEnabled",
            "terraform plan",
            "live Azure",
            "Not proven locally",
            "terraform state rm",
            "lock",
            "Service Bus",
        ],
        "docs/deploy/backup-restore-drill.md",
    )
    errors.extend(
        _missing(
            readme,
            ["make test-drill", "backup-restore-drill.md"],
            "README",
        )
    )
    errors.extend(
        _missing(
            runbook,
            ["backup-restore-drill.md", "make test-drill"],
            "runbook",
        )
    )
    return errors


def check_repo_texts(
    *,
    makefile: str,
    ci: str,
    script: str,
    docs: str,
    readme: str,
    runbook: str,
) -> List[str]:
    errors: List[str] = []
    errors.extend(check_makefile_text(makefile))
    errors.extend(check_ci_text(ci))
    errors.extend(check_drill_script_text(script))
    errors.extend(check_docs_text(docs, readme, runbook))
    return errors


def check_repo() -> List[str]:
    return check_repo_texts(
        makefile=MAKEFILE.read_text(),
        ci=CI.read_text(),
        script=SCRIPT.read_text(),
        docs=DOCS.read_text(),
        readme=README.read_text(),
        runbook=RUNBOOK.read_text(),
    )


def main() -> int:
    errors = check_repo()
    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1
    print("backup restore drill guardrails passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
