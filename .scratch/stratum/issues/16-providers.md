# 16: LLM and embedding providers

**What to build:** Provider adapters with retries and a circuit breaker, plus a deterministic fake used by tests and local runs.

**Blocked by:** 13

**Status:** done

**Verification:** Tests cover valid output, invalid JSON, an HTTP failure and an open circuit. The live run used the fake provider; the OpenAI path was not called.

- [x] Tests cover valid output, invalid JSON, HTTP failure and an open circuit. — verified with the fake provider.
- [x] `make check` is green.
