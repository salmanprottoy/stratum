import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

import check_terraform_plan


def resource_change(
    address: str,
    actions: list,
    resource_type: str = "azurerm_kubernetes_cluster",
    action_reason: str = "",
) -> dict:
    change = {
        "address": address,
        "type": resource_type,
        "change": {"actions": actions},
    }
    if action_reason:
        change["action_reason"] = action_reason
    return change


class TerraformPlanGuardTest(unittest.TestCase):
    def test_non_destructive_changes_pass(self) -> None:
        plan = {
            "resource_changes": [
                resource_change("azurerm_resource_group.main", ["no-op"]),
                resource_change("azurerm_subnet.aks", ["create"]),
                resource_change("azurerm_storage_account.main", ["update"]),
                resource_change("data.azurerm_client_config.current", ["read"]),
            ]
        }
        self.assertEqual([], check_terraform_plan.check_plan(plan))

    def test_delete_and_replace_changes_are_rejected(self) -> None:
        cases = (
            (["delete"], "delete_because_no_resource_config", "delete"),
            (["delete", "create"], "replace_because_cannot_update", "delete,create"),
            (["create", "delete"], "replace_because_tainted", "create,delete"),
        )
        for actions, reason, label in cases:
            with self.subTest(actions=actions):
                plan = {
                    "resource_changes": [
                        resource_change(
                            "azurerm_kubernetes_cluster.main",
                            actions,
                            "azurerm_kubernetes_cluster",
                            reason,
                        )
                    ]
                }
                errors = check_terraform_plan.check_plan(plan)
                self.assertEqual(1, len(errors), errors)
                self.assertIn("azurerm_kubernetes_cluster.main", errors[0])
                self.assertIn(f"actions={label}", errors[0])
                self.assertIn(f"reason={reason}", errors[0])

    def test_missing_resource_changes_fails_closed(self) -> None:
        errors = check_terraform_plan.check_plan({})
        self.assertTrue(
            any("resource_changes" in error for error in errors), errors
        )

    def test_cli_exit_codes(self) -> None:
        cases = (
            ([resource_change("azurerm_subnet.aks", ["create"])], 0),
            ([resource_change("azurerm_subnet.aks", ["delete"])], 1),
        )
        for changes, expected in cases:
            with self.subTest(expected=expected):
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "plan.json"
                    path.write_text(json.dumps({"resource_changes": changes}))
                    stdout = io.StringIO()
                    stderr = io.StringIO()
                    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(
                        stderr
                    ):
                        code = check_terraform_plan.main([str(path)])
                    self.assertEqual(expected, code, stderr.getvalue())
                    if expected == 1:
                        self.assertIn("azurerm_subnet.aks", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
