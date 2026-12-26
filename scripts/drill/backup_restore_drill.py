#!/usr/bin/env python3
"""Automated backup and restore drill for Stratum.

The drill proves three recovery paths with throwaway local infrastructure:

1. PostgreSQL: migrate a source pgvector/pgvector:pg17 container, seed a
   fixture, run the runbook section 4.1 pg_dump flags, restore with the
   runbook pg_restore flags into a fresh container, then compare data,
   schema, indexes, triggers, telemetry pointers and search behavior.
2. Blob: upload fixture blobs to a source Azurite container, write a backup
   manifest plus files, delete every source blob, restore into a fresh
   container, then cross-check every restored database document against its
   restored blob bytes and content SHA-256.
3. Terraform state: apply a built-in terraform_data fixture, back up the
   state with `terraform state pull`, upload it to a versioned Azurite tfstate
   container, overwrite the current blob with a corrupt state, restore the
   prior version that matches the backup hash, and prove `terraform state
   list` and `terraform plan -detailed-exitcode -refresh=false` accept it.

It needs Docker, Go, the worker uv environment (for azure-storage-blob) and
Terraform. It never reads Azure credentials or changes live resources.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parents[2]
INGEST_API_DIR = REPO_ROOT / "services" / "ingest-api"
MIGRATIONS_DIR = REPO_ROOT / "migrations"

PG_IMAGE = "pgvector/pgvector:pg17"
AZURITE_IMAGE = "mcr.microsoft.com/azure-storage/azurite:3.38.0"
AZURITE_ACCOUNT = "devstoreaccount1"
# Public Azurite development key. It grants access only to local test data.
AZURITE_KEY = (
    "Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw=="
)
AZURITE_VERSIONING_CONFIG = '{"isBlobVersioningEnabled": true}'
AZURITE_COMMAND = [
    "azurite",
    "--blobHost",
    "0.0.0.0",
    "--blobPort",
    "10000",
    "--queueHost",
    "0.0.0.0",
    "--tableHost",
    "0.0.0.0",
    "--location",
    "/data",
    "--skipApiVersionCheck",
]

STATE_CONTAINER = "tfstate"
STATE_BLOB_NAME = "stratum/azure.tfstate"
BLOB_CONTAINER = "documents"

PG_DUMP_ARGS = ["pg_dump", "--format=custom", "--no-owner", "--no-acl"]
PG_RESTORE_ARGS = ["pg_restore", "--no-owner", "--no-acl"]
PG_INTERNAL_URL = (
    "postgresql://stratum:stratum@127.0.0.1:5432/stratum?sslmode=disable"
)
DUMP_CONTAINER_PATH = "/tmp/stratum-before-private.dump"

ACME_TENANT = "11111111-1111-1111-1111-111111111111"
GLOBEX_TENANT = "22222222-2222-2222-2222-222222222222"
ACME_INDEXED_DOC = "aaaaaaaa-0000-4000-8000-000000000001"
ACME_PENDING_DOC = "aaaaaaaa-0000-4000-8000-000000000002"
ACME_PROCESSING_DOC = "aaaaaaaa-0000-4000-8000-000000000003"
ACME_FAILED_DOC = "aaaaaaaa-0000-4000-8000-000000000004"
GLOBEX_INDEXED_DOC = "bbbbbbbb-0000-4000-8000-000000000001"

ORPHAN_BLOB_KEY = "orphan/crash-leftover.bin"

TABLES: Tuple[str, ...] = (
    "tenants",
    "tenant_api_keys",
    "documents",
    "document_chunks",
    "outbox_events",
    "tenant_rate_limit_state",
    "tenant_ai_spend",
)

TABLE_ORDER: Dict[str, str] = {
    "tenants": "id",
    "tenant_api_keys": "key_hash",
    "documents": "id",
    "document_chunks": "id",
    "outbox_events": "id",
    "tenant_rate_limit_state": "tenant_id",
    "tenant_ai_spend": "tenant_id, period_start",
}


class DrillError(RuntimeError):
    """A drill check failed or the drill could not complete."""


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fixture_document(
    *,
    tenant_id: str,
    doc_id: str,
    idempotency_key: str,
    filename: str,
    content_type: str,
    content: bytes,
    status: str,
    error_code: Optional[str] = None,
    processing_started_at: Optional[str] = None,
    extracted_meta: Optional[Dict[str, Any]] = None,
    created_at: str = "2026-12-01T10:00:00+00:00",
    updated_at: str = "2026-12-01T10:05:00+00:00",
) -> Dict[str, Any]:
    return {
        "id": doc_id,
        "tenant_id": tenant_id,
        "idempotency_key": idempotency_key,
        "filename": filename,
        "content_type": content_type,
        "content": content,
        "byte_size": len(content),
        "content_sha256": sha256_hex(content),
        "blob_uri": f"az://{BLOB_CONTAINER}/{tenant_id}/{doc_id}/{filename}",
        "status": status,
        "error_code": error_code,
        "processing_started_at": processing_started_at,
        "extracted_meta": extracted_meta or {},
        "created_at": created_at,
        "updated_at": updated_at,
        "metadata": {"drill": "source", "tenant": tenant_id},
    }


def fixture_documents() -> List[Dict[str, Any]]:
    """Return the deterministic database and Blob fixture rows."""
    return [
        _fixture_document(
            tenant_id=ACME_TENANT,
            doc_id=ACME_INDEXED_DOC,
            idempotency_key="drill-acme-indexed",
            filename="invoice.txt",
            content_type="text/plain",
            content=(
                b"Invoice total forty two euros. Order shipped from Berlin on Monday. "
                b"Reference DRILL-ACME-1.\n"
            ),
            status="INDEXED",
            extracted_meta={"language": "en", "pages": 1, "source": "drill"},
            created_at="2026-12-01T10:00:00+00:00",
            updated_at="2026-12-01T10:05:00+00:00",
        ),
        _fixture_document(
            tenant_id=ACME_TENANT,
            doc_id=ACME_PENDING_DOC,
            idempotency_key="drill-acme-pending",
            filename="pending.md",
            content_type="text/markdown",
            content=b"# Pending upload\nReference DRILL-ACME-2.\n",
            status="PENDING",
            created_at="2026-12-02T10:00:00+00:00",
            updated_at="2026-12-02T10:00:00+00:00",
        ),
        _fixture_document(
            tenant_id=ACME_TENANT,
            doc_id=ACME_PROCESSING_DOC,
            idempotency_key="drill-acme-processing",
            filename="processing.txt",
            content_type="text/plain",
            content=b"Processing upload DRILL-ACME-3.\n",
            status="PROCESSING",
            processing_started_at="2026-12-22T05:00:00+00:00",
            extracted_meta={"drill": True},
            created_at="2026-12-03T10:00:00+00:00",
            updated_at="2026-12-03T10:01:00+00:00",
        ),
        _fixture_document(
            tenant_id=ACME_TENANT,
            doc_id=ACME_FAILED_DOC,
            idempotency_key="drill-acme-failed",
            filename="broken.pdf",
            content_type="application/pdf",
            content=b"%PDF-1.4 broken\n",
            status="FAILED",
            error_code="pdf_parse_failed",
            created_at="2026-12-04T10:00:00+00:00",
            updated_at="2026-12-04T10:02:00+00:00",
        ),
        _fixture_document(
            tenant_id=GLOBEX_TENANT,
            doc_id=GLOBEX_INDEXED_DOC,
            idempotency_key="drill-globex-indexed",
            filename="globex.txt",
            content_type="text/plain",
            content=(
                b"Globex invoice ninety nine euros. Reference DRILL-GLOBEX-1.\n"
            ),
            status="INDEXED",
            extracted_meta={"language": "en"},
            created_at="2026-12-05T10:00:00+00:00",
            updated_at="2026-12-05T10:05:00+00:00",
        ),
    ]


def fixture_orphan_blob() -> Dict[str, Any]:
    content = b"Orphan blob retained by the backup manifest.\n"
    return {
        "key": ORPHAN_BLOB_KEY,
        "content_type": "application/octet-stream",
        "content": content,
        "size": len(content),
        "sha256": sha256_hex(content),
        "metadata": {"orphan": "true"},
    }


def _sql_string(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _halfvec_sql(axis: int) -> str:
    values = ["0"] * 1536
    values[axis] = "1"
    return "[" + ",".join(values) + "]"


def fixture_sql() -> str:
    """Build the deterministic SQL fixture inserted after migrations."""
    documents = fixture_documents()
    lines: List[str] = ["BEGIN;"]
    lines.append(
        "INSERT INTO tenants (id, slug, created_at) VALUES "
        f"({_sql_string(ACME_TENANT)}, 'acme', '2026-12-01T09:00:00+00:00'), "
        f"({_sql_string(GLOBEX_TENANT)}, 'globex', '2026-12-01T09:00:00+00:00');"
    )
    for tenant_id, key in (
        (ACME_TENANT, "drill-key-acme"),
        (GLOBEX_TENANT, "drill-key-globex"),
    ):
        key_hash = sha256_hex(key.encode("utf-8"))
        lines.append(
            "INSERT INTO tenant_api_keys (key_hash, tenant_id, created_at) VALUES "
            f"({_sql_string(key_hash)}, {_sql_string(tenant_id)}, "
            "'2026-12-01T09:05:00+00:00');"
        )
    for doc in documents:
        error_code = (
            "NULL" if doc["error_code"] is None else _sql_string(doc["error_code"])
        )
        processing_started = (
            "NULL"
            if doc["processing_started_at"] is None
            else _sql_string(doc["processing_started_at"])
        )
        meta = json.dumps(doc["extracted_meta"], sort_keys=True)
        lines.append(
            "INSERT INTO documents (id, tenant_id, idempotency_key, filename, "
            "content_type, byte_size, content_sha256, blob_uri, status, "
            "error_code, processing_started_at, extracted_meta, created_at, "
            "updated_at) VALUES ("
            f"{_sql_string(doc['id'])}, {_sql_string(doc['tenant_id'])}, "
            f"{_sql_string(doc['idempotency_key'])}, {_sql_string(doc['filename'])}, "
            f"{_sql_string(doc['content_type'])}, {doc['byte_size']}, "
            f"{_sql_string(doc['content_sha256'])}, {_sql_string(doc['blob_uri'])}, "
            f"{_sql_string(doc['status'])}, {error_code}, {processing_started}, "
            f"{_sql_string(meta)}::jsonb, {_sql_string(doc['created_at'])}, "
            f"{_sql_string(doc['updated_at'])});"
        )
    chunks = [
        (
            ACME_TENANT,
            ACME_INDEXED_DOC,
            0,
            "Invoice total forty two euros. Order shipped from Berlin on Monday.",
            0,
            {"amounts": ["forty two euros"], "locations": ["Berlin"]},
        ),
        (
            ACME_TENANT,
            ACME_INDEXED_DOC,
            1,
            "Second chunk for the same invoice with a delivery note.",
            1,
            {},
        ),
        (
            GLOBEX_TENANT,
            GLOBEX_INDEXED_DOC,
            0,
            "Globex invoice ninety nine euros.",
            2,
            {"amounts": ["ninety nine euros"]},
        ),
    ]
    for tenant_id, doc_id, chunk_index, content, axis, entities in chunks:
        meta = json.dumps(entities, sort_keys=True)
        lines.append(
            "INSERT INTO document_chunks (tenant_id, document_id, chunk_index, "
            "content, embedding, entities) VALUES ("
            f"{_sql_string(tenant_id)}, {_sql_string(doc_id)}, {chunk_index}, "
            f"{_sql_string(content)}, "
            f"({_sql_string(_halfvec_sql(axis))})::halfvec(1536), "
            f"{_sql_string(meta)}::jsonb);"
        )
    payload_uploaded = {
        "tenant_id": ACME_TENANT,
        "document_id": ACME_PENDING_DOC,
        "blob_uri": f"az://{BLOB_CONTAINER}/{ACME_TENANT}/{ACME_PENDING_DOC}/pending.md",
    }
    payload_indexed = {
        "tenant_id": ACME_TENANT,
        "document_id": ACME_INDEXED_DOC,
        "chunk_count": 2,
    }
    lines.append(
        "INSERT INTO outbox_events (id, tenant_id, event_type, correlation_id, "
        "trace_parent, payload, created_at, published_at) VALUES "
        "('cccccccc-0000-4000-8000-000000000001', "
        f"{_sql_string(ACME_TENANT)}, 'document.uploaded.v1', 'corr-drill-1', "
        f"'00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01', "
        f"{_sql_string(json.dumps(payload_uploaded, sort_keys=True))}::jsonb, "
        "'2026-12-01T10:00:01+00:00', NULL), "
        "('cccccccc-0000-4000-8000-000000000002', "
        f"{_sql_string(ACME_TENANT)}, 'document.indexed.v1', 'corr-drill-2', "
        "''::text, "
        f"{_sql_string(json.dumps(payload_indexed, sort_keys=True))}::jsonb, "
        "'2026-12-01T10:05:01+00:00', '2026-12-01T10:05:02+00:00');"
    )
    lines.append(
        "INSERT INTO tenant_rate_limit_state (tenant_id, window_start, "
        "request_count, updated_at) VALUES "
        f"({_sql_string(ACME_TENANT)}, '2026-12-22T05:00:00+00:00', 7, "
        "'2026-12-22T05:00:10+00:00');"
    )
    lines.append(
        "INSERT INTO tenant_ai_spend (tenant_id, period_start, "
        "spent_microdollars, updated_at) VALUES "
        f"({_sql_string(ACME_TENANT)}, '2026-12-01', 125000, "
        "'2026-12-22T05:00:00+00:00'), "
        f"({_sql_string(GLOBEX_TENANT)}, '2026-12-01', 0, "
        "'2026-12-22T05:00:00+00:00');"
    )
    lines.append("COMMIT;")
    return "\n".join(lines) + "\n"


def snapshot_sql() -> str:
    rows = ", ".join(
        f"{_sql_string(table)}, (SELECT count(*) FROM {table})" for table in TABLES
    )
    digests = ", ".join(
        f"{_sql_string(table)}, (SELECT md5(coalesce(string_agg(t::text, "
        f"E'\\n' ORDER BY {TABLE_ORDER[table]}), '')) FROM {table} t)"
        for table in TABLES
    )
    return f"""
SELECT json_build_object(
  'rows', json_build_object({rows}),
  'digests', json_build_object({digests}),
  'schema_versions', (
    SELECT coalesce(json_agg(version ORDER BY version), '[]'::json)
    FROM schema_migrations
  ),
  'indexes', (
    SELECT coalesce(json_agg(indexname ORDER BY indexname), '[]'::json)
    FROM pg_indexes WHERE schemaname = 'public'
  ),
  'triggers', (
    SELECT coalesce(json_agg(tgname ORDER BY tgname), '[]'::json)
    FROM pg_trigger WHERE NOT tgisinternal
  ),
  'extensions', (
    SELECT coalesce(json_object_agg(extname, extversion), '{{}}'::json)
    FROM pg_extension
  ),
  'chunk_sequence', (SELECT last_value FROM document_chunks_id_seq)
)
"""


def parse_snapshot(raw: str) -> Dict[str, Any]:
    try:
        snapshot = json.loads(raw.strip())
    except json.JSONDecodeError as exc:
        raise DrillError(f"PostgreSQL snapshot is not valid JSON: {exc}") from exc
    for key in (
        "rows",
        "digests",
        "schema_versions",
        "indexes",
        "triggers",
        "extensions",
        "chunk_sequence",
    ):
        if key not in snapshot:
            raise DrillError(f"PostgreSQL snapshot is missing {key}")
    return snapshot


def compare_snapshots(expected: Dict[str, Any], actual: Dict[str, Any]) -> None:
    failures: List[str] = []

    for table in TABLES:
        exp_count = expected.get("rows", {}).get(table)
        act_count = actual.get("rows", {}).get(table)
        if exp_count != act_count:
            failures.append(
                f"row count for {table}: expected {exp_count}, got {act_count}"
            )
        exp_digest = expected.get("digests", {}).get(table)
        act_digest = actual.get("digests", {}).get(table)
        if exp_digest != act_digest:
            failures.append(
                f"digest for {table}: expected {exp_digest}, got {act_digest}"
            )

    for key, label in (
        ("schema_versions", "schema versions"),
        ("indexes", "indexes"),
        ("triggers", "triggers"),
        ("extensions", "extensions"),
        ("chunk_sequence", "chunk sequence"),
    ):
        if expected.get(key) != actual.get(key):
            failures.append(
                f"{label}: expected {expected.get(key)!r}, got {actual.get(key)!r}"
            )
    if failures:
        raise DrillError(
            "restored PostgreSQL snapshot differs from source: "
            + "; ".join(failures)
        )


def parse_blob_uri(uri: str) -> str:
    prefix = "az://"
    if not uri.startswith(prefix):
        raise DrillError(f"invalid blob URI {uri!r}: missing az:// prefix")
    container, separator, key = uri[len(prefix) :].partition("/")
    if not separator or container != BLOB_CONTAINER or not key:
        raise DrillError(
            f"invalid blob URI {uri!r}: expected az://{BLOB_CONTAINER}/<key>"
        )
    return key


def verify_document_blobs(
    documents: Iterable[Dict[str, Any]], blobs_by_name: Dict[str, bytes]
) -> None:
    failures: List[str] = []
    documents = list(documents)
    if not documents:
        failures.append("restored database returned no documents")
    for doc in documents:
        doc_id = doc.get("id", "<unknown>")
        try:
            key = parse_blob_uri(doc["blob_uri"])
        except (DrillError, KeyError) as exc:
            failures.append(f"document {doc_id}: {exc}")
            continue
        if key not in blobs_by_name:
            failures.append(
                f"blob {key} for document {doc_id} is missing after restore"
            )
            continue
        data = blobs_by_name[key]
        if len(data) != doc.get("byte_size"):
            failures.append(
                f"blob {key} byte_size differs: database {doc.get('byte_size')}, "
                f"blob {len(data)}"
            )
        if sha256_hex(data) != doc.get("content_sha256"):
            failures.append(
                f"blob {key} sha256 differs from database content_sha256"
            )
    if failures:
        raise DrillError(
            "restored database and Blob contents are inconsistent: "
            + "; ".join(failures)
        )


def compare_blob_manifests(
    expected: Sequence[Dict[str, Any]], actual: Sequence[Dict[str, Any]]
) -> None:
    expected_by_name = {entry["name"]: entry for entry in expected}
    actual_by_name = {entry["name"]: entry for entry in actual}
    failures: List[str] = []
    for name in sorted(set(expected_by_name) - set(actual_by_name)):
        failures.append(f"blob {name} is missing after restore")
    for name in sorted(set(actual_by_name) - set(expected_by_name)):
        failures.append(f"unexpected blob {name} exists after restore")
    for name in sorted(set(expected_by_name) & set(actual_by_name)):
        exp = expected_by_name[name]
        act = actual_by_name[name]
        for field in ("size", "sha256", "content_type", "metadata"):
            if exp.get(field) != act.get(field):
                failures.append(
                    f"blob {name} {field} differs: expected {exp.get(field)!r}, "
                    f"got {act.get(field)!r}"
                )
    if failures:
        raise DrillError("Blob restore mismatch: " + "; ".join(failures))


def verify_backup_manifest(entries: Sequence[Dict[str, Any]], backup_dir: Path) -> None:
    failures: List[str] = []
    for entry in entries:
        relative = entry.get("file")
        if not relative:
            failures.append(f"backup manifest entry {entry.get('name')} has no file")
            continue
        relative_path = Path(relative)
        if relative_path.is_absolute() or ".." in relative_path.parts:
            failures.append(
                f"backup manifest entry {entry.get('name')} has unsafe file path {relative!r}"
            )
            continue
        path = Path(backup_dir) / relative_path
        if not path.is_file():
            failures.append(f"backup file {relative} for {entry.get('name')} is missing")
            continue
        data = path.read_bytes()
        if len(data) != entry.get("size"):
            failures.append(
                f"backup file {relative} size differs for {entry.get('name')}"
            )
        if sha256_hex(data) != entry.get("sha256"):
            failures.append(
                f"backup file {relative} sha256 differs for {entry.get('name')}"
            )
    if failures:
        raise DrillError("Blob backup validation failed: " + "; ".join(failures))


def parse_tfstate(raw: bytes) -> Dict[str, Any]:
    try:
        state = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DrillError(f"invalid Terraform state JSON: {exc}") from exc
    if not isinstance(state, dict):
        raise DrillError("invalid Terraform state: root is not a JSON object")
    for key in ("version", "serial", "lineage", "resources"):
        if key not in state:
            raise DrillError(f"invalid Terraform state: missing {key}")
    if not isinstance(state["version"], int) or isinstance(state["version"], bool):
        raise DrillError("invalid Terraform state: version has wrong type")
    if not isinstance(state["serial"], int) or isinstance(state["serial"], bool):
        raise DrillError("invalid Terraform state: serial has wrong type")
    if not isinstance(state["lineage"], str) or not state["lineage"]:
        raise DrillError("invalid Terraform state: lineage has wrong type")
    if not isinstance(state["resources"], list):
        raise DrillError("invalid Terraform state: resources has wrong type")
    return state


def pick_matching_version(
    candidates: Iterable[Tuple[str, bytes]], expected_sha256: str
) -> Tuple[str, bytes]:
    seen: List[str] = []
    for version_id, data in candidates:
        seen.append(version_id)
        if sha256_hex(data) == expected_sha256:
            return version_id, data
    raise DrillError(
        "no prior blob version matches backup sha256 "
        f"{expected_sha256}; checked versions {seen}"
    )


def state_resource_addresses(state: Dict[str, Any]) -> List[str]:
    addresses: List[str] = []
    for resource in state["resources"]:
        if "address" in resource:
            addresses.append(resource["address"])
        elif "type" in resource and "name" in resource:
            addresses.append(f"{resource['type']}.{resource['name']}")
        else:
            raise DrillError(
                f"Terraform state resource has no address: {resource!r}"
            )
    return sorted(addresses)


def verify_restored_state(expected: Dict[str, Any], raw: bytes) -> Dict[str, Any]:
    restored = parse_tfstate(raw)
    failures: List[str] = []
    if restored["serial"] != expected["serial"]:
        failures.append(
            f"serial: expected {expected['serial']}, got {restored['serial']}"
        )
    if restored["lineage"] != expected["lineage"]:
        failures.append("lineage differs from backup")
    if restored["resources"] != expected["resources"]:
        failures.append(
            f"resources: expected {len(expected['resources'])}, "
            f"got {len(restored['resources'])}"
        )
    if failures:
        raise DrillError(
            "restored Terraform state differs from backup: " + "; ".join(failures)
        )
    return restored


# ---------------------------------------------------------------------------
# Command and container helpers


class Docker:
    def _run(
        self,
        args: Sequence[str],
        *,
        input_text: Optional[str] = None,
        timeout: int = 180,
        check: bool = True,
    ) -> subprocess.CompletedProcess:
        try:
            proc = subprocess.run(
                ["docker"] + list(args),
                input=input_text,
                text=True,
                capture_output=True,
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            raise DrillError("docker CLI is not available in PATH") from exc
        except subprocess.TimeoutExpired as exc:
            raise DrillError(f"docker {' '.join(args[:2])} timed out after {timeout}s") from exc
        if check and proc.returncode != 0:
            raise DrillError(
                f"docker command failed (exit {proc.returncode}): "
                f"{' '.join(args[:4])}\nstdout: {proc.stdout.strip()}\n"
                f"stderr: {proc.stderr.strip()}"
            )
        return proc

    def run(self, args: Sequence[str], timeout: int = 180) -> str:
        return self._run(["run", "-d"] + list(args), timeout=timeout).stdout.strip()

    def exec(
        self,
        container: str,
        cmd: Sequence[str],
        *,
        input_text: Optional[str] = None,
        timeout: int = 180,
        env: Optional[Dict[str, str]] = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess:
        args: List[str] = ["exec"]
        if input_text is not None:
            args.append("-i")
        for key, value in (env or {}).items():
            args.extend(["-e", f"{key}={value}"])
        args.append(container)
        args.extend(cmd)
        return self._run(args, input_text=input_text, timeout=timeout, check=check)

    def cp_from(self, container: str, container_path: str, host_path: Path) -> None:
        self._run(["cp", f"{container}:{container_path}", str(host_path)])

    def cp_to(self, host_path: Path, container: str, container_path: str) -> None:
        self._run(["cp", str(host_path), f"{container}:{container_path}"])

    def logs(self, container: str) -> str:
        proc = self._run(["logs", "--tail", "40", container], check=False)
        return (proc.stdout + proc.stderr).strip()

    def remove(self, container: str) -> None:
        self._run(["rm", "-f", container], check=False, timeout=60)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for(
    description: str,
    predicate: Callable[[], bool],
    timeout: int = 60,
    interval: float = 1.0,
) -> None:
    deadline = time.monotonic() + timeout
    last_error: Optional[Exception] = None
    while time.monotonic() < deadline:
        try:
            if predicate():
                return
        except Exception as exc:  # readiness probes surface transport errors
            last_error = exc
        time.sleep(interval)
    suffix = f": {last_error}" if last_error else ""
    raise DrillError(f"timed out after {timeout}s waiting for {description}{suffix}")


def start_postgres(
    docker: Docker,
    containers: List[str],
    run_id: str,
    label: str,
    port: int,
) -> str:
    name = f"stratum-drill-{run_id}-{label}"
    docker.run(
        [
            "--name",
            name,
            "-e",
            "POSTGRES_USER=stratum",
            "-e",
            "POSTGRES_PASSWORD=stratum",
            "-e",
            "POSTGRES_DB=stratum",
            "-p",
            f"127.0.0.1:{port}:5432",
            PG_IMAGE,
        ]
    )
    containers.append(name)

    def ready() -> bool:
        proc = docker.exec(
            name,
            ["pg_isready", "-U", "stratum", "-d", "stratum"],
            check=False,
            timeout=15,
        )
        return proc.returncode == 0

    try:
        wait_for(f"PostgreSQL container {name}", ready, timeout=90)
    except DrillError as exc:
        raise DrillError(f"{exc}\ncontainer logs:\n{docker.logs(name)}") from exc
    return name


def azurite_connection_string(port: int) -> str:
    return (
        "DefaultEndpointsProtocol=http;"
        f"AccountName={AZURITE_ACCOUNT};"
        f"AccountKey={AZURITE_KEY};"
        f"BlobEndpoint=http://127.0.0.1:{port}/{AZURITE_ACCOUNT};"
    )


def blob_service_client(port: int) -> Any:
    try:
        from azure.storage.blob import BlobServiceClient
    except ImportError as exc:
        raise DrillError(
            "azure-storage-blob is required; run through `make test-drill` "
            "(it uses the services/ai-worker uv environment)"
        ) from exc
    return BlobServiceClient.from_connection_string(azurite_connection_string(port))


def start_azurite(
    docker: Docker,
    containers: List[str],
    run_id: str,
    label: str,
    port: int,
    *,
    versioning: bool,
) -> str:
    name = f"stratum-drill-{run_id}-{label}"
    command = list(AZURITE_COMMAND)
    if versioning:
        command.extend(["--accountConfigAsJson", AZURITE_VERSIONING_CONFIG])
    docker.run(
        [
            "--name",
            name,
            "-p",
            f"127.0.0.1:{port}:10000",
            AZURITE_IMAGE,
        ]
        + command
    )
    containers.append(name)

    def ready() -> bool:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2)
            return True
        except urllib.error.HTTPError:
            return True

    try:
        wait_for(f"Azurite container {name}", ready, timeout=60)
    except DrillError as exc:
        raise DrillError(f"{exc}\ncontainer logs:\n{docker.logs(name)}") from exc
    return name


def _content_settings(content_type: str) -> Any:
    """Return Azure ContentSettings, with a test-only fallback when the SDK is absent."""
    try:
        from azure.storage.blob import ContentSettings
    except ImportError:
        return {"content_type": content_type}
    return ContentSettings(content_type=content_type)


def create_container_client(port: int, container_name: str) -> Any:
    service = blob_service_client(port)
    try:
        service.create_container(container_name)
    except Exception as exc:  # Azure SDK raises ResourceExistsError subclasses
        if "ContainerAlreadyExists" not in str(exc):
            raise DrillError(
                f"could not create Azurite container {container_name!r}: {exc}"
            ) from exc
    return service.get_container_client(container_name)


def collect_container(
    container_client: Any, backup_dir: Optional[Path] = None
) -> Tuple[List[Dict[str, Any]], Dict[str, bytes]]:
    entries: List[Dict[str, Any]] = []
    data_by_name: Dict[str, bytes] = {}
    blobs_dir: Optional[Path] = None
    if backup_dir is not None:
        blobs_dir = Path(backup_dir) / "blobs"
        blobs_dir.mkdir(parents=True, exist_ok=True)
    names = sorted(item.name for item in container_client.list_blobs())
    for index, name in enumerate(names):
        blob_client = container_client.get_blob_client(name)
        data = blob_client.download_blob().readall()
        props = blob_client.get_blob_properties()
        content_type = None
        if props.content_settings is not None:
            content_type = props.content_settings.content_type
        entry: Dict[str, Any] = {
            "name": name,
            "size": len(data),
            "sha256": sha256_hex(data),
            "content_type": content_type or "application/octet-stream",
            "metadata": dict(props.metadata or {}),
        }
        if blobs_dir is not None:
            filename = f"{index:05d}.bin"
            (blobs_dir / filename).write_bytes(data)
            entry["file"] = f"blobs/{filename}"
        entries.append(entry)
        data_by_name[name] = data
    return entries, data_by_name


def backup_blobs(container_client: Any, backup_dir: Path) -> List[Dict[str, Any]]:
    entries, _ = collect_container(container_client, backup_dir)
    manifest_path = Path(backup_dir) / "manifest.json"
    manifest_path.write_text(
        json.dumps({"version": 1, "blobs": entries}, indent=2, sort_keys=True) + "\n"
    )
    verify_backup_manifest(entries, backup_dir)
    return entries


def load_backup_manifest(backup_dir: Path) -> List[Dict[str, Any]]:
    manifest_path = Path(backup_dir) / "manifest.json"
    try:
        payload = json.loads(manifest_path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise DrillError(f"could not read Blob backup manifest: {exc}") from exc
    entries = payload.get("blobs") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        raise DrillError("Blob backup manifest has no blobs list")
    return entries


def restore_blobs(
    container_client: Any, backup_dir: Path
) -> Tuple[List[Dict[str, Any]], Dict[str, bytes]]:
    entries = load_backup_manifest(backup_dir)
    verify_backup_manifest(entries, backup_dir)
    for entry in entries:
        data = (Path(backup_dir) / entry["file"]).read_bytes()
        container_client.get_blob_client(entry["name"]).upload_blob(
            data,
            overwrite=False,
            content_settings=_content_settings(entry["content_type"]),
            metadata=entry["metadata"] or None,
        )
    return collect_container(container_client)


def delete_all_blobs(container_client: Any) -> None:
    names = [item.name for item in container_client.list_blobs()]
    for name in names:
        container_client.get_blob_client(name).delete_blob()
    remaining = [item.name for item in container_client.list_blobs()]
    if remaining:
        raise DrillError(f"source Blob container still has blobs: {remaining}")


def recover_state_blob_version(
    container_client: Any, blob_name: str, expected_sha256: str
) -> Dict[str, Any]:
    items = list(
        container_client.list_blobs(name_starts_with=blob_name, include=["versions"])
    )
    prior = [
        item
        for item in items
        if item.name == blob_name and not item.is_current_version
    ]
    prior.sort(key=lambda item: item.version_id or "", reverse=True)
    blob_client = container_client.get_blob_client(blob_name)
    candidates = [
        (
            item.version_id,
            blob_client.download_blob(version_id=item.version_id).readall(),
        )
        for item in prior
    ]
    version_id, data = pick_matching_version(candidates, expected_sha256)
    blob_client.upload_blob(
        data,
        overwrite=True,
        content_settings=_content_settings("application/json"),
    )
    current = blob_client.download_blob().readall()
    if sha256_hex(current) != expected_sha256:
        raise DrillError(
            f"restored current blob {blob_name} does not match backup sha256"
        )
    versions_after = list(
        container_client.list_blobs(name_starts_with=blob_name, include=["versions"])
    )
    return {
        "version_id": version_id,
        "data": data,
        "versions_checked": len(candidates),
        "blob_versions": len(
            [item for item in versions_after if item.name == blob_name]
        ),
    }


def build_migrate_binary(tmp: Path, go_bin: str = "go") -> Path:
    binary = tmp / "migrate"
    try:
        proc = subprocess.run(
            [go_bin, "build", "-o", str(binary), "./cmd/migrate"],
            cwd=str(INGEST_API_DIR),
            text=True,
            capture_output=True,
            timeout=240,
        )
    except FileNotFoundError as exc:
        raise DrillError("go CLI is required to build ./cmd/migrate") from exc
    except subprocess.TimeoutExpired as exc:
        raise DrillError("go build ./cmd/migrate timed out") from exc
    if proc.returncode != 0:
        raise DrillError(
            f"go build ./cmd/migrate failed (exit {proc.returncode}):\n"
            f"{proc.stdout}\n{proc.stderr}"
        )
    return binary


def run_migrate(migrate_bin: Path, database_url: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["DATABASE_URL"] = database_url
    env["MIGRATIONS_DIR"] = str(MIGRATIONS_DIR)
    try:
        proc = subprocess.run(
            [str(migrate_bin), "-dir", str(MIGRATIONS_DIR)],
            env=env,
            text=True,
            capture_output=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        raise DrillError("migrate binary timed out") from exc
    if proc.returncode != 0:
        raise DrillError(
            f"migrate failed (exit {proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
        )
    return proc


def psql_raw(docker: Docker, container: str, sql: str) -> str:
    proc = docker.exec(
        container,
        [
            "psql",
            "-X",
            "-q",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "stratum",
            "-d",
            "stratum",
            "-tA",
            "-c",
            sql,
        ],
        env={"PGTZ": "UTC"},
        timeout=60,
    )
    raw = proc.stdout.strip()
    if not raw:
        raise DrillError("psql returned no rows for query")
    return raw


def psql_json(docker: Docker, container: str, sql: str) -> Any:
    raw = psql_raw(docker, container, sql)
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise DrillError(f"psql result is not valid JSON: {exc}\n{raw}") from exc


def psql_file(docker: Docker, container: str, sql: str) -> None:
    docker.exec(
        container,
        [
            "psql",
            "-X",
            "-q",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "stratum",
            "-d",
            "stratum",
        ],
        input_text=sql,
        env={"PGTZ": "UTC"},
        timeout=120,
    )


# ---------------------------------------------------------------------------
# Drill phases


def run_postgres_drill(
    tmp: Path,
    docker: Docker,
    containers: List[str],
    run_id: str,
    migrate_bin: Path,
    log: Callable[[str], None],
) -> Tuple[Dict[str, Any], str]:
    source_port = free_port()
    source = start_postgres(docker, containers, run_id, "pg-source", source_port)
    source_url = (
        f"postgres://stratum:stratum@127.0.0.1:{source_port}/stratum?sslmode=disable"
    )
    run_migrate(migrate_bin, source_url)
    psql_file(docker, source, fixture_sql())

    source_snapshot = parse_snapshot(psql_raw(docker, source, snapshot_sql()))
    expected_rows = len(fixture_documents())
    if source_snapshot["rows"]["documents"] != expected_rows:
        raise DrillError(
            f"source PostgreSQL seed has {source_snapshot['rows']['documents']} "
            f"documents, expected {expected_rows}"
        )

    dump_file = tmp / "stratum-before-private.dump"
    dump_cmd = (
        "PGPASSWORD=stratum "
        + " ".join(PG_DUMP_ARGS)
        + f' --dbname="{PG_INTERNAL_URL}" --file={DUMP_CONTAINER_PATH}'
    )
    docker.exec(source, ["sh", "-c", dump_cmd], timeout=120)
    dumped_tables = docker.exec(
        source, ["pg_restore", "--list", DUMP_CONTAINER_PATH], timeout=60
    ).stdout
    for table in ("documents", "document_chunks", "outbox_events"):
        if f"TABLE DATA public {table}" not in dumped_tables:
            raise DrillError(
                f"pg_restore --list does not contain table data for {table}"
            )
    docker.cp_from(source, DUMP_CONTAINER_PATH, dump_file)
    if not dump_file.is_file() or dump_file.stat().st_size == 0:
        raise DrillError("pg_dump did not produce a non-empty custom-format dump")
    dump_sha = sha256_hex(dump_file.read_bytes())
    dump_size = dump_file.stat().st_size

    target_port = free_port()
    target = start_postgres(docker, containers, run_id, "pg-target", target_port)
    docker.cp_to(dump_file, target, DUMP_CONTAINER_PATH)
    restore_cmd = (
        "PGPASSWORD=stratum "
        + " ".join(PG_RESTORE_ARGS)
        + f' --dbname="{PG_INTERNAL_URL}" {DUMP_CONTAINER_PATH}'
    )
    docker.exec(target, ["sh", "-c", restore_cmd], timeout=120)

    target_snapshot = parse_snapshot(psql_raw(docker, target, snapshot_sql()))
    compare_snapshots(source_snapshot, target_snapshot)

    # The migration runner must be a no-op on the restored server.
    run_migrate(
        migrate_bin,
        f"postgres://stratum:stratum@127.0.0.1:{target_port}/stratum?sslmode=disable",
    )
    migrated_versions = psql_json(
        docker,
        target,
        "SELECT coalesce(json_agg(version ORDER BY version), '[]'::json) "
        "FROM schema_migrations",
    )
    if migrated_versions != source_snapshot["schema_versions"]:
        raise DrillError(
            "migrate re-run changed schema_migrations: "
            f"expected {source_snapshot['schema_versions']}, got {migrated_versions}"
        )

    probe = psql_json(
        docker,
        target,
        f"""
SELECT json_build_object(
  'text_hits', (
    SELECT coalesce(json_agg(DISTINCT document_id::text), '[]'::json)
    FROM document_chunks
    WHERE tenant_id = {_sql_string(ACME_TENANT)}
      AND search_vector @@ websearch_to_tsquery('english', 'invoice Berlin')
  ),
  'cross_tenant_hits', (
    SELECT count(*) FROM document_chunks
    WHERE tenant_id = {_sql_string(ACME_TENANT)}
      AND search_vector @@ plainto_tsquery('english', 'Globex')
  ),
  'nearest_document', (
    SELECT document_id::text FROM document_chunks
    WHERE tenant_id = {_sql_string(ACME_TENANT)}
    ORDER BY embedding <=> ({_sql_string(_halfvec_sql(0))})::halfvec(1536)
    LIMIT 1
  ),
  'vector_version', (
    SELECT extversion FROM pg_extension WHERE extname = 'vector'
  ),
  'embedded_chunks', (
    SELECT count(*) FROM document_chunks WHERE embedding IS NOT NULL
  )
)
""",
    )
    if probe["text_hits"] != [ACME_INDEXED_DOC]:
        raise DrillError(
            f"restored full-text search returned {probe['text_hits']}, "
            f"expected [{ACME_INDEXED_DOC}]"
        )
    if probe["cross_tenant_hits"] != 0:
        raise DrillError(
            f"tenant isolation failed after restore: {probe['cross_tenant_hits']} hits"
        )
    if probe["nearest_document"] != ACME_INDEXED_DOC:
        raise DrillError(
            f"restored vector search returned {probe['nearest_document']}, "
            f"expected {ACME_INDEXED_DOC}"
        )
    if not probe["vector_version"]:
        raise DrillError("pgvector extension is missing after restore")
    if probe["embedded_chunks"] != 3:
        raise DrillError(
            f"restored document_chunks has {probe['embedded_chunks']} embeddings, expected 3"
        )

    # The documents_set_updated_at trigger must still fire after restore.
    docker.exec(
        target,
        [
            "psql",
            "-X",
            "-q",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "stratum",
            "-d",
            "stratum",
            "-c",
            "UPDATE documents SET updated_at = '2000-01-01T00:00:00+00:00' "
            f"WHERE id = {_sql_string(ACME_INDEXED_DOC)}",
        ],
        env={"PGTZ": "UTC"},
    )
    trigger = psql_json(
        docker,
        target,
        "SELECT json_build_object('fired', updated_at > "
        "'2001-01-01T00:00:00+00:00'::timestamptz) FROM documents "
        f"WHERE id = {_sql_string(ACME_INDEXED_DOC)}",
    )
    if not trigger["fired"]:
        raise DrillError(
            "documents_set_updated_at trigger did not fire after restore: "
            "updated_at stayed before 2001"
        )

    log(
        "PostgreSQL drill passed: "
        f"dump={dump_size}B sha256={dump_sha[:12]}... "
        f"documents={target_snapshot['rows']['documents']} "
        f"chunks={target_snapshot['rows']['document_chunks']}"
    )
    return (
        {
            "dump_sha256": dump_sha,
            "dump_bytes": dump_size,
            "tables": target_snapshot["rows"],
            "chunk_count": target_snapshot["rows"]["document_chunks"],
            "schema_versions": target_snapshot["schema_versions"],
            "pgvector_version": probe["vector_version"],
            "text_search_ok": True,
            "vector_search_ok": True,
            "tenant_isolation_ok": True,
            "trigger_ok": True,
            "migrate_noop": True,
        },
        target,
    )


def run_blob_drill(
    tmp: Path,
    docker: Docker,
    containers: List[str],
    run_id: str,
    target_pg: str,
    log: Callable[[str], None],
) -> Dict[str, Any]:
    try:
        from azure.storage.blob import ContentSettings
    except ImportError as exc:
        raise DrillError(
            "azure-storage-blob is required; run through `make test-drill`"
        ) from exc

    backup_dir = tmp / "blob-backup"
    backup_dir.mkdir(parents=True, exist_ok=True)
    source_port = free_port()
    start_azurite(
        docker, containers, run_id, "blob-source", source_port, versioning=False
    )
    source_client = create_container_client(source_port, BLOB_CONTAINER)

    fixture_blobs = fixture_documents() + [fixture_orphan_blob()]
    for doc in fixture_documents():
        key = parse_blob_uri(doc["blob_uri"])
        source_client.upload_blob(
            key,
            doc["content"],
            overwrite=False,
            content_settings=ContentSettings(content_type=doc["content_type"]),
            metadata=doc["metadata"],
        )
    orphan = fixture_orphan_blob()
    source_client.upload_blob(
        orphan["key"],
        orphan["content"],
        overwrite=False,
        content_settings=ContentSettings(content_type=orphan["content_type"]),
        metadata=orphan["metadata"],
    )

    source_manifest = backup_blobs(source_client, backup_dir)
    if len(source_manifest) != len(fixture_blobs):
        raise DrillError(
            f"Blob backup captured {len(source_manifest)} blobs, "
            f"expected {len(fixture_blobs)}"
        )
    # Simulate loss of the source container contents after the backup.
    delete_all_blobs(source_client)

    target_port = free_port()
    start_azurite(
        docker, containers, run_id, "blob-target", target_port, versioning=False
    )
    target_client = create_container_client(target_port, BLOB_CONTAINER)
    target_manifest, target_bytes = restore_blobs(target_client, backup_dir)
    compare_blob_manifests(source_manifest, target_manifest)
    for blob in fixture_blobs:
        key = blob.get("key") or parse_blob_uri(blob["blob_uri"])
        if target_bytes.get(key) != blob["content"]:
            raise DrillError(f"restored Blob {key} bytes differ from fixture")

    docs = psql_json(
        docker,
        target_pg,
        """
SELECT coalesce(json_agg(json_build_object(
  'id', id,
  'tenant_id', tenant_id,
  'blob_uri', blob_uri,
  'content_sha256', content_sha256,
  'byte_size', byte_size
) ORDER BY id), '[]'::json) FROM documents
""",
    )
    expected_docs = fixture_documents()
    if len(docs) != len(expected_docs):
        raise DrillError(
            f"restored PostgreSQL has {len(docs)} documents, "
            f"expected {len(expected_docs)}"
        )
    if {doc["id"] for doc in docs} != {doc["id"] for doc in expected_docs}:
        raise DrillError(
            "restored PostgreSQL document IDs do not match the fixture"
        )
    verify_document_blobs(docs, target_bytes)

    total_bytes = sum(entry["size"] for entry in target_manifest)
    log(
        "Blob drill passed: "
        f"backed up and restored {len(target_manifest)} blobs ({total_bytes}B), "
        f"including orphan={ORPHAN_BLOB_KEY}; database/blob cross-check ok"
    )
    return {
        "blobs_restored": len(target_manifest),
        "bytes_restored": total_bytes,
        "orphan_restored": ORPHAN_BLOB_KEY in target_bytes,
        "database_documents_checked": len(docs),
        "manifest_sha256": sha256_hex(
            (backup_dir / "manifest.json").read_bytes()
        ),
    }


def run_terraform(terraform_bin: str, cwd: Path, args: Sequence[str]) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["TF_IN_AUTOMATION"] = "1"
    env["CHECKPOINT_DISABLE"] = "1"
    try:
        return subprocess.run(
            [terraform_bin] + list(args),
            cwd=str(cwd),
            text=True,
            capture_output=True,
            env=env,
            timeout=180,
        )
    except subprocess.TimeoutExpired as exc:
        raise DrillError(f"terraform {' '.join(args)} timed out") from exc


def terraform_command(
    terraform_bin: str,
    cwd: Path,
    args: Sequence[str],
    *,
    allowed_codes: Sequence[int] = (0,),
) -> subprocess.CompletedProcess:
    proc = run_terraform(terraform_bin, cwd, args)
    if proc.returncode not in allowed_codes:
        raise DrillError(
            f"terraform {' '.join(args)} failed (exit {proc.returncode}):\n"
            f"{proc.stdout}\n{proc.stderr}"
        )
    return proc


def terraform_fixture_config() -> str:
    return """terraform {
  required_version = ">= 1.4"
}

resource "terraform_data" "alpha" {
  input = "alpha"
}

resource "terraform_data" "beta" {
  input = "beta"
}

output "addresses" {
  value = [terraform_data.alpha.id, terraform_data.beta.id]
}
"""


def run_state_drill(
    tmp: Path,
    docker: Docker,
    containers: List[str],
    run_id: str,
    terraform_bin: str,
    log: Callable[[str], None],
) -> Dict[str, Any]:
    tfdir = tmp / "terraform-state-fixture"
    tfdir.mkdir(parents=True, exist_ok=True)
    (tfdir / "main.tf").write_text(terraform_fixture_config())

    terraform_command(terraform_bin, tfdir, ["init", "-input=false", "-no-color"])
    terraform_command(
        terraform_bin,
        tfdir,
        ["apply", "-auto-approve", "-input=false", "-no-color"],
    )
    pulled = terraform_command(terraform_bin, tfdir, ["state", "pull"])
    backup_bytes = pulled.stdout.encode("utf-8")
    backup_state = parse_tfstate(backup_bytes)
    backup_sha = sha256_hex(backup_bytes)
    addresses = state_resource_addresses(backup_state)
    if addresses != ["terraform_data.alpha", "terraform_data.beta"]:
        raise DrillError(
            f"fixture state has resources {addresses}, expected alpha and beta"
        )

    state_port = free_port()
    start_azurite(
        docker, containers, run_id, "state-azurite", state_port, versioning=True
    )
    state_client = create_container_client(state_port, STATE_CONTAINER)
    state_blob = state_client.get_blob_client(STATE_BLOB_NAME)
    state_blob.upload_blob(
        backup_bytes,
        overwrite=True,
        content_settings=_content_settings("application/json"),
    )
    uploaded = state_blob.download_blob().readall()
    if sha256_hex(uploaded) != backup_sha:
        raise DrillError("uploaded Terraform state blob does not match backup sha256")

    # Simulate a corrupt overwrite of the current state blob.
    corrupt_state = json.dumps(
        {
            "version": backup_state["version"],
            "terraform_version": "corrupt",
            "serial": backup_state["serial"] + 1,
            "lineage": backup_state["lineage"],
            "outputs": {},
            "resources": [],
        }
    ).encode("utf-8")
    state_blob.upload_blob(
        corrupt_state,
        overwrite=True,
        content_settings=_content_settings("application/json"),
    )
    corrupt_sha = sha256_hex(corrupt_state)
    if corrupt_sha == backup_sha:
        raise DrillError("corrupt state fixture unexpectedly matches backup")

    # Remove the local state file too, so recovery must use the Blob version.
    local_state = tfdir / "terraform.tfstate"
    if local_state.exists():
        local_state.unlink()

    recovered = recover_state_blob_version(
        state_client, STATE_BLOB_NAME, backup_sha
    )
    local_state.write_bytes(recovered["data"])
    verify_restored_state(backup_state, local_state.read_bytes())

    listed = terraform_command(terraform_bin, tfdir, ["state", "list"])
    restored_addresses = sorted(
        line.strip() for line in listed.stdout.splitlines() if line.strip()
    )
    if restored_addresses != addresses:
        raise DrillError(
            f"terraform state list returned {restored_addresses}, expected {addresses}"
        )

    plan = terraform_command(
        terraform_bin,
        tfdir,
        ["plan", "-detailed-exitcode", "-input=false", "-no-color", "-refresh=false"],
        allowed_codes=(0,),
    )
    if plan.returncode != 0:
        raise DrillError(
            f"terraform plan reported changes after restore (exit {plan.returncode})"
        )

    outputs = terraform_command(terraform_bin, tfdir, ["output", "-json"])
    try:
        output_values = json.loads(outputs.stdout)
    except json.JSONDecodeError as exc:
        raise DrillError(f"terraform output -json is invalid: {exc}") from exc
    if "addresses" not in output_values:
        raise DrillError("terraform output is missing addresses after restore")

    log(
        "Terraform state drill passed: "
        f"serial={backup_state['serial']} lineage={backup_state['lineage']} "
        f"restored_version={recovered['version_id']} "
        f"versions={recovered['blob_versions']} plan_exit=0"
    )
    return {
        "serial": backup_state["serial"],
        "lineage": backup_state["lineage"],
        "resource_count": len(backup_state["resources"]),
        "backup_sha256": backup_sha,
        "corrupt_sha256": corrupt_sha,
        "restored_version_id": recovered["version_id"],
        "versions_checked": recovered["versions_checked"],
        "versions_after_restore": recovered["blob_versions"],
        "state_list": restored_addresses,
        "plan_exit_code": plan.returncode,
    }


def run_drill(
    *,
    keep: bool = False,
    log: Callable[[str], None] = print,
) -> Dict[str, Any]:
    terraform_bin = shutil.which("terraform")
    if not terraform_bin:
        raise DrillError(
            "terraform CLI is required in PATH (pinned in .terraform-version)"
        )
    run_id = uuid.uuid4().hex[:8]
    temp_parent = "/tmp" if Path("/tmp").is_dir() else None
    tmp = Path(tempfile.mkdtemp(prefix=f"stratum-drill-{run_id}-", dir=temp_parent))
    docker = Docker()
    containers: List[str] = []
    try:
        log(f"Drill work directory: {tmp}")
        migrate_bin = build_migrate_binary(tmp)

        log("== PostgreSQL backup and restore ==")
        postgres_result, target_pg = run_postgres_drill(
            tmp, docker, containers, run_id, migrate_bin, log
        )

        log("== Blob backup and restore ==")
        blob_result = run_blob_drill(
            tmp, docker, containers, run_id, target_pg, log
        )

        log("== Terraform state backup and restore ==")
        state_result = run_state_drill(
            tmp, docker, containers, run_id, terraform_bin, log
        )

        return {
            "postgres": postgres_result,
            "blob": blob_result,
            "terraform_state": state_result,
        }
    finally:
        if keep:
            log(
                f"Kept temporary files at {tmp} and containers: "
                + ", ".join(containers)
            )
        else:
            for container in reversed(containers):
                docker.remove(container)
            shutil.rmtree(tmp, ignore_errors=True)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the Stratum PostgreSQL, Blob and Terraform state backup/restore drill."
    )
    parser.add_argument(
        "--keep",
        action="store_true",
        help="keep containers and temporary files for inspection",
    )
    parser.add_argument(
        "--report",
        type=Path,
        help="write a JSON evidence report to this path",
    )
    args = parser.parse_args(argv)
    try:
        result = run_drill(keep=args.keep)
    except DrillError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    if args.report is not None:
        report_path = args.report
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
        print(f"Drill report written to {report_path}")
    print(
        "Backup and restore drill passed: PostgreSQL, Blob and Terraform state"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
