from __future__ import annotations

import io

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from stratum_worker.errors import PermanentError
from stratum_worker.extract import TextExtractor


def make_text_pdf(text: str) -> bytes:
    """Write a one-page PDF with a visible text line."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)
    content = DecodedStreamObject()
    content.set_data(f"BT /F1 12 Tf 20 100 Td ({text}) Tj ET".encode())
    page[NameObject("/Contents")] = writer._add_object(content)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
    )
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def test_extracts_plain_text() -> None:
    extractor = TextExtractor()
    assert extractor.extract(b"hello\nworld", "text/plain", "a.txt") == "hello\nworld"


def test_extracts_markdown() -> None:
    extractor = TextExtractor()
    assert "# Title" in extractor.extract(b"# Title\nbody", "text/markdown", "a.md")


def test_decodes_by_extension_when_type_is_generic() -> None:
    extractor = TextExtractor()
    assert extractor.extract(b"note", "application/octet-stream", "note.md") == "note"


def test_rejects_unsupported_type() -> None:
    with pytest.raises(PermanentError) as err:
        TextExtractor().extract(b"MZ", "application/octet-stream", "a.exe")
    assert err.value.code == "unsupported_content_type"


def test_rejects_invalid_utf8() -> None:
    with pytest.raises(PermanentError) as err:
        TextExtractor().extract(b"\xff\xfe\xfd", "text/plain", "a.txt")
    assert err.value.code == "unsupported_encoding"


def test_rejects_empty_document() -> None:
    with pytest.raises(PermanentError) as err:
        TextExtractor().extract(b"   ", "text/plain", "a.txt")
    assert err.value.code == "empty_document"


def test_malformed_pdf_is_a_permanent_error() -> None:
    with pytest.raises(PermanentError) as err:
        TextExtractor().extract(b"%PDF-1.4 not really", "application/pdf", "a.pdf")
    assert err.value.code in {"pdf_parse_failed", "empty_document"}


def test_extracts_text_from_a_valid_pdf() -> None:
    text = TextExtractor().extract(
        make_text_pdf("Invoice total forty two"),
        "application/pdf",
        "invoice.pdf",
    )
    assert "Invoice total forty two" in text


def test_pdf_without_text_is_empty() -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    buffer = io.BytesIO()
    writer.write(buffer)
    with pytest.raises(PermanentError) as err:
        TextExtractor().extract(buffer.getvalue(), "application/pdf", "blank.pdf")
    assert err.value.code == "empty_document"


def test_rejects_documents_over_the_limit() -> None:
    with pytest.raises(PermanentError) as err:
        TextExtractor(max_bytes=4).extract(b"12345", "text/plain", "a.txt")
    assert err.value.code == "document_too_large"
