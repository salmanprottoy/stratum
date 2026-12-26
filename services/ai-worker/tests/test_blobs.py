from __future__ import annotations

import pytest

from stratum_worker.blobs import AzureBlobFetcher
from stratum_worker.errors import PermanentError


class FakeDownload:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.readall_called = False
        self.chunks_read = 0

    def chunks(self):
        for chunk in self._chunks:
            self.chunks_read += 1
            yield chunk

    def readall(self) -> bytes:
        self.readall_called = True
        return b"".join(self._chunks)


class FakeBlobClient:
    def __init__(self, download: FakeDownload) -> None:
        self._download = download

    def download_blob(self) -> FakeDownload:
        return self._download


class FakeBlobService:
    def __init__(self, download: FakeDownload) -> None:
        self._download = download
        self.requested: list[tuple[str, str]] = []

    def get_blob_client(self, container: str, blob: str) -> FakeBlobClient:
        self.requested.append((container, blob))
        return FakeBlobClient(self._download)


async def test_blob_fetcher_rejects_mismatched_container() -> None:
    download = FakeDownload([b"ok"])
    service = FakeBlobService(download)
    fetcher = AzureBlobFetcher(service, container="documents", max_bytes=1024)

    with pytest.raises(PermanentError) as err:
        await fetcher.get("az://other-container/tenant/doc.txt")

    assert err.value.code == "invalid_blob_uri"
    assert service.requested == []


async def test_blob_fetcher_reads_chunks_incrementally_and_enforces_max_bytes() -> None:
    download = FakeDownload([b"1234", b"5678", b"9012"])
    service = FakeBlobService(download)
    fetcher = AzureBlobFetcher(service, container="documents", max_bytes=6)

    with pytest.raises(PermanentError) as err:
        await fetcher.get("az://documents/tenant/doc.txt")

    assert err.value.code == "document_too_large"
    assert download.readall_called is False
    assert download.chunks_read == 2


async def test_blob_fetcher_returns_blob_within_max_bytes() -> None:
    download = FakeDownload([b"hello ", b"world"])
    service = FakeBlobService(download)
    fetcher = AzureBlobFetcher(service, container="documents", max_bytes=11)

    data = await fetcher.get("az://documents/tenant/doc.txt")

    assert data == b"hello world"
    assert download.readall_called is False
    assert service.requested == [("documents", "tenant/doc.txt")]
