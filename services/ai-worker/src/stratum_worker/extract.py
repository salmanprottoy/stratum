from __future__ import annotations

import io
from pathlib import PurePath

from pypdf import PdfReader

from .errors import PermanentError


class TextExtractor:
    """Extracts plain text from the supported content types."""

    def __init__(self, max_bytes: int = 32 << 20) -> None:
        self.max_bytes = max_bytes

    def extract(self, data: bytes, content_type: str, filename: str) -> str:
        if len(data) > self.max_bytes:
            raise PermanentError("document_too_large")
        if not data:
            raise PermanentError("empty_document")

        normalized = content_type.split(";", 1)[0].strip().lower()
        suffix = PurePath(filename).suffix.lower()
        if normalized == "application/pdf" or suffix == ".pdf":
            text = self._pdf(data)
        elif normalized in {"text/plain", "text/markdown", "text/x-markdown"} or suffix in {".txt", ".md", ".markdown"}:
            text = self._plain(data)
        else:
            raise PermanentError("unsupported_content_type")

        text = text.strip()
        if not text:
            raise PermanentError("empty_document")
        return text

    def _pdf(self, data: bytes) -> str:
        try:
            reader = PdfReader(io.BytesIO(data))
            if reader.is_encrypted:
                raise PermanentError("encrypted_document")
            pages = [page.extract_text() or "" for page in reader.pages]
        except PermanentError:
            raise
        except Exception as exc:  # pypdf raises many exception types
            raise PermanentError("pdf_parse_failed", str(exc)) from exc
        return "\n\n".join(pages)

    def _plain(self, data: bytes) -> str:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PermanentError("unsupported_encoding", str(exc)) from exc
