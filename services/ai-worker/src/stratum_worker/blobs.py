from __future__ import annotations

import asyncio
from typing import Protocol
from urllib.parse import urlparse

from azure.core.exceptions import ResourceNotFoundError
from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient

from .config import Settings
from .errors import PermanentError, TransientError


class BlobFetcher(Protocol):
    async def get(self, uri: str) -> bytes: ...


def parse_blob_uri(uri: str) -> tuple[str, str]:
    if not uri.startswith("az://"):
        raise PermanentError("invalid_blob_uri", uri)
    parsed = urlparse(uri)
    container = parsed.netloc
    key = parsed.path.lstrip("/")
    if not container or not key:
        raise PermanentError("invalid_blob_uri", uri)
    return container, key


class AzureBlobFetcher:
    def __init__(
        self,
        service: BlobServiceClient,
        *,
        container: str | None = None,
        max_bytes: int = 32 << 20,
    ) -> None:
        self._service = service
        self._container = container
        self._max_bytes = max_bytes

    @classmethod
    def from_settings(cls, settings: Settings) -> AzureBlobFetcher:
        if settings.storage_backend == "azurite":
            service = BlobServiceClient.from_connection_string(settings.storage_connection_string)
        else:
            service = BlobServiceClient(
                account_url=settings.storage_account_url,
                credential=DefaultAzureCredential(),
            )
        return cls(
            service,
            container=settings.blob_container,
            max_bytes=settings.max_document_bytes,
        )

    async def get(self, uri: str) -> bytes:
        container, key = parse_blob_uri(uri)
        if self._container is not None and container != self._container:
            raise PermanentError("invalid_blob_uri", uri)
        try:
            return await asyncio.to_thread(self._download, container, key, uri)
        except ResourceNotFoundError as exc:
            raise PermanentError("blob_not_found", uri) from exc
        except (TransientError, PermanentError):
            raise
        except Exception as exc:
            raise TransientError("blob_unavailable", str(exc)) from exc

    def _download(self, container: str, key: str, uri: str) -> bytes:
        client = self._service.get_blob_client(container=container, blob=key)
        stream = client.download_blob()
        buffer = bytearray()
        for chunk in stream.chunks():
            if len(buffer) + len(chunk) > self._max_bytes:
                raise PermanentError("document_too_large", uri)
            buffer.extend(chunk)
        return bytes(buffer)
