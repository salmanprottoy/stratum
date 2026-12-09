# 11: Kafka publisher

**What to build:** The relay publishes document.uploaded.v1 to Redpanda with a document-ID key and trace headers.

**Blocked by:** 10

**Status:** done

**Verification:** The live relay published to Redpanda and the worker consumed it; the contract test validates the envelope. There is no separate Go consumer; the Python worker is the consumer.

- [x] A consumer test reads the topic and validates the envelope. — verified by the live worker and the contract test.
- [x] `make check` is green.
