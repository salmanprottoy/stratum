# 28: Service Bus adapters

**What to build:** A Go publisher and a Python consumer for Service Bus plus KEDA trigger auth, sharing the event contract.

**Blocked by:** 12, 27

**Status:** done-unverified

**Verification:** The Go publisher, Python consumer and KEDA trigger auth are on `main`. `make check` covers the contract tests and both adapter unit tests; only Kafka was exercised live. There is no separate live Service Bus contract command. No Service Bus namespace was used. The live Service Bus proof runs during the ticket 34 runbook run (sections 5, 9 and 10). The busy-lease path is covered by unit tests: the worker reschedules instead of abandoning, the Service Bus adapter schedules a fresh copy and completes the original message, and the Kafka adapter keeps the same attempt count when it reschedules to the retry topic. Terraform grants the worker identity both Data Receiver and Data Sender; the sender role is required for scheduled busy retries.

- [ ] The contract suite passes for both backends; no connection string is read. — not run: no Service Bus namespace. Kafka passed live. Close with the runbook live run (sections 5, 9 and 10): `make check` green; upload reaches `INDEXED` and search finds it; malformed PDF ends `FAILED` with `pdf_parse_failed` and the dead-letter count is at least 1; `SERVICEBUS_CONNECTION_STRING` is absent and `STORAGE_CONNECTION_STRING` is empty.
- [x] A busy document is rescheduled on Service Bus without using a delivery attempt; unit tests cover the worker loop, adapter and real `messages()` wiring.
- [x] Terraform grants the worker Data Sender for scheduled busy retries.
- [x] `make check` is green.
