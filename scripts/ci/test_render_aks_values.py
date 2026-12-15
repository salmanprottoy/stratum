import contextlib
import io
import json
import stat
import tempfile
import unittest
from pathlib import Path

import render_aks_values

OUTPUTS = {
    "acr_login_server": {
        "sensitive": False,
        "type": "string",
        "value": "stratumdev.azurecr.io",
    },
    "servicebus_namespace": {
        "sensitive": False,
        "type": "string",
        "value": "sb-stratumdev",
    },
    "storage_account": {
        "sensitive": False,
        "type": "string",
        "value": "stratumdev",
    },
    "postgres_fqdn": {
        "sensitive": False,
        "type": "string",
        "value": "pg-stratumdev.postgres.database.azure.com",
    },
    "postgres_admin_login": {
        "sensitive": False,
        "type": "string",
        "value": "stratumadmin",
    },
    "api_identity_client_id": {
        "sensitive": False,
        "type": "string",
        "value": "11111111-1111-1111-1111-111111111111",
    },
    "worker_identity_client_id": {
        "sensitive": False,
        "type": "string",
        "value": "22222222-2222-2222-2222-222222222222",
    },
    "keda_identity_client_id": {
        "sensitive": False,
        "type": "string",
        "value": "33333333-3333-3333-3333-333333333333",
    },
}

ENV = {
    "POSTGRES_ADMIN_PASSWORD": "p@ss:/?#",
    "SEED_API_KEY": "sk_stratum_" + "a" * 64,
    "IMAGE_TAG": "a" * 40,
    "EMBEDDING_PROVIDER": "fake",
    "LLM_PROVIDER": "fake",
    "OPENAI_API_KEY": "",
    "OTEL_ENDPOINT": "",
}


def overlay(**changes: object) -> dict[str, object]:
    env = dict(ENV)
    env.update(changes)
    return render_aks_values.build_overlay(OUTPUTS, env)


class RenderAksValuesTest(unittest.TestCase):
    def test_overlay_maps_terraform_outputs(self) -> None:
        values = overlay()
        self.assertEqual(
            "stratumdev.azurecr.io/stratum/ingest-api",
            values["images"]["api"]["repository"],
        )
        self.assertEqual(
            "stratumdev.azurecr.io/stratum/ai-worker",
            values["images"]["worker"]["repository"],
        )
        self.assertEqual("a" * 40, values["images"]["api"]["tag"])
        self.assertEqual("a" * 40, values["images"]["worker"]["tag"])
        self.assertEqual("sb-stratumdev.servicebus.windows.net", values["broker"]["servicebus"]["fqdn"])
        self.assertEqual("sb-stratumdev", values["broker"]["servicebus"]["namespace"])
        self.assertEqual("documents", values["broker"]["servicebus"]["queue"])
        self.assertEqual("https://stratumdev.blob.core.windows.net", values["storage"]["accountUrl"])
        self.assertEqual("documents", values["storage"]["container"])
        self.assertEqual(
            "11111111-1111-1111-1111-111111111111",
            values["workloadIdentity"]["apiClientId"],
        )
        self.assertEqual(
            "22222222-2222-2222-2222-222222222222",
            values["workloadIdentity"]["workerClientId"],
        )
        self.assertEqual(
            "33333333-3333-3333-3333-333333333333",
            values["workloadIdentity"]["kedaClientId"],
        )
        self.assertTrue(values["workloadIdentity"]["enabled"])
        self.assertTrue(values["seed"]["enabled"])
        self.assertEqual("demo", values["seed"]["tenantSlug"])

    def test_password_is_url_encoded(self) -> None:
        values = overlay()
        self.assertEqual(
            "postgres://stratumadmin:p%40ss%3A%2F%3F%23@"
            "pg-stratumdev.postgres.database.azure.com:5432/stratum?sslmode=require",
            values["database"]["url"],
        )

    def test_password_whitespace_is_preserved(self) -> None:
        values = overlay(POSTGRES_ADMIN_PASSWORD=" pass word ")
        self.assertEqual(
            "postgres://stratumadmin:%20pass%20word%20@"
            "pg-stratumdev.postgres.database.azure.com:5432/stratum?sslmode=require",
            values["database"]["url"],
        )

    def test_openai_key_is_not_trimmed(self) -> None:
        values = overlay(EMBEDDING_PROVIDER="openai", OPENAI_API_KEY=" sk-test ")
        self.assertEqual(" sk-test ", values["embedding"]["apiKey"])

    def test_fake_providers_allow_empty_keys(self) -> None:
        values = overlay()
        self.assertEqual("fake", values["embedding"]["provider"])
        self.assertEqual("fake", values["llm"]["provider"])
        self.assertEqual("", values["embedding"]["apiKey"])
        self.assertEqual("", values["llm"]["apiKey"])

    def test_openai_provider_requires_key(self) -> None:
        with self.assertRaises(ValueError):
            overlay(EMBEDDING_PROVIDER="openai")
        values = overlay(EMBEDDING_PROVIDER="openai", OPENAI_API_KEY="sk-test")
        self.assertEqual("openai", values["embedding"]["provider"])
        self.assertEqual("sk-test", values["embedding"]["apiKey"])
        self.assertEqual("", values["llm"]["apiKey"])

    def test_missing_output_fails(self) -> None:
        outputs = dict(OUTPUTS)
        outputs.pop("postgres_fqdn")
        with self.assertRaises(ValueError):
            render_aks_values.build_overlay(outputs, ENV)

    def test_missing_seed_key_fails(self) -> None:
        with self.assertRaises(ValueError):
            overlay(SEED_API_KEY="")

    def test_weak_seed_key_fails(self) -> None:
        with self.assertRaises(ValueError):
            overlay(SEED_API_KEY="dev-key-stratum")

    def test_invalid_image_tag_fails(self) -> None:
        with self.assertRaises(ValueError):
            overlay(IMAGE_TAG="latest")

    def test_invalid_provider_fails(self) -> None:
        with self.assertRaises(ValueError):
            overlay(EMBEDDING_PROVIDER="other")

    def test_otel_endpoint_is_omitted_when_unset(self) -> None:
        self.assertNotIn("otel", overlay())
        self.assertNotIn("otel", overlay(OTEL_ENDPOINT="   "))

    def test_otel_endpoint_overrides_values_when_set(self) -> None:
        self.assertEqual(
            {"endpoint": "http://collector:4317"},
            overlay(OTEL_ENDPOINT="http://collector:4317")["otel"],
        )

    def test_overlay_has_no_committed_placeholders(self) -> None:
        text = json.dumps(overlay())
        for placeholder in (
            "00000000-0000-0000-0000-000000000000",
            "stratum.azurecr.io",
            "stratum-sb",
            "stratumsa",
            'url": ""',
        ):
            self.assertNotIn(placeholder, text)

    def test_cli_writes_private_json_without_printing_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "outputs.json"
            destination = Path(tmp) / "values.json"
            source.write_text(json.dumps(OUTPUTS))
            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = render_aks_values.main(
                    [
                        "--terraform-output",
                        str(source),
                        "--output",
                        str(destination),
                    ],
                    environ=ENV,
                )
            self.assertEqual(0, code)
            self.assertEqual(0o600, stat.S_IMODE(destination.stat().st_mode))
            values = json.loads(destination.read_text())
            self.assertEqual("a" * 40, values["images"]["api"]["tag"])
            output = stdout.getvalue() + stderr.getvalue()
            self.assertNotIn(ENV["POSTGRES_ADMIN_PASSWORD"], output)
            self.assertNotIn(ENV["SEED_API_KEY"], output)

    def test_cli_error_does_not_print_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "outputs.json"
            destination = Path(tmp) / "values.json"
            source.write_text(json.dumps(OUTPUTS))
            env = dict(ENV)
            env["SEED_API_KEY"] = ""
            code = render_aks_values.main(
                [
                    "--terraform-output",
                    str(source),
                    "--output",
                    str(destination),
                ],
                environ=env,
            )
            self.assertEqual(2, code)
            self.assertFalse(destination.exists())


if __name__ == "__main__":
    unittest.main()
