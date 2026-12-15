import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

import check_prometheus_targets as targets_check


def target(service, health="up"):
    return {"health": health, "labels": {"service": service}}


class PrometheusTargetsTest(unittest.TestCase):
    def test_all_api_and_relay_replicas_healthy(self):
        targets = [
            target("stratum-stratum-api-metrics"),
            target("stratum-stratum-api-metrics"),
            target("stratum-stratum-relay-metrics"),
            target("stratum-stratum-worker-metrics", "down"),
        ]
        self.assertEqual(
            [],
            targets_check.check_targets(targets, "stratum", 2, 1),
        )

    def test_one_unhealthy_api_replica_fails(self):
        targets = [
            target("stratum-stratum-api-metrics"),
            target("stratum-stratum-api-metrics", "down"),
            target("stratum-stratum-relay-metrics"),
        ]
        errors = targets_check.check_targets(targets, "stratum", 2, 1)
        self.assertTrue(
            any("stratum-stratum-api-metrics" in error and "2" in error for error in errors),
            errors,
        )

    def test_missing_relay_fails(self):
        targets = [
            target("stratum-stratum-api-metrics"),
            target("stratum-stratum-api-metrics"),
        ]
        errors = targets_check.check_targets(targets, "stratum", 2, 1)
        self.assertTrue(
            any("stratum-stratum-relay-metrics" in error for error in errors), errors
        )

    def test_worker_may_be_absent(self):
        targets = [
            target("stratum-stratum-api-metrics"),
            target("stratum-stratum-relay-metrics"),
        ]
        self.assertEqual([], targets_check.check_targets(targets, "stratum", 1, 1))

    def test_custom_release_name(self):
        targets = [
            target("prod-stratum-api-metrics"),
            target("prod-stratum-relay-metrics"),
        ]
        self.assertEqual([], targets_check.check_targets(targets, "prod", 1, 1))
        errors = targets_check.check_targets(targets, "stratum", 1, 1)
        self.assertTrue(errors)

    def test_zero_expected_replicas_still_requires_a_target(self):
        errors = targets_check.check_targets([], "stratum", 0, 0)
        self.assertEqual(2, len(errors))

    def test_cli_reads_saved_prometheus_response(self):
        response = {
            "status": "success",
            "data": {
                "activeTargets": [
                    target("stratum-stratum-api-metrics"),
                    target("stratum-stratum-api-metrics"),
                    target("stratum-stratum-relay-metrics"),
                ]
            },
        }
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "targets.json"
            path.write_text(json.dumps(response))
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = targets_check.main(
                    [
                        "--targets",
                        str(path),
                        "--release",
                        "stratum",
                        "--api-replicas",
                        "2",
                        "--relay-replicas",
                        "1",
                    ]
                )
        self.assertEqual(0, code, stderr.getvalue())

    def test_cli_rejects_unhealthy_replica(self):
        response = {
            "data": {
                "activeTargets": [
                    target("stratum-stratum-api-metrics"),
                    target("stratum-stratum-api-metrics", "down"),
                    target("stratum-stratum-relay-metrics"),
                ]
            }
        }
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "targets.json"
            path.write_text(json.dumps(response))
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = targets_check.main(
                    [
                        "--targets",
                        str(path),
                        "--release",
                        "stratum",
                        "--api-replicas",
                        "2",
                        "--relay-replicas",
                        "1",
                    ]
                )
        self.assertEqual(1, code)
        self.assertIn("expected at least 2 healthy targets", stderr.getvalue())

    def test_cli_rejects_bad_targets_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "targets.json"
            path.write_text("{}")
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = targets_check.main(
                    [
                        "--targets",
                        str(path),
                        "--release",
                        "stratum",
                        "--api-replicas",
                        "1",
                        "--relay-replicas",
                        "1",
                    ]
                )
        self.assertEqual(1, code)


if __name__ == "__main__":
    unittest.main()
