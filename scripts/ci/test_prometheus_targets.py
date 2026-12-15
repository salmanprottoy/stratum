import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import check_prometheus_targets as targets_check


def target(service, health="up"):
    return {"health": health, "labels": {"service": service}}


def response(targets):
    return {
        "status": "success",
        "data": {"activeTargets": targets},
    }


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def fake_response(targets):
    return FakeResponse(json.dumps(response(targets)).encode())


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
            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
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
        payload = response(
            [
                target("stratum-stratum-api-metrics"),
                target("stratum-stratum-api-metrics", "down"),
                target("stratum-stratum-relay-metrics"),
            ]
        )
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "targets.json"
            path.write_text(json.dumps(payload))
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

    def test_cli_rejects_missing_relay(self):
        payload = response(
            [
                target("stratum-stratum-api-metrics"),
                target("stratum-stratum-api-metrics"),
            ]
        )
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "targets.json"
            path.write_text(json.dumps(payload))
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
        self.assertIn("stratum-stratum-relay-metrics", stderr.getvalue())

    def test_cli_rejects_relay_down(self):
        payload = response(
            [
                target("stratum-stratum-api-metrics"),
                target("stratum-stratum-api-metrics"),
                target("stratum-stratum-relay-metrics", "down"),
            ]
        )
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "targets.json"
            path.write_text(json.dumps(payload))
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
        self.assertIn("stratum-stratum-relay-metrics", stderr.getvalue())

    def test_fetch_targets_uses_the_given_request_timeout(self):
        payload = response(
            [
                target("stratum-stratum-api-metrics"),
                target("stratum-stratum-relay-metrics"),
            ]
        )
        with mock.patch.object(
            targets_check.urllib.request,
            "urlopen",
            return_value=fake_response(payload["data"]["activeTargets"]),
        ) as urlopen:
            targets = targets_check.fetch_targets(
                "http://prometheus.test/api/v1/targets", 3.5
            )
        self.assertEqual(payload["data"]["activeTargets"], targets)
        urlopen.assert_called_once_with(
            "http://prometheus.test/api/v1/targets", timeout=3.5
        )

    def test_wait_for_targets_polls_until_all_replicas_are_healthy(self):
        partial = [
            target("stratum-stratum-api-metrics"),
            target("stratum-stratum-api-metrics", "down"),
            target("stratum-stratum-relay-metrics"),
        ]
        healthy = [
            target("stratum-stratum-api-metrics"),
            target("stratum-stratum-api-metrics"),
            target("stratum-stratum-relay-metrics"),
        ]
        with mock.patch.object(
            targets_check.urllib.request,
            "urlopen",
            side_effect=[fake_response(partial), fake_response(healthy)],
        ) as urlopen, mock.patch.object(targets_check.time, "sleep"):
            errors = targets_check.wait_for_targets(
                "http://prometheus.test/api/v1/targets",
                "stratum",
                2,
                1,
                timeout=1,
                request_timeout=5,
            )
        self.assertEqual([], errors)
        self.assertEqual(2, urlopen.call_count)
        for call in urlopen.call_args_list:
            self.assertEqual(5, call.kwargs["timeout"])

    def test_url_check_passes_after_polling_with_request_timeout(self):
        partial = [
            target("stratum-stratum-api-metrics"),
            target("stratum-stratum-api-metrics", "down"),
            target("stratum-stratum-relay-metrics"),
        ]
        healthy = [
            target("stratum-stratum-api-metrics"),
            target("stratum-stratum-api-metrics"),
            target("stratum-stratum-relay-metrics"),
        ]
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.object(
            targets_check.urllib.request,
            "urlopen",
            side_effect=[fake_response(partial), fake_response(healthy)],
        ) as urlopen, mock.patch.object(targets_check.time, "sleep"):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = targets_check.main(
                    [
                        "--url",
                        "http://prometheus.test/api/v1/targets",
                        "--release",
                        "stratum",
                        "--api-replicas",
                        "2",
                        "--relay-replicas",
                        "1",
                        "--timeout",
                        "1",
                        "--request-timeout",
                        "5",
                    ]
                )
        self.assertEqual(0, code, stderr.getvalue())
        self.assertEqual(2, urlopen.call_count)
        for call in urlopen.call_args_list:
            self.assertEqual(5.0, call.kwargs["timeout"])

    def test_url_check_fails_when_an_api_replica_stays_down(self):
        partial = [
            target("stratum-stratum-api-metrics"),
            target("stratum-stratum-api-metrics", "down"),
            target("stratum-stratum-relay-metrics"),
        ]
        stderr = io.StringIO()
        with mock.patch.object(
            targets_check.urllib.request,
            "urlopen",
            return_value=fake_response(partial),
        ) as urlopen, mock.patch.object(targets_check.time, "sleep"):
            with contextlib.redirect_stderr(stderr):
                code = targets_check.main(
                    [
                        "--url",
                        "http://prometheus.test/api/v1/targets",
                        "--release",
                        "stratum",
                        "--api-replicas",
                        "2",
                        "--relay-replicas",
                        "1",
                        "--timeout",
                        "0",
                        "--request-timeout",
                        "7",
                    ]
                )
        self.assertEqual(1, code)
        self.assertIn("expected at least 2 healthy targets", stderr.getvalue())
        self.assertEqual(7.0, urlopen.call_args.kwargs["timeout"])

    def test_url_check_fails_on_request_timeout(self):
        stderr = io.StringIO()
        with mock.patch.object(
            targets_check.urllib.request,
            "urlopen",
            side_effect=TimeoutError("timed out"),
        ), mock.patch.object(targets_check.time, "sleep"):
            with contextlib.redirect_stderr(stderr):
                code = targets_check.main(
                    [
                        "--url",
                        "http://prometheus.test/api/v1/targets",
                        "--release",
                        "stratum",
                        "--api-replicas",
                        "2",
                        "--relay-replicas",
                        "1",
                        "--timeout",
                        "0",
                        "--request-timeout",
                        "5",
                    ]
                )
        self.assertEqual(1, code)
        self.assertIn("could not read Prometheus targets", stderr.getvalue())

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
