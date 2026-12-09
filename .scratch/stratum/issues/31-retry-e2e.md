# 31: Worker retry end-to-end test

**What to build:** A Compose-run test that injects one temporary blob failure, proves the event is republished to the retry topic, and proves the retry ends INDEXED.

**Blocked by:** 12, 17

**Status:** done

**Verification:** `services/ai-worker/tests/test_retry_e2e.py` runs in the `worker-test` Compose profile against real Redpanda and Postgres. It seeds a PENDING document, publishes the event directly to the worker's input topic, and fails the first blob fetch. It asserts the retry topic message has `x-attempt=2` and a future `x-not-before`, exactly one retry is published, the blob is fetched twice, and the document ends INDEXED with chunks. The pipeline now releases the claim on a retryable error, so the test uses the production 600-second lease. The suite also covers a permanent malformed PDF (dead-lettered on attempt 1 with no retry) and a transient failure that exhausts three attempts and lands in the DLQ with `x-attempt=3`; the recovery test sends the same event again after indexing and asserts the chunk count is unchanged. The fault is injected at the blob port with a fake fetcher; it does not exercise `AzureBlobFetcher` or Azurite. The three tests passed in 7.0s. They are wired into the CI integration job and run from `make test-e2e`.

- [x] A temporary blob failure publishes to the retry topic with attempt 2.
- [x] The retry is consumed and the document ends INDEXED with chunks.
- [x] `make check` is green.
