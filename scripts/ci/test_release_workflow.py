from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github" / "workflows" / "release.yml"
SHA_REF_RE = re.compile(
    r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*@[0-9a-f]{40}$"
)
BLOCK_SCALAR_RE = re.compile(r"[|>][+-]?\d*$")


def find_run_interpolations(text: str) -> list[tuple[int, str]]:
    """Return (lineno, line) pairs with ${{ inside YAML run blocks (handles |-, |+, >-, >+)."""
    hits: list[tuple[int, str]] = []
    lines = text.splitlines()
    in_run = False
    run_indent = 0
    for lineno, line in enumerate(lines, start=1):
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        if in_run:
            if stripped and indent <= run_indent:
                in_run = False
            else:
                if "${{" in line:
                    hits.append((lineno, line))
                continue
        m = re.match(r"^(?:-\s*)?run:\s*(.*)$", stripped)
        if m:
            value = m.group(1).strip()
            if "${{" in value:
                hits.append((lineno, line))
            if BLOCK_SCALAR_RE.search(value):
                in_run = True
                run_indent = indent
    return hits


def parse_trivy_steps(text: str) -> list[dict[str, str]]:
    """Extract (severity, exit-code, input) dicts from each trivy-action step."""
    steps: list[dict[str, str]] = []
    blocks = re.split(r"(?m)^      - name:\s*", text)
    for block in blocks:
        if "aquasecurity/trivy-action@" not in block:
            continue
        info: dict[str, str] = {}
        for key in ("severity", "exit-code", "input"):
            m = re.search(rf"(?m)^\s+{key}:\s*'?([^'\n]+)'?\s*$", block)
            if m:
                info[key] = m.group(1).strip()
        steps.append(info)
    return steps


def extract_create_release_script(text: str) -> str:
    idx = text.find("      - name: Create GitHub Release")
    if idx < 0:
        raise AssertionError("Create GitHub Release step missing")
    block = text[idx:]
    m = re.search(r"(?m)^        run:\s*[|>][+-]?\s*\n", block)
    if not m:
        raise AssertionError("Create GitHub Release run block missing")
    script_lines = []
    for line in block[m.end() :].splitlines():
        if line.strip() == "":
            script_lines.append("")
        elif line.startswith("          "):
            script_lines.append(line[10:])
        else:
            break
    return "\n".join(script_lines) + "\n"


def validate_trivy_policy(steps: list[dict[str, str]]) -> None:
    by_severity = {s.get("severity"): s for s in steps}
    if "CRITICAL" not in by_severity or "HIGH" not in by_severity:
        raise AssertionError(f"Expected CRITICAL and HIGH Trivy steps, got {steps}")
    if by_severity["CRITICAL"].get("exit-code") != "1":
        raise AssertionError("CRITICAL Trivy scan must use exit-code '1'")
    if by_severity["HIGH"].get("exit-code") != "0":
        raise AssertionError("HIGH Trivy scan must use exit-code '0'")
    for sev in ("CRITICAL", "HIGH"):
        if by_severity[sev].get("input") != "/tmp/image.tar":
            raise AssertionError(f"{sev} Trivy scan must scan /tmp/image.tar")


class ReleaseWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.assertTrue(WORKFLOW.exists(), f"{WORKFLOW} must exist")
        self.text = WORKFLOW.read_text(encoding="utf-8")

    def test_triggers_on_version_tags_with_read_only_permissions_and_global_concurrency(self) -> None:
        self.assertRegex(self.text, r"(?m)^on:\n  push:\n    tags:\n      - 'v\*'")
        self.assertRegex(self.text, r"(?m)^permissions:\n  contents: read$")
        self.assertRegex(self.text, r"(?m)^concurrency:\n  group: release\n  cancel-in-progress: false$")

    def test_all_actions_are_pinned_to_full_commit_shas(self) -> None:
        uses = re.findall(r"(?m)^\s*(?:-\s*)?uses:\s*([^\s#]+)", self.text)
        self.assertGreaterEqual(len(uses), 9)
        for ref in uses:
            self.assertRegex(
                ref,
                SHA_REF_RE,
                f"action ref must be pinned to a 40-char commit SHA: {ref}",
            )

    def test_no_expression_interpolation_inside_run_blocks(self) -> None:
        self.assertEqual(find_run_interpolations(self.text), [])

    def test_run_interpolation_guard_catches_chomped_blocks(self) -> None:
        for scalar in ("|-", "|+", ">-", ">+"):
            sample = f"      - name: Bad\n        run: {scalar}\n          echo \"${{{{ github.ref }}}}\"\n"
            hits = find_run_interpolations(sample)
            self.assertEqual(len(hits), 1, f"expected chomped block {scalar} to be flagged")

    def test_preflight_gates_publish_and_scans_both_architectures_from_archive(self) -> None:
        self.assertIn("\n  preflight:", self.text)
        self.assertRegex(self.text, r"(?m)^  publish-images:\n(?:.*\n)*?    needs: \[preflight\]")
        self.assertRegex(self.text, r"(?m)^  create-manifest:\n(?:.*\n)*?    needs: \[preflight, publish-images\]")
        self.assertIn("stratum-ingest-api", self.text)
        self.assertIn("services/ingest-api/Dockerfile", self.text)
        self.assertIn("stratum-ai-worker", self.text)
        self.assertIn("services/ai-worker/Dockerfile", self.text)
        self.assertIn("platform: linux/amd64", self.text)
        self.assertIn("platform: linux/arm64", self.text)
        self.assertIn("outputs: type=docker,dest=/tmp/image.tar", self.text)
        self.assertIn("docker load -i /tmp/image.tar", self.text)
        self.assertNotIn("latest=auto", self.text)

        trivy_idx = self.text.find("aquasecurity/trivy-action@")
        login_idx = self.text.find("docker/login-action@")
        push_idx = self.text.find("docker push ")
        attest_idx = self.text.find("actions/attest-build-provenance@")
        self.assertGreater(trivy_idx, 0)
        self.assertGreater(login_idx, trivy_idx, "Trivy scan must run before GHCR login/push")
        self.assertGreater(push_idx, login_idx)
        self.assertGreater(attest_idx, push_idx, "Provenance attestation must follow manifest push")

    def test_trivy_exit_codes_are_bound_to_severity_steps(self) -> None:
        steps = parse_trivy_steps(self.text)
        validate_trivy_policy(steps)

        swapped = [
            {"severity": "CRITICAL", "exit-code": "0", "input": "/tmp/image.tar"},
            {"severity": "HIGH", "exit-code": "1", "input": "/tmp/image.tar"},
        ]
        with self.assertRaises(AssertionError):
            validate_trivy_policy(swapped)

    def test_create_release_script_behavior_with_stub_gh(self) -> None:
        self.assertRegex(
            self.text, r"(?m)^  create-release:\n(?:.*\n)*?    needs: \[preflight, create-manifest\]"
        )
        script = extract_create_release_script(self.text)

        def run_script(tag: str, is_latest: str, existing: bool, create_notes_file: bool) -> subprocess.CompletedProcess[str]:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                log_file = tmp_path / "gh.log"
                stub = tmp_path / "gh"
                stub.write_text(
                    "#!/usr/bin/env bash\n"
                    f"echo \"$*\" >> {log_file}\n"
                    "if [ \"$1\" = \"release\" ] && [ \"$2\" = \"view\" ]; then\n"
                    f"  exit {0 if existing else 1}\n"
                    "fi\n"
                    "exit 0\n",
                    encoding="utf-8",
                )
                stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
                if create_notes_file:
                    notes = tmp_path / "docs" / "releases" / f"{tag}-notes.md"
                    notes.parent.mkdir(parents=True, exist_ok=True)
                    notes.write_text("# Notes\n", encoding="utf-8")
                env = {
                    **os.environ,
                    "PATH": f"{tmp}:{os.environ['PATH']}",
                    "GH_TOKEN": "test",
                    "RELEASE_TAG": tag,
                    "IS_LATEST": is_latest,
                }
                proc = subprocess.run(
                    ["bash", "-c", script],
                    cwd=tmp,
                    env=env,
                    text=True,
                    capture_output=True,
                )
                proc.gh_log = log_file.read_text(encoding="utf-8") if log_file.exists() else ""  # type: ignore[attr-defined]
                return proc

        bad = run_script("vfoo", "false", existing=False, create_notes_file=False)
        self.assertNotEqual(bad.returncode, 0)
        self.assertEqual(bad.gh_log, "")  # type: ignore[attr-defined]

        exists = run_script("v0.2.0", "true", existing=True, create_notes_file=True)
        self.assertEqual(exists.returncode, 0)
        self.assertNotIn("release create", exists.gh_log)  # type: ignore[attr-defined]

        latest = run_script("v0.2.0", "true", existing=False, create_notes_file=True)
        self.assertEqual(latest.returncode, 0, latest.stderr)
        self.assertIn("--latest", latest.gh_log)  # type: ignore[attr-defined]
        self.assertNotIn("--latest=false", latest.gh_log)  # type: ignore[attr-defined]
        self.assertIn("--notes-file docs/releases/v0.2.0-notes.md", latest.gh_log)  # type: ignore[attr-defined]

        backport = run_script("v0.1.1", "false", existing=False, create_notes_file=False)
        self.assertEqual(backport.returncode, 0, backport.stderr)
        self.assertIn("--latest=false", backport.gh_log)  # type: ignore[attr-defined]
        self.assertIn("--generate-notes", backport.gh_log)  # type: ignore[attr-defined]
        self.assertNotIn("--notes-file", backport.gh_log)  # type: ignore[attr-defined]


if __name__ == "__main__":
    unittest.main()
