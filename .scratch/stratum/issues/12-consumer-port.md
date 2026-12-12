# 12: Consumer port and Kafka adapter

**What to build:** The worker consumer exposes ack, retry and dead-letter over Kafka, with retry and DLQ topics.

**Blocked by:** 11

**Status:** ready-for-human

**Verification:** The live Kafka adapter consumed and acknowledged the upload event. The worker retry E2E test (`test_retry_e2e.py`) fails a blob fetch once, asserts the retry topic message and `x-attempt=2`, and confirms the document reaches INDEXED. `tests/test_consumer.py` now covers all three adapter settlements with fakes: retry republish with `x-attempt` and `x-not-before`, dead-letter routing to `<topic>.dlq` with the error code and the original attempt from the headers, an invalid event going straight to the DLQ without yielding a delivery, and malformed headers falling back to attempt 1. Every adapter test asserts the source message is committed. `make check` is green. All acceptance checks pass; this ticket awaits the pull request merge, after which its status becomes `done`.

- [x] Adapter tests cover header parsing, retry republish and DLQ routing.
- [x] `make check` is green.
