import contextlib
import copy
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import check_backup_restore

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts" / "drill"))

import backup_restore_drill as drill  # noqa: E402

MAKEFILE = REPO / "Makefile"
CI = REPO / ".github" / "workflows" / "ci.yml"
SCRIPT = REPO / "scripts" / "drill" / "backup_restore_drill.py"
DOCS = REPO / "docs" / "deploy" / "backup-restore-drill.md"
README = REPO / "README.md"
RUNBOOK = REPO / "docs" / "deploy" / "aks-servicebus-runbook.md"


def read(path: Path) -> str:
    return path.read_text()


class DrillLogicTest(unittest.TestCase):
    def snapshot(self):
        return {
            "rows": {"tenants": 2, "documents": 5, "document_chunks": 3},
            "digests": {"tenants": "aaa", "documents": "bbb"},
            "schema_versions": ["0001_init_schema", "0002_outbox_retention"],
            "indexes": ["idx_docs_tenant_status_created", "idx_chunks_hnsw"],
            "triggers": ["documents_set_updated_at"],
            "extensions": {"vector": "0.8.1"},
            "chunk_sequence": 3,
        }

    def test_compare_snapshots_accepts_a_matching_restore(self) -> None:
        expected = self.snapshot()
        drill.compare_snapshots(expected, copy.deepcopy(expected))

    def test_compare_snapshots_reports_row_count_and_digest_changes(self) -> None:
        expected = self.snapshot()
        for field, key, needle in (
            ("rows", "documents", "documents"),
            ("digests", "tenants", "tenants"),
        ):
            with self.subTest(field=field, key=key):
                actual = copy.deepcopy(expected)
                actual[field][key] = 99 if field == "rows" else "changed"
                with self.assertRaises(drill.DrillError) as caught:
                    drill.compare_snapshots(expected, actual)
                self.assertIn(needle, str(caught.exception))

    def test_compare_snapshots_reports_schema_index_and_sequence_changes(self) -> None:
        expected = self.snapshot()
        mutations = (
            ("schema_versions", ["0001_init_schema"], "schema"),
            ("indexes", ["idx_docs_tenant_status_created"], "index"),
            ("triggers", [], "trigger"),
            ("extensions", {"vector": "0.7.0"}, "extension"),
            ("chunk_sequence", 4, "sequence"),
        )
        for field, value, needle in mutations:
            with self.subTest(field=field):
                actual = copy.deepcopy(expected)
                actual[field] = value
                with self.assertRaises(drill.DrillError) as caught:
                    drill.compare_snapshots(expected, actual)
                self.assertIn(needle, str(caught.exception))

    def test_verify_document_blobs_accepts_matching_bytes(self) -> None:
        content = b"invoice total forty two euros"
        document = {
            "blob_uri": "az://documents/tenant/doc/invoice.txt",
            "content_sha256": hashlib.sha256(content).hexdigest(),
            "byte_size": len(content),
        }
        drill.verify_document_blobs(
            [document], {"tenant/doc/invoice.txt": content}
        )

    def test_verify_document_blobs_rejects_missing_or_changed_blobs(self) -> None:
        content = b"hello"
        document = {
            "blob_uri": "az://documents/tenant/doc/a.txt",
            "content_sha256": hashlib.sha256(content).hexdigest(),
            "byte_size": len(content),
        }
        with self.assertRaises(drill.DrillError) as caught:
            drill.verify_document_blobs([document], {})
        self.assertIn("missing", str(caught.exception))
        with self.assertRaises(drill.DrillError) as caught:
            drill.verify_document_blobs([document], {"tenant/doc/a.txt": b"HELLO"})
        self.assertIn("sha256", str(caught.exception))
        with self.assertRaises(drill.DrillError) as caught:
            drill.verify_document_blobs(
                [dict(document, byte_size=99)], {"tenant/doc/a.txt": content}
            )
        self.assertIn("byte_size", str(caught.exception))

    def manifest(self):
        payload = b"document bytes"
        return [
            {
                "name": "tenant/doc/report.pdf",
                "file": "blobs/00000.bin",
                "size": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
                "content_type": "application/pdf",
                "metadata": {"tenant": "tenant"},
            }
        ]

    def test_verify_backup_manifest_rejects_missing_tampered_and_unsafe_files(
        self,
    ) -> None:
        entry = self.manifest()[0]
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp)
            (backup_dir / "blobs").mkdir()
            (backup_dir / entry["file"]).write_bytes(b"document bytes")
            drill.verify_backup_manifest([entry], backup_dir)

            (backup_dir / entry["file"]).write_bytes(b"changed bytes")
            with self.assertRaises(drill.DrillError) as caught:
                drill.verify_backup_manifest([entry], backup_dir)
            self.assertIn("sha256", str(caught.exception))

            (backup_dir / entry["file"]).unlink()
            with self.assertRaises(drill.DrillError) as caught:
                drill.verify_backup_manifest([entry], backup_dir)
            self.assertIn("missing", str(caught.exception))

            unsafe = dict(entry, file="../escape.bin")
            with self.assertRaises(drill.DrillError) as caught:
                drill.verify_backup_manifest([unsafe], backup_dir)
            self.assertIn("unsafe", str(caught.exception))

    def test_parse_blob_uri_accepts_documents_and_rejects_other_containers(
        self,
    ) -> None:
        self.assertEqual(
            "tenant/doc/a.txt",
            drill.parse_blob_uri("az://documents/tenant/doc/a.txt"),
        )
        for uri in (
            "https://example.invalid/documents/a.txt",
            "az://other/tenant/doc/a.txt",
            "az://documents/",
        ):
            with self.subTest(uri=uri):
                with self.assertRaises(drill.DrillError):
                    drill.parse_blob_uri(uri)

    def test_compare_blob_manifests_accepts_matching_restore(self) -> None:
        expected = self.manifest()
        actual = copy.deepcopy(expected)
        actual[0]["file"] = "blobs/restored-00000.bin"
        drill.compare_blob_manifests(expected, actual)

    def test_compare_blob_manifests_rejects_missing_and_changed_blobs(self) -> None:
        expected = self.manifest()
        with self.assertRaises(drill.DrillError) as caught:
            drill.compare_blob_manifests(expected, [])
        self.assertIn(expected[0]["name"], str(caught.exception))
        changed = copy.deepcopy(expected)
        changed[0]["sha256"] = "0" * 64
        with self.assertRaises(drill.DrillError) as caught:
            drill.compare_blob_manifests(expected, changed)
        self.assertIn("sha256", str(caught.exception))

    def state(self):
        return {
            "version": 4,
            "terraform_version": "1.15.8",
            "serial": 3,
            "lineage": "lineage-1",
            "outputs": {},
            "resources": [
                {"address": "terraform_data.alpha", "type": "terraform_data"},
                {"address": "terraform_data.beta", "type": "terraform_data"},
            ],
        }

    def test_parse_tfstate_rejects_invalid_state(self) -> None:
        for raw in (b"not-json", b'{"version": 4}', b"null"):
            with self.subTest(raw=raw):
                with self.assertRaises(drill.DrillError):
                    drill.parse_tfstate(raw)
        parsed = drill.parse_tfstate(json.dumps(self.state()).encode())
        self.assertEqual(3, parsed["serial"])

    def test_pick_matching_version_selects_the_matching_backup(self) -> None:
        backup = json.dumps(self.state()).encode()
        expected_sha = hashlib.sha256(backup).hexdigest()
        version_id, data = drill.pick_matching_version(
            [("v2", b"corrupt"), ("v1", backup)], expected_sha
        )
        self.assertEqual("v1", version_id)
        self.assertEqual(backup, data)
        with self.assertRaises(drill.DrillError) as caught:
            drill.pick_matching_version([("v2", b"corrupt")], expected_sha)
        self.assertIn(expected_sha, str(caught.exception))

    def test_state_resource_addresses_supports_native_terraform_state_shape(
        self,
    ) -> None:
        state = self.state()
        state["resources"] = [
            {"type": "terraform_data", "name": "beta"},
            {"type": "terraform_data", "name": "alpha"},
        ]
        self.assertEqual(
            ["terraform_data.alpha", "terraform_data.beta"],
            drill.state_resource_addresses(state),
        )
        with self.assertRaises(drill.DrillError):
            drill.state_resource_addresses({"resources": [{"name": "orphan"}]})

    def test_recover_state_blob_version_uses_matching_prior_version(self) -> None:
        class FakeDownloader:
            def __init__(self, data: bytes) -> None:
                self._data = data

            def readall(self) -> bytes:
                return self._data

        class FakeBlobClient:
            def __init__(self, current: bytes, versions: dict) -> None:
                self.current = current
                self.versions = versions
                self.uploads = []

            def download_blob(self, version_id=None):
                if version_id is None:
                    return FakeDownloader(self.current)
                return FakeDownloader(self.versions[version_id])

            def upload_blob(
                self, data, overwrite=False, content_settings=None, metadata=None
            ) -> None:
                self.current = data
                self.uploads.append(data)

        class FakeContainerClient:
            def __init__(self, blob_client, items) -> None:
                self.blob_client = blob_client
                self.items = items

            def list_blobs(self, name_starts_with=None, include=None):
                if include != ["versions"]:
                    raise AssertionError(f"unexpected include {include!r}")
                return [SimpleNamespace(**item) for item in self.items]

            def get_blob_client(self, name: str):
                if name != "stratum/azure.tfstate":
                    raise AssertionError(f"unexpected blob name {name!r}")
                return self.blob_client

        backup = json.dumps(self.state()).encode()
        corrupt = b'{"corrupt": true}'
        blob_client = FakeBlobClient(corrupt, {"v1": b"older", "v2": backup})
        items = [
            {
                "name": "stratum/azure.tfstate",
                "version_id": "v3",
                "is_current_version": True,
            },
            {
                "name": "stratum/azure.tfstate",
                "version_id": "v2",
                "is_current_version": None,
            },
            {
                "name": "stratum/azure.tfstate",
                "version_id": "v1",
                "is_current_version": None,
            },
            {
                "name": "stratum/azure.tfstate-other",
                "version_id": "v0",
                "is_current_version": False,
            },
        ]
        client = FakeContainerClient(blob_client, items)
        expected_sha = hashlib.sha256(backup).hexdigest()
        result = drill.recover_state_blob_version(
            client, "stratum/azure.tfstate", expected_sha
        )
        self.assertEqual("v2", result["version_id"])
        self.assertEqual(backup, blob_client.current)
        self.assertEqual(2, result["versions_checked"])
        self.assertEqual(3, result["blob_versions"])
        self.assertEqual([backup], blob_client.uploads)

        bad_blob_client = FakeBlobClient(corrupt, {"v1": b"older", "v2": backup})
        with self.assertRaises(drill.DrillError):
            drill.recover_state_blob_version(
                FakeContainerClient(bad_blob_client, items),
                "stratum/azure.tfstate",
                "0" * 64,
            )
        self.assertEqual(corrupt, bad_blob_client.current)

    def test_verify_restored_state_requires_matching_lineage_and_resources(self) -> None:
        expected = self.state()
        raw = json.dumps(expected).encode()
        drill.verify_restored_state(expected, raw)
        changes = (
            ("serial", 4, "serial"),
            ("lineage", "lineage-2", "lineage"),
            (
                "resources",
                [{"address": "terraform_data.alpha", "type": "terraform_data"}],
                "resources",
            ),
        )
        for key, value, needle in changes:
            with self.subTest(key=key):
                changed = copy.deepcopy(expected)
                changed[key] = value
                with self.assertRaises(drill.DrillError) as caught:
                    drill.verify_restored_state(
                        expected, json.dumps(changed).encode()
                    )
                self.assertIn(needle, str(caught.exception))

    def test_fixture_documents_cover_all_states_and_consistent_blob_uris(self) -> None:
        documents = drill.fixture_documents()
        self.assertEqual(
            {"INDEXED", "PENDING", "PROCESSING", "FAILED"},
            {doc["status"] for doc in documents},
        )
        self.assertEqual(2, len({doc["tenant_id"] for doc in documents}))
        for doc in documents:
            expected_uri = (
                f"az://documents/{doc['tenant_id']}/{doc['id']}/{doc['filename']}"
            )
            self.assertEqual(expected_uri, doc["blob_uri"])
            self.assertEqual(
                hashlib.sha256(doc["content"]).hexdigest(), doc["content_sha256"]
            )
            self.assertEqual(len(doc["content"]), doc["byte_size"])


class DrillWiringTest(unittest.TestCase):
    def texts(self):
        return {
            "makefile": read(MAKEFILE),
            "ci": read(CI),
            "script": read(SCRIPT),
            "docs": read(DOCS),
            "readme": read(README),
            "runbook": read(RUNBOOK),
        }

    def test_current_repo_wiring_passes(self) -> None:
        self.assertEqual([], check_backup_restore.check_repo_texts(**self.texts()))

    def test_makefile_test_drill_target_is_required(self) -> None:
        texts = self.texts()
        texts["makefile"] = texts["makefile"].replace("test-drill:", "test-drill-old:")
        errors = check_backup_restore.check_repo_texts(**texts)
        self.assertTrue(any("test-drill" in error for error in errors), errors)

    def test_ci_drill_job_is_required(self) -> None:
        texts = self.texts()
        texts["ci"] = texts["ci"].replace("  drill:\n", "  drill-old:\n")
        errors = check_backup_restore.check_repo_texts(**texts)
        self.assertTrue(any("drill job" in error for error in errors), errors)

    def test_drill_script_must_keep_versioning_and_runbook_flags(self) -> None:
        texts = self.texts()
        texts["script"] = texts["script"].replace(
            '"isBlobVersioningEnabled": true', '"isBlobVersioningEnabled": false'
        )
        errors = check_backup_restore.check_repo_texts(**texts)
        self.assertTrue(any("versioning" in error for error in errors), errors)

    def test_docs_must_cover_all_three_components_and_link_runbook(self) -> None:
        texts = self.texts()
        texts["docs"] = texts["docs"].replace("Terraform state", "state")
        errors = check_backup_restore.check_repo_texts(**texts)
        self.assertTrue(any("Terraform state" in error for error in errors), errors)

    def test_guardrails_reject_disabled_commands_and_commented_flags(self) -> None:
        base = self.texts()
        make_recipe = (
            "\tuv run --project services/ai-worker python "
            "scripts/drill/backup_restore_drill.py $(DRILL_ARGS)"
        )
        disabled_make = base["makefile"].replace(
            make_recipe,
            "\t@true # uv run --project services/ai-worker python "
            "scripts/drill/backup_restore_drill.py $(DRILL_ARGS)",
        )
        self.assertNotEqual(base["makefile"], disabled_make)
        errors = check_backup_restore.check_repo_texts(
            **dict(base, makefile=disabled_make)
        )
        self.assertTrue(any("test-drill" in error for error in errors), errors)

        ci_run = '        run: make test-drill DRILL_ARGS="--report $DRILL_REPORT"'
        disabled_ci = base["ci"].replace(
            ci_run, "        # " + ci_run.strip()
        )
        self.assertNotEqual(base["ci"], disabled_ci)
        errors = check_backup_restore.check_repo_texts(
            **dict(base, ci=disabled_ci)
        )
        self.assertTrue(
            any("make test-drill" in error for error in errors), errors
        )

        dump_args = (
            'PG_DUMP_ARGS = ["pg_dump", "--format=custom", "--no-owner", "--no-acl"]'
        )
        commented_flags = base["script"].replace(
            dump_args,
            'PG_DUMP_ARGS = ["pg_dump", "--no-owner", "--no-acl"]  # --format=custom',
        )
        self.assertNotEqual(base["script"], commented_flags)
        errors = check_backup_restore.check_repo_texts(
            **dict(base, script=commented_flags)
        )
        self.assertTrue(any("PG_DUMP_ARGS" in error for error in errors), errors)


class DrillRunTest(unittest.TestCase):
    def test_run_drill_cleans_up_containers_and_temp_files_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as parent:
            work = Path(parent) / "work"
            work.mkdir()
            removed = []

            def fake_postgres(tmp, docker, containers, run_id, migrate_bin, log):
                containers.append("stratum-drill-test-pg")
                raise drill.DrillError("injected postgres failure")

            with mock.patch.object(drill.shutil, "which", return_value="/fake/terraform"), \
                mock.patch.object(drill.tempfile, "mkdtemp", return_value=str(work)), \
                mock.patch.object(drill, "build_migrate_binary", return_value=Path("/bin/true")), \
                mock.patch.object(
                    drill.Docker,
                    "remove",
                    side_effect=lambda name: removed.append(name),
                ), \
                mock.patch.object(drill, "run_postgres_drill", side_effect=fake_postgres):
                with self.assertRaises(drill.DrillError) as caught:
                    drill.run_drill(log=lambda _: None)
            self.assertIn("injected postgres failure", str(caught.exception))
            self.assertEqual(["stratum-drill-test-pg"], removed)
            self.assertFalse(work.exists())

    def test_run_drill_keep_skips_cleanup_and_returns_phase_results(self) -> None:
        with tempfile.TemporaryDirectory() as parent:
            work = Path(parent) / "work"
            work.mkdir()
            logs = []

            def remove(name):
                raise AssertionError(f"unexpected cleanup of {name}")

            with mock.patch.object(drill.shutil, "which", return_value="/fake/terraform"), \
                mock.patch.object(drill.tempfile, "mkdtemp", return_value=str(work)), \
                mock.patch.object(drill, "build_migrate_binary", return_value=Path("/bin/true")), \
                mock.patch.object(drill.Docker, "remove", side_effect=remove), \
                mock.patch.object(
                    drill, "run_postgres_drill", return_value=({"ok": 1}, "pg")
                ), \
                mock.patch.object(drill, "run_blob_drill", return_value={"ok": 2}), \
                mock.patch.object(
                    drill, "run_state_drill", return_value={"ok": 3}
                ):
                result = drill.run_drill(keep=True, log=logs.append)
            self.assertEqual(
                {"postgres": {"ok": 1}, "blob": {"ok": 2}, "terraform_state": {"ok": 3}},
                result,
            )
            self.assertTrue(work.exists())
            self.assertTrue(any("Kept temporary files" in line for line in logs), logs)

    def test_main_writes_report_and_returns_one_on_drill_error(self) -> None:
        result = {"postgres": {"documents": 5}}
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "nested" / "report.json"
            output = io.StringIO()
            with mock.patch.object(
                drill, "run_drill", return_value=result
            ), contextlib.redirect_stdout(output):
                rc = drill.main(["--report", str(report)])
            self.assertEqual(0, rc)
            self.assertEqual(result, json.loads(report.read_text()))
            self.assertIn("drill passed", output.getvalue())

            errors = io.StringIO()
            with mock.patch.object(
                drill, "run_drill", side_effect=drill.DrillError("boom")
            ), contextlib.redirect_stderr(errors):
                rc = drill.main([])
            self.assertEqual(1, rc)
            self.assertIn("boom", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
