# 12: Consumer port and Kafka adapter

**What to build:** The worker consumer exposes ack, retry and dead-letter over Kafka, with retry and DLQ topics.

**Blocked by:** 11

**Status:** done-unverified

**Verification:** The live Kafka adapter consumed and acknowledged the upload event. The worker retry E2E test (`test_retry_e2e.py`) now fails a blob fetch once, asserts the retry topic message and `x-attempt=2`, and confirms the document reaches INDEXED. The retry topic is used live by that test. Kafka header parsing is exercised on the retry; DLQ routing still lacks an adapter test.

- [ ] Adapter tests cover header parsing, retry republish and DLQ routing. — partially met: retry republish and header parsing are covered; DLQ routing is not.
- [x] `make check` is green.
