import contextlib
import io
import json
import unittest
from typing import List, Tuple

import helm_state


def run_cli(args: List[str], stdin: str = "") -> Tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    old_stdin = helm_state.sys.stdin
    helm_state.sys.stdin = io.StringIO(stdin)
    try:
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = helm_state.main(args)
    finally:
        helm_state.sys.stdin = old_stdin
    return code, stdout.getvalue().strip(), stderr.getvalue()


class HelmStateTest(unittest.TestCase):
    def test_release_live_only_for_deployed_release(self) -> None:
        releases = [
            {"name": "other", "status": "deployed"},
            {"name": "stratum", "status": "failed"},
        ]
        self.assertFalse(helm_state.release_live(releases, "stratum"))
        releases[-1]["status"] = "deployed"
        self.assertTrue(helm_state.release_live(releases, "stratum"))

    def test_release_live_rejects_invalid_shape(self) -> None:
        with self.assertRaises(ValueError):
            helm_state.release_live({"name": "stratum"}, "stratum")
        with self.assertRaises(ValueError):
            helm_state.release_state({"name": "stratum"}, "stratum")

    def test_release_state_classifies_live_present_and_absent(self) -> None:
        self.assertEqual(
            "live",
            helm_state.release_state(
                [{"name": "stratum", "status": "deployed"}], "stratum"
            ),
        )
        self.assertEqual(
            "present",
            helm_state.release_state(
                [{"name": "stratum", "status": "uninstalled"}], "stratum"
            ),
        )
        self.assertEqual(
            "present",
            helm_state.release_state(
                [{"name": "stratum", "status": "failed"}], "stratum"
            ),
        )
        self.assertEqual(
            "absent",
            helm_state.release_state(
                [{"name": "other", "status": "deployed"}], "stratum"
            ),
        )

    def test_deployed_revision_requires_exactly_one_deployed_entry(self) -> None:
        history = [
            {"revision": 1, "status": "superseded"},
            {"revision": 2, "status": "deployed"},
        ]
        self.assertEqual(2, helm_state.deployed_revision(history))
        with self.assertRaises(ValueError):
            helm_state.deployed_revision(
                [
                    {"revision": 1, "status": "deployed"},
                    {"revision": 2, "status": "deployed"},
                ]
            )
        with self.assertRaises(ValueError):
            helm_state.deployed_revision(
                [
                    {"revision": 2, "status": "deployed"},
                    {"revision": "bad", "status": "failed"},
                ]
            )

    def test_latest_revision_uses_highest_valid_revision(self) -> None:
        history = [
            {"revision": 1, "status": "superseded"},
            {"revision": 3, "status": "pending-upgrade"},
        ]
        self.assertEqual(3, helm_state.latest_revision(history))
        with self.assertRaises(ValueError):
            helm_state.latest_revision([])
        with self.assertRaises(ValueError):
            helm_state.latest_revision(
                [
                    {"revision": 3, "status": "deployed"},
                    {"revision": "bad", "status": "failed"},
                ]
            )

    def test_owned_revision_requires_matching_revision_marker_and_state(self) -> None:
        history = [
            {
                "revision": 1,
                "status": "superseded",
                "description": "Install complete",
            },
            {
                "revision": 2,
                "status": "deployed",
                "description": "deploy-42-1",
            },
        ]
        self.assertEqual(2, helm_state.owned_revision(history, 2, "deploy-42-1"))
        with self.assertRaises(ValueError):
            helm_state.owned_revision(history, 1, "deploy-42-1")
        with self.assertRaises(ValueError):
            helm_state.owned_revision(history, 2, "deploy-other-1")
        with self.assertRaises(ValueError):
            helm_state.owned_revision(
                [{"revision": 2, "status": "pending-upgrade", "description": "deploy-42-1"}],
                2,
                "deploy-42-1",
            )
        with self.assertRaises(ValueError):
            helm_state.owned_revision(history, 2, "")

    def test_migration_state_handles_null_empty_versions_and_unknown(self) -> None:
        cases = (
            ('{"msg":"migrations applied","versions":["0001_init"]}\n', "true"),
            ('{"msg":"migrations applied","versions":[]}\n', "false"),
            ('{"msg":"migrations applied","versions":null}\n', "false"),
            ('{"msg":"migrations applied"}\n', "unknown"),
            ('{"msg":"migrations applied","versions":"bad"}\n', "unknown"),
            ("not json\n", "unknown"),
            ('{"msg":"other","versions":["0001_init"]}\n', "unknown"),
            ("", "unknown"),
            (
                '{"msg":"migrations applied","versions":["0001_init"]}\n'
                '{"msg":"migrations applied","versions":[]}\n',
                "unknown",
            ),
        )
        for logs, expected in cases:
            with self.subTest(logs=logs):
                self.assertEqual(expected, helm_state.migration_state(logs.splitlines()))

    def test_migration_record_aggregates_each_pod_attempt(self) -> None:
        sep = helm_state.POD_LOG_SEPARATOR
        noop = '{"msg":"migrations applied","versions":[]}'
        applied = '{"msg":"migrations applied","versions":["0001_init"]}'
        self.assertEqual("false", helm_state.migration_record([sep, noop], 0))
        self.assertEqual(
            "false", helm_state.migration_record([sep, noop, sep, noop], 0)
        )
        self.assertEqual(
            "unknown", helm_state.migration_record([sep, applied, sep, noop], 0)
        )
        self.assertEqual(
            "unknown", helm_state.migration_record([sep, noop, sep, "not json"], 0)
        )
        self.assertEqual(
            "unknown", helm_state.migration_record([sep, noop], 1)
        )

    def test_upgrade_revision_parses_table_and_json(self) -> None:
        table = (
            "NAME: stratum\n"
            "LAST DEPLOYED: today\n"
            "NAMESPACE: stratum\n"
            "STATUS: deployed\n"
            "REVISION: 7\n"
        )
        self.assertEqual(7, helm_state.upgrade_revision(table))
        self.assertEqual(4, helm_state.upgrade_revision('{"revision": 4}'))
        with self.assertRaises(ValueError):
            helm_state.upgrade_revision("NAME: stratum\nSTATUS: deployed\n")
        with self.assertRaises(ValueError):
            helm_state.upgrade_revision('{"revision": 0}')

    def test_migration_record_handles_failed_and_successful_lookup(self) -> None:
        logs = ['{"msg":"migrations applied","versions":[]}']
        self.assertEqual("unknown", helm_state.migration_record(logs, 1))
        self.assertEqual("false", helm_state.migration_record(logs, 0))
        self.assertEqual(
            "unknown", helm_state.migration_record(["not json"], 0)
        )

    def test_cli_migration_state(self) -> None:
        code, out, err = run_cli(
            ["migration-state"],
            '{"msg":"migrations applied","versions":null}\n',
        )
        self.assertEqual(0, code, err)
        self.assertEqual("false", out)

    def test_cli_migration_record_failed_status(self) -> None:
        code, out, err = run_cli(
            ["migration-record", "--status", "1"],
            '{"msg":"migrations applied","versions":["0001_init"]}\n',
        )
        self.assertEqual(0, code, err)
        self.assertEqual("unknown", out)

    def test_cli_upgrade_revision(self) -> None:
        code, out, err = run_cli(
            ["upgrade-revision"],
            "NAME: stratum\nREVISION: 5\n",
        )
        self.assertEqual(0, code, err)
        self.assertEqual("5", out)

    def test_cli_invalid_release_list_fails(self) -> None:
        code, out, err = run_cli(["release-live", "--release", "stratum"], "{bad")
        self.assertEqual(1, code)
        self.assertEqual("", out)
        self.assertIn("invalid JSON", err)

    def test_cli_release_state(self) -> None:
        code, out, err = run_cli(
            ["release-state", "--release", "stratum"],
            json.dumps([{"name": "stratum", "status": "uninstalled"}]),
        )
        self.assertEqual(0, code, err)
        self.assertEqual("present", out)

    def test_cli_latest_revision(self) -> None:
        code, out, err = run_cli(
            ["latest-revision"],
            json.dumps([{"revision": 4, "status": "deployed"}]),
        )
        self.assertEqual(0, code, err)
        self.assertEqual("4", out)

    def test_cli_owned_revision(self) -> None:
        history = [
            {"revision": 4, "status": "deployed", "description": "deploy-7-2"}
        ]
        code, out, err = run_cli(
            [
                "owned-revision",
                "--revision",
                "4",
                "--marker",
                "deploy-7-2",
            ],
            json.dumps(history),
        )
        self.assertEqual(0, code, err)
        self.assertEqual("4", out)
        code, out, err = run_cli(
            [
                "owned-revision",
                "--revision",
                "4",
                "--marker",
                "deploy-other-1",
            ],
            json.dumps(history),
        )
        self.assertEqual(1, code)
        self.assertEqual("", out)
        self.assertIn("marker", err)


if __name__ == "__main__":
    unittest.main()
