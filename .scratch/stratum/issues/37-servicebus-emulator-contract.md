# 37: Local Service Bus emulator contract tests

**What to build:** Compose services for the official Service Bus emulator plus contract tests for the Go publisher, the Python consumer and the scheduled busy retry.

**Blocked by:** 28

**Status:** ready-for-human

**Verification:** Tests were written first and failed without the emulator: `TestServiceBusPublisherContract` timed out on publish and `tests/test_servicebus_emulator.py` failed with `ServiceBusConnectionError` on port 5672. Pending local/CI run after adding the `test` profile services, `make test-servicebus` and the CI integration step.

- [ ] The Go publisher publishes to the emulator; the received message keeps the JSON body, content type, IDs, delivery count 1 and all application properties.
- [ ] The Python consumer receives and parses an emulator message and completes it.
- [ ] A busy reschedule completes the original, delays the copy, and the copy arrives with delivery count 1 and preserved body and metadata.
- [ ] `make test-servicebus` passes; CI runs the contract tests; `make check` is green.
