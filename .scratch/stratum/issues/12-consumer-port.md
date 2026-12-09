# 12: Consumer port and Kafka adapter

**What to build:** The worker consumer exposes ack, retry and dead-letter over Kafka, with retry and DLQ topics.

**Blocked by:** 11

**Status:** ready-for-agent

- [ ] Adapter tests cover header parsing, retry republish and DLQ routing.
- [ ] The acceptance test failed first, then passed; `make check` is green.
