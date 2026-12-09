# 30: Document delete endpoint

**What to build:** DELETE /v1/documents/{id} removes the tenant's document row, its chunks and the stored blob.

**Blocked by:** 07, 09

**Status:** done

**Scope:** MVP. Originally requested as a follow-up on 2026-12-09; the user
explicitly brought it into MVP scope on 2026-12-09.

**Verification:** The handler returns 204 after removing the row, chunks and blob. Tests cover the owner, a second tenant, a malformed ID, a missing API key, a missing document, an already-missing blob, a blob delete failure, a row delete failure and the retry. `go vet`, `go test ./...`, `make check` and the focused Postgres integration test pass. The branch API image was rebuilt on 2026-12-09 and exercised live: DELETE returned 204, GET returned 404, the document and chunk counts went to 0, the blob count went from 1 to 0, and the upload outbox row remained. `make check` passed 52 tests with 6 skipped; `make test-integration` passed the Go integration packages, 3 repository tests and 3 E2E tests.

- [x] The delete removes the tenant's row, chunks and blob; a second delete returns 404.
- [x] Tests cover tenant isolation, malformed IDs and retryable storage failures.
- [x] The live API image returns 204 and removes the blob. — verified live on 2026-12-09 (document 56684065-fe71-4382-950f-30fa65fd69cc).
- [x] `make check` is green.
