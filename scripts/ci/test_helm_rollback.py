import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, Tuple

import check_helm_rollback


def entry(revision: int, status: str) -> Dict[str, object]:
    return {
        "revision": revision,
        "updated": "2026-12-15T00:00:00Z",
        "status": status,
        "chart": "stratum-0.1.0",
        "app_version": "0.1.0",
        "description": f"revision {revision}",
    }


def write_json(path: Path, data: Any) -> str:
    path.write_text(json.dumps(data))
    return str(path)


class HistoryCheckTest(unittest.TestCase):
    def test_first_install_has_an_uninstall_rollback_path(self) -> None:
        target, errors = check_helm_rollback.check_history(
            [entry(1, "deployed")], "stratum", "app"
        )
        self.assertEqual([], errors)
        self.assertIsNone(target)

    def test_upgrade_uses_the_latest_superseded_revision(self) -> None:
        history = [
            entry(1, "superseded"),
            entry(2, "superseded"),
            entry(3, "deployed"),
        ]
        target, errors = check_helm_rollback.check_history(history, "stratum", "app")
        self.assertEqual([], errors)
        self.assertEqual(2, target)

    def test_failed_revision_is_not_a_rollback_target(self) -> None:
        history = [
            entry(1, "superseded"),
            entry(2, "failed"),
            entry(3, "deployed"),
        ]
        target, errors = check_helm_rollback.check_history(history, "stratum", "app")
        self.assertEqual([], errors)
        self.assertEqual(1, target)

    def test_latest_revision_must_be_deployed(self) -> None:
        history = [entry(1, "superseded"), entry(2, "failed")]
        target, errors = check_helm_rollback.check_history(history, "stratum", "app")
        self.assertIsNone(target)
        self.assertTrue(
            any("deployed" in error and "failed" in error for error in errors), errors
        )

    def test_upgrade_without_a_superseded_revision_fails(self) -> None:
        history = [entry(2, "deployed")]
        target, errors = check_helm_rollback.check_history(history, "stratum", "app")
        self.assertIsNone(target)
        self.assertTrue(any("rollback" in error for error in errors), errors)

    def test_duplicate_revisions_fail(self) -> None:
        history = [entry(1, "superseded"), entry(1, "deployed")]
        _, errors = check_helm_rollback.check_history(history, "stratum", "app")
        self.assertTrue(any("duplicate" in error.lower() for error in errors), errors)

    def test_empty_or_invalid_history_fails(self) -> None:
        _, errors = check_helm_rollback.check_history([], "stratum", "app")
        self.assertTrue(any("empty" in error.lower() for error in errors), errors)

        _, errors = check_helm_rollback.check_history(
            {"revision": 1, "status": "deployed"}, "stratum", "app"
        )
        self.assertTrue(any("invalid" in error.lower() for error in errors), errors)

    def test_malformed_entry_fails(self) -> None:
        _, errors = check_helm_rollback.check_history(
            [{"revision": "one", "status": "deployed"}], "stratum", "app"
        )
        self.assertTrue(any("invalid" in error.lower() for error in errors), errors)


class CliTest(unittest.TestCase):
    def run_main(
        self,
        app_history: Any,
        observability_history: Any,
        app_was_live: str = "true",
    ) -> Tuple[int, str, str]:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            app = write_json(tmp_path / "app.json", app_history)
            obs = write_json(tmp_path / "obs.json", observability_history)
            args = [
                "--app-history",
                app,
                "--observability-history",
                obs,
                "--release",
                "stratum",
                "--namespace",
                "stratum",
                "--observability-release",
                "stratum-observability",
                "--observability-namespace",
                "observability",
                "--app-was-live",
                app_was_live,
            ]
            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = check_helm_rollback.main(args)
            return code, stdout.getvalue(), stderr.getvalue()

    def test_prints_commands_for_both_releases(self) -> None:
        code, stdout, stderr = self.run_main(
            [
                entry(1, "superseded"),
                entry(2, "superseded"),
                entry(3, "deployed"),
            ],
            [
                entry(1, "superseded"),
                entry(2, "deployed"),
            ],
        )
        self.assertEqual(0, code, stderr)
        self.assertIn("app_rollback_revision=2", stdout)
        self.assertIn(
            "helm rollback stratum 2 -n stratum --wait --timeout 10m", stdout
        )
        self.assertIn("observability_rollback_revision=1", stdout)
        self.assertIn(
            "helm rollback stratum-observability 1 -n observability --wait --timeout 10m",
            stdout,
        )
        self.assertIn("does not run the migration hook", stdout)

    def test_first_install_prints_uninstall_commands(self) -> None:
        code, stdout, stderr = self.run_main(
            [entry(1, "deployed")],
            [entry(1, "deployed")],
            app_was_live="false",
        )
        self.assertEqual(0, code, stderr)
        self.assertIn("app_rollback_revision=uninstall", stdout)
        self.assertIn("helm uninstall stratum -n stratum", stdout)
        self.assertIn("observability_rollback_revision=uninstall", stdout)
        self.assertIn(
            "helm uninstall stratum-observability -n observability", stdout
        )

    def test_live_release_with_only_revision_one_refuses_uninstall(self) -> None:
        code, stdout, stderr = self.run_main(
            [entry(1, "deployed")],
            [entry(1, "deployed")],
            app_was_live="true",
        )
        self.assertEqual(1, code)
        self.assertIn("refusing uninstall", stderr)
        self.assertNotIn("app_rollback_revision=uninstall", stdout)

    def test_upgrade_after_uninstalled_release_still_uninstalls(self) -> None:
        code, stdout, stderr = self.run_main(
            [
                entry(1, "uninstalled"),
                entry(2, "superseded"),
                entry(3, "deployed"),
            ],
            [entry(1, "deployed")],
            app_was_live="false",
        )
        self.assertEqual(0, code, stderr)
        self.assertIn("app_rollback_revision=uninstall", stdout)
        self.assertIn("app_rollback_command=helm uninstall stratum -n stratum", stdout)
        self.assertIn("app_deployed_revision=3", stdout)

    def test_prints_deployed_revision_for_ownership_check(self) -> None:
        code, stdout, stderr = self.run_main(
            [entry(1, "superseded"), entry(2, "deployed")],
            [entry(1, "superseded"), entry(2, "deployed")],
        )
        self.assertEqual(0, code, stderr)
        self.assertIn("app_deployed_revision=2", stdout)
        self.assertIn("observability_deployed_revision=2", stdout)

    def test_unicode_error_uses_invalid_json_diagnostic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "app.json"
            path.write_bytes(b"\xff\xfe")
            _, error = check_helm_rollback.load_history(path, "app", "stratum")
        self.assertIsNotNone(error)
        self.assertIn("invalid JSON", error)
        self.assertIn("stratum", error)

    def test_pending_latest_revision_fails(self) -> None:
        code, _, stderr = self.run_main(
            [entry(1, "superseded"), entry(2, "pending-upgrade")],
            [entry(1, "deployed")],
        )
        self.assertEqual(1, code)
        self.assertIn("pending-upgrade", stderr)

    def test_invalid_json_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            app = tmp_path / "app.json"
            obs = tmp_path / "obs.json"
            app.write_text("{not json")
            obs.write_text(json.dumps([entry(1, "deployed")]))
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = check_helm_rollback.main(
                    [
                        "--app-history",
                        str(app),
                        "--observability-history",
                        str(obs),
                        "--release",
                        "stratum",
                        "--namespace",
                        "stratum",
                        "--observability-release",
                        "stratum-observability",
                        "--observability-namespace",
                        "observability",
                    ]
                )
        self.assertEqual(1, code)
        self.assertIn("invalid JSON", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
