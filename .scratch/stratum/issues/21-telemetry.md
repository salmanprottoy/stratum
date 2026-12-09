# 21: Tracing and metrics

**What to build:** W3C traceparent flows HTTP -> outbox -> broker -> worker, and the golden-signal metrics are exposed.

**Blocked by:** 17

**Status:** ready-for-agent

- [ ] One trace in Jaeger spans both services; each scrape endpoint answers.
- [ ] The acceptance test failed first, then passed; `make check` is green.
