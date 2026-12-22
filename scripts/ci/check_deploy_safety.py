#!/usr/bin/env python3
"""Static deployment safety guardrails for ticket 34.

The checks run without Azure credentials. They require:
- a monthly Azure consumption budget alert with a real email recipient;
- a CanNotDelete lock on the application resource group;
- a CanNotDelete lock on the Terraform state resource group in the bootstrap;
- lifecycle prevent_destroy protections for data services and the lock;
- workflow wiring for budget inputs, post-deploy smoke and rollback checks.
"""

from __future__ import annotations

import argparse
import ast
import math
import re
import shlex
import sys
import textwrap
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

REPO = Path(__file__).resolve().parents[2]
MAIN = Path("infra/terraform/azure/main.tf")
VARIABLES = Path("infra/terraform/azure/variables.tf")
BOOTSTRAP = Path("scripts/ci/bootstrap_azure_oidc.sh")
WORKFLOW = Path(".github/workflows/deploy.yml")
ROLLBACK_SCRIPT = Path("scripts/ci/check_helm_rollback.py")
SMOKE_SCRIPT = Path("scripts/smoke.sh")

DATA_RESOURCES = (
    ("azurerm_servicebus_namespace", "main"),
    ("azurerm_servicebus_queue", "documents"),
    ("azurerm_storage_account", "main"),
    ("azapi_resource", "documents_container"),
    ("azurerm_postgresql_flexible_server", "main"),
    ("azurerm_postgresql_flexible_server_database", "stratum"),
)

EXPECTED_BUDGET_NOTIFICATIONS = (
    ("80", "Actual"),
    ("100", "Forecasted"),
    ("100", "Actual"),
)

RESOURCE_RE = re.compile(r'(?m)^\s*resource\s+"([^"]+)"\s+"([^"]+)"\s*\{')
VARIABLE_RE = re.compile(r'(?m)^\s*variable\s+"([^"]+)"\s*\{')


def _brace_body(text: str, open_index: int) -> Optional[str]:
    """Return the body between matching braces, ignoring comments and strings."""
    depth = 0
    index = open_index
    length = len(text)
    while index < length:
        char = text[index]
        if char == '"':
            index += 1
            while index < length:
                if text[index] == "\\":
                    index += 2
                    continue
                if text[index] == '"':
                    break
                index += 1
            index += 1
            continue
        if char == "#" or (
            char == "/" and index + 1 < length and text[index + 1] == "/"
        ):
            newline = text.find("\n", index)
            if newline == -1:
                return None
            index = newline + 1
            continue
        if char == "/" and index + 1 < length and text[index + 1] == "*":
            end = text.find("*/", index + 2)
            if end == -1:
                return None
            index = end + 2
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[open_index + 1 : index]
        index += 1
    return None


def _strip_hcl(text: str) -> str:
    """Blank HCL comments and heredoc bodies in one lexical pass."""
    result: List[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == '"':
            result.append(char)
            index += 1
            while index < length:
                inner = text[index]
                result.append(inner)
                index += 1
                if inner == "\\" and index < length:
                    result.append(text[index])
                    index += 1
                    continue
                if inner == '"':
                    break
            continue
        if char == "#" or (
            char == "/" and index + 1 < length and text[index + 1] == "/"
        ):
            while index < length and text[index] != "\n":
                result.append(" ")
                index += 1
            continue
        if char == "/" and index + 1 < length and text[index + 1] == "*":
            result.append(" ")
            result.append(" ")
            index += 2
            while index < length:
                if text[index] == "*" and index + 1 < length and text[index + 1] == "/":
                    result.append(" ")
                    result.append(" ")
                    index += 2
                    break
                result.append("\n" if text[index] == "\n" else " ")
                index += 1
            continue
        if char == "<" and index + 1 < length and text[index + 1] == "<":
            cursor = index + 2
            indented = False
            if cursor < length and text[cursor] == "-":
                indented = True
                cursor += 1
            quote_char = ""
            if cursor < length and text[cursor] in "\"'":
                quote_char = text[cursor]
                cursor += 1
            if cursor < length and (text[cursor].isalpha() or text[cursor] == "_"):
                start = cursor
                cursor += 1
                while cursor < length and (
                    text[cursor].isalnum() or text[cursor] in "_-"
                ):
                    cursor += 1
                delimiter = text[start:cursor]
                if quote_char and cursor < length and text[cursor] == quote_char:
                    cursor += 1
                result.append(text[index:cursor])
                index = cursor
                while index < length and text[index] != "\n":
                    if text[index] == "#" or (
                        text[index] == "/"
                        and index + 1 < length
                        and text[index + 1] == "/"
                    ):
                        while index < length and text[index] != "\n":
                            result.append(" ")
                            index += 1
                        break
                    result.append(text[index])
                    index += 1
                if index < length:
                    result.append("\n")
                    index += 1
                while index < length:
                    line_end = text.find("\n", index)
                    if line_end == -1:
                        line_end = length
                    line = text[index:line_end]
                    candidate = (
                        line.strip() if indented else line.rstrip("\r")
                    )
                    result.append("\n" if line_end < length else "")
                    index = line_end + 1 if line_end < length else length
                    if candidate == delimiter:
                        break
                continue
        result.append(char)
        index += 1
    return "".join(result)


def _strip_hcl_comments(text: str) -> str:
    return _strip_hcl(text)


def _blocks(text: str, pattern: re.Pattern[str]) -> Dict[str, str]:
    blocks: Dict[str, str] = {}
    for match in pattern.finditer(text):
        key = match.group(1) if match.lastindex == 1 else f"{match.group(1)}.{match.group(2)}"
        body = _brace_body(text, match.end() - 1)
        if body is not None:
            blocks[key] = body
    return blocks


def _resource_blocks(text: str) -> Dict[str, str]:
    return _blocks(text, RESOURCE_RE)


def _variable_blocks(text: str) -> Dict[str, str]:
    return _blocks(text, VARIABLE_RE)


def _child_blocks(body: str, keyword: str) -> List[str]:
    blocks: List[str] = []
    pattern = re.compile(rf"(?m)^\s*{re.escape(keyword)}\s*\{{")
    for match in pattern.finditer(body):
        child = _brace_body(body, match.end() - 1)
        if child is not None:
            blocks.append(child)
    return blocks


def _has_line(body: str, name: str, value_pattern: str) -> bool:
    return bool(
        re.search(
            rf"(?m)^\s*{re.escape(name)}\s*=\s*{value_pattern}\s*(?:#.*)?$",
            body,
        )
    )


def _has_prevent_destroy(body: str) -> bool:
    for lifecycle in _child_blocks(body, "lifecycle"):
        if _has_line(lifecycle, "prevent_destroy", r"true"):
            return True
    return False


def check_terraform_text(main_text: str, variables_text: str) -> List[str]:
    errors: List[str] = []
    main_text = _strip_hcl(main_text)
    variables_text = _strip_hcl(variables_text)
    resources = _resource_blocks(main_text)
    variables = _variable_blocks(variables_text)

    budget = resources.get("azurerm_consumption_budget_subscription.main")
    if budget is None:
        errors.append(
            "terraform: azurerm_consumption_budget_subscription.main budget alert is required"
        )
    else:
        if not _has_line(
            budget, "subscription_id", r'"/subscriptions/\$\{var\.subscription_id\}"'
        ):
            errors.append(
                'terraform: budget alert must use subscription_id = "/subscriptions/${var.subscription_id}"'
            )
        if not _has_line(budget, "amount", r"var\.monthly_budget_amount"):
            errors.append(
                "terraform: budget alert must use amount = var.monthly_budget_amount"
            )
        if not _has_line(budget, "time_grain", r'"Monthly"'):
            errors.append('terraform: budget alert must use time_grain = "Monthly"')
        if not re.search(
            r'(?m)^\s*start_date\s*=\s*formatdate\("YYYY-MM-01\x27T\x2700:00:00Z",\s*timestamp\(\)\)\s*$',
            budget,
        ):
            errors.append(
                "terraform: budget alert start_date must be the first day of the current month"
            )
        if not _has_line(budget, "ignore_changes", r"\[time_period\]"):
            errors.append(
                "terraform: budget alert needs lifecycle ignore_changes = [time_period]"
            )
        notifications = _child_blocks(budget, "notification")
        if len(notifications) != len(EXPECTED_BUDGET_NOTIFICATIONS):
            errors.append(
                "terraform: budget alert needs three notifications "
                "(80% actual, 100% forecasted, 100% actual)"
            )
        pairs: List[Tuple[str, str]] = []
        for notification in notifications:
            threshold_match = re.search(
                r"(?m)^\s*threshold\s*=\s*\"?([0-9]+(?:\.[0-9]+)?)\"?\s*(?:#.*)?$",
                notification,
            )
            type_match = re.search(
                r'(?m)^\s*threshold_type\s*=\s*"(Actual|Forecasted)"\s*(?:#.*)?$',
                notification,
            )
            enabled_ok = _has_line(notification, "enabled", r"true")
            operator_ok = _has_line(notification, "operator", r'"GreaterThan"')
            email_ok = _has_line(
                notification,
                "contact_emails",
                r"\[\s*var\.budget_alert_email\s*\]",
            )
            if not (enabled_ok and operator_ok and threshold_match and type_match and email_ok):
                errors.append(
                    "terraform: budget alert notification must be enabled with "
                    'operator = "GreaterThan", a numeric threshold and '
                    "contact_emails = [var.budget_alert_email]"
                )
            if threshold_match and type_match:
                pairs.append((threshold_match.group(1), type_match.group(1)))
        for threshold, threshold_type in EXPECTED_BUDGET_NOTIFICATIONS:
            if (threshold, threshold_type) not in pairs:
                errors.append(
                    "terraform: budget alert needs notification "
                    f'threshold = {threshold} with threshold_type = "{threshold_type}"'
                )

    email_variable = variables.get("budget_alert_email")
    if email_variable is None:
        errors.append(
            'terraform: variable "budget_alert_email" is required for budget alerts'
        )
    else:
        if not _has_line(email_variable, "type", r"string"):
            errors.append(
                'terraform: variable "budget_alert_email" must be a string'
            )
        if re.search(r"(?m)^\s*default\s*=", email_variable):
            errors.append(
                'terraform: variable "budget_alert_email" must not have a default; '
                "deployments need a real alert recipient"
            )

    amount_variable = variables.get("monthly_budget_amount")
    if amount_variable is None:
        errors.append(
            'terraform: variable "monthly_budget_amount" is required for budget alerts'
        )
    else:
        if not _has_line(amount_variable, "type", r"number"):
            errors.append(
                'terraform: variable "monthly_budget_amount" must be a number'
            )
        if not any(
            _has_line(validation, "condition", r"var\.monthly_budget_amount\s*>=\s*1")
            for validation in _child_blocks(amount_variable, "validation")
        ):
            errors.append(
                'terraform: variable "monthly_budget_amount" validation must require a value of at least 1'
            )

    lock = resources.get("azurerm_management_lock.resource_group")
    if lock is None:
        errors.append(
            "terraform: azurerm_management_lock.resource_group lock is required"
        )
    else:
        if not _has_line(lock, "scope", r"azurerm_resource_group\.main\.id"):
            errors.append(
                "terraform: resource group lock must use scope = azurerm_resource_group.main.id"
            )
        if not _has_line(lock, "lock_level", r'"CanNotDelete"'):
            errors.append(
                'terraform: resource group lock must use lock_level = "CanNotDelete"'
            )
        if not _has_prevent_destroy(lock):
            errors.append(
                "terraform: resource group lock must set lifecycle prevent_destroy = true"
            )

    for resource_type, name in DATA_RESOURCES:
        key = f"{resource_type}.{name}"
        block = resources.get(key)
        if block is None:
            errors.append(f"terraform: resource {key} is required for destroy protection")
        elif not _has_prevent_destroy(block):
            errors.append(
                f"terraform: {key} must set lifecycle prevent_destroy = true"
            )

    return errors


def _strip_shell_line_comment(line: str) -> str:
    """Remove a shell comment outside quotes, keeping the line structure."""
    single = False
    double = False
    escaped = False
    for index, char in enumerate(line):
        if escaped:
            escaped = False
            continue
        if char == "\\" and not single:
            escaped = True
            continue
        if char == "'" and not double:
            single = not single
            continue
        if char == '"' and not single:
            double = not double
            continue
        if char == "#" and not single and not double:
            if index == 0 or line[index - 1] in " \t;|&()":
                return line[:index].rstrip()
    return line


def _heredoc_marker(line: str) -> Optional[Tuple[bool, str]]:
    """Return (strip_tabs, delimiter) for a heredoc operator outside quotes."""
    single = False
    double = False
    escaped = False
    index = 0
    while index < len(line):
        char = line[index]
        if escaped:
            escaped = False
            index += 1
            continue
        if char == "\\" and not single:
            escaped = True
            index += 1
            continue
        if char == "'" and not double:
            single = not single
            index += 1
            continue
        if char == '"' and not single:
            double = not double
            index += 1
            continue
        if (
            not single
            and not double
            and char == "<"
            and index + 1 < len(line)
            and line[index + 1] == "<"
        ):
            if index + 2 < len(line) and line[index + 2] == "<":
                index += 3
                continue
            cursor = index + 2
            heredoc_tabs = False
            if cursor < len(line) and line[cursor] == "-":
                heredoc_tabs = True
                cursor += 1
            while cursor < len(line) and line[cursor] in " \t":
                cursor += 1
            quote = ""
            if cursor < len(line) and line[cursor] in "'\"":
                quote = line[cursor]
                cursor += 1
            elif cursor < len(line) and line[cursor] == "\\":
                cursor += 1
            start = cursor
            while cursor < len(line) and (
                line[cursor].isalnum() or line[cursor] in "_-"
            ):
                cursor += 1
            if cursor > start:
                delimiter = line[start:cursor]
                if quote:
                    if cursor >= len(line) or line[cursor] != quote:
                        index += 2
                        continue
                return heredoc_tabs, delimiter
            index += 2
            continue
        index += 1
    return None


def _shell_code(text: str) -> str:
    """Return executable shell lines with comments and heredoc bodies removed."""
    result: List[str] = []
    heredoc: Optional[str] = None
    heredoc_tabs = False
    for raw_line in text.splitlines():
        if heredoc is not None:
            candidate = raw_line.lstrip("\t") if heredoc_tabs else raw_line
            if candidate == heredoc:
                heredoc = None
                heredoc_tabs = False
            result.append("")
            continue
        line = _strip_shell_line_comment(raw_line)
        result.append(line)
        marker = _heredoc_marker(line)
        if marker is not None:
            heredoc_tabs, heredoc = marker
    return "\n".join(result) + ("\n" if text.endswith("\n") else "")


def _logical_shell_lines(text: str) -> List[str]:
    """Join shell continuations without changing meaningful whitespace."""
    result: List[str] = []
    current = ""
    for raw_line in _shell_code(text).splitlines():
        if not current:
            current = raw_line.lstrip(" \t")
        else:
            current += raw_line
        if current.endswith("\\"):
            current = current[:-1]
            continue
        line = current.strip()
        if line:
            result.append(line)
        current = ""
    line = current.strip()
    if line:
        result.append(line)
    return result


def _strip_shell_keywords(tokens: List[str]) -> List[str]:
    keywords = {"if", "then", "elif", "else", "do", "while", "until", "time", "!"}
    index = 0
    while index < len(tokens) and tokens[index] in keywords:
        index += 1
    return tokens[index:]


def _strip_env_assignments(tokens: List[str]) -> List[str]:
    index = 0
    assignment = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
    while index < len(tokens):
        token = tokens[index]
        if assignment.match(token):
            index += 1
            continue
        if token == "env":
            index += 1
            while index < len(tokens):
                arg = tokens[index]
                if arg in ("-u", "--unset", "-C", "--chdir", "-S", "--split-string"):
                    index += 2
                    continue
                if (
                    arg.startswith("-")
                    or arg.startswith("--unset=")
                    or arg.startswith("--chdir=")
                    or arg.startswith("--split-string=")
                    or assignment.match(arg)
                ):
                    index += 1
                    continue
                break
            continue
        if token == "command":
            index += 1
            while index < len(tokens) and tokens[index] == "-p":
                index += 1
            if index < len(tokens) and tokens[index] in ("-v", "-V"):
                return []
            continue
        if token == "exec":
            index += 1
            while index < len(tokens):
                arg = tokens[index]
                if arg == "-a":
                    index += 2
                    continue
                if arg == "--":
                    index += 1
                    break
                if arg.startswith("-"):
                    index += 1
                    continue
                break
            continue
        break
    return tokens[index:]


def _command_tokens(line: str) -> List[str]:
    try:
        tokens = shlex.split(line, posix=True)
    except ValueError:
        return []
    return _strip_env_assignments(_strip_shell_keywords(tokens))


def _shell_command_tokens(line: str) -> Iterator[List[str]]:
    """Yield token lists for each command segment, stopping at shell separators."""
    segments: List[List[str]] = []
    buf: List[str] = []
    single = False
    double = False
    escaped = False
    substitution_depth = 0
    index = 0

    def flush() -> None:
        raw = "".join(buf).strip()
        buf.clear()
        if raw:
            tokens = _command_tokens(raw)
            if tokens:
                segments.append(tokens)

    while index < len(line):
        char = line[index]
        if escaped:
            buf.append(char)
            escaped = False
            index += 1
            continue
        if char == "\\" and not single:
            buf.append(char)
            escaped = True
            index += 1
            continue
        if char == "'" and not double:
            single = not single
            buf.append(char)
            index += 1
            continue
        if char == '"' and not single:
            double = not double
            buf.append(char)
            index += 1
            continue
        if not single and not double:
            if char == "$" and index + 1 < len(line) and line[index + 1] == "(":
                substitution_depth += 1
                buf.append("$(")
                index += 2
                continue
            if char == ")" and substitution_depth > 0:
                substitution_depth -= 1
                buf.append(")")
                index += 1
                continue
            if substitution_depth == 0 and char in ";|&":
                previous = line[index - 1] if index > 0 else ""
                following = line[index + 1] if index + 1 < len(line) else ""
                if char == "&" and (previous in "<>" or following.isdigit()):
                    buf.append(char)
                    index += 1
                    continue
                flush()
                if char in "|&" and following == char:
                    index += 2
                else:
                    index += 1
                continue
        buf.append(char)
        index += 1
    flush()
    yield from segments


def _command_substitutions(line: str) -> Iterator[str]:
    """Yield the inner scripts of $(...) substitutions outside single quotes."""
    index = 0
    length = len(line)
    single = False
    double = False
    escaped = False
    while index < length:
        char = line[index]
        if escaped:
            escaped = False
            index += 1
            continue
        if char == "\\" and not single:
            escaped = True
            index += 1
            continue
        if char == "'" and not double:
            single = not single
            index += 1
            continue
        if char == '"' and not single:
            double = not double
            index += 1
            continue
        if (
            char == "$"
            and index + 1 < length
            and line[index + 1] == "("
            and not single
        ):
            start = index + 2
            cursor = start
            depth = 1
            inner_single = False
            inner_double = False
            inner_escaped = False
            while cursor < length and depth > 0:
                inner = line[cursor]
                if inner_escaped:
                    inner_escaped = False
                    cursor += 1
                    continue
                if inner == "\\" and not inner_single:
                    inner_escaped = True
                    cursor += 1
                    continue
                if inner == "'" and not inner_double:
                    inner_single = not inner_single
                    cursor += 1
                    continue
                if inner == '"' and not inner_single:
                    inner_double = not inner_double
                    cursor += 1
                    continue
                if not inner_single and not inner_double:
                    if inner == "(":
                        depth += 1
                    elif inner == ")":
                        depth -= 1
                        if depth == 0:
                            break
                cursor += 1
            if depth == 0:
                yield line[start:cursor]
                index = cursor + 1
                continue
        index += 1


def _commands_in(text: str) -> Iterator[List[str]]:
    for line in _logical_shell_lines(text):
        for tokens in _shell_command_tokens(line):
            yield tokens
        for inner in _command_substitutions(line):
            yield from _commands_in(inner)


def _has_valid_nonzero_exit(text: str) -> bool:
    for line in _logical_shell_lines(text):
        for tokens in _shell_command_tokens(line):
            if len(tokens) >= 2 and tokens[0] == "exit":
                try:
                    status = int(tokens[1])
                except ValueError:
                    continue
                if 1 <= status <= 255:
                    return True
    return False


def _branch_has_exit(code: str, condition: str) -> bool:
    lines = code.splitlines()
    try:
        start = next(
            index
            for index, line in enumerate(lines)
            if line.strip() == condition.strip()
        )
    except StopIteration:
        return False
    nested = 0
    for line in lines[start + 1 :]:
        stripped = line.strip()
        if nested == 0:
            if re.match(r"^(?:elif\b|else\b)", stripped):
                return False
            match = re.fullmatch(r"exit\s+(\d+)\s*;?", stripped)
            if match:
                status = int(match.group(1))
                return 1 <= status <= 255
        if re.match(
            r"^(?:if|for|while|until|case|select)\b", stripped
        ) or re.match(r"^[A-Za-z_][A-Za-z0-9_]*\(\)\s*\{", stripped):
            nested += 1
            continue
        if re.match(r"^(?:fi|done|esac)\b", stripped) or stripped == "}":
            if nested == 0:
                return False
            nested -= 1
    return False


_YAML_KEY_RE = re.compile(
    r'^(?P<indent>\s*)(?P<key>"(?:[^"\\]|\\.)+"|\'(?:[^\']|\'\')+\'|[A-Za-z0-9_-]+)\s*:\s*(?P<value>.*?)\s*$'
)


def _option_values(tokens: List[str], option: str) -> List[Optional[str]]:
    values: List[Optional[str]] = []
    for index, token in enumerate(tokens):
        if token == option:
            values.append(tokens[index + 1] if index + 1 < len(tokens) else None)
        elif token.startswith(option + "="):
            values.append(token.split("=", 1)[1])
    return values


def _has_exact_option(tokens: List[str], option: str, expected: str) -> bool:
    values = _option_values(tokens, option)
    return bool(values) and all(value == expected for value in values)


def _cmd_tokens(text: str, prefix: Tuple[str, ...]) -> Iterator[List[str]]:
    for tokens in _commands_in(text):
        if len(tokens) >= len(prefix) and tuple(tokens[: len(prefix)]) == prefix:
            yield tokens


def check_bootstrap_text(text: str) -> List[str]:
    errors: List[str] = []
    code = _shell_code(text)
    required_budget = any(
        tokens[:2] == ["require", "BUDGET_ALERT_EMAIL"]
        for tokens in _commands_in(text)
    )
    if not required_budget:
        errors.append("bootstrap: BUDGET_ALERT_EMAIL must be required")
    for name in ("BUDGET_ALERT_EMAIL", "MONTHLY_BUDGET_AMOUNT"):
        found = any(
            tokens[:4] == ["gh", "variable", "set", name]
            for tokens in _cmd_tokens(text, ("gh", "variable", "set"))
        )
        if not found:
            errors.append(
                f"bootstrap: {name} must be set with gh variable set"
            )
    if (
        "MONTHLY_BUDGET_AMOUNT must be at least 1" not in code
        or 'BUDGET_INTEGER="${MONTHLY_BUDGET_AMOUNT%%.*}"' not in code
        or '[ "$((10#$BUDGET_INTEGER))" -lt 1 ]' not in code
    ):
        errors.append(
            "bootstrap: MONTHLY_BUDGET_AMOUNT must reject values below 1"
        )

    blob_commands = list(_cmd_tokens(text, ("az", "storage", "account", "blob-service-properties", "update")))
    if not blob_commands:
        errors.append(
            "bootstrap: state account blob versioning and delete retention are required"
        )
    else:
        if not all(
            _has_exact_option(command, "--enable-versioning", "true")
            for command in blob_commands
        ):
            errors.append(
                "bootstrap: state account must use --enable-versioning true"
            )
        if not all(
            _has_exact_option(command, "--enable-delete-retention", "true")
            for command in blob_commands
        ):
            errors.append(
                "bootstrap: state account must use --enable-delete-retention true"
            )
        if not all(
            _has_exact_option(command, "--delete-retention-days", "30")
            for command in blob_commands
        ):
            errors.append(
                "bootstrap: state account must use --delete-retention-days 30 for exact blob delete retention"
            )

    lock_create_commands = list(_cmd_tokens(text, ("az", "lock", "create")))
    if not lock_create_commands:
        errors.append(
            "bootstrap: state resource group lock requires az lock create"
        )
    else:
        if not all(
            _has_exact_option(command, "--lock-type", "CanNotDelete")
            for command in lock_create_commands
        ):
            errors.append(
                "bootstrap: state resource group lock must use --lock-type CanNotDelete"
            )
        if not all(
            _has_exact_option(command, "--resource-group", "$STATE_RESOURCE_GROUP")
            for command in lock_create_commands
        ):
            errors.append(
                'bootstrap: state resource group lock must target --resource-group "$STATE_RESOURCE_GROUP"'
            )
    lock_lookup = re.search(
        r'if !\s+EXISTING_STATE_LOCK_LEVEL="\$\(az lock list'
        r"(?:(?!\nfi\b).)*?\nfi\b",
        code,
        re.S,
    )
    if lock_lookup is None:
        errors.append(
            "bootstrap: state resource group lock lookup must fail closed with "
            '`if ! EXISTING_STATE_LOCK_LEVEL="$(az lock list ...`'
        )
    else:
        command = lock_lookup.group(0)
        if '--resource-group "$STATE_RESOURCE_GROUP"' not in command:
            errors.append(
                'bootstrap: state resource group lock lookup must target --resource-group "$STATE_RESOURCE_GROUP"'
            )
        if "--query \"[?id=='${STATE_LOCK_ID}'].level | [0]\"" not in command:
            errors.append(
                "bootstrap: state lock ID lookup must use "
                "--query \"[?id=='${STATE_LOCK_ID}'].level | [0]\""
            )
        branch = command.split("then", 1)[1] if "then" in command else ""
        if not _has_valid_nonzero_exit(branch):
            errors.append(
                "bootstrap: az lock list failure branch must exit nonzero with a supported status"
            )
    group_lookup = re.search(
        r'if !\s+STATE_GROUP_ID="\$\(az group show'
        r"(?:(?!\nfi\b).)*?\nfi\b",
        code,
        re.S,
    )
    if group_lookup is None:
        errors.append(
            "bootstrap: state resource group ID lookup must fail closed with az group show"
        )
    else:
        command = group_lookup.group(0)
        if '--name "$STATE_RESOURCE_GROUP"' not in command:
            errors.append(
                'bootstrap: state resource group ID lookup must use --name "$STATE_RESOURCE_GROUP"'
            )
        if "--query id" not in command:
            errors.append(
                "bootstrap: state resource group ID lookup must use --query id"
            )
        branch = command.split("then", 1)[1] if "then" in command else ""
        if not _has_valid_nonzero_exit(branch):
            errors.append(
                "bootstrap: az group show failure branch must exit nonzero with a supported status"
            )
    lock_id_definition = (
        'STATE_LOCK_ID="${STATE_GROUP_ID}/providers/'
        'Microsoft.Authorization/locks/${STATE_LOCK_NAME}"'
    )
    if lock_id_definition not in code:
        errors.append(
            "bootstrap: state lock ID must use the resolved resource group ID"
        )
    if re.search(r"az lock (?:show|list)[^\n]*\|\|\s*true", code):
        errors.append(
            "bootstrap: state resource group lock lookup must not ignore errors with || true"
        )
    if any(
        re.search(r"(?:^|[;&|]\s*)az\s+lock\s+delete\b", line)
        for line in _logical_shell_lines(text)
    ):
        errors.append(
            "bootstrap: az lock delete is not allowed; the state lock is a guardrail"
        )
    return errors


def _curl_timeout_errors(label: str, text: str) -> List[str]:
    errors: List[str] = []
    for tokens in _commands_in(text):
        if not tokens or tokens[0] != "curl":
            continue
        transfers: List[List[str]] = [[]]
        for token in tokens[1:]:
            if token in ("--next", "-:"):
                transfers.append([])
            else:
                transfers[-1].append(token)
        for args in transfers:
            invalid = False
            values = 0
            index = 0
            while index < len(args):
                arg = args[index]
                raw: Optional[str] = None
                if arg in ("--max-time", "-m"):
                    if index + 1 < len(args):
                        raw = args[index + 1]
                        index += 2
                    else:
                        invalid = True
                        index += 1
                elif arg.startswith("--max-time="):
                    raw = arg.split("=", 1)[1]
                    index += 1
                elif arg.startswith("-m") and not arg.startswith("--"):
                    raw = arg[2:]
                    index += 1
                else:
                    index += 1
                    continue
                if raw is None:
                    invalid = True
                    continue
                values += 1
                try:
                    seconds = float(raw)
                except ValueError:
                    invalid = True
                    continue
                if not math.isfinite(seconds) or seconds <= 0:
                    invalid = True
            if invalid or values == 0:
                errors.append(
                    f"{label}: curl request must set a positive --max-time/-m per transfer: {' '.join(tokens)}"
                )
    return errors


def check_smoke_text(text: str) -> List[str]:
    return _curl_timeout_errors("smoke", text)


def _fold_yaml_block(text: str) -> str:
    """Fold a YAML '>' block scalar into its script text."""
    result = ""
    previous_more_indented = False
    for line in text.splitlines():
        if not line.strip():
            result += "\n"
            previous_more_indented = False
            continue
        more_indented = line[0] in " \t"
        if result and not result.endswith("\n"):
            result += "\n" if previous_more_indented or more_indented else " "
        result += line
        previous_more_indented = more_indented
    return result


def _step_run_script(step: str) -> str:
    lines = step.splitlines()
    for index, line in enumerate(lines):
        match = _YAML_KEY_RE.match(line)
        if match is None or _unquote_yaml_key(match.group("key")) != "run":
            continue
        base = len(match.group("indent"))
        value = match.group("value")
        if value and not re.fullmatch(r"[|>][0-9+-]*", value):
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            return value
        folded = value.startswith(">")
        body: List[str] = []
        for raw in lines[index + 1 :]:
            if raw.strip() and len(raw) - len(raw.lstrip(" ")) <= base:
                break
            body.append(raw)
        script = textwrap.dedent("\n".join(body))
        return _fold_yaml_block(script) if folded else script
    return ""


def _unquote_yaml_key(raw: str) -> str:
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        try:
            value = ast.literal_eval(raw)
        except (ValueError, SyntaxError):
            return raw[1:-1]
        if isinstance(value, str):
            return value
    return raw


def _step_condition_errors(
    step_name: str,
    step: str,
    allowed_conditions: Tuple[str, ...] = (),
) -> List[str]:
    errors: List[str] = []
    for raw in step.splitlines():
        if raw.startswith("      - "):
            content = raw[8:]
        elif raw.startswith("        "):
            content = raw[8:]
        else:
            continue
        if not content or content[0].isspace():
            continue
        match = _YAML_KEY_RE.match(content)
        if match is None:
            continue
        key = _unquote_yaml_key(match.group("key"))
        value = match.group("value").strip()
        if key == "if":
            normalized = re.sub(r"\s+", " ", value.strip())
            allowed = {
                re.sub(r"\s+", " ", condition.strip())
                for condition in allowed_conditions
            }
            if normalized in allowed:
                continue
            errors.append(
                f"workflow: {step_name} must not have a step condition that can disable it"
            )
        elif key == "continue-on-error":
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if value.lower() != "false":
                errors.append(
                    f"workflow: {step_name} must not ignore failure with continue-on-error"
                )
    return errors


def _find_step(text: str, name: str) -> Optional[re.Match[str]]:
    return re.search(
        rf"(?ms)^      - name: {re.escape(name)}\s*$.*?(?=^      - |\Z)",
        text,
    )


def _step_code(step_match: Optional[re.Match[str]]) -> str:
    if step_match is None:
        return ""
    lines = _logical_shell_lines(_step_run_script(step_match.group(0)))
    return "\n".join(lines) + ("\n" if lines else "")


def _require_fragments(
    errors: List[str], prefix: str, code: str, fragments: Tuple[str, ...]
) -> None:
    for fragment in fragments:
        if fragment not in code:
            errors.append(f"{prefix} is missing {fragment}")


def _require_commands(
    errors: List[str],
    prefix: str,
    code: str,
    commands: Tuple[Tuple[str, ...], ...],
) -> None:
    executable = list(_commands_in(code))
    for command in commands:
        expected = list(command)
        if not any(
            tokens[: len(expected)] == expected for tokens in executable
        ):
            errors.append(
                f"{prefix} is missing executable command {' '.join(command)}"
            )


def check_workflow_text(text: str) -> List[str]:
    errors: List[str] = []
    for step_match in re.finditer(r"(?ms)^      - .*?(?=^      - |\Z)", text):
        step = step_match.group(0)
        script = _step_code(step_match)
        if script:
            errors.extend(_curl_timeout_errors("workflow", script))
        name_match = re.search(r"(?m)^      - name:\s*(.+?)\s*$", step)
        if name_match is not None:
            step_name = _unquote_yaml_key(name_match.group(1).strip())
        else:
            uses_match = re.search(r"(?m)^      - uses:\s*(\S+)", step)
            step_name = uses_match.group(1) if uses_match else "workflow step"
        allowed_conditions: Tuple[str, ...] = ()
        if step_name == "Roll back on smoke failure":
            allowed_conditions = (
                "failure() && steps.smoke.outcome == 'failure'",
            )
        elif step_name == "Clean up runner secret files":
            allowed_conditions = ("always()",)
        errors.extend(
            _step_condition_errors(step_name, step, allowed_conditions)
        )

    def step_timeout(step_match: Optional[re.Match[str]]) -> Optional[int]:
        if step_match is None:
            return None
        match = re.search(
            r"(?m)^        timeout-minutes:\s*(\d+)\s*$",
            step_match.group(0),
        )
        return int(match.group(1)) if match else None

    budget_env = (
        r"(?m)^      BUDGET_ALERT_EMAIL:\s*\$\{\{\s*vars\.BUDGET_ALERT_EMAIL\s*\}\}\s*$"
    )
    if not re.search(budget_env, text):
        errors.append(
            "workflow: BUDGET_ALERT_EMAIL must come from vars.BUDGET_ALERT_EMAIL"
        )
    if not re.search(
        r"(?m)^      TF_VAR_budget_alert_email:\s*\$\{\{\s*vars\.BUDGET_ALERT_EMAIL\s*\}\}\s*$",
        text,
    ):
        errors.append(
            "workflow: TF_VAR_budget_alert_email must come from vars.BUDGET_ALERT_EMAIL"
        )
    if not re.search(
        r"(?m)^      TF_VAR_monthly_budget_amount:\s*\$\{\{\s*vars\.MONTHLY_BUDGET_AMOUNT\s*\|\|\s*'100'\s*\}\}\s*$",
        text,
    ):
        errors.append(
            "workflow: TF_VAR_monthly_budget_amount must come from vars.MONTHLY_BUDGET_AMOUNT with default 100"
        )

    setup_helm = re.search(
        r"(?ms)^      - uses: azure/setup-helm@.*?(?=^      - |\Z)", text
    )
    if setup_helm is None:
        errors.append("workflow: azure/setup-helm action is required")
    elif not re.search(
        r"(?m)^          version:\s*v?3\.18\.4\s*$", setup_helm.group(0)
    ):
        errors.append(
            "workflow: azure/setup-helm must pin Helm v3.18.4 for helm list --all support"
        )

    preflight = _find_step(text, "Check required configuration")
    if preflight is None:
        errors.append("workflow: Check required configuration preflight step is required")
    else:
        preflight_code = _step_code(preflight)
        if "BUDGET_ALERT_EMAIL" not in preflight_code:
            errors.append("workflow: preflight must require BUDGET_ALERT_EMAIL")
        otel_guard = (
            'if [ -n "${OTEL_ENDPOINT:-}" ] && '
            '[ "$OTEL_ENDPOINT" != "http://otel-collector.observability.svc.cluster.local:4317" ]; then'
        )
        if otel_guard not in preflight_code:
            errors.append(
                "workflow: preflight must reject OTEL_ENDPOINT values other than the bundled collector URL"
            )
    deploy_step = _find_step(text, "Deploy chart")
    deploy_code = _step_code(deploy_step)
    if deploy_step is None:
        errors.append("workflow: Deploy chart step is required")
        deploy_start = -1
    else:
        deploy_start = deploy_step.start()
    app_install = re.search(
        r'helm upgrade --install[^\n]*\$RELEASE_NAME[^\n]*infra/helm/stratum',
        deploy_code,
    )
    if app_install is None:
        errors.append("workflow: app chart deploy step is required")
    if 'echo "APP_DEPLOYED_REVISION=$APP_DEPLOYED_REVISION" >> "$GITHUB_ENV"' not in deploy_code:
        errors.append(
            "workflow: Deploy chart must record APP_DEPLOYED_REVISION for rollback ownership"
        )
    if 'echo "APP_MIGRATIONS_APPLIED=$APP_MIGRATIONS_APPLIED" >> "$GITHUB_ENV"' not in deploy_code:
        errors.append(
            "workflow: Deploy chart must record APP_MIGRATIONS_APPLIED for rollback migration compatibility"
        )
    if (
        'echo "Migrate hook record: APP_MIGRATIONS_APPLIED=$APP_MIGRATIONS_APPLIED"' not in deploy_code
        or 'Migrate hook record: \\`APP_MIGRATIONS_APPLIED=$APP_MIGRATIONS_APPLIED\\`" >> "$GITHUB_STEP_SUMMARY"' not in deploy_code
    ):
        errors.append(
            "workflow: Deploy chart must publish the migration hook record in the log and job summary"
        )
    if 'UPGRADE_OUTPUT="$(helm upgrade --install' not in deploy_code:
        errors.append(
            "workflow: Deploy chart must capture the revision from the helm upgrade output"
        )
    if "python3 scripts/ci/helm_state.py upgrade-revision" not in deploy_code:
        errors.append(
            "workflow: Deploy chart must parse the deployed revision with the tested helm_state helper"
        )
    if 'python3 scripts/ci/helm_state.py migration-record --status "$MIGRATE_STATUS"' not in deploy_code:
        errors.append(
            "workflow: Deploy chart must parse migration record state with the tested helm_state helper"
        )
    if '--description "$DEPLOY_RELEASE_MARKER"' not in deploy_code:
        errors.append(
            "workflow: Deploy chart must tag the Helm release with this run's deployment marker"
        )
    if 'kubectl -n "$NAMESPACE" get pods --request-timeout=10s -l "job-name=${RELEASE_NAME}-stratum-migrate" -o name' not in deploy_code:
        errors.append(
            "workflow: Deploy chart must bound the kubectl migrate pod lookup request"
        )
    if 'kubectl -n "$NAMESPACE" logs --request-timeout=10s "$pod"' not in deploy_code:
        errors.append(
            "workflow: Deploy chart must bound each kubectl migrate log request"
        )
    if "---stratum-migrate-pod---" not in deploy_code:
        errors.append(
            "workflow: Deploy chart must separate migration logs from each Job pod"
        )
    if 'if ! APP_MIGRATIONS_APPLIED="$(python3 scripts/ci/helm_state.py migration-record --status "$MIGRATE_STATUS" < "$MIGRATE_LOGS_FILE")"; then' not in deploy_code:
        errors.append(
            "workflow: Deploy chart must guard migration record parsing under strict mode"
        )
    expected_fragment = (
        'if [ "$APP_DEPLOYED_REVISION" != "${APP_EXPECTED_DEPLOYED_REVISION:-}" ]; then'
    )
    if expected_fragment not in deploy_code:
        errors.append(
            "workflow: Deploy chart must verify the deployed revision follows the expected baseline revision"
        )
    helm_timeout_match = re.search(r"--timeout\s+(\d+)m\s*\)", deploy_code)
    helm_timeout = (
        int(helm_timeout_match.group(1)) if helm_timeout_match else None
    )
    if helm_timeout is None:
        errors.append(
            "workflow: Deploy chart must set a Helm --timeout so the deploy budget covers Helm phases"
        )
    if deploy_step is not None:
        _require_commands(
            errors,
            "workflow: Deploy chart",
            deploy_code,
            (
                (
                    "helm",
                    "upgrade",
                    "--install",
                    "$RELEASE_NAME",
                    "infra/helm/stratum",
                ),
                ("python3", "scripts/ci/helm_state.py", "upgrade-revision"),
                (
                    "python3",
                    "scripts/ci/helm_state.py",
                    "migration-record",
                    "--status",
                    "$MIGRATE_STATUS",
                ),
                (
                    "kubectl",
                    "-n",
                    "$NAMESPACE",
                    "get",
                    "pods",
                    "--request-timeout=10s",
                    "-l",
                    "job-name=${RELEASE_NAME}-stratum-migrate",
                    "-o",
                    "name",
                ),
                (
                    "kubectl",
                    "-n",
                    "$NAMESPACE",
                    "logs",
                    "--request-timeout=10s",
                    "$pod",
                ),
            ),
        )

    start_time_step = _find_step(text, "Record job start time")
    if start_time_step is None:
        errors.append("workflow: Record job start time step is required")
    else:
        start_code = _step_code(start_time_step)
        if 'DEPLOY_JOB_STARTED_AT=$(date -u +%s)' not in start_code:
            errors.append(
                "workflow: Record job start time must store the current epoch in DEPLOY_JOB_STARTED_AT"
            )
        if 'echo "DEPLOY_RELEASE_MARKER=deploy-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}" >> "$GITHUB_ENV"' not in start_code:
            errors.append(
                "workflow: Record job start time must record a unique DEPLOY_RELEASE_MARKER"
            )
        checkout = re.search(r"(?m)^      - uses: actions/checkout@", text)
        if checkout is not None and start_time_step.start() > checkout.start():
            errors.append(
                "workflow: Record job start time must run before checkout"
            )
    if "github.run_started_at" in text:
        errors.append(
            "workflow: github.run_started_at is not a valid job timer property; use DEPLOY_JOB_STARTED_AT"
        )

    baseline_order_step = _find_step(text, "Record application release state")
    reserve_step = _find_step(text, "Reserve job time for smoke and recovery")
    if reserve_step is None:
        errors.append(
            "workflow: Reserve job time for smoke and recovery step is required"
        )
    else:
        reserve_code = _step_code(reserve_step)

        def reserve_setting(name: str) -> Optional[int]:
            match = re.search(rf"(?m)^{re.escape(name)}=(\d+)$", reserve_code)
            return int(match.group(1)) if match else None

        job_limit = reserve_setting("job_limit")
        deploy_limit = reserve_setting("deploy_limit")
        smoke_limit = reserve_setting("smoke_limit")
        rollback_limit = reserve_setting("rollback_limit")
        cleanup_margin = reserve_setting("cleanup_margin")
        job_timeout_match = re.search(
            r"(?m)^    timeout-minutes:\s*(\d+)\s*$", text
        )
        job_timeout = (
            int(job_timeout_match.group(1)) if job_timeout_match else None
        )
        deploy_timeout = step_timeout(deploy_step)
        smoke_timeout = step_timeout(_find_step(text, "Post-deploy smoke"))
        rollback_timeout = step_timeout(
            _find_step(text, "Roll back on smoke failure")
        )
        if None in (
            job_limit,
            deploy_limit,
            smoke_limit,
            rollback_limit,
            cleanup_margin,
        ):
            errors.append(
                "workflow: Reserve job time for smoke and recovery must declare the job budget limits"
            )
        if job_limit is not None and job_timeout != job_limit:
            errors.append(
                "workflow: job timeout-minutes must match job_limit in the job budget"
            )
        if deploy_limit is not None and deploy_timeout != deploy_limit:
            errors.append(
                "workflow: Deploy chart timeout-minutes must match deploy_limit in the job budget"
            )
        if (
            deploy_limit is not None
            and helm_timeout is not None
            and deploy_limit < helm_timeout * 6 + 1
        ):
            errors.append(
                "workflow: Deploy chart timeout-minutes must cover six Helm --timeout waits (including hook deletion) plus migration capture"
            )
        if smoke_limit is not None and smoke_timeout != smoke_limit:
            errors.append(
                "workflow: Post-deploy smoke timeout-minutes must match smoke_limit in the job budget"
            )
        if rollback_limit is not None and rollback_timeout != rollback_limit:
            errors.append(
                "workflow: Roll back on smoke failure timeout-minutes must match rollback_limit in the job budget"
            )
        if cleanup_margin is not None and cleanup_margin < 1:
            errors.append(
                "workflow: Reserve job time for smoke and recovery must keep a positive job budget margin"
            )
        if (
            job_limit is not None
            and deploy_limit is not None
            and smoke_limit is not None
            and rollback_limit is not None
            and cleanup_margin is not None
            and job_limit <= deploy_limit + smoke_limit + rollback_limit + cleanup_margin
        ):
            errors.append(
                "workflow: Reserve job time for smoke and recovery job budget must be larger than the stage limits"
            )
        reserve_expression = (
            "reserve=$(( deploy_limit + smoke_limit + rollback_limit + cleanup_margin ))"
        )
        if reserve_expression not in reserve_code:
            errors.append(
                "workflow: Reserve job time for smoke and recovery must calculate reserve from the stage limits in the job budget"
            )
        budget_guard = (
            'if [ "$elapsed" -gt $(( (job_limit - reserve) * 60 )) ]; then'
        )
        if budget_guard not in reserve_code or not _branch_has_exit(
            reserve_code, budget_guard
        ):
            errors.append(
                "workflow: Reserve job time for smoke and recovery must fail before deploy when the job budget is low"
            )
        if "DEPLOY_JOB_STARTED_AT" not in reserve_code:
            errors.append(
                "workflow: Reserve job time for smoke and recovery must use the recorded DEPLOY_JOB_STARTED_AT"
            )
        if start_time_step is not None and start_time_step.start() > reserve_step.start():
            errors.append(
                "workflow: Record job start time must run before the job time reserve"
            )
        if (
            baseline_order_step is not None
            and reserve_step.start() < baseline_order_step.start()
        ):
            errors.append(
                "workflow: Reserve job time for smoke and recovery must run after Record application release state"
            )
        if deploy_start != -1 and reserve_step.start() > deploy_start:
            errors.append(
                "workflow: Reserve job time for smoke and recovery must run before the app chart deploy"
            )

    baseline_step = _find_step(text, "Record application release state")
    if baseline_step is None:
        errors.append(
            "workflow: Record application release state step is required"
        )
    else:
        baseline_code = _step_code(baseline_step)
        _require_fragments(
            errors,
            "workflow: Record application release state",
            baseline_code,
            (
                "APP_RELEASE_STATE",
                "APP_RELEASE_LIVE_BEFORE_DEPLOY",
                "APP_RELEASE_PRESENT_BEFORE_DEPLOY",
                'echo "APP_RELEASE_LIVE_BEFORE_DEPLOY=$APP_RELEASE_LIVE_BEFORE_DEPLOY" >> "$GITHUB_ENV"',
                'echo "APP_ROLLBACK_REVISION=$APP_ROLLBACK_REVISION" >> "$GITHUB_ENV"',
                'echo "APP_ROLLBACK_REVISION=uninstall" >> "$GITHUB_ENV"',
                'if [ "$APP_RELEASE_PRESENT_BEFORE_DEPLOY" = "true" ]; then',
                "APP_HIGHEST_RETAINED_REVISION=0",
                'if ! APP_RETAINED_HISTORY="$(helm history "$RELEASE_NAME" -n "$NAMESPACE" -o json)"; then',
                'echo "APP_EXPECTED_DEPLOYED_REVISION=$((APP_ROLLBACK_REVISION + 1))" >> "$GITHUB_ENV"',
                'echo "APP_EXPECTED_DEPLOYED_REVISION=$((APP_HIGHEST_RETAINED_REVISION + 1))" >> "$GITHUB_ENV"',
            ),
        )
        _require_commands(
            errors,
            "workflow: Record application release state",
            baseline_code,
            (
                ("helm", "list", "--all", "-n", "$NAMESPACE", "-o", "json"),
                (
                    "python3",
                    "scripts/ci/helm_state.py",
                    "release-state",
                    "--release",
                    "$RELEASE_NAME",
                ),
                ("helm", "history", "$RELEASE_NAME", "-n", "$NAMESPACE", "-o", "json"),
                ("python3", "scripts/ci/helm_state.py", "deployed-revision"),
                ("python3", "scripts/ci/helm_state.py", "latest-revision"),
                (
                    "helm",
                    "get",
                    "manifest",
                    "$RELEASE_NAME",
                    "-n",
                    "$NAMESPACE",
                    "--revision",
                    "$APP_ROLLBACK_REVISION",
                ),
            ),
        )
        if "could not resolve retained Helm history" not in baseline_code:
            errors.append(
                "workflow: Record application release state must fail closed when retained Helm history cannot be resolved"
            )
        if deploy_start != -1 and baseline_step.start() > deploy_start:
            errors.append(
                "workflow: Record application release state must run before the app chart deploy"
            )

    rollback_step = _find_step(text, "Check rollback path")
    if rollback_step is None:
        errors.append("workflow: Check rollback path step is required")
        rollback_start = -1
    else:
        rollback_start = rollback_step.start()
        step = rollback_step.group(0)
        code = _step_code(rollback_step)
        _require_fragments(
            errors,
            "workflow: Check rollback path",
            code,
            (
                "scripts/ci/check_helm_rollback.py",
                '--app-history "$RUNNER_TEMP/stratum-app-history.json"',
                '--observability-history "$RUNNER_TEMP/stratum-observability-history.json"',
                '--release "$RELEASE_NAME"',
                '--namespace "$NAMESPACE"',
                "--observability-release stratum-observability",
                "--observability-namespace observability",
                '--app-was-live "$APP_RELEASE_LIVE_BEFORE_DEPLOY"',
                "GITHUB_STEP_SUMMARY",
            ),
        )
        _require_commands(
            errors,
            "workflow: Check rollback path",
            code,
            (
                ("helm", "history", "$RELEASE_NAME", "-n", "$NAMESPACE", "-o", "json"),
                (
                    "helm",
                    "history",
                    "stratum-observability",
                    "-n",
                    "observability",
                    "-o",
                    "json",
                ),
                ("python3", "scripts/ci/check_helm_rollback.py"),
                (
                    "helm",
                    "get",
                    "manifest",
                    "$RELEASE_NAME",
                    "-n",
                    "$NAMESPACE",
                    "--revision",
                    "$APP_ROLLBACK_REVISION",
                ),
                (
                    "helm",
                    "get",
                    "manifest",
                    "stratum-observability",
                    "-n",
                    "observability",
                    "--revision",
                    "$OBSERVABILITY_ROLLBACK_REVISION",
                ),
            ),
        )
        if deploy_start != -1 and rollback_step.start() < deploy_start:
            errors.append(
                "workflow: Check rollback path must run after the app chart deploy"
            )

    smoke_step = _find_step(text, "Post-deploy smoke")
    if smoke_step is None:
        errors.append("workflow: Post-deploy smoke step is required")
        smoke_start = -1
    else:
        smoke_start = smoke_step.start()
        step = smoke_step.group(0)
        code = _step_code(smoke_step)
        for fragment in (
            "id: smoke",
            "secrets.SEED_API_KEY",
        ):
            if fragment not in step:
                errors.append(
                    f"workflow: Post-deploy smoke is missing {fragment}"
                )
        _require_fragments(
            errors,
            "workflow: Post-deploy smoke",
            code,
            (
                "trap 'kill \"$API_PID\" \"$JAEGER_PID\" 2>/dev/null || true' EXIT",
                "API_URL=http://127.0.0.1:18080",
                "JAEGER_URL=http://127.0.0.1:16686",
                'API_KEY="$API_KEY"',
            ),
        )
        _require_commands(
            errors,
            "workflow: Post-deploy smoke",
            code,
            (
                (
                    "kubectl",
                    "-n",
                    "$NAMESPACE",
                    "port-forward",
                    "svc/${RELEASE_NAME}-stratum-api",
                    "18080:8080",
                ),
                (
                    "kubectl",
                    "-n",
                    "observability",
                    "port-forward",
                    "svc/jaeger",
                    "16686:16686",
                ),
                ("bash", "scripts/smoke.sh"),
            ),
        )
        if deploy_start != -1 and smoke_step.start() < deploy_start:
            errors.append(
                "workflow: Post-deploy smoke must run after the app chart deploy"
            )
        if rollback_start != -1 and smoke_step.start() > rollback_start:
            errors.append(
                "workflow: Post-deploy smoke must run before the rollback path check"
            )

    failure_step = _find_step(text, "Roll back on smoke failure")
    if failure_step is None:
        errors.append("workflow: Roll back on smoke failure step is required")
    else:
        step = failure_step.group(0)
        if not re.search(
            r"(?m)^        if:\s*failure\(\)\s*&&\s*steps\.smoke\.outcome\s*==\s*'failure'\s*$",
            step,
        ):
            errors.append(
                "workflow: Roll back on smoke failure must run only when the smoke step fails"
            )
        code = _step_code(failure_step)
        if 'if [ "$CURRENT_APP_REVISION" != "$APP_DEPLOYED_REVISION" ]; then' not in code:
            errors.append(
                "workflow: Roll back on smoke failure must verify Helm revision ownership before rollback"
            )
        elif not _branch_has_exit(
            code, 'if [ "$CURRENT_APP_REVISION" != "$APP_DEPLOYED_REVISION" ]; then'
        ):
            errors.append(
                "workflow: Roll back on smoke failure ownership refusal branch must exit nonzero before rollback"
            )
        if 'python3 scripts/ci/helm_state.py owned-revision --revision "$APP_DEPLOYED_REVISION" --marker "$DEPLOY_RELEASE_MARKER"' not in code:
            errors.append(
                "workflow: Roll back on smoke failure must verify Helm revision and deployment marker ownership before rollback"
            )
        lookup_match = re.search(
            r'if ! CURRENT_APP_REVISION="\$\(helm history[^\n]*owned-revision[^\n]*\)"; then(?P<body>.*?)\bfi\b',
            code,
            re.S,
        )
        if lookup_match is None or not _has_valid_nonzero_exit(
            lookup_match.group("body")
        ):
            errors.append(
                "workflow: Roll back on smoke failure ownership lookup branch must exit nonzero before rollback"
            )
        marker_condition = 'if [ -z "${DEPLOY_RELEASE_MARKER:-}" ]; then'
        if marker_condition not in code:
            errors.append(
                "workflow: Roll back on smoke failure must reject a missing deployment marker before recovery"
            )
        elif not _branch_has_exit(code, marker_condition):
            errors.append(
                "workflow: Roll back on smoke failure marker refusal branch must exit nonzero before rollback"
            )
        if "check_owned_revision() {" not in code:
            errors.append(
                "workflow: Roll back on smoke failure must define the Helm revision ownership check"
            )
        if 'helm rollback "$RELEASE_NAME"' in code:
            errors.append(
                "workflow: Roll back on smoke failure must not run automatic Helm rollback of an existing release; schema compatibility requires manual rollback"
            )
        mutation = 'helm uninstall "$RELEASE_NAME"'
        mutation_index = code.find(mutation)
        if mutation_index != -1:
            previous_lines = code[:mutation_index].rstrip().splitlines()
            if not previous_lines or previous_lines[-1].strip() != "check_owned_revision":
                errors.append(
                    "workflow: Roll back on smoke failure must re-check Helm revision ownership immediately before helm uninstall"
                )
        rollback_refusal = 'if [[ "$APP_ROLLBACK_REVISION" =~ ^[0-9]+$ ]]; then'
        if rollback_refusal not in code:
            errors.append(
                "workflow: Roll back on smoke failure must refuse automatic rollback of an existing release"
            )
        else:
            refusal_start = code.index(rollback_refusal)
            refusal_end = code.find("elif", refusal_start)
            if refusal_end == -1 or not _has_valid_nonzero_exit(
                code[refusal_start:refusal_end]
            ):
                errors.append(
                    "workflow: Roll back on smoke failure automatic rollback refusal branch must exit nonzero before Helm mutation"
                )
        if (
            "automatic rollback of an existing release is disabled" not in code
            or "schema compatibility" not in code
        ):
            errors.append(
                "workflow: Roll back on smoke failure must explain that schema compatibility requires manual rollback"
            )
        for fragment in (
            'if [ -z "${APP_ROLLBACK_REVISION:-}" ]',
            'if [[ "$APP_ROLLBACK_REVISION" =~ ^[0-9]+$ ]]',
        ):
            if fragment not in code:
                errors.append(
                    f"workflow: Roll back on smoke failure is missing {fragment}"
                )
        _require_commands(
            errors,
            "workflow: Roll back on smoke failure",
            code,
            (
                (
                    "helm",
                    "uninstall",
                    "$RELEASE_NAME",
                    "-n",
                    "$NAMESPACE",
                    "--wait",
                    "--timeout",
                    "10m",
                ),
                ("exit", "1"),
                (
                    "python3",
                    "scripts/ci/helm_state.py",
                    "owned-revision",
                    "--revision",
                    "$APP_DEPLOYED_REVISION",
                    "--marker",
                    "$DEPLOY_RELEASE_MARKER",
                ),
            ),
        )
        if smoke_start != -1 and failure_step.start() < smoke_start:
            errors.append(
                "workflow: Roll back on smoke failure must run after Post-deploy smoke"
            )

    cleanup_step = _find_step(text, "Clean up runner secret files")
    if cleanup_step is None:
        errors.append("workflow: Clean up runner secret files step is required")
    else:
        step = cleanup_step.group(0)
        if not re.search(r"(?m)^        if:\s*always\(\)\s*$", step):
            errors.append(
                "workflow: Clean up runner secret files must use if: always()"
            )
        code = _step_code(cleanup_step)
        cleanup_files = (
            "stratum-aks-values.json",
            "stratum.tfplan",
            "stratum-tf-outputs.json",
            "stratum-migrate-logs.txt",
            "stratum-alertmanager-values.json",
        )
        _require_commands(
            errors,
            "workflow: Clean up runner secret files",
            code,
            (
                (
                    "rm",
                    "-f",
                    *(f"$RUNNER_TEMP/{name}" for name in cleanup_files),
                ),
            ),
        )
        for name in cleanup_files:
            if f'"$RUNNER_TEMP/{name}"' not in code:
                errors.append(
                    f"workflow: Clean up runner secret files must remove {name}"
                )
        if failure_step is not None and cleanup_step.start() < failure_step.start():
            errors.append(
                "workflow: Clean up runner secret files must run after Roll back on smoke failure"
            )

    return errors


def check_repo(repo: Path = REPO) -> List[str]:
    errors: List[str] = []
    paths = {
        "main": repo / MAIN,
        "variables": repo / VARIABLES,
        "bootstrap": repo / BOOTSTRAP,
        "workflow": repo / WORKFLOW,
        "rollback": repo / ROLLBACK_SCRIPT,
        "smoke": repo / SMOKE_SCRIPT,
    }
    for label, path in paths.items():
        if not path.is_file():
            errors.append(f"missing {path.relative_to(repo)} ({label})")
    if not errors:
        errors.extend(
            check_terraform_text(
                paths["main"].read_text(),
                paths["variables"].read_text(),
            )
        )
        errors.extend(check_bootstrap_text(paths["bootstrap"].read_text()))
        errors.extend(check_workflow_text(paths["workflow"].read_text()))
        errors.extend(check_smoke_text(paths["smoke"].read_text()))
    return errors


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "repo",
        nargs="?",
        default=str(REPO),
        help="repository root",
    )
    args = parser.parse_args(argv)
    errors = check_repo(Path(args.repo))
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print("Deployment safety checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
