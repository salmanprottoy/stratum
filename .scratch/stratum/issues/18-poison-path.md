# 18: Poison path

**What to build:** After three attempts a failing document gets FAILED, a stable error code and a DLQ message.

**Blocked by:** 12, 17

**Status:** done

**Verification:** `test_transient_failure_exhausts_retries_and_goes_to_dlq` drives three attempts against real Redpanda/Postgres; it asserts three blob calls, retry attempts 2 and 3, FAILED with `blob_unavailable`, and one DLQ message with attempt 3. `test_malformed_pdf_fails_without_retry_and_goes_to_dlq` asserts a permanent PDF error is dead-lettered on attempt 1 with no retry. A live malformed PDF ended FAILED with `pdf_parse_failed` and its document ID was in the DLQ.

- [x] Tests drive attempt three and assert FAILED plus the DLQ record. — verified in tests and with a live malformed file.
- [x] `make check` is green.
