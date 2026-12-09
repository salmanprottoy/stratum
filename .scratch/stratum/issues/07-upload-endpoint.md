# 07: Upload endpoint

**What to build:** POST /v1/documents streams to blob storage and commits the document plus its outbox event in one transaction, returning 202.

**Blocked by:** 06

**Status:** done

**Verification:** The live upload returned 202. The store integration test asserts one document and one outbox row; the app test asserts the blob write, and the worker read that blob.

- [x] An integration test asserts one document row, one outbox row and one blob. — verified live and in tests.
- [x] `make check` is green.
