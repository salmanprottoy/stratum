# 12: Consumer port and Kafka adapter

**What to build:** The worker consumer exposes ack, retry and dead-letter over Kafka, with retry and DLQ topics.

**Blocked by:** 11

**Status:** done

**Verification:** The live Kafka adapter consumed and acknowledged the upload event. The worker retry E2E test (`test_retry_e2e.py`) fails a blob fetch once, asserts the retry topic message and `x-attempt=2`, and confirms the document reaches INDEXED. `tests/test_consumer.py` now covers all three adapter settlements with fakes: retry republish with `x-attempt` and `x-not-before`, dead-letter routing to `<topic>.dlq` with the error code and the original attempt from the headers, an invalid event going straight to the DLQ without yielding a delivery, and malformed headers falling back to attempt 1. The retry, dead-letter and invalid-event tests assert the source message is committed. The malformed-header test does not assert a commit; it checks only the attempt fallback. `make check` is green. PR #3 was squash-merged into `main` on 2026-12-12 (`c0d20f7`), and every acceptance check ran and passed.

- [x] Adapter tests cover header parsing, retry republish and DLQ routing.
- [x] `make check` is green.
