# 11: Kafka publisher

**What to build:** The relay publishes document.uploaded.v1 to Redpanda with a document-ID key and trace headers.

**Blocked by:** 10

**Status:** ready-for-agent

- [ ] A consumer test reads the topic and validates the envelope.
- [ ] The acceptance test failed first, then passed; `make check` is green.
