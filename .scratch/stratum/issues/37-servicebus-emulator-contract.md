# 37: Local Service Bus emulator contract tests

**What to build:** Compose services for the official Service Bus emulator plus contract tests for the Go publisher, the Python consumer and the scheduled busy retry.

**Blocked by:** 28

**Status:** done

**Verification:** Tests were written first and failed without the emulator: `TestServiceBusPublisherContract` timed out on publish after 30s, and `tests/test_servicebus_emulator.py` failed with `ServiceBusConnectionError` on port 5672. The `test` Compose profile now runs SQL Edge 1.0.7 and the official Service Bus emulator 2.0.1 with the `documents` queue, and `make test-servicebus` waits for the emulator `/health` endpoint before running the Go publisher test and the Python consumer and busy-retry tests. CI integration job run 49531344742 on PR #20 passed: the emulator was healthy after about 20s, the Go publisher test passed in 1.32s, both Python contract tests passed in 13.50s, and the worker retry end-to-end tests still passed (5 passed). The emulator reports raw delivery count 0 and byte-valued application properties on a first scheduled-copy delivery; the Python test accepts 0/1/None raw count, asserts the broker attempt stays 1, and decodes the properties before checking them. `make check` passes locally (102 passed, 17 skipped); the local Docker daemon was stopped, so `make test-servicebus` ran in CI rather than locally. Compose config and the Go integration build check passed locally. The emulator queue mirrors the Terraform queue settings except the documented `PT1H` TTL cap (production uses `P30D`). Ticket 28's live Azure check stays open for ticket 34. Review fixes added lock-release queue peeks, bounded health checks, test-profile cleanup and the scheduled-copy timing assertion; CI integration passed on the updated PR head (run 49574438150). PR #20 was merged into `main` on 2026-12-15 (`c72d4a4`).

- [x] The Go publisher publishes to the emulator; the received message keeps the JSON body, content type, IDs, envelope schema, delivery count 1 and all application properties.
- [x] The Python consumer receives and parses an emulator message and completes it.
- [x] A busy reschedule completes the original, delays the copy, and the copy arrives with broker attempt 1 (fresh delivery) and preserved body and metadata.
- [x] `make test-servicebus` passes in CI, CI runs the contract tests, and `make check` is green.
