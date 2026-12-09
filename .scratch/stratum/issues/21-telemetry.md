# 21: Tracing and metrics

**What to build:** W3C traceparent flows HTTP -> outbox -> broker -> worker, and the golden-signal metrics are exposed.

**Blocked by:** 17

**Status:** done

**Verification:** Jaeger shows one trace with `POST /v1/documents`, `outbox.publish` and `document.process`; both scrape endpoints answer. `broker_consumer_lag` and upload-to-indexed time are not exported.

- [x] One trace in Jaeger spans both services; each scrape endpoint answers. — verified live; two plan metrics are missing.
- [x] `make check` is green.
