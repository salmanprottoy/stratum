"""End-to-end FAILED-document retry test through the real API, relay and worker.

A malformed upload cannot succeed on retry with the same blob, so the test
first indexes a valid upload, then stages the FAILED state and removes its
chunks directly. It calls the real HTTP retry endpoint and waits for the real
outbox relay and worker process to restore the chunks and INDEXED state.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlparse
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest

_REQUIRED_ENV = (
    "TEST_DATABASE_URL",
    "TEST_KAFKA_BROKERS",
    "TEST_STORAGE_CONNECTION_STRING",
)
_API_BIN = "/usr/local/bin/stratum-api"
_RELAY_BIN = "/usr/local/bin/stratum-relay"
_SEED_BIN = "/usr/local/bin/stratum-seed"


def _missing_settings() -> list[str]:
    missing = [name for name in _REQUIRED_ENV if not os.getenv(name)]
    for name, default in (
        ("TEST_API_BIN", _API_BIN),
        ("TEST_RELAY_BIN", _RELAY_BIN),
        ("TEST_SEED_BIN", _SEED_BIN),
    ):
        path = os.getenv(name) or default
        if not Path(path).is_file():
            missing.append(f"{name} ({path})")
    return missing


_MISSING = _missing_settings()
pytestmark = pytest.mark.skipif(
    bool(_MISSING),
    reason=f"missing end-to-end settings: {', '.join(_MISSING)}",
)


@dataclass
class Service:
    name: str
    argv: list[str]
    env: dict[str, str]
    log_path: Path
    proc: subprocess.Popen[bytes] | None = None
    _log_file: BinaryIO | None = None

    def start(self) -> None:
        self._log_file = self.log_path.open("wb")
        self.proc = subprocess.Popen(
            self.argv,
            env=self.env,
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
        )

    def output(self) -> str:
        return self.log_path.read_text(errors="replace") if self.log_path.exists() else ""

    def ensure_running(self) -> None:
        if self.proc is None:
            raise AssertionError(f"{self.name} was not started")
        code = self.proc.poll()
        if code is not None:
            raise AssertionError(f"{self.name} exited with code {code}\n{self.output()}")

    async def wait_for_log(self, marker: str, timeout: float = 20.0) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            self.ensure_running()
            if marker in self.output():
                return
            await asyncio.sleep(0.05)
        raise AssertionError(f"{self.name} did not log {marker!r}\n{self.output()}")

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self._log_file is not None:
            self._log_file.close()
            self._log_file = None


def _child_env(**values: str) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", "/tmp"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "PYTHONUNBUFFERED": "1",
    }
    env.update(values)
    return env


def _free_port(used: set[int]) -> int:
    while True:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        if port not in used:
            used.add(port)
            return port


def _blob_endpoint(connection_string: str) -> tuple[str, int]:
    match = re.search(r"BlobEndpoint=https?://([^/;]+)", connection_string)
    if match is None:
        raise AssertionError("TEST_STORAGE_CONNECTION_STRING has no BlobEndpoint")
    parsed = urlparse(f"http://{match.group(1)}")
    if parsed.hostname is None:
        raise AssertionError(f"invalid BlobEndpoint in {connection_string!r}")
    return parsed.hostname, parsed.port or 80


async def _wait_for_tcp(host: str, port: int, timeout: float = 30.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last_error: Exception | None = None
    while loop.time() < deadline:
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=1.0
            )
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            return
        except (OSError, TimeoutError) as exc:
            last_error = exc
            await asyncio.sleep(0.1)
    raise AssertionError(f"{host}:{port} did not accept connections: {last_error}")


def _seed_tenant(dsn: str, seed_bin: str) -> tuple[UUID, str]:
    slug = f"retry-api-e2e-{uuid4()}"
    result = subprocess.run(
        [seed_bin, "-slug", slug],
        env=_child_env(DATABASE_URL=dsn),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"stratum-seed failed with exit {result.returncode}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    values = dict(
        line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
    )
    if "tenant_id" not in values or "api_key" not in values:
        raise AssertionError(
            f"stratum-seed output missing tenant_id/api_key:\n{result.stdout}"
        )
    return UUID(values["tenant_id"]), values["api_key"]


def _ensure_running(services: list[Service]) -> None:
    for service in services:
        service.ensure_running()


async def _wait_ready(
    client: httpx.AsyncClient,
    api: Service,
    services: list[Service],
    timeout: float = 20.0,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last_error = ""
    while loop.time() < deadline:
        _ensure_running(services)
        try:
            response = await client.get("/readyz")
            if response.status_code == 200:
                return
            last_error = f"HTTP {response.status_code}: {response.text}"
        except httpx.HTTPError as exc:
            last_error = str(exc)
        await asyncio.sleep(0.1)
    raise AssertionError(f"API did not become ready: {last_error}\n{api.output()}")


async def _wait_for_status(
    client: httpx.AsyncClient,
    services: list[Service],
    api_key: str,
    document_id: UUID,
    expected: str,
    timeout: float = 45.0,
) -> dict:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last: dict | None = None
    while loop.time() < deadline:
        _ensure_running(services)
        response = await client.get(
            f"/v1/documents/{document_id}", headers={"X-API-Key": api_key}
        )
        if response.status_code != 200:
            raise AssertionError(
                f"GET document returned {response.status_code}: {response.text}"
            )
        last = response.json()
        if last.get("status") == expected:
            return last
        if expected == "INDEXED" and last.get("status") == "FAILED":
            raise AssertionError(
                f"document failed before reaching {expected}: {last.get('error_code')}"
            )
        await asyncio.sleep(0.1)
    raise AssertionError(f"document did not reach {expected}; last response: {last!r}")


async def _wait_for_published_event(
    connection: asyncpg.Connection,
    services: list[Service],
    tenant_id: UUID,
    correlation_id: str,
    timeout: float = 30.0,
) -> asyncpg.Record:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        _ensure_running(services)
        row = await connection.fetchrow(
            """
            SELECT event_type, published_at, payload
              FROM outbox_events
             WHERE tenant_id = $1 AND correlation_id = $2
             ORDER BY created_at ASC
             LIMIT 1
            """,
            tenant_id,
            correlation_id,
        )
        if row is not None and row["published_at"] is not None:
            return row
        await asyncio.sleep(0.05)
    raise AssertionError(
        f"outbox event {correlation_id!r} was not published by the relay"
    )


async def _chunk_count(
    connection: asyncpg.Connection, tenant_id: UUID, document_id: UUID
) -> int:
    count = await connection.fetchval(
        "SELECT count(*) FROM document_chunks WHERE tenant_id = $1 AND document_id = $2",
        tenant_id,
        document_id,
    )
    return int(count)


async def _first_chunk_content(
    connection: asyncpg.Connection, tenant_id: UUID, document_id: UUID
) -> str:
    content = await connection.fetchval(
        """
        SELECT content FROM document_chunks
         WHERE tenant_id = $1 AND document_id = $2
         ORDER BY chunk_index
         LIMIT 1
        """,
        tenant_id,
        document_id,
    )
    return content or ""


async def test_retry_endpoint_reindexes_failed_document_through_api_relay_and_worker(
    topic: str, tmp_path: Path
) -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    brokers = os.environ["TEST_KAFKA_BROKERS"]
    storage_connection = os.environ["TEST_STORAGE_CONNECTION_STRING"]
    api_bin = os.getenv("TEST_API_BIN") or _API_BIN
    relay_bin = os.getenv("TEST_RELAY_BIN") or _RELAY_BIN
    seed_bin = os.getenv("TEST_SEED_BIN") or _SEED_BIN

    await _wait_for_tcp(*_blob_endpoint(storage_connection))

    tenant_id, api_key = await asyncio.to_thread(_seed_tenant, dsn, seed_bin)
    document_id: UUID | None = None
    client: httpx.AsyncClient | None = None
    db: asyncpg.Connection | None = None
    services: list[Service] = []
    try:
        used_ports: set[int] = set()
        api_port = _free_port(used_ports)
        api_env = _child_env(
            HTTP_ADDR=f"127.0.0.1:{api_port}",
            METRICS_ADDR=f"127.0.0.1:{_free_port(used_ports)}",
            DATABASE_URL=dsn,
            BROKER_BACKEND="kafka",
            KAFKA_BROKERS=brokers,
            KAFKA_TOPIC=topic,
            STORAGE_BACKEND="azurite",
            STORAGE_CONNECTION_STRING=storage_connection,
            BLOB_CONTAINER="documents",
            EMBEDDING_PROVIDER="fake",
            RATE_LIMIT_REQUESTS="0",
            TENANT_MAX_DOCUMENTS="0",
            TENANT_MAX_STORAGE_BYTES="0",
            AI_MONTHLY_BUDGET_USD="10",
            OTEL_EXPORTER_OTLP_ENDPOINT="",
        )
        relay_env = _child_env(
            METRICS_ADDR=f"127.0.0.1:{_free_port(used_ports)}",
            DATABASE_URL=dsn,
            BROKER_BACKEND="kafka",
            KAFKA_BROKERS=brokers,
            KAFKA_TOPIC=topic,
            RELAY_POLL_INTERVAL="50ms",
            OTEL_EXPORTER_OTLP_ENDPOINT="",
        )
        worker_env = _child_env(
            DATABASE_URL=dsn,
            BROKER_BACKEND="kafka",
            KAFKA_BROKERS=brokers,
            KAFKA_TOPIC=topic,
            KAFKA_GROUP_ID=f"retry-api-e2e-{uuid4().hex}",
            STORAGE_BACKEND="azurite",
            STORAGE_CONNECTION_STRING=storage_connection,
            BLOB_CONTAINER="documents",
            EMBEDDING_PROVIDER="fake",
            LLM_PROVIDER="fake",
            AI_MONTHLY_BUDGET_USD="10",
            CLAIM_LEASE_SECONDS="600",
            RETRY_BASE_SECONDS="0.1",
            METRICS_PORT=str(_free_port(used_ports)),
            OTEL_EXPORTER_OTLP_ENDPOINT="",
        )
        api = Service("api", [api_bin], api_env, tmp_path / "api.log")
        relay = Service("relay", [relay_bin], relay_env, tmp_path / "relay.log")
        worker = Service(
            "worker",
            [sys.executable, "-m", "stratum_worker"],
            worker_env,
            tmp_path / "worker.log",
        )
        services = [api, relay, worker]
        for service in services:
            service.start()

        client = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{api_port}", timeout=15.0, trust_env=False
        )
        await _wait_ready(client, api, services)
        await relay.wait_for_log("relay started")
        await worker.wait_for_log("ai worker started")
        db = await asyncpg.connect(dsn)

        reference = f"retryref{uuid4().hex}"
        data = (
            "The invoice total for Acme is forty two euros. "
            f"Reference code {reference}.\n"
        ).encode()
        upload_correlation = f"retry-e2e-upload-{uuid4().hex}"
        upload = await client.post(
            "/v1/documents",
            headers={
                "X-API-Key": api_key,
                "Idempotency-Key": f"retry-e2e-{uuid4().hex}",
                "X-Correlation-ID": upload_correlation,
            },
            files={"file": ("retry-e2e.txt", data, "text/plain")},
        )
        assert upload.status_code == 202, upload.text
        upload_body = upload.json()
        document_id = UUID(upload_body["document_id"])
        assert upload_body["status"] == "PENDING"
        assert upload_body["replayed"] is False

        indexed = await _wait_for_status(
            client, services, api_key, document_id, "INDEXED"
        )
        assert indexed.get("error_code") is None
        await _wait_for_published_event(db, services, tenant_id, upload_correlation)
        assert await _chunk_count(db, tenant_id, document_id) >= 1

        # A malformed upload cannot succeed on retry with the same blob. Stage
        # the FAILED state that the manual compose proof used: mark the valid
        # document FAILED and remove its chunks.
        await db.execute(
            """
            UPDATE documents
               SET status = 'FAILED',
                   error_code = 'blob_unavailable',
                   processing_started_at = NOW()
             WHERE tenant_id = $1 AND id = $2
            """,
            tenant_id,
            document_id,
        )
        await db.execute(
            "DELETE FROM document_chunks WHERE tenant_id = $1 AND document_id = $2",
            tenant_id,
            document_id,
        )
        failed = await _wait_for_status(
            client, services, api_key, document_id, "FAILED"
        )
        assert failed.get("error_code") == "blob_unavailable"
        assert await _chunk_count(db, tenant_id, document_id) == 0

        retry_correlation = f"retry-e2e-retry-{uuid4().hex}"
        retry = await client.post(
            f"/v1/documents/{document_id}/retry",
            headers={"X-API-Key": api_key, "X-Correlation-ID": retry_correlation},
        )
        assert retry.status_code == 202, retry.text
        assert retry.json() == {
            "document_id": str(document_id),
            "status": "PENDING",
        }

        outbox = await _wait_for_published_event(db, services, tenant_id, retry_correlation)
        stored = outbox["payload"]
        if isinstance(stored, str):
            stored = json.loads(stored)
        assert outbox["event_type"] == "document.uploaded.v1"
        assert stored["event_type"] == "document.uploaded.v1"
        assert stored["correlation_id"] == retry_correlation
        assert stored["payload"]["document_id"] == str(document_id)
        assert await db.fetchval(
            "SELECT count(*) FROM outbox_events WHERE tenant_id = $1",
            tenant_id,
        ) == 2

        final = await _wait_for_status(
            client, services, api_key, document_id, "INDEXED"
        )
        assert final.get("error_code") is None
        row = await db.fetchrow(
            """
            SELECT status, error_code, processing_started_at
              FROM documents
             WHERE tenant_id = $1 AND id = $2
            """,
            tenant_id,
            document_id,
        )
        assert row["status"] == "INDEXED"
        assert row["error_code"] is None
        assert row["processing_started_at"] is None
        assert await _chunk_count(db, tenant_id, document_id) >= 1
        assert reference in await _first_chunk_content(db, tenant_id, document_id)

        search = await client.post(
            "/v1/search",
            headers={"X-API-Key": api_key},
            json={"query": reference, "limit": 5, "mode": "hybrid"},
        )
        assert search.status_code == 200, search.text
        assert any(
            result["document_id"] == str(document_id)
            for result in search.json()["results"]
        )
    except BaseException:
        for service in services:
            print(f"--- {service.name} log ---\n{service.output()}", file=sys.stderr)
        raise
    finally:
        if client is not None:
            if document_id is not None:
                with contextlib.suppress(Exception):
                    await client.delete(
                        f"/v1/documents/{document_id}",
                        headers={"X-API-Key": api_key},
                    )
            await client.aclose()
        for service in reversed(services):
            service.stop()
        if db is not None:
            await db.close()
        cleanup = await asyncpg.connect(dsn)
        try:
            await cleanup.execute(
                "DELETE FROM outbox_events WHERE tenant_id = $1", tenant_id
            )
            await cleanup.execute("DELETE FROM tenants WHERE id = $1", tenant_id)
        finally:
            await cleanup.close()
