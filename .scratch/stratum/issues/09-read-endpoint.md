# 09: Document read endpoint

**What to build:** GET /v1/documents/{id} returns tenant-scoped document state or 404.

**Blocked by:** 07

**Status:** done

**Verification:** The live GET returned 200; tests cover the owner and a second tenant. `TestGetDocumentRejectsMalformedID` covers the non-UUID path, and the live run returned 400 with problem+json.

- [x] Tests cover the owner, a second tenant and a malformed ID. — verified.
- [x] `make check` is green.
