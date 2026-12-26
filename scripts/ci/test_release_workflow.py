from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github" / "workflows" / "release.yml"
SHA_REF_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*@[0-9a-f]{40}$")


class ReleaseWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.assertTrue(WORKFLOW.exists(), f"{WORKFLOW} must exist")
        self.text = WORKFLOW.read_text(encoding="utf-8")

    def test_triggers_on_version_tags_with_read_only_default_permissions(self) -> None:
        self.assertRegex(self.text, r"(?m)^on:\n  push:\n    tags:\n      - 'v\*'")
        self.assertRegex(self.text, r"(?m)^permissions:\n  contents: read$")

    def test_all_actions_are_pinned_to_full_commit_shas(self) -> None:
        uses = re.findall(r"(?m)^\s*(?:-\s*)?uses:\s*([^\s#]+)", self.text)
        self.assertGreaterEqual(len(uses), 7)
        for ref in uses:
            self.assertRegex(
                ref,
                SHA_REF_RE,
                f"action ref must be pinned to a 40-char commit SHA: {ref}",
            )

    def test_no_expression_interpolation_inside_run_blocks(self) -> None:
        lines = self.text.splitlines()
        in_run = False
        run_indent = 0
        for lineno, line in enumerate(lines, start=1):
            stripped = line.lstrip()
            indent = len(line) - len(stripped)
            if in_run:
                if stripped and indent <= run_indent:
                    in_run = False
                else:
                    self.assertNotIn(
                        "${{",
                        line,
                        f"release.yml:{lineno} interpolates expression inside run block",
                    )
                    continue
            if re.match(r"^(?:-\s*)?run:\s*", stripped):
                self.assertNotIn(
                    "${{",
                    stripped,
                    f"release.yml:{lineno} interpolates expression on run line",
                )
                if stripped.endswith("|") or stripped.endswith(">"):
                    in_run = True
                    run_indent = indent

    def test_scans_with_trivy_before_pushing_and_attests_both_images(self) -> None:
        self.assertIn("stratum-ingest-api", self.text)
        self.assertIn("services/ingest-api/Dockerfile", self.text)
        self.assertIn("stratum-ai-worker", self.text)
        self.assertIn("services/ai-worker/Dockerfile", self.text)
        self.assertIn("linux/amd64,linux/arm64", self.text)
        self.assertIn("ghcr.io/", self.text)

        trivy_idx = self.text.find("aquasecurity/trivy-action@")
        login_idx = self.text.find("docker/login-action@")
        attest_idx = self.text.find("actions/attest-build-provenance@")
        self.assertGreater(trivy_idx, 0)
        self.assertGreater(login_idx, trivy_idx, "Trivy scan must run before GHCR login/push")
        self.assertGreater(attest_idx, login_idx, "Provenance attestation must follow push")
        self.assertIn("exit-code: '1'", self.text)
        self.assertIn("severity: CRITICAL", self.text)

    def test_create_release_waits_for_publish_images_and_is_idempotent(self) -> None:
        release_idx = self.text.find("\n  create-release:")
        self.assertGreater(release_idx, 0)
        release_block = self.text[release_idx:]
        self.assertIn("needs: [publish-images]", release_block)
        self.assertIn("contents: write", release_block)
        self.assertIn("gh release view", release_block)
        self.assertIn("gh release create", release_block)
        self.assertIn("--notes-file", release_block)
        self.assertIn("--generate-notes", release_block)


if __name__ == "__main__":
    unittest.main()
