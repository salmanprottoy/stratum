# 14: Text extraction

**What to build:** PDF, plain text and Markdown extraction behind one port with stable permanent error codes.

**Blocked by:** 13

**Status:** done

**Verification:** Tests cover plain text, Markdown, an empty file, bad UTF-8, a malformed PDF, a PDF without text and now a valid one-page PDF with extractable text (`test_extracts_text_from_a_valid_pdf`). A live valid PDF and Markdown both reached INDEXED and were searchable; a live malformed PDF ended FAILED with `pdf_parse_failed`.

- [x] Tests cover each type, an empty file, bad UTF-8 and a malformed PDF. — verified.
- [x] `make check` is green.
